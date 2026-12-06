"""Local credential reuse and an explicitly requested project configuration save."""
from configparser import ConfigParser
from dataclasses import asdict, replace
from io import StringIO
import re

from line_check_assistant.config_store import ChannelConfigStore
from line_check_assistant.test_item_config_store import TestItemConfigStore
from src.models.capabilities import CapabilityError, fingerprint
from src.services.chat_project_configuration import ChatProjectConfiguration, checked_file
from src.services.version_connection_inputs import ENDPOINTS


def source_reference(text, current=''):
    if (not re.search(r'同一台|同一部|同一设备|同一臺', text)
            or re.search(r'不是|并非|是不是|是否|可能|如果|假如|不确定|吗|[?？]', text)):
        return ()
    found = re.findall(r'《([^》\n]+)》\s*(?:的\s*)?(?:DUT|通道)\s*0*(\d+)', text, re.I)
    sources = {(name, int(n)) for name, n in found if name != current}
    return next(iter(sources)) if len(sources) == 1 else ()


def source_login(owner, req, reference):
    execution = owner.execution
    project, number = reference
    remote = req.authority.source in ('dingtalk', 'feishu')
    with execution.workspace.projects.lock:
        ctx, _ = ChatProjectConfiguration(execution, register=False)._resolve({'project': project}, remote)
        if ctx.identity.project_id == execution.context.identity.project_id:
            raise ValueError('请选择另一项目')
        if remote:
            provider = getattr(owner, 'gateway', None) if req.source.get('gateway_instance_id') else owner
            permit = getattr(provider, 'input_source_allowed', None)
            if not permit or not permit(ctx.identity.project_id, req.source, number):
                raise ValueError('来源项目未授权')
        directory = ctx.saved_root / 'Auto_power_on_off_tool/config'
        channels = ChannelConfigStore(checked_file(ctx.root, directory / 'network_card_ip.ini')).load()
        result = [c for c in channels if c.enabled and c.section == f'channel_{number}']
        if len(result) != 1:
            raise ValueError('来源通道无效')
        login = TestItemConfigStore(checked_file(ctx.root, directory / 'test_project_config.ini')).load(required=True).telnet
        if not login.user or not login.password:
            raise ValueError('来源项目缺少登录资料')
        binding = fingerprint([ctx.identity.project_id, asdict(result[0]), login.user, login.password])
        if req.reuse == reference and req.reuse_binding and binding != req.reuse_binding:
            raise ValueError('原来源通道或登录资料已变化')
        req.reuse_binding = binding
        return login


def remember_inputs(owner, req, authority):
    from src.services.qt_configuration_service import QtConfigurationService
    execution = owner.execution
    ctx, workspace = execution.context, execution.workspace
    if authority.source != 'local':
        if authority.remote_project_id != ctx.identity.project_id or not owner.project_business_authorized(
                req.source, owner.store.chat(req.session)):
            raise CapabilityError('project_forbidden', '当前身份没有保存该项目的权限。')
        if authority.peer_capabilities:
            needed = {'configuration.telnet.patch' if n == 0 else 'channels.configure' for n, _ in req.overrides}
            if not needed <= set(authority.peer_capabilities):
                raise CapabilityError('source_forbidden', '当前对端授权只允许本次使用，请在本机保存项目配置。')
    workspace.guard_project_workers(ctx)
    service = execution.capabilities
    holder = 'chat-input-save:' + req.token
    service.resources.acquire(holder, ('device-business', 'configuration'))
    uncertain = False
    try:
        with ChannelConfigStore(ctx.config_dir / 'network_card_ip.ini').transaction(), workspace.projects.lock:
            workspace.projects._validate_paths(ctx)
            if (execution.editor_open or getattr(execution.channel_editor, 'opened', False)
                    or workspace.projects.dirty(ctx)):
                raise CapabilityError('configuration_changed', '项目有正在编辑或尚未保存的配置，请核对后再保存。')
            if execution._binding() != req.save_binding:
                raise CapabilityError('configuration_changed', '确认后项目配置已变化，本次填写未写入。')
            writes, backups = {}, {}
            from src.services.qt_channel_configuration import channel_environment, profile_with_environment
            from src.services.project_profile_store import PROFILE_FILE, read_project_profile, write_project_profile
            profile = read_project_profile(ctx.config_dir) if any(n for n, _ in req.overrides) else None
            before = channel_environment(ctx.config_dir) if profile else None
            for (number, key), value in req.overrides.items():
                path = ctx.config_dir / ('network_card_ip.ini' if number else 'test_project_config.ini')
                if path not in writes:
                    backups[path] = path.read_bytes()
                    parser = ConfigParser(interpolation=None)
                    parser.optionxform = str
                    parser.read_string(backups[path].decode('utf-8-sig'))
                    writes[path] = parser
                section = f'channel_{number}' if number else 'telnet'
                if not writes[path].has_section(section):
                    if number:
                        raise CapabilityError('target_changed', '保存前原通道已变化，请重新核对。')
                    writes[path].add_section(section)
                writes[path].set(section, ENDPOINTS.get(key, key), value)
            replaced = []
            revision = ctx.identity.revision
            try:
                for path, parser in writes.items():
                    stream = StringIO()
                    parser.write(stream)
                    QtConfigurationService._replace(path, stream.getvalue().encode('utf-8'))
                    replaced.append(path)
                if profile:
                    path = ctx.config_dir / PROFILE_FILE
                    backups[path] = path.read_bytes()
                    after = channel_environment(ctx.config_dir)
                    write_project_profile(ctx.config_dir, profile_with_environment(profile, after, before=before))
                    replaced.append(path)
                workspace.projects.save(ctx)
            except Exception:
                if ctx.identity.revision != revision:
                    uncertain = True
                    raise CapabilityError('configuration_save_failed', '配置版本已写入，请核对项目保存状态。') from None
                for path in reversed(replaced):
                    try:
                        QtConfigurationService._replace(path, backups[path])
                    except OSError:
                        uncertain = True
                raise CapabilityError('configuration_save_failed', '保存未完成，请核对当前项目配置。') from None
        owner.emit('[Ai助手] 已按操作员选择保存当前项目的连接资料。')
    finally:
        service.resources.release(holder, uncertain=uncertain)
    values = req.overrides
    endpoints = tuple((n, values.get((n, 'bind_ip'), ip), values.get((n, 'device_host'), host), port)
                      for n, ip, host, port in authority.target_endpoints)
    return replace(authority, target_endpoints=endpoints)
