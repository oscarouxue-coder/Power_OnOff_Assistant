"""Project wizard commands on the existing serialized workspace worker."""
import configparser
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore
from src.models.capabilities import CapabilityError, fingerprint
from src.services.project_model_presets import ProjectModelPresets
from src.services.diagnostic_methods import DiagnosticMethods

from src.services.project_profile_store import (
    PROFILE_FILE, configured_power_cycles, project_profile_digest, read_project_profile, write_project_profile,
)
from src.services.project_store import PROJECT_FILE, WizardCreateError, configuration_digest
from src.services.project_wizard_draft import ProjectWizardDraft
from src.services.qt_channel_configuration import channel_environment, prepare_channel_environment, profile_with_environment
from src.services.qt_configuration_service import QtConfigurationService


WIZARD_CREATION_COMMANDS = frozenset(('create_typed', 'wizard_create'))
WIZARD_COMMANDS = WIZARD_CREATION_COMMANDS | frozenset(('wizard_draft_presets', 'wizard_draft_get', 'wizard_draft_save',
    'wizard_profile_get', 'wizard_profile_save', 'wizard_preset_save', 'wizard_draft_validate'))


class QtProjectWizardService:
    def __init__(self, workspace, emit):
        self.workspace = workspace
        self.drafts = ProjectWizardDraft(workspace.directory)
        self.presets = ProjectModelPresets(workspace.directory)
        self.methods = DiagnosticMethods(workspace.directory)
        self.emit = emit

    def create(self, directory, name, profile, draft_token=None):
        return self._create(self.workspace.projects.create, directory, name, profile, draft_token)

    def create_in_parent(self, parent, name, profile, draft_token=None, environment=None, test_settings=None, applied_steps=None):
        if environment is not None:
            source = self.workspace.projects.source_root
            try:
                environment = self._creation_environment(profile, environment, source)
            except (ValueError, CapabilityError) as error:
                raise WizardCreateError(f'环境配置校验失败：{error}。请返回环境配置核对', 'environment') from error
        elif not any(dut.get('channel') is None for dut in profile.get('duts', ())):
            profile = dict(profile, environment_channels=True)
        if test_settings is not None and profile['test_type'] != 'power_cycle':
            raise WizardCreateError('当前项目类型不支持开关机测试配置', 'test_settings')
        if applied_steps is not None:
            for key, title in (('environment', '环境配置'), ('test_settings', '测试配置')):
                self.emit('[项目向导] ' + title + ('采用本页设置' if applied_steps.get(key) else '已跳过，沿用建项设置'))
        return self._create(self.workspace.projects.create_in_parent, parent, name, profile, draft_token,
                            environment=environment, test_settings=test_settings)

    def _creation_environment(self, profile, request, source):
        environment = self._prepare_environment(profile, channel_environment(), request, source)
        profile_with_environment(profile, environment, environment['assignments'], details=environment['dut_details'])
        if profile['test_type'] == 'power_cycle' and self.workspace.projects.power_resources is not None:
            from src.models.power_channel_mapping import resolve_power_bindings
            bindings = resolve_power_bindings([ChannelConfig(**c) for c in environment['channels']],
                                              environment['power_serial_port'])
            self.workspace.resources.check_power_bindings('', bindings)
        return environment

    def validate_step(self, step, profile, values):
        source = self.workspace.projects.source_root
        if step == 'environment':
            self._creation_environment(profile, values, source)
        elif step == 'test_settings' and profile['test_type'] == 'power_cycle':
            try:
                QtConfigurationService._capture(values, source / 'Auto_power_on_off_tool/config')
            except (ValueError, KeyError, TypeError) as error:
                from src.models.project_review import ReviewRequired
                if isinstance(error, ReviewRequired):
                    raise
                raise ValueError('测试配置校验失败，请核对运行参数、WiFi 和推送配置') from None
        else:
            from src.models.project_profile import normalize_project_profile
            normalize_project_profile(profile)
        self.emit('[项目向导] ' + ('环境配置' if step == 'environment' else '测试配置') + '校验通过')

    def _create(self, create_project, directory, name, profile, draft_token, **options):
        if draft_token is not None:
            try:
                token = self.drafts.read()['token']
            except (OSError, ValueError, RecursionError) as error:
                raise WizardCreateError('创建前无法读取向导草稿，请核对工作区草稿文件后重新打开向导') from error
            if token != draft_token:
                raise WizardCreateError('创建前向导草稿已更新，请重新载入')
        if (draft_token is not None or 'software_platform' in profile) and not profile.get('software_platform', '').strip():
            raise WizardCreateError('请填写软件平台', 'platform')
        context = create_project(directory, name, profile=profile, **options)
        if draft_token is not None:
            try:
                self.drafts.write(None, draft_token)
            except (OSError, ValueError, RuntimeError):
                self.emit('[项目向导] 项目已创建，工作区草稿保留，请核对')
        self._remember_platform(profile)
        return context

    def profile(self, context):
        before = self._environment_revision(context)
        profile = read_project_profile(context.config_dir)
        environment = channel_environment(context.config_dir)
        cycles = self._cycles(context.config_dir)
        if self._environment_revision(context) != before:
            raise ValueError('读取时项目已变化，请重新打开向导核对')
        return self.with_presets({'profile': profile, 'token': project_profile_digest(profile),
                                  'saved_revision': context.identity.revision, 'environment': environment,
                                  'environment_revision': before, 'power_cycles': cycles})

    def draft(self):
        source = self.workspace.projects.source_root / 'Auto_power_on_off_tool/config'
        payload = dict(self.drafts.read(), power_cycles=self._cycles(source))
        from scripts.create_portable_config import create_portable_config
        try:
            with TemporaryDirectory(prefix='dutpilot-wizard-defaults-') as temporary:
                directory = Path(temporary)
                create_portable_config(source, directory)
                payload['test_defaults'] = QtConfigurationService.read_values(directory)
        except (OSError, ValueError, configparser.Error):
            payload['test_defaults_error'] = '建项测试模板读取失败，可跳过或核对程序配置模板'
        return self.with_presets(payload)

    @staticmethod
    def _cycles(directory):
        try:
            return configured_power_cycles(directory)
        except (KeyError, ValueError):
            return None

    @staticmethod
    def _environment_revision(context):
        return fingerprint([context.identity.revision, (context.root / PROJECT_FILE).read_bytes().hex(),
                            configuration_digest(context.config_dir)])

    @staticmethod
    def _prepare_environment(profile, before, request, working_root):
        arguments = request['channels']
        aging = profile['test_type'] == 'service_aging'
        if aging:
            arguments = dict(arguments, power_serial_port='')
        after = prepare_channel_environment(before, arguments, working_root, preserve=True)
        if aging:
            after['power_serial_port'] = before['power_serial_port']
        return dict(after, assignments=request.get('assignments', {}), dut_details=arguments.get('dut_details', ()))

    def _remember_platform(self, profile):
        try:
            self.methods.remember_platform(profile.get('software_platform', '').strip())
        except (OSError, sqlite3.Error) as error:
            self.emit(f'[项目向导] 项目已保存，自定义平台候选未更新：{error}', 'WARNING')

    def with_presets(self, payload):
        try:
            payload = dict(payload, platforms=self.methods.platforms())
        except (OSError, sqlite3.Error) as error:
            self.emit(f'[项目向导] 软件平台候选读取失败：{error}', 'WARNING')
        try:
            presets = self.presets.list()
        except (OSError, ValueError, RecursionError) as exc:
            message = f'型号模板读取失败：{exc}'
            self.emit('[项目向导] ' + message, 'WARNING')
            return dict(payload, presets=[], preset_error=message)
        return dict(payload, presets=presets)

    def save_preset(self, context, revision, expected_version):
        if not revision or context.identity.revision != revision or self.workspace.projects.dirty(context):
            raise ValueError('源项目已更改，请先保存并重新核对版本')
        profile = read_project_profile(context.saved_root / 'Auto_power_on_off_tool/config')
        if not profile:
            raise ValueError('请先在项目向导保存型号和测试类型')
        if profile.get('environment_channels') and profile['test_type'] == 'power_cycle':
            profile = dict(profile, type_config={'target_cycles': self._cycles(context.saved_root / 'Auto_power_on_off_tool/config')})
        entries = self.presets.save(dict(profile, optional_steps=[]), expected_version)
        self.emit(f'[型号模板] 已从项目保存版本 {revision} 提取方案，模板版本 {expected_version + 1}')
        return {'presets': entries}

    def save_profile(self, context, profile, token, environment=None, final=False):
        if environment is not None:
            value = self._commit_profile(context, profile, token, environment, final)
            if final:
                self._remember_platform(value)
            return {'profile': value, 'token': project_profile_digest(value),
                    'environment_revision': self._environment_revision(context)}
        if final:
            value = self._commit_profile(context, profile, token, None, True)
            self._remember_platform(value)
        else:
            value = write_project_profile(context.config_dir, profile, expected_profile_digest=token)
            self.emit('[项目向导] 项目设置草稿已保存')
        return {'profile': value, 'token': project_profile_digest(value)}

    def _commit_profile(self, context, profile, token, request, final):
        project_id = context.identity.project_id
        directory = context.config_dir
        self.workspace.guard_project_workers(context)
        owner = 'gui:qt-wizard:' + uuid4().hex
        self.workspace.resources.acquire(owner, project_id, context.identity.name, ('device-business', 'configuration'))
        uncertain = False
        try:
            self.workspace.projects._validate_paths(context)
            with ChannelConfigStore(directory / 'network_card_ip.ini').transaction():
                revision = self._environment_revision(context)
                if ((request is not None and revision != request['revision'])
                        or project_profile_digest(read_project_profile(directory)) != token):
                    raise ValueError('项目配置已变化，请重新打开向导核对')
                if request is not None:
                    before = channel_environment(directory)
                    after = self._prepare_environment(profile, before, request, context.working_root)
                    profile = profile_with_environment(profile, after, after['assignments'], before=before)
                profile_path = directory / PROFILE_FILE
                channel_path = directory / 'network_card_ip.ini'
                paths = [profile_path] if request is None else [channel_path, profile_path]
                with TemporaryDirectory(prefix='.qt-wizard-', dir=context.root) as temporary:
                    stage = Path(temporary)
                    if request is not None:
                        ChannelConfigStore(stage / channel_path.name).save_selected_environment(
                            [ChannelConfig(**row) for row in after['channels']], after['power_serial_port'])
                    value = write_project_profile(stage, profile)
                    previous = {path: path.read_bytes() if path.exists() else None for path in paths}
                    written = {path: (stage / path.name).read_bytes() for path in paths}
                    if self._environment_revision(context) != revision:
                        raise ValueError('保存期间配置已变化，请重新打开向导核对')
                    changed = []
                    old_revision = context.identity.revision
                    try:
                        for path in paths:
                            if previous[path] != written[path]:
                                QtConfigurationService._replace(path, written[path])
                                changed.append(path)
                        if final:
                            self.workspace.projects.save(context, require_power_registration=request is not None)
                    except Exception:
                        uncertain = context.identity.revision != old_revision
                        for path in reversed(changed if not uncertain else ()):
                            try:
                                if path.read_bytes() != written[path]:
                                    raise RuntimeError('another writer changed configuration')
                                if previous[path] is None:
                                    path.unlink()
                                else:
                                    QtConfigurationService._replace(path, previous[path])
                            except Exception:
                                uncertain = True
                        files = '、'.join(path.name for path in paths)
                        raise ValueError(f'环境配置恢复未完成，请检查 {files} 和项目版本 {old_revision[:12]}' if uncertain else
                                         '环境配置保存失败，已恢复原草稿，请核对后重试') from None
            self.emit('[项目向导] 已保存项目设置' + ('并提交项目版本' if final else '到项目草稿'))
            return value
        finally:
            self.workspace.resources.release(owner, uncertain=uncertain)
