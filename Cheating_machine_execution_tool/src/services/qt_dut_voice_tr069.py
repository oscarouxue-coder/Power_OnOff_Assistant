"""Prepare Voice and TR069 editor requests for the existing DUT services."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass, fields
from urllib.parse import urlsplit
from uuid import uuid4

from src.models.capabilities import CapabilityError
from src.models.ai_session_scope import dut_label
from src.models.dut_config_models import DutAdvancedConfigRequest, DutTr069Settings, DutVoiceSettings
from src.models.dut_voice_tr069_form import voice_choice_options
from src.services.dut_advanced_config_service import validate_dut_advanced_request
from src.services.dut_management_patch import TR069_FIELDS, VOICE_FIELDS, has_value, masked_password
from src.services.dut_voice_batch import ACCOUNT_FIELDS, SEQUENCE_FIELDS, voice_batch_settings


MODELS = {'voice': DutVoiceSettings, 'tr069': DutTr069Settings}
ACTION_LABELS = {
    'voice_query': '语音状态查询',
    'voice_configure': '语音配置',
    'tr069_query': 'TR069状态查询',
    'tr069_configure': 'TR069配置',
}
PRIVATE_FIELDS = {'voice': ('auth_password',), 'tr069': ('acs_password', 'connection_request_password')}
EDITOR_FIELDS = {key: {item.name for item in fields(model) if not item.name.startswith('supported_')}
                 for key, model in MODELS.items()}


def redact_acs_url(url):
    """Keep user info out of summaries and results if the URL contains it."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return '（地址格式不正确）'
    if '@' not in parsed.netloc:
        return url
    return parsed._replace(netloc=parsed.netloc.rsplit('@', 1)[1]).geturl()


@dataclass(frozen=True)
class QueryIdentity:
    binding: tuple
    channels: tuple
    username: str
    password: str
    line_index: str


@dataclass(frozen=True)
class PrivateQuery:
    identifier: str
    identity: QueryIdentity
    settings: dict | None
    all_succeeded: bool
    choices: dict
    supported_fields: tuple


def _intersection(groups):
    """Preserve the first DUT's display order, never its exclusive capabilities."""
    return tuple(item for item in groups[0] if all(item in group for group in groups[1:]))


def _common_settings(feature, rows):
    first = rows[0]
    choices, supported = {}, ()
    if feature == 'voice':
        choices_by_target = [voice_choice_options(row) for row in rows]
        choices = {key: _intersection([items[key] for items in choices_by_target])
                   for key in choices_by_target[0]}
        names = VOICE_FIELDS.keys()
    else:
        supported = _intersection([row.supported_fields for row in rows])
        names = TR069_FIELDS.keys() & set(supported)
    values = {}
    for key in names:
        if key.startswith('codec_'):
            continue
        value = getattr(first, key)
        if not has_value(value) or any(getattr(row, key) != value for row in rows[1:]):
            continue
        if key in PRIVATE_FIELDS[feature] and masked_password(value):
            continue
        values[key] = value
    if feature == 'voice':
        values['line_index'] = first.line_index
        values['codecs'] = [
            codec if has_value(codec) and all(row.codecs[i] == codec for row in rows[1:]) else ''
            for i, codec in enumerate(first.codecs)
        ]
    return values, choices, supported


def _voice_patch(raw, line_index, choices):
    if raw.pop('line_index', line_index) != line_index:
        raise CapabilityError('target_changed', '语音线路索引与本次查询或配置不一致')
    codecs = tuple(raw.pop('codecs', ('',) * 5))
    if len(codecs) != 5:
        raise CapabilityError('invalid_parameters', '语音编码须保留 5 个位置，未配置的位置留空')
    write_fields = frozenset(raw) | {f'codec_{i}' for i, value in enumerate(codecs, 1) if has_value(value)}
    # An empty intersection is not the same as a missing capability list.
    for key, title in (('dtmf_method', 'DTMF'), ('sip_mode', 'SIP 模式'), ('codecs', '编码')):
        selected = any(has_value(value) for value in codecs) if key == 'codecs' else key in raw
        if selected and not choices[key]:
            raise CapabilityError('invalid_parameters', f'所选目标没有共同支持的{title}')
    settings = DutVoiceSettings(
        line_index=line_index, codecs=codecs, supported_dtmf_methods=choices['dtmf_method'],
        supported_sip_modes=choices['sip_mode'], supported_codecs=choices['codecs'], **raw,
    )
    return settings, write_fields


def _tr069_patch(raw, supported):
    manual = raw.pop('manual_inform', False)
    if supported is not None:
        if manual and 'manual_inform' not in supported:
            raise CapabilityError('invalid_parameters', '所选目标未全部报告手动 Inform 能力')
        raw = {key: value for key, value in raw.items() if key in supported}
    settings = DutTr069Settings(manual_inform=manual, supported_fields=supported or (), **raw)
    return settings, frozenset(raw)


class QtDutVoiceTr069:
    def __init__(self, owner):
        self.owner = owner
        self.queries = {}

    def _identity(self, binding, channels, requests, line_index):
        request = requests[0]
        return QueryIdentity(binding, tuple(channels), request.username, request.password, line_index)

    def _match(self, feature, identity):
        cached = self.queries.get(feature)
        return cached if cached is not None and cached.identity == identity else None

    def prepare(self, arguments, requests):
        feature, action = arguments['action'].rsplit('_', 1)
        line_index = arguments.get('line_index', '1') if feature == 'voice' else ''
        if feature == 'voice' and line_index not in tuple(str(n) for n in range(1, 9)):
            raise CapabilityError('invalid_parameters', '语音线路索引必须为1–8')
        options = dict(feature=feature, line_index=line_index, settings=None, advanced=(), source_query_id='')
        if action == 'query':
            return options

        identity = self._identity(self.owner.execution._binding(), arguments['channel_ids'], requests, line_index)
        cached = self._match(feature, identity)
        source_id = cached.identifier if cached else ''
        if arguments.get('query_id') and arguments['query_id'] != source_id:
            raise CapabilityError('query_expired', '查询的版本、目标或凭据已变化，请重新查询')
        observed = cached if cached and cached.all_succeeded and arguments.get('query_id') != '' else None
        if arguments.get('query_id') and observed is None:
            raise CapabilityError('query_required', '不能使用失败的查询结果，请重新查询或清空后手动填写')
        raw = arguments.get('settings', {})
        if raw.keys() - EDITOR_FIELDS[feature]:
            raise CapabilityError('invalid_parameters', '参数包含不属于此页的字段')
        raw = {key: value for key, value in raw.items() if key == 'codecs' or has_value(value)}
        if 'voice_batch' in arguments:
            choices = observed.choices if observed else voice_choice_options(DutVoiceSettings())
            numbers = arguments['channel_ids']
            drafts = voice_batch_settings(raw, arguments['voice_batch'], numbers)
            advanced = []
            for number, request, draft in zip(numbers, requests, drafts):
                settings, write_fields = _voice_patch(draft, line_index, choices)
                item = DutAdvancedConfigRequest(**asdict(request), feature='voice', settings=settings,
                                                write_fields=write_fields, verify_voice_identity=True)
                errors = validate_dut_advanced_request(item)
                if errors:
                    raise CapabilityError('invalid_parameters', f'{dut_label(number)} · ' + '；'.join(errors))
                advanced.append(item)
            return dict(options, settings=advanced[0].settings, advanced=tuple(advanced),
                        source_query_id=source_id, write_fields=advanced[0].write_fields - set(ACCOUNT_FIELDS),
                        voice_batch=True, voice_rows=self._voice_rows(numbers, advanced))
        if feature == 'voice':
            choices = observed.choices if observed else voice_choice_options(DutVoiceSettings())
            settings, write_fields = _voice_patch(raw, line_index, choices)
        else:
            settings, write_fields = _tr069_patch(raw, observed.supported_fields if observed else None)
        advanced = tuple(DutAdvancedConfigRequest(**asdict(request), feature=feature,
                                                   settings=settings, write_fields=write_fields)
                         for request in requests)
        errors = dict.fromkeys(error for request in advanced for error in validate_dut_advanced_request(request))
        if errors:
            message = '；'.join(errors)
            if feature == 'tr069' and settings.acs_url:
                message = message.replace(settings.acs_url, redact_acs_url(settings.acs_url))
            raise CapabilityError('invalid_parameters', message)
        return dict(options, settings=settings, advanced=advanced, source_query_id=source_id, write_fields=write_fields)

    @staticmethod
    def _voice_rows(numbers, advanced):
        return tuple(dict(number=number, line_index=target.settings.line_index,
            **{key: getattr(target.settings, key) if key in target.write_fields else ''
               for key in SEQUENCE_FIELDS},
            password_action='下发密码' if 'auth_password' in target.write_fields else '保留原值')
            for number, target in zip(numbers, advanced))

    def recheck(self, options, ids, requests):
        if options['settings'] is None:
            return
        identity = self._identity(self.owner.execution._binding(), ids, requests, options['line_index'])
        cached = self._match(options['feature'], identity)
        if (cached.identifier if cached else '') != options['source_query_id']:
            raise CapabilityError('query_expired', '确认期间查询能力已变化，请重新确认')

    def finish_query(self, options, values, ids, requests, binding):
        identity = self._identity(binding, ids, requests, options['line_index'])
        feature = options['feature']
        all_succeeded = bool(values) and len(values) == len(requests) and all(
            value.ok and value.request == request and value.feature == feature
            and isinstance(value.settings, MODELS[feature])
            and (feature != 'voice' or (value.settings.line_index == options['line_index']
                                        and len(value.settings.codecs) == 5))
            for value, request in zip(values, requests)
        )
        observed, choices, supported = None, {}, ()
        if all_succeeded:
            observed, choices, supported = _common_settings(feature, [value.settings for value in values])
        with self.owner.lock:
            self.queries[feature] = PrivateQuery(uuid4().hex, identity, observed, all_succeeded, choices, supported)

    def snapshot(self):
        with self.owner.lock:
            return {feature: dict(query_id=query.identifier, channel_ids=list(query.identity.channels),
                line_index=query.identity.line_index, all_succeeded=query.all_succeeded,
                settings=deepcopy(query.settings),
                **({'choices': dict(query.choices)} if feature == 'voice' else {'supported_fields': query.supported_fields}))
                for feature, query in self.queries.items()}

    @staticmethod
    def public_settings(settings, feature):
        values = asdict(settings)
        for key in PRIVATE_FIELDS[feature]:
            values.pop(key, None)
        if feature == 'tr069':
            values['acs_url'] = redact_acs_url(values['acs_url'])
        return values

    @staticmethod
    def secrets(settings, feature):
        secrets = [getattr(settings, key) for key in PRIVATE_FIELDS[feature]]
        if feature == 'tr069':
            safe_url = redact_acs_url(settings.acs_url)
            if safe_url != settings.acs_url:
                secrets.append(settings.acs_url)
        return tuple(secret for secret in secrets if secret)

    def recorded(self, options):
        feature = options['feature']
        settings = options['settings']
        data = {'line_index': options['line_index']} if feature == 'voice' else {}
        if settings is not None:
            selected = options['write_fields']
            data['settings'] = {k: v for k, v in self.public_settings(settings, feature).items()
                                if k in selected}
            if feature == 'voice':
                data['settings'].update({f'codec_{i}': value for i, value in enumerate(settings.codecs, 1)
                                         if f'codec_{i}' in selected})
                if options.get('voice_batch'):
                    data['assignments'] = options['voice_rows']
            else:
                data['manual_inform'] = settings.manual_inform
        return {feature: data}

    @staticmethod
    def summary(options):
        settings = options['settings']
        feature = options['feature']
        text = '\n语音线路=' + options['line_index'] if feature == 'voice' else ''
        if settings is None:
            return text
        labels = VOICE_FIELDS if feature == 'voice' else TR069_FIELDS
        items = []
        for key, title in labels.items():
            if key not in options['write_fields']:
                continue
            if key in PRIVATE_FIELDS[feature]:
                value = '已填写'
            elif key.startswith('codec_'):
                value = settings.codecs[int(key[-1]) - 1]
            elif key == 'acs_url':
                value = redact_acs_url(settings.acs_url)
            else:
                value = getattr(settings, key)
                if isinstance(value, bool):
                    value = '启用' if value else '关闭'
            items.append(f'{title}={value}')
        if items:
            text += '\n本次下发：' + '，'.join(items)
        if feature == 'tr069':
            text += '\n配置后手动 Inform：' + ('启用' if settings.manual_inform else '关闭')
        return text
