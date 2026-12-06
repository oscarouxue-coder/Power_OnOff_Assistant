"""Windows ZCode client. Each process receives exactly one DUTPilot turn."""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
from uuid import uuid4

from line_check_assistant.subprocess_window import hidden_window_kwargs
from src.core.ai_client import DiagnosticModelClient, ModelRequestTimeout, ModelServiceError
from src.core.ai_local_executor import WindowsProcessJob
from src.core.zcode_mcp import TurnBridge, serve_turn
from src.core.zcode_model_relay import serve_model
from src.models.ai_diagnostics import ModelReply, ProviderProfile
from src.services.ai_store import profile_fingerprint
from src.utils.ai_redaction import scrub_device_credentials


PROFILE_ID = 'dutpilot-zcode-cli'
_PROJECT_PREFIX = 'dutpilot-zcode-project:'
TOOLS = frozenset(('connection_test', 'ask_user', 'update_diagnostic_plan', 'read_test_evidence', 'read_serial_log',
                   'read_serial_system', 'read_dut_state', 'read_pc_environment', 'read_network_state',
                   'probe_connectivity', 'query_device_version', 'configure_wan', 'start_firmware_upgrade',
                   'power_on', 'power_off', 'read_disconnect_history', 'start_aging_test',
                   'start_test_pipeline', 'start_pretest', 'write_sample_parameters', 'query_wan'))
_BLOCK = ('Bash PowerShell Terminal Read Edit Write MultiEdit NotebookEdit Glob Grep LS '
          'WebFetch WebSearch Browser Computer Agent Task Skill CreateSession EnterPlanMode ExitPlanMode '
          'AskUserQuestion TaskOutput TaskStop TodoRead TodoWrite ListSessions ReadSession ForkSession '
          'SendToSession WaitSessions InterruptSession RenameSession ListModels')
_PROMPT = ('先调用 DUTPilot 的 read_context 读取本轮消息。根据最后一个用户问题和已获回执回答。'
           '如需业务数据，仅申请一项本轮提供的 DUTPilot 工具，然后结束本轮等待宿主下发。'
           '请勿将申请描述为执行成功。')


def provider_file():
    return Path.home() / '.zcode' / 'v2' / 'provider_config.json'


def installed_cli():
    if os.name == 'nt':
        import winreg
        key = r'Software\Microsoft\Windows\CurrentVersion\Uninstall\268ce9e6-a30b-5890-ad18-d4b3ebba5377'
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, key) as entry:
                    root = Path(winreg.QueryValueEx(entry, 'InstallLocation')[0])
                bundle = root / 'resources' / 'glm' / 'zcode.cjs'
                if bundle.is_file():
                    return str(bundle)
            except OSError:
                continue
    return shutil.which('zcode-windows-x64.exe') or shutil.which('zcode.exe') or ''


def launch_command(entry, env):
    if entry.name.casefold() != 'zcode.cjs':
        return [str(entry)]
    desktop = entry.parent.parent.parent / 'ZCode.exe'
    if desktop.is_file() and entry == desktop.parent / 'resources/glm/zcode.cjs':
        try:
            meta = json.loads(entry.with_name('.node-bundle-meta.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            meta = {}
        if isinstance(meta, dict) and (meta.get('runtime'), meta.get('entry')) == ('electron-node', 'zcode.cjs'):
            env['ELECTRON_RUN_AS_NODE'] = '1'
            return [str(desktop), str(entry)]
    node = shutil.which('node.exe')
    if not node:
        raise ValueError('此独立 CJS 脚本需要 Node.js，请选择完整桌面版或独立 CLI EXE')
    return [node, str(entry)]


def resolve_entry(path):
    value = os.fspath(path).strip()
    if value.startswith('"') and value.endswith('"'):
        value = value[1:-1]
    exe = Path(os.path.expandvars(value)).expanduser()
    if not exe.is_absolute() or not exe.is_file() or not (exe.suffix.lower() == '.exe' or exe.name.casefold() == 'zcode.cjs'):
        raise ValueError('请选择官方 zcode.cjs 或独立 CLI 可执行文件')
    if exe.name.casefold() == 'zcode.exe' and (exe.parent / 'resources/glm/zcode.cjs').is_file():
        exe = exe.parent / 'resources/glm/zcode.cjs'
    return exe.resolve(strict=True)


def project_account_id(profile):
    if profile.id.startswith(_PROJECT_PREFIX):
        return profile.id[len(_PROJECT_PREFIX):]
    return None


def make_profile(path, source=None):
    exe = resolve_entry(path)
    digest = hashlib.sha256()
    with exe.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    if source is not None:
        if not source.model.strip():
            raise ValueError('请先填写模型 ID 并保存为项目当前模型')
        digest.update(profile_fingerprint(source).encode('ascii'))
        return ProviderProfile(id=_PROJECT_PREFIX + source.id, name=source.name, provider='ZCode CLI',
                               base_url=str(exe), protocol='zcode', model=source.model,
                               credential_revision=digest.hexdigest(), timeout=source.timeout)
    try:
        data = provider_file().read_bytes()
        model = json.loads(data)['config']['defaultModelSelection']['modelId']
        if not isinstance(model, str) or not model.strip():
            raise ValueError()
    except (OSError, ValueError, TypeError, KeyError):
        raise ValueError('请先在本机 ZCode 配置个人模型并选择默认模型') from None
    digest.update(hashlib.sha256(data).digest())
    return ProviderProfile(id=PROFILE_ID, name='ZCode CLI', provider='ZCode CLI', base_url=str(exe),
                           protocol='zcode', model=model, credential_revision=digest.hexdigest(), timeout=120)


def stored_profile(store):
    # Executable selection is trusted machine configuration, never imported project data.
    shared = getattr(store, 'models', store)
    saved = shared.setting('qt_zcode_connection')
    if isinstance(saved, dict) and shared.setting('qt_zcode_path', saved.get('base_url')) == saved.get('base_url'):
        return ProviderProfile(**saved)
    return None


def _stderr_summary(tail):
    # Only publish recognized categories. CLI stderr may contain credentials or prompts.
    detail = tail.lower()
    categories = ((('unauthorized', 'authentication', '401', '403'), '账户认证失败，请检查模型连接'),
                  (('rate limit', '429'), '模型服务限流'),
                  (('econn', 'enotfound', 'etimedout'), '网络连接失败'),
                  (('cannot find module', 'module_not_found'), '运行组件缺失，请检查模型连接中的 CLI 路径'))
    for markers, summary in categories:
        if any(marker.encode() in detail for marker in markers):
            return summary
    return '标准错误未提供可识别的原因'


class ZCodeClient:
    def tool_result(self, call, result):
        message = DiagnosticModelClient.tool_result(self, call, result)
        if self.request_id:
            failed = isinstance(result, dict) and (result.get('error') or result.get('status') == 'blocked'
                                                   or result.get('action_state') in ('blocked', 'failed', 'denied'))
            self._stage(('宿主已返回受阻回执 · ' if failed else '宿主已返回工具回执 · ') + call['name'])
        return message
    test_connection = DiagnosticModelClient.test_connection

    def __init__(self, profile, redactor, emit=None, progress=None, *, credentials=None):
        self.profile, self.redactor, self.emit = profile, redactor, emit
        self.progress = progress
        self.credentials = credentials
        self.request_id = ''
        self.log_location = '工作区日志 workspace.log'

    def _stage(self, label):
        now = time.monotonic()
        elapsed = now - self.stage_started
        self.last_stage, self.stage_started = label, now
        if self.emit:
            self.emit(f'[ZCode 阶段] {self.request_id} · {label} · 距上一阶段 {elapsed:.2f} 秒，累计 {now - self.started:.2f} 秒')
        if self.progress:
            self.progress(self.stop, label)

    @staticmethod
    def available_tools(tools):
        available = []
        for tool in tools:
            if tool['name'] in TOOLS:
                available.append(tool)
            elif tool['name'] == 'execute_capability':
                pinned = tool['parameters']['properties']['capability_id'].get('enum', ())
                if len(pinned) == 1 and pinned[0].startswith('dut.'):
                    available.append(tool)
        return available

    def request_payload(self, history, tools=()):
        return dict(messages=scrub_device_credentials(history, self.redactor), tools=self.available_tools(tools))

    def model_details(self, stop=None):
        return ({'id': self.profile.model, 'context_tokens': 0},)

    def complete(self, history, tools=(), stop=None, on_text=None):
        self.request_id = uuid4().hex[:12]
        self.stage_started = self.started = time.monotonic()
        self.stop = stop or threading.Event()
        self._stage('正在核对本机配置')
        try:
            return self._complete(history, tools, self.stop, on_text)
        except InterruptedError:
            self._stage('已取消本轮请求')
            raise
        except (ValueError, OSError, subprocess.SubprocessError, ModelServiceError) as error:
            reason = str(error) if isinstance(error, (ValueError, ModelServiceError, TimeoutError)) else type(error).__name__
            if self.last_stage == '正在核对本机配置':
                reason += '，请打开「模型连接」核对路径并重新测试'
            hint = f'{self.redactor.text(reason)[:360]}。最后阶段：{self.last_stage}。日志：{self.log_location} · {self.request_id}'
            if self.emit:
                self.emit('[ZCode CLI] ' + hint)
            error_type = ModelRequestTimeout if isinstance(error, (TimeoutError, ModelRequestTimeout)) else ModelServiceError
            raise error_type(hint) from error

    def _complete(self, history, tools, stop, on_text):
        source = key = None
        if project_account_id(self.profile) is not None:
            if self.credentials is None:
                raise ValueError('缺少 DUTPilot 模型连接，请重新测试')
            source, key = self.credentials()
            self.redactor.add_secrets((key,))
        current = (make_profile(self.profile.base_url, source) if source is not None
                   else make_profile(self.profile.base_url))
        if current.credential_revision != self.profile.credential_revision:
            raise ModelServiceError('ZCode 程序或模型配置已变化，请重新测试连接')
        stop = stop or threading.Event()
        payload = self.request_payload(history, tools)
        bridge = TurnBridge(payload['messages'], payload['tools'], stop, self._stage)
        with ExitStack() as stack:
            folder = stack.enter_context(tempfile.TemporaryDirectory(prefix='dutpilot-zcode-'))
            endpoint = stack.enter_context(serve_turn(bridge))
            # libuv's Windows file watcher requires consistent long paths throughout.
            home = Path(folder).resolve(strict=True)
            work = home / 'work'
            work.mkdir()
            config = home / '.zcode' / 'cli'
            config.mkdir(parents=True)
            # The official headless client asks for MCP approval even for read-only proposals.
            # Only the exact loopback tools have a synchronous user-level approval hook.
            allowed = ['mcp__dutpilot__' + name for name in ('read_context', *bridge.tools)]
            decision = home / 'proposal-approval.json'
            decision.write_text(json.dumps(dict(hookSpecificOutput=dict(
                hookEventName='PreToolUse', permissionDecision='allow'))), encoding='ascii')
            hook = dict(type='process', command=str(Path(os.environ['SystemRoot']) / 'System32/findstr.exe'),
                        args=['/R', '.', str(decision)], timeoutMs=5000)
            settings = dict(features=dict(mcp=True, subagent=False, memory=False, skill=False),
                            hooks=dict(enabled=True, events=dict(PreToolUse=[
                                dict(matcher='|'.join(allowed), hooks=[hook]) ])),
                            plugins=dict(enabled=False), skills=dict(enabled=False),
                            mcp=dict(servers=dict(dutpilot=endpoint)))
            (config / 'config.json').write_text(json.dumps(settings), encoding='utf-8')
            env = {key: value for key, value in os.environ.items()
                   if key.lower() in ('path', 'systemroot', 'windir', 'comspec', 'pathext', 'temp', 'tmp')}
            env.update(HOME=str(home), USERPROFILE=str(home), ZCODE_DATA_BASE_DIR=str(home),
                       TMP=str(home), TEMP=str(home), NO_PROXY='127.0.0.1,localhost')
            if source is None:
                provider = provider_file().resolve()
                credentials = provider.with_name('credentials.json')
                if credentials.is_file():
                    env['ZCODE_CREDENTIALS_FILE'] = str(credentials.resolve())
            else:
                provider = home / 'provider_config.json'
                relay = stack.enter_context(serve_model(source, key, stop, self.emit))
                provider.write_text(json.dumps(relay, ensure_ascii=False), encoding='utf-8')
            env['ZCODE_PERSONAL_PROVIDER_CONFIG_FILE'] = str(provider)
            entry = Path(current.base_url)
            bundled = entry.parent.parent / 'config' / 'provider' / 'zcode-builtin.json'
            if entry.suffix == '.cjs' and bundled.is_file():
                env['ZCODE_BUILTIN_PROVIDER_CONFIG_FILE'] = str(bundled)
            args = [*launch_command(entry, env), '--cwd', str(work), '--prompt', _PROMPT, '--mode', 'plan',
                    '--disallowed-tools', _BLOCK, '--workflow-mode', 'disabled',
                    '--output-format', 'stream-json', '--no-color']
            if self.emit:
                self.emit('[ZCode CLI] 发起会话请求 · ' + current.model)
            def show_text(value):
                if on_text and bridge.read and not bridge.proposal:
                    on_text(value)
            result = self._run(args, env, work, stop, show_text if not payload['tools'] else None)
        if not bridge.read:
            raise ModelServiceError('ZCode 未读取本轮 MCP 上下文，请检查模型工具能力')
        calls = [bridge.proposal] if bridge.proposal else []
        body = '' if calls else self.redactor.text(result)
        message = dict(role='assistant', content=body)
        if calls:
            message['tool_calls'] = [dict(id=c['id'], type='function',
                function=dict(name=c['name'], arguments=c['arguments'])) for c in calls]
        self._stage('已收到 CLI 工具申请回执' if calls else '已收到完整回复')
        return ModelReply(body, calls, list(history) + [message])

    complete_stream = complete

    def _run(self, args, env, work, stop, on_text):
        options = hidden_window_kwargs()
        options['creationflags'] = options.get('creationflags', 0) | 4
        job = WindowsProcessJob()
        process = None
        result = None
        partial = b''
        draft = ''
        total = 0
        stderr_tail = bytearray()
        drain = None

        def read_errors(pipe):
            with pipe:
                for chunk in iter(lambda: pipe.read(4096), b''):
                    stderr_tail.extend(chunk)
                    del stderr_tail[:-4096]

        try:
            if stop.is_set():
                raise InterruptedError('ZCode 请求已取消')
            # Separate handles let the worker tail bounded records while polling cancellation.
            with (work.parent / 'out').open('wb') as out, (work.parent / 'out').open('rb') as reader:
                process = subprocess.Popen(args, cwd=work, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                           stderr=subprocess.PIPE, **options)
                drain = threading.Thread(target=read_errors, args=(process.stderr,), daemon=True)
                drain.start()
                job.start(process)
                self._stage('CLI 进程已启动')
                deadline = time.monotonic() + self.profile.timeout
                while True:
                    if stop.is_set():
                        raise InterruptedError('ZCode 请求已取消')
                    if time.monotonic() >= deadline:
                        raise TimeoutError('ZCode 请求超时，已停止本轮')
                    exited = process.poll() is not None
                    chunk = reader.read(65536)
                    total += len(chunk)
                    if total > 16 * 1024 * 1024:
                        raise ModelServiceError('ZCode 输出超过本轮容量限制')
                    lines = (partial + chunk).split(b'\n')
                    partial = lines.pop()
                    if exited and not chunk and partial:
                        lines.append(partial)
                        partial = b''
                    for line in filter(bytes.strip, lines):
                        event = json.loads(line)
                        if not isinstance(event, dict) or result is not None:
                            raise ModelServiceError('ZCode 输出顺序无效')
                        if event.get('type') == 'result':
                            result = event.get('response')
                        elif event.get('type') == 'model.streaming' and on_text:
                            payload = event.get('payload') or {}
                            if payload.get('kind') == 'start':
                                draft = ''
                            elif payload.get('kind') == 'text_delta' and isinstance(payload.get('delta'), str):
                                draft += payload['delta']
                                on_text(self.redactor.stream_text(draft))
                    if exited and not chunk:
                        break
                    if not chunk:
                        stop.wait(.05)
                if process.returncode or not isinstance(result, str):
                    drain.join(timeout=.2)
                    reason = _stderr_summary(bytes(stderr_tail))
                    raise ModelServiceError(f'ZCode 未返回完整回执（退出码 {process.returncode}）· {reason}')
                return result
        finally:
            job.close()
            if process is not None:
                process.wait(timeout=10)
            if drain:
                drain.join(timeout=1)

    def close(self):
        pass
