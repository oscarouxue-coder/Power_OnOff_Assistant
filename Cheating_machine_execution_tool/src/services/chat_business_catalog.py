"""Product operations offered to conversation routing, intersected with the live registry."""
from functools import lru_cache
import re

from src.models.capabilities import CapabilitySpec, object_schema
from src.services.capability_catalog import business_catalog
from src.services.chat_project_configuration import READ_CONFIG
from src.services.chat_project_management import MANAGEMENT


@lru_cache(maxsize=1)
def product_operations():
    operations = {}
    for row in business_catalog():
        if row['status'] not in ('connected', 'partial'):
            continue
        for key in (row['capability_id'] or '').split(' / '):
            if '.' in key and '*' not in key:
                full, *suffixes = key.split('/')
                operations.setdefault(full, row['name'])
                for suffix in suffixes:
                    operations.setdefault(full.rsplit('.', 1)[0] + '.' + suffix, row['name'])
    operations[READ_CONFIG] = '读取项目环境、通道及测试配置'
    operations['channels.candidates'] = '查看本机通道绑定与配置版本'
    operations.pop('network.rename', None)
    operations['network.project.rename'] = '修改 Windows 网卡名称并同步受影响项目草稿'
    operations['service_aging.monitor'] = '按已保存的计划启动持续供电业务老化'
    operations['service_aging.history.read'] = '分页查看本项目持续供电业务老化批次或观测'
    operations.update({'project.manage.' + op: row[0] for op, row in MANAGEMENT.items()})
    operations['product.business.help'] = '按功能查询本入口可办理的业务与人工确认步骤'
    operations['product.business.handoff'] = '请本机操作员接手指定业务'
    return operations


def routed_products(registry, source='local'):
    labels = product_operations()
    for row in registry.list():
        identifier = row['capability_id']
        if identifier in labels:
            spec = registry.get(identifier)
            if source in spec.sources:
                yield spec, spec.name


PROJECT_ACTIONS = {f'projects.{op}': 'project.manage.' + op for op in MANAGEMENT}
FEATURE_ALIASES = dict(PROJECT_ACTIONS, **{
    'network.rename': 'network.project.rename',
    'service_aging.start': 'service_aging.monitor',
    'config.reload_save': READ_CONFIG + ' / project.manage.save',
    'service_aging.history': 'service_aging.history.read / project.manage.export',
    'channels.list': READ_CONFIG + ' / channels.list',
})
LOCAL_MENUS = {
    'independent_tools': '工作台 → 设备工具',
    'projects': '工作台 → 项目', 'remote': '工作台 → 远程接入设置',
    'service_aging': '项目详情 → 全业务老化', 'history': '项目详情 → 记录与交接 → 任务与日志',
    'ai': '工作台 → Ai助手', 'channels': '项目详情 → 环境配置',
    'config': '项目详情 → 测试项配置', 'notifications': '测试项配置 → 消息推送',
    'serial': '项目详情 → 项目工具 → 串口日志', 'firmware': '项目详情 → 项目工具 → 样机升级',
    'parameters': '项目详情 → 项目工具 → 写样机参数', 'onu': '项目详情 → 项目工具 → ONU注册',
    'dut': '项目详情 → 项目工具 → DUT配置', 'aging': '项目详情 → 开关机测试',
    'jobs': '项目详情 → 记录与交接 → 任务与日志', 'logs': '项目详情 → 记录与交接 → 任务与日志',
    'updates': '工作台 → 检查更新', 'extensions': '工作台 → 受控扩展',
    'ai.profiles': 'Ai助手 → 模型连接…', 'ai.source_ip': 'Ai助手 → 模型连接…',
    'ai.models_test': 'Ai助手 → 模型连接…', 'ai.zcode_connection': 'Ai助手 → 模型连接…',
    'ai.case_confirmation': 'Ai助手 → 案例库',
    'ai.permissions': 'Ai助手 → 会话权限', 'ai.monitor': 'Ai助手 → 监控设置',
    'network': '项目详情 → 环境配置', 'power': '项目详情 → 项目工具 → 自动上/下电',
    'pretest': '项目详情 → 预备测试', 'pipeline': '项目详情 → 全流程',
    'device': '项目详情 → 版本查询',
}


def feature_operations(row):
    key = row['feature_id']
    value = FEATURE_ALIASES.get(key, row['capability_id'] or '')
    ids = []
    for entry in value.split(' / '):
        full, *suffixes = entry.split('/')
        ids.append(full)
        ids.extend(full.rsplit('.', 1)[0] + '.' + suffix for suffix in suffixes)
    return ids


def feature_destination(row):
    key = row['feature_id']
    return LOCAL_MENUS.get(key) or LOCAL_MENUS[key.split('.')[0]]


def conversation_entries(feature, live, source):
    entries = [key for key in feature_operations(feature) if key in live or key in ('cancel_job', 'get_job_status')]
    # These flows predate typed product routing and have their own authorized conversation handlers.
    existing = {'serial.read': 'read_serial_log', 'ai.conversation': '项目对话'}
    if source == 'local':
        existing.update({'serial.send': '/串口', 'serial.directory': '/串口目录',
                         'ai.chat_operator': '/业务目录', 'jobs.local_safe_stop': '/停止任务',
                         'service_aging.channel_evidence': '按 DUT 查询证据',
                         'service_aging.incident_review': '按批次核对掉线'})
    if feature['feature_id'] in existing:
        entries.append(existing[feature['feature_id']])
    return entries


def module_help(text, operations):
    module = next((key for pattern, key in (
        ('ONU|OLT|注册光猫', 'onu'), ('固件|升级', 'firmware'), ('写参|参数表', 'parameters'),
        ('WAN|WiFi|语音|TR069', 'dut'), ('环境配置|通道', 'channels'), ('挂测|开关机', 'aging'),
        ('全业务老化', 'service_aging'), ('项目', 'projects'), ('串口', 'serial'),
        ('通知|推送', 'notifications'), ('任务|历史', 'history')) if re.search(pattern, text, re.I)), '')
    if not module:
        return '这项操作尚未接入当前入口。请说明具体功能，或发送“业务目录”查看可办理的操作及本机位置。'
    features = [row for row in business_catalog() if row['feature_id'].split('.')[0] == module]
    names = [row['name'] for row in features if any(key in operations for key in feature_operations(row))]
    return ('本机入口为' + LOCAL_MENUS[module] + '。' +
            ('当前聊天可办理' + '、'.join(dict.fromkeys(names)) + '，请指明其中一项。' if names else
             '这项业务需要本机操作员在该位置核对。'))


def register_help(execution):
    def lookup(args, auth):
        if auth.source != 'local' and not auth.remote_project_id:
            raise ValueError('请从本机或已授权的项目直连会话查询。')
        live = {spec.capability_id: spec for spec, _ in routed_products(execution.capabilities.registry, auth.source)}
        if auth.peer_capabilities:
            live = {key: value for key, value in live.items() if key in auth.peer_capabilities}
        if args.get('capability'):
            spec = live.get(args['capability'])
            if not spec:
                raise ValueError('该入口或授权范围无法执行此业务。')
            return dict(功能=spec.name, 接口=spec.capability_id, 参数=spec.input_schema, 风险=spec.risk)
        query = args.get('query', '').strip().casefold()
        rows = []
        for feature in business_catalog():
            if query and query not in (feature['name'] + ' ' + feature['feature_id'] + ' ' +
                                       feature_destination(feature)).casefold():
                continue
            entries = conversation_entries(feature, live, auth.source)
            if auth.peer_capabilities:
                entries = [key for key in entries if key in auth.peer_capabilities]
            rows.append(dict(功能ID=feature['feature_id'], 业务=feature['name'], 接口=entries,
                确认='按原任务和授权范围核对' if entries else '由本机操作员在原入口办理',
                本机入口=feature_destination(feature)))
        return dict(业务=rows)
    def handoff(args, auth):
        feature = next((row for row in business_catalog() if row['feature_id'] == args['feature']), None)
        if not feature or not auth.approved or (auth.source != 'local' and
                auth.remote_project_id != execution.context.identity.project_id):
            raise ValueError('请按业务目录中的功能 ID 提交给当前项目的本机操作员。')
        execution.capabilities.emit('[项目业务交接] 本机已接手 · ' + feature['name'] + ' · ' + auth.operation_id[:12])
        return dict(状态='本机已接手，等待原业务结果', 功能=feature['name'], 本机入口=feature_destination(feature),
                    项目=execution.context.identity.name, 请求编号=auth.operation_id)
    execution.capabilities.registry.register(CapabilitySpec('product.business.help', '查阅业务目录',
        '按功能名或模块查看本次入口实际注册的操作及对应的本机入口。',
        object_schema(dict(query=dict(type='string', maxLength=128), capability=dict(type='string', maxLength=160))), lookup))
    execution.capabilities.registry.register(CapabilitySpec('product.business.handoff', '本机接手人工业务',
        '仅在发起人明确要求人工办理时，提交功能 ID 与请求摘要供本机操作员核对。原业务由操作员在对应入口完成。',
        object_schema(dict(feature=dict(type='string', minLength=1, maxLength=160),
                           request=dict(type='string', minLength=1, maxLength=800)), ('feature', 'request')),
        handoff, risk='dangerous', sources=('local', 'dingtalk', 'feishu')))
