"""Reviewed project commands submitted to the owner of the project lifecycle."""
from pathlib import Path

from src.models.capabilities import CapabilitySpec, fingerprint, object_schema
from src.services.chat_project_configuration import TEXT, manifest


DESTINATION = dict(type='string', minLength=1, maxLength=2048)
MANAGEMENT = {
    'list': ('列出可访问项目', {}, ()),
    'create': ('新建测试项目', dict(directory=DESTINATION, name=TEXT,
                                test_type=dict(type='string', enum=['power_cycle', 'service_aging'])),
               ('directory', 'name', 'test_type')),
    'open': ('打开最近项目', dict(project=TEXT), ('project',)),
    'import': ('备份并导入旧项目配置及历史', dict(source=DESTINATION, directory=DESTINATION, name=TEXT),
               ('source', 'directory', 'name')),
    'forget': ('移除当前项目的最近记录', {}, ()),
    'save': ('保存当前项目磁盘草稿', {}, ()),
    'rename': ('重命名当前项目', dict(name=TEXT), ('name',)),
    'duplicate': ('另存当前项目', dict(directory=DESTINATION), ('directory',)),
    'close': ('关闭当前项目', dict(draft=dict(type='string', enum=['save', 'discard'])), ()),
    'export': ('导出业务老化批次记录', dict(job_id=TEXT, destination=DESTINATION), ('job_id', 'destination')),
}
LOCAL_REVIEW = frozenset(('open', 'create', 'duplicate', 'export', 'import'))


class ChatProjectManagement:
    def __init__(self, execution):
        self.execution = execution
        for op, (label, fields, required) in MANAGEMENT.items():
            execution.capabilities.registry.register(CapabilitySpec('project.manage.' + op, label, label,
                object_schema(fields, required), lambda args, auth, op=op: self.execute(op, args, auth),
                risk='read' if op == 'list' else 'dangerous', sources=('local', 'dingtalk', 'feishu'),
                resource_scope=(lambda args, op=op: self.location_scope(op, args)) if op in LOCAL_REVIEW else None))

    def recent_target(self, name):
        entries = [row for row in self.execution.workspace.recent if name in (row.get('project_id'), row.get('name'))]
        if len(entries) != 1:
            raise ValueError('请用最近项目列表中的唯一项目 ID 指定目标。')
        path = Path(entries[0]['path'])
        return path, manifest(path, entries[0]['project_id'])

    def location_scope(self, op, args):
        values = dict(业务=MANAGEMENT[op][0], 项目ID=self.execution.context.identity.project_id)
        if op == 'open':
            path, identity = self.recent_target(args['project'])
            values.update(目标项目=identity.project_id, 目标版本=identity.revision)
        else:
            path = Path(args.get('directory') or args['destination'])
            if not path.is_absolute():
                raise ValueError('请提供本机绝对路径供操作员核对。')
        values['路径'] = str(path.resolve())
        if op == 'import':
            source = Path(args['source'])
            if not source.is_absolute() or not source.is_dir():
                raise ValueError('请提供要备份并导入的本机旧配置目录。')
            values['导入来源'] = str(source.resolve())
        return dict(values, id='project-location:' + fingerprint(values))

    def execute(self, op, args, authority):
        ex = self.execution
        key = ex.context.identity.project_id
        if authority.source != 'local' and authority.remote_project_id != key:
            raise ValueError('请从已授权的项目直连会话发起。')
        if op == 'list':
            with ex.workspace.projects.lock:
                opened = {row['project_id']: row for row in ex.workspace.list_projects()}
                rows = {row['project_id']: row for row in ex.workspace.recent}
                rows.update(opened)
                return dict(items=[dict(名称=row['name'], 项目ID=key, 状态='已打开' if key in opened else '最近项目',
                                        版本=row.get('revision', '')) for key, row in rows.items()
                                   if authority.source == 'local' or key in ex.workspace.remote_projects])
        if not authority.approved:
            raise ValueError('请先核对本次项目管理操作并明确批准。')
        if ex.closing or ex.workspace_close_requested() or key not in ex.workspace.projects.opened:
            raise ValueError('项目正在关闭或身份已变化。')
        command, values = op, (key,)
        if op == 'open':
            values = (self.recent_target(args['project'])[0],)
        elif op == 'create':
            command = 'wizard_create'
            values = (Path(args['directory']), args['name'], dict(test_type=args['test_type']))
        elif op == 'import':
            command = 'import_legacy'
            values = (Path(args['source']), Path(args['directory']), args['name'])
        elif op == 'forget':
            command = 'forget_recent'
        elif op == 'rename':
            values += (args['name'],)
        elif op == 'duplicate':
            values += (Path(args['directory']),)
        elif op == 'close':
            values += (args.get('draft', ''),)
        elif op == 'export':
            from src.services.service_aging import ServiceAging
            count = ServiceAging(ex.context).export_history(args['job_id'], Path(args['destination']))
            return dict(导出记录=count, 位置=args['destination'])
        return ex.chat_workspace_command(command, values, authority)
