import http.client
from datetime import datetime, timezone
from unittest import TestCase
from unittest.mock import Mock, patch
import socket

from src.core import public_web as web
from src.core.ai_web_search import SearchUnavailable
from src.core.public_web_browser import RenderSession
from src.services import workspace_web_read as reading


def public_records(address):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (address, 80))]


class PublicWebTests(TestCase):
    def test_dns_checks_all_records_and_never_connects_to_rebinding_target(self):
        with patch.object(socket, 'getaddrinfo', return_value=public_records('1.1.1.1') + public_records('127.0.0.1')), \
                patch.object(socket, 'socket') as connect:
            with self.assertRaisesRegex(SearchUnavailable, '非公网'):
                web.fetch('http://public.example.com/', lambda: None)
            connect.assert_not_called()

    def test_redirect_to_private_address_is_rejected_and_public_ip_is_pinned(self):
        response = Mock(status=302)
        response.getheaders.return_value = [('Location', 'http://127.0.0.1/private')]
        response.getheader.return_value = 'http://127.0.0.1/private'
        from contextlib import nullcontext
        with patch.object(socket, 'getaddrinfo', return_value=public_records('1.1.1.1')) as dns, \
                patch.object(socket, 'socket') as sock, patch.object(http.client, 'HTTPConnection') as conn:
            conn.return_value.getresponse.return_value = nullcontext(response)
            with self.assertRaisesRegex(SearchUnavailable, '公开'):
                web.fetch('http://public.example.com/', lambda: None)
            dns.assert_called_once()
            sock.return_value.connect.assert_called_once_with(('1.1.1.1', 80))
            self.assertEqual(conn.return_value.request.call_args.args[:2], ('GET', '/'))

    def test_synthetic_dns_uses_only_verified_public_answers(self):
        resource = web.Resource('', 200, (), b'{"Status":0,"Answer":[{"type":1,"data":"10.0.0.1"}]}')
        with patch.object(socket, 'getaddrinfo', return_value=public_records('198.18.0.4')), \
                patch.object(web, 'fetch', return_value=resource) as dns:
            with self.assertRaisesRegex(SearchUnavailable, '非公网'):
                web.public_addresses('public.example.com', 80, socket.SOCK_STREAM, lambda: None)
            self.assertTrue(dns.call_args.args[0].startswith('https://8.8.8.8/'))
            dns.reset_mock()
            with self.assertRaises(SearchUnavailable):
                web.public_addresses('198.18.0.4', 80, socket.SOCK_STREAM, lambda: None)
            dns.assert_not_called()

    def test_document_links_and_json_retain_text_login_wall_fails(self):
        url = 'https://www.example.com/start'
        doc = web.Resource(url, 200, (('Content-Type', 'text/html'),),
                           b'<title>Doc</title><p>Chapter 1</p><a href="/next">Next</a><script>hidden</script>')
        with patch.object(web, 'fetch', return_value=doc), patch('src.core.public_web_browser.render', return_value='rendered') as render:
            self.assertEqual(web.read_page(url, lambda: None), 'rendered')
            render.assert_called_once()
        doc = web.Resource(url, 200, doc.headers, doc.data.split(b'<script>')[0])
        with patch.object(web, 'fetch', return_value=doc):
            page = web.read_page(url, lambda: None)
            self.assertIn('Chapter 1', page.text)
            self.assertEqual(page.links, (('Next', 'https://www.example.com/next'),))
        with patch.object(web, 'fetch', return_value=web.Resource(url, 200, (('Content-Type','application/json'),), b'{"answer":42}')):
            self.assertIn('"answer": 42', web.read_page(url, lambda: None).text)
        with self.assertRaisesRegex(SearchUnavailable, '登录'):
            web.checked_page(web.Page(url, 'Just a moment...', 'verify', ()))

    def test_dynamic_subrequests_only_anonymous_public_gets(self):
        ws = Mock()
        first = web.Resource('https://www.example.com/', 200, (), b'')
        session = RenderSession(ws, first, lambda: None)
        with patch('src.core.public_web_browser.fetch', return_value=first) as fetch:
            for url, method in [('http://127.0.0.1/', 'GET'), ('file:///C:/', 'GET'), (first.url, 'POST')]:
                session.resource(dict(request=dict(url=url, method=method), requestId='1', resourceType='XHR'))
                self.assertIn('Fetch.failRequest', ws.send.call_args.args[0])
            fetch.assert_not_called()
            session.resource(dict(request=dict(url=first.url + 'api', method='GET', headers={'Cookie':'private'}),
                                  requestId='2', resourceType='XHR'))
            fetch.assert_called_once_with(first.url + 'api', session.check, follow=False)
            self.assertIn('Fetch.fulfillRequest', ws.send.call_args.args[0])

    def test_ntp_unavailable_uses_validated_https_time_or_reports_failure(self):
        import json
        answer = dict(timeZone='Etc/UTC', year=2026, month=12, day=4, hour=5, minute=4, seconds=2, milliSeconds=123)
        reply = web.Resource('', 200, (), json.dumps(answer).encode())
        with patch.object(web, 'public_addresses', side_effect=OSError), patch.object(web, 'fetch', return_value=reply) as fetch:
            instant, source, url = web.network_time(lambda: None)
            self.assertEqual(instant.microsecond, 123000)
            self.assertIn('TimeAPI', source)
            self.assertTrue(fetch.call_args.args[0].startswith(url + '&request='))
            fetch.return_value = web.Resource('', 200, (), b'{}')
            with self.assertRaisesRegex(SearchUnavailable, '有效'):
                web.network_time(lambda: None)

    def test_compressed_response_is_bounded(self):
        import gzip
        headers = (('Content-Encoding', 'gzip'),)
        self.assertEqual(web.Resource('', 200, headers, gzip.compress(b'hello')).unpacked().data, b'hello')
        with self.assertRaisesRegex(SearchUnavailable, '上限'):
            web.Resource('', 200, headers, gzip.compress(bytes(web.MAX_BYTES + 1))).unpacked()

    def test_time_is_derived_from_network_in_requested_zone(self):
        with patch.object(web, 'network_time', return_value=(datetime(2026, 12, 3, 17, 3, 4, tzinfo=timezone.utc),
                                                             'Fixture clock', 'https://clock.example.com/')):
            self.assertTrue(reading.time_request('现在北京时间几点？'))
            response = reading.time_answer('现在北京时间几点？', lambda: None)
            self.assertIn('2026-12-04 01:03:04', response.text)
            self.assertEqual(response.sources[0][0], 'Fixture clock')

    def test_reference_must_come_from_operator_and_receipt(self):
        receipt = {'web_sources': [('Doc', 'https://one.example.com'), ('Next', 'https://two.example.com')]}
        for phrase in ('打开刚才第二条来源', '继续看下一页'):
            self.assertEqual(reading.resolve_target(phrase, 'https://invented.example.com', receipt)[0], receipt['web_sources'][1][1])
        with self.assertRaises(SearchUnavailable):
            reading.resolve_target('打开 https://one.example.com', 'https://invented.example.com', receipt)
        with self.assertRaises(SearchUnavailable):
            reading.resolve_target('打开第九条来源', '', receipt)
