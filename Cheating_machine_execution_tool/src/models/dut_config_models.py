"""DUT 配置业务模型。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


DUT_WIFI_BANDS = {"wifi_2g": "2.4G", "wifi_5g": "5G", "wifi_6g": "6G"}


@dataclass(frozen=True)
class DutTelnetEnableRequest:
    """对单台 DUT 通过 UBUS 开启 Telnet 所需的完整连接信息。"""

    channel: str
    vlan: str
    adapter_alias: str
    bind_ip: str
    device_host: str
    subnet_mask: str
    username: str
    password: str
    ubus_port: int = 80


@dataclass(frozen=True)
class DutTelnetEnableResult:
    """单台 DUT 的最终执行结果。"""

    request: DutTelnetEnableRequest
    ok: bool
    stage: str
    message: str
    action: str = ""


@dataclass(frozen=True)
class DutTelnetStatus:
    """DUT当前Telnet访问控制规则与TCP 23状态。"""

    access_control_enabled: bool = False
    rule_present: bool = False
    rule_enabled: bool = False
    source_interfaces: tuple[str, ...] = ()
    tcp_port_open: bool = False
    probe_message: str = ""


@dataclass(frozen=True)
class DutWanSettings:
    """一批 DUT 共用的 WAN 操作参数。"""

    operation: str = "add"  # add / modify / delete
    connection_index: str = ""
    mode: str = "router"  # router / bridge
    service_type: str = "INTERNET"
    vlan_id: str = ""
    multicast_vlan_id: str = ""
    vlan_priority: str = "0"
    port_bind: str = "0"
    mtu: str = "1500"
    nat_enabled: bool = True
    access_type: str = "IPoE"  # IPoE / PPPoE
    ip_protocol: str = "IPv4"  # IPv4 / IPv6 / IPv4IPv6
    ipv4_type: str = "Dynamic"  # Dynamic / Static
    ipv4_address: str = ""
    ipv4_netmask: str = ""
    ipv4_gateway: str = ""
    ipv4_primary_dns: str = ""
    ipv4_secondary_dns: str = ""
    ipv6_type: str = "SLAAC"  # SLAAC / DHCPv6 / Static
    ipv6_address: str = ""
    ipv6_prefix: str = ""
    ipv6_gateway: str = ""
    ipv6_primary_dns: str = ""
    ipv6_secondary_dns: str = ""
    pppoe_username: str = ""
    pppoe_password: str = ""


@dataclass(frozen=True)
class DutWanConnectionInfo:
    """从 DUT 只读查询得到、可回填 WAN 表单的现有连接快照。"""

    name: str
    index: str = ""
    mode: str = ""
    service_type: str = ""
    vlan_id: str = ""
    multicast_vlan_id: str = ""
    vlan_priority: str = ""
    port_bind: str = ""
    mtu: str = ""
    nat_enabled: bool | None = None
    access_type: str = ""
    ip_protocol: str = ""
    ipv4_type: str = ""
    ipv4_address: str = ""
    ipv4_netmask: str = ""
    ipv4_gateway: str = ""
    ipv4_primary_dns: str = ""
    ipv4_secondary_dns: str = ""
    ipv6_type: str = ""
    ipv6_address: str = ""
    ipv6_prefix: str = ""
    ipv6_gateway: str = ""
    ipv6_primary_dns: str = ""
    ipv6_secondary_dns: str = ""
    pppoe_username: str = ""
    pppoe_password: str = ""


@dataclass(frozen=True)
class DutWanQueryResult:
    """单台 DUT 的现有 WAN 名称与配置快照查询结果。"""

    request: DutTelnetEnableRequest
    ok: bool
    stage: str
    message: str
    connection_names: tuple[str, ...] = ()
    connections: tuple[DutWanConnectionInfo, ...] = ()


@dataclass(frozen=True)
class DutVoiceSettings:
    """一批 DUT 共用的 SIP/VoIP 参数。"""

    line_index: str = "1"
    account_enabled: bool | None = True
    display_name: str = ""
    auth_username: str = ""
    auth_password: str = ""
    proxy_server: str = ""
    proxy_port: str = "5060"
    outbound_proxy: str = ""
    outbound_proxy_port: str = "5060"
    registrar_server: str = ""
    registrar_server_port: str = "5060"
    dtmf_method: str = "RFC2833"
    register_expires: str = "3600"
    sip_mode: str = "SIP"
    digit_map: str = "x."
    codecs: tuple[str, ...] = (
        "G.711 U-law",
        "G.711 A-law",
        "G.729",
        "G.722",
        "G.723",
    )
    supported_dtmf_methods: tuple[str, ...] = ()
    supported_sip_modes: tuple[str, ...] = ()
    supported_codecs: tuple[str, ...] = ()


@dataclass(frozen=True)
class DutTr069Settings:
    """一批 DUT 共用的 TR069/CWMP 参数。"""

    acs_url: str = ""
    acs_username: str = ""
    acs_password: str = ""
    periodic_inform_enabled: bool | None = True
    periodic_inform_interval: str = "86400"
    connection_request_enabled: bool | None = True
    connection_request_username: str = ""
    connection_request_password: str = ""
    certificate_enabled: bool | None = False
    manual_inform: bool = False
    supported_fields: tuple[str, ...] = ()


@dataclass(frozen=True)
class DutWifiOriginal:
    """预览双频公共项时使用的对侧原值，密钥不进入快照。"""

    ssid: str = ""
    enabled: bool | None = None
    hidden: bool | None = None
    security_mode: str = ""
    max_associations: str = ""
    wmm_enabled: bool | None = None


@dataclass(frozen=True)
class DutWifiRadioSettings:
    """单个WiFi Radio的频段参数与设备能力快照。"""

    band: str
    channel: str = "auto"
    channel_bandwidth: str = "20/40MHz"
    operating_mode: str = "b,g,n,ax"
    transmit_power: str = "100"
    supported_channels: tuple[str, ...] = ()
    supported_bandwidths: tuple[str, ...] = ()
    supported_modes: tuple[str, ...] = ()
    supported_transmit_powers: tuple[str, ...] = ()
    supported_mode_bandwidths: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    supported_security_modes: tuple[str, ...] = ()
    wifi_info: DutWifiInfo | None = field(default=None, compare=False, repr=False)
    original: DutWifiOriginal | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class DutWifiSlot:
    """通过厂商 Mapping 核对的 SSID 索引及共享射频。"""

    index: str
    radio: str
    enabled: bool | None
    kind: str


@dataclass(frozen=True)
class DutWifiInfo:
    """只读能力和瞬时状态。缺少带宽信道表时使用旧固件逻辑，空表表示未能确认组合。"""

    bandwidth_channels: tuple[tuple[str, tuple[str, ...]], ...] | None = None
    slots: tuple[DutWifiSlot, ...] = ()
    current_channel: str = ""
    current_bandwidth: str = ""
    ap_status: str = ""
    encryption: str = ""
    utilization: int | None = None
    mode_map_invalid: bool = False


# 保留独立 6G 页已有的导入名和查询字段。
DutWifi6GSlot = DutWifiSlot
DutWifi6GInfo = DutWifiInfo


@dataclass(frozen=True)
class DutWifiSettings:
    """一批 DUT 共用的单个频段、单个 SSID 配置与查询快照。"""

    band: str = "2.4G"  # 2.4G / 5G / 6G
    ssid_index: str = "1"
    ssid: str = ""
    password: str = ""
    channel: str = "auto"
    channel_bandwidth: str = "20/40MHz"
    dual_band_enabled: bool | None = False
    enabled: bool | None = True
    hidden: bool | None = False
    security_mode: str = "WPA2-Personal"
    operating_mode: str = "b,g,n,ax"
    transmit_power: str = "100"
    max_associations: str = "32"
    wmm_enabled: bool | None = True
    supported_channels: tuple[str, ...] = ()
    supported_bandwidths: tuple[str, ...] = ()
    supported_modes: tuple[str, ...] = ()
    supported_security_modes: tuple[str, ...] = ()
    supported_transmit_powers: tuple[str, ...] = ()
    peer_radio: DutWifiRadioSettings | None = None
    # 各频段均保留协议与带宽的配对，不能把带宽并集用于任意协议。
    supported_mode_bandwidths: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    wifi_6g_info: DutWifi6GInfo | None = field(default=None, compare=False, repr=False)
    wifi_info: DutWifiInfo | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class DutAdvancedConfigRequest:
    """WAN/语音/TR069/WiFi 共用的单台连接信息和功能参数。"""

    channel: str
    vlan: str
    adapter_alias: str
    bind_ip: str
    device_host: str
    subnet_mask: str
    username: str
    password: str
    feature: str
    settings: DutWanSettings | DutVoiceSettings | DutTr069Settings | DutWifiSettings
    ubus_port: int = 80
    # None 保留原完整配置调用。Qt 预览按实际输入冻结字段，空集合禁止执行。
    write_fields: frozenset[str] | None = None
    verify_voice_identity: bool = False


@dataclass(frozen=True)
class DutAdvancedConfigResult:
    """WAN/语音/TR069/WiFi 单台最终执行结果。"""

    request: DutAdvancedConfigRequest
    ok: bool
    stage: str
    message: str
    details: Any = None


@dataclass(frozen=True)
class DutAdvancedQueryResult:
    """Telnet/语音/TR069/WiFi 单台只读状态查询结果。"""

    request: DutTelnetEnableRequest
    feature: str
    ok: bool
    stage: str
    message: str
    settings: DutTelnetStatus | DutVoiceSettings | DutTr069Settings | DutWifiSettings | None = None


__all__ = [
    "DutAdvancedConfigRequest",
    "DutAdvancedConfigResult",
    "DutAdvancedQueryResult",
    "DutTelnetEnableRequest",
    "DutTelnetEnableResult",
    "DutTelnetStatus",
    "DutTr069Settings",
    "DutVoiceSettings",
    "DutWifi6GInfo",
    "DutWifi6GSlot",
    "DutWifiInfo",
    "DutWifiSlot",
    "DutWifiOriginal",
    "DutWifiSettings",
    "DutWanConnectionInfo",
    "DutWanQueryResult",
    "DutWanSettings",
]
