"""GUI-only configuration transactions over original stores; no device I/O."""
from copy import deepcopy
from configparser import Error as ConfigParserError
from dataclasses import asdict
import hashlib
import os
from pathlib import Path
import sqlite3
import tempfile
import uuid

from line_check_assistant.legacy_ui_defaults_store import LegacyUiDefaultsStore
from line_check_assistant.test_item_config_store import (TestItemConfigStore, TestProjectConfig,
    TelnetSettings, OrderConfig, OrderItem, ExpectedSegment, ConnectWifiSettings, ProjectInfoSettings)
from src.models.capabilities import CapabilityError, CapabilitySpec, object_schema
from src.models.command_checks import FILE_NAME as COMMAND_CHECKS_FILE, validate as validate_command_checks
from src.models.project_review import ReviewRequired
from src.models.property_consistency import (FILE_NAME as PROPERTY_FILE, defaults as property_defaults,
    simplify_rules, validate as validate_properties)
from src.models.qt_configuration import ConfigurationDraft
from src.models.wifi_test_models import WifiTestOptions
from src.services.capability_configuration_service import configuration_schema, load_default_order
from src.services.command_check_service import load_command_checks, resolve_command_dut_channels
from src.services.message_push_config_service import MessagePushConfigService
from src.services.project_store import configuration_digest, atomic_json
from src.services.project_profile_store import active_project_duts, read_project_profile
from src.services.property_consistency_config import load_property_settings
from src.services.property_consistency_history import PropertyHistory
from src.services.property_consistency_run import baseline_scope, pretest_pairs
from src.services.qt_editor_recovery import QtEditorRecovery
from src.services.test_item_defaults import load_defaults, save_defaults
from src.services.wifi_connection_service import validate_wifi_options


FILES = ('test_project_config.ini', 'config.ini')


def push_values_schema():
    keys = ('dingtalk_flag', 'webhook', 'secret', 'at_all')
    return object_schema({key: dict(type='string', maxLength=16384) for key in keys}, keys)


def editor_values_schema():
    properties = {key: configuration_schema(key) for key in ('telnet', 'order', 'connect_wifi', 'project_info')}
    # Runtime keys can include original extensions. Original store validates the
    # required keys; hidden/unknown fields remain in the local editor snapshot.
    properties['runtime'] = dict(type='object', properties={}, additionalProperties=True)
    properties['push'] = push_values_schema()
    required = tuple(properties)
    properties['property_consistency'] = dict(type='object', additionalProperties=True)
    properties['command_checks'] = dict(type='object', additionalProperties=True)
    return object_schema(properties, required)


class QtConfigurationService:
    def __init__(self, workspace, context, capabilities, *, other_editor_open=lambda: False):
        self.workspace, self.context, self.capabilities = workspace, context, capabilities
        self.other_editor_open = other_editor_open
        self.token = ''
        self.recovery = QtEditorRecovery(context)
        add = capabilities.registry.register
        token = dict(type='string', minLength=32, maxLength=32)
        editor_revision = dict(type='string', minLength=64, maxLength=64)
        for suffix, handler, schema, risk in (
            ('open', self.open, object_schema(), 'read'),
            ('reload', self.reload, object_schema({'token': token, 'discard_recovery': dict(type='boolean')}, ('token',)), 'read'),
            ('close', self.close_editor, object_schema({'token': token, 'discard_revision': editor_revision}, ('token',)), 'read'),
            ('checkpoint', self.checkpoint, object_schema({'token': token, 'revision': editor_revision,
                'values': dict(type='object', additionalProperties=True)}, ('token', 'revision', 'values')), 'read'),
            ('defaults', self.defaults, object_schema({'token': token}, ('token',)), 'read'),
            ('check_defaults_load', self.check_defaults_load, object_schema({'token': token}, ('token',)), 'read'),
            ('check_defaults_save', self.check_defaults_save, object_schema({'token': token,
                'command_items': dict(type='array', maxItems=100, items=dict(type='object', additionalProperties=True)),
                'property_items': dict(type='array', maxItems=40, items=dict(type='object', additionalProperties=True))},
                ('token', 'command_items', 'property_items')), 'modify'),
            ('wifi_interfaces', self.wifi_interfaces, object_schema({'token': token}, ('token',)), 'read'),
            ('property_history', self.property_history, object_schema({'token': token,
                'before': dict(type='integer', minimum=1), 'run': dict(type='string', maxLength=80),
                'dut': dict(type='string', maxLength=80), 'item': dict(type='string', maxLength=80),
                'include_overview': dict(type='boolean'), 'checks_only': dict(type='boolean')}, ('token',)), 'read'),
            ('property_export', self.property_export, object_schema({'token': token,
                'destination': dict(type='string', minLength=1, maxLength=1000)}, ('token', 'destination')), 'read'),
            ('save', self.save, object_schema({'token': token, 'revision': editor_revision,
                'values': editor_values_schema()}, ('token', 'revision', 'values')), 'modify'),
        ):
            add(CapabilitySpec('configuration.editor.' + suffix, '本机配置编辑器 ' + suffix,
                '仅供真实本机GUI编辑，私有值不进入AI或远程接口；复用原配置存储，不执行设备或发送消息。',
                schema, handler, risk=risk, sources=('gui',), resource_requirements=('configuration',)))

    @property
    def opened(self):
        return bool(self.token)

    def _guard(self, token=None):
        if token is not None and (not self.token or token != self.token):
            raise CapabilityError('editor_expired', '配置编辑上下文已失效，请关闭后重新打开')
        if self.other_editor_open():
            raise ReviewRequired('editor_open', '请先保存或关闭本项目通道配置窗口', 'editor', 'close')
        if not self.capabilities.jobs.idle or self.capabilities.jobs.closing:
            raise CapabilityError('resource_busy', '本项目任务正在执行或收尾，配置编辑未放行')
        self.workspace.projects._validate_paths(self.context)

    def _revision(self):
        manifest = self.context.root / 'project.linecheck.json'
        return hashlib.sha256((self.context.identity.revision + configuration_digest(self.context.config_dir)
            + hashlib.sha256(manifest.read_bytes()).hexdigest()).encode()).hexdigest()

    @staticmethod
    def _has_recovery_fields(raw, values):
        if raw.keys() != values.keys():
            return False
        for domain, fields in values.items():
            recovered = raw[domain]
            if not isinstance(recovered, dict) or recovered.keys() != fields.keys():
                return False
            if domain == 'order':
                items = recovered['items']
                if not isinstance(items, list) or not isinstance(recovered['command_fail_retry_interval_time'], str):
                    return False
                for item in items:
                    if (not isinstance(item, dict) or item.keys() != {'command', 'retry_times', 'expected_segments'}
                            or not isinstance(item['command'], str) or not isinstance(item['retry_times'], str)
                            or not isinstance(item['expected_segments'], list)):
                        return False
                    if any(not isinstance(segment, dict) or segment.keys() != {'text', 'negate'}
                           or not isinstance(segment['text'], str) or type(segment['negate']) is not bool
                           for segment in item['expected_segments']):
                        return False
            elif domain == 'command_checks':
                try:
                    validate_command_checks(recovered, allow_unconfigured=True)
                except ValueError:
                    return False
            elif any(type(recovered[key]) is not (str if domain == 'telnet' and key in ('port', 'timeout')
                     else type(value)) for key, value in fields.items()):
                return False
        return True

    @staticmethod
    def read_values(config_dir):
        config = TestItemConfigStore(config_dir / FILES[0]).load()
        values = asdict(config)
        values['runtime'] = LegacyUiDefaultsStore(config_dir / FILES[1]).load()
        values['push'] = MessagePushConfigService(config_dir / FILES[1]).load()
        return values

    def _load(self, *, recover=False):
        config_dir = self.context.config_dir
        before = self._revision()
        values = self.read_values(config_dir)
        try:
            values['command_checks'] = load_command_checks(config_dir)
        except (OSError, ValueError) as error:
            raise CapabilityError('invalid_parameters', '无法读取命令检测配置，请核对原文件') from error
        error = ''
        try:
            values['property_consistency'] = load_property_settings(config_dir, migrate_legacy=True, current_rules=True)
        except (OSError, ValueError):
            error = '属性检测配置不受支持或无法读取，原文件保留'
        try:
            profile = read_project_profile(config_dir)
        except (OSError, ValueError):
            profile = None
        duts = tuple((row['dut_id'], row['label']) for row in profile['duts']) if profile else ()
        active_dut_ids = set()
        if profile:
            try:
                active_dut_ids = {row['dut_id'] for row in active_project_duts(profile, config_dir)}
            except (OSError, ValueError, ConfigParserError):
                error = '。'.join(filter(None, (error, '无法读取已保存的通道配置，请在环境配置中核对适用 DUT')))
        inactive_dut_ids = frozenset(key for key, _ in duts if key not in active_dut_ids)
        try:
            history = self._property_store().page(include_overview=True)
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            history = dict(error='无法读取属性检测历史')
        baselines = self._current_property_baselines()
        if before != self._revision():
            raise CapabilityError('configuration_changed', '读取期间配置已变化，请重新加载')
        recovered, warning = self.recovery.read(before) if recover else (None, '')
        if recovered is not None:
            recovered.setdefault('command_checks', values['command_checks'])
        if recovered is not None and 'property_consistency' in values:
            recovered.setdefault('property_consistency', values['property_consistency'])
            if isinstance(recovered['property_consistency'], dict):
                recovered['property_consistency'].setdefault('login_method',
                    values['property_consistency']['login_method'])
                recovered['property_consistency'].setdefault('ubus_credentials',
                    deepcopy(values['property_consistency']['ubus_credentials']))
        if recovered is not None and not self._has_recovery_fields(recovered, values):
            recovered, warning = None, 'Qt 恢复草稿字段无效，原文件保留'
        if recovered is not None and 'property_consistency' in recovered:
            try:
                recovered['property_consistency'] = simplify_rules(recovered['property_consistency'])
            except (AttributeError, KeyError, TypeError):
                recovered, warning = None, 'Qt 恢复草稿字段无效，原文件保留'
        return ConfigurationDraft(self.context.identity.project_id, self.context.identity.name,
            self.token, before, values, tuple(name for name in FILES if not (config_dir / name).is_file()),
            recovered, warning, self.recovery.legacy_path.exists(), duts, error, history,
            project_test_type=profile['test_type'] if profile else '', inactive_test_dut_ids=inactive_dut_ids,
            property_baselines=baselines)

    def _property_store(self):
        return PropertyHistory(self.context.identity.project_id, self.context.history)

    def _current_property_baselines(self):
        directory = self.context.saved_root / 'Auto_power_on_off_tool/config'
        store = self._property_store()
        try:
            _, pairs = pretest_pairs(directory, current_rules=True)
            rows = []
            for target, item, channel in pairs:
                scope = baseline_scope(store.project_id, target, item, channel)
                capture = store.validated_capture(item['history_run'], target, item, scope)
                value, when = capture if capture is not None else (None, None)
                rows.append(dict(dut_id=target['dut_id'], dut=target['label'], item_id=item['id'],
                                 label=item['label'], value=value, captured_at=when, available=capture is not None))
        except (OSError, RuntimeError, ValueError, ConfigParserError, sqlite3.Error):
            return dict(error='无法读取当前基准，请核对已保存的检测项和 DUT 通道配置')
        return dict(rows=rows)

    def property_history(self, arguments, authority):
        self._guard(arguments['token'])
        item, dut = arguments.get('item', ''), arguments.get('dut', '')
        try:
            page = self._property_store().page(run=arguments.get('run', ''), dut=dut, item=item,
                before=arguments.get('before'),
                include_overview=arguments.get('include_overview', False),
                checks_only=arguments.get('checks_only', False))
            return dict(page, selection=(item, dut))
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            raise CapabilityError('property_history_unreadable', '无法读取属性检测历史') from None

    def property_export(self, arguments, authority):
        self._guard(arguments['token'])
        selected = Path(arguments['destination'])
        path = selected.resolve()
        if not selected.is_absolute() or selected.is_symlink() or any(path.is_relative_to(root) for root in (
                self.context.working_root, self.context.revisions, self.context.runs,
                self.context.history, self.context.source_root)):
            raise CapabilityError('invalid_parameters', '请选择源码和项目运行资料目录之外的 CSV 文件')
        try:
            count = self._property_store().export(path)
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            raise CapabilityError('property_export_failed', '属性记录导出未完成，请检查路径及权限') from None
        self.capabilities.emit(f'[属性一致性] 已导出 {count} 条属性记录')
        return count

    def open(self, arguments, authority):
        self._guard()
        if self.opened:
            raise CapabilityError('editor_open', '该项目已有配置编辑窗口')
        self.token = uuid.uuid4().hex
        try:
            draft = self._load(recover=True)
        except Exception:
            self.token = ''
            raise CapabilityError('configuration_unreadable', '配置加载失败，请检查ini格式与访问权限') from None
        self.capabilities.emit('[Qt配置] 已加载六标签配置，尚未保存或执行')
        return draft

    def reload(self, arguments, authority):
        self._guard(arguments['token'])
        try:
            draft = self._load()
            if arguments.get('discard_recovery'):
                self.recovery.discard()
                self.capabilities.emit('[Qt配置] 已按本机确认清除恢复草稿')
            return draft
        except Exception:
            raise CapabilityError('configuration_unreadable', '重新加载失败，原界面草稿保留，请核对配置文件') from None

    def close_editor(self, arguments, authority):
        if self.token and arguments['token'] == self.token:
            if arguments.get('discard_revision'):
                self._clear_saved_recovery(arguments['discard_revision'])
            self.token = ''
            self.capabilities.emit('[Qt配置] 编辑上下文已关闭，未保存的界面值不写入配置')
        return None

    def checkpoint(self, arguments, authority):
        if not self.token or arguments['token'] != self.token:
            raise CapabilityError('editor_expired', '配置编辑上下文已失效')
        try:
            self.workspace.projects._validate_paths(self.context)
            if arguments['revision'] != self._revision():
                raise CapabilityError('configuration_changed', '配置已变化，未覆盖恢复草稿')
            self.recovery.write(arguments['revision'], arguments['values'])
        except CapabilityError:
            raise
        except Exception:
            raise CapabilityError('recovery_write_failed', '恢复草稿未写入，现有文件保留；可确认重新加载后重试') from None

    def _clear_saved_recovery(self, revision):
        try:
            self.recovery.discard_saved_revision(revision)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            self.capabilities.emit('[Qt配置] 清理恢复草稿未完成，原文件保留')

    def defaults(self, arguments, authority):
        self._guard(arguments['token'])
        try:
            path = self.context.config_dir / 'test_project_config.default.ini'
            before = hashlib.sha256(path.read_bytes()).digest()
            order = load_default_order(path)
            if hashlib.sha256(path.read_bytes()).digest() != before:
                raise ValueError('default changed')
        except Exception:
            raise CapabilityError('default_unreadable', '默认测试项模板读取失败，当前草稿保留') from None
        self.capabilities.emit('[Qt配置] 已读取原默认命令模板，等待本机保存；全局重试间隔保留')
        return deepcopy(asdict(order)['items'])

    def check_defaults_load(self, arguments, authority):
        self._guard(arguments['token'])
        self.capabilities.emit('[Qt配置] 正在加载本机默认检查项')
        try:
            items = load_defaults(self.workspace.shared_settings_dir)
        except FileNotFoundError:
            self.capabilities.emit('[Qt配置] 跳过加载：本机尚未保存默认检查项')
            raise CapabilityError('check_defaults_missing', '本机尚未保存默认检查项，当前草稿已保留') from None
        except (OSError, ValueError, TypeError, KeyError):
            self.capabilities.emit('[Qt配置] 默认检查项读取失败，当前草稿已保留')
            raise CapabilityError('check_defaults_unreadable', '默认检查项读取失败，当前草稿已保留') from None
        count = len(items['command_items']) + len(items['property_items'])
        self.capabilities.emit(f'[Qt配置] 已加载 {count} 项默认检查项，等待保存项目配置')
        return items

    def check_defaults_save(self, arguments, authority):
        self._guard(arguments['token'])
        self.capabilities.emit('[Qt配置] 正在保存本机默认检查项')
        try:
            count = save_defaults(self.workspace.shared_settings_dir, arguments['command_items'], arguments['property_items'])
        except (ValueError, TypeError, KeyError):
            self.capabilities.emit('[Qt配置] 默认检查项校验失败，原模板已保留')
            raise CapabilityError('check_defaults_invalid', '请核对当前检查项，原默认模板已保留') from None
        except OSError:
            self.capabilities.emit('[Qt配置] 默认检查项写入失败，原模板已保留')
            raise CapabilityError('check_defaults_unwritable', '默认检查项保存失败，请检查本机数据目录权限') from None
        self.capabilities.emit(f'[Qt配置] 已保存 {count} 项本机默认检查项')
        return count

    def wifi_interfaces(self, arguments, authority):
        self._guard(arguments['token'])
        from src.core.wifi_interfaces import list_wifi_interface_names
        try:
            names = list(list_wifi_interface_names())
        except Exception:
            raise ReviewRequired('wifi_inventory_unavailable', '无线网卡读取失败，请检查网卡及驱动；未改变当前配置', 'inventory', reference='adapter:') from None
        self.capabilities.emit('[Qt配置] 已读取无线网卡列表；未连接、断开或修改网络')
        return names

    @staticmethod
    def _capture(values, config_dir):
        telnet = TelnetSettings(**values['telnet'])
        telnet.telnet_need_enter_password_flag = 0
        order_values = values['order']
        order = OrderConfig(order_values['command_fail_retry_interval_time'], [OrderItem(
            command=item['command'], retry_times=item['retry_times'],
            expected_segments=[ExpectedSegment(**s) for s in item['expected_segments']]) for item in order_values['items']])
        wifi = ConnectWifiSettings(**values['connect_wifi'])
        info = ProjectInfoSettings(**values['project_info'])
        if order.command_fail_retry_interval_time < 0 or any(item.retry_times < 1 for item in order.items):
            raise ReviewRequired('invalid_parameters', '重试次数至少为1，全局重试间隔不能为负数', 'configuration', 'order')
        # Same validation as the existing WiFi editor; never scan or connect.
        validate_wifi_options(WifiTestOptions(wifi.connection_test_mode, wifi.security_source,
            bool(wifi.wireless_ping_enable), wifi.wireless_ping_target), bool(wifi.enable), wifi.product_solution)
        runtime = dict(values['runtime'])
        runtime['telnet_enable'] = '0' if bool(telnet.telnet_default_on) else '1'
        runtime = LegacyUiDefaultsStore(config_dir / FILES[1]).validate(runtime)
        push = MessagePushConfigService.validate(values['push'])
        return TestProjectConfig(telnet, order, wifi, info), runtime, push

    @classmethod
    def write_initial_settings(cls, directory, settings):
        if 'values' in settings:
            values = settings['values']
            cls.write_values(directory, *cls._capture(values, directory), preserve_order='command_checks' in values)
            if 'command_checks' in values:
                atomic_json(directory / COMMAND_CHECKS_FILE, validate_command_checks(values['command_checks']))
            if 'property_consistency' in values:
                settings = load_property_settings(directory)
                retry_count = validate_properties(values['property_consistency'])['retry_count']
                if retry_count != settings['retry_count']:
                    atomic_json(directory / PROPERTY_FILE, dict(settings, retry_count=retry_count))
        else:
            store = LegacyUiDefaultsStore(directory / FILES[1])
            store.save(dict(store.load(), number_of_tests=str(settings['cycles'])))

    @staticmethod
    def write_values(directory, config, runtime, push, *, preserve_order=False):
        TestItemConfigStore(directory / FILES[0]).save(config, preserve_order=preserve_order)
        LegacyUiDefaultsStore(directory / FILES[1]).save(runtime)
        MessagePushConfigService(directory / FILES[1]).save(push)

    @staticmethod
    def _replace(path, data):
        temporary = path.with_name(path.name + '.qt-' + uuid.uuid4().hex + '.tmp')
        try:
            with temporary.open('wb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    def save(self, arguments, authority):
        self._guard(arguments['token'])
        if arguments['revision'] != self._revision():
            raise ReviewRequired('configuration_changed', '磁盘配置或项目版本已改变，未覆盖；请先重新加载并核对', 'configuration', 'reload')
        self.workspace.guard_project_workers(self.context)
        config_dir = self.context.config_dir
        values = arguments['values']
        command_checks = None
        if 'command_checks' in values:
            try:
                command_checks = validate_command_checks(values['command_checks'])
                resolve_command_dut_channels(config_dir, [item for item in command_checks['items'] if item['enabled']])
            except (OSError, ValueError) as error:
                raise CapabilityError('invalid_parameters', str(error)) from None
        property_values = None
        if 'property_consistency' in arguments['values']:
            try:
                property_values = validate_properties(simplify_rules(values['property_consistency']),
                    require_credentials=True, telnet=values['telnet'])
            except ValueError as error:
                raise CapabilityError('invalid_parameters', str(error)) from None
            except (AttributeError, KeyError, TypeError):
                raise CapabilityError('invalid_parameters', '属性检测配置格式无效') from None
        try:
            config, runtime, push = self._capture(values, config_dir)
        except Exception:
            raise CapabilityError('invalid_parameters', '配置校验失败，请检查整数、运行参数、WiFi选项及推送字段；未写入文件') from None
        owner = 'gui:qt-configuration:' + uuid.uuid4().hex
        uncertain = False
        self.capabilities.resources.acquire(owner, ('device-business', 'configuration'))
        try:
            # Original serializers work on an isolated copy first. No secrets
            # or temporary credentials enter the log or a business job payload.
            with tempfile.TemporaryDirectory(prefix='.qt-config-', dir=str(self.context.root)) as temporary:
                staging = Path(temporary).resolve()
                staging.relative_to(self.context.root.resolve())
                self.workspace.projects._copy_config(config_dir, staging)
                self.write_values(staging, config, runtime, push, preserve_order=command_checks is not None)
                files = FILES
                if command_checks is not None:
                    atomic_json(staging / COMMAND_CHECKS_FILE, command_checks)
                    files = (*files, COMMAND_CHECKS_FILE)
                if property_values is not None and (
                        property_values != simplify_rules(property_defaults(include_templates=False))
                        or (config_dir / PROPERTY_FILE).is_file()):
                    atomic_json(staging / PROPERTY_FILE, property_values)
                    files = (*files, PROPERTY_FILE)
                written = {name: (staging / name).read_bytes() for name in files}
                if self._revision() != arguments['revision']:
                    raise ReviewRequired('configuration_changed', '保存准备期间配置变化，未覆盖，请重新加载', 'configuration', 'reload')
                previous = {name: (config_dir / name).read_bytes() if (config_dir / name).exists() else None for name in files}
                try:
                    for name in files:
                        self._replace(config_dir / name, written[name])
                    self.workspace.projects.save(self.context)
                except Exception:
                    unrestored = []
                    for name, data in previous.items():
                        try:
                            if data is None:
                                (config_dir / name).unlink(missing_ok=True)
                            else:
                                self._replace(config_dir / name, data)
                        except Exception:
                            unrestored.append(name)
                    uncertain = bool(unrestored)
                    if uncertain:
                        raise CapabilityError('configuration_rollback_failed',
                            '配置恢复未完成，请检查 ' + '、'.join(unrestored) +
                            ' 和项目版本 ' + self.context.identity.revision[:12]) from None
                    raise CapabilityError('configuration_save_failed', '配置保存未完成，已恢复原草稿；请核对存储权限后重试') from None
            self._clear_saved_recovery(arguments['revision'])
            self.capabilities.emit('[Qt配置] 测试配置已保存并提交项目版本；未执行设备命令或发送消息')
            return self._load()
        except CapabilityError:
            raise
        except Exception:
            raise CapabilityError('configuration_save_failed', '配置保存未完成，请核对ini格式、目录及写入权限；不输出配置内容') from None
        finally:
            self.capabilities.resources.release(owner, uncertain=uncertain)
