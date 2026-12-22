"""应用通知单次发送。仅使用本地模拟回执，不接触真实平台。"""
import socket
import unittest
from unittest.mock import Mock, patch

import requests

from src.core.ai_reply_cards import CardRejected, CardRequestUnknown
from src.core.feishu_client import FeishuApi, NotificationError, send_notification
from src.core.feishu_network import FeishuNetworkError


def response(status=200, code=0, **data):
    return Mock(status_code=status, json=Mock(return_value=dict(code=code, msg="private-response", **data)))


def token():
    return response(tenant_access_token="private-token", expire=7200)


class NotificationApiTests(unittest.TestCase):
    def setUp(self):
        self.config = dict(app_id="private-app", app_secret="private-secret", group="private-group")
        self.logs = []

    def send(self, request, guard=lambda: True, factory=FeishuApi):
        return send_notification(factory, self.config, 'private-body <at user_id="all">', "fixed-id",
                                 requester=request, emit=self.logs.append, guard=guard)

    def test_direct_and_system_use_the_selected_transport_once_per_stage(self):
        for direct in (True, False):
            with self.subTest(direct=direct), patch("src.core.feishu_client.requests.request") as system:
                self.logs.clear()
                first, second = token(), response()
                requested = Mock() if direct else system
                requested.side_effect = [first, second]
                guard = Mock(return_value=True)
                self.assertEqual(self.send(requested if direct else None, guard)["code"], 0)
                self.assertEqual(guard.call_count, 2)
                self.assertEqual(requested.call_count, 2)
                if direct:
                    system.assert_not_called()
                self.assertIn("获取应用令牌", self.logs[0])
                self.assertIn("发送消息", self.logs[1])
                self.assertNotIn("private-", str(self.logs))
                auth, send = requested.call_args_list
                self.assertTrue(auth.args[1].endswith("/open-apis/auth/v3/tenant_access_token/internal"))
                self.assertTrue(send.args[1].endswith("/open-apis/im/v1/messages?receive_id_type=chat_id"))
                self.assertEqual(send.kwargs["json"]["uuid"], "fixed-id")
                self.assertEqual(send.kwargs["headers"]["Authorization"], "Bearer private-token")
                self.assertNotIn("<at ", send.kwargs["json"]["content"])
                for call in (auth, send):
                    self.assertEqual(call.kwargs["timeout"], 10)
                    self.assertFalse(call.kwargs["allow_redirects"])
                first.close.assert_called_once()
                second.close.assert_called_once()

    def test_revocation_before_either_stage_cancels_delivery(self):
        for allowed, calls in (([False], 0), ([True, False], 1), ([True, ValueError("private-config")], 1)):
            with self.subTest(allowed=allowed):
                self.logs.clear()
                request = Mock(side_effect=[token()])
                with self.assertRaises(NotificationError) as caught:
                    self.send(request, Mock(side_effect=allowed))
                error = caught.exception
                self.assertTrue(error.cancelled)
                self.assertFalse(error.retryable or error.unknown)
                self.assertNotIn("private-", str(error))
                self.assertEqual(request.call_count, calls)
                self.assertEqual(len(self.logs), calls)

    def test_cancelled_after_write_is_unknown_only_for_message(self):
        for sending in (False, True):
            failure = FeishuNetworkError("直连已取消", retryable=False, unknown=True, cancelled=True)
            request = Mock(side_effect=[token(), failure] if sending else [failure])
            with self.assertRaises(NotificationError) as caught:
                self.send(request)
            error = caught.exception
            self.assertTrue(error.cancelled)
            self.assertFalse(error.retryable)
            self.assertEqual(error.unknown, sending)

    def test_transport_errors_are_safe_and_do_not_resend(self):
        for error, expected, retry, uncertain in (
            (requests.exceptions.ConnectTimeout("private-url"), "连接超时", True, False),
            (requests.exceptions.ReadTimeout("private-url"), "读取响应超时", True, True),
            (requests.ConnectionError("private-url"), "连接失败", True, True),
            (requests.exceptions.SSLError("private-url"), "证书", False, False),
            (requests.ConnectionError(socket.gaierror("private-url")), "DNS 解析失败", True, False),
            (FeishuNetworkError("指定网卡 DNS 失败"), "指定网卡 DNS 失败", True, False),
            (FeishuNetworkError("响应中断", unknown=True), "响应中断", True, True),
            (FeishuNetworkError("指定源地址无效", retryable=False), "指定源地址无效", False, False),
            (RuntimeError("private-response"), "响应异常", False, True),
        ):
            for sending in (False, True):
                with self.subTest(error=type(error).__name__, sending=sending):
                    request = Mock(side_effect=[token(), error] if sending else [error])
                    with self.assertRaises(NotificationError) as caught:
                        self.send(request)
                    diagnostic = caught.exception
                    self.assertEqual(request.call_count, 2 if sending else 1)
                    self.assertEqual(diagnostic.retryable, retry)
                    self.assertEqual(diagnostic.unknown, sending and uncertain)
                    self.assertIn("发送消息" if sending else "获取应用令牌", str(diagnostic))
                    self.assertIn(expected, str(diagnostic))
                    self.assertNotIn("private-", str(diagnostic) + str(self.logs))

    def test_http_and_service_codes_do_not_leak_body(self):
        for status, code, expected, retry, uncertain in (
            (429, 99991400, "限流", True, False),
            (200, 99991400, "限流", True, False),
            (400, 230020, "限流", True, False),
            (408, None, "请求超时", True, True),
            (503, 123, "服务异常", True, True),
            (400, 10002, "请求参数", False, False),
            (401, 99991663, "鉴权", False, False),
            (200, 99991672, "权限", False, False),
            (403, 123, "权限", False, False),
            (302, None, "拒绝 HTTP 重定向", False, False),
            (200, "private-value", "响应格式异常", True, True),
            (200, "0", "响应格式异常", True, True),
        ):
            with self.subTest(status=status, code=code):
                failure = response(status, code)
                request = Mock(side_effect=[token(), failure])
                with self.assertRaises(NotificationError) as caught:
                    self.send(request)
                error = caught.exception
                self.assertEqual(request.call_count, 2)
                failure.close.assert_called_once()
                self.assertEqual((error.retryable, error.unknown), (retry, uncertain))
                self.assertIn(f"HTTP {status}", str(error))
                if type(code) is int:
                    self.assertIn(f"错误码 {code}", str(error))
                self.assertIn(expected, str(error))
                self.assertNotIn("private-", str(error) + str(self.logs))

    def test_non_json_success_is_retryable_and_ambiguous_only_after_post(self):
        for sending in (False, True):
            invalid = response()
            invalid.json.side_effect = ValueError("private-response")
            request = Mock(side_effect=[token(), invalid] if sending else [invalid])
            with self.assertRaises(NotificationError) as caught:
                self.send(request)
            self.assertTrue(caught.exception.retryable)
            self.assertEqual(caught.exception.unknown, sending)
            self.assertIn("响应格式异常", str(caught.exception))
            self.assertNotIn("private-", str(caught.exception))
            invalid.close.assert_called_once()

    def test_missing_token_never_reaches_messages(self):
        request = Mock(return_value=response())
        with self.assertRaises(NotificationError) as caught:
            self.send(request)
        self.assertFalse(caught.exception.unknown)
        self.assertTrue(caught.exception.retryable)
        self.assertIn("令牌", str(caught.exception))
        request.assert_called_once()

    def test_existing_factory_receives_two_arguments_and_preserves_identifier(self):
        fake = Mock(spec=["send_text"])
        factory = Mock(return_value=fake)
        self.send(None, factory=factory)
        factory.assert_called_once_with("private-app", "private-secret")
        fake.send_text.assert_called_once_with("private-group", 'private-body <at user_id="all">', "fixed-id")

    def test_chat_and_card_errors_keep_existing_types(self):
        for failure, expected in ((response(429, 99991400), CardRejected),
                                  (requests.Timeout("private-body"), CardRequestUnknown)):
            with self.subTest(expected=expected):
                request = Mock(side_effect=[token(), failure])
                api = FeishuApi("private-app", "private-secret", requester=request)
                with self.assertRaises(expected) as caught:
                    api.send_post("private-group", {}, "fixed-id")
                self.assertNotIn("private-", str(caught.exception))
                self.assertEqual(request.call_count, 2)
