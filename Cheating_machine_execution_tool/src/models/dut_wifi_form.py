"""Original WiFi presentation mappings shared by Tk/Qt; no GUI imports."""
from __future__ import annotations
from itertools import product
from src.models.dut_config_models import DutWifiSettings, DutWifiRadioSettings
from src.models.dut_wifi_6g import (channel_limits, channels_for_width, common_6g_choices, form_6g_choices,
                                    radio_conflict)
from src.services.dut_advanced_config_service import WIFI_BANDWIDTH_OPTIONS, WIFI_MODE_OPTIONS, WIFI_SECURITY_MODE_OPTIONS


def wifi_editor_defaults(feature):
    """Original Tk field defaults, including a peer snapshot for choice lists."""
    if feature == 'wifi_6g':
        return DutWifiSettings(band='6G', channel='', channel_bandwidth='', operating_mode='',
                               security_mode='', transmit_power='')
    band = '2.4G' if feature == 'wifi_2g' else '5G'
    peer_band = '5G' if band == '2.4G' else '2.4G'
    return DutWifiSettings(band=band, ssid='Test_2G_01' if band == '2.4G' else 'Test_5G_01',
        password='Sdmc@1234_2G' if band == '2.4G' else 'Sdmc@1234_5G',
        channel_bandwidth='20/40MHz' if band == '2.4G' else '160MHz',
        operating_mode='b,g,n,ax' if band == '2.4G' else 'a,n,ac,ax',
        peer_radio=DutWifiRadioSettings(band=peer_band,
            channel_bandwidth='20/40MHz' if peer_band == '2.4G' else '160MHz',
            operating_mode='b,g,n,ax' if peer_band == '2.4G' else 'a,n,ac,ax'))

WIFI_SSID_INDEX_OPTIONS = tuple(str(index) for index in range(1, 9))

WIFI_CHANNEL_OPTIONS = {
    "2.4G": ("auto", *(str(channel) for channel in range(1, 14))),
    "5G": (
        "auto", "36", "40", "44", "48", "52", "56", "60", "64",
        "100", "104", "108", "112", "116", "120", "124", "128",
        "132", "136", "140", "144", "149", "153", "157", "161", "165",
    ),
}

WIFI_TRANSMIT_POWER_OPTIONS = ("20", "40", "60", "80", "100")

def wifi_status_form_values(settings: DutWifiSettings) -> dict[str, object]:
    """把只读WiFi状态映射为公共参数和两套Radio表单值。"""
    values: dict[str, object] = {
        "ssid_index": settings.ssid_index,
        "ssid": settings.ssid,
        "password": settings.password,
        "channel": settings.channel,
        "channel_bandwidth": settings.channel_bandwidth,
        "dual_band_enabled": settings.dual_band_enabled,
        "enabled": settings.enabled,
        "hidden": settings.hidden,
        "security_mode": settings.security_mode,
        "operating_mode": settings.operating_mode,
        "transmit_power": settings.transmit_power,
        "max_associations": settings.max_associations,
        "wmm_enabled": settings.wmm_enabled,
    }
    if settings.band == "6G":
        del values["dual_band_enabled"]
        return values
    peer_band = "5G" if settings.band == "2.4G" else "2.4G"
    peer = settings.peer_radio or DutWifiRadioSettings(
        band=peer_band,
        channel_bandwidth="20/40MHz" if peer_band == "2.4G" else "160MHz",
        operating_mode="b,g,n,ax" if peer_band == "2.4G" else "a,n,ac,ax",
    )
    values.update(
        {
            "peer_channel": peer.channel,
            "peer_channel_bandwidth": peer.channel_bandwidth,
            "peer_operating_mode": peer.operating_mode,
        }
    )
    return values

def wifi_choice_options(settings: DutWifiSettings) -> dict[str, tuple[str, ...]]:
    """按 DUT 查询能力生成 WiFi 只读下拉候选；缺能力字段时使用兼容兜底。"""

    if settings.band == "6G":
        return form_6g_choices(common_6g_choices([settings]), settings.operating_mode, settings.channel_bandwidth)
    band = settings.band if settings.band in WIFI_CHANNEL_OPTIONS else "2.4G"
    supported_by_key = {
        "security_mode": settings.supported_security_modes,
        "channel": settings.supported_channels,
        "channel_bandwidth": settings.supported_bandwidths,
        "operating_mode": settings.supported_modes,
        "transmit_power": settings.supported_transmit_powers,
    }
    fallback_by_key = {
        "security_mode": WIFI_SECURITY_MODE_OPTIONS,
        "channel": WIFI_CHANNEL_OPTIONS[band],
        "channel_bandwidth": WIFI_BANDWIDTH_OPTIONS[band],
        "operating_mode": WIFI_MODE_OPTIONS[band],
        "transmit_power": WIFI_TRANSMIT_POWER_OPTIONS,
    }
    current_by_key = {
        "security_mode": settings.security_mode,
        "channel": settings.channel,
        "channel_bandwidth": settings.channel_bandwidth,
        "operating_mode": settings.operating_mode,
        "transmit_power": settings.transmit_power,
    }
    options_by_key: dict[str, tuple[str, ...]] = {}
    for key in supported_by_key:
        options = tuple(
            dict.fromkeys(
                str(value).strip()
                for value in (supported_by_key[key] or fallback_by_key[key])
                if str(value).strip()
            )
        )
        current = str(current_by_key[key]).strip()
        if current and current not in options:
            options = (current, *options)
        options_by_key[key] = options
    peer_band = "5G" if band == "2.4G" else "2.4G"
    peer = settings.peer_radio or DutWifiRadioSettings(
        band=peer_band,
        channel_bandwidth="20/40MHz" if peer_band == "2.4G" else "160MHz",
        operating_mode="b,g,n,ax" if peer_band == "2.4G" else "a,n,ac,ax",
    )
    if peer is not None:
        peer_supported = {
            "peer_channel": peer.supported_channels,
            "peer_channel_bandwidth": peer.supported_bandwidths,
            "peer_operating_mode": peer.supported_modes,
        }
        peer_fallback = {
            "peer_channel": WIFI_CHANNEL_OPTIONS[peer.band],
            "peer_channel_bandwidth": WIFI_BANDWIDTH_OPTIONS[peer.band],
            "peer_operating_mode": WIFI_MODE_OPTIONS[peer.band],
        }
        peer_current = {
            "peer_channel": peer.channel,
            "peer_channel_bandwidth": peer.channel_bandwidth,
            "peer_operating_mode": peer.operating_mode,
        }
        for key in peer_supported:
            options = tuple(
                dict.fromkeys(
                    str(value).strip()
                    for value in (peer_supported[key] or peer_fallback[key])
                    if str(value).strip()
                )
            )
            current = str(peer_current[key]).strip()
            if current and current not in options:
                options = (current, *options)
            options_by_key[key] = options

        if settings.dual_band_enabled:
            primary_powers = tuple(
                settings.supported_transmit_powers or WIFI_TRANSMIT_POWER_OPTIONS
            )
            peer_powers = set(
                peer.supported_transmit_powers or WIFI_TRANSMIT_POWER_OPTIONS
            )
            shared_powers = tuple(
                value for value in primary_powers if value in peer_powers
            )
            if settings.transmit_power and settings.transmit_power not in shared_powers:
                shared_powers = (settings.transmit_power, *shared_powers)
            options_by_key["transmit_power"] = shared_powers
    return options_by_key


def _reported(items, current, fallback=()):
    """Only a single, independent radio may use legacy choices for missing data."""
    if items:
        return tuple(items)
    if current and current not in fallback:
        return (current, *fallback)
    return tuple(fallback)


def _radio_choices(radio, single):
    if radio is None:
        return dict(channel=(), mode_bandwidths=(), security_mode=(), transmit_power=())
    band = radio.band
    table = radio.wifi_info.bandwidth_channels if radio.wifi_info else None
    listed = tuple(dict.fromkeys(c for _, group in table or () for c in group))
    channels = _reported(radio.supported_channels or listed, radio.channel,
                         WIFI_CHANNEL_OPTIONS[band] if single else ())
    # Channel lists enumerate frequencies. An observed auto setting also proves
    # that automatic selection is available, even on a numbers-only list.
    if (radio.channel == 'auto' or 'auto' in listed) and 'auto' not in channels:
        channels = ('auto', *channels)
    pairs = radio.supported_mode_bandwidths
    if not pairs:
        current = (radio.operating_mode, radio.channel_bandwidth)
        if single:
            modes = _reported(radio.supported_modes, radio.operating_mode, WIFI_MODE_OPTIONS[band])
            widths = _reported(radio.supported_bandwidths, radio.channel_bandwidth, WIFI_BANDWIDTH_OPTIONS[band])
            pairs = tuple(product(modes, widths))
        elif (all(current) and (not radio.supported_modes or current[0] in radio.supported_modes)
              and (not radio.supported_bandwidths or current[1] in radio.supported_bandwidths)):
            pairs = (current,)
    return dict(channel=channels, mode_bandwidths=pairs,
                security_mode=_reported(radio.supported_security_modes, getattr(radio, 'security_mode', '')),
                transmit_power=_reported(radio.supported_transmit_powers, radio.transmit_power))


def _intersect(first, other):
    allowed = set(other)
    return tuple(value for value in first if value in allowed)


def common_wifi_choices(statuses):
    """Project independent Radio/AP capabilities, without copying any DUT's form."""
    if not statuses:
        return {}
    single = len(statuses) == 1
    shared = {}
    for status in statuses:
        primary = _radio_choices(status, single)
        peer = _radio_choices(status.peer_radio, False)
        choices = dict(primary, **{'peer_' + key: items for key, items in peer.items()})
        for key in ('security_mode', 'transmit_power'):
            choices['dual_' + key] = _intersect(primary[key], peer[key])
        for key, items in choices.items():
            shared[key] = _intersect(shared[key], items) if key in shared else items
    if single:
        # Do not let the independent editor's compatibility defaults establish
        # support for a value that would be sent to both APs or both Radios.
        status = statuses[0]
        # A hand-entered OWE request requires proof of support before applying.
        fallback = tuple(m for m in WIFI_SECURITY_MODE_OPTIONS if m != 'OWE')
        shared['security_mode'] = _reported(status.supported_security_modes, status.security_mode, fallback)
        shared['transmit_power'] = _reported(status.supported_transmit_powers, status.transmit_power,
                                             WIFI_TRANSMIT_POWER_OPTIONS)
    for prefix, radios in (('', statuses), ('peer_', [s.peer_radio for s in statuses])):
        shared[prefix + 'channel_limits'] = channel_limits(radios)
        shared[prefix + 'mode_map_invalid'] = any(
            r.wifi_info and r.wifi_info.mode_map_invalid for r in radios if r is not None)
    return shared


def form_wifi_choices(shared, dual, mode, peer_mode, *, width='', peer_width=''):
    """Both the editor and preview use the exact same mode-dependent options."""
    common = 'dual_' if dual else ''
    options = {key: shared.get(common + key, ()) for key in ('security_mode', 'transmit_power')}
    for prefix, selected, selected_width in (('', mode, width), ('peer_', peer_mode, peer_width)):
        pairs = shared.get(prefix + 'mode_bandwidths', ())
        options[prefix + 'channel'] = channels_for_width(shared, selected_width, prefix)
        options[prefix + 'operating_mode'] = tuple(dict.fromkeys(m for m, _ in pairs))
        options[prefix + 'channel_bandwidth'] = tuple(w for m, w in pairs if m == selected)
    return options


def _common_slots(infos):
    """Keep the device's original group numbers, even when a group was skipped."""
    if any(not info or not info.slots for info in infos):
        return None
    by_index = [{s.index: s for s in info.slots} for info in infos]
    options = []
    for index in by_index[0]:
        if not all(index in slots for slots in by_index):
            continue
        kinds = {slots[index].kind for slots in by_index}
        states = {slots[index].enabled for slots in by_index}
        kind = kinds.pop() if len(kinds) == 1 else '类型不一致'
        enabled = ('状态不一致' if len(states) > 1 else
                   {True: '开启', False: '关闭', None: '状态未报告'}[states.pop()])
        options.append((index, ' · '.join(filter(None, (index, kind, enabled)))))
    return tuple(options)


def editor_common_choices(statuses):
    """Preserve valid single-field edits even if the radios use different mode/width pairs."""
    six = statuses[0].band == '6G'
    shared = common_6g_choices(statuses) if six else common_wifi_choices(statuses)
    infos = [s.wifi_6g_info if six else s.wifi_info for s in statuses]
    slots = _common_slots(infos)
    if slots is not None:
        shared['ssid_slots'] = slots
    if not six:
        if any(s.peer_radio is None for s in statuses):
            shared['dual_ssid_slots'] = ()
        else:
            dual_slots = _common_slots(infos + [s.peer_radio.wifi_info for s in statuses])
            if dual_slots is not None:
                shared['dual_ssid_slots'] = dual_slots
    for prefix in (('',) if six else ('', 'peer_')):
        modes = widths = compatible_modes = None
        for status in statuses:
            radio = status.peer_radio if prefix else status
            if radio is None:
                modes = widths = compatible_modes = ()
                break
            if six:
                pairs = common_6g_choices([status])['mode_bandwidths']
            else:
                pairs = _radio_choices(radio, len(statuses) == 1 and not prefix)['mode_bandwidths']
            # When only one value will be written, the other value stays specific to each DUT.
            available = tuple(dict.fromkeys(m for m, _ in pairs))
            keep_width = tuple(m for m, w in pairs if w == radio.channel_bandwidth)
            keep_mode = tuple(w for m, w in pairs if m == radio.operating_mode)
            modes = available if modes is None else _intersect(modes, available)
            widths = keep_mode if widths is None else _intersect(widths, keep_mode)
            compatible_modes = keep_width if compatible_modes is None else _intersect(compatible_modes, keep_width)
        shared[prefix + 'modes'] = modes
        shared[prefix + 'widths_for_current_mode'] = widths
        shared[prefix + 'modes_for_current_width'] = compatible_modes
    return shared


def editor_wifi_choices(shared, dual, mode, peer_mode, *, six_ghz=False, width='', peer_width=''):
    options = (form_6g_choices(shared, mode, width) if six_ghz
               else form_wifi_choices(shared, dual, mode, peer_mode, width=width, peer_width=peer_width))
    for prefix, selected in (('', mode), ('peer_', peer_mode)):
        if prefix and six_ghz:
            continue
        if prefix + 'modes' in shared:
            options[prefix + 'operating_mode'] = shared[prefix + 'modes']
        if not selected:
            options[prefix + 'channel_bandwidth'] = shared.get(prefix + 'widths_for_current_mode', ())
    return options


def editor_wifi_conflict(shared, values, *, six_ghz=False, assigned_channels=()):
    """Only active radios affect the current page. Blank fields retain each DUT's own values."""
    band = '6G' if six_ghz else values.get('band', '')
    dual = not six_ghz and values.get('dual_band_enabled') is True
    slots = shared.get('dual_ssid_slots' if dual else 'ssid_slots')
    index = values.get('ssid_index')
    if index and slots is not None and not any(i == index for i, _ in slots):
        if dual:
            return f'SSID 索引 {index} 不是两个频段的共同索引，请更换索引或取消双频合一'
        return f'SSID 索引 {index} 不在目标共同支持范围内，请重新查询'
    radios = [('', band)]
    if dual:
        radios.append(('peer_', '5G' if band == '2.4G' else '2.4G'))
    for prefix, label in radios:
        mode, width, channel = (values.get(prefix + key) or ''
                                for key in ('operating_mode', 'channel_bandwidth', 'channel'))
        checked = shared
        if prefix + 'channel' in assigned_channels:
            # The per-DUT preview checks the assigned channel against the pending width.
            checked = dict(shared)
            checked.pop(prefix + 'channel_limits', None)
            channel = ''
        conflict = radio_conflict(checked, mode, width, channel, band=label, prefix=prefix)
        if conflict:
            return conflict
        if channel and prefix + 'channel' in shared and channel not in shared[prefix + 'channel']:
            return f'{label} 信道 {channel} 不在目标共同支持范围内，请重新选择信道'
    return ''
