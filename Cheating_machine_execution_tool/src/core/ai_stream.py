"""有界SSE解码及两种模型协议的完整响应组装；不执行工具碎片。"""
import copy
import json
from dataclasses import dataclass


class ModelResponseError(ValueError):
    """Only locally authored, operator-safe descriptions may cross this boundary."""

    def __init__(self, detail, reason="invalid_response"):
        super().__init__(detail)
        self.reason = reason


INVALID_RESPONSE = "模型回复格式异常，请核对模型连接使用的协议。"
SERVICE_ERROR = "模型服务返回错误，回复未完成。请稍后重试或查询服务状态。"


@dataclass
class ResponseDetails:
    status: int = 0
    text_chars: int = 0
    finish_reason: str = ""

    def finish(self, reason):
        if reason is None:
            return
        # Never copy arbitrary service strings into logs.
        known = ("length", "max_output_tokens", "content_filter", "stop", "tool_calls", "function_call",
                 "completed", "incomplete", "in_progress", "queued", "cancelled", "failed", "error",
                 "insufficient_system_resource")
        self.finish_reason = reason if reason in known else "其他"
        if reason in ("length", "max_output_tokens"):
            raise ModelResponseError("模型回复达到输出上限，本轮未完成。可要求精简回复，或在模型连接中调高最大输出 Token。", "output_limit")
        if reason == "content_filter":
            raise ModelResponseError("模型服务因内容过滤结束了回复，请调整问题后重试。", "content_filter")
        if reason in ("error", "failed", "insufficient_system_resource"):
            raise ModelResponseError(SERVICE_ERROR, "service_error")
        if reason in ("incomplete", "in_progress", "queued", "cancelled"):
            raise ModelResponseError("模型服务报告回复未完成，请稍后重试。", "incomplete")

    def inspect_json(self, result, protocol, on_partial=None):
        if result.get("error"):
            self.finish("error")
        if protocol == "responses":
            parts = [part["text"] for item in (result.get("output") or []) if item.get("type") == "message"
                     for part in (item.get("content") or []) if part.get("type") == "output_text"
                     and isinstance(part.get("text"), str)]
        else:
            choices = result.get("choices") or []
            if not choices:
                return
            choice = choices[0]
            content = (choice.get("message") or {}).get("content")
            parts = [content] if isinstance(content, str) else []
        self.text_chars = sum(map(len, parts))
        try:
            if protocol == "responses":
                self.responses_status(result)
            else:
                self.finish(choice.get("finish_reason"))
        except ModelResponseError as error:
            if on_partial and self.text_chars and error.reason in ("output_limit", "incomplete"):
                on_partial("\n".join(parts))
            raise

    def responses_status(self, response):
        status = response.get("status")
        if status == "incomplete":
            self.finish((response.get("incomplete_details") or {}).get("reason"))
        self.finish(status)


class ModelStream:
    def __init__(self, protocol, on_text, details=None):
        self.protocol, self.on_text = protocol, on_text
        self.details = details if details is not None else ResponseDetails()
        self.buffer = bytearray()
        self.data = []
        self.text = ""
        self.message = {"role": "assistant", "content": ""}
        self.calls = {}
        self.usage = {}
        self.response = None
        self.finished = False

    def feed(self, chunk):
        # 低延迟HTTP读取可能一次仅到一个字节；避免反复复制/扫描整条长事件。
        parts = chunk.split(b"\n")
        self.buffer.extend(parts[0])
        for part in parts[1:]:
            self.line(bytes(self.buffer).rstrip(b"\r"))
            self.buffer.clear()
            self.buffer.extend(part)

    def line(self, line):
        if not line:
            if self.data:
                payload, self.data = b"\n".join(self.data), []
                if payload == b"[DONE]":
                    if self.protocol != "responses":
                        self.finished = True
                        if not self.details.finish_reason:
                            self.details.finish_reason = "[DONE]"
                    return
                self.event(json.loads(payload))
        elif line.startswith(b"data:"):
            self.data.append(line[5:].lstrip(b" "))

    def event(self, event):
        if not isinstance(event, dict):
            raise ModelResponseError(INVALID_RESPONSE)
        if event.get("error"):
            self.details.finish("error")
        if self.protocol == "responses":
            kind = event.get("type")
            if kind == "response.output_text.delta":
                self.text += event["delta"]
                self.details.text_chars = len(self.text)
                self.on_text(self.text)
            elif kind == "response.completed":
                response = event.get("response")
                if not isinstance(response, dict) or response.get("status") != "completed":
                    raise ModelResponseError(INVALID_RESPONSE)
                self.details.inspect_json(response, self.protocol)
                self.response, self.finished = response, True
            elif kind == "response.incomplete":
                self.details.responses_status(dict(event.get("response") or {}, status="incomplete"))
            elif kind in ("error", "response.failed"):
                self.details.finish("error" if kind == "error" else "failed")
            return
        if event.get("usage"):
            self.usage = event["usage"]
        for choice in event.get("choices", []):
            if choice.get("index", 0) != 0:
                continue
            delta = choice.get("delta", {})
            for key in ("content", "reasoning_content"):
                if delta.get(key):
                    if not isinstance(delta[key], str):
                        raise ModelResponseError(INVALID_RESPONSE)
                    self.message[key] = self.message.get(key, "") + delta[key]
            if delta.get("content"):
                self.text = self.message["content"]
                self.details.text_chars = len(self.text)
                self.on_text(self.text)
            self.details.finish(choice.get("finish_reason"))
            for item in delta.get("tool_calls", []):
                index = item.get("index")
                if type(index) is not int or not 0 <= index < 10:
                    raise ModelResponseError("模型回复格式异常，工具调用序号无效。请核对模型协议。")
                call = self.calls.setdefault(index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                if item.get("type", "function") != "function":
                    raise ModelResponseError("模型回复格式异常，工具调用类型无效。请核对模型协议。")
                call["id"] += item.get("id", "")
                for key in ("name", "arguments"):
                    call["function"][key] += item.get("function", {}).get(key, "")

    def result(self):
        if self.buffer:
            self.line(bytes(self.buffer).rstrip(b"\r"))
        self.line(b"")
        if not self.finished:
            raise ModelResponseError("模型回复流中断，未收到完整结束标记。请重新发送本轮请求。", "stream_interrupted")
        if self.protocol == "responses":
            return self.response
        message = copy.deepcopy(self.message)
        if self.calls:
            message["tool_calls"] = [self.calls[k] for k in sorted(self.calls)]
        return {"choices": [{"message": message}], "usage": self.usage}
