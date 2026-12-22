"""Validate only the Voice/TR069 fields explicitly selected by the DUT editor."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from src.models.dut_config_models import DutTr069Settings, DutVoiceSettings


VOICE_FIELDS = {
    "account_enabled": "SIP 账号", "display_name": "显示名称",
    "auth_username": "认证账号", "auth_password": "认证密码",
    "proxy_server": "代理服务器", "proxy_port": "代理端口",
    "outbound_proxy": "出站代理", "outbound_proxy_port": "出站代理端口",
    "registrar_server": "注册服务器", "registrar_server_port": "注册服务器端口",
    "dtmf_method": "DTMF", "register_expires": "注册有效期",
    "sip_mode": "SIP 模式", "digit_map": "DigitMap",
    **{f"codec_{index}": f"编码 {index}" for index in range(1, 6)},
}
TR069_FIELDS = {
    "acs_url": "ACS URL", "acs_username": "ACS 账号", "acs_password": "ACS 密码",
    "periodic_inform_enabled": "周期 Inform", "periodic_inform_interval": "Inform 间隔",
    "connection_request_enabled": "HTTP 连接请求",
    "connection_request_username": "连接请求账号", "connection_request_password": "连接请求密码",
    "certificate_enabled": "证书",
}


def has_value(value) -> bool:
    """False is an explicit state. A missing or blank string is not a write."""
    return isinstance(value, bool) or (isinstance(value, str) and bool(value.strip()))


def masked_password(value: str) -> bool:
    return bool(re.fullmatch(r"[*•●]+", value.strip()))


def validate_management_patch(
    settings: DutVoiceSettings | DutTr069Settings, write_fields: frozenset[str]
) -> tuple[str, ...]:
    if not write_fields:
        return ("请至少填写一项需要下发的配置",)
    voice = isinstance(settings, DutVoiceSettings)
    labels = VOICE_FIELDS if voice else TR069_FIELDS
    if not write_fields.issubset(labels):
        return ("配置项不属于当前页面",)
    errors = []
    if voice:
        # Imported here because the complete-form validators share these constants.
        from src.services.dut_advanced_config_service import (
            VOICE_CODEC_OPTIONS, VOICE_DTMF_OPTIONS, VOICE_SIP_MODE_OPTIONS,
        )

        if settings.line_index not in tuple(str(index) for index in range(1, 9)):
            errors.append("语音线路索引必须为 1–8")
        if "sip_mode" in write_fields and settings.sip_mode not in (
            settings.supported_sip_modes or VOICE_SIP_MODE_OPTIONS
        ):
            errors.append("SIP 模式不在当前支持列表")
        if "dtmf_method" in write_fields and settings.dtmf_method not in (
            settings.supported_dtmf_methods or VOICE_DTMF_OPTIONS
        ):
            errors.append("DTMF 模式不在当前支持列表")
        for key in ("proxy_port", "outbound_proxy_port", "registrar_server_port", "register_expires"):
            if key not in write_fields:
                continue
            try:
                number = int(getattr(settings, key))
            except (TypeError, ValueError):
                number = 0
            if key == "register_expires":
                if number <= 0:
                    errors.append("注册有效期必须为正整数")
            elif not 1 <= number <= 65535:
                errors.append(f"{labels[key]}必须为 1–65535")
    else:
        supported = set(settings.supported_fields)
        if supported and not write_fields.issubset(supported):
            errors.append("当前 DUT 不支持所选 TR069 配置项")
        if supported and settings.manual_inform and "manual_inform" not in supported:
            errors.append("当前 DUT 不支持配置后手动 Inform")
        if "acs_url" in write_fields:
            try:
                parsed = urlsplit(settings.acs_url.strip())
                if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                    raise ValueError
            except (AttributeError, ValueError):
                errors.append("ACS URL 必须是完整的 http/https 地址")
        if "periodic_inform_interval" in write_fields:
            try:
                if int(settings.periodic_inform_interval) <= 0:
                    raise ValueError
            except (TypeError, ValueError):
                errors.append("周期 Inform 间隔必须为正整数")
    for key, label in labels.items():
        if key not in write_fields:
            continue
        if key.startswith("codec_"):
            index = int(key[-1]) - 1
            if len(settings.codecs) != 5 or settings.codecs[index] not in (
                settings.supported_codecs or VOICE_CODEC_OPTIONS
            ):
                errors.append(f"{label}不在当前支持列表")
            continue
        value = getattr(settings, key)
        if key.endswith("_enabled"):
            if not isinstance(value, bool):
                errors.append(f"请为{label}明确选择启用或关闭")
        elif not isinstance(value, str) or not has_value(value):
            errors.append(f"{label}不能为空")
        elif key.endswith("_password") and masked_password(value):
            errors.append(f"{label}已遮盖，请重新输入或留空跳过")
    return tuple(errors)
