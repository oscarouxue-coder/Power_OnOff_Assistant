"""只解析已过滤批次/尝试的旧业务事件；凭据正文不会作为错误事件。"""
from __future__ import annotations

import re

from src.models.ai_diagnostics import DiagnosticEvent


_START = re.compile(r"\*+\s*通道\s*【(\d+)】\s*开始第\s*(\d+)\s*次测试\s*\*+")
_WIFI = re.compile(r"\[WiFi测试\] 通道(\d+) 第(\d+)轮 (.*)", re.S)
_WIFI_CARD = re.compile(r"^网卡=.+? (?=频段=\S+ |测试环境异常：|验证失败：|失败：)")
_WIFI_BAND = re.compile(r"^(?:频段=)?(2\.4G|5G|合一网络) (.*)", re.S)
_NORMAL = re.compile(r"通道(\d+)下挂的设备在第(\d+)次测试时正常$")
_LOG_CHANNEL = re.compile(r"通道\s*(\d+)\s*(?:执行指令：|第\s*\d+\s*次连接)", re.I)


class PowerDiagnosticEvents:
    def __init__(self, on_boundary=None):
        self.on_boundary = on_boundary
        self.cycles = {}
        self.stages = {}
        self.attempts = {}
        self.checks = {}
        self.wifi_bands = {}
        self.ping_failures = set()

    def prepare(self, message):
        """Reject late observations before touching the current log, stage or samples."""
        kind = message.get('type')
        channel = int(message.get('channel') or 0)
        cycle = int(message.get('cycle') or 0)
        if kind == 'log':
            text = message.get('message', '')
            match = _START.fullmatch(text.strip()) or _WIFI.fullmatch(text) or _NORMAL.search(text)
            if match:
                if channel and channel != int(match[1]):
                    return None
                channel, cycle = int(match[1]), int(match[2])
            elif channel and (source := _LOG_CHANNEL.match(text.strip())) and int(source[1]) != channel:
                return None
        if not channel:
            return message
        restart = kind == 'channel_started'
        current = self.cycles.get(channel, 0)
        if restart:
            if 'attempt' in message and int(message['attempt']) < int(self.attempts.get(channel, 0)):
                return None
            cycle = int(message.get('completed', 0)) + 1
            self.attempts[channel] = str(message.get('attempt', 0))
        elif ('attempt' in message and channel in self.attempts
              and str(message['attempt']) != self.attempts[channel]):
            return None
        elif cycle and cycle < current:
            return None
        if 'attempt' in message:
            self.attempts.setdefault(channel, str(message['attempt']))
        if restart or cycle > current:
            self.cycles[channel] = cycle
            self.checks.pop(channel, None)
            self.stages.pop(channel, None)
            self.wifi_bands.pop(channel, None)
            self.ping_failures = {key for key in self.ping_failures if key[0] != channel}
            for key in tuple(self.attempts):
                if isinstance(key, tuple) and key[0] == channel:
                    del self.attempts[key]
            if self.on_boundary and (restart or current or cycle > 1):
                self.on_boundary(channel, cycle, restart)
        return message

    def observe_check(self, message):
        from src.services.ai_investigation import add_check
        if self.prepare(message) is None:
            return
        channel = message['channel']
        add_check(self.checks.setdefault(channel, []), message)
        if message['matched']:
            stage = 'command:' + message['command']
            if self.stages.get(channel) == (stage, '', 'telnet'):
                self.stages.pop(channel)
            return stage

    def consume(self, run_id, message):
        if self.prepare(message) is None:
            return []
        return self.consume_prepared(run_id, message)

    def consume_prepared(self, run_id, message):
        kind = message.get("type")
        channel = int(message.get("channel") or 0)
        resume = str(message.get("attempt", self.attempts.get(channel, 0)))
        if kind == "diagnostic_event":
            return [DiagnosticEvent(run_id, channel, str(message["stage"]), str(message["status"]),
                str(message.get("detail", "")), int(message.get("cycle", 0)),
                str(message.get("event_id", "final")), str(message.get("band", "")),
                str(message.get("error_code", "")), str(message.get("feature", "power")))]
        if kind == "channel_result":
            stage, band, feature = self.stages.get(channel, ("power", "", "power"))
            if not message.get("cancelled") and not isinstance(message.get("ok"), bool):
                return []
            status = "cancelled" if message.get("cancelled") else ("success" if message["ok"] else "failed")
            return [DiagnosticEvent(run_id, channel, stage, status,
                    str(message.get("detail") or "通道最终结果"), self.cycles.get(channel, 1),
                    resume + ":final", band, feature=feature)]
        if kind != "log":
            return []
        text = str(message.get("message", ""))
        login = re.fullmatch(r"通道\s*(\d+)\s*第\s*(\d+)\s*次连接\s*telnet\s*失败，等待\s*\d+\s*s\s*再连接一次[；;]?", text.strip(), re.I)
        if login:
            channel = int(login[1])
            self.stages[channel] = "telnet_login", "", "telnet"
            return [DiagnosticEvent(run_id, channel, "telnet_login", "retry", text,
                    self.cycles.get(channel, 1), resume + ":" + login[2], feature="telnet")]
        if channel and re.fullmatch(r"(?:\d{1,3}\.){3}\d{1,3}\s*登录成功", text.strip()):
            if self.stages.get(channel) == ("telnet_login", "", "telnet"):
                self.stages.pop(channel)
            return [DiagnosticEvent(run_id, channel, "telnet_login", "success", text,
                    self.cycles.get(channel, 1), resume + ":login", feature="telnet")]
        wifi = _WIFI.fullmatch(text)
        if wifi:
            channel, cycle, body = int(wifi[1]), int(wifi[2]), wifi[3]
            if body.startswith("WiFi信息："):
                return []
            body = re.sub(r"^\[[^\]]*\]\s*", "", body)
            body, has_card = _WIFI_CARD.subn('', body, count=1)
            band_match = _WIFI_BAND.fullmatch(body)
            band = band_match[1] if band_match else ''
            if has_card and not band and body.startswith(('测试环境异常：', '验证失败：')):
                band = self.wifi_bands.get(channel, '')
            stage_text = band_match[2] if band_match else body
            # 原始 WiFi 信息只缓存，不解析为故障或工具请求。
            if stage_text.startswith(("SSID=", "SSID：", "SSID:")):
                return []
            if band_match:
                self.wifi_bands[channel] = band
            stage = "wifi"
            feature = "wifi"
            if "Ping" in stage_text or "ping" in stage_text:
                stage, feature = "wifi_ping", "ping"
            attempt = re.match(r"第\s*(\d+)\s*/\s*4\s*次", stage_text)
            if attempt:
                self.attempts[channel, band] = attempt[1]
            status = None
            if stage_text.startswith(("取消", "跳过")):
                return []
            if stage_text.startswith(("成功：本项无线测试通过", "成功：已连接")):
                status = "success"
            elif re.match(r"第\s*\d+\s*/\s*4\s*次(?:未通过：|扫描失败：|未连接，)", stage_text):
                status = "error"
            elif stage_text.startswith(("测试环境异常：", "验证失败：", "获取WiFi信息失败", "失败：")):
                status = "error"  # 最终失败仅以 channel_result 为准。
            if not status:
                return []
            # A generic exhausted-retry line can follow the actual fourth Ping failure.
            if (stage_text.startswith('失败：第4/4次连接仍未通过')
                    and self.stages.get(channel) == ('wifi_ping', band, 'ping')):
                stage, feature = 'wifi_ping', 'ping'
            passed_group = status == 'success' and stage_text.startswith('成功：本项无线测试通过')
            if status == "error":
                self.stages[channel] = stage, band, feature
                if feature == 'ping':
                    self.ping_failures.add((channel, band))
            elif (self.stages.get(channel) == (stage, band, feature)
                  or passed_group and self.stages.get(channel) == ('wifi_ping', band, 'ping')):
                self.stages.pop(channel)
            code = re.search(r"(?:错误码|原因码|WinError)[=：: ]+([0-9A-Fa-fx]+)", stage_text)
            events = [DiagnosticEvent(run_id, channel, stage, status, stage_text, cycle,
                    resume + ":" + self.attempts.get((channel, band), "1"), band,
                    code[1] if code else "", feature)]
            if passed_group and (channel, band) in self.ping_failures:
                self.ping_failures.discard((channel, band))
                events.append(DiagnosticEvent(run_id, channel, 'wifi_ping', 'success', stage_text, cycle,
                                              events[0].attempt, band, feature='ping'))
            if passed_group and self.wifi_bands.get(channel) == band:
                self.wifi_bands.pop(channel, None)
            return events
        normal = _NORMAL.search(text)
        if normal:
            channel = int(normal[1])
            return [DiagnosticEvent(run_id, channel, "power", "success", text, int(normal[2]), resume, feature="power")]
        retry = re.fullmatch(r"通道\s*(\d+)\s*执行指令：\s*(.+?)，在第\s*(\d+)\s*次时出现错误；准备第\s*\d+\s*/\s*\d+\s*次验证", text.strip())
        if retry:
            channel = int(retry[1])
            # 相同命令为同一阶段；命令正文仅作证据，不可成为可执行工具参数。
            command = 'ifconfig ra0' if retry[2].split() == ['ifconfig', 'ra0'] else retry[2]
            stage = "command:" + command
            self.stages[channel] = stage, "", "telnet"
            return [DiagnosticEvent(run_id, channel, stage, "retry", text,
                    self.cycles.get(channel, 1), resume + ":" + retry[3], feature="telnet")]
        return []
