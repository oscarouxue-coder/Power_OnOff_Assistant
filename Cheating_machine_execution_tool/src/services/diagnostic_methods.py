"""Local, versioned teaching records. Shared steps contain only registered read operations."""
from contextlib import closing
import json
import sqlite3


STEPS = {
    '接口回显': '核对本轮实际命令、配置期望与首次失败回显',
    '启动时序': '比较本轮上电、首次检查、首次通过及正常轮的 PC 观测时间',
    '串口现场': '核对本轮已采集串口中的启动、崩溃、复位原因及恢复记录',
    '计划操作': '对照同一批次的计划上下电和实际执行记录',
    '接口状态': '在当前 DUT 授权和安全点读取网络接口状态',
    '无线状态': '在当前 DUT 授权和安全点读取无线状态',
    '系统日志': '在当前 DUT 授权和安全点读取系统日志',
}
SCENARIOS = {'ra0': ('接口回显', '启动时序', '无线状态'), 'reboot': ('串口现场', '计划操作', '系统日志')}
TITLES = {'ra0': 'ra0 启动异常', 'reboot': '疑似非预期重启'}
ACTIVE_READS = {'接口状态': 'network', '无线状态': 'wifi', '系统日志': 'logs'}


CONDITIONS = {
    '接口缺失': ('ra0', 'No such device 或 device not found'),
    '全零MAC': ('ra0', '命令回显包含全零 MAC'),
    '重试恢复': ('ra0', '失败后同轮出现成功回显'),
    '内核崩溃': ('reboot', '同次串口出现 panic 或 Oops'),
    '随后启动': ('reboot', '崩溃记录之后出现启动序列'),
}


def effective_steps(method, matched):
    steps = []
    for rule in method.get('rules', ()):
        if rule['when'] in matched:
            steps.extend(rule['then'])
    return list(dict.fromkeys(steps + list(method['steps'])))


def named_steps(text):
    matches = [(text.find(name), name) for name in STEPS if name in text]
    aliases = {'开机多久': '启动时序', '开机时间': '启动时序', '正常轮': '启动时序',
               '串口': '串口现场', '上电记录': '计划操作', '看回显': '接口回显'}
    for phrase, name in aliases.items():
        if phrase in text:
            matches.append((text.find(phrase), name))
    return list(dict.fromkeys(name for _, name in sorted(matches)))


class DiagnosticMethods:
    def __init__(self, directory):
        self.path = directory / 'diagnostic_methods.sqlite3'

    def connect(self):
        db = sqlite3.connect(str(self.path), timeout=5)
        db.executescript("""
            CREATE TABLE IF NOT EXISTS platforms(name TEXT PRIMARY KEY, label TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS methods(platform TEXT, scenario TEXT, version INTEGER, payload TEXT NOT NULL,
                PRIMARY KEY(platform, scenario, version));
        """)
        return db

    def platforms(self):
        with closing(self.connect()) as db:
            return ['openWRT'] + [row[0] for row in db.execute(
                "SELECT label FROM platforms WHERE name <> 'openwrt' ORDER BY name")]

    def remember_platform(self, name):
        if name:
            with closing(self.connect()) as db, db:
                db.execute('INSERT OR IGNORE INTO platforms VALUES(?,?)', (name.casefold(), name))

    @staticmethod
    def _latest(db, platform, scenario):
        row = db.execute('SELECT payload FROM methods WHERE platform=? AND scenario=? ORDER BY version DESC LIMIT 1',
                         (platform.casefold(), scenario)).fetchone()
        return json.loads(row[0]) if row else None

    def latest(self, platform, scenario):
        if platform:
            with closing(self.connect()) as db:
                return self._latest(db, platform, scenario)

    def matching(self, platform, scenario, scope, *, include_inactive=False):
        if not platform:
            return None
        with closing(self.connect()) as db:
            entries = db.execute('SELECT payload FROM methods WHERE platform=? AND scenario=? ORDER BY version DESC',
                                 (platform.casefold(), scenario))
            seen, matches = set(), []
            for payload, in entries:
                method = json.loads(payload)
                restrictions = method.get('restrictions', {})
                key = tuple(sorted(restrictions.items()))
                if key in seen:
                    continue
                seen.add(key)
                if (method['active'] or include_inactive) and all(scope.get(k) == v for k, v in key):
                    matches.append((len(key), method['version'], method))
        return max(matches, key=lambda item: item[:2])[2] if matches else None

    def publish(self, draft, expected):
        if (not draft['platform'] or draft['scenario'] not in SCENARIOS or not draft['steps']
                or any(step not in STEPS for step in draft['steps'])
                or any(rule.get('when') not in CONDITIONS or CONDITIONS[rule['when']][0] != draft['scenario']
                       or not rule.get('then') or any(step not in STEPS for step in rule['then'])
                       for rule in draft.get('rules', ()))):
            raise ValueError('请核对软件平台、场景和只读步骤')
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            current = self._latest(db, draft['platform'], draft['scenario'])
            if (current or {}).get('version', 0) != expected:
                raise ValueError('方法已由其他项目更新，请重新回放后确认')
            value = dict(draft, version=expected + 1)
            db.execute('INSERT INTO methods VALUES(?,?,?,?)', (draft['platform'].casefold(), draft['scenario'],
                       value['version'], json.dumps(value, ensure_ascii=False)))
            return value

    def change_state(self, current, restore):
        latest = self.latest(current['platform'], current['scenario'])
        matching = self.matching(current['platform'], current['scenario'], current.get('restrictions', {}), include_inactive=True)
        if not latest or not matching or matching['version'] != current['version']:
            raise ValueError('方法已更新，请重新核对')
        draft = dict(current, active=False)
        if restore:
            with closing(self.connect()) as db:
                rows = db.execute('SELECT payload FROM methods WHERE platform=? AND scenario=? AND version<? ORDER BY version DESC',
                                  (current['platform'].casefold(), current['scenario'], current['version']))
                prior = next((v for payload, in rows for v in [json.loads(payload)]
                              if v.get('restrictions', {}) == current.get('restrictions', {})), None)
            if not prior:
                raise ValueError('没有可恢复的上一版方法')
            draft = prior
        return self.publish(draft, latest['version'])
