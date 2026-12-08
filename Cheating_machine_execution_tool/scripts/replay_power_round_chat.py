"""Replay the isolated cycle fixture through the workstation model. Live calls require --model."""
import argparse
from contextlib import ExitStack, closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model', help='Exact currently configured native model; defaults to offline decisions')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--resume-fixture', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    sys.path[:0] = [str(ROOT / 'tests'), str(ROOT)]
    from test_power_round_chat import PowerRoundChatTests
    from src.models.ai_diagnostics import ModelReply, ProviderProfile
    from src.services.qt_workspace_adapter import QtWorkspaceAdapter
    from src.services.workspace_service import workspace_data_dir
    from qt_execution_fakes import install_native_fixture_locks
    from src.core.ai_credentials import WindowsCredentialCipher

    case = PowerRoundChatTests()
    report = dict(model=args.model or '离线可控模型', turns=[], status='incomplete')
    try:
        with TemporaryDirectory(prefix='power-round-replay-') as temporary, ExitStack() as stack:
            case.root = (args.resume_fixture or Path(temporary)).resolve()
            case.source = ROOT
            install_native_fixture_locks(case)
            stack.callback(case.doCleanups)
            case.adapter = QtWorkspaceAdapter(ROOT, directory=case.root / 'workspace')
            stack.callback(case.close)
            case.results = {}
            case.wait(0, 'ready')
            if args.resume_fixture:
                case.command('open', case.root / 'cycle')
            elif args.model:
                database = workspace_data_dir() / 'models/diagnostics.sqlite3'
                with closing(sqlite3.connect(database.as_uri()+'?mode=ro', uri=True)) as db:
                    profiles = [(ProviderProfile(**json.loads(payload)), binding, blob) for payload, binding, blob in
                                db.execute("SELECT payload,binding,credential FROM profiles WHERE json_extract(payload,'$.model')=?",
                                           (args.model,))]
                if len(profiles) != 1:
                    raise ValueError('当前源码工作台未配置唯一的指定模型')
                profile, binding, blob = profiles[0]
                if not blob:
                    raise ValueError('此连接缺少凭据')
                profile = case.adapter._service.models.save_profile(profile, WindowsCredentialCipher().decrypt(blob, binding))
                case.command('ai_model_select', '', profile.id)
            else:
                case.model()
            if args.resume_fixture:
                project, = case.adapter._service.projects.opened
                sid = case.command('workspace_chat_new', project, 'native').root
                execution = case.adapter._execution(case.adapter._context(project))
            else:
                project, sid, execution = case.sample()
            manager = case.adapter._workspace_chat
            original = manager._apply
            decisions, receipts = [], []
            execute = execution.capabilities.execute
            def record(capability, arguments, authority):
                if capability != 'power.rounds.read':
                    raise AssertionError('查询样本遇到未预期的接口')
                result = execute(capability, arguments, authority)
                receipts.append(dict(capability=capability, arguments=arguments, result=result))
                return result
            stack.enter_context(patch.object(execution.capabilities, 'execute', side_effect=record))
            def observe(row, turn, decision):
                decisions.append(dict(action=decision.action or 'text', fields=decision.fields, skill=decision.skill))
                if decision.action not in ('', 'power_rounds', 'round_method', 'use_skill', 'clarify', 'project_request'):
                    raise ValueError('样本回放只接受查询或方法草稿')
                if decision.action == 'project_request' and not decision.fields:
                    raise ValueError('模型选择普通项目转交；本次回放尚无开关机查询参数')
                if decision.action == 'use_skill' and decision.skill != 'power-round-review':
                    raise ValueError('所选方法与开关机样本不匹配')
                return original(row, turn, decision)
            stack.enter_context(patch.object(manager, '_apply', side_effect=observe))
            stack.enter_context(patch.object(execution.capabilities.jobs, 'start', side_effect=AssertionError('意外启动')))
            stack.enter_context(patch.object(execution, 'prepare', side_effect=AssertionError('意外控制预览')))
            cases = [
                ('DUT03 为什么离线？', ModelReply('一般要区分供电、启动和网络检测阶段。', [], [])),
                ('我是说刚才挂测那一轮。', case.action('power_rounds')),
                ('前面三轮也这样吗？', case.action('power_rounds', fields=dict(previous_rounds=True, count=3))),
                ('把这套排查方法记下来。', case.action('round_method', fields=dict(operation='draft'))),
                ('确认入库', None),
                ('换一台，查 DUT07 这轮发生了什么。', case.action('power_rounds')),
                ('换个问法，DUT07 在这次开关机中哪里出了问题？', case.action('use_skill', skill='power-round-review'))]
            for index, (question, reply) in enumerate(cases):
                if args.resume_fixture and index < 6:
                    continue
                if index == 6 and not args.resume_fixture:
                    case.close()
                    child_report = case.root / 'restart.json'
                    command = [sys.executable, '-B', '-X', 'utf8', __file__, '--resume-fixture',
                               str(case.root), '--output', str(child_report)]
                    if args.model:
                        command.extend(['--model', args.model])
                    subprocess.run(command, timeout=240, check=True)
                    report['turns'].extend(json.loads(child_report.read_text(encoding='utf-8'))['turns'])
                    report['restart'] = '新 Python 进程重新打开已保存的样本项目'
                    break
                decisions.clear()
                receipts.clear()
                with ExitStack() as turn:
                    if not args.model:
                        turn.enter_context(patch('src.core.ai_client.DiagnosticModelClient.complete', return_value=reply))
                    case.command('workspace_chat_send', sid, question)
                    deadline = monotonic()+190
                    while manager.pending and monotonic()<deadline:
                        case.command('workspace_chat_poll')
                        sleep(.05)
                    if manager.pending:
                        raise TimeoutError('模型回复超时')
                last = manager._recent_messages(sid)[-1]
                evidence = manager._row(sid).get('round_evidence') or {}
                report['turns'].append(dict(question=question, decision=list(decisions), tool_receipts=list(receipts),
                    answer=last['text'], state=last.get('operation_state') or last['kind'],
                    evidence={k:evidence[k] for k in ('job', 'channel', 'batch', 'refs', 'method') if k in evidence}
                             if evidence.get('request') == last.get('workspace_request_id') and last['kind'] != 'error' else {}))
                if last['kind'] == 'error' and index != 0:
                    break
            turns = report['turns']
            passed = (len(turns) == 7 and turns[1]['evidence'].get('job') == 'gui-original'
                      and '第4轮 执行中' in turns[1]['answer'] and '第4轮' not in turns[2]['answer']
                      and all(marker in turns[2]['answer'] for marker in ('第1轮 成功', '第2轮 成功 · 有重试', '第3轮 失败'))
                      and '已保存' in turns[4]['answer'] and all(t['evidence'].get('job') == 'other-device' for t in turns[5:])
                      and turns[-1]['evidence'].get('channel') == 7 and turns[-1]['evidence'].get('method')
                      and '未配置调试串口' in turns[-1]['answer'])
            report['status'] = 'passed' if passed else 'incomplete'
            if args.resume_fixture and turns and turns[-1]['evidence'].get('channel') == 7 and turns[-1]['evidence'].get('method'):
                report['status'] = 'passed'
    except (OSError, RuntimeError, ValueError, sqlite3.Error, AssertionError, subprocess.SubprocessError) as error:
        report['error'] = str(error)[:500]
    finally:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    print(report['status'], len(report['turns']), args.output)
    return 0 if report['status']=='passed' else 1


if __name__ == '__main__':
    sys.exit(main())
