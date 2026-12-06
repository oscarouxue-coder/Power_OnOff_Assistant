"""Optional platform adapters. Reuse existing SDK transports, parsing and reply formatting."""
from dataclasses import asdict
import json
import threading
import time

from src.models.dingtalk_remote import RemoteMessage
from src.models.feishu_remote import FeishuMessage
from src.models.remote_gateway import RemotePrincipal, canonical, digest


class PeerPlatforms:
    def __init__(self, store, configs, router, emit):
        self.store, self.configs, self.emit = store, configs, emit
        self.senders = {}
        self.connection_status = {}
        self.transports, self.leases = [], []
        self.stop = threading.Event()
        self.worker = None
        self.projects = router
        with store.lock, store.db:
            store.db.execute("UPDATE replies SET state='unknown' WHERE state='sending'")
            store.db.execute('CREATE TABLE IF NOT EXISTS intake(id TEXT PRIMARY KEY,principal TEXT,mid TEXT,text TEXT,state TEXT)')
            if 'created' not in {r[1] for r in store.db.execute('PRAGMA table_info(intake)')}:
                store.db.execute('ALTER TABLE intake ADD COLUMN created REAL')
            store.db.execute("UPDATE intake SET state='interrupted' WHERE state IN ('new','routing')")

    def receive_event(self, principal, message_id, text, created_ms):
        # Both SDK events carry the platform creation time in milliseconds.
        # A replay from a previous project opening must never start a new job.
        try:
            created = int(created_ms) / 1000
        except (TypeError, ValueError, OverflowError):
            created = 0
        self.receive(principal, message_id, text, created)

    def receive(self, principal, message_id, text, created=None):
        if self.stop.is_set() or (principal.chat_type == 'p2p' and not self.configs.get('feishu', {}).get('p2p_enabled')):
            return
        with self.store.lock, self.store.db:
            self.store.db.execute("INSERT OR IGNORE INTO intake VALUES(?,?,?,?,'new',?)",
                (digest((principal.key, message_id)), canonical(asdict(principal)), message_id, text,
                 time.time() if created is None else created))

    def collect_results(self):
        with self.store.lock, self.store.db:
            row = self.store.db.execute("SELECT id,principal,mid,text,created FROM intake WHERE state='new' ORDER BY rowid LIMIT 1").fetchone()
            if row:
                self.store.db.execute("UPDATE intake SET state='routing' WHERE id=?", (row[0],))
        if row:
            key, source, mid, question, created = row
            principal = RemotePrincipal.parse(json.loads(source))
            try:
                if not created or not 0 < created <= time.time() + 5:
                    answer = '消息时间无法确认，本次请求未执行。'
                else:
                    answer = self.projects.handle(principal, mid, question, created)
            except Exception:
                answer = '访问状态暂时无法确认，请核对原请求。'
                self.emit('[项目路由] 实例通信中断，请求 ' + key[:12])
            with self.store.lock, self.store.db:
                if answer:
                    targets = getattr(answer, 'targets', ())
                    self._queue(key, principal, answer, ('scopes:' + canonical(targets)) if targets else '')
                    self.emit('[项目路由] ' + answer.split('\n')[0])
                self.store.db.execute("UPDATE intake SET state='done' WHERE id=?", (key,))
        self.projects.bridge.process_one()
        receipts = self.projects.bridge.export_receipts()
        for request_id, member, project, name in self.projects.deliveries():
            receipt = receipts.get(request_id, {})
            principal = RemotePrincipal.parse(json.loads(member))
            if not self.projects.permits_project(principal, project):
                continue
            body = receipt.get('answer') or ''
            if receipt.get('jobs'):
                body += '\n' + canonical(receipt['jobs'])
            if not body and (receipt.get('state') in ('unknown', 'rejected', 'interrupted')
                             or receipt.get('submitted') is False):
                body = receipt.get('notice', '')
            if body:
                self.projects.record_result(request_id, body)
                self._queue(digest((request_id, body)), principal, f'项目 {name} · {self.projects.computer} · 请求 {request_id}\n{body}', project)

    def may_send(self, principal, target):
        if principal.chat_type == 'p2p' and not self.configs.get('feishu', {}).get('p2p_enabled'):
            return False
        if target:
            if target.startswith('scopes:'):
                return self.projects.may_deliver_targets(principal, json.loads(target[7:]))
            return self.projects.permits_project(principal, target)
        return self.projects.can_reply_to_member(principal)

    def receive_dingtalk(self, data):
        message = RemoteMessage.parse(data)
        config = self.configs["dingtalk"]
        from src.services.chat_business_inputs import remote_reply
        if remote_reply('dingtalk', message, str(data.get('conversationType')) == '1' and config.get('enabled')
                        and (message.robot, message.corp) == (config['robot_code'], config['corp']), self.projects):
            return
        if not config.get("enabled") or (message.robot, message.corp, message.group) != (config["robot_code"], config["corp"], config["group"]):
            return
        principal = RemotePrincipal("dingtalk", message.robot, message.corp, "group", message.group, message.sender)
        self.receive_event(principal, message.id, message.text, data.get('createAt'))

    def receive_feishu(self, data, bot_id):
        config = self.configs["feishu"]
        message = FeishuMessage.parse(data, config["app_id"], bot_id)
        from src.services.chat_business_inputs import remote_reply
        if remote_reply('feishu', message, message.chat_type == 'p2p' and config.get('p2p_enabled')
                        and config.get('enabled') and message.corp == config['corp'], self.projects):
            return
        allowed = (config.get("group_enabled") and message.chat_type == "group" and message.group == config["group"]
                   or config.get("p2p_enabled") and message.chat_type == "p2p")
        if not config.get("enabled") or not allowed or message.corp != config["corp"]:
            return
        self.receive_event(RemotePrincipal("feishu", message.robot, message.corp, message.chat_type, message.group, message.sender),
                           message.id, message.text, data['event']['message'].get('create_time'))

    def _queue(self, reply_id, principal, text, instance_id="", run_id=""):
        with self.store.lock, self.store.db:
            self.store.db.execute("INSERT OR IGNORE INTO replies VALUES(?,?,?,?,?,'pending')",
                (reply_id, instance_id, run_id, canonical(asdict(principal)), text))

    def send_one(self):
        with self.store.lock, self.store.db:
            row = self.store.db.execute("SELECT id,principal,payload,instance FROM replies WHERE state='pending' ORDER BY rowid LIMIT 1").fetchone()
            if row:
                self.store.db.execute("UPDATE replies SET state='sending' WHERE id=?", (row[0],))
        if not row:
            return
        state = "unknown"
        try:
            principal = RemotePrincipal.parse(json.loads(row[1]))
            if not self.may_send(principal, row[3]):
                raise ValueError("结果发送前实例范围已经撤销")
            if principal.platform in self.senders:
                self.senders[principal.platform](principal, row[2], row[0])
            elif principal.platform == "dingtalk":
                from src.core.dingtalk_robot import send_text
                from src.services.dingtalk_remote_service import split_text
                config = self.configs["dingtalk"]
                if principal.chat != config["group"] or principal.corp != config["corp"]:
                    raise ValueError("回复聊天不属于绑定范围")
                for text in split_text(row[2]):
                    send_text(config["webhook"], config.get("secret", ""), text, at_all=False)
            else:
                from src.core.feishu_client import FeishuApi
                from src.services.feishu_output import reply_posts
                config = self.configs["feishu"]
                api = FeishuApi(config["app_id"], config["app_secret"])
                for index, post in enumerate(reply_posts(principal.chat, "DUTPilot 项目路由", row[2])):
                    api.send_post(principal.chat, post, identifier=digest((row[0], index))[:32])
            state = "sent"
        except Exception:
            self.emit("[项目路由] 平台回复未确认，记录unknown；不重新执行实例业务")
        with self.store.lock, self.store.db:
            self.store.db.execute("UPDATE replies SET state=? WHERE id=?", (state, row[0]))

    def platform_status(self, kind, message):
        self.connection_status[kind] = message
        self.emit(message)

    def start(self):
        from src.core.dingtalk_stream import DingTalkStream, InstanceLease
        from src.core.feishu_stream import FeishuStream
        try:
            for platform, config in self.configs.items():
                if not config.get("enabled"):
                    continue
                def status(message, kind=platform):
                    self.platform_status(kind, message)
                if platform == "dingtalk":
                    lease = InstanceLease("client:" + config["client_id"])
                    transport = DingTalkStream(config["client_id"], config["client_secret"], self.receive_dingtalk, status)
                else:
                    lease = InstanceLease("feishu:app:" + config["app_id"])
                    transport = FeishuStream(config["app_id"], config["app_secret"], self.receive_feishu, status)
                lease.acquire()
                self.leases.append(lease)
                self.transports.append(transport)
                transport.start()
            self.worker = threading.Thread(target=self._loop, name="project-peer-replies", daemon=True)
            self.worker.start()
        except BaseException:
            self.close()
            raise

    def _loop(self):
        while not self.stop.wait(1):
            try:
                self.collect_results()
                self.send_one()
            except Exception:
                self.emit("[项目路由] 回复队列/持久化异常，请检查入口状态")

    def close(self):
        self.stop.set()
        for transport in self.transports:
            transport.begin_close()
        if self.worker and self.worker.ident is not None:
            self.worker.join(12)
        deadline = time.monotonic() + 20
        while any(not transport.idle for transport in self.transports) and time.monotonic() < deadline:
            time.sleep(.05)
        if all(transport.idle for transport in self.transports):
            for lease in self.leases:
                lease.close()
        else:
            self.emit("[项目路由] 平台仍在收尾，保留应用互斥至进程退出")
