"""钉钉和飞书的外发文本。仅在发送前处理，不修改会话、设备结果和本地日志。"""
import configparser
from pathlib import Path
import re

from src.services.ai_store import redaction_keys
from src.utils.ai_redaction import hold_secret_prefix


EMPTY_REPLY = "没有可显示的业务信息"
_MARKERS = ("<凭据已隐藏>", "<模型API密钥已隐藏>", "<已隐藏>")
_CONFIG_KEY = re.compile(r"password|passwd|secret|token|psk|verification_code|^key$|webhook", re.I)
_CONFIG_OPTION = re.compile(r"_(flag|enable|enabled|mode|length|timeout|retry)$", re.I)
_NAME = (r"(?:[a-z0-9_-]{1,48}[_-])?(?:password|passwd|passphrase|secret|token|psk|verification_code)"
         r"|(?:app|client)[ _-]?secret|api[ _-]?key|authorization|session|ticket|webhook"
         r"|(?:(?:设备|登录|无线|WiFi|远程|API)[ \t]?)?(?:密码|口令|验证码|密钥)")
_FIELD = re.compile(
    r"""(?<![a-z0-9_])["'*`]{0,2}(?:""" + _NAME + r""")["'*`]{0,2}[ \t]*(?:[:：=]|为|是)[ \t]*"""
    r"""(?:\*\*[ \t]*)?(?:(?:bearer|basic)[ \t]+)?"""
    r"""(?:"[^"\r\n]*"?|'[^'\r\n]*'?|`[^`\r\n]*`?|[^\s,;，；。&|]*)""", re.I)
_CREDENTIAL_LABELS = ("密码", "口令", "验证码", "密钥", "password", "passwd", "passphrase", "psk",
                      "verification_code", "secret", "token", "key", "authorization", "session", "ticket")
_DATA_LABEL = re.compile(r"(?:\w[:=：]|次数|轮次|数量|端口|通道|成功|失败|耗时|重试|共|计|DUT|项目|成员|电脑|批准|拒绝)\Z", re.I)
_UNIT = re.compile(r"[ \t]*(?:次|轮|台|个|秒|分钟|小时|毫秒|%|ms\b)", re.I)


def _project_secrets(project_path):
    for path in Path(project_path).parent.glob("*.ini"):
        parser = configparser.RawConfigParser()
        with path.open(encoding="utf-8-sig") as stream:
            parser.read_file(stream)
        for section in parser.sections():
            for key, value in parser.items(section):
                if _CONFIG_KEY.search(key) and not _CONFIG_OPTION.search(key):
                    yield key, value.strip()


def _part_of_data(text, start, end):
    """设备密码可能只有一位。标识符、版本、时间、地址和带单位的计数按完整值判断。"""
    before, after = text[max(0, start - 24):start], text[end:end + 12]
    label = before.rstrip(" \t")
    if label.lower().endswith(_CREDENTIAL_LABELS):
        return False
    if re.search(r"[a-zA-Z0-9_][.:-]?\Z", before) or re.match(r"[.:-]?[a-zA-Z0-9_]", after):
        return True
    return text[start:end].isdigit() and (before[-1:].isalnum() or _DATA_LABEL.search(label) or _UNIT.match(after))


def _omit(text, secrets, passwords, streaming):
    # 在原文上定位所有区间。须先识别完整值，再暂扣流末前缀，避免 121 被截成 12 后泄漏。
    spans = [m.span() for m in _FIELD.finditer(text)]
    values = secrets | passwords | set(_MARKERS)
    for value in values:
        start = text.find(value)
        while start >= 0:
            end = start + len(value)
            if value not in passwords or value in secrets or not _part_of_data(text, start, end):
                spans.append((start, end))
            start = text.find(value, end)
    if streaming:
        cutoff = len(hold_secret_prefix(text, values))
        if cutoff < len(text):
            spans.append((cutoff, len(text)))
    if not spans:
        return text

    return _without_spans(text, spans)


def _without_spans(text, spans):
    """合并重叠范围，只修整删去凭证处的空格、分隔符和空行。"""
    pieces, cursor = [], 0
    for start, end in sorted(spans):
        if start >= cursor:
            pieces.append(text[cursor:start])
        cursor = max(cursor, end)
    pieces.append(text[cursor:])
    # 以已知占位符作分隔，避免干扰日志中的其它字符。此处也会清除上游生成的占位符。
    lines = []
    marker = _MARKERS[0]
    for line in marker.join(pieces).splitlines(keepends=True):
        if marker not in line:
            lines.append(line)
            continue
        content = line.rstrip("\r\n")
        kept, *tails = content.split(marker)
        for tail in tails:
            if kept.endswith("?") and tail.startswith("&"):
                kept += tail[1:]
            elif not kept.strip():
                kept = tail.lstrip(" \t,;，；&")
            elif not tail.strip() or tail.startswith((",", ";", "，", "；", "&")):
                kept = kept.rstrip(" \t,;，；&") + tail.rstrip(" \t")
            elif tail[0].isspace():
                kept = kept.rstrip(" \t") + tail
            else:
                kept += tail
        if kept.strip(" \t-*`_.,，。;；|:：{}[]\"'"):
            lines.append(kept + line[len(content):])
    result = "".join(lines)
    return result if text.endswith("\n") and result.strip() else result.rstrip("\r\n")


def sanitize_reply(text, project_path=None, secrets=(), conversation=None, *, streaming=False):
    """应用和模型密钥始终拦截。设备凭证按完整值和显式字段省略。读取异常交由发送方拦截。"""
    protected = set(filter(None, secrets))
    passwords = set()
    if conversation is not None:
        redactor = conversation.redactor
        text = redactor.stream_text(text) if streaming else redactor.text(text)
        with conversation.diagnostic.lock:
            passwords.update(t.password for t in conversation.diagnostic.targets.values() if t.password)
        protected.update(redaction_keys(conversation.store))
    if project_path is not None:
        for key, value in _project_secrets(project_path):
            if value:
                (protected if re.search(r"webhook|secret|token", key, re.I) else passwords).add(value)
    return _omit(text, protected, passwords, streaming)
