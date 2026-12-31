"""Build the WiFi editor's private query and immutable per-target writes."""
from copy import deepcopy
from dataclasses import asdict, replace
import uuid

from src.models.ai_session_scope import dut_label, dut_labels
from src.models.capabilities import CapabilityError
from src.models.dut_config_models import DUT_WIFI_BANDS, DutWifiSettings, DutWifiRadioSettings, DutAdvancedConfigRequest
from src.models.dut_wifi_6g import (validate_6g_target, validate_wifi_radio, validate_wifi_security,
                                  validate_wifi_target)
from src.models.dut_wifi_form import (editor_common_choices, editor_wifi_choices, editor_wifi_conflict,
                                      wifi_choice_options, wifi_editor_defaults)
from src.services.dut_advanced_config_service import (build_dut_wifi_settings_sequence, merge_wifi_channel_assignments,
    validate_dut_advanced_request, WIFI_CHANNEL_WRITE_FIELDS)


_WIFI_FIELDS = {
    'ssid': 'SSID', 'password': 'WiFi 密码', 'security_mode': '认证模式', 'enabled': '启用 WiFi',
    'hidden': '隐藏 SSID', 'dual_band_enabled': '双频合一', 'channel': '信道',
    'channel_bandwidth': '带宽', 'operating_mode': '协议', 'transmit_power': '发射功率',
    'max_associations': '最大接入数', 'wmm_enabled': 'WMM',
}
_PEER_FIELDS = ('channel', 'channel_bandwidth', 'operating_mode')


def _filled(value):
    return value is not None and (not isinstance(value, str) or bool(value.strip()))


def _matching_fields(statuses, fields):
    return {key: getattr(statuses[0], key) for key in fields
            if _filled(getattr(statuses[0], key))
            and all(getattr(status, key) == getattr(statuses[0], key) for status in statuses[1:])}


def _shared_form(statuses):
    """Only reported values identical on every DUT are eligible for autofill."""
    first = statuses[0]
    values = _matching_fields(statuses, _WIFI_FIELDS)
    values.update(band=first.band, ssid_index=first.ssid_index)
    if first.band == '6G':
        values.pop('dual_band_enabled', None)
    elif all(status.peer_radio is not None for status in statuses):
        peers = [status.peer_radio for status in statuses]
        values['peer_radio'] = dict(band=peers[0].band, **_matching_fields(peers, _PEER_FIELDS))
    return values


def wifi_editor_settings(raw, band, index, *, allow_hidden_peer=False, allow_empty=False):
    """Freeze only explicit settings. Older GUI clients also submit the hidden radio."""
    raw = {key: value for key, value in raw.items() if _filled(value)}
    if raw.pop('band', band) != band or raw.pop('ssid_index', index) != index:
        raise CapabilityError('target_changed', 'WiFi频段或SSID索引与当前页面不一致')
    other = raw.pop('peer_radio', None)
    if raw.keys() - _WIFI_FIELDS.keys():
        raise CapabilityError('invalid_parameters', 'WiFi 参数含有其它页面字段')
    if other is not None:
        if not isinstance(other, dict) or other.keys() - {*_PEER_FIELDS, 'band', 'transmit_power'}:
            raise CapabilityError('invalid_parameters', '双频合一包含未知的射频字段')
        if not allow_hidden_peer and raw.get('dual_band_enabled') is not True:
            raise CapabilityError('invalid_parameters', '未明确开启双频合一，不能配置另一频段')
    if band == '6G':
        if raw.pop('dual_band_enabled', False) or other is not None:
            raise CapabilityError('invalid_parameters', '6G WiFi 仅允许配置当前频段')
    fields = set(raw)
    if raw.get('security_mode') in ('None', 'OWE'):
        fields.discard('password')
    peer = None
    if raw.get('dual_band_enabled'):
        peer_band = '5G' if band == '2.4G' else '2.4G'
        other = {key: value for key, value in (other or {}).items() if _filled(value)}
        if other.pop('band', peer_band) != peer_band:
            raise CapabilityError('target_changed', '双频合一的另一频段有误')
        power = raw.get('transmit_power', '')
        if other.pop('transmit_power', power) != power:
            raise CapabilityError('invalid_parameters', '两个频段必须使用相同的公共发射功率')
        fields.update('peer_' + key for key in other)
        peer = DutWifiRadioSettings(band=peer_band, transmit_power=power, **other)
    if not fields and not allow_empty:
        raise CapabilityError('invalid_parameters', '请至少填写一项需要下发的配置')
    return DutWifiSettings(band=band, ssid_index=index, peer_radio=peer, **raw), frozenset(fields)


def wifi_write_sequence(arguments, feature, index, *, allow_hidden_peer=False):
    assignments = arguments.get('channel_assignments')
    settings, fields = wifi_editor_settings(arguments.get('settings', {}), DUT_WIFI_BANDS[feature], index,
        allow_hidden_peer=allow_hidden_peer, allow_empty=assignments is not None)
    try:
        sequence = build_dut_wifi_settings_sequence(settings, len(arguments['channel_ids']),
            increment_enabled=arguments.get('increment_ssid', False),
            increment_segment=arguments.get('ssid_increment_segment'))
    except ValueError as error:
        raise CapabilityError('invalid_parameters', str(error)) from None
    if assignments is not None:
        sequence, fields = merge_wifi_channel_assignments(sequence, fields, arguments['channel_ids'], assignments)
    return settings, sequence, fields


def _check_choices(settings, fields, cache):
    shared = cache['choices']
    peer = settings.peer_radio
    selected = dict(band=settings.band, ssid_index=settings.ssid_index,
                    dual_band_enabled=settings.dual_band_enabled)
    for prefix, radio in (('', settings), ('peer_', peer)):
        selected.update({prefix + key: getattr(radio, key) for key in _PEER_FIELDS if prefix + key in fields})
    conflict = editor_wifi_conflict(shared, selected, six_ghz=settings.band == '6G')
    if conflict:
        raise CapabilityError('invalid_parameters', conflict)
    options = editor_wifi_choices(
        shared, settings.dual_band_enabled, selected.get('operating_mode', ''),
        selected.get('peer_operating_mode', ''), six_ghz=settings.band == '6G',
        width=selected.get('channel_bandwidth', ''), peer_width=selected.get('peer_channel_bandwidth', ''))
    for name in fields.intersection(options):
        key = name.removeprefix('peer_')
        radio = peer if name.startswith('peer_') else settings
        if getattr(radio, key) not in options[name]:
            raise CapabilityError('invalid_parameters', f'{radio.band} WiFi {_WIFI_FIELDS[key]}不在目标共同支持范围内')
    for status in cache['statuses']:
        if settings.band == '6G':
            errors = validate_6g_target(settings, status, fields)
        else:
            errors = validate_wifi_target(settings, status, fields)
            if not errors and settings.dual_band_enabled:
                other = status.peer_radio
                if other is None:
                    raise CapabilityError('invalid_parameters', '另一频段没有对应的 SSID 索引')
                radio_fields = {k for k in _PEER_FIELDS if 'peer_' + k in fields} | (fields & {'transmit_power'})
                errors = validate_wifi_radio(peer, other, radio_fields) or validate_wifi_security(
                    settings, other.original.security_mode if other.original else '',
                    other.supported_security_modes, fields, other.band)
        if errors:
            raise CapabilityError('invalid_parameters', '；'.join(errors))
    return options


def _project(settings, fields):
    """Use the same selection for preview and durable arguments, excluding credentials."""
    result = {key: getattr(settings, key) for key in _WIFI_FIELDS if key in fields and key != 'password'}
    if settings.peer_radio is not None:
        peer = {key: getattr(settings.peer_radio, key) for key in _PEER_FIELDS if 'peer_' + key in fields}
        if peer:
            result['peer_radio'] = dict(band=settings.peer_radio.band, **peer)
    return result


def _radio_impact(info, index):
    slots = info.slots if info else ()
    radio = next((slot.radio for slot in slots if slot.index == index), None)
    if radio is None:
        return '同射频的其他 SSID'
    others = [slot.index for slot in slots if slot.radio == radio and slot.index != index]
    return '同射频的 SSID ' + '、'.join(others) if others else ''


def _preview_changes(advanced, ids, statuses):
    """Compare the final per-DUT inputs with the query without copying secrets into the preview."""
    differences, shared_radio = {}, {}
    for i, (number, request) in enumerate(zip(ids, advanced)):
        current = statuses[i] if statuses else None
        settings = request.settings
        sides = [('', settings, current)]
        if settings.dual_band_enabled:
            sides.append(('peer_', settings.peer_radio, current.peer_radio if current else None))
        for prefix, target, actual in sides:
            caption = target.band + ' · ' if len(sides) > 1 else ''
            groups = {'变更': [], '原值重发': [], '原值未知': []}
            writes_radio = False
            for key, label in _WIFI_FIELDS.items():
                field = prefix + key if key in _PEER_FIELDS else key
                if field not in request.write_fields or (prefix and key == 'dual_band_enabled'):
                    continue
                radio = key in _PEER_FIELDS or key == 'transmit_power'
                writes_radio |= radio
                # The other AP owns its own SSID, switches and authentication.
                # Its key is intentionally absent from the read-only snapshot.
                original = actual.original if actual and prefix and not radio else actual
                before = getattr(original, key, None)
                if not _filled(before):
                    group = '原值未知'
                elif before == getattr(target if radio else settings, key):
                    group = '原值重发'
                else:
                    group = '变更'
                groups[group].append(label)
            line = ' · '.join(name + ' ' + '、'.join(labels) for name, labels in groups.items() if labels)
            if line:
                differences.setdefault(caption + line, []).append(number)
            if writes_radio:
                info = actual and (actual.wifi_6g_info if actual.band == '6G' else actual.wifi_info)
                scope = _radio_impact(info, settings.ssid_index)
                if scope:
                    shared_radio.setdefault(caption + '下发射频参数可能影响' + scope, []).append(number)
    lines = [f'{dut_labels(numbers)} · {text}' for text, numbers in differences.items()]
    lines.extend(f'{dut_labels(numbers)} · {text}' for text, numbers in shared_radio.items())
    if not statuses:
        lines.append('未使用查询结果，写入前逐台核对设备能力，冲突的样机不会下发。')
    return '\n'.join(lines)


def _target_channels(cache):
    """Project only the current and eligible channels, keyed by DUT identity."""
    targets = {}
    for number, status in zip(cache['ids'], cache['statuses']):
        profile = editor_common_choices((status,))
        peer = status.peer_radio
        for prefix, radio in (('', status), ('peer_', peer)):
            if radio is None:
                continue
            info = radio.wifi_6g_info if radio.band == '6G' else radio.wifi_info
            if not radio.supported_channels and not (info and info.bandwidth_channels):
                profile[prefix + 'channel'] = (radio.channel,) if radio.channel else ()
        candidates = editor_wifi_choices(profile, False, status.operating_mode, '',
            six_ghz=status.band == '6G', width=status.channel_bandwidth)['channel']
        validate = validate_6g_target if status.band == '6G' else validate_wifi_target
        choices = tuple(channel for channel in candidates if not validate(
            replace(status, channel=channel, dual_band_enabled=False, peer_radio=None), status,
            WIFI_CHANNEL_WRITE_FIELDS))
        targets[number] = dict(current=status.channel, peer_current=peer.channel if peer else '',
                               choices=choices, profile=profile)
    return targets


class QtDutWifi:
    FEATURES = tuple(DUT_WIFI_BANDS)
    ACTIONS = tuple(f + suffix for f in FEATURES for suffix in ('_query', '_configure'))

    def __init__(self, owner):
        self.owner = owner
        self.queries = {}

    def prepare(self, arguments, requests):
        action = arguments['action']
        feature = action.rsplit('_', 1)[0]
        ssid_index = arguments.get('ssid_index', '1')
        if ssid_index not in tuple(str(n) for n in range(1, 9)):
            raise CapabilityError('invalid_parameters', 'SSID索引必须为1–8')
        if action.endswith('_query'):
            if 'channel_assignments' in arguments:
                raise CapabilityError('invalid_parameters', '查询不能包含信道分配')
            return dict(settings=None, feature=feature, ssid_index=ssid_index, increment=False, advanced=())
        cache = self.queries.get(feature)
        compatible = self._compatible(cache, arguments, requests, ssid_index)
        if arguments.get('query_id') and (not compatible or arguments['query_id'] != cache['query_id']):
            raise CapabilityError('query_expired', 'WiFi查询目标/凭据/索引/版本已变化，请重新查询')
        # The editor sends an explicit empty ticket after invalidating a selection.
        # Older GUI clients which omit the key still inherit a compatible cache.
        use_query = compatible and cache['all_succeeded'] and arguments.get('query_id') != ''
        if arguments.get('query_id') and not use_query:
            raise CapabilityError('query_required', '不能使用失败的查询结果，请重新查询或清空后手动填写')
        batch = 'channel_assignments' in arguments
        if not batch and ('settings' not in arguments or 'increment_ssid' not in arguments):
            raise CapabilityError('invalid_parameters', '必须明确WiFi参数和SSID递增选择')
        settings, sequence, fields = wifi_write_sequence(arguments, feature, ssid_index, allow_hidden_peer=True)
        assigned_peer = batch and 'peer_channel' in arguments['channel_assignments'][0]
        ids = arguments['channel_ids']
        statuses = cache['statuses'] if use_query else ()
        targets = cache['target_channels'] if use_query else {}
        options = wifi_choice_options(wifi_editor_defaults(feature))
        if use_query and not batch:
            options = _check_choices(settings, fields, cache)
        if batch and not use_query:
            options['channel'] = ()
            if assigned_peer:
                options['peer_channel'] = ()
        advanced = []
        for index, (number, request, expected) in enumerate(zip(ids, requests, sequence)):
            try:
                choices = (_check_choices(expected, fields, dict(choices=targets[number]['profile'],
                            statuses=(statuses[index],))) if use_query and batch else options)
                write = DutAdvancedConfigRequest(**asdict(request), feature=feature,
                    settings=self._with_choices(expected, choices), write_fields=fields)
                errors = validate_dut_advanced_request(write)
                if errors:
                    raise CapabilityError('invalid_parameters', '；'.join(errors))
            except CapabilityError as error:
                if not batch:
                    raise
                raise CapabilityError(error.code, f'{dut_label(number)} · {error}') from None
            advanced.append(write)
        increment = arguments.get('increment_ssid', False)
        return dict(settings=settings, feature=feature, ssid_index=ssid_index,
                    increment=increment, advanced=tuple(advanced), channel_batch=batch, channel_originals=targets,
                    assigned_peer=assigned_peer,
                    shared_settle=(batch or increment) and len(advanced) > 1,
                    changes=_preview_changes(advanced, ids, statuses), source_query_id=cache['query_id'] if compatible else '')

    @staticmethod
    def _with_choices(settings, options):
        peer = settings.peer_radio
        if peer is not None:
            peer = replace(peer, supported_channels=options['peer_channel'],
                supported_bandwidths=options['peer_channel_bandwidth'], supported_modes=options['peer_operating_mode'],
                supported_transmit_powers=options['transmit_power'])
        return replace(settings, supported_channels=options['channel'], supported_bandwidths=options['channel_bandwidth'],
            supported_modes=options['operating_mode'], supported_security_modes=options['security_mode'],
            supported_transmit_powers=options['transmit_power'], peer_radio=peer)

    def recheck(self, options, ids, requests):
        if options['settings'] is None:
            return
        cache = self.queries.get(options['feature'])
        arguments = dict(channel_ids=list(ids))
        compatible = self._compatible(cache, arguments, requests, options['ssid_index'])
        current_id = cache['query_id'] if compatible else ''
        if current_id != options['source_query_id']:
            raise CapabilityError('query_expired', '确认期间WiFi查询能力已变化，请重新确认')

    def _compatible(self, cache, arguments, requests, ssid_index):
        return bool(cache and cache['ids'] == tuple(arguments['channel_ids']) and
            cache['ssid_index'] == ssid_index and cache['binding'] == self.owner.execution._binding() and
            cache['credentials'] == (requests[0].username, requests[0].password))

    def finish_query(self, feature, values, ids, requests, binding, ssid_index):
        succeeded = bool(values) and len(values) == len(ids) and all(
            row.ok and row.request == request and row.feature == feature and isinstance(row.settings, DutWifiSettings)
            and row.settings.band == DUT_WIFI_BANDS[feature] and row.settings.ssid_index == ssid_index
            for row, request in zip(values, requests))
        statuses = tuple(row.settings for row in values) if succeeded else ()
        common = _shared_form(statuses) if succeeded else None
        choices = editor_common_choices(statuses) if succeeded else {}
        with self.owner.lock:
            cache = dict(query_id=uuid.uuid4().hex, ids=ids, binding=binding,
                credentials=(requests[0].username, requests[0].password), ssid_index=ssid_index, settings=common,
                statuses=statuses, all_succeeded=succeeded, choices=choices)
            cache['target_channels'] = _target_channels(cache)
            self.queries[feature] = cache
        if not succeeded:
            return 'WiFi 查询未全部成功，未加载表单'
        return 'WiFi 已逐项回填所有目标一致的参数并更新共同选项'

    def snapshot(self):
        with self.owner.lock:
            return {feature: dict(query_id=q['query_id'], channel_ids=list(q['ids']), ssid_index=q['ssid_index'],
                settings=deepcopy(q['settings']), all_succeeded=q['all_succeeded'], choices=dict(q['choices']),
                target_channels={str(number): deepcopy(row) for number, row in q['target_channels'].items()})
                for feature, q in self.queries.items()}

    @staticmethod
    def recorded(options):
        return dict(wifi=dict(feature=options['feature'], ssid_index=options['ssid_index'],
            increment_ssid=options['increment'], shared_settle=options.get('shared_settle', False),
            targets=[dict(channel=r.channel, settings=_project(r.settings, r.write_fields)) for r in options['advanced']]))

    @staticmethod
    def summary(options):
        settings = options['settings']
        band = DUT_WIFI_BANDS[options['feature']]
        text = f'\n{band} WiFi，SSID索引={options["ssid_index"]}'
        if settings is None:
            return text
        fields = options['advanced'][0].write_fields
        values = _project(settings, fields)
        peer = values.pop('peer_radio', None)
        if options['increment']:
            values.pop('ssid')
        if options.get('channel_batch'):
            values.pop('channel')
            if options.get('assigned_peer'):
                peer.pop('channel')
        entries = []
        for key, value in values.items():
            if isinstance(value, bool):
                value = '开启' if value else '关闭'
            entries.append(f'{_WIFI_FIELDS[key]}={value}' + ('%' if key == 'transmit_power' else ''))
        if 'password' in fields:
            entries.append('WiFi 密码已填写')
        if entries:
            text += '\n' + '，'.join(entries)
        if peer and len(peer) > 1:
            text += '\n' + peer.pop('band') + ' ' + '，'.join(f'{_WIFI_FIELDS[k]}={v}' for k, v in peer.items())
        if options.get('changes'):
            text += '\n' + options['changes']
        if options['shared_settle']:
            text += '\n按原流程全部下发后统一稳定等待60秒，再按原批量机制回读校验。'
        else:
            text += '\n按原单台配置/稳定等待60秒/回读流程执行。'
        return text
