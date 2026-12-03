"""Durable project-peer platform replies in the existing per-slot database."""
from pathlib import Path
import sqlite3
import threading

from src.models.remote_gateway import RemotePrincipal


def validate_peer_scopes(scopes):
    """Project router configuration validation; never accepts an implicit whole-group grant."""
    if not isinstance(scopes, list) or not scopes:
        raise ValueError("必须明确允许的平台、聊天和成员")
    for scope in scopes:
        fields = {"platform", "robot", "corp", "chat_type", "chat", "members"}
        if isinstance(scope, dict) and 'host_inventory' in scope:
            fields.add('host_inventory')
            if type(scope['host_inventory']) is not bool:
                raise ValueError('本机设备清单授权无效')
        private = isinstance(scope, dict) and scope.get('chat_type') == 'p2p'
        if private:
            fields.add('projects')
        if not isinstance(scope, dict) or set(scope) != fields:
            raise ValueError("项目路由范围字段无效")
        members = scope["members"]
        if not isinstance(members, list) or not members or any(not isinstance(m, str) or not m for m in members):
            raise ValueError("必须指定成员；全群使用显式单独的星号")
        if "*" in members and members != ["*"]:
            raise ValueError("全群范围须明确指定")
        if private and ('*' in members or not isinstance(scope['projects'], list)
                        or not (scope['projects'] or scope.get('host_inventory') is True)
                        or any(not isinstance(p, str) or not p or p == '*' for p in scope['projects'])):
            raise ValueError('私聊须明确授权成员和项目')
        RemotePrincipal.parse(dict({k: v for k, v in scope.items() if k not in ('members', 'projects', 'host_inventory')},
                                   member=members[0]))


class PeerPlatformStore:
    def __init__(self, directory):
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(str(directory / "remote_gateway.sqlite3"), check_same_thread=False)
        self.db.execute("CREATE TABLE IF NOT EXISTS replies(id TEXT PRIMARY KEY,instance TEXT,run TEXT,"
                        "principal TEXT,payload TEXT,state TEXT)")

    def close(self):
        self.db.close()
