"""Versioned operator skills. Only the three registered read workflows are callable."""
from dataclasses import dataclass, replace
from functools import lru_cache
import json
from pathlib import Path
import re


SKILL_IDS = ('night-review', 'run-readiness', 'upgrade-check')
SECTION_WORDS = {
    '掉线次数': r'掉线(?:次数|几次)|次数|哪几台掉',
    '观测不足': r'观测不足|没采到|没有数据|缺少采样|缺数据',
    '证据明细': r'证据|明细|日志|详情',
    '配置缺项': r'缺项|缺什么|就绪|配置',
    '参测目标': r'参测|通道|接线',
    '当前任务': r'当前任务|在跑|运行状态|进度',
    '逐台版本': r'逐台|每台|版本结果',
    '原任务': r'原任务|任务编号',
    '回执依据': r'回执|依据|读值',
}
_TEACH = re.compile(r'^(?:请)?(?:记住[，,：:]?\s*)?(?:以后|下次|今后)(?:当)?(?:我(?:再)?(?:问|说)|遇到)\s*'
                    r'[“「《"]?([^，,；;。\n”」》"]{2,60})[”」》"]?\s*[，,：:]\s*(.+)$', re.S)
_REGULAR_PREFERENCE = re.compile(r'(?:以后|今后)([^，,。！？?!\n]{2,60}?)都(先(?:报|列|看).+)')
_NIGHT_PRESENTATION = re.compile(
    r'(?:这次|本次|这回)(?:请)?(?:先报|先列|先看|只看|只报)(?:掉线次数|观测不足|证据明细|摘要)'
    r'(?:[，,](?:再|然后)(?:报|列|看)(?:掉线次数|观测不足|证据明细))?[。！!]?')
_OPERANDS = re.compile(r'(?:DUT|CH|COM|通道)\s*\d|(?:\d{1,3}\.){3}\d{1,3}|[\\/=@]|'
                       r'密码|口令|令牌|密钥|webhook|token|password|secret', re.I)


@dataclass(frozen=True)
class Skill:
    name: str
    title: str
    description: str
    version: str
    examples: tuple
    sections: tuple
    instructions: str
    concise: bool = False
    scope: str = '内置'
    compare_peers: bool = False


@lru_cache(maxsize=1)
def catalog():
    directory = Path(__file__).resolve().parents[2] / 'assets' / 'ai_skills'
    result = {}
    for name in SKILL_IDS:
        content = (directory / name / 'SKILL.md').read_text(encoding='utf-8')
        _, header, body = content.split('---', 2)
        fields = dict((key.strip(), value.strip().strip('"')) for line in header.splitlines()
                      if ':' in line for key, value in [line.split(':', 1)])
        sections = tuple(fields['sections'].split('|'))
        if fields['name'] != name or not sections or not set(sections) <= SECTION_WORDS.keys():
            raise ValueError('内置技能格式无效：' + name)
        result[name] = Skill(name, fields['title'], fields['description'], fields['version'],
                             tuple(fields['examples'].split('|')), sections, body.strip(),
                             concise=fields.get('detail') == 'summary')
    return result


def normal(text):
    return re.sub(r'[\s，,。！？?!“”「」]', '', text).casefold()


def presentation(skill, text):
    """A turn can reorder registered sections without changing a saved preference."""
    found = [(match.start(), section) for section in skill.sections
             for match in [re.search(SECTION_WORDS[section], text)] if match]
    sections = tuple(dict.fromkeys([s for _, s in sorted(found)] + list(skill.sections)))
    concise = skill.concise
    if re.search(r'只(?:要|报|看|给).*?(?:摘要|结论|次数)|先.*?(?:次数|摘要).*?(?:再|追问)|简短|简报|简洁|只看摘要', text):
        concise = True
    if re.search(r'(?:这次|本次|直接|现在)?(?:展开|详列|详细)(?:说|看|列|展示|日志|明细|证据)?', text) and not re.search(r'追问|再展开', text):
        concise = False
    peers = skill.compare_peers
    if re.search(r'同批对照|对照同批|和同批.*(?:比较|对照)|对比其他', text):
        peers = True
    if re.search(r'只(?:查|看)(?:目标|这台|这一台)|不(?:用)?(?:对照|对比)', text):
        peers = False
    return replace(skill, sections=sections, concise=concise, compare_peers=peers)


def render_sections(skill, sections):
    return '\n\n'.join(sections[key] for key in skill.sections if sections.get(key))


def teaching(text):
    words = text.strip()
    explicit = _TEACH.fullmatch(words)
    if explicit or re.search(r'[?？吗呢]|能不能|可不可以', words):
        return explicit
    return _REGULAR_PREFERENCE.fullmatch(words)


def night_followup(text):
    words = text.strip()
    return bool(words in ('展开复盘明细', '继续掉线排查') or _NIGHT_PRESENTATION.fullmatch(words)
                or re.fullmatch(r'查看观测\s*[#＃]\d+[。]?', words))


def classify(text, skills):
    clean = normal(text)
    if re.search(r'怎么(?:教|设置|使用)|如何|不要(?:查|复盘)|别(?:查|复盘)|不用查', text):
        return ''
    for skill in skills:
        if clean == normal(skill.title) or any(normal(alias) == clean for alias in skill.examples):
            return skill.name
        for alias in skill.examples:
            if re.match(re.escape(normal(alias)) + r'(?:这次|本次|先报|先列|先看|只看摘要|展开明细)', clean):
                return skill.name
    if re.search(r'(?:昨晚|昨夜|夜里|夜间).{0,35}(?:稳不稳|稳定|离线|掉过线|掉线|掉了几次|断过|断线)', text):
        return 'night-review'
    if re.fullmatch(r'(?:请)?(?:先别|先不|暂不|不要)(?:启动|开跑)[。！!]?', text.strip()) or re.search(r'能不能(?:开跑|跑|开始挂测)|(?:挂测|开跑).{0,8}(?:条件|就绪)|'
                 r'(?:先别|暂不|先不|不要)(?:启动|执行|开跑).{0,14}(?:缺|条件|配置)|条件(?:齐了|够了)', text):
        return 'run-readiness'
    if re.search(r'(?:刚才|刚刚|上次|升级后|升完|目标版本).{0,38}(?:到目标版本|版本.{0,8}(?:一致|对上|相同)|升级到|达到目标)', text):
        return 'upgrade-check'
    return ''


def history(store, name):
    return store.setting('native_skill:' + name, [])


def effective(name, stores):
    base = catalog()[name]
    for label, store in stores:
        revisions = history(store, name)
        if revisions and revisions[-1]['enabled']:
            row = revisions[-1]
            return replace(base, scope=label, version=base.version + '.' + str(len(revisions)),
                           examples=tuple(dict.fromkeys([*row['aliases'], *base.examples])),
                           sections=tuple(row['sections']), concise=row['concise'], compare_peers=row.get('compare_peers', False))
    return base


def save_revision(store, name, expected, data):
    """CAS the exact prior document, including across processes with different connections."""
    key = 'native_skill:' + name
    with store.lock, store.db:
        row = store.db.execute('SELECT payload FROM settings WHERE name=?', (key,)).fetchone()
        old = json.loads(row[0]) if row else []
        if len(old) != expected:
            raise ValueError('这项技能已被修订，请重新查看后再修改。')
        payload = json.dumps([*old, data], ensure_ascii=False)
        cursor = (store.db.execute('UPDATE settings SET payload=? WHERE name=? AND payload=?', (payload, key, row[0]))
                  if row else store.db.execute('INSERT OR IGNORE INTO settings VALUES(?,?)', (key, payload)))
        if cursor.rowcount != 1:
            raise ValueError('这项技能已被修订，请重新查看后再修改。')


def draft_from(alias, rules, skills):
    alias = alias.strip(' “「」”"')
    if _OPERANDS.search(alias) or not 2 <= len(alias) <= 60 or re.search(r'[\r\n，,；;。]', alias):
        raise ValueError('触发问法请使用通用说法，具体设备、地址和凭据在每次办理时核对。')
    if re.search(r'(?:帮我|现在|立即|直接|马上)(?:启动|执行|停止|下电|重启|升级|写入)', alias):
        raise ValueError('请使用查询问法作为技能触发词，保留明确操作指令的原含义。')
    name = classify(alias, skills) or next((s.name for s in skills if s.title in rules), '')
    if not name:
        if re.search(r'掉线|离线|采样|心跳', rules):
            name = 'night-review'
        elif re.search(r'挂测|就绪|接线|参测', rules):
            name = 'run-readiness'
        elif re.search(r'目标版本|升级后', rules):
            name = 'upgrade-check'
        else:
            matches = [s.name for s in skills if any(section in rules for section in s.sections)]
            if len(matches) == 1:
                name = matches[0]
    if not name:
        raise ValueError('请在教法中指明夜间掉线复盘、挂测前核对或执行后版本核对。')
    base = next(s for s in skills if s.name == name)
    projected = presentation(base, rules)
    aliases = [alias] + [a for a in base.examples if a not in catalog()[name].examples and a != alias]
    replay = dict(question=alias, action='use_skill', skill=name, sections=list(projected.sections),
                  evidence={'night-review': '批次及观测编号', 'run-readiness': '保存配置及任务状态',
                            'upgrade-check': '升级及读回任务编号'}[name], device_writes=0)
    return name, dict(aliases=aliases, sections=list(projected.sections), concise=projected.concise,
                      compare_peers=projected.compare_peers, enabled=True, replay=replay)
