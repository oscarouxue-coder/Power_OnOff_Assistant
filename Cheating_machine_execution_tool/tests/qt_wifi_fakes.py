"""Real WiFi batch/single/core code with dictionary-backed UBUS and fake time."""
from types import SimpleNamespace
import threading
import test_dut_wifi_config as core_fixtures
from qt_dut_fakes import DutHarness
from src.services.dut_advanced_config_service import run_dut_advanced_config_batch, run_single_dut_advanced_config
from src.services.dut_status_query_service import run_dut_status_query_batch, run_single_dut_status_query


class WifiHarness(DutHarness):
    def __init__(self):
        super().__init__()
        self.states={}
        self.events=[]
        self.sessions=[]
        self.shared=[]
        self.mapping_count=8
        self.dual_mappings={}
        self.settle_entered=threading.Event()
        self.release_settle=threading.Event();self.release_settle.set()
        self.mismatch=False
        self.lock=threading.RLock()

    def state(self,channel):
        with self.lock:
            return self.states.setdefault(channel,core_fixtures._FakeWifiClient())

    def dual_fixture(self, channel):
        """Separate SSID lists with a 5G-only slot and width-dependent channels."""
        state = self.state(channel)
        self.dual_mappings = {'2G': '1,1,1@1,4,4', '5G': '2,2,2@2,5,5@2,6,6'}
        for suffix in (1, 2, 4, 5, 6):
            band = 1 if suffix in (1, 4) else 2
            path = f'Device.WiFi.SSID.{10 + suffix}.'
            ssid = state.ssids.setdefault(path, dict(X_SDMC_Instance=10 + suffix, SSID=f'Extra{suffix}'))
            ssid.update(Enable=suffix <= 2, LowerLayers=f'Device.WiFi.Radio.{30 + band}.',
                        X_SDMC_MODE='guest' if suffix in (4, 5) else 'fronthaul',
                        X_SDMC_isClubWifi='1' if suffix == 6 else '0')
            original = state.aps[f'Device.WiFi.AccessPoint.{20 + band}.']
            state.aps[f'Device.WiFi.AccessPoint.{20 + suffix}.'] = dict(
                original, X_SDMC_Instance=20 + suffix, SSIDReference=path,
                Status='Up' if suffix <= 2 else 'Down',
                Security=dict(original['Security'], ModesSupported='WPA2-Personal,OWE', EncryptionMode='AES'))
        two = state.radios['Device.WiFi.Radio.31.']
        del two['X_SDMC_ChannelEnabled']
        two.update(AutoChannelEnable=True, Channel=8, CurrentOperatingChannelBandwidth='20MHz',
                   X_SDMC_ChannelsSupported='auto,1,6,8,11', X_SDMC_ChannelsInfo={'Utilization': 76})
        channels = ['auto', *range(36, 65, 4), *range(149, 166, 4)]
        state.radios['Device.WiFi.Radio.32.'].update(
            CurrentOperatingChannelBandwidth='160MHz', X_SDMC_ChannelsInfo={'Utilization': 34},
            TransmitPower='100', X_SDMC_ChannelsSupported=','.join(map(str, channels)),
            X_SDMC_ChanBWMap={'20MHz': channels, '40MHz': channels[:-1],
                             '80MHz': channels[:-1], '160MHz': channels[:-5]})
        return state

    def client(self,request):
        state=self.state(request.channel)
        session=SimpleNamespace(closed=False)
        def get(sid,path,optional=None):
            mappings = {'2G': '1,1,1', '5G': '2,2,2', '6G': state.mapping_6g}
            band = path.rsplit('_', 1)[-1]
            if band in mappings and path == 'Device.WiFi.X_SDMC_Mapping_' + band:
                state.calls.append(('get',sid,path,optional))
                value = mappings[band]
                groups = self.dual_mappings.get(band, '@'.join([value]*self.mapping_count) if value else '')
                return [0,{'X_SDMC_Mapping_'+band:groups}]
            return state.bbfdm_get(sid,path,optional)
        def close():session.closed=True
        session.login=lambda *a:'fixture-session'
        session.logout=lambda *a:None
        session.close=close
        session.bbfdm_get=get
        session.call=state.call
        self.sessions.append(session)
        return session

    def pause(self,seconds,stop,channel):
        with self.lock:self.events.append(('wait',channel,seconds))
        if seconds==60:
            self.settle_entered.set()
            while not self.release_settle.wait(.01):
                if stop.is_set():self.stop_seen.set()
            if self.mismatch:
                for state in self.states.values():
                    for ssid in state.ssids.values():ssid['SSID']='fixture-mismatched-readback'

    def configure(self,request,**kwargs):
        self._wait(request,kwargs['stop_event'])
        with self.lock:self.events.append((kwargs.get('wifi_phase','configure'),request.channel,request.settings.ssid))
        if kwargs.get('wifi_phase')=='verify' and self.mismatch:
            for ssid in self.state(request.channel).ssids.values():ssid['SSID']='fixture-mismatched-readback'
        return run_single_dut_advanced_config(request,**kwargs,network_prepare_fn=self._prepare,
            bind_waiter=lambda *a:True,client_factory=lambda *a,**kw:self.client(request),
            sleep_fn=lambda seconds:self.pause(seconds,kwargs['stop_event'],request.channel))

    def configure_batch(self,requests,**kwargs):
        self.workers.append(kwargs['max_workers']);self.shared.append(kwargs.get('shared_wifi_settle',False))
        return run_dut_advanced_config_batch(requests,single_runner=self.configure,
            sleep_fn=lambda seconds:self.pause(seconds,kwargs['stop_event'],'batch'),**kwargs)

    def query(self,request,feature,**kwargs):
        self._wait(request,kwargs['stop_event'])
        return run_single_dut_status_query(request,feature,**kwargs,network_prepare_fn=self._prepare,
            bind_waiter=lambda *a:True,client_factory=lambda *a,**kw:self.client(request),sleep_fn=lambda seconds:None)

    def query_batch(self,requests,feature,**kwargs):
        self.workers.append(kwargs['max_workers'])
        return run_dut_status_query_batch(requests,feature,single_runner=self.query,**kwargs)
