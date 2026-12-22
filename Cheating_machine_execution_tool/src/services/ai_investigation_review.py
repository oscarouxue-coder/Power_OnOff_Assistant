"""Verify report-local citations and distinguish a model hypothesis from an operator finding."""
import json
import re


LOCATED = '已定位故障环节'
LIKELY = '高度疑似'
INSUFFICIENT = '证据不足'
BLOCKED = '无法继续检查'
CONFIRMED = '已确认根因'
_LEVELS = (LOCATED, LIKELY, INSUFFICIENT, BLOCKED, CONFIRMED)
_REF = re.compile(r'(?<![A-Za-z0-9_])E[1-9]\d*(?![A-Za-z0-9_])')
_OVERCLAIM = re.compile(r'已确认根因|已定位到?(?:故障)?根因|根因(?:已经|已|得到)确认|(?:确认|确定|证实)(?:了)?(?:故障)?根因(?:为|是)|根因(?:就是|确定为|是|为)(?!未知|待|不明|未确认|否)')
_SAMPLE_TIME = re.compile(r'(?:时间未记录|\d\d:\d\d:\d\d) 第\d+轮第\d+次')
_NO_DATA = re.compile(r'^(?:未打开|串口未打开|无可用串口|无实时串口|无串口记录|未采集|无有效回显|未获取到)')
_QUOTE = re.compile(r'\[(E[1-9]\d*)\]\s*(?:中\s*)?[「“"\x60]([^」”"\x60\n]{2,160})[」”"\x60]')
_SILENCE = re.compile(r'再(?:没|无)|没有后续(?:输出|回显|记录)|从此无|停在.{0,80}之后|最后.{0,30}(?:表明|证明).{0,30}(?:卡住|停机|死机)')


def support_kind(name, result, status, timing):
    """A completed probe with zero replies is evidence, a rejected probe is not."""
    if status in ('未下发', '受阻或结果待核对'):
        return '受阻'
    if name == 'read_test_evidence':
        return '检索线索'
    if '历史对照' in timing or '其他批次' in timing:
        return '历史对照'
    if not result:
        return '缺测'
    if isinstance(result.get('evidence'), str):
        text = result['evidence'].strip()
        if not text or _NO_DATA.match(text):
            return '缺测'
    return '观测'


def _field(text, key):
    match = re.search(r'^[ \t]*(?:[-*•][ \t]+)?' + key + r'[：:][ \t]*(.*)$', text, re.M)
    if match and key == '反证与缺口' and not match[1].strip():
        rows = []
        for line in text[match.end():].strip().splitlines():
            if not line.strip() or line.startswith(('#', '优先检查', '诊断结论', '关键依据')):
                break
            rows.append(line.strip().removeprefix('- '))
        return ' '.join(rows)
    return match[1].strip() if match else ''


def normalize_summary(text):
    """Project a provider's multi-line preamble onto the three existing report fields."""
    lines = text.strip().splitlines()
    if not lines or not lines[0].startswith(('诊断结论：', '诊断结论:')):
        return text
    fields = ('诊断结论', '关键依据', '优先检查')
    parts, body, active = {}, [], ''
    for line in lines:
        match = re.fullmatch(r'(诊断结论|关键依据|优先检查)[：:](.*)', line.strip())
        if match and match[1] not in parts:
            active = match[1]
            parts[active] = [match[2].strip()] if match[2].strip() else []
        elif (line.startswith(('#', '反证与缺口', '\x60\x60\x60')) or
              active == '优先检查' and parts[active] or
              active and parts[active] and not re.match(r'^\s*(?:[-*•]|\d+[.、]|\[E\d+\])', line)):
            active = ''
            body.append(line)
        elif active and line.strip():
            parts[active].append(line.strip().removeprefix('- '))
        else:
            body.append(line)
    if not all(parts.get(key) for key in fields):
        return text
    # Equivalent wording in a provider's summary. The same verification still applies.
    first = parts['诊断结论'][0]
    equivalent = re.match(r'已定位(?:到(?!根因|原因|故障根因)|(?=故障在|本轮失败处于))', first)
    if equivalent:
        parts['诊断结论'][0] = LOCATED + ' · ' + first[equivalent.end():].lstrip(' ，：')
    header = [key + '：' + parts[key][0] for key in fields]
    extra = [line for key in fields for line in parts[key][1:]]
    if extra:
        body = ['## 补充依据', *extra, '', *body]
    return '\n'.join(header) + '\n\n' + '\n'.join(body).strip()


def _quoted_reply(source, command, continuation, outputs):
    """Accept a named command followed by its complete, explicitly labelled reply."""
    match = re.search(r'(?:实测|(?:有效|实际|原始)?回显)(?:为|是|[：:])?\s*[「“"\x60]([^」”"\x60\n]{2,160})[」”"\x60]', continuation)
    if not match or match[1] not in outputs:
        return False
    try:
        record = json.loads(source)
    except (ValueError, TypeError):
        return False  # An excerpt may be cut off. Never infer its fields.
    rows = record.get('samples') if isinstance(record, dict) else None
    if not isinstance(rows, list):
        return False
    matching = [item for item in rows if isinstance(item, dict) and item.get('command') == command]
    return len(matching) == 1 and matching[0].get('output') == match[1]


def assess(text, trace, retained='', material=None, actual_outputs=None):
    """Check the basis of the headline separately from caveats and rejected checks below it."""
    headline = _field(text, '诊断结论') or text.strip().partition('\n')[0]
    basis = _field(text, '关键依据')
    if '\n\n## 补充依据\n' in text:
        basis += '\n' + text.partition('\n\n## 补充依据\n')[2].partition('\n\n')[0]
    headline_refs = list(dict.fromkeys(_REF.findall(headline + '\n' + basis)))
    by_id = {item['id']: item for item in trace}
    cited = [eid for eid in headline_refs if by_id.get(eid, {}).get('kind') == '观测']
    verified, inconsistent = [], []
    for link in _QUOTE.finditer(basis):
        eid, quote = link.groups()
        if eid not in cited:
            continue
        # Exact, case-sensitive excerpts check provenance only. They do not prove causality.
        source = (material or {}).get(eid, by_id[eid].get('summary', ''))
        exact = quote.strip() and quote in source
        if eid in (actual_outputs or {}):
            # A matching sampling label can qualify a reply, never establish one.
            if exact and _SAMPLE_TIME.fullmatch(quote):
                continue
            # Never count the expected value or a configured command as a measured reply.
            measured = any(quote in output for output in actual_outputs[eid])
            if exact and not measured:
                # An observation summary may be followed by an explicit quoted output in
                # the same citation. Require the complete value and its matching source.
                continuation = re.split(r'\[E\d+\]|[；。\n]', basis[link.end():link.end()+240], 1)[0]
                measured = _quoted_reply(source, quote, continuation, actual_outputs[eid]) or any(
                    output and f'"output": "{output}"' in continuation and
                    f'"output": "{output}"' in source for output in actual_outputs[eid])
            exact = exact and measured
        (verified if exact else inconsistent).append(eid)
    unknown = sorted(set(_REF.findall(text)) - by_id.keys())
    claimed = next((value for value in _LEVELS if headline.lstrip('*【[ ').startswith(value)), '')
    overclaim = bool(_OVERCLAIM.search(text))
    limited = [item['id'] for item in trace if item['kind'] in ('缺测', '受阻')]
    counter = _field(text, '反证与缺口')
    issues = []
    silence = bool(_SILENCE.search(headline) and claimed in (LOCATED, CONFIRMED))
    if silence:
        issues.append('最后一条可见记录不能证明设备停在该处，须核实采集覆盖和独立的运行状态')
    if unknown:
        issues.append('本报告不存在所引材料 ' + '、'.join(unknown))
    if inconsistent:
        issues.append('原文与引文不符 ' + '、'.join(inconsistent))
    if overclaim:
        issues.append('模型不能代替因果验证或人工确认')
    if not cited:
        issues.append('关键依据缺少可核对的本次观测编号')
    elif claimed == LOCATED and not verified:
        issues.append('缺少可与编号逐字对应的观测原文')
    if claimed in (LOCATED, LIKELY, CONFIRMED) and not counter:
        issues.append('未说明反证或尚缺的检查')
    if retained:
        issues.append(retained)
    if not cited or unknown or inconsistent or silence:
        level = BLOCKED if retained or (limited and claimed == BLOCKED) else INSUFFICIENT
    elif claimed == BLOCKED:
        level = BLOCKED if retained or limited else INSUFFICIENT
    elif claimed == LOCATED and not overclaim and counter and verified:
        level = LOCATED
    elif claimed in (LOCATED, LIKELY, CONFIRMED) or overclaim:
        level = LIKELY
    else:
        level = INSUFFICIENT
    # Legacy short replies requesting a check are not diagnoses. Preserve their original display.
    ungrounded = not cited and (not headline_refs or claimed) and not re.match(
        r'^(?:[请需]|建议核对|继续核对|使用留存材料|取证受阻|模型未能生成)', headline)
    return dict(level=level, evidence_ids=cited, missing_ids=unknown, limited_ids=limited,
                quoted_ids=verified, inconsistent_ids=inconsistent, ungrounded=bool(ungrounded),
                limitations=issues, counterevidence=counter[:700], next_check=_field(text, '优先检查')[:500],
                claimed=claimed, overclaim=overclaim, unverified_silence=silence)


def needs_review(review):
    """Allow a bounded second look without forcing a checklist for a simple observation."""
    return bool(review['overclaim'] or review['missing_ids'] or review['inconsistent_ids']
                or review['ungrounded'] or review['claimed'] and review['level'] != LOCATED)


def reviewed_answer(text, review):
    """Invalid references and unsupported certainty never become the trusted summary."""
    if (review['overclaim'] or review['missing_ids'] or review['ungrounded']
            or review['inconsistent_ids'] or review.get('unverified_silence')):
        warning = '，'.join(review['limitations'])
        raw = _OVERCLAIM.sub('根因假设待核实', text).replace(LOCATED, '待验证的故障环节')
        return ('诊断结论：' + review['level'] + '，模型判断需核对。\n关键依据：' + warning +
                '\n优先检查：' + (review['next_check'] or '核对本报告取证记录与原始回显。') +
                '\n\n## 模型分析（未通过依据核对）\n' + raw)
    if review['claimed'] and review['level'] != review['claimed']:
        return text.replace(review['claimed'], review['level'] + '，以下为待核实的模型分析', 1)
    return text


def handoff_assessment(review, ids):
    """Only carry known evidence across the report-to-chat boundary, with chat IDs."""
    result = {'level': review['level'], 'source': '历史报告，仅供对照，须核对本次现场'}
    for field in ('evidence_ids', 'limited_ids', 'quoted_ids'):
        result[field] = [ids[e] for e in review.get(field, ()) if e in ids]
    for field in ('counterevidence', 'next_check'):
        result[field] = _REF.sub(lambda m: ids.get(m[0], '缺少对应材料'), review.get(field, ''))
    return result
