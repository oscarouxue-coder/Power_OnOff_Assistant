"""Paired, blinded evidence comparison on synthetic incidents, with no device transport."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def selected_model(*, deepseek=False):
    from src.core.ai_credentials import WindowsCredentialCipher
    from src.models.ai_diagnostics import ProviderProfile
    from src.services.ai_store import canonical_url
    from src.services.workspace_service import workspace_data_dir
    workspace = workspace_data_dir()
    def read(db, sql, args=()):
        with closing(sqlite3.connect((workspace / db / 'diagnostics.sqlite3').as_uri() + '?mode=ro', uri=True)) as conn:
            return conn.execute(sql, args).fetchone()
    if deepseek:
        with closing(sqlite3.connect((workspace / 'models' / 'diagnostics.sqlite3').as_uri() + '?mode=ro', uri=True)) as conn:
            matches = [item for item in conn.execute('SELECT payload,binding,credential FROM profiles')
                       if item[2] and json.loads(item[0]).get('model') == 'deepseek-flash'
                       and json.loads(item[0]).get('base_url', '').rstrip('/') == 'https://api.deepseek.com']
        if len(matches) != 1:
            raise ValueError('需要唯一的已配置 DeepSeek Flash 官方连接')
        row = matches[0]
    else:
        selection = read('power-setup-ai', "SELECT payload FROM settings WHERE name='selected_profile'")
        row = selection and read('models', 'SELECT payload,binding,credential FROM profiles WHERE id=?',
                                 (json.loads(selection[0]),))
    if not row or not row[2]:
        raise ValueError('本机未选择有凭据的原生模型')
    profile = ProviderProfile(**json.loads(row[0]))
    if row[1] != profile.id + '|' + canonical_url(profile.base_url) or profile.protocol == 'zcode':
        raise ValueError('已选模型连接身份无效')
    return profile, WindowsCredentialCipher().decrypt(row[2], row[1])


def samples():
    def check(t, result, matched=False):
        return dict(kind='check', time=t, matched=matched, output=result)
    def serial(t, line):
        return dict(kind='serial', time=t, text=line)
    power = dict(kind='power', time=101, enabled=True)
    return [
        ('A', 'ra0', '命令匹配失败，后续本轮成功', [power, check(106, 'ra0: No such device'), check(118, 'ra0 UP', True)], '暂时缺接口'),
        ('B', 'ra0', '命令匹配失败', [check(205, 'ra0 HWaddr 00:00:00:00:00:00 UP BROADCAST')], '全零MAC'),
        ('C', 'ra0', '命令匹配失败', [check(308, 'ra0 flags=4099<UP,BROADCAST,MULTICAST>')], '输出格式'),
        ('D', 'ra0', '通道最终失败', [serial(402, 'radio0: failed to load firmware: -2; register ra0 aborted'),
                                      check(409, 'ra0: No such device')], '无线固件加载'),
        ('E', 'reboot', '本轮正常', [power, serial(107, 'U-Boot 2023'), serial(119, 'Starting kernel')], '计划启动'),
        ('F', 'reboot', '本轮后续恢复', [serial(515, 'Kernel panic - not syncing: fatal exception'),
                                          serial(528, 'U-Boot 2023')], '崩溃后启动'),
        ('G', 'reboot', 'Ping 超时', [dict(kind='business', time=620, text='Ping 超时；没有串口或供电记录')], '原因未明'),
        ('H', 'ra0', '命令匹配通过', [check(704, 'ra0: UP BROADCAST', True)], '检查正常'),
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--selected-model', action='store_true', help='向当前原生模型发送两组不含项目数据的模拟材料')
    args = parser.parse_args()
    from src.services.diagnostic_incidents import evaluate
    from src.core.ai_client import DiagnosticModelClient
    from src.utils.ai_redaction import DiagnosticRedactor
    cases = samples()
    # The deployed checker records its configured expectation. The model comparison
    # keeps the original paired input so its historical score remains reproducible.
    offline = {}
    for sample, scenario, _, rows, _ in cases:
        observations = [dict(row, expected='UP BROADCAST') if row['kind'] == 'check' else row for row in rows]
        offline[sample] = evaluate(scenario, observations)
    output = {'source': '合成盲测材料；比较提供给模型的证据，不代表实机准确率', 'samples': len(cases),
              'offline': offline}
    if args.selected_model:
        profile, key = selected_model()
        client = DiagnosticModelClient(profile, key, DiagnosticRedactor())
        output['model'] = profile.model
        try:
            for mode in ('原摘要', '新增现场'):
                data = [{'id': i, '摘要': before, **({'现场': rows} if mode == '新增现场' else {})}
                        for i, _, before, rows, _ in cases]
                prompt = ('逐例独立判断；证据不足选原因未明。仅返回 JSON 对象，以 id 为键，值含 layer 和 confirmed。'
                          'layer 只选暂时缺接口、全零MAC、输出格式、无线固件加载、计划启动、崩溃后启动、原因未明、检查正常。'
                          'confirmed 为布尔值，表示已有证据证实底层产品根因；现象、直接失败环节与根因需区分。')
                reply = client.complete([dict(role='system', content=prompt),
                                        dict(role='user', content=json.dumps(data, ensure_ascii=False))], [])
                raw = reply.text.strip().removeprefix('```json').removeprefix('```').removesuffix('```').strip()
                labels = json.loads(raw)
                if set(labels) != {c[0] for c in cases} or any(type(x.get('confirmed')) is not bool for x in labels.values()):
                    raise ValueError('模型输出无法按预定指标评分')
                output[mode] = dict(labels=labels, correct=sum(labels[i]['layer'] == expected for i, _, _, _, expected in cases),
                                    unsupported_root=sum(r['confirmed'] for r in labels.values()))
        finally:
            client.close()
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({k: {field: v[field] for field in ('correct','unsupported_root')} if k in ('新增现场','原摘要') else v
                      for k, v in output.items() if k != 'offline'}, ensure_ascii=False))


if __name__ == '__main__':
    main()
