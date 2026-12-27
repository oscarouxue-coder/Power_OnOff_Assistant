"""Resolve project identities and project-owned configuration without opening an editor."""
from dataclasses import asdict
import json
from pathlib import Path
import re

from line_check_assistant.config_store import ChannelConfigStore
from line_check_assistant.legacy_ui_defaults_store import LegacyUiDefaultsStore, REQUIRED_OPTIONS
from line_check_assistant.test_item_config_store import TestItemConfigStore
from src.models.capabilities import CapabilityError, CapabilitySpec, object_schema
from src.models.project import PROJECT_FILE, ProjectContext, ProjectIdentity, WIZARD_DIRECTORY_SUFFIXES
from src.services.message_push_config_service import MessagePushConfigService
from src.services.project_profile_store import PROFILE_FILE, read_project_profile
from src.utils.ai_redaction import DiagnosticRedactor, scrub_device_credentials


READ_CONFIG = 'project.configuration.read'
TEXT = dict(type='string', minLength=1, maxLength=160)
QUERY = object_schema(dict(project=TEXT, test_type=dict(type='string', enum=list(WIZARD_DIRECTORY_SUFFIXES)),
    section=dict(type='string', enum=['environment', 'tests', 'all']),
    version=dict(type='string', enum=['saved', 'draft', 'run']), run_id=TEXT))


def configuration_question(text, previous=None):
    """Fast path for an explicit read. Unrecognized requests go through normal intent routing."""
    if previous and previous.get('awaiting_selection'):
        value = text.strip(' 。')
        typed = {label: kind for kind, label in WIZARD_DIRECTORY_SUFFIXES.items()}
        choice = {k: v for k, v in previous.items() if k != 'awaiting_selection'}
        if value in typed:
            return dict(choice, test_type=typed[value])
        if re.fullmatch(r'[0-9a-f]{32}|[0-9a-f-]{36}', value, re.I):
            return dict(choice, project=value)
    if (not re.search(r'环境配置|测试配置|通道配置|接线配置', text)
            or not re.search(r'查|看|列|哪些|什么|详情|告诉', text)
            or re.search(r'如何|怎么|修改|改成|保存到|更新|删除|如果|不要|然后|密码', text)):
        return None
    section = 'environment' if re.search(r'环境配置|通道配置|接线配置', text) else 'all'
    args = dict(section=section)
    explicit_current = bool(re.search(r'当前|本项目|这个项目的', text))
    # Use only a complete project reference. Unknown names must not fall through to the current project.
    match = re.search(r'([A-Za-z0-9][A-Za-z0-9_.-]*)\s*(?:这个|该|的)?项目', text, re.I)
    quoted = re.search(r'[「“"]([^」”"]+)[」”"](?:这个|的)?项目', text)
    if quoted or match:
        args['project'] = (quoted or match)[1]
    elif not explicit_current:
        return None
    kinds = [kind for kind, label in WIZARD_DIRECTORY_SUFFIXES.items() if label in text]
    if len(kinds) > 1:
        return None
    if kinds:
        args['test_type'] = kinds[0]
    elif previous and args.get('project') and (not previous.get('project') or args['project'] == previous.get('project')):
        if previous.get('test_type') and not re.search(r'其他|另一|换一个', text):
            args['test_type'] = previous['test_type']
    if '草稿' in text:
        args['version'] = 'draft'
    if re.search(r'快照|批次|那次任务', text):
        run = re.search(r'(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])', text)
        if not run:
            return None
        args.update(version='run', run_id=run[0])
    return args


def checked_file(root, path):
    if path.resolve() != path or root not in path.parents:
        raise ValueError('项目配置路径已变化，请在工作台核对。')
    return path


def manifest(root, expected):
    data = json.loads(checked_file(root, root / PROJECT_FILE).read_text(encoding='utf-8'))
    identity = ProjectIdentity(**{k: data[k] for k in ('project_id', 'name', 'revision', 'format_version')})
    if (identity.project_id != expected or identity.format_version != 1 or
            not re.fullmatch('[0-9a-f]{32}', identity.revision)):
        raise ValueError('项目身份或版本已变化，请重新打开项目核对。')
    return identity


class ChatProjectConfiguration:
    def __init__(self, execution, *, register=True):
        self.execution = execution
        if register:
            execution.capabilities.registry.register(CapabilitySpec(READ_CONFIG, '查询项目环境与测试配置',
                '按项目名称或 ID、测试类型查询已保存配置、磁盘草稿或指定运行快照。返回业务字段，不返回登录凭据。',
                QUERY, self.read))

    def _resolve(self, args, remote):
        execution = self.execution
        current, workspace = execution.context, execution.workspace
        name = args.get('project', '').strip().casefold()
        candidates = {current.identity.project_id: (current.identity.name, current.root)}
        if name:
            candidates = {r['project_id']: (r['name'], Path(r['path'])) for r in workspace.recent
                          if all(isinstance(r.get(k), str) for k in ('name', 'path', 'project_id'))}
        if name or args.get('test_type'):
            candidates.update({key: (ctx.identity.name, ctx.root) for key, ctx in workspace.projects.opened.items()})
        found = []
        for key, (label, root) in candidates.items():
            if remote and key not in workspace.remote_projects:
                continue
            if name and name not in (key.casefold(), label.casefold()):
                continue
            if not root.is_dir():
                continue
            identity = manifest(root, key)
            if name and name not in (key.casefold(), identity.name.casefold()):
                continue
            ctx = ProjectContext(root, identity, current.source_root)
            config = ctx.saved_root / 'Auto_power_on_off_tool/config'
            checked_file(root, config / PROFILE_FILE)
            profile = read_project_profile(config) or {}
            kind = profile.get('test_type', '')
            if not args.get('test_type') or kind == args['test_type']:
                found.append((ctx, kind))
        if not found:
            raise ValueError('未找到可访问且身份匹配的项目，请核对项目名称或测试类型。')
        if len(found) > 1 and not name:
            selected = [item for item in found if item[0].identity.project_id == current.identity.project_id]
            if selected:
                return selected[0]
        if len(found) != 1:
            names = [f'{ctx.identity.name} · {WIZARD_DIRECTORY_SUFFIXES.get(kind, "历史项目")} · {ctx.identity.project_id}'
                     for ctx, kind in found]
            raise CapabilityError('project_ambiguous', '请按测试类型或项目 ID 选择：\n' + '\n'.join(names))
        return found[0]

    def read(self, args, authority):
        execution = self.execution
        remote = authority.source in ('feishu', 'dingtalk')
        if remote and authority.remote_project_id != execution.context.identity.project_id:
            raise CapabilityError('project_forbidden', '此查询需要当前项目的直连授权。')
        with execution.workspace.projects.lock:
            ctx, kind = self._resolve(args, remote)
            if remote and (ctx.identity.project_id not in execution.workspace.remote_projects or
                           authority.remote_project_id not in execution.workspace.remote_projects):
                raise CapabilityError('project_forbidden', '项目远程读取授权已变化。')
            version = args.get('version', 'run' if args.get('run_id') else 'saved')
            revision = ctx.identity.revision
            root = ctx.saved_root
            if version == 'draft':
                if remote or ctx.identity.project_id not in execution.workspace.projects.opened:
                    raise ValueError('读取磁盘草稿需要在本机打开项目。')
                root = ctx.working_root
            if version == 'run' or args.get('run_id'):
                run = args.get('run_id', '')
                if version != 'run' or not re.fullmatch('[0-9a-f]{32}', run):
                    raise ValueError('请提供原任务的运行快照编号。')
                root = ctx.root / 'runs' / run
                info = json.loads(checked_file(ctx.root, root / 'run.json').read_text(encoding='utf-8'))
                if info.get('project_id') != ctx.identity.project_id or info.get('run_id') != run:
                    raise ValueError('运行快照与项目不匹配。')
                revision = info['revision']
            directory = root / 'Auto_power_on_off_tool/config'
            if not checked_file(ctx.root, directory).is_dir():
                raise ValueError('该版本的配置目录不可用。')
            for name in ('network_card_ip.ini', 'test_project_config.ini', 'config.ini', PROFILE_FILE):
                checked_file(ctx.root, directory / name)
            from src.models.command_checks import FILE_NAME as COMMAND_CHECKS_FILE
            command_checks_path = checked_file(ctx.root, directory / COMMAND_CHECKS_FILE)
            profile = read_project_profile(directory) or {}
            kind = profile.get('test_type', '')
            fields = self._fields(directory, args.get('section', 'all'), authority, remote,
                                  remote and ctx.identity.project_id != authority.remote_project_id,
                                  run_snapshot=version == 'run',
                                  legacy_commands=version == 'run' and not command_checks_path.is_file())
            if profile and args.get('section', 'all') != 'environment':
                fields['项目计划'] = profile['type_config']
            if profile:
                fields['产品型号'] = profile['model']
                fields['软件版本'] = profile['software_version']
            if remote and ctx.identity.project_id not in execution.workspace.remote_projects:
                raise ValueError('项目远程授权已撤销。')
            if manifest(ctx.root, ctx.identity.project_id) != ctx.identity:
                raise ValueError('读取期间项目版本已变化，请重新查询。')
            return dict(项目=ctx.identity.name, 项目ID=ctx.identity.project_id,
                测试类型=WIZARD_DIRECTORY_SUFFIXES.get(kind, '历史项目'), 版本=revision,
                来源={'saved': '已保存版本', 'draft': '磁盘草稿', 'run': '运行快照'}[version],
                **({'运行编号': args['run_id']} if version == 'run' else {}), **fields)

    @staticmethod
    def _fields(directory, section, authority, remote, other_project, *, run_snapshot=False, legacy_commands=False):
        result = {}
        redactor = DiagnosticRedactor()
        if section in ('environment', 'all'):
            path = directory / 'network_card_ip.ini'
            store = ChannelConfigStore(path)
            channels, power = store.load_channels_with_power_bindings()
            bindings = {binding.project_channel: binding for binding in power}
            rows = []
            for channel in channels:
                number = int(channel.section.rsplit('_', 1)[1])
                if authority.peer_capabilities and number not in authority.peer_channels:
                    continue
                # Direct access grants project reads. Another project's saved rows
                # use its own enabled channels; never copy live endpoint authority.
                if remote and (not channel.enabled if other_project else number not in authority.channels):
                    continue
                row = asdict(channel)
                binding = bindings.get(number)
                if binding:
                    row.update(power_com=binding.port, power_channel=binding.physical_channel)
                rows.append(row)
            result['环境配置'] = rows if path.is_file() else '此版本无通道配置文件'
            result['管理地址'] = list(dict.fromkeys(row['device_manage_ip'] for row in rows if row['device_manage_ip']))
            if not remote and path.is_file() and not store.has_independent_power_mapping():
                result['程控电源串口'] = store.load_power_serial_port()
        if section in ('tests', 'all'):
            path = directory / 'test_project_config.ini'
            if path.is_file():
                config = TestItemConfigStore(path).load(required=True)
                redactor.add_secrets((config.telnet.password,))
                telnet = asdict(config.telnet)
                # Free-form login scripts and command arguments may embed credentials.
                result['Telnet'] = {key: telnet[key] for key in ('port', 'timeout', 'only_power_off_on',
                                                                 'telnet_default_on', 'telnet_no_user_password_flag')}
                if legacy_commands:
                    result['兼容命令配置'] = [dict(序号=i, 命令名=item.command.split(maxsplit=1)[0] if item.command.strip() else '',
                                                尝试次数=item.retry_times, 匹配段数=len(item.expected_segments))
                                            for i, item in enumerate(config.order.items, 1)]
                    result['测试项'] = '此快照无新版命令检测清单，实际执行请核对本批日志'
                else:
                    from src.services.command_check_service import load_command_checks
                    rows = load_command_checks(directory)['items']
                    result['测试项'] = [dict(序号=i, 已启用=row['enabled'], 条件数=len(row['conditions']))
                                      for i, row in enumerate(rows, 1)]
                    if run_snapshot:
                        for summary, row in zip(result['测试项'], rows):
                            summary['快照逐项配置次数'] = row['attempts']
                    else:
                        from src.services.property_consistency_config import load_property_settings
                        try:
                            result['重试次数（含首次）'] = load_property_settings(directory)['retry_count']
                        except (OSError, ValueError):
                            result['重试次数（含首次）'] = '检测配置不可用'
                result.update(WiFi=asdict(config.connect_wifi), 项目信息=asdict(config.project_info),
                              命令重试间隔=config.order.command_fail_retry_interval_time)
            else:
                result['测试项'] = '此版本无测试项配置文件'
            path = directory / 'config.ini'
            if path.is_file():
                options = LegacyUiDefaultsStore(path).load()
                result['开关机参数'] = {k: options[k] for k in REQUIRED_OPTIONS if k in options}
                push = MessagePushConfigService(path).load()
                redactor.add_secrets((push['secret'], push['webhook']))
                result['消息推送'] = {k: push[k] for k in ('dingtalk_flag', 'at_all')}
        return scrub_device_credentials(result, redactor)
