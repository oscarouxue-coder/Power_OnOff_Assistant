"""Public platform lookup intent and original-post evidence from the model gateway."""
import re
from urllib.parse import urlsplit


_PLATFORM = re.compile(r'(?<![a-z0-9_])(?:twitter|x|推特|百度|baidu)(?![a-z0-9_])', re.I)
_CONTENT_SITE = re.compile(r'(?<![a-z0-9_])(?:github|bilibili|哔哩哔哩|b站)(?![a-z0-9_])', re.I)
_REPOSITORY = re.compile(r'项目|仓库|开源库|开源工具|trending|榜单|排行榜|热榜', re.I)
_VIDEO = re.compile(r'视频|榜单|排行榜|热榜|热门榜')
_DISCOVER = re.compile(r'有哪些|有什么|有没有|哪些|推荐|找找|找一下|看看|列出|盘点')
_RANKING = re.compile(r'(?:今天|今日|本周|最近|最新|当日|\s|的|上)*(?:热门(?:视频|项目|仓库|榜)|热榜|排行榜|榜单|trending)\s*$', re.I)
_EXPLANATION = re.compile(r'如何|怎么|是什么|什么意思|为什么|有何区别|有什么区别|推荐算法|推荐机制')
_LOOKUP = re.compile(r'有(?:没有|什么|哪些|无)|找(?:一下|找|到)|搜(?:索|搜|一下)|查(?:找|询|一下)|'
                     r'(?:发|写|说|报道)了(?:哪些|什么)|帮我(?:找|搜|查)|(?:帖子|推文|新闻|报道|动态|消息|文章).{0,8}(?:有哪些|吗)')
_STAFF = re.compile(r'openai.{0,12}(?:人员|员工|成员|团队|研究员|高管|工程师|创始人|staff|employees?)', re.I)
_X_HOSTS = {'x.com', 'www.x.com', 'mobile.x.com', 'twitter.com', 'www.twitter.com', 'mobile.twitter.com'}
_STATUS = re.compile(r'/([a-zA-Z0-9_]{1,15})/status/([1-9][0-9]{0,19})/?')
_UNNAMED_STATUS = re.compile(r'/i/(?:web/)?status/([1-9][0-9]{0,19})/?')
_REPORT = re.compile(r'推文|发推|发帖|推特|在\s*X\s*(?:上|发)|tweet|post(?:ed)? on X', re.I)
BAIDU_CHANNEL = '检索渠道：当前模型网关的公开网页检索。'


def named_platform(text):
    match = _PLATFORM.search(text)
    if match:
        return '百度' if match[0].lower() in ('百度', 'baidu') else 'X'
    return ''


def platform_lookup(clause):
    site = _CONTENT_SITE.search(clause)
    if site:
        content = _REPOSITORY if site[0].lower() == 'github' else _VIDEO
        if content.search(clause) and not _EXPLANATION.search(clause):
            if _DISCOVER.search(clause):
                return True
            return site.start() == 0 and bool(_RANKING.fullmatch(clause[site.end():]))
    platform = _PLATFORM.search(clause)
    lookup = _LOOKUP.search(clause)
    if not platform or not lookup or re.search(r'是什么|什么意思|如何|怎么', clause[:lookup.end()]):
        return False
    return (platform[0].lower() != 'x'
            or bool(re.match(r'\s*(?:上|平台|里|中)', clause[platform.end():]))
            or bool(re.search(r'(?:在|去|用|搜|搜索|查找)\s*$', clause[:platform.start()])))


def asks_for_posts(text):
    if named_platform(text) == 'X':
        return bool(re.search(r'推文|发推|tweets?|帖子|贴子|帖文|发帖|发了什么', text, re.I))
    return bool(re.search(r'推文|发推|tweets?', text, re.I) and not re.search(r'公众号|微信|小红书', text))


def _employer_evidence(handle, sources, documents, visible):
    account = rf'@{re.escape(handle)}(?![a-z0-9_])'
    role = r'(?:researcher|engineer|employee|co-founder|CEO|CTO|研究员|工程师|员工|联合创始人|首席执行官|首席技术官)'
    name = r'(?:(?-i:[A-Z][a-zA-Z.\x27-]+(?:\s+[A-Z][a-zA-Z.\x27-]+){0,3})\s*[(（])?'
    employment = re.compile(rf'{account}\s*[,，:：|（( -]*\s*(?:is (?:an? |the )?)?(?:OpenAI\s*{role}|'
                            rf'{role}\s+(?:at|of)\s+OpenAI)|OpenAI\s*{role}\s*[,，:：（( -]*\s*{name}{account}', re.I)
    for index in visible:
        title, url = sources[index - 1]
        if urlsplit(url).hostname not in ('openai.com', 'www.openai.com'):
            continue
        snippet = documents.get(url, (None, ''))[1]
        if re.search(r'前任|前员工|曾任|离职|former|previously|left OpenAI|no longer', title + ' ' + snippet, re.I):
            continue
        if employment.search(title) or employment.search(snippet):
            return index
    return None


def _report_excerpt(snippet):
    # Prefer a sentence about the post to navigation text or the headline of a digest.
    fragments = [s.strip(' \t#·') for s in re.split(r'[\n。！？]|(?<=\.)\s+', snippet)]
    sentences = [s for s in fragments if len(s) >= 12 and _REPORT.search(s)]
    sentences.sort(key=lambda s: bool(re.search(r'发帖|发文|发推|翻出|在\s*X|posted|tweeted', s, re.I)), reverse=True)
    return sentences[0][:180].replace('〔来源', '［来源') if sentences else ''


def post_lines(visible, sources, documents, query, period):
    originals, reports, related = {}, {}, []
    bounds = period.split(' 至 ') if period else ()
    for index in visible:
        title, url = sources[index - 1]
        parts = urlsplit(url)
        marker = f'〔来源{index}〕'
        published, snippet = documents.get(url, (None, ''))
        if published and bounds and not bounds[0] <= published.isoformat() <= bounds[1]:
            continue
        if parts.hostname in _X_HOSTS:
            post = _STATUS.fullmatch(parts.path)
            unnamed = _UNNAMED_STATUS.fullmatch(parts.path)
            if unnamed:
                handle, post_id = '', unnamed[1]
            elif post and post[1].lower() not in ('i', 'intent', 'share'):
                handle, post_id = post.groups()
            else:
                continue
            if _STAFF.search(query) and handle.lower() == 'openai':
                continue
            when = f'发布于 {published}' if published else '发帖日期待核实'
            author = '@' + handle if handle else '发帖账号待核实'
            if handle and _STAFF.search(query):
                proof = _employer_evidence(handle, sources, documents, visible)
                author += f'（OpenAI 任职来源〔来源{proof}〕）' if proof else '（OpenAI 任职未核实）'
            excerpt = ' '.join(snippet.split())[:240].replace('〔来源', '［来源')
            if post_id not in originals or handle and not originals[post_id].startswith('@'):
                originals[post_id] = f'{author} · {when} · {excerpt}{marker}'
        elif _REPORT.search(title + ' ' + snippet):
            excerpt = _report_excerpt(snippet)
            # Keep the source clickable even when the gateway supplies only its title.
            summary = re.sub(r'^(?:\d{4}年)?\d{1,2}月\d{1,2}日[，,]\s*', '', excerpt)
            key = (published, summary or title)
            when = f'报道于 {published} · ' if published else ''
            reports[key] = reports.get(key, when + excerpt) + marker
        else:
            related.append(marker)
    result = ['X 原帖', *originals.values()] if originals else []
    if reports:
        result.append('媒体转述' if originals else '媒体转述，未找到可核实原帖')
        result.extend(reports.values())
    if not originals and not reports:
        result.append('未找到可核实原帖。')
        if related:
            result.append('相关公开资料：' + ' '.join(related))
    return result
