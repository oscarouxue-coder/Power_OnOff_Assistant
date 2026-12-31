"""DUT 双频 WiFi 与独立 6G WiFi 的只读查询、配置和回读校验。"""
from __future__ import annotations

import json
import time
from collections import ChainMap
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from src.models.dut_config_models import (
    DutWifiInfo, DutWifiOriginal, DutWifiRadioSettings, DutWifiSettings, DutWifiSlot,
)
from src.models.dut_wifi_6g import validate_6g_target, validate_wifi_target

from .ubus_http_client import (
    UBUS_SERVICE_BBFDM,
    UbusError,
    UbusHttpClient,
    UbusTransportError,
)


VENDOR_PREFIX = "X_SDMC_"
WEB_OPTIONAL = {"proto": "web"}
WIFI_ROOT = "Device.WiFi."
WIFI_MAPPING_PATHS = {
    "2.4G": f"{WIFI_ROOT}{VENDOR_PREFIX}Mapping_2G",
    "5G": f"{WIFI_ROOT}{VENDOR_PREFIX}Mapping_5G",
    "6G": f"{WIFI_ROOT}{VENDOR_PREFIX}Mapping_6G",
}
WIFI_DUAL_BAND_PATH = f"{WIFI_ROOT}{VENDOR_PREFIX}DualBandEnable"
WIFI_APPLY_SETTLE_SECONDS = 60.0
WIFI_GET_RETRY_DELAY_SECONDS = 1.0
WIFI_GET_MAX_RETRIES = 1
_WIFI_STAGE_TIMEOUT_SECONDS = 60

_SSID_FIELDS = frozenset({"enabled", "ssid"})
_AP_FIELDS = frozenset({"max_associations", "hidden", "wmm_enabled"})
_SECURITY_FIELDS = frozenset({"security_mode", "password"})
_PAIR_FIELDS = frozenset({"operating_mode", "channel_bandwidth"})
_RADIO_FIELDS = _PAIR_FIELDS | {"channel"}
_PEER_FIELDS = frozenset("peer_" + key for key in _RADIO_FIELDS)
_SHARED_FIELDS = _SSID_FIELDS | _AP_FIELDS | _SECURITY_FIELDS | {"transmit_power", "dual_band_enabled"}

LogCallback = Callable[[str], None]
SleepCallback = Callable[[float], None]


@dataclass(frozen=True)
class _WifiMapping:
    paths: dict[str, str]
    slots: tuple[DutWifiSlot, ...]
    listed_radio: Mapping[str, Any] = field(repr=False)


class _MissingWifiIndex(UbusError):
    """映射数量明确小于所选索引，与读失败或映射错误分开处理。"""


def _emit(on_log: LogCallback | None, message: str) -> None:
    if on_log is not None:
        on_log(message)


def _require_rpc_ok(response: Any, action: str) -> Any:
    if not isinstance(response, list) or not response or response[0] != 0:
        raise UbusError(f"{action} 返回失败：{response}")
    return response


def _response_payload(response: Any, action: str) -> dict[str, Any]:
    _require_rpc_ok(response, action)
    if len(response) < 2 or not isinstance(response[1], dict):
        raise UbusError(f"{action} 返回格式异常：{response}")
    return response[1]


def _find_named_list(value: Any, name: str) -> list[dict[str, Any]]:
    if isinstance(value, dict):
        candidate = value.get(name)
        if isinstance(candidate, list):
            return [item for item in candidate if isinstance(item, dict)]
        for nested in value.values():
            found = _find_named_list(nested, name)
            if found:
                return found
    return []


def _as_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value) if value in (0, 1) else None
    normalized = str(value or "").strip().lower()
    if normalized in {"1", "true", "yes", "on", "enabled"}:
        return True
    if normalized in {"0", "false", "no", "off", "disabled"}:
        return False
    return None


def _as_text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _split_values(value: Any) -> tuple[str, ...]:
    if isinstance(value, (list, tuple, set)):
        items = value
    else:
        text = _as_text(value)
        if not text:
            return ()
        try:
            decoded = json.loads(text)
        except (TypeError, ValueError, json.JSONDecodeError):
            decoded = None
        if isinstance(decoded, list):
            items = decoded
        else:
            items = text.replace(";", ",").split(",")
    return tuple(dict.fromkeys(_as_text(item) for item in items if _as_text(item)))


def _first_supported_values(
    values: Mapping[str, Any],
    *keys: str,
) -> tuple[str, ...]:
    """读取设备能力字段的首个有效兼容名称。"""

    for key in keys:
        supported = _split_values(values.get(key))
        if supported:
            return supported
    return ()


def _parse_mode_bw_map(
    value: Any, *, strict: bool = False,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[tuple[str, str], ...]]:
    try:
        decoded = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError, RecursionError):
        return (), (), ()
    entries = decoded.get("list", ()) if isinstance(decoded, dict) else ()
    if not isinstance(entries, (list, tuple)):
        return (), (), ()
    modes: list[str] = []
    bandwidths: list[str] = []
    pairs: list[tuple[str, str]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            if strict:
                return (), (), ()
            continue
        mode = _as_text(entry.get("standard"))
        raw_widths = entry.get("bw")
        widths = _split_values(raw_widths)
        if strict and (not isinstance(entry.get("standard"), str) or not mode or not widths
                       or not isinstance(raw_widths, (str, list, tuple))
                       or (isinstance(raw_widths, (list, tuple)) and
                           any(not isinstance(w, str) or not w.strip() for w in raw_widths))):
            return (), (), ()
        if mode and mode not in modes:
            modes.append(mode)
        for bandwidth in widths:
            if bandwidth not in bandwidths:
                bandwidths.append(bandwidth)
            if mode and (mode, bandwidth) not in pairs:
                pairs.append((mode, bandwidth))
    return tuple(modes), tuple(bandwidths), tuple(pairs)


def _numeric_channel(value: Any) -> str:
    text = _as_text(value)
    return text.lstrip("0") if text.isascii() and text.isdecimal() else ""


def _parse_bandwidth_channels(
    radio: Mapping[str, Any],
) -> tuple[tuple[str, tuple[str, ...]], ...] | None:
    """仅字段缺失表示旧固件。损坏或矛盾的表不能退回全局信道列表。"""
    key = f"{VENDOR_PREFIX}ChanBWMap"
    if key not in radio:
        return None
    table = radio[key]
    if isinstance(table, str):
        # 保留重复键，以免同一带宽的后一个列表覆盖前一个。
        try:
            table = json.loads(table, object_pairs_hook=tuple)
        except (ValueError, RecursionError):
            return ()
        if not isinstance(table, tuple):
            return ()
    elif isinstance(table, dict):
        table = table.items()
    else:
        return ()
    result = {}
    for width, values in table:
        if not isinstance(width, str) or not width.strip() or width.strip() in result:
            return ()
        if not isinstance(values, list):
            return ()
        channels = []
        for value in values:
            channel = "auto" if _as_text(value) == "auto" else _numeric_channel(value)
            if not channel or channel in channels:
                return ()
            channels.append(channel)
        result[width.strip()] = tuple(channels)
    return tuple(result.items())


def _wifi_info(radio, ap, security, mapping: _WifiMapping, mode_map_invalid: bool) -> DutWifiInfo:
    info = radio.get(f"{VENDOR_PREFIX}ChannelsInfo")
    if isinstance(info, str):
        try:
            info = json.loads(info)
        except (ValueError, RecursionError):
            info = None
    usage = _as_text(info.get("Utilization")) if isinstance(info, dict) else ""
    percentage = int(usage) if usage.isascii() and usage.isdecimal() and len(usage) <= 3 else None
    return DutWifiInfo(
        bandwidth_channels=_parse_bandwidth_channels(radio),
        mode_map_invalid=mode_map_invalid,
        slots=mapping.slots,
        current_channel=_numeric_channel(radio.get("Channel")) or _numeric_channel(radio.get("ChannelsInUse")),
        current_bandwidth=_as_text(radio.get("CurrentOperatingChannelBandwidth")),
        ap_status=_as_text(ap.get("Status")),
        encryption=_as_text(security.get("EncryptionMode")),
        utilization=percentage if percentage is not None and percentage <= 100 else None,
    )


def _get(
    client: UbusHttpClient,
    session_id: str,
    path: str,
    *,
    on_log: LogCallback | None,
    sleep_fn: SleepCallback = time.sleep,
) -> dict[str, Any]:
    for attempt in range(1, WIFI_GET_MAX_RETRIES + 2):
        _emit(on_log, f"TX UBUS bbfdm.get path={path}")
        try:
            response = client.bbfdm_get(session_id, path, optional=WEB_OPTIONAL)
            break
        except UbusTransportError as exc:
            if attempt > WIFI_GET_MAX_RETRIES:
                raise
            _emit(
                on_log,
                "UBUS WiFi只读请求连接异常："
                f"{exc}；等待 {WIFI_GET_RETRY_DELAY_SECONDS:g} 秒后重建连接重试 "
                f"{attempt}/{WIFI_GET_MAX_RETRIES}",
            )
            sleep_fn(WIFI_GET_RETRY_DELAY_SECONDS)
    payload = _response_payload(response, f"WiFi get {path}")
    _emit(on_log, f"RX UBUS {path}：{payload}")
    return payload


def _mapping_value(payload: Mapping[str, Any], band: str) -> str:
    key = WIFI_MAPPING_PATHS[band].rsplit(".", 1)[-1]
    value = payload.get(key)
    if not value:
        if band == "6G":
            raise UbusError(f"未获取到 {key}，无法确认该样机支持 6G WiFi")
        raise UbusError(f"未获取到 {key}：{payload}")
    return str(value)


def _instance_from_mapping_token(
    token: str,
    nodes: list[dict[str, Any]],
    node_name: str,
) -> str:
    try:
        position = int(token)
    except ValueError as exc:
        raise UbusError(f"WiFi {node_name} Mapping 索引无效：{token}") from exc
    if 1 <= position <= len(nodes):
        instance = nodes[position - 1].get(f"{VENDOR_PREFIX}Instance")
        if instance not in (None, ""):
            return str(instance)
    if any(_as_text(item.get(f"{VENDOR_PREFIX}Instance")) == token for item in nodes):
        return token
    raise UbusError(
        f"WiFi {node_name} Mapping 索引 {token} 超出节点范围 {len(nodes)}"
    )


def resolve_wifi_paths(
    client: UbusHttpClient,
    session_id: str,
    band: str,
    ssid_index: str,
    *,
    on_log: LogCallback | None = None,
    sleep_fn: SleepCallback = time.sleep,
    ssid_only: bool = False,
) -> dict[str, str]:
    """把厂商 Mapping 的第 N 组解析为真实 Radio/AP/SSID 实例路径。"""
    return _resolve_wifi_mapping(
        client, session_id, band, ssid_index, on_log=on_log, sleep_fn=sleep_fn, ssid_only=ssid_only,
    ).paths


def _slot_kind(ssid: Mapping[str, Any]) -> str:
    mode = _as_text(ssid.get(f"{VENDOR_PREFIX}MODE")).lower()
    club = _as_bool(ssid.get(f"{VENDOR_PREFIX}isClubWifi"))
    if mode == "guest":
        return "访客网络"
    if club:
        return "Club WiFi"
    return "普通网络" if mode == "fronthaul" and club is False else ""


def _resolve_wifi_mapping(
    client: UbusHttpClient,
    session_id: str,
    band: str,
    ssid_index: str,
    *,
    on_log: LogCallback | None,
    sleep_fn: SleepCallback,
    ssid_only: bool = False,
) -> _WifiMapping:
    """优先核实指定组，复用同批列表解析其余组，不额外查询设备。"""
    if band not in WIFI_MAPPING_PATHS:
        raise ValueError(f"WiFi 频段无效：{band}")
    try:
        position = int(ssid_index)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"SSID 索引必须为正整数：{ssid_index}") from exc
    if not ssid_only and not 1 <= position <= 8:
        raise UbusError(f"{band} WiFi SSID 索引必须为 1–8：{ssid_index}")
    mapping_payload = _get(
        client,
        session_id,
        WIFI_MAPPING_PATHS[band],
        on_log=on_log,
        sleep_fn=sleep_fn,
    )
    groups = _mapping_value(mapping_payload, band).split("@")

    def group_tokens(group: str) -> tuple[str, ...]:
        tokens = tuple(part.strip() for part in group.split(","))
        if len(tokens) != 3 or any(not token for token in tokens):
            raise UbusError(f"{band} WiFi Mapping 格式异常：{group}")
        if not ssid_only and any(not t.isascii() or not t.isdecimal() or not t.strip("0") for t in tokens):
            raise UbusError(f"{band} WiFi Mapping 必须包含三个正整数索引")
        return tokens

    if not 1 <= position <= len(groups):
        # 仅完整、可识别的短列表表示确实没有对侧同号索引。
        for group in groups:
            group_tokens(group)
        raise _MissingWifiIndex(
            f"{band} SSID 索引 {position} 超出设备 Mapping 数量 {len(groups)}"
        )
    node_lists: dict[str, list[dict[str, Any]]] = {}
    path_keys = {"Radio": "radio", "AccessPoint": "access_point", "SSID": "ssid"}

    def resolve_group(index: int):
        tokens = group_tokens(groups[index - 1])
        paths = {}
        selected = {}
        for token, node_name in zip(tokens, path_keys):
            if ssid_only and node_name != "SSID":
                continue
            base_path = f"{WIFI_ROOT}{node_name}."
            if node_name not in node_lists:
                payload = _get(client, session_id, base_path, on_log=on_log, sleep_fn=sleep_fn)
                node_lists[node_name] = _find_named_list(payload, node_name)
                if not node_lists[node_name]:
                    raise UbusError(f"WiFi {node_name} 节点列表为空：{payload}")
            nodes = node_lists[node_name]
            instance = _instance_from_mapping_token(token, nodes, node_name)
            if not ssid_only:
                matches = [n for n in nodes if _as_text(n.get(f"{VENDOR_PREFIX}Instance")) == instance]
                if not instance.isascii() or not instance.isdecimal() or not instance.strip("0") or len(matches) != 1:
                    raise UbusError(f"{band} WiFi {node_name} 实例无效或不唯一")
                selected[node_name] = matches
            paths[path_keys[node_name]] = f"{base_path}{instance}."
        if ssid_only:
            return paths, None, {}
        _check_wifi_nodes(band, paths, selected["SSID"], selected["AccessPoint"], selected["Radio"])
        ssid = selected["SSID"][0]
        return paths, DutWifiSlot(
            index=str(index), radio=paths["radio"].split(".")[-2],
            enabled=_as_bool(ssid.get("Enable")), kind=_slot_kind(ssid),
        ), selected["Radio"][0]

    paths, selected_slot, listed_radio = resolve_group(position)
    slots = []
    if selected_slot is not None:
        for index in range(1, min(len(groups), 8) + 1):
            try:
                slot = selected_slot if index == position else resolve_group(index)[1]
            except UbusError:
                _emit(on_log, f"{band} WiFi 跳过无法核实的 SSID 索引 {index}")
                continue
            slots.append(slot)
    _emit(
        on_log,
        f"WiFi Mapping 已解析：频段={band}，SSID索引={ssid_index}，路径={paths}",
    )
    return _WifiMapping(paths, tuple(slots), listed_radio)


def _check_wifi_nodes(
    band: str, paths: Mapping[str, str], ssids: list[dict[str, Any]],
    aps: list[dict[str, Any]], radios: list[dict[str, Any]],
) -> None:
    """拒绝与 Mapping 不一致的实例、频段及设备明确报告的对象引用。"""
    for key, items in (("ssid", ssids), ("access_point", aps), ("radio", radios)):
        if len(items) != 1:
            raise UbusError(f"{band} WiFi {paths[key]} 返回对象缺失或不唯一，无法确认实例")
        instance_key = f"{VENDOR_PREFIX}Instance"
        if instance_key in items[0] and _as_text(items[0][instance_key]) != paths[key].split(".")[-2]:
            raise UbusError(f"{band} WiFi Mapping 与 {paths[key]} 实例冲突")
    for key in ("OperatingFrequencyBand", f"{VENDOR_PREFIX}OperatingFrequencyBand"):
        if key in radios[0]:
            reported = _as_text(radios[0][key]).lower().replace(" ", "").removesuffix("hz")
            if reported != band.lower() and not (band == "2.4G" and reported == "2g"):
                raise UbusError(f"{band} WiFi Mapping 与 Radio 频段冲突：{key}={radios[0][key]}")
    for node, field, key in ((ssids[0], "LowerLayers", "radio"), (aps[0], "SSIDReference", "ssid")):
        if field in node and _as_text(node[field]).rstrip(".") != paths[key].rstrip("."):
            raise UbusError(f"{band} WiFi Mapping 与 {field} 引用冲突")


def _check_6g_status(ssid, ap, radio, security, channel, read_fields) -> None:
    """缺少能力列表时仍可使用真实当前值，不能以默认值冒充回读结果。"""
    required = {
        "ssid": ("SSID", ssid.get("SSID")),
        "max_associations": ("MaxAllowedAssociations", ap.get("MaxAllowedAssociations")),
        "security_mode": ("ModeEnabled", security.get("ModeEnabled")),
        "channel": ("Channel", channel),
        "transmit_power": ("TransmitPower", radio.get("TransmitPower")),
        "channel_bandwidth": ("OperatingChannelBandwidth", radio.get("OperatingChannelBandwidth")),
        "operating_mode": ("OperatingStandards", radio.get("OperatingStandards")),
    }
    missing = [field for key, (field, value) in required.items()
               if (read_fields is None or key in read_fields) and not _as_text(value)]
    if missing:
        raise UbusError(f"6G WiFi 缺少当前状态：{', '.join(missing)}")


def _dual_value_for_index(value: Any, ssid_index: str) -> bool | None:
    values = _as_text(value).split(",")
    position = int(ssid_index) - 1
    return _as_bool(values[position]) if 0 <= position < len(values) else None


def _configured_channel(band: str, radio: Mapping[str, Any], listed: Mapping[str, Any]) -> str:
    """先识别设置信道和自动开关，仅在缺少这两项时兼容只报告 Channel 的旧固件。"""
    for source in (radio, listed):
        selected = source.get(f"{VENDOR_PREFIX}ChannelEnabled")
        if _as_text(selected) or (band == "6G" and selected is not None):
            return _as_text(selected)
        if "AutoChannelEnable" in source:
            automatic = _as_bool(source["AutoChannelEnable"])
            if automatic is None:
                return ""
            if automatic:
                return "auto"
            break
    return _as_text(radio.get("Channel"))


def _updated_dual_value(value: Any, ssid_index: str, enabled: bool) -> str:
    if _dual_value_for_index(value, ssid_index) is None:
        raise UbusError("无法核实指定 SSID 索引的双频合一开关，未下发配置")
    values = _as_text(value).split(",")
    position = int(ssid_index) - 1
    values[position] = "1" if enabled else "0"
    return ",".join(values)


def _query_wifi_status_single(
    client: UbusHttpClient,
    session_id: str,
    band: str,
    ssid_index: str = "1",
    *,
    on_log: LogCallback | None = None,
    sleep_fn: SleepCallback = time.sleep,
    mapping: _WifiMapping | None = None,
    read_fields: frozenset[str] | None = None,
) -> DutWifiSettings:
    """只读查询单个频段/SSID；不递归查询另一频段。"""
    if mapping is None:
        mapping = _resolve_wifi_mapping(
            client, session_id, band, ssid_index, on_log=on_log, sleep_fn=sleep_fn
        )
    paths = mapping.paths
    dual_enabled = False if band == "6G" else None
    if band != "6G" and (read_fields is None or "dual_band_enabled" in read_fields):
        dual_payload = _get(
            client, session_id, WIFI_DUAL_BAND_PATH, on_log=on_log, sleep_fn=sleep_fn
        )
        dual_raw = dual_payload.get(f"{VENDOR_PREFIX}DualBandEnable")
        dual_enabled = _dual_value_for_index(dual_raw, str(ssid_index))
    def read_node(key, name, fields):
        # 6G 始终复核三个对象的实例与引用，其他频段按本轮实际写入范围回读。
        if band != "6G" and read_fields is not None and not fields & read_fields:
            return [{}]
        payload = _get(client, session_id, paths[key], on_log=on_log, sleep_fn=sleep_fn)
        items = _find_named_list(payload, name)
        if not items:
            raise UbusError(f"{band} WiFi 状态返回缺少 {name} 节点")
        return items

    ssid_items = read_node("ssid", "SSID", _SSID_FIELDS)
    ap_items = read_node("access_point", "AccessPoint", _AP_FIELDS | _SECURITY_FIELDS)
    radio_items = read_node("radio", "Radio", _RADIO_FIELDS | {"transmit_power"})
    _check_wifi_nodes(band, paths, ssid_items, ap_items, radio_items)
    ssid_data, ap_data, radio_data = ssid_items[0], ap_items[0], radio_items[0]
    security = ap_data.get("Security")
    if read_fields is not None and not read_fields & _SECURITY_FIELDS:
        security = {}
    elif not isinstance(security, dict):
        security_payload = _get(
            client,
            session_id,
            f"{paths['access_point']}Security.",
            on_log=on_log,
            sleep_fn=sleep_fn,
        )
        security_items = _find_named_list(security_payload, "Security")
        if len(security_items) > 1:
            raise UbusError(f"{band} WiFi Security 返回多个对象，无法确认认证参数")
        security = security_items[0] if security_items else security_payload

    # 运行值与能力优先取实例，缺项时只补同一会话中已核实的 Radio 列表条目。
    reported = ChainMap(radio_data, mapping.listed_radio)
    mode_key = f"{VENDOR_PREFIX}ModeBWMap"
    modes, bandwidths, mode_bandwidths = _parse_mode_bw_map(reported.get(mode_key), strict=band != "6G")
    mode_map_invalid = band != "6G" and mode_key in reported and not mode_bandwidths
    security_modes = _first_supported_values(
        security,
        "ModesSupported",
        f"{VENDOR_PREFIX}ModesSupported",
        "ModeSupported",
    )
    transmit_powers = _first_supported_values(
        reported,
        "TransmitPowerSupported",
        f"{VENDOR_PREFIX}TransmitPowerSupported",
        f"{VENDOR_PREFIX}TransmitPowersSupported",
        "TransmitPowerList",
        f"{VENDOR_PREFIX}TransmitPowerList",
    )
    channel = _configured_channel(band, radio_data, mapping.listed_radio)
    if band == "6G":
        _check_6g_status(ssid_data, ap_data, radio_data, security, channel, read_fields)
    info = _wifi_info(reported, ap_data, security, mapping, mode_map_invalid)
    if band == "6G" or read_fields is None or read_fields & _RADIO_FIELDS:
        table = info.bandwidth_channels
        if table is None:
            summary = "未报告，沿用原信道能力"
        elif table:
            summary = f"已解析 {len(table)} 档带宽"
        else:
            summary = "为空或格式异常，无法核实信道组合"
        if mode_map_invalid:
            summary += "，协议带宽表异常"
        _emit(on_log, f"{band} WiFi 索引 {ssid_index} 映射与实例校验通过，带宽信道表{summary}")
    # Spaces in names and keys are significant, including during readback.
    ssid = str(ssid_data.get("SSID") or "")
    password = str(security.get(f"{VENDOR_PREFIX}Key") or "")
    if _as_text(security.get("ModeEnabled")) in ("None", "OWE") or not password.strip().strip("*•●"):
        password = ""
    advertised = _as_bool(ap_data.get("SSIDAdvertisementEnabled"))
    settings = DutWifiSettings(
        band=band,
        ssid_index=str(ssid_index),
        ssid=ssid,
        password=password,
        channel=_as_text(channel),
        channel_bandwidth=_as_text(radio_data.get("OperatingChannelBandwidth")),
        dual_band_enabled=dual_enabled,
        enabled=_as_bool(ssid_data.get("Enable")),
        hidden=None if advertised is None else not advertised,
        security_mode=_as_text(security.get("ModeEnabled")),
        operating_mode=_as_text(radio_data.get("OperatingStandards")),
        transmit_power=_as_text(radio_data.get("TransmitPower")),
        max_associations=_as_text(ap_data.get("MaxAllowedAssociations")),
        wmm_enabled=_as_bool(ap_data.get("WMMEnable")),
        supported_channels=_split_values(
            reported.get(f"{VENDOR_PREFIX}ChannelsSupported")
        ),
        supported_bandwidths=bandwidths,
        supported_modes=modes,
        supported_security_modes=security_modes,
        supported_transmit_powers=transmit_powers,
        supported_mode_bandwidths=mode_bandwidths,
        wifi_6g_info=info if band == "6G" else None,
        wifi_info=info if band != "6G" else None,
    )
    _emit(on_log, f"RX UBUS {band} WiFi当前状态：{settings}")
    return settings


def _radio_snapshot(settings: DutWifiSettings) -> DutWifiRadioSettings:
    return DutWifiRadioSettings(
        band=settings.band,
        channel=settings.channel,
        channel_bandwidth=settings.channel_bandwidth,
        operating_mode=settings.operating_mode,
        transmit_power=settings.transmit_power,
        supported_channels=settings.supported_channels,
        supported_bandwidths=settings.supported_bandwidths,
        supported_modes=settings.supported_modes,
        supported_transmit_powers=settings.supported_transmit_powers,
        supported_mode_bandwidths=settings.supported_mode_bandwidths,
        supported_security_modes=settings.supported_security_modes or (
            (settings.security_mode,) if settings.security_mode else ()
        ),
        wifi_info=settings.wifi_info,
        original=DutWifiOriginal(
            ssid=settings.ssid, enabled=settings.enabled, hidden=settings.hidden,
            security_mode=settings.security_mode, max_associations=settings.max_associations,
            wmm_enabled=settings.wmm_enabled,
        ),
    )


def query_wifi_status(
    client: UbusHttpClient,
    session_id: str,
    band: str,
    ssid_index: str = "1",
    *,
    on_log: LogCallback | None = None,
    sleep_fn: SleepCallback = time.sleep,
) -> DutWifiSettings:
    """仅 2.4G/5G 预读另一频段 Radio，6G 只读自身。"""
    settings = _query_wifi_status_single(
        client,
        session_id,
        band,
        ssid_index,
        on_log=on_log,
        sleep_fn=sleep_fn,
    )
    if band == "6G":
        return settings
    peer_band = "5G" if band == "2.4G" else "2.4G"
    try:
        peer = _query_wifi_status_single(
            client, session_id, peer_band, ssid_index, on_log=on_log, sleep_fn=sleep_fn,
        )
    except _MissingWifiIndex:
        _emit(on_log, f"{peer_band} 未提供同号 SSID 索引 {ssid_index}，仅可单独配置 {band}")
        return settings
    combined = replace(settings, peer_radio=_radio_snapshot(peer))
    _emit(
        on_log,
        f"RX UBUS 双频Radio当前状态：{band}={_radio_snapshot(settings)}，"
        f"{peer_band}={combined.peer_radio}",
    )
    return combined


def _uses_password(settings: DutWifiSettings) -> bool:
    if settings.band == "6G":
        return settings.security_mode == "WPA3-Personal"
    return settings.security_mode not in ("None", "OWE")


def _wifi_write_targets(
    settings: DutWifiSettings, write_fields: frozenset[str] | None,
) -> tuple[tuple[DutWifiSettings, frozenset[str]], ...]:
    """按实际写入范围生成每个频段的期望值，供下发和回读共用。"""
    if write_fields is None:
        fields = _SHARED_FIELDS | _RADIO_FIELDS
        if settings.band == "6G":
            fields = fields - {"dual_band_enabled"}
        elif settings.dual_band_enabled:
            fields = fields | _PEER_FIELDS
    else:
        fields = write_fields
        if not fields or fields - _SHARED_FIELDS - _RADIO_FIELDS - _PEER_FIELDS:
            raise UbusError("WiFi 未选择有效配置项")
    if settings.band == "6G" and ("dual_band_enabled" in fields or fields & _PEER_FIELDS):
        raise UbusError("6G WiFi 仅允许独立配置当前频段")
    if "security_mode" in fields and not _uses_password(settings):
        fields = fields - {"password"}
    dual = "dual_band_enabled" in fields and settings.dual_band_enabled is True
    if fields & _PEER_FIELDS and not dual:
        raise UbusError("未明确开启双频合一，不能配置另一频段")
    targets = [(settings, fields - _PEER_FIELDS)]
    if dual:
        peer_band = "5G" if settings.band == "2.4G" else "2.4G"
        peer = settings.peer_radio
        peer_keys = {key.removeprefix("peer_") for key in fields & _PEER_FIELDS}
        if peer_keys and (peer is None or peer.band != peer_band):
            raise UbusError("双频合一缺少另一频段Radio参数，已拒绝下发")
        other = replace(settings, band=peer_band, **{key: getattr(peer, key) for key in peer_keys})
        targets.append((other, (fields & _SHARED_FIELDS) | peer_keys))
    for target, selected in targets:
        if "password" in selected and not target.password.strip().strip("*•●"):
            raise UbusError(f"{target.band} WiFi 密钥为空或为掩码，请输入真实密码")
        for key in selected:
            value = getattr(target, key)
            if value is None or isinstance(value, str) and not value.strip():
                raise UbusError(f"{target.band} WiFi 配置项 {key} 为空")
    return tuple(targets)


def _wifi_set_paths(
    targets: list[tuple[DutWifiSettings, frozenset[str], Mapping[str, str]]],
    dual_value: str | None,
) -> list[dict[str, Any]]:
    """每个 UBUS 对象只组装所选字段，空对象不进入 paths。"""
    paths: list[dict[str, Any]] = []
    if dual_value is not None:
        paths.append({
            "addr": WIFI_ROOT,
            "obj_path": {f"{VENDOR_PREFIX}DualBandEnable": dual_value},
        })

    def append(path, selected, entries):
        obj = {wire: value for key, wire, value in entries if key in selected}
        if obj:
            paths.append({"addr": path, "obj_path": obj})

    for settings, fields, mapped in targets:
        append(mapped["ssid"], fields, (
            ("enabled", "Enable", settings.enabled),
            ("ssid", "SSID", settings.ssid),
        ))
        append(mapped["access_point"], fields, (
            ("max_associations", "MaxAllowedAssociations", settings.max_associations),
            ("hidden", "SSIDAdvertisementEnabled", "0" if settings.hidden else "1"),
            ("wmm_enabled", "WMMEnable", "1" if settings.wmm_enabled else "0"),
        ))
        append(f"{mapped['access_point']}Security.", fields, (
            ("security_mode", "ModeEnabled", settings.security_mode),
            ("password", f"{VENDOR_PREFIX}Key", settings.password),
        ))
    for settings, fields, mapped in targets:
        append(mapped["radio"], fields, (
            ("channel", f"{VENDOR_PREFIX}ChannelEnabled", settings.channel),
            ("operating_mode", f"{VENDOR_PREFIX}OperatingStandards", settings.operating_mode),
            ("channel_bandwidth", "OperatingChannelBandwidth", settings.channel_bandwidth),
            ("transmit_power", "TransmitPower", settings.transmit_power),
        ))
    return paths


def _assert_wifi_readback(
    expected: DutWifiSettings, actual: DutWifiSettings, fields: frozenset[str],
) -> None:
    mismatches = [
        f"{field}={getattr(actual, field)!r}（期望 {getattr(expected, field)!r}）"
        for field in sorted(fields - {"password"})
        if getattr(actual, field) != getattr(expected, field)
    ]
    if "password" in fields and actual.password != expected.password:
        mismatches.append("password（密钥不一致或设备未返回明文）")
    if mismatches:
        raise UbusError(f"{expected.band} WiFi 回读不一致：{', '.join(mismatches)}")


def _wifi_intermediate_fields(
    target: DutWifiSettings, current: DutWifiSettings, fields: frozenset[str],
) -> frozenset[str]:
    if not {"channel", "channel_bandwidth"} <= fields or all(
        getattr(target, key) == getattr(current, key) for key in fields & _RADIO_FIELDS
    ):
        return frozenset()

    validate = validate_6g_target if target.band == "6G" else validate_wifi_target
    bandwidth_first = fields & _PAIR_FIELDS
    if not validate(target, current, bandwidth_first):
        return bandwidth_first
    channel_first = frozenset({"channel"})
    if not validate(target, current, channel_first):
        return channel_first
    raise UbusError(
        f"{target.band} WiFi 当前信道 {current.channel} 与目标带宽 {target.channel_bandwidth}、"
        f"目标信道 {target.channel} 与当前带宽 {current.channel_bandwidth} 均无法通过过渡校验。"
        "本台未下发配置，请先设置一个兼容当前和目标带宽的过渡信道"
    )


def _send_wifi_paths(client, session_id, band, paths, on_log) -> None:
    _emit(on_log, f"TX UBUS bbfdm.set WiFi paths={paths}")
    response = client.call(session_id, UBUS_SERVICE_BBFDM, "set", {"paths": paths, "optional": WEB_OPTIONAL})
    _require_rpc_ok(response, f"{band} WiFi set")
    _emit(on_log, f"RX UBUS {band} WiFi配置结果：{response}")


def _wait_for_wifi_intermediate(
    client, session_id, targets, *, on_log, sleep_fn, stop_requested,
) -> None:
    # Refresh the Mapping as well: some firmware only reports the configured channel in the Radio list.
    pending = targets
    deadline = time.monotonic() + _WIFI_STAGE_TIMEOUT_SECONDS
    for attempt in range(_WIFI_STAGE_TIMEOUT_SECONDS + 1):
        remaining_targets = []
        mismatches = []
        for target, fields, paths in pending:
            if stop_requested is not None and stop_requested():
                raise InterruptedError("用户已请求停止")
            try:
                mapping = _resolve_wifi_mapping(
                    client, session_id, target.band, target.ssid_index, on_log=on_log, sleep_fn=sleep_fn,
                )
                if mapping.paths != paths:
                    raise UbusError(f"{target.band} WiFi 映射在第一阶段下发后发生变化")
                actual = _query_wifi_status_single(
                    client, session_id, target.band, target.ssid_index, mapping=mapping,
                    on_log=on_log, sleep_fn=sleep_fn, read_fields=fields,
                )
            except UbusTransportError as exc:
                mismatches.append(f"{target.band} WiFi 回读连接异常：{exc}")
            else:
                try:
                    _assert_wifi_readback(target, actual, fields)
                except UbusError as exc:
                    mismatches.append(str(exc))
                else:
                    values = "，".join(f"{key}={getattr(actual, key)}" for key in sorted(fields))
                    _emit(on_log, f"{target.band} WiFi 第一阶段回读确认：{values}")
                    continue
            remaining_targets.append((target, fields, paths))
        if not remaining_targets:
            return
        remaining = deadline - time.monotonic()
        if attempt == _WIFI_STAGE_TIMEOUT_SECONDS or remaining <= 0:
            raise UbusError(f"第一阶段回读超时：{'；'.join(mismatches)}")
        pending = remaining_targets
        sleep_fn(min(1.0, remaining))


def apply_wifi_config(
    client: UbusHttpClient,
    session_id: str,
    settings: DutWifiSettings,
    *,
    write_fields: frozenset[str] | None = None,
    on_log: LogCallback | None = None,
    sleep_fn: SleepCallback = time.sleep,
    stop_requested: Callable[[], bool] | None = None,
) -> None:
    """下发指定频段配置，只在分阶段写入时确认中间值。最终稳定等待和回读由调用方负责。"""
    intermediate_targets = []
    mapped_targets = []
    for target, fields in _wifi_write_targets(settings, write_fields):
        mapping = _resolve_wifi_mapping(
            client, session_id, target.band, target.ssid_index, on_log=on_log, sleep_fn=sleep_fn,
        )
        # 只信任本次锁源会话内的实际映射和能力。各频段均通过后才下发。
        # 单项变更要核实保留的另两项，但它们不进入写入或回读字段。
        if target.band == "6G":
            read_fields = write_fields
        else:
            read_fields = fields & (_RADIO_FIELDS | _SECURITY_FIELDS | {"transmit_power"})
        if read_fields or target.band == "6G":
            if read_fields and read_fields & _RADIO_FIELDS:
                read_fields = read_fields | _RADIO_FIELDS
            current = _query_wifi_status_single(
                client, session_id, target.band, target.ssid_index, mapping=mapping,
                on_log=on_log, sleep_fn=sleep_fn, read_fields=read_fields,
            )
            if target.band == "6G":
                errors = validate_6g_target(target, current, None if write_fields is None else fields)
            else:
                errors = validate_wifi_target(target, current, fields)
            if errors:
                message = "；".join(errors)
                _emit(on_log, f"{target.band} WiFi 目标能力复核失败，本台未下发配置：{message}")
                raise UbusError(message)
            intermediate = _wifi_intermediate_fields(target, current, fields)
            if intermediate:
                intermediate_targets.append((target, intermediate, mapping.paths))
                fields = fields - intermediate
            _emit(on_log, f"{target.band} WiFi 映射和目标能力复核通过")
        mapped_targets.append((target, fields, mapping.paths))
    dual_value = None
    if "dual_band_enabled" in mapped_targets[0][1]:
        dual_payload = _get(
            client, session_id, WIFI_DUAL_BAND_PATH, on_log=on_log, sleep_fn=sleep_fn
        )
        current_dual = dual_payload.get(f"{VENDOR_PREFIX}DualBandEnable")
        dual_value = _updated_dual_value(current_dual, settings.ssid_index, settings.dual_band_enabled)
    paths = _wifi_set_paths(mapped_targets, dual_value)
    if not paths:
        raise UbusError("WiFi 未选择有效配置项")
    for target, fields, _ in intermediate_targets:
        order = "先信道、后带宽" if "channel" in fields else "先带宽、后信道"
        _emit(on_log, f"{target.band} WiFi 第一阶段准备下发（{order}）")
    if stop_requested is not None and stop_requested():
        raise InterruptedError(f"用户已请求停止，未下发 {settings.band} WiFi 配置")
    if not intermediate_targets:
        _send_wifi_paths(client, session_id, settings.band, paths, on_log)
        return

    try:
        _send_wifi_paths(client, session_id, settings.band, _wifi_set_paths(intermediate_targets, None), on_log)
        _wait_for_wifi_intermediate(
            client, session_id, intermediate_targets,
            on_log=on_log, sleep_fn=sleep_fn, stop_requested=stop_requested,
        )
        _emit(on_log, f"{settings.band} WiFi 第二阶段准备下发剩余配置")
        if stop_requested is not None and stop_requested():
            raise InterruptedError("用户已请求停止")
    except Exception as exc:
        if isinstance(exc, InterruptedError) or (stop_requested is not None and stop_requested()):
            raise InterruptedError("用户已停止。WiFi 第一阶段已尝试下发，设备可能已部分变更，第二阶段未下发") from exc
        if isinstance(exc, UbusError):
            raise UbusError(f"WiFi 第一阶段未确认，设备可能已部分变更，第二阶段未下发：{exc}") from exc
        raise
    try:
        _send_wifi_paths(client, session_id, settings.band, paths, on_log)
    except UbusError as exc:
        raise UbusError(f"WiFi 第一阶段已回读确认，第二阶段下发失败，设备可能已部分变更：{exc}") from exc


def verify_wifi_config(
    client: UbusHttpClient,
    session_id: str,
    settings: DutWifiSettings,
    *,
    write_fields: frozenset[str] | None = None,
    on_log: LogCallback | None = None,
    sleep_fn: SleepCallback = time.sleep,
) -> DutWifiSettings:
    """仅核对本轮实际下发的字段，不重复下发配置。"""
    results = []
    for expected, fields in _wifi_write_targets(settings, write_fields):
        actual = _query_wifi_status_single(
            client, session_id, expected.band, expected.ssid_index, on_log=on_log, sleep_fn=sleep_fn,
            read_fields=None if write_fields is None else fields,
        )
        _assert_wifi_readback(expected, actual, fields)
        results.append(actual)
    actual = results[0]
    if len(results) > 1:
        actual = replace(actual, peer_radio=_radio_snapshot(results[1]))
    _emit(on_log, f"成功：{settings.band} WiFi 参数已下发并完成回读")
    return actual


def configure_wifi(
    client: UbusHttpClient,
    session_id: str,
    settings: DutWifiSettings,
    *,
    write_fields: frozenset[str] | None = None,
    on_log: LogCallback | None = None,
    sleep_fn: SleepCallback = time.sleep,
    stop_requested: Callable[[], bool] | None = None,
) -> DutWifiSettings:
    """下发WiFi，等待Radio稳定后回读；保留单台既有完整时序。"""
    apply_wifi_config(
        client,
        session_id,
        settings,
        write_fields=write_fields,
        on_log=on_log,
        sleep_fn=sleep_fn,
        stop_requested=stop_requested,
    )

    _emit(
        on_log,
        f"等待 WiFi 参数生效并稳定：{WIFI_APPLY_SETTLE_SECONDS:g} 秒",
    )
    sleep_fn(WIFI_APPLY_SETTLE_SECONDS)
    return verify_wifi_config(
        client,
        session_id,
        settings,
        write_fields=write_fields,
        on_log=on_log,
        sleep_fn=sleep_fn,
    )


__all__ = [
    "WIFI_DUAL_BAND_PATH",
    "WIFI_MAPPING_PATHS",
    "apply_wifi_config",
    "configure_wifi",
    "query_wifi_status",
    "resolve_wifi_paths",
    "verify_wifi_config",
]
