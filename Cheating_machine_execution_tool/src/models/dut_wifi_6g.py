"""Device-derived radio constraints and independent 6 GHz authentication rules."""
from __future__ import annotations

from dataclasses import replace

from src.models.dut_config_models import DutWifiSettings


# Only expose authentication modes that the AP.Security writer can express.
SECURITY_6G = ("WPA3-Personal", "OWE")


def _with_current(items, current):
    values = tuple(dict.fromkeys(item for item in items if item))
    return (current, *values) if current and current not in values else values


def _choices(status: DutWifiSettings):
    current_pair = (status.operating_mode, status.channel_bandwidth)
    modes = _with_current(status.supported_security_modes, status.security_mode)
    return {
        "channel": _with_current(status.supported_channels, status.channel),
        "security_mode": tuple(mode for mode in modes if mode in SECURITY_6G),
        "transmit_power": _with_current(status.supported_transmit_powers, status.transmit_power),
        "mode_bandwidths": _with_current(status.supported_mode_bandwidths,
                                         current_pair if all(current_pair) else None),
    }


def common_6g_choices(statuses):
    """No fixed fallback. A missing list allows only the observed current value."""
    if not statuses or any(s is None or s.band != "6G" for s in statuses):
        return {}
    shared = _choices(statuses[0])
    for status in statuses[1:]:
        other = _choices(status)
        for key, values in shared.items():
            shared[key] = tuple(value for value in values if value in other[key])
    # 每台分别保留未填写时生效的带宽和信道，不能先合并成一份全局默认值。
    # 未提供表的固件沿用原校验。返回空表或损坏表的设备不能放行未知组合。
    shared["channel_limits"] = channel_limits(statuses)
    return shared


def channel_limits(radios):
    limits = []
    for radio in radios:
        if radio is None:
            continue
        info = radio.wifi_6g_info if radio.band == "6G" else radio.wifi_info
        if info and info.bandwidth_channels is not None:
            limits.append((radio.channel_bandwidth, radio.channel, info.bandwidth_channels))
    return tuple(limits)


def _channel_limits(shared, width, prefix):
    for current_width, current_channel, table in shared.get(prefix + "channel_limits", ()):
        effective = width or current_width
        yield effective, current_channel, dict(table).get(effective, ())


def radio_conflict(shared, mode, width, channel, *, band, prefix=""):
    """Check the resulting configuration, including fields left blank in the editor."""
    if not (mode or width or channel):
        return ""
    if shared.get(prefix + "mode_map_invalid"):
        return f"无法核实 {band} 协议与带宽组合，请重新查询"
    if mode and not width and mode not in shared.get(prefix + "modes_for_current_width", (mode,)):
        return f"{band} 协议 {mode} 与样机当前带宽不兼容，请重新选择带宽或协议"
    for effective, original, allowed in _channel_limits(shared, width, prefix):
        if not allowed:
            return f"无法核实 {band} 带宽 {effective} 支持的信道，请更换带宽或重新查询"
        if (channel or original) not in allowed:
            return f"{band} 信道 {channel or original} 与带宽 {effective} 冲突，请重新选择信道或带宽"
    return ""


def radio_conflict_6g(shared, mode, width, channel):
    return radio_conflict(shared, mode, width, channel, band="6G")


def channels_for_width(shared, width, prefix=""):
    channels = shared.get(prefix + "channel", ())
    for _, _, allowed in _channel_limits(shared, width, prefix):
        channels = tuple(ch for ch in channels if ch in allowed)
    return channels


def form_6g_choices(shared, mode, width=""):
    pairs = shared.get("mode_bandwidths", ())
    return {
        "channel": channels_for_width(shared, width),
        "security_mode": shared.get("security_mode", ()),
        "transmit_power": shared.get("transmit_power", ()),
        "operating_mode": tuple(dict.fromkeys(m for m, _ in pairs)),
        "channel_bandwidth": tuple(width for m, width in pairs if m == mode),
    }


def validate_6g_choices(
    expected: DutWifiSettings, shared, write_fields: frozenset[str] | None = None,
) -> tuple[str, ...]:
    if (expected.band != "6G" or expected.dual_band_enabled or expected.peer_radio is not None
            or any(key == "dual_band_enabled" or key.startswith("peer_") for key in write_fields or ())):
        return ("6G WiFi 仅允许独立配置当前频段",)
    labels = {"channel": "信道", "security_mode": "认证模式", "transmit_power": "发射功率",
              "operating_mode": "协议", "channel_bandwidth": "当前协议下的带宽"}
    def selected(key):
        return getattr(expected, key) if write_fields is None or key in write_fields else ""

    conflict = radio_conflict_6g(shared, selected("operating_mode"), selected("channel_bandwidth"),
                                 selected("channel"))
    if conflict:
        return (conflict,)
    choices = form_6g_choices(shared, expected.operating_mode, selected("channel_bandwidth"))
    if write_fields is not None and "operating_mode" not in write_fields:
        # 单独选择带宽时，按各台实际协议复核配对，不能拿表单默认协议代替。
        choices["channel_bandwidth"] = tuple(w for _, w in shared.get("mode_bandwidths", ()))
    return tuple(f"6G WiFi {label}不在目标支持范围内：{getattr(expected, key)}"
                 for key, label in labels.items()
                 if (write_fields is None or key in write_fields) and getattr(expected, key) not in choices[key])


def validate_6g_target(
    expected: DutWifiSettings, current: DutWifiSettings, write_fields: frozenset[str] | None = None,
) -> tuple[str, ...]:
    if current.band != "6G" or expected.ssid_index != current.ssid_index:
        return ("6G WiFi 频段或 SSID 索引发生变化",)
    if write_fields is not None:
        pair = {"operating_mode", "channel_bandwidth"}
        if len(write_fields & pair) == 1:
            expected = replace(expected, **{key: getattr(current, key) for key in pair - write_fields})
            write_fields = write_fields | pair
        mode = expected.security_mode if "security_mode" in write_fields else current.security_mode
        if "password" in write_fields and mode != "WPA3-Personal":
            return ("6G WiFi 仅 WPA3-Personal 可设置密码",)
        if ("security_mode" in write_fields and mode == "WPA3-Personal"
                and mode != current.security_mode and "password" not in write_fields):
            return ("6G WiFi 切换到 WPA3-Personal 时请填写新密码",)
    return validate_6g_choices(expected, common_6g_choices([current]), write_fields)


def validate_wifi_security(expected, current_mode, supported_modes, fields, band):
    """A shared key or authentication change must be safe for each selected AP."""
    if "security_mode" in fields:
        mode = expected.security_mode
        if ((supported_modes and mode not in supported_modes)
                or (mode == "OWE" and mode not in supported_modes and current_mode != mode)):
            return (f"{band} WiFi 认证模式不在目标支持范围内：{mode}",)
        if mode not in ("None", "OWE", current_mode) and "password" not in fields:
            return (f"{band} WiFi 切换到新的加密模式时请填写新密码",)
    elif "password" in fields and current_mode in ("", "None", "OWE", None):
        return (f"{band} WiFi 当前认证模式不支持单独设置密码或无法核实",)
    return ()


def validate_wifi_target(
    expected: DutWifiSettings, current: DutWifiSettings, write_fields: frozenset[str] | None = None,
) -> tuple[str, ...]:
    """Check a single 2.4/5 GHz radio using its live settings, never the caller's capabilities."""
    band = current.band
    if band not in ("2.4G", "5G") or expected.band != band or expected.ssid_index != current.ssid_index:
        return ("WiFi 频段或 SSID 索引发生变化",)
    fields = write_fields if write_fields is not None else frozenset(
        {"channel", "operating_mode", "channel_bandwidth", "transmit_power", "security_mode", "password"})
    return validate_wifi_radio(expected, current, fields) or validate_wifi_security(
        expected, current.security_mode, current.supported_security_modes, fields, band)


def validate_wifi_radio(expected, current, fields):
    """Apply identical radio checks to a primary setting and to its peer snapshot."""
    band = current.band
    if fields & {"channel", "operating_mode", "channel_bandwidth"}:
        mode = expected.operating_mode if "operating_mode" in fields else current.operating_mode
        width = expected.channel_bandwidth if "channel_bandwidth" in fields else current.channel_bandwidth
        channel = expected.channel if "channel" in fields else current.channel
        if current.wifi_info and current.wifi_info.mode_map_invalid:
            return (f"无法核实 {band} 协议与带宽组合，请重新查询",)
        limits = channel_limits([current])
        # 旧固件只改信道时可能没有当前协议。维持之前的信道列表校验。
        if limits or fields & {"operating_mode", "channel_bandwidth"}:
            if (not mode or not width or
                    (current.supported_mode_bandwidths and (mode, width) not in current.supported_mode_bandwidths)):
                return (f"{band} WiFi 协议与带宽组合不受支持或无法核实",)
        conflict = radio_conflict({"channel_limits": limits}, mode, width, channel, band=band)
        if conflict:
            return (conflict,)
        if ("channel" in fields and current.supported_channels and channel not in current.supported_channels
                and not (channel == "auto" and (current.channel == "auto" or limits))):
            return (f"{band} WiFi 信道不在目标支持范围内：{channel}",)
    if ("transmit_power" in fields and current.supported_transmit_powers
            and expected.transmit_power not in current.supported_transmit_powers):
        return (f"{band} WiFi 发射功率不在目标支持范围内：{expected.transmit_power}",)
    return ()
