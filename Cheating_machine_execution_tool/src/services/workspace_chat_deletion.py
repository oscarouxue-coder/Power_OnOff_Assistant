"""Delete one operator-selected workspace conversation and its linked histories."""
from contextlib import ExitStack, closing
import json
import sqlite3
from time import monotonic

from src.core.host_resource_lock import HostResourceBusy, HostResourceLock
from src.models.project import FORMAT_VERSION, PROJECT_FILE
from src.services.ai_action_service import INCOMPLETE_STATES
from src.services.ai_store import DiagnosticStore
from src.services.project_store import ProjectStore


def _project_database(owner, project, stack):
    host = owner.host
    if project in host._project_closes:
        raise ValueError('关联项目正在关闭，请稍后重试')
    context, opened = host._service._resource_project(project, require_valid_manifest=True)
    if not opened:
        try:
            stack.enter_context(HostResourceLock(['project:' + project], reentrant=False))
        except HostResourceBusy:
            name = context.identity.name if context else '关联项目'
            raise ValueError(name + '正由其他实例使用') from None
    if context is None:
        if project in host._ai_chats:
            raise ValueError('项目 AI 正在收尾')
        return None, None
    descriptor = context.root / PROJECT_FILE
    if descriptor.resolve() != descriptor:
        raise ValueError('项目清单指向其他位置')
    identity = json.loads(descriptor.read_text(encoding='utf-8'))
    if identity.get('project_id') != project or identity.get('format_version') != FORMAT_VERSION:
        raise ValueError('项目身份或格式已变化')
    ProjectStore._validate_paths(context)
    path = context.history / 'ai' / 'diagnostics.sqlite3'
    if path.resolve() != path or not path.is_file():
        raise ValueError(context.identity.name + '的聊天数据库不可用')
    chat = host._ai_chats.get(project)
    if chat:
        if not opened or chat.closing or chat.conversation.shutdown.is_set():
            raise ValueError('项目 AI 正在收尾')
        stack.enter_context(chat.conversation.lock)
        stack.enter_context(chat.store.lock)
    db = stack.enter_context(closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=0.5)))
    db.execute('BEGIN IMMEDIATE')
    return db, chat


def _members(db, root, chat):
    records = {key: json.loads(payload) for key, payload in db.execute('SELECT id, payload FROM chat_sessions')}
    if any(not isinstance(row, dict) or row.get('id') != key for key, row in records.items()):
        raise ValueError('项目聊天记录身份无法核实')
    if root in records and (records[root].get('thread_root') or records[root].get('batch_parent')):
        raise ValueError('关联目标不是项目会话的主记录')
    members = {root}
    while True:
        children = {key for key, r in records.items()
                    if r.get('thread_root') in members or r.get('batch_parent') in members}
        if children <= members:
            break
        members.update(children)
    for sid in members:
        row = records.get(sid, {})
        for child in (row.get('batch_children') or {}).values():
            if child in records and child not in members:
                raise ValueError('项目批量子会话归属无法核实')
        if (row.get('status') in ('处理中', '排队中', '等待操作员批准') or row.get('qt_operator_jobs')
                or row.get('native_dispatch') and row.get('native_terminal') in (None, '', 'unknown')):
            raise ValueError('项目会话仍在处理或等待任务核实')
        if chat and (sid in chat.conversation.running or sid in chat.conversation.executors
                     or chat._intent and chat._intent.origin == sid
                     or chat._authorization and chat._authorization.session == sid
                     or chat.operator_actions.current_review(sid)):
            raise ValueError('项目会话正在回复、确认或后台清理')
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chat_actions'").fetchone():
        for sid in members:
            if any(state in (*INCOMPLETE_STATES, 'unknown') for (state,) in
                   db.execute('SELECT state FROM chat_actions WHERE session_id=?', (sid,))):
                raise ValueError('项目会话仍有待确认或待核实的操作')
    return sorted(members)


def _check_setup(owner, row):
    if not row.get('setup_id'):
        return
    setup = owner.host._power_setup
    if setup and setup.state and setup.state['id'] == row['setup_id']:
        state = setup.state
        if setup.probe or (setup.review and monotonic() <= setup.review['expires']):
            raise ValueError('挂测准备正在处理请求或等待确认')
    else:
        project = row.get('setup_project', '') if row.get('setup_paused') else row.get('project', '')
        state = owner.store.setting('power_setup:' + project, {})
        if state.get('id') != row['setup_id']:
            raise ValueError('无法核实原挂测准备状态')
    if (state.get('start_pending') or state.get('job') and state.get('active', True)
            or any(s.get('status') in ('running', 'unknown') for s in state['steps'])):
        raise ValueError('挂测准备仍有运行中或待核实的任务')


def delete_workspace_record(owner, row):
    """Return unavailable project IDs if deletion was confined to the workspace."""
    root = row['id']
    if root in owner.pending or any(key[0] == root for key in owner.detached):
        raise ValueError('模型正在回复或收尾')
    _check_setup(owner, row)
    links = row.get('links') or {}
    intent = row.get('workspace_delete_members')
    if intent is not None and set(links) != set(intent):
        raise ValueError('待恢复删除的项目范围已变化')
    if links:
        for other in owner._rows():
            if other['id'] != root and any((other.get('links') or {}).get(p) == sid for p, sid in links.items()):
                raise ValueError('项目聊天同时关联了其他全局会话')
    targets = {}
    unavailable = []
    with ExitStack() as stack:
        for project, sid in sorted(links.items()):
            db, chat = _project_database(owner, project, stack)
            if db is None:
                if intent is not None:
                    raise ValueError('关联项目目录不可用，恢复原项目后重试')
                unavailable.append(project)
                continue
            members = _members(db, sid, chat)
            if intent is not None:
                frozen = intent[project]
                if (not isinstance(frozen, list) or not set(members) <= set(frozen) or sid not in frozen
                        or any(db.execute('SELECT 1 FROM chat_sessions WHERE id=?', (key,)).fetchone()
                               for key in set(frozen).difference(members))):
                    raise ValueError('待恢复删除的项目会话范围已变化')
                members = frozen
            targets[project] = (db, chat, members)
        if unavailable:
            # Keep every project's transcript intact, including reachable siblings.
            targets.clear()
        for db, chat, members in targets.values():
            DiagnosticStore.delete_chat_rows(db, members, legacy=chat is None)
            db.executemany("DELETE FROM settings WHERE name GLOB 'ai_active_session:*' AND payload=?",
                           [(json.dumps(identifier),) for identifier in members])
        if targets and intent is None:
            owner.store.update_chat(root, workspace_delete_members={p: v[2] for p, v in targets.items()})
        for db, _, _ in targets.values():
            db.commit()
        with owner.store.lock, owner.store.db as db:
            db.execute('BEGIN IMMEDIATE')
            DiagnosticStore.delete_chat_rows(db, (root,))
            db.execute("DELETE FROM settings WHERE (name IN ('workspace_chat_selected',"
                       "'workspace_chat_last_unbound','workspace_chat_setup_owner') OR "
                       "name GLOB 'workspace_chat_last:*') AND payload=?", (json.dumps(root),))
    if owner.selected == root:
        owner.selected = ''
    if owner.setup_owner == root:
        owner.setup_owner = ''
    for _, chat, members in targets.values():
        if chat:
            chat.finish_workspace_deletion(members)
    return tuple(unavailable)
