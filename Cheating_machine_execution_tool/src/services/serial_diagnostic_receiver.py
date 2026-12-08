"""Data-only passive diagnostic subscriber, independent of service/UI graphs."""

import time


class SerialDiagnosticReceiver:
    def __init__(self, lock, shutdown, trigger, redactor):
        self.lock, self.shutdown = lock, shutdown
        self.trigger, self.redactor = trigger, redactor
        self.targets = {}
        self.pending = {}
        self.on_signal = None
        self.after_crash = {}

    def __call__(self, vlan, event):
        if self.shutdown.is_set() or event.direction != 'RX':
            return
        with self.lock:
            key = vlan.casefold(), event.port.upper()
            pending = self.pending.get(key, '') + event.text
            lines = pending.replace('\r\n', '\n').replace('\r', '\n').split('\n')
            self.pending[key] = lines[-1] if len(lines[-1]) <= 8192 else ''
            for target in tuple(self.targets.values()):
                if target.port.upper() == event.port.upper() and target.vlan.casefold() == vlan.casefold():
                    for line in lines[:-1]:
                        text = self.redactor.text(line)
                        self.trigger.append(target.channel, '[串口RX] ' + text)
                        if self.on_signal and self.trigger.enabled:
                            from src.services.diagnostic_incidents import BOOT, CRASH, WIRELESS
                            record = self.after_crash.get(target.channel)
                            remaining = record[1] if record and record[0] == self.trigger.run_id else 0
                            if CRASH.search(text):
                                remaining = 24
                            elif remaining:
                                remaining -= 1
                            if remaining or CRASH.search(text) or BOOT.search(text) or WIRELESS.search(text):
                                self.after_crash[target.channel] = (self.trigger.run_id, remaining)
                                self.on_signal(dict(type='serial_signal', channel=target.channel,
                                    run_id=self.trigger.run_id, observed_at=time.time(), text=text[:2048]))
