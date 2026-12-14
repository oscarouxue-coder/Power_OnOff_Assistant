"""官方卡片HTTPS适配；无模型/设备操作，禁止重定向和未知结果自动重发。"""
import json
import re
import time
import uuid

import requests


class CardRejected(RuntimeError):
    """平台明确拒绝，可降级普通回复。"""


class CardUnavailable(CardRejected):
    """尚未投递，配置或创建实体不可用。"""


class CardStopped(RuntimeError):
    pass


class CardRequestUnknown(RuntimeError):
    """仅含安全诊断。投递或更新阶段抛出时不得自动补发。"""


def failure_detail(exc):
    if isinstance(exc, (CardRejected, CardRequestUnknown)):
        return str(exc)
    if isinstance(exc, (requests.Timeout, TimeoutError)):
        return "网络超时"
    if isinstance(exc, requests.ConnectionError):
        return "网络连接失败"
    return "请求失败或响应异常"


def _safe_code(value):
    # 只接受数字及平台错误标识符，不输出 message、请求体或原始响应。
    if type(value) is int or (isinstance(value, str) and re.fullmatch(r"-?\d{1,12}", value)):
        return str(value)
    if isinstance(value, str) and re.fullmatch(
            r"(?:Forbidden|Invalid|Missing|AccessDenied|Throttling|Unauthorized|NotFound|"
            r"Permission|System|InternalError|BadRequest|Card|Robot|Param)[A-Za-z0-9_.]{0,64}", value, re.I):
        return value
    return ""


def _rejection_hint(stage, status, code):
    key = code.lower()
    if status == 429 or code == "99991400" or "throttl" in key:
        return "平台限流，请核对调用频率及额度"
    if status == 401 or "令牌" in stage or "accesstoken" in key or code == "99991663":
        return "鉴权失败，请核对应用凭据和令牌"
    if code == "300311":
        return "请使用创建此卡片的应用操作"
    if "template" in key:
        return "请核对 AI 卡片模板 ID、所属应用和发布状态"
    if status == 403 or code == "99991672" or any(s in key for s in ("forbidden", "accessdenied", "permission")):
        if stage.startswith("飞书"):
            scope = "cardkit:card:write" if "卡片" in stage else "机器人发消息"
        else:
            scope = "Card.Streaming.Write" if "正文" in stage else "Card.Instance.Write"
        return f"请核对 {scope} 权限及应用发布状态"
    if code in ("200850", "300309"):
        return "卡片流式更新已超时或关闭"
    if code in ("200220", "200860", "300302", "300307", "300310", "300313", "300317"):
        return "请核对卡片内容、大小、流式设置及更新顺序"
    if status == 400 or code == "10002" or "param" in key:
        if stage.startswith("钉钉"):
            return "请核对卡片参数、模板 ID 和流式变量 msgContent、flowStatus"
        return "请核对请求参数"
    return "平台拒绝请求，请核对接口配置"


def _reject(stage, status, code):
    safe = _safe_code(code)
    number = f"，错误码 {safe}" if safe else ""
    raise CardRejected(f"{stage}被拒绝（HTTP {status}{number}），{_rejection_hint(stage, status, safe)}")


def platform_result(response, stage, *, feishu=False):
    """先读取错误码再分类。服务异常和无效成功响应不能证明消息未投递。"""
    status = response.status_code
    try:
        body = response.json()
    except ValueError:
        body = None
    result = body if isinstance(body, dict) else {}
    code = result.get("code")
    if not feishu and code in (None, 0, "0", "OK", "Success"):
        code = result.get("errcode")
    if status in (400, 401, 403, 404, 429):
        _reject(stage, status, code)
    if status != 200 and (feishu or not 200 <= status < 300):
        safe = _safe_code(code)
        number = f"，错误码 {safe}" if safe else ""
        raise CardRequestUnknown(f"{stage}服务响应异常（HTTP {status}{number}）")
    if not result or (feishu and type(code) is not int) or (code is not None and type(code) not in (int, str)):
        raise CardRequestUnknown(f"{stage}响应格式异常（HTTP {status}）")
    if code not in (None, 0, "0") or result.get("success") is False:
        _reject(stage, status, code)
    return result


class FeishuReplyCard:
    def __init__(self, api, guard, emit):
        self.api, self.guard, self.emit = api, guard, emit

    def request(self, method, path, payload):
        if not self.guard():
            raise CardStopped()
        route = re.sub(r"/cards/[^/]+/", "/cards/:card_id/", path)
        self.emit("下发流式卡片：" + method + " " + route + "（凭据省略）")
        return self.api._authorized(method, path, payload)

    def create(self, message, title, text, identifier):
        card = {"schema": "2.0", "config": {"streaming_mode": True, "update_multi": True},
                "header": {"title": {"tag": "plain_text", "content": title}},
                "body": {"elements": [{"tag": "markdown", "element_id": "reply", "content": "正在生成…"}]}}
        try:
            result = self.request("POST", "/open-apis/cardkit/v1/cards",
                                  {"type": "card_json", "data": json.dumps(card, ensure_ascii=False)})
            data = result.get("data")
            card_id = data.get("card_id") if isinstance(data, dict) else None
            if not isinstance(card_id, str) or not card_id:
                raise CardUnavailable("飞书创建卡片响应缺少有效 card_id")
        except (CardStopped, CardUnavailable):
            raise
        except (CardRejected, CardRequestUnknown) as exc:
            raise CardUnavailable(str(exc)) from None
        except Exception as exc:
            # 实体尚未投放到聊天，不会造成重复消息。
            raise CardUnavailable("飞书创建卡片失败，" + failure_detail(exc)) from None
        self.emit("流式卡片创建成功")
        payload = {"receive_id": message.group, "msg_type": "interactive", "uuid": identifier[:32],
                   "content": json.dumps({"type": "card", "data": {"card_id": card_id}})}
        result = self.request("POST", "/open-apis/im/v1/messages?receive_id_type=chat_id", payload)
        data = result.get("data")
        message_id = data.get("message_id") if isinstance(data, dict) else None
        if not isinstance(message_id, str) or not message_id:
            raise CardRequestUnknown("飞书投递响应缺少有效 message_id")
        self.emit("流式卡片投递成功")
        return {"card_id": card_id, "message_id": message_id, "sequence": 0}

    def update(self, handle, text, final, failed=False):
        path = "/open-apis/cardkit/v1/cards/" + handle["card_id"]
        handle["sequence"] += 1
        self.request("PUT", path + "/elements/reply/content",
                     {"content": re.sub(r"<at\b", "[at", text or "（无正文）", flags=re.I),
                      "sequence": handle["sequence"], "uuid": uuid.uuid4().hex})
        if final:
            handle["final_text_accepted"] = True
            self.close(handle, text, failed)

    def close(self, handle, text, failed=False):
        handle["sequence"] += 1
        self.request("PATCH", "/open-apis/cardkit/v1/cards/" + handle["card_id"] + "/settings",
                     {"settings": json.dumps({"streaming_mode": False}),
                      "sequence": handle["sequence"], "uuid": uuid.uuid4().hex})


class DingTalkReplyCard:
    _STAGES = {"/v1.0/oauth2/accessToken": "钉钉获取应用令牌",
               "/v1.0/card/instances/createAndDeliver": "钉钉创建并投递卡片",
               "/v1.0/card/streaming": "钉钉更新卡片正文",
               "/v1.0/card/instances": "钉钉关闭卡片流式状态"}

    def __init__(self, config, guard, emit, token_cache, requester=requests.request, clock=time.monotonic):
        self.config, self.guard, self.emit = config, guard, emit
        self.cache, self.requester, self.clock = token_cache, requester, clock

    def request(self, method, path, payload, token=""):
        if not self.guard():
            raise CardStopped()
        stage = self._STAGES[path]
        self.emit("下发流式卡片：" + method + " " + path + "（凭据省略）")
        response = None
        try:
            response = self.requester(method, "https://api.dingtalk.com" + path, json=payload,
                headers={"x-acs-dingtalk-access-token": token} if token else {},
                timeout=10, allow_redirects=False)
            if response.status_code == 401:
                self.cache.clear()
            result = platform_result(response, stage)
            if path.endswith("/createAndDeliver"):
                # 本应用每次只投放一个群。接口调用成功不代表群投递成功。
                data = result.get("result")
                deliveries = data.get("deliverResults") if isinstance(data, dict) else None
                if not isinstance(deliveries, list) or len(deliveries) != 1 or not isinstance(deliveries[0], dict):
                    raise CardRequestUnknown("钉钉投递缺少唯一群回执")
                delivery = deliveries[0]
                if (data.get("outTrackId", payload["outTrackId"]) != payload["outTrackId"]
                        or delivery.get("spaceId") and payload["openSpaceId"] != "dtv1.card//IM_GROUP." + delivery["spaceId"]):
                    raise CardRequestUnknown("钉钉投递回执与本次卡片或目标群不一致")
                if delivery.get("success") is False:
                    _reject(stage, response.status_code, delivery.get("errorCode") or delivery.get("code"))
                if delivery.get("success") is not True:
                    raise CardRequestUnknown("钉钉群投递回执缺少成功状态")
            elif token and result.get("success") is not True and result.get("result") is not True:
                raise CardRequestUnknown(stage + "缺少成功回执")
            return result
        except (CardRejected, CardRequestUnknown, CardStopped):
            raise
        except Exception as exc:
            raise CardRequestUnknown(stage + failure_detail(exc)) from None
        finally:
            if response is not None:
                response.close()

    def token(self):
        identity = (self.config["client_id"], self.config["client_secret"])
        if self.cache.get("identity") == identity and self.clock() < self.cache.get("expires", 0):
            return self.cache["token"]
        try:
            result = self.request("POST", "/v1.0/oauth2/accessToken",
                                  {"appKey": identity[0], "appSecret": identity[1]})
            token, expires = result["accessToken"], result["expireIn"]
            if not isinstance(token, str) or not token or type(expires) is not int or expires <= 60:
                raise ValueError()
        except CardStopped:
            raise
        except Exception as exc:
            raise CardUnavailable("钉钉卡片令牌不可用，" + failure_detail(exc)) from None
        self.cache.update(identity=identity, token=token, expires=self.clock() + expires - 60)
        return token

    def create(self, message, title, text, identifier):
        template = self.config.get("ai_card_template_id", "")
        if not template:
            raise CardUnavailable("钉钉未配置 AI 卡片模板，请在设置 → 机器人应用配置 → 钉钉填写已发布的 AI 卡片模板 ID")
        self.request("POST", "/v1.0/card/instances/createAndDeliver",
            {"cardTemplateId": template, "outTrackId": identifier, "callbackType": "STREAM",
             "cardData": {"cardParamMap": {"flowStatus": "2", "msgContent": "正在生成…", "title": title}},
             "openSpaceId": "dtv1.card//IM_GROUP." + message.group,
             "imGroupOpenSpaceModel": {"supportForward": False},
             "imGroupOpenDeliverModel": {"robotCode": self.config["robot_code"]}}, self.token())
        self.emit("流式卡片创建并投递成功")
        return {"outTrackId": identifier}

    def update(self, handle, text, final, failed=False):
        self.request("PUT", "/v1.0/card/streaming",
            {"outTrackId": handle["outTrackId"], "guid": uuid.uuid4().hex, "key": "msgContent",
             "content": text or "（无正文）", "isFull": True, "isFinalize": final, "isError": failed}, self.token())
        if final:
            handle["final_text_accepted"] = True
            self.close(handle, text, failed)

    def close(self, handle, text, failed=False):
        self.request("PUT", "/v1.0/card/instances", {"outTrackId": handle["outTrackId"],
            "cardData": {"cardParamMap": {"flowStatus": "5" if failed else "3", "msgContent": text}},
            "cardUpdateOptions": {"updateCardDataByKey": True}}, self.token())
