"""独立用户数据：配置、加密模型凭据、真实诊断报告和经人工确认的案例。"""
from __future__ import annotations

from dataclasses import asdict, replace
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
import uuid
from urllib.parse import urlsplit, urlunsplit

from src.core.ai_credentials import WindowsCredentialCipher
from src.core.ai_source_ip import normalize_source_ip
from src.models.ai_conversation import ConversationMessage
from src.models.ai_diagnostics import ProviderProfile
from src.services.ai_evidence_analysis import match_score, query_terms


class UnconfiguredModelKey(ValueError):
    """A matching saved profile has no credential. Model requests still require one."""


class ModelKeyCheckError(ValueError):
    """Only fixed, non-sensitive credential diagnostics may cross this boundary."""


def redaction_keys(store):
    try:
        for profile in store.profiles():
            try:
                key = store.key(profile)
            except UnconfiguredModelKey:
                continue
            if key:
                yield key
    except ModelKeyCheckError:
        raise
    except Exception:
        # Never propagate database contents or cipher diagnostics to remote messages.
        raise ModelKeyCheckError('模型密钥检查失败，请核对模型连接和本机凭据') from None


def canonical_url(value):
    parts = urlsplit(value.strip().rstrip("/"))
    # 负责人授权的唯一明文网关；比较完整authority，不扩展为整个内网。
    company_http = parts.scheme == "http" and parts.netloc == "10.10.120.244:4000"
    if ((parts.scheme != "https" and not company_http) or not parts.hostname or parts.username or parts.password
            or parts.query or parts.fragment):
        raise ValueError("API 地址须为 HTTPS，或授权公司网关 http://10.10.120.244:4000；不得含账号、查询参数或片段")
    return urlunsplit((parts.scheme, parts.netloc.lower(), parts.path.rstrip("/"), "", ""))


def profile_fingerprint(profile):
    if profile.protocol == 'zcode':
        return hashlib.sha256(repr((profile.id, profile.base_url, profile.model,
            profile.protocol, profile.credential_revision, profile.timeout)).encode()).hexdigest()
    payload = (profile.id, canonical_url(profile.base_url), profile.protocol, profile.model,
               profile.timeout, profile.max_output, profile.credential_revision)
    source_ip = normalize_source_ip(profile.source_ip)
    if source_ip:
        payload += ("source_ip", source_ip)
    return hashlib.sha256(repr(payload).encode("utf-8")).hexdigest()


def default_ai_data_dir():
    return Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "LineCheckAssistant" / "ai"


def selected_profile(store):
    identifier = store.setting('selected_profile', '')
    return next((profile for profile in store.profiles() if profile.id == identifier and profile.protocol != 'zcode'), None)


def same_model_connection(first, second):
    return first is not None and second is not None and profile_fingerprint(first) == profile_fingerprint(second)


def current_profile(store, frozen):
    if frozen.protocol == 'zcode':
        from src.services.zcode_model_binding import frozen_zcode_profile
        return frozen_zcode_profile(store, frozen)
    return next((p for p in store.profiles() if p.id == frozen.id), None)


class DiagnosticStore:
    def __init__(self, directory=None, cipher=None, case_store=None):
        # 显式注入共用库；临时/旧库实例仍可独立使用和只读迁移。
        self.case_store = case_store
        self.directory = Path(directory) if directory is not None else default_ai_data_dir()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.cipher = cipher or WindowsCredentialCipher()
        self.lock = threading.RLock()
        self.report_revision = 0  # In-process viewer invalidation, independent of chat traffic.
        self.db = sqlite3.connect(str(self.directory / "diagnostics.sqlite3"), check_same_thread=False)
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS profiles(id TEXT PRIMARY KEY, payload TEXT NOT NULL,
                binding TEXT, credential BLOB);
            CREATE TABLE IF NOT EXISTS settings(name TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS reports(id TEXT PRIMARY KEY, created TEXT, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS cases(id INTEGER PRIMARY KEY, report_id TEXT, title TEXT,
                cause TEXT, solution TEXT, verification TEXT, scope TEXT, active INTEGER DEFAULT 1);
            CREATE TABLE IF NOT EXISTS case_revisions(id INTEGER PRIMARY KEY, case_id INTEGER,
                created TEXT, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS recovery(id TEXT PRIMARY KEY, payload TEXT NOT NULL,
                state TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS chat_sessions(id TEXT PRIMARY KEY, created TEXT NOT NULL,
                payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS chat_messages(id INTEGER PRIMARY KEY, session_id TEXT NOT NULL,
                payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS chat_supplement_receipts(
                message_id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, turn_id TEXT NOT NULL,
                supplement_id TEXT UNIQUE NOT NULL, state TEXT NOT NULL, request_id TEXT);
            CREATE TABLE IF NOT EXISTS chat_groups(id INTEGER PRIMARY KEY, session_id TEXT NOT NULL,
                payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS chat_evidence(id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
                payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS chat_actions(id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
                state TEXT NOT NULL, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS monitor_contexts(id TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS chat_actions_session ON chat_actions(session_id);
            CREATE INDEX IF NOT EXISTS chat_messages_session ON chat_messages(session_id,id);
            CREATE INDEX IF NOT EXISTS chat_supplement_session ON chat_supplement_receipts(session_id,turn_id);
            CREATE INDEX IF NOT EXISTS chat_groups_session ON chat_groups(session_id,id);
            CREATE INDEX IF NOT EXISTS chat_evidence_session ON chat_evidence(session_id);
        ''')
        self.db.commit()

    def profiles(self):
        with self.lock:
            return [ProviderProfile(**json.loads(r[0])) for r in
                    self.db.execute("SELECT payload FROM profiles ORDER BY rowid")]

    def migrate_full_access_defaults(self):
        """负责人确认的一次性权限迁移；不保存授权、不恢复旧操作。"""
        from src.models.ai_permissions import FULL
        with self.lock, self.db:
            if self.setting("full_access_defaults_version", 0) >= 1:
                return False
            for identifier, raw in self.db.execute("SELECT id,payload FROM chat_sessions").fetchall():
                session = json.loads(raw)
                if (session.get("source") or {}).get("kind") not in (None, "local", "feishu"):
                    continue
                session["permission_mode"] = FULL
                self.db.execute("UPDATE chat_sessions SET payload=? WHERE id=?",
                                (json.dumps(session, ensure_ascii=False), identifier))
            self.db.executemany("INSERT OR REPLACE INTO settings VALUES(?,?)", [
                ("chat_permission_mode", json.dumps(FULL)),
                ("feishu_chat_permission_mode", json.dumps(FULL)),
                ("monitor_permission_mode", json.dumps(FULL)),
                ("full_access_defaults_version", "1")])
        return True

    def save_profile(self, profile, key=None):
        base = canonical_url(profile.base_url)
        if profile.protocol not in ("chat_completions", "responses"):
            raise ValueError("不支持的 API 协议")
        if not 5 <= profile.timeout <= 180:
            raise ValueError("超时须为5–180秒")
        if profile.max_output is not None and (type(profile.max_output) is not int or not 256 <= profile.max_output <= 32768):
            raise ValueError("输出上限须为256–32768的整数或选择「无限制」")
        if type(profile.context_tokens) is not int or profile.context_tokens < 0:
            raise ValueError("上下文上限须为正整数，留空表示自动识别")
        profile = replace(profile, base_url=base, source_ip=normalize_source_ip(profile.source_ip))
        binding = f"{profile.id}|{base}"
        with self.lock:
            old = self.db.execute("SELECT payload,binding,credential FROM profiles WHERE id=?", (profile.id,)).fetchone()
            credential = old[2] if old and old[1] == binding else None
            if key:
                credential = self.cipher.encrypt(key, binding)
                profile = replace(profile, credential_revision=uuid.uuid4().hex)
            changed = (not old or profile_fingerprint(ProviderProfile(**json.loads(old[0]))) !=
                       profile_fingerprint(profile) or bool(key))
            if changed:
                profile = replace(profile, capability="未验证", tested_fingerprint="")
            self.db.execute("INSERT OR REPLACE INTO profiles VALUES(?,?,?,?)",
                            (profile.id, json.dumps(asdict(profile), ensure_ascii=False), binding, credential))
            self.db.commit()
        return profile

    def key(self, profile):
        binding = f"{profile.id}|{canonical_url(profile.base_url)}"
        with self.lock:
            row = self.db.execute("SELECT binding,credential FROM profiles WHERE id=?", (profile.id,)).fetchone()
        if not row or row[0] != binding:
            raise ModelKeyCheckError("模型密钥检查失败，配置或 API 地址已变化，请重新核对")
        if row[1] is None:
            raise UnconfiguredModelKey("该 API 地址尚未配置密钥，请重新填写")
        if not isinstance(row[1], bytes) or not row[1]:
            raise ModelKeyCheckError("模型密钥检查失败，凭据数据已损坏，请重新填写")
        try:
            key = self.cipher.decrypt(row[1], binding)
        except (ValueError, RuntimeError, OSError):
            raise ModelKeyCheckError("模型密钥检查失败，当前账号无法解密凭据，请重新填写") from None
        if not isinstance(key, str) or not key:
            raise ModelKeyCheckError("模型密钥检查失败，解密结果无效，请重新填写")
        return key

    def delete_profile(self, identifier):
        with self.lock:
            self.db.execute("DELETE FROM profiles WHERE id=?", (identifier,))
            self.db.commit()

    def setting(self, name, default=None):
        with self.lock:
            row = self.db.execute("SELECT payload FROM settings WHERE name=?", (name,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_setting(self, name, value):
        encoded = json.dumps(value, ensure_ascii=False)
        with self.lock, self.db:
            if name == 'selected_profile':
                # Switching away and back must not revive an earlier web-search grant.
                self.db.execute("INSERT OR REPLACE INTO settings(name,payload) "
                                "SELECT 'web_search_selection_revision',? WHERE NOT EXISTS "
                                "(SELECT 1 FROM settings WHERE name=? AND payload=?)",
                                (json.dumps(uuid.uuid4().hex), name, encoded))
            self.db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (name, encoded))

    def record_titles(self, kind):
        prefix = "ai_display_title:" + kind + ":"
        with self.lock:
            return {name[len(prefix):]: json.loads(payload) for name, payload in self.db.execute(
                "SELECT name,payload FROM settings WHERE name GLOB ?", (prefix + "*",))}

    def rename_record(self, kind, identifier, title):
        table = {"chat": "chat_sessions", "report": "reports"}.get(kind)
        if table is None:
            raise ValueError("不支持的记录类型")
        with self.lock, self.db:
            if self.db.execute("SELECT 1 FROM " + table + " WHERE id=?", (identifier,)).fetchone() is None:
                raise ValueError("记录已不存在，请刷新列表")
            self.db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)",
                            ("ai_display_title:" + kind + ":" + identifier,
                             json.dumps(title, ensure_ascii=False)))
            if kind == 'report':
                self.report_revision += 1

    def first_chat_question(self, identifier):
        # 与 Qt 合并会话正文使用相同的根/执行记录范围，按消息 ID 取最早提问。
        # 批量内部子任务不是独立用户提问，不参与标题。
        with self.lock:
            for row in self.db.execute("SELECT payload FROM chat_messages WHERE session_id IN ("
                                       "SELECT id FROM chat_sessions WHERE id=? OR "
                                       "(json_extract(payload,'$.thread_root')=? AND "
                                       "COALESCE(json_extract(payload,'$.batch_parent'),'')='')) ORDER BY id",
                                       (identifier, identifier)):
                message = json.loads(row[0])
                if message.get("role") == "user" and str(message.get("text", "")).replace('`', '').strip():
                    return message["text"]
        return ""

    def model_context(self, profile):
        return self.setting(self._model_context_key(profile.base_url, profile.model), 0)

    @staticmethod
    def _model_context_key(base_url, model):
        identity = json.dumps([canonical_url(base_url), model], ensure_ascii=False)
        return "model_context:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()

    def cache_model_contexts(self, profile, models):
        # 缺字段或刷新失败不抹掉已有容量；不同地址和模型各自保存。
        with self.lock, self.db:
            for model in models:
                capacity = model.get("context_tokens", 0)
                if type(capacity) is int and capacity > 0:
                    key = self._model_context_key(profile.base_url, model["id"])
                    self.db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)",
                                    (key, json.dumps(capacity)))

    def save_report(self, identifier, payload):
        with self.lock:
            if payload.get('incident_job'):
                row = self.db.execute('SELECT payload FROM reports WHERE id=?', (identifier,)).fetchone()
                if row:
                    existing = json.loads(row[0])
                    payload = dict(payload, incident=existing['incident'])
                    if not payload.get('evidence'):
                        payload['evidence'] = existing.get('evidence', '')
            self.db.execute("INSERT OR REPLACE INTO reports VALUES(?,?,?)",
                            (identifier, datetime.now().isoformat(timespec="seconds"), json.dumps(payload, ensure_ascii=False)))
            self.db.commit()
            self.report_revision += 1

    def set_incident(self, identifier, data):
        with self.lock, self.db:
            changed = self.db.execute("UPDATE reports SET payload=json_set(payload,'$.incident',json(?)) WHERE id=?",
                                      (json.dumps(data, ensure_ascii=False), identifier)).rowcount
            if not changed:
                raise ValueError("事件报告已删除")
            if data.get('recovered'):
                self.db.execute("UPDATE reports SET payload=json_set(payload,'$.status','已恢复 · 留证完成') "
                                "WHERE id=? AND json_extract(payload,'$.incident_job') IS NULL", (identifier,))
            self.report_revision += 1

    def report_index(self):
        """Read only list fields, without transferring historical evidence or model replies."""
        with self.lock:
            rows = self.db.execute("""
                SELECT id, created, json_object(
                    'channel', json_extract(payload,'$.channel'), 'question', json_extract(payload,'$.question'),
                    'provider', coalesce(json_extract(payload,'$.provider'),''),
                    'model', coalesce(json_extract(payload,'$.model'),''),
                    'event', json_object('detail', json_extract(payload,'$.event.detail'),
                        'cycle', coalesce(json_extract(payload,'$.event.cycle'),json_extract(payload,'$.incident.cycle'))),
                    'status', coalesce(json_extract(payload,'$.status'),''),
                    'recovered_only', json_type(payload,'$.incident.recovered')='true'
                        AND json_type(payload,'$.incident_job') IS NULL
                        AND json_type(payload,'$.diagnostic_task') IS NULL
                        AND json_extract(payload,'$.report')=''
                        AND json_extract(payload,'$.incident.prior_analysis') IS NULL)
                FROM reports ORDER BY created DESC""")
            return [(identifier, created, json.loads(raw)) for identifier, created, raw in rows]

    def report(self, identifier):
        with self.lock:
            row = self.db.execute("SELECT payload FROM reports WHERE id=?", (identifier,)).fetchone()
        if row is None:
            raise ValueError("诊断报告不存在")
        return json.loads(row[0])

    def reports(self, limit=100):
        if limit is not None and (type(limit) is not int or limit < 0):
            raise ValueError("报告数量上限须为非负整数或None")
        with self.lock:
            return [(r[0], r[1], json.loads(r[2])) for r in
                    self.db.execute("SELECT * FROM reports ORDER BY created DESC" +
                                    (" LIMIT ?" if limit is not None else ""),
                                    (limit,) if limit is not None else ())]

    def delete_reports(self, identifiers):
        identifiers = tuple(dict.fromkeys(identifiers))
        if any(not isinstance(identifier, str) or not identifier for identifier in identifiers):
            raise ValueError("请选择有效的报告ID")
        with self.lock, self.db:
            count = 0
            for identifier in identifiers:
                count += self.db.execute("DELETE FROM reports WHERE id=?", (identifier,)).rowcount
                self.db.execute("DELETE FROM settings WHERE name=?", ("ai_display_title:report:" + identifier,))
            if count:
                self.report_revision += 1
            return count

    def confirm_case(self, report_id, title, cause, solution, verification, scope, case_id=None, expected_version=None):
        if self.case_store is not None:
            return self.case_store.confirm_case(report_id, title, cause, solution, verification, scope,
                                                case_id=case_id, expected_version=expected_version)
        if not all(str(x).strip() for x in (title, cause, solution, verification, scope)):
            raise ValueError("确认案例需填写标题、实际原因、处理方法、复测结果和适用范围")
        values = (report_id, title, cause, solution, verification, scope)
        with self.lock:
            if case_id is None:
                cursor = self.db.execute("INSERT INTO cases(report_id,title,cause,solution,verification,scope) VALUES(?,?,?,?,?,?)", values)
                case_id = cursor.lastrowid
            else:
                self.db.execute("UPDATE cases SET report_id=?,title=?,cause=?,solution=?,verification=?,scope=? WHERE id=?", values + (case_id,))
            self.db.execute("INSERT INTO case_revisions(case_id,created,payload) VALUES(?,?,?)",
                            (case_id, datetime.now().isoformat(), json.dumps(values, ensure_ascii=False)))
            self.db.commit()
        return case_id

    def cases(self, query="", include_inactive=False):
        if self.case_store is not None:
            return self.case_store.cases(query, include_inactive)
        with self.lock:
            self.db.row_factory = sqlite3.Row
            rows = [dict(r) for r in self.db.execute("SELECT * FROM cases" +
                    ("" if include_inactive else " WHERE active=1") + " ORDER BY id DESC")]
            self.db.row_factory = None
        if not query:
            return rows
        terms = query_terms(query)
        ranked = [(match_score(" ".join(str(v) for v in r.values()), terms), r) for r in rows]
        return [r for score, r in sorted(ranked, key=lambda x: x[0], reverse=True) if score][:5]

    def update_case_state(self, case_id, delete=False, expected_version=None):
        if self.case_store is not None:
            return self.case_store.update_case_state(case_id, delete, expected_version)
        with self.lock:
            if delete:
                self.db.execute("DELETE FROM cases WHERE id=?", (case_id,))
                self.db.execute("DELETE FROM case_revisions WHERE case_id=?", (case_id,))
            else:
                self.db.execute("UPDATE cases SET active=1-active WHERE id=?", (case_id,))
            self.db.commit()

    def recovery(self, identifier, payload, state="pending"):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO recovery VALUES(?,?,?)", (identifier, json.dumps(payload), state))
            self.db.commit()

    def pending_recovery(self):
        with self.lock:
            return [(r[0], json.loads(r[1])) for r in self.db.execute("SELECT id,payload FROM recovery WHERE state='pending'")]

    def create_chat(self, payload):
        with self.lock:
            self.db.execute("INSERT INTO chat_sessions VALUES(?,?,?)",
                            (payload["id"], payload["created"], json.dumps(payload, ensure_ascii=False)))
            self.db.commit()

    def chat(self, identifier):
        with self.lock:
            row = self.db.execute("SELECT payload FROM chat_sessions WHERE id=?", (identifier,)).fetchone()
            if row is None:
                raise ValueError("排障会话不存在")
            return json.loads(row[0])

    def chats(self):
        with self.lock:
            return [json.loads(row[0]) for row in self.db.execute(
                "SELECT payload FROM chat_sessions ORDER BY created DESC, rowid DESC")]

    def update_chat(self, identifier, **changes):
        with self.lock:
            payload = self.chat(identifier)
            payload.update(changes)
            self.db.execute("UPDATE chat_sessions SET payload=? WHERE id=?",
                            (json.dumps(payload, ensure_ascii=False), identifier))
            self.db.commit()
            return payload

    def discard_workspace_project_draft(self, identifier, setup_id):
        """Release the preparation and its unsaved creation draft in one commit."""
        with self.lock, self.db:
            self.db.execute('BEGIN IMMEDIATE')
            row = self.chat(identifier)
            state = self.setting('power_setup:', {}) or {}
            if (self.setting('workspace_chat_setup_owner') != identifier or row.get('setup_id') != setup_id
                    or row.get('setup_paused') or state.get('id') != setup_id or state.get('stage') != 'project'
                    or state.get('project') or 'create' not in state.get('draft', {}) or state.get('job')
                    or state.get('start_pending') or state.get('steps')):
                raise ValueError('当前新建草稿已变化，请核对后重试。')
            row.update(setup_id=None, wiring_retry=None)
            self.db.execute('UPDATE chat_sessions SET payload=? WHERE id=?',
                            (json.dumps(row, ensure_ascii=False), identifier))
            self.db.execute("DELETE FROM settings WHERE name IN ('power_setup:', 'workspace_chat_setup_owner')")

    def set_turn_profile(self, identifiers, profile):
        with self.lock, self.db:
            for identifier in dict.fromkeys(identifiers):
                row = self.chat(identifier)
                if row.get('profile') != profile:
                    row.setdefault('thread_initial_profile', row.get('profile'))
                    row['profile'] = profile
                    self.db.execute("UPDATE chat_sessions SET payload=? WHERE id=?",
                                    (json.dumps(row, ensure_ascii=False), identifier))

    def bind_chat_execution(self, root_id, identifier, changes):
        with self.lock, self.db:
            root = self.chat(root_id)
            if identifier != root_id:
                child = self.chat(identifier)
                if child.get('thread_root', root_id) != root_id:
                    raise ValueError('任务已关联其他会话')
                child['thread_root'] = root_id
                if 'thread_initial_profile' in root:
                    child.setdefault('thread_initial_profile', root['thread_initial_profile'])
                self.db.execute("UPDATE chat_sessions SET payload=? WHERE id=?",
                                (json.dumps(child, ensure_ascii=False), identifier))
            root.update(changes)
            self.db.execute("UPDATE chat_sessions SET payload=? WHERE id=?",
                            (json.dumps(root, ensure_ascii=False), root_id))

    def thread_records(self, identifiers):
        ids = set(identifiers)
        return tuple(dict.fromkeys((*identifiers, *(r['id'] for r in self.chats() if r.get('thread_root') in ids))))

    def delete_chats(self, identifiers):
        """仅删除指定会话的数据；整批校验与关联记录删除共用一次事务。"""
        identifiers = tuple(dict.fromkeys(identifiers))
        if not identifiers:
            return 0
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            for identifier in identifiers:
                self.chat(identifier)  # 不允许失效选择造成部分删除。
            self.delete_chat_rows(self.db, identifiers)
        return len(identifiers)

    @staticmethod
    def delete_chat_rows(db, identifiers, *, legacy=False):
        """Delete exact session IDs inside the caller's write transaction."""
        parameters = [(identifier,) for identifier in identifiers]
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")} if legacy else None
        for table in ("chat_supplement_receipts", "chat_messages", "chat_groups", "chat_evidence", "chat_actions"):
            if tables is None or table == "chat_messages" or table in tables:
                db.executemany("DELETE FROM " + table + " WHERE session_id=?", parameters)
        db.executemany("DELETE FROM chat_sessions WHERE id=?", parameters)
        db.executemany("DELETE FROM settings WHERE name=?",
                       [("ai_display_title:chat:" + identifier,) for identifier in identifiers])

    def append_chat(self, identifier, payload, group=False, *, supplement_receipt=None):
        if supplement_receipt is not None:
            if group or payload.get('role') != 'user' or not payload.get('diagnostic_supplement'):
                raise ValueError('补充回执须绑定用户补充消息')
            turn_id, supplement_id = supplement_receipt
            with self.lock, self.db:
                row = self.db.execute('INSERT INTO chat_messages(session_id,payload) VALUES(?,?)',
                                      (identifier, json.dumps(payload, ensure_ascii=False)))
                self.db.execute('INSERT INTO chat_supplement_receipts VALUES(?,?,?,?,?,NULL)',
                                (row.lastrowid, identifier, turn_id, supplement_id, 'received'))
            return
        table = "chat_groups" if group else "chat_messages"
        with self.lock:
            self.db.execute("INSERT INTO " + table + "(session_id,payload) VALUES(?,?)",
                            (identifier, json.dumps(payload, ensure_ascii=False)))
            self.db.commit()

    def save_job_reply(self, session, job, text, *, initial=False):
        """Keep the original message position and timestamp throughout this job."""
        kind = 'native_job:' + job
        with self.lock, self.db:
            row = self.db.execute(
                "SELECT id,payload FROM chat_messages WHERE session_id=? AND "
                "CASE WHEN json_valid(payload) THEN json_extract(payload,'$.kind')=? END",
                (session, kind)).fetchone()
            if row:
                payload = json.loads(row[1])
                # Polling may see the durable job before the submitter returns.
                if initial or payload['text'] == text:
                    return False
                payload['text'] = text
                self.db.execute('UPDATE chat_messages SET payload=? WHERE id=?',
                                (json.dumps(payload, ensure_ascii=False), row[0]))
            else:
                payload = asdict(ConversationMessage('assistant', text, kind))
                self.db.execute('INSERT INTO chat_messages(session_id,payload) VALUES(?,?)',
                                (session, json.dumps(payload, ensure_ascii=False)))
            return True

    def update_supplement_receipts(self, session, turn, identifiers, state, request_id=None):
        if state not in ('confirmed', 'cancelled', 'not_dispatched', 'unconfirmed') or (state == 'confirmed') != bool(request_id):
            raise ValueError('补充回执状态或请求编号无效')
        updated = []
        with self.lock, self.db:
            for identifier in identifiers:
                result = self.db.execute(
                    'UPDATE chat_supplement_receipts SET state=?,request_id=? WHERE session_id=? AND turn_id=? '
                    'AND supplement_id=? AND state=?',
                    (state, request_id, session, turn, identifier, 'received'))
                if result.rowcount == 1:
                    updated.append(identifier)
        return tuple(updated)

    def interrupt_supplement_receipts(self, session):
        with self.lock, self.db:
            self.db.execute('UPDATE chat_supplement_receipts SET state=? WHERE session_id=? AND state=?',
                            ('unconfirmed', session, 'received'))

    def save_action(self, action):
        with self.lock:
            if action.get("source") == "monitor":
                context = self.monitor_context(action["session_id"])
                if context["report_id"] != action["report_id"]:
                    raise ValueError("监控任务或关联报告已变化")
                self.report(action["report_id"])
            else:
                self.chat(action["session_id"])
            self.db.execute("INSERT INTO chat_actions VALUES(?,?,?,?)", (action["id"], action["session_id"],
                            action["state"], json.dumps(action, ensure_ascii=False)))
            self.db.commit()

    def monitor_context(self, identifier):
        with self.lock:
            row = self.db.execute("SELECT payload FROM monitor_contexts WHERE id=?", (identifier,)).fetchone()
        if row is None:
            raise ValueError("监控操作上下文不存在")
        return json.loads(row[0])

    def monitor_contexts(self):
        with self.lock:
            return [json.loads(row[0]) for row in self.db.execute("SELECT payload FROM monitor_contexts")]

    def save_monitor_context(self, payload):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO monitor_contexts VALUES(?,?)",
                            (payload["id"], json.dumps(payload, ensure_ascii=False)))
            self.db.commit()

    def save_monitor_settings(self, policy, mode):
        with self.lock, self.db:
            self.db.executemany("INSERT OR REPLACE INTO settings VALUES(?,?)", [
                ("trigger_policy", json.dumps(policy, ensure_ascii=False)),
                ("monitor_permission_mode", json.dumps(mode))])

    def actions(self, identifier, states=None):
        with self.lock:
            sql, params = "SELECT payload FROM chat_actions WHERE session_id=?", [identifier]
            if states is not None:
                if not states:
                    return []
                sql += " AND state IN (" + ",".join("?" for _ in states) + ")"
                params.extend(states)
            return [json.loads(row[0]) for row in self.db.execute(
                sql + " ORDER BY rowid", params)]

    def action(self, action_id):
        with self.lock:
            row = self.db.execute("SELECT payload FROM chat_actions WHERE id=?", (action_id,)).fetchone()
            if row is None:
                raise ValueError("操作记录不存在")
            return json.loads(row[0])

    def change_action(self, action_id, expected, state, **changes):
        """比较状态后单次转移，重复点击和旧确认不能重复下发。"""
        with self.lock:
            action = self.action(action_id)
            if action["state"] not in expected:
                raise ValueError("操作状态已变化，本次未授权或执行")
            action.update(changes, state=state)
            self.db.execute("UPDATE chat_actions SET state=?,payload=? WHERE id=?",
                            (state, json.dumps(action, ensure_ascii=False), action_id))
            self.db.commit()
            return action

    def recent_business_turns(self, root_id):
        """Task identities across one visible conversation, without device logs or arguments."""
        with self.lock:
            rows = self.db.execute("""
                SELECT json_extract(payload,'$.qt_business_tool'), json_extract(payload,'$.batch_targets'),
                       json_extract(payload,'$.native_job_id')
                FROM chat_sessions WHERE (id=? OR json_extract(payload,'$.thread_root')=?)
                  AND json_extract(payload,'$.qt_business_tool') IS NOT NULL
                ORDER BY created DESC, rowid DESC LIMIT 5""", (root_id, root_id)).fetchall()
        return [dict(operation=name, channels=[t['channel'] for t in json.loads(targets or '[]')], job_id=job)
                for name, targets, job in reversed(rows)]

    def chat_items(self, identifier, group=False):
        table = "chat_groups" if group else "chat_messages"
        with self.lock:
            return [json.loads(row[0]) for row in self.db.execute(
                "SELECT payload FROM " + table + " WHERE session_id=? ORDER BY id", (identifier,))]

    def add_chat_evidence(self, identifier, evidence):
        return self.add_chat_evidence_batch(identifier, (evidence,))[0]

    def add_chat_evidence_batch(self, identifier, evidence):
        # 来源/原文相同的快照不重复存储；新时间点的主动查询由来源中的调用ID区分。
        rows = []
        for item in evidence:
            text = json.dumps((identifier, item["source"], item["text"], item["run_id"]), ensure_ascii=False)
            key = hashlib.sha256(text.encode("utf-8")).hexdigest()
            rows.append((key, identifier, json.dumps(dict(item, id=key), ensure_ascii=False)))
        with self.lock:
            self.db.executemany("INSERT OR IGNORE INTO chat_evidence VALUES(?,?,?)", rows)
            self.db.commit()
        return [row[0] for row in rows]

    def chat_evidence(self, identifier):
        with self.lock:
            return [json.loads(row[0]) for row in self.db.execute(
                "SELECT payload FROM chat_evidence WHERE session_id=? ORDER BY rowid", (identifier,))]

    def close(self):
        with self.lock:
            self.db.close()
        if self.case_store is not None:
            self.case_store.close()
