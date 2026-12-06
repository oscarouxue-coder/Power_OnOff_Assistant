"""Session consent and dispatch for public search, page reading and network time."""
from dataclasses import asdict
import re
import http.client
import ssl
from urllib.parse import urlsplit
from threading import Thread
from uuid import uuid4

from src.core import public_web
from src.services import workspace_web_read as web_read
from src.core.ai_client import DiagnosticModelClient
from src.core.ai_request_stop import ModelRequestStop
from src.core.ai_social_search import BAIDU_CHANNEL, named_platform, platform_lookup
from src.core.ai_web_search import SearchUnavailable, cited_answer, deepseek_web_tool, search_payload
from src.models.ai_session_scope import source_identity
from src.services.ai_context_budget import context_capacity
from src.services.ai_context_usage import reply_usage, request_usage
from src.services.ai_store import profile_fingerprint
from src.services.workspace_model_turn import Decision
from src.utils.ai_redaction import DiagnosticRedactor


_SEARCH_PREFIX = re.compile(r'^(?:(?:请|麻烦|帮我|帮忙|你|能否|可以)\s*)*'
    r'(?:在网上(?:查找|查|搜)|上网(?:查找|查|搜)|联网(?:搜索|检索|搜|查找|查)|'
    r'网上(?:搜索|搜|查)|搜索(?:公开资料)?|搜一下|检索公开资料|web\s+search|search\s+the\s+web)'
    r'(?:一下|一下子|一查|一搜|下)?[\s：:，,]*', re.I)
_NEWS = re.compile(r'(?:近期|最近|本周|这周|今日|今天|近\s*\d+\s*天|最新|本月).{0,90}'
                   r'(?:热点|新闻|资讯|动态|发布了哪些|发生了什么)|(?:新闻|热点).{0,30}(?:汇总|总结|有哪些)', re.I)
_LOCAL_LOOKUP = re.compile(r'^(?:(?:请|帮我)\s*)*(?:搜索|搜一下|检索)\s*'
                           r'(?:已确认案例|案例库|会话历史|项目报告|历史日志)')
_PRIVATE = re.compile(r'[\r\n\\/@=<>]|://|[a-z]:|(?:\d{1,3}\.){3}\d{1,3}|(?:[\da-f]{0,4}:){2}|'
    r'(?:[0-9a-f]{2}[:-]){5}|[A-Za-z0-9_+-]{28,}|'
    r'刚才|上[一条轮次]|上述|这个(?:故障|项目|设备|问题)|这段|这份|日志(?:里|内容|片段|如下|原文)|'
    r'(?:凭据|口令|密钥|密码|账号|用户名|网络名)\s*(?:为|是|[：:]|\s+[a-z0-9_-])|'
    r'\b(?:sk-|gh[pousr]_|AKIA)[a-z0-9_-]{6,}|\b[\w.-]+\.(?:local|internal|corp|lan)\b|'
    r'(?:私有|私密)(?:的)?\s*(?:GitHub\s*)?(?:仓库|项目|视频|库)|'
    r'内部|内网|样机|本机|本项目|(?:本地|当前|这个)(?:测试)?项目|项目名|项目代号|客户代号|客户名|未公开|保密|工单号|我的|我叫|手机号|身份证|配置文件|序列号|'
    r'(?<![a-z])(?:DUT\s*[-_]?\d+|COM\d+|bearer\s+\S+|webhook)(?![a-z])|'
    r'(?<![a-z])(?:token|authorization|cookie|api[_ -]?key|password|passwd|secret|ssid|serial[_ -]?number)'
    r'(?:\s*[：:]|\s+(?:is\s+)?[a-z0-9_-]+)', re.I)
_DECLINE = re.compile(r'(?:只|仅)(?:用|使用|查阅|依据|参考)本地(?:资料|记录|信息)|'
                      r'(?:不要|不用|不许|不必|别|禁止|无需|暂不|请勿)(?:.{0,4}|(?:在|用|去)\s*'
                      r'(?:twitter|baidu|x|百度|推特|github|bilibili|哔哩哔哩|b站)\s*(?:上|里)?)\s*(?:联网|上网|搜索|检索|搜|查)|'
                      r'(?:^|[，,。；;\s])(?:请)?不联网(?:[，,。；;\s]|回答|$)|离线回答', re.I)


def public_topic(text):
    """Recognize explicit lookups locally so the search never needs project history."""
    if _DECLINE.search(text) or _LOCAL_LOOKUP.match(text):
        return None
    match = _SEARCH_PREFIX.match(text.strip())
    if match:
        return re.split(r'[，,；;。！？?!\n]', text.strip()[match.end():], maxsplit=1)[0].strip()
    for clause in re.split(r'[，,；;。！？?!\n]', text):
        if (_NEWS.search(clause) and not _PRIVATE.search(text)) or platform_lookup(clause):
            return re.sub(r'^(?:(?:那你|麻烦|请|你|帮我|总结|整理|介绍|一下|看看|讲讲)\s*)+', '', clause.strip()).strip()
    return None


def safe_topic(query, text, projects, redactor):
    if (not 1 <= len(query.strip()) <= 180 or query not in text or _PRIVATE.search(text) or _DECLINE.search(text)
            or redactor.text(query) != query or not re.fullmatch(r'[\w\s.,，。:：?？()（）《》+#·、-]+', query)):
        return False
    return not any(p.name and p.name.casefold() in query.casefold() for p in projects)


def web_request(text):
    if _DECLINE.search(text) or web_read._NO.search(text):
        return None
    if web_read.time_request(text):
        return 'web.time', {}
    if web_read.open_request(text):
        addresses = web_read.urls(text)
        return 'web.open', {'target': addresses[0] if addresses else text.strip()[:160]}
    topic = public_topic(text)
    if topic is None and web_read._VERIFY.search(text):
        match = re.match(r'^(?:请|帮我)?(?:查一下|查找|查询|查查|搜搜)\s*([^，,。；;]+)', text)
        topic = match[1].strip() if match else None
    if topic is not None:
        return 'web.search', {'query': topic}
    return None


class WorkspaceWebSearch:
    def __init__(self, chat):
        self.chat = chat

    def _profile(self, row):
        if row.get('engine', 'native') != 'native' or source_identity(row.get('source')) != source_identity(None):
            return None
        profile = self.chat._profile()
        if not profile or not profile.model or profile.protocol not in ('responses', 'chat_completions'):
            return None
        return profile

    def _connection_state(self, row):
        profile = self._profile(row) if row else None
        if not profile:
            return None, '', ''
        binding = 'public-internet-v1:' + profile_fingerprint(profile) + ':' + self.chat.store.setting('web_search_selection_revision', '')
        return profile, binding, binding + ':' + row.get('web_search_revision', '')

    def permission(self, row):
        _, binding, revision = self._connection_state(row)
        return bool(binding and row.get('web_search_grant') == binding), revision

    def set_permission(self, identifier, revision, enabled):
        chat = self.chat
        row = chat._row(identifier)
        profile, binding, current = self._connection_state(row)
        if (chat.selected != identifier or not current or current != revision or type(enabled) is not bool):
            raise ValueError('联网检索的会话或模型已变化，请重新选择。')
        if (row.get('web_search_grant') == binding) != enabled:
            chat.store.update_chat(identifier, profile=asdict(profile), web_search_revision=uuid4().hex,
                                   web_search_grant=binding if enabled else '')
            turn = chat.pending.get(identifier)
            if not enabled and turn and turn.search_token:
                turn.stop.set()
            chat.host._emit('[AI助手] 本会话公网访问授权已' + ('开启' if enabled else '关闭'))
        return chat._select_existing(chat._row(identifier))

    def start(self, identifier, arguments, text, request_id='', *, operation='web.search'):
        from src.services.qt_workspace_chat import PendingTurn
        chat = self.chat
        row = chat._row(identifier)
        if identifier != chat.selected or identifier in chat.pending or chat.host._closing.is_set():
            raise ValueError('会话已切换或上一轮仍在执行。')
        profile, binding, token = self._connection_state(row)
        granted = bool(binding and row.get('web_search_grant') == binding)
        query = arguments.get('query', '')
        key = chat.store.key(profile) if granted and profile else ''
        redactor = DiagnosticRedactor((key,))
        target, offset, digest = '', 0, ''
        notice = ''
        clean = not (_DECLINE.search(text) or web_read._NO.search(text))
        if operation == 'web.search':
            clean = clean and safe_topic(query, text, chat.projects(), redactor)
        elif operation == 'web.open':
            recent = next((m for m in reversed(chat._recent_messages(identifier))
                           if m.get('role') == 'assistant' and m.get('web_sources')), {})
            try:
                target, offset, digest = web_read.resolve_target(text, arguments['target'], recent)
                if not web_read.safe_url(target, redactor):
                    raise SearchUnavailable('请提供不含认证信息的公开 HTTP 或 HTTPS 网址。')
            except SearchUnavailable as exc:
                notice = str(exc)
        elif operation == 'web.time':
            clean = clean and bool(re.search(r'时间|几点|time', text, re.I))
        original = chat.applying[1] if chat.applying else None
        if notice:
            clean = False
        elif not clean:
            notice = '请单独输入可公开的检索词，例如“联网搜索 Wi-Fi deauthentication reason 4”。'
        elif not profile:
            notice = '当前没有可用的原生模型连接，请在 AI 模型连接中保存并选择模型。'
        elif not granted or original and original.web_revision != token:
            notice = '请在当前会话菜单开启“允许访问公开互联网”，然后重新发送公开查询。'
        else:
            notice = ''
        if notice:
            if not original:
                chat._message(identifier, 'user', text if clean else '请求联网检索（需提供公开关键词）', 'workspace_local')
            chat._message(identifier, 'assistant', notice, 'workspace_local', public_request_id=request_id or uuid4().hex,
                          operation_state='not_started')
            chat.host._emit('[AI助手] 联网检索已跳过 · ' + notice)
            return True
        chat.public_tools.registry.validate(operation, arguments)
        stop = ModelRequestStop()
        client = DiagnosticModelClient(profile, key, redactor, emit=chat.host._emit)
        try:
            payload, period = search_payload(client, query, text) if operation == 'web.search' else ({}, '')
            usage = (request_usage(profile, context_capacity(chat.store, profile),
                                   len(redactor.dumps(payload).encode('utf-8')), 0) if payload else {})
            request_id = request_id or uuid4().hex
            if not original:
                chat._message(identifier, 'user', text, workspace_request_id=request_id, context_usage=usage or None)
            result = []

            def may_dispatch():
                return (not stop.is_set() and not chat.host._closing.is_set()
                        and self.permission(chat._row(identifier)) == (True, token))

            def check():
                if not may_dispatch():
                    raise InterruptedError('公网访问已取消')

            def open_page(url, start, fingerprint, counted):
                check()
                chat.host._emit('[AI助手] 读取公开网页 · ' + urlsplit(url).hostname)
                if not web_read.safe_url(url, redactor):
                    raise SearchUnavailable('来源不是可匿名读取的公开网址。')
                page = public_web.read_page(url, check, dynamic=bool(re.search('动态网页|动态页面|渲染', text)))
                check()
                if urlsplit(page.url).hostname != urlsplit(url).hostname:
                    chat.host._emit('[AI助手] 网页最终来源 · ' + urlsplit(page.url).hostname)
                question = web_read.public_question(text, _PRIVATE, chat.projects(), redactor)
                return web_read.page_answer(page, question, start, fingerprint, client, check, stop, counted,
                                            context_capacity(chat.store, profile))

            def run():
                check()
                if operation == 'web.open':
                    return open_page(target, offset, digest, usage)
                if operation == 'web.time':
                    chat.host._emit('[AI助手] 查询网络时间 · time.cloudflare.com')
                    answer = web_read.time_answer(text, check)
                    check()
                    chat.host._emit('[AI助手] 已收到授时回执 · ' + answer.sources[0][0])
                    return answer, usage
                counted = usage
                try:
                    response = client.search_web(payload, stop, may_dispatch=may_dispatch)
                    body, sources = cited_answer(redactor.object(response), profile.protocol, period,
                                                 deepseek=deepseek_web_tool(profile), question=text)
                    counted = reply_usage(usage, response.get('usage'), profile.protocol, body, redactor.dumps)
                    body = '网关检索摘要\n' + body
                except SearchUnavailable as exc:
                    if not any(word in str(exc) for word in ('不支持联网检索', '未接受联网检索', '未返回已完成', '需要返回结构化')):
                        raise
                    from src.core.public_web_browser import browser_search
                    check()
                    chat.host._emit('[AI助手] 网关未提供检索能力，读取公开搜索页 · www.bing.com')
                    body, sources = browser_search(query, check)
                if web_read._VERIFY.search(text) and sources:
                    return open_page(sources[0][1], 0, '', counted)
                return Decision(text=redactor.text(body), sources=sources), counted

            def search():
                try:
                    decision, counted = run()
                    check()
                    result.append((decision, counted, ''))
                except InterruptedError:
                    stop.set()
                    result.append((None, usage, '本轮联网检索已取消。'))
                except SearchUnavailable as error:
                    detail = str(error)
                    if named_platform(text) == '百度':
                        detail = BAIDU_CHANNEL + '\n' + detail
                    result.append((None, usage, detail))
                except ssl.SSLError:
                    result.append((None, usage, '网站 TLS 证书或安全连接校验失败。'))
                except (OSError, http.client.HTTPException):
                    result.append((None, usage, '公网请求失败，请核对网络连接或稍后重试。'))
                except Exception:
                    result.append((None, usage, '公网访问未完成，未取得可核对的结果。'))
                finally:
                    client.session.close()

            thread = Thread(target=search, name='qt-workspace-web-search', daemon=True)
            turn = PendingTurn(thread, stop, result, profile, request_id, usage, text,
                               original.generation if original else None, chat._binding(row, text),
                               tuple(row.get('pending_project_choices') or ()), search_token=token)
            chat.pending[identifier] = turn
            thread.start()
        except Exception:
            chat.pending.pop(identifier, None)
            client.session.close()
            raise
        chat.host._emit('[AI助手] 已提交公网访问 · ' + operation + ' · ' + request_id)
        return True
