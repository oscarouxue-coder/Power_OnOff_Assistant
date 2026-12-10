"""AI 诊断边界；不包含凭据、设备命令或 UI 对象。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
import uuid


PROVIDERS = {
    "DeepSeek": ("https://api.deepseek.com", "chat_completions"),
    "MiniMax": ("https://api.minimax.io/v1", "chat_completions"),
    "OpenAI": ("https://api.openai.com/v1", "responses"),
    "自定义": ("", "chat_completions"),
}

UNLIMITED_OUTPUT_LABEL = "无限制"


def parse_max_output(text):
    return None if text == UNLIMITED_OUTPUT_LABEL else int(text)


def diagnostic_progress_text(session):
    """Display only the progress retained with this conversation."""
    try:
        memory = session.get("diagnostic_task") or {}
        lines = ["目标：" + memory.get("goal", "本会话尚未开始连续诊断"), "状态：" + session.get("status", "无")]
        labels = {"pending": "待检查", "in_progress": "检查中", "completed": "已检查"}
        lines += [labels.get(s["status"], s["status"]) + "：" + s["text"] for s in memory.get("steps", [])]
        lines += [(c.get("direction") or "取证") + " ｜ " + c["tool"] + " " + c.get("arguments", "") + " ｜ " +
                  c["evidence_id"] + " ｜ " + (c.get("outcome") or ("失败/受阻" if c["failed"] else "已返回结果"))
                  for c in memory.get("checks", [])]
        lines += ["观察笔记（须核对证据）：" + f["observation"] + " ｜ " + f["evidence_id"] for f in memory.get("findings", [])]
        if memory.get("reason"):
            lines.append("结束原因：" + memory["reason"])
        return "\n".join(lines)
    except (AttributeError, KeyError, TypeError):
        return "留存进展记录不完整，请核对原会话记录。"


@dataclass(frozen=True)
class ProviderProfile:
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    name: str = "新接入配置"
    provider: str = "DeepSeek"
    base_url: str = "https://api.deepseek.com"
    protocol: str = "chat_completions"
    model: str = ""
    timeout: int = 60
    max_output: int | None = 4096  # None 表示由模型接口决定输出上限。
    capability: str = "未验证"
    # 最近一次工具测试的配置身份。后台监控依此准入，Qt 本地聊天单独核对业务授权。
    tested_fingerprint: str = ""
    credential_revision: str = ""
    # 0 表示自动识别；仅影响上下文预算，不改变模型身份或工具授权。
    context_tokens: int = 0
    # 空字符串沿用系统/代理自动选路；仅控制模型服务请求的本机源地址。
    source_ip: str = ""


@dataclass(frozen=True)
class DiagnosticTarget:
    channel: int
    vlan: str
    port: str
    bind_ip: str
    host: str
    telnet_port: int = 23
    username: str = field(default="", repr=False)
    password: str = field(default="", repr=False)
    user_prompt: str = "ogin:"
    password_prompt: str = "Password:"
    shell_prompt: str = "#"
    no_auth: bool = False
    subnet_mask: str = "255.255.255.0"


MONITOR_FEATURES = ("power", "telnet", "wifi", "ping")


@dataclass(frozen=True)
class DebugTriggerPolicy:
    channels: tuple[int, ...] = ()
    features: tuple[str, ...] = MONITOR_FEATURES
    cooldown: int = 60
    keywords: tuple[str, ...] = ()
    error_codes: tuple[str, ...] = ()
    deep_enabled: bool = True  # 旧配置兼容；自动监控不再用此字段限制采集。


@dataclass(frozen=True)
class MonitorStatus:
    """只读运行快照；仅统计自动监控任务，不包含手动对话。"""
    enabled: bool = False
    run_active: bool = False
    queued: int = 0
    running: int = 0
    cleaning: int = 0
    waiting_approval: int = 0
    pause_reason: str = ''
    selected_model: str | None = None


@dataclass(frozen=True)
class DiagnosticEvent:
    run_id: str
    channel: int
    stage: str
    status: str
    detail: str
    cycle: int = 0
    attempt: str = ""
    band: str = ""
    error_code: str = ""
    feature: str = "power"
    trusted: bool = True


@dataclass(frozen=True)
class TriggerDecision:
    event: DiagnosticEvent
    level: str
    reason: str


@dataclass
class ModelReply:
    text: str
    calls: list[dict[str, Any]]
    history: list[dict[str, Any]]
    usage: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DiagnosticJob:
    id: str
    profile: ProviderProfile
    target: DiagnosticTarget
    question: str
    run_id: str
    level: str = "light"
    evidence: str = ""
    event: DiagnosticEvent | None = None
