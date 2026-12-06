from datetime import date
from threading import Event
import unittest
from unittest.mock import Mock, patch
import requests

from src.core.ai_client import DiagnosticModelClient
from src.core.ai_web_search import SearchUnavailable, cited_answer, public_url, search_payload
from src.models.ai_diagnostics import ProviderProfile
from src.services.workspace_web_search import public_topic, safe_topic
from src.utils.ai_redaction import DiagnosticRedactor
from test_ai_core import FakeResponse


def gateway_reply(protocol='chat_completions', *, cited=True):
    sentence = '厂商公布模型更新。'
    citation = dict(url='https://example.com/releases', title='厂商公告',
                    start_index=0, end_index=len(sentence))
    if protocol == 'responses':
        return dict(status='completed', output=[
            dict(type='web_search_call', status='completed'),
            dict(type='message', content=[dict(type='output_text', text=sentence,
                annotations=[dict(type='url_citation', **citation)] if cited else [])])])
    return dict(choices=[dict(finish_reason='stop', message=dict(content=sentence,
        annotations=[dict(type='url_citation', url_citation=citation)] if cited else []))])


class WebSearchProtocolTests(unittest.TestCase):
    def test_named_platform_routes_content_queries_only(self):
        for platform in ('x', 'Twitter', '推特', '百度'):
            question = platform + '上有什么关于openai公司人员发表的推文吗？'
            self.assertEqual(public_topic(question), question[:-1])
        for question in ('X是什么？', 'X 上怎么发推文？', '变量 x 有哪些取值？', '请别在 Twitter 上搜推文',
                         '不要联网，百度上有什么新闻？', '搜索已确认案例'):
            self.assertIsNone(public_topic(question), question)
        self.assertEqual(public_topic('X 上有哪些介绍如何部署模型的帖子？'), 'X 上有哪些介绍如何部署模型的帖子')
        private = '百度上有什么关于这个项目的推文吗？'
        self.assertFalse(safe_topic(public_topic(private), private, (), DiagnosticRedactor()))

    def test_video_and_repository_discovery_uses_only_public_topics(self):
        for question in ('bilibili的今天热门视频有哪些?', 'github上有什么好玩的项目?',
                         'B站今天有什么热门视频', '哔哩哔哩今日排行榜', 'GitHub Trending 有哪些项目',
                         '推荐几个 GitHub 开源仓库', 'GitHub Trending'):
            self.assertEqual(public_topic(question), question.rstrip('?'), question)
        for question in ('GitHub 怎么用', 'B站的热门视频推荐算法是什么', '查本项目的 Git 日志',
                         'GitHub 项目和仓库有什么区别', '请勿在 GitHub 上搜索热门项目',
                         '离线回答，B站有哪些视频', '删除 GitHub 热门仓库', 'githubcli 有哪些项目'):
            self.assertIsNone(public_topic(question), question)
        private = 'GitHub 上有哪些私有仓库'
        self.assertFalse(safe_topic(public_topic(private), private, (), DiagnosticRedactor()))

    def test_post_results_derive_author_original_and_affiliation_from_citations(self):
        question = '百度上有什么关于openai公司人员发表的推文吗？'
        docs = [
            ('帐号主页', 'https://x.com/staffer', ''),
            ('公开发言', 'https://twitter.com/staffer/status/111', '新产品的公开说明。'),
            ('员工资料', 'https://openai.com/team/staffer', '@staffer is an engineer at OpenAI.'),
            ('另一条消息', 'https://x.com/reader/status/222', '我读了发布说明。'),
            ('媒体转述推文', 'https://news.example.com/story', '12月2日，研究人员在X发文介绍了新模型。'),
            ('公司官号', 'https://x.com/openai/status/333', ''),
        ]
        def receipt(items):
            body = '模型未经证实地声称所有人都是员工。'
            annotations = [dict(type='url_citation', url_citation=dict(title=t, url=u, start_index=0,
                                end_index=len(body))) for t, u, _ in items]
            call = dict(type='deepseek_web_search', status='completed', sources=[
                dict(url=u, snippet=s, published_at='2026-12-03') for _, u, s in items])
            message = dict(content=body, annotations=annotations, server_tool_calls=[dict(calls=[call])])
            return {'choices': [dict(message=message)]}
        answer, sources = cited_answer(receipt(docs), 'chat_completions', question=question)
        self.assertTrue(answer.startswith('检索渠道：当前模型网关'))
        self.assertIn('@staffer（OpenAI 任职来源', answer)
        self.assertIn('@reader（OpenAI 任职未核实）', answer)
        self.assertIn('发布于 2026-12-03', answer)
        self.assertNotIn('所有人都是员工', answer)
        self.assertEqual({url for _, url in sources}, {u for _, u, _ in docs[1:5]})
        answer, sources = cited_answer(receipt([docs[4]]), 'chat_completions', question=question)
        self.assertIn('媒体转述，未找到可核实原帖', answer)
        self.assertIn('研究人员在X发文介绍了新模型', answer)
        self.assertEqual(sources[0][1], docs[4][1])
        for items in ([], [docs[0]], [docs[-1]]):
            with self.assertRaisesRegex(SearchUnavailable, '未找到可核实原帖'):
                cited_answer(receipt(items), 'chat_completions', question=question)
        unnamed = ('原帖', 'https://x.com/i/web/status/111', '')
        answer, sources = cited_answer(receipt([unnamed, docs[1]]), 'chat_completions', question=question)
        self.assertEqual([url for _, url in sources], [docs[1][1]])
        self.assertIn('@staffer（OpenAI 任职未核实）', answer)
        former = ('OpenAI engineer @staffer', 'https://openai.com/about/team',
                  'Former OpenAI engineer @staffer is an engineer at OpenAI in an old bio.')
        answer, _ = cited_answer(receipt([former, docs[1]]), 'chat_completions', question=question)
        self.assertIn('任职未核实', answer)

    def test_real_transport_payload_and_provider_annotations_in_both_protocols(self):
        for protocol in ('responses', 'chat_completions'):
            with self.subTest(protocol=protocol):
                session = Mock()
                session.proxies = {}
                session.request.return_value = FakeResponse(gateway_reply(protocol))
                client = DiagnosticModelClient(ProviderProfile(protocol=protocol, model='fixture'), 'fixture-key',
                                               DiagnosticRedactor(), session=session)
                query = '最近的 AI 热点'
                payload, period = search_payload(client, query, query, date(2026, 12, 3))
                self.assertEqual(period, '2026-11-27 至 2026-12-03')
                reply = client.search_web(payload, Event())
                call = session.request.call_args
                self.assertIs(call.kwargs['json'], payload)
                self.assertFalse(call.kwargs['allow_redirects'])
                self.assertFalse(payload['stream'])
                messages = payload['input' if protocol == 'responses' else 'messages']
                self.assertEqual(messages[-1], {'role': 'user', 'content': query})
                self.assertEqual(len(messages), 2)
                if protocol == 'responses':
                    self.assertEqual(payload['tools'], [{'type': 'web_search'}])
                    self.assertFalse(payload['store'])
                else:
                    self.assertEqual(payload['web_search_options'], {})
                    self.assertNotIn('tools', payload)
                text, sources = cited_answer(reply, protocol, period)
                self.assertIn('厂商公布模型更新。〔来源1〕', text)
                self.assertEqual(sources, (('厂商公告', 'https://example.com/releases'),))
                session.request.assert_called_once()

    def test_search_does_not_accept_prose_urls_incomplete_receipts_or_unsafe_links(self):
        for protocol in ('responses', 'chat_completions'):
            reply = gateway_reply(protocol, cited=False)
            if protocol == 'responses':
                reply['output'][1]['content'][0]['text'] = '来源 https://example.com/fabricated'
            else:
                reply['choices'][0]['message']['content'] = '来源 https://example.com/fabricated'
            with self.assertRaisesRegex(SearchUnavailable, '可核实来源'):
                cited_answer(reply, protocol)
        result = gateway_reply('responses')
        result['output'][0]['status'] = 'failed'
        with self.assertRaisesRegex(SearchUnavailable, '检索回执'):
            cited_answer(result, 'responses')
        for url in ('file:///x', 'javascript:open()', 'https://127.0.0.1', 'http://router/',
                    'https://example.com@127.0.0.1', 'https://good.com\\@evil.com/', 'https://server.local/'):
            self.assertFalse(public_url(url), url)
        result = gateway_reply()
        result['choices'][0]['message']['annotations'][0]['url_citation']['end_index'] = 1000
        with self.assertRaises(SearchUnavailable):
            cited_answer(result, 'chat_completions')

    def test_official_deepseek_flash_uses_server_tool_and_requires_a_completed_search(self):
        for protocol in ('responses', 'chat_completions'):
            client = DiagnosticModelClient(ProviderProfile(model='deepseek-flash', protocol=protocol), 'key',
                                           DiagnosticRedactor(), session=Mock())
            payload, _ = search_payload(client, 'AI 热点', 'AI 热点')
            self.assertEqual(payload['tools'], [{'type': 'deepseek_web_search'}])
            self.assertNotIn('web_search_options', payload)
            self.assertEqual(payload['thinking'], {'type': 'disabled'})
            reply = gateway_reply(protocol)
            if protocol == 'chat_completions':
                with self.assertRaisesRegex(SearchUnavailable, '已完成的检索回执'):
                    cited_answer(reply, protocol, deepseek=True)
                reply['choices'][0]['message']['server_tool_calls'] = [
                    {'calls': [{'type': 'deepseek_web_search', 'status': 'completed', 'kind': 'search'}]}]
            self.assertTrue(cited_answer(reply, protocol, deepseek=True)[1])
        other = DiagnosticModelClient(ProviderProfile(model='deepseek-flash', base_url='https://gateway.example.com'),
                                      'key', DiagnosticRedactor(), session=Mock())
        self.assertIn('web_search_options', search_payload(other, 'AI', 'AI')[0])

    def test_local_topic_extraction_and_privacy(self):
        question = '那你 帮我总结一下最近的ai热点事件'
        self.assertEqual(public_topic(question), '最近的ai热点事件')
        self.assertIsNone(public_topic('请不要联网，帮我总结最近的 AI 热点'))
        self.assertEqual(public_topic('联网搜索手机不能联网的原因，附来源'), '手机不能联网的原因')
        self.assertEqual(public_topic('请用中文，帮我总结一下最近的 AI 热点，附来源'), '最近的 AI 热点')
        self.assertIsNone(public_topic('帮我搜索已确认案例'))
        for topic in ('SSID 长度限制', 'Linux 系统日志级别', '密码长度要求'):
            self.assertTrue(safe_topic(topic, '联网搜索 ' + topic, (), DiagnosticRedactor()))
        for query in ('刚才日志里的故障', 'DUT01 最新资讯', '192.168.1.1', 'work.internal',
                      'password:sample', 'sk-privatetoken', 'model-secret', 'SSID private-network', '密码为 abc123',
                      'AI 热点和客户代号珊瑚'):
            self.assertFalse(safe_topic(query, '联网搜索 ' + query, (), DiagnosticRedactor(('model-secret',))), query)
        self.assertTrue(safe_topic('Wi-Fi deauthentication reason 4', '联网搜索 Wi-Fi deauthentication reason 4',
                                   (), DiagnosticRedactor()))

    def test_transport_rechecks_grant_after_network_preparation_and_before_http(self):
        session = Mock()
        session.proxies = {}
        client = DiagnosticModelClient(ProviderProfile(model='m'), 'fixture-key', DiagnosticRedactor(), session=session)
        payload, _ = search_payload(client, '公开资料', '联网搜索公开资料')
        with self.assertRaises(InterruptedError):
            client.search_web(payload, Event(), may_dispatch=lambda: False)
        session.request.assert_not_called()

    def test_results_only_show_lines_with_provider_citations(self):
        data = gateway_reply()
        data['choices'][0]['message']['content'] += '\n未经核实的另一个事件。'
        answer, _ = cited_answer(data, 'chat_completions')
        self.assertNotIn('未经核实', answer)

    def test_recent_results_order_event_dates_label_publication_dates_and_keep_only_visible_sources(self):
        lines = ['【2026-12-01】', '消息甲', '消息乙', '材料', '2026-11-29 消息丙', '报道于 2026-11-01 消息丁', '消息戊']
        body = '\n'.join(lines)
        annotations, documents = [], []
        for key, day in (('甲', ''), ('乙', ''), ('丙', '2026-12-03'), ('丁', ''), ('戊', '')):
            url = 'https://example.com/' + str(ord(key))
            end = body.index('消息' + key) + 3
            annotations.append(dict(type='url_citation', url_citation=dict(
                url=url, title=key, start_index=end, end_index=end)))
            documents.append(dict(url=url, published_at=day, snippet='12月1日公布' if key in ('甲', '乙') else ''))
        msg = dict(content=body, annotations=annotations, server_tool_calls=[dict(calls=[dict(
            type='deepseek_web_search', status='completed', sources=documents)])])
        answer, sources = cited_answer({'choices': [{'message': msg}]}, 'chat_completions',
                                       '2026-11-27 至 2026-12-03', deepseek=True)
        self.assertEqual([title for title, _ in sources], ['丙', '甲', '乙', '戊'])
        self.assertEqual(answer.split('\n\n')[1:], [
            '报道于 2026-12-03 · 消息丙〔来源1〕', '【2026-12-01】 · 消息甲〔来源2〕',
            '【2026-12-01】 · 消息乙〔来源3〕', '日期待核实 · 消息戊〔来源4〕'])

    def test_gateway_rejection_quota_and_ignored_option_have_different_outcomes(self):
        for status, notice in ((400, '未接受'), (403, '受限'), (429, '受限'), (503, '未完成')):
            session = Mock()
            session.proxies = {}
            session.request.return_value = FakeResponse({'error': 'fixture-sensitive-body'}, status)
            client = DiagnosticModelClient(ProviderProfile(model='m'), 'test-key', DiagnosticRedactor(), session=session)
            payload, _ = search_payload(client, 'AI 动态', '本周 AI 动态')
            with self.assertRaisesRegex(SearchUnavailable, notice) as caught:
                client.search_web(payload, Event())
            self.assertNotIn('fixture-sensitive-body', str(caught.exception))
            session.request.assert_called_once()

        session.request.return_value = FakeResponse({'error': {'param': 'web_search_options',
                                                               'message': 'Unsupported parameter'}}, 400)
        with self.assertRaisesRegex(SearchUnavailable, '不支持联网检索'):
            client.search_web(payload, Event())

    def test_timeout_ends_this_query_and_a_new_request_can_succeed(self):
        session = Mock()
        session.proxies = {}
        client = DiagnosticModelClient(ProviderProfile(model='fixture'), 'fixture-key', DiagnosticRedactor(), session=session)
        payload, _ = search_payload(client, 'AI 动态', '最近 AI 动态')
        session.request.side_effect = [requests.Timeout(), FakeResponse(gateway_reply())]
        with patch('src.core.ai_client.collect_gateway_network', return_value='fixture diagnostic'):
            with self.assertRaisesRegex(SearchUnavailable, '超时'):
                client.search_web(payload, Event())
        session.request.assert_called_once()
        self.assertTrue(cited_answer(client.search_web(payload, Event()), 'chat_completions')[1])
