"""确定性触发及有限上下文；与模型隔离，不改变测试结果。"""
from __future__ import annotations

from collections import defaultdict, deque
import threading
import time

from src.models.ai_diagnostics import DebugTriggerPolicy, TriggerDecision


class DiagnosticTrigger:
    def __init__(self, policy=None, clock=time.monotonic):
        self.policy = policy or DebugTriggerPolicy()
        self.clock = clock
        self.enabled = False
        self.run_id = ""
        self.lock = threading.RLock()
        self.buffers = defaultdict(deque)
        self.sizes = defaultdict(int)
        self.states = {}

    def start(self, run_id):
        with self.lock:
            self.run_id = run_id
            self.states.clear()
            self.buffers.clear()
            self.sizes.clear()

    def append(self, channel, text):
        now = self.clock()
        data = str(text).encode("utf-8")[-2 * 1024 * 1024:].decode("utf-8", "ignore")
        with self.lock:
            size = len(data.encode("utf-8"))
            self.buffers[channel].append((now, data, size))
            self.sizes[channel] += size
            self._trim(channel, now)

    def _trim(self, channel, now):
        items = self.buffers[channel]
        while items and (now - items[0][0] > 120 or self.sizes[channel] > 2 * 1024 * 1024):
            _, _, size = items.popleft()
            self.sizes[channel] -= size

    def context(self, channel):
        with self.lock:
            self._trim(channel, self.clock())
            return "\n".join(item[1] for item in self.buffers[channel])

    def reset_channel(self, channel):
        with self.lock:
            self.buffers.pop(channel, None)
            self.sizes.pop(channel, None)
            for key in tuple(self.states):
                if key[0] == channel:
                    self.states.pop(key, None)

    def observe(self, event):
        with self.lock:
            policy = self.policy
            if (not self.enabled or event.run_id != self.run_id or not event.trusted
                    or event.channel not in policy.channels or event.feature not in policy.features):
                return None
            key = event.channel, event.feature, event.stage, event.band
            state = self.states.get(key)
            if state and event.cycle < state['cycle']:
                return None
            if event.status == "success":
                self.states.pop(key, None)
                return None
            if event.status == "failed":
                reason = "业务最终失败"
            elif event.status in ("retry", "error"):
                if event.error_code and event.error_code in policy.error_codes:
                    reason = "命中错误码"
                elif any(word and word.casefold() in event.detail.casefold() for word in policy.keywords):
                    reason = "命中关键词"
                else:
                    return None
            else:
                return None

            if state is None or state["cycle"] != event.cycle:
                state = {"cycle": event.cycle, "seen": set(), "last": float("-inf"), "final": False}
                self.states[key] = state
            if state["final"]:
                return None
            if event.status == "failed":
                state["final"] = True
                return TriggerDecision(event, "deep", reason)

            identity = event.attempt or event.detail
            if identity in state["seen"]:
                return None
            state["seen"].add(identity)
            now = self.clock()
            if now - state["last"] < policy.cooldown:
                return None
            state["last"] = now
            return TriggerDecision(event, "light", reason)
