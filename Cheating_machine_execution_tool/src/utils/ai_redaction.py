"""诊断材料保留真实信息；仅过滤已登记的模型服务认证密钥。"""
from __future__ import annotations

import json
import re
import threading


def hold_secret_prefix(text, secrets):
    """暂扣末尾尚未完整到达的已知凭据，供远程流式外发复用。"""
    hold = 0
    for secret in filter(None, secrets):
        for size in range(1, min(len(secret), len(text) + 1)):
            if text.endswith(secret[:size]):
                hold = max(hold, size)
    return text[:-hold] if hold else text


class DiagnosticRedactor:
    def __init__(self, secrets=()):
        self._lock = threading.RLock()
        self._secrets: set[str] = set()
        self.add_secrets(secrets)

    def add_secrets(self, secrets):
        """兼容既有接口；调用方仅登记模型服务 API 密钥。"""
        with self._lock:
            self._secrets.update(str(x) for x in secrets if x)

    def text(self, value):
        with self._lock:
            text = str(value)
            # 设备账号、密码及网络信息均保留，只移除模型认证密钥。
            for secret in sorted(self._secrets, key=len, reverse=True):
                text = text.replace(secret, "<模型API密钥已隐藏>")
            return text

    def object(self, value):
        if isinstance(value, dict):
            return {self.text(k): self.object(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.object(v) for v in value]
        return self.text(value) if isinstance(value, str) else value

    def stream_text(self, value):
        """累计流文本暂扣可能尚未接收完整的密钥前缀，避免跨片泄漏。"""
        with self._lock:
            value = self.text(value)
            hold = 0
            for secret in self._secrets:
                for size in range(1, min(len(secret), len(value) + 1)):
                    if value.endswith(secret[:size]):
                        hold = max(hold, size)
            return self.text(value[:-hold] if hold else value)

    def dumps(self, value):
        return json.dumps(self.object(value), ensure_ascii=False)


def scrub_device_credentials(value, redactor):
    """Remove structured login fields and their repeated values before model projection."""
    secrets = set()
    sensitive = re.compile(r'(?:user_?name|password|passwd|passphrase|api_?key|authorization|token|secret)$', re.I)

    def find(value):
        if isinstance(value, list):
            for item in value:
                find(item)
        elif isinstance(value, dict):
            for key, item in value.items():
                if sensitive.search(str(key)) and isinstance(item, str) and item:
                    secrets.add(item)
                else:
                    find(item)
        elif isinstance(value, str) and value.lstrip().startswith(('{', '[')):
            try:
                find(json.loads(value))
            except ValueError:
                pass

    find(value)
    def clean(value):
        if isinstance(value, list):
            return [clean(item) for item in value]
        if isinstance(value, dict):
            return {key: clean(item) for key, item in value.items() if not sensitive.search(str(key))}
        if isinstance(value, str):
            if value.lstrip().startswith(('{', '[')):
                try:
                    return json.dumps(clean(json.loads(value)), ensure_ascii=False)
                except ValueError:
                    pass
            for secret in sorted(secrets, key=len, reverse=True):
                value = value.replace(secret, '<已隐藏>')
        return value
    return clean(redactor.object(value))
