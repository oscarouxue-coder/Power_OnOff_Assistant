"""Shared property reads over HTTP UBUS or a bound, read-only Telnet session."""
import re
import socket
import threading
import time

from src.services.property_consistency_config import load_property_login, load_property_settings
from src.core.dut_ubus_config import WEB_OPTIONAL
from src.core.dut_wifi_config import resolve_wifi_paths
from src.core.property_telnet import PropertyTelnetClient, PropertyTelnetError
from src.core.ubus_http_client import UbusError, UbusHttpClient, UbusTransportError


class QueryBudget:
    """Enforce an absolute, cancelable deadline even during a partial HTTP read."""
    def __init__(self, deadline, cancelled):
        self.deadline, self.cancelled = deadline, cancelled
        self.done = threading.Event()
        self.socket = None
        self.worker = threading.Thread(target=self._watch, name='property-query-deadline', daemon=True)

    def remaining(self):
        remaining = self.deadline - time.monotonic()
        if self.cancelled() or remaining <= 0:
            raise TimeoutError('属性查询已到截止时间或取消')
        return remaining

    def watch(self, connection):
        self.socket = connection
        self.remaining()

    def _watch(self):
        while not self.done.wait(.025):
            if self.cancelled() or time.monotonic() >= self.deadline:
                connection = self.socket
                if connection is not None:
                    try:
                        connection.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                # A connection still being established has a socket timeout.
                return

    def __enter__(self):
        self.worker.start()
        return self

    def __exit__(self, *_):
        self.done.set()
        self.worker.join()


_DEVICE_FIELDS = {'software_version': 'SoftwareVersion', 'hardware_version': 'HardwareVersion',
                  'serial_number': 'SerialNumber'}


def query_properties(config_dir, binding, items, deadline, cancelled, emit, client_factory=UbusHttpClient):
    settings = load_property_settings(config_dir)
    try:
        telnet = load_property_login(config_dir, settings)
    except ValueError as error:
        emit(str(error))
        reason = 'telnet_settings_invalid' if settings['login_method'] == 'telnet' else 'credentials_unconfigured'
        return {}, reason, False
    if not settings['enabled']:
        return {}, 'credentials_unconfigured', False
    return query_with_login(settings, telnet, binding, items, deadline, cancelled, emit, client_factory)


def query_with_login(settings, telnet, binding, items, deadline, cancelled, emit, client_factory=UbusHttpClient):
    """Use login settings validated for an admitted property query."""
    values = {}
    with QueryBudget(deadline, cancelled) as budget:
        client = None
        try:
            budget.remaining()
            if telnet is not None:
                client = PropertyTelnetClient(binding['source'], binding['target'], telnet, budget, emit)
                client.login()
                session = None
            else:
                credentials = settings['ubus_credentials']
                client = client_factory(binding['source'], binding['target'], timeout=budget.remaining(), read_budget=budget)
                emit('下发 UBUS session.login')
                session = client.login(credentials['username'], credentials['password'])
            # Telnet logs the actual commands, including the firmware-specific service name.
            _read_items(items, values, client, session, emit if telnet is None else None, budget)
        except PropertyTelnetError as error:
            return values, error.reason, True
        except TimeoutError:
            return values, 'stop_requested' if cancelled() else 'timeout', client is not None
        except (UbusTransportError, OSError):
            return values, 'timeout' if time.monotonic() >= deadline else 'connection_failed', True
        except (UbusError, ValueError, TypeError):
            return values, 'protocol_error' if client is not None else 'connection_failed', True
        finally:
            if client is not None:
                client.close()
    return values, 'field_missing', True


def _read_items(items, values, client, session, emit, budget):
    cache = {}

    def read(path):
        if path not in cache:
            if emit:
                emit('下发只读 UBUS bbfdm.get ' + path)
            result = client.bbfdm_get(session, path, WEB_OPTIONAL)
            if isinstance(result, list) and len(result) > 1 and result[0] == 0 and isinstance(result[1], dict):
                cache[path] = result[1]
            else:
                cache[path] = {}
        return cache[path]

    for item in items:
        budget.remaining()
        value = _extract(item, read, client, session, cache, emit, budget)
        if value is not None:
            values[item['id']] = value


def _named_row(payload, list_name, selector):
    rows = payload.get(list_name)
    if not isinstance(rows, list):
        return {}
    matches = [row for row in rows if isinstance(row, dict) and row.get('Name') == selector]
    return matches[0] if len(matches) == 1 else {}


def _extract(item, read, client, session, cache, emit, budget):
    kind, selector = item['template'], item['selector']
    if kind in _DEVICE_FIELDS:
        field = _DEVICE_FIELDS[kind]
        path = 'Device.DeviceInfo.' + field
        payload = read(path)
        return payload.get(field, payload.get(path))
    if kind == 'lan_mac':
        return _named_row(read('Device.Ethernet.Link.'), 'Link', selector).get('MACAddress')
    if kind == 'wan_mac':
        row = _named_row(read('Device.IP.Interface.'), 'Interface', selector)
        if row.get('X_SDMC_InterfaceType') not in ('lan', 'transp'):
            return row.get('X_SDMC_MacAddress')
    if kind == 'wifi_bssid':
        band, index = selector.split('/')
        if band not in ('2.4G', '5G'):
            return None
        cache_key = ('wifi', band, index)
        if cache_key not in cache:
            try:
                def query_log(message):
                    if emit and message.startswith('TX '):
                        emit(message)
                mapping = resolve_wifi_paths(client, session, band, index, on_log=query_log,
                                             sleep_fn=lambda _: budget.remaining(), ssid_only=True)
            except (ValueError, UbusError) as error:
                if isinstance(error, UbusTransportError):
                    raise
                mapping = {}
            cache[cache_key] = mapping
        path = cache[cache_key].get('ssid', '')
        if re.fullmatch(r'Device\.WiFi\.SSID\.[1-9][0-9]{0,5}\.', path):
            payload = read(path + 'BSSID')
            return payload.get('BSSID', payload.get(path + 'BSSID'))
    if kind == 'wan_service':
        row = _named_row(read('Device.IP.Interface.'), 'Interface', selector)
        if not row or row.get('X_SDMC_InterfaceType') in ('lan', 'transp'):
            return None
        vlan = next((row[key] for key in ('VLAN', 'VLANID', 'X_SDMC_VLANID') if key in row), None)
        lower = row.get('LowerLayers')
        mode = row.get('Mode')
        if isinstance(lower, str):
            lower = lower.rstrip('.')
            if vlan is None and re.fullmatch(r'Device\.Ethernet\.VLANTermination\.[1-9][0-9]{0,5}', lower):
                path = lower + '.VLANID'
                payload = read(path)
                vlan = payload.get('VLANID', payload.get(path))
            if mode is None and re.fullmatch(r'Device\.Ethernet\.Link\.[1-9][0-9]{0,5}', lower):
                mode = 'bridge'
            elif mode is None and re.fullmatch(r'Device\.(PPP\.Interface|Ethernet\.VLANTermination)\.[1-9][0-9]{0,5}', lower):
                mode = 'router'
        if vlan is not None and mode in ('bridge', 'router'):
            return {'vlan': vlan, 'mode': mode}
    return None
