"""固定飞书官方域名的应用API；超时有界，凭据和原始响应不进入异常。"""
import json
import re
import socket
import ssl
import threading
import time
import uuid
from urllib.parse import quote

import requests
from urllib3.exceptions import NewConnectionError

from src.core.ai_reply_cards import CardRejected, CardRequestUnknown, failure_detail, platform_result


_AUTH = "/open-apis/auth/v3/tenant_access_token/internal"
_MESSAGES = "/open-apis/im/v1/messages?receive_id_type=chat_id"
_TOKEN_STAGE = "飞书获取应用令牌"
_SEND_STAGE = "飞书发送消息"


def _stage(path, payload):
    if path.startswith("/open-apis/cardkit/"):
        if path.endswith("/content"):
            return "飞书更新卡片正文"
        if path.endswith("/settings"):
            return "飞书关闭卡片流式状态"
        return "飞书创建卡片"
    if path.startswith("/open-apis/im/v1/messages"):
        if path.endswith("/reactions"):
            return "飞书添加消息表情"
        return "飞书投递互动消息" if payload.get("msg_type") == "interactive" else _SEND_STAGE
    if path.startswith("/open-apis/auth/"):
        return _TOKEN_STAGE
    return "飞书接口请求"


def post_payload(chat_id, post, identifier):
    """与实际发送共用序列化，禁止富文本正文意外触发飞书@标签。"""
    content = re.sub(r"<at\b", "[at", json.dumps(post, ensure_ascii=False), flags=re.I)
    return dict(receive_id=chat_id, msg_type="post", content=content, uuid=identifier)


class FeishuApi:
    def __init__(self, app_id, app_secret, *, requester=requests.request, clock=time.monotonic):
        self.app_id, self.app_secret = app_id, app_secret
        self.requester, self.clock = requester, clock
        self.lock = threading.RLock()
        self._token, self._expires = "", 0
        self._notification = None

    def _request(self, method, path, payload=None, *, token=""):
        stage = _stage(path, payload)
        response = None
        if self._notification:
            self._notification(stage, path)
        try:
            response = self.requester(method, "https://open.feishu.cn" + path,
                                      json=payload, headers={"Authorization": "Bearer " + token} if token else {},
                                      timeout=10, allow_redirects=False)
            if self._notification:
                return _notification_result(response, stage)
            return platform_result(response, stage, feishu=True)
        except (CardRejected, CardRequestUnknown, NotificationError):
            raise
        except Exception as exc:
            if self._notification:
                raise _notification_failure(stage, exc) from None
            raise CardRequestUnknown(stage + failure_detail(exc)) from None
        finally:
            if response is not None:
                response.close()

    def token(self):
        with self.lock:
            if self._token and self.clock() < self._expires:
                return self._token
            result = self._request("POST", _AUTH,
                                   {"app_id": self.app_id, "app_secret": self.app_secret})
            token, expire = result.get("tenant_access_token"), result.get("expire")
            if not isinstance(token, str) or not token or type(expire) is not int or expire <= 60:
                raise CardRequestUnknown("飞书应用令牌响应无效（凭据省略）")
            self._token, self._expires = token, self.clock() + expire - 60
            return token

    def bot_id(self):
        result = self._authorized("GET", "/open-apis/bot/v3/info")
        bot = result.get("bot", {}).get("open_id")
        if not isinstance(bot, str) or not bot:
            raise RuntimeError("飞书机器人身份不可用，请检查应用机器人能力及发布状态")
        return bot

    def endpoint(self):
        result = self._request("POST", "/callback/ws/endpoint", {"AppID": self.app_id, "AppSecret": self.app_secret})
        return result.get("data", {})

    def _authorized(self, method, path, payload=None):
        try:
            return self._request(method, path, payload, token=self.token())
        except RuntimeError:
            # 当前请求不重发；后续独立请求刷新令牌，避免失效令牌长期卡住接入。
            with self.lock:
                self._token, self._expires = "", 0
            raise

    def send_text(self, chat_id, text, identifier=None):
        # 禁止AI输出意外形成@全员或@他人的飞书标签。
        text = text.replace("<at ", "[at ")
        import json
        payload = dict(receive_id=chat_id, msg_type="text", content=json.dumps({"text": text}, ensure_ascii=False),
                       uuid=identifier or uuid.uuid4().hex)
        return self._authorized("POST", _MESSAGES, payload)

    def send_post(self, chat_id, post, identifier=None):
        payload = post_payload(chat_id, post, identifier or uuid.uuid4().hex)
        # requests的json参数采用ASCII转义；检查真实请求大小而非仅检查正文。
        if len(json.dumps(payload, ensure_ascii=True).encode("utf-8")) > 30000:
            raise ValueError("飞书富文本回复过长，正文保留本地")
        return self._authorized("POST", _MESSAGES, payload)

    def add_reaction(self, message_id, emoji_type):
        if not isinstance(message_id, str) or not 1 <= len(message_id) <= 512:
            raise ValueError("飞书消息ID无效")
        if not isinstance(emoji_type, str) or not 1 <= len(emoji_type) <= 128:
            raise ValueError("飞书表情类型无效")
        path = "/open-apis/im/v1/messages/" + quote(message_id, safe="") + "/reactions"
        return self._authorized("POST", path, {"reaction_type": {"emoji_type": emoji_type}})


class NotificationError(RuntimeError):
    """仅供应用通知使用。是否允许重试与本次投递结果是否明确分开记录。"""

    def __init__(self, message, *, stage="", retryable=False, cancelled=False, unknown=False):
        super().__init__(stage + message)
        self.stage = stage
        self.retryable, self.cancelled, self.unknown = retryable, cancelled, unknown


def _notification_failure(stage, error):
    from src.core.feishu_network import FeishuNetworkError

    retryable, unknown = False, stage == _SEND_STAGE
    if isinstance(error, FeishuNetworkError):
        return NotificationError("，" + str(error), stage=stage, retryable=error.retryable,
                                 cancelled=error.cancelled, unknown=unknown and error.unknown)
    if isinstance(error, (requests.exceptions.SSLError, ssl.SSLError)):
        detail, unknown = "TLS 证书或安全连接校验失败", False
    elif isinstance(error, requests.exceptions.ConnectTimeout):
        detail, retryable, unknown = "网络连接超时", True, False
    elif isinstance(error, requests.exceptions.ReadTimeout):
        detail, retryable = "读取响应超时", True
    elif isinstance(error, (requests.Timeout, TimeoutError)):
        detail, retryable = "网络超时", True
    elif isinstance(error, (requests.ConnectionError, ConnectionError, socket.gaierror,
                            requests.exceptions.ChunkedEncodingError)):
        detail, retryable = "网络连接失败或中断", True
        # requests 将 urllib3 的建连失败包装为 ConnectionError(MaxRetryError(...))。
        wrapped = error.args[0] if isinstance(error, requests.ConnectionError) and error.args else error
        cause = getattr(wrapped, "reason", wrapped)
        if isinstance(cause, (NewConnectionError, ConnectionRefusedError)):
            detail, unknown = "建立网络连接失败", False
            cause = cause.__cause__ or cause.__context__
        if isinstance(cause, socket.gaierror):
            detail, unknown = "DNS 解析失败", False
    elif isinstance(error, CardRequestUnknown) and stage == _TOKEN_STAGE:
        detail, retryable = "响应无效，未投递消息", True
    else:
        detail = "请求失败或响应异常"
    return NotificationError("失败，" + detail, stage=stage, retryable=retryable, unknown=unknown)


def _notification_result(response, stage):
    """只读取数值错误码，不把响应正文或服务端描述拼进异常。"""
    status = response.status_code
    try:
        body = response.json()
    except ValueError:
        body = None
    code = body.get("code") if isinstance(body, dict) else None
    if status == 200 and type(code) is int and code == 0 and body.get("success") is not False:
        return body
    number = str(code) if type(code) in (int, str) and re.fullmatch(r"-?[0-9]{1,12}", str(code)) else ""
    receipt = f"HTTP {status}" + (f"，错误码 {number}" if number else "")
    retryable, unknown = False, False
    if status == 429 or number in ("99991400", "230020"):
        reason, retryable = "平台限流", True
    elif status == 408:
        reason, retryable, unknown = "请求超时", True, True
    elif 500 <= status < 600:
        reason, retryable, unknown = "飞书服务异常", True, True
    elif status == 401 or number == "99991663":
        reason = "鉴权失败，请核对应用凭据和令牌"
    elif status == 403 or number == "99991672":
        reason = "权限不足，请核对应用权限及发布状态"
    elif status == 400 or number == "10002":
        reason = "请求被拒绝，请核对请求参数"
    elif 200 <= status < 300 and (status != 200 or type(code) is not int):
        reason, retryable, unknown = "响应格式异常", True, True
    elif 300 <= status < 400:
        reason = "拒绝 HTTP 重定向"
    elif stage == _TOKEN_STAGE:
        reason = "令牌请求未通过，请核对应用凭据"
    else:
        reason = "平台拒绝请求，请核对应用和目标群"
    raise NotificationError(f"失败（{receipt}），{reason}", stage=stage, retryable=retryable,
                            unknown=unknown and stage == _SEND_STAGE)


def send_notification(api_factory, config, body, identifier, *, requester, emit, guard):
    """单次发送。每次网络调用前核对授权，重试与去重由通知队列负责。"""
    stage = _TOKEN_STAGE

    def before_request(current, path):
        nonlocal stage
        stage = current
        try:
            allowed = guard()
        except Exception:
            raise NotificationError("前无法核对通知配置，未投递消息", stage=stage, cancelled=True) from None
        if not allowed:
            raise NotificationError("前已取消，未投递消息", stage=stage, cancelled=True)
        emit(f"{stage}，POST {path.split('?')[0]}（凭据省略）")

    try:
        credentials = (config["app_id"], config["app_secret"])
        if api_factory is FeishuApi:
            api = api_factory(*credentials, requester=requester if requester is not None else requests.request)
        else:
            api = api_factory(*credentials)
        if type(api) is FeishuApi:
            api._notification = before_request
            try:
                return api.send_text(config["group"], body, identifier)
            finally:
                api._notification = None
        # 旧的注入工厂只接受凭据，部分适配器只提供 send_text。
        before_request(_TOKEN_STAGE, _AUTH)
        token = getattr(api, "token", None)
        if callable(token):
            token()
        before_request(_SEND_STAGE, _MESSAGES)
        return api.send_text(config["group"], body, identifier)
    except NotificationError:
        raise
    except Exception as exc:
        raise _notification_failure(stage, exc) from None
