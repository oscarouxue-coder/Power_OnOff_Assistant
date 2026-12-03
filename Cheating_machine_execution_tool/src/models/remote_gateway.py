"""Versioned relay contracts. No authority, grant, device commands or model-created IDs."""
from dataclasses import dataclass, asdict
import hashlib
import hmac
import json
import math
import uuid


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def signature(secret, value):
    return hmac.new(secret.encode(), canonical(value).encode(), hashlib.sha256).hexdigest()


def identifier(value):
    if not isinstance(value, str) or str(uuid.UUID(value)) != value:
        raise ValueError("实例/请求标识无效")
    return value


@dataclass(frozen=True)
class RemotePrincipal:
    platform: str
    robot: str
    corp: str
    chat_type: str
    chat: str
    member: str

    @classmethod
    def parse(cls, value):
        if not isinstance(value, dict) or set(value) != set(cls.__dataclass_fields__):
            raise ValueError("可信来源字段无效")
        if any(not isinstance(v, str) or not 1 <= len(v) <= 512 for v in value.values()):
            raise ValueError("可信来源不完整")
        if value["platform"] not in ("dingtalk", "feishu") or value["chat_type"] not in ("group", "p2p"):
            raise ValueError("不支持的来源")
        if value["platform"] == "dingtalk" and value["chat_type"] != "group":
            raise ValueError("钉钉当前仅接收群聊")
        return cls(**value)

    @property
    def key(self):
        return digest(asdict(self))

    @property
    def conversation_id(self):
        """Stable for this platform member in this chat, across computers and projects."""
        return str(uuid.uuid5(uuid.NAMESPACE_URL, "dutpilot:platform-chat:" + self.key))

    @classmethod
    def from_message(cls, platform, message):
        return cls.parse(dict(platform=platform, robot=message.robot, corp=message.corp,
            chat_type=getattr(message, 'chat_type', 'group'), chat=message.group, member=message.sender))

    def source(self, instance_id, run_id):
        return dict(kind=self.platform, robot=self.robot, corp=self.corp, chat_type=self.chat_type,
                    group=self.chat, sender=self.member, nickname=self.member,
                    gateway_instance_id=instance_id, gateway_run_id=run_id)


def allows(scopes, principal, project=None, *, host_inventory=False):
    """Scopes are local operator configuration, never supplied in an incoming request."""
    principal = RemotePrincipal.parse(principal) if isinstance(principal, dict) else principal
    for scope in scopes:
        if host_inventory and scope.get("host_inventory") is not True:
            continue
        if not all(scope.get(k) == getattr(principal, k) for k in ("platform", "robot", "corp", "chat_type")):
            continue
        members = scope.get("members", [])
        if principal.chat_type == 'p2p' and 'projects' in scope:
            if (principal.member in members and principal.member != '*' and
                    scope.get('chat') in ('*', principal.chat) and (scope['projects'] or scope.get('host_inventory') is True) and
                    (project is None or project in scope['projects'])):
                return True
        elif scope.get("chat") == principal.chat and (principal.member in members or members == ["*"]):
            return True
    return False


def validate_request(value, instance_id, run_id, now):
    required = {"version", "request_id", "message_id", "instance_id", "run_id", "principal", "text", "created", "expires"}
    if not isinstance(value, dict) or set(value) != required or value["version"] != 1:
        raise ValueError("请求协议/字段无效，不接受授权声明")
    identifier(value["request_id"])
    if value["instance_id"] != instance_id or value["run_id"] != run_id:
        raise ValueError("请求不属于当前实例启动")
    for key in ("message_id", "text"):
        if not isinstance(value[key], str) or not 1 <= len(value[key]) <= (32768 if key == "text" else 512):
            raise ValueError("请求正文或消息标识无效")
    for key in ("created", "expires"):
        if type(value[key]) not in (int, float) or not math.isfinite(value[key]):
            raise ValueError("时间字段无效")
    if not value["created"] - 5 <= now <= value["expires"] or not 0 < value["expires"] - value["created"] <= 60:
        raise ValueError("请求已经过期或时间无效")
    RemotePrincipal.parse(value["principal"])
    return value
