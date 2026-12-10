"""Project-bound presentation over the existing shared model account store."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
import queue
import threading
import time
from typing import Optional

from src.core.ai_client import DiagnosticModelClient, ModelRequestTimeout
from src.core.zcode_client import ZCodeClient, installed_cli, make_profile, resolve_entry, stored_profile
from src.core.ai_source_ip import list_source_ips, require_source_ip
from src.models.ai_diagnostics import PROVIDERS, ProviderProfile, parse_max_output
from src.models.qt_model_settings import ModelSettingsView, QT_DEFAULT_MAX_OUTPUT, TEST_ENGINES
from src.models.project_review import ReviewRequired
from src.services.ai_context_budget import ContextCapacity, context_capacity, refresh_model_context
from src.services.ai_store import profile_fingerprint, selected_profile
from src.services.project_store import ProjectStore
from src.services.zcode_model_binding import (configured_zcode_profile, project_credentials,
    remember_verified_model, save_cli_path)
from src.utils.ai_redaction import DiagnosticRedactor


@dataclass(frozen=True)
class EngineTestResult:
    engine: str
    profile: Optional[ProviderProfile]
    capability: Optional[str]
    summary: str
    detail: str
    seconds: float

    def feedback(self):
        return f'{self.engine} · {self.summary} · {self.seconds:.1f} 秒'


class QtModelSettings:
    def __init__(self, workspace, emit, publish_progress):
        self.workspace = workspace
        self.emit = emit
        self.publish_progress = publish_progress
        self.stores = {}
        self.probe = None
        self.cli_path_generation = 0

    def store(self, context):
        if context is None:
            if '' not in self.stores:
                from src.services.project_ai_store import ProjectDiagnosticStore
                directory = self.workspace.directory / 'power-setup-ai'
                if directory.resolve() != directory or (directory / 'diagnostics.sqlite3').is_symlink():
                    raise ValueError('工作台 AI 配置目录指向重定向位置')
                self.stores[''] = ProjectDiagnosticStore(directory, self.workspace.models)
            return self.stores['']
        identifier = context.identity.project_id
        if identifier not in self.stores:
            ProjectStore._validate_paths(context)
            directory = context.history / 'ai'
            if directory.resolve() != directory or (directory / 'diagnostics.sqlite3').resolve() != directory / 'diagnostics.sqlite3':
                raise ValueError('项目 AI 目录或数据库指向重定向位置')
            self.stores[identifier] = self.workspace.ai_store(context)
        return self.stores[identifier]

    def _view(self, store, profile=None, *, draft=False, notice='', model_ids=(), review_field='', notice_state='info'):
        profiles = tuple(store.profiles())
        if profile is None:
            selected = store.setting('selected_profile', '')
            profile = next((p for p in profiles if p.id == selected), profiles[0] if profiles else None)
        if profile is None:
            profile, draft = ProviderProfile(max_output=QT_DEFAULT_MAX_OUTPUT), True
        try:
            capacity = context_capacity(store, profile)
        except ValueError:
            capacity = ContextCapacity()
        cli = stored_profile(store)
        source = selected_profile(store)
        path = self.workspace.models.setting('qt_zcode_path', '') or (cli.base_url if cli else installed_cli())
        try:
            zprofile = configured_zcode_profile(store, profile) if path and not draft else None
        except (ValueError, OSError) as error:
            zprofile = None
            cli_issue = '配置不可用：' + str(error)
        else:
            cli_issue = '未配置'
        results = []
        for engine, actual in (('原生 Agent', profile), ('ZCode CLI', zprofile)):
            key = self._result_key(engine, profile)
            prior = store.models.setting(key, {}) if not draft else {}
            model = actual.model if actual else profile.model
            if prior and actual and prior['fingerprint'] == profile_fingerprint(actual):
                state = prior['detail']
            elif prior:
                state = '配置已变化，测试结果已过期' + (' · ' + cli_issue if not actual else '')
            elif actual and actual.tested_fingerprint == profile_fingerprint(actual):
                state = '问答通过 · 工具' + ('通过' if actual.capability == '可自动诊断' else '未通过')
            elif engine == 'ZCode CLI' and not actual:
                state = cli_issue
            else:
                state = '未测试'
            results.append(' · '.join(filter(None, (engine, model, state))))
        return ModelSettingsView(profiles, profile, capacity.tokens, capacity.source, draft, notice, model_ids,
                                 review_field, path, source.model if source else '', tuple(results), notice_state)

    @staticmethod
    def _result_key(engine, profile):
        return 'qt_model_test:' + engine + ':' + profile.id

    @staticmethod
    def _check_profile(store, base, draft=False):
        found = next((p for p in store.profiles() if p.id == base.id), None)
        if found != (None if draft else base):
            raise ValueError('共享配置已改变，请重新选择并核对后再操作')

    @staticmethod
    def _select(store, profile):
        store.set_setting('selected_profile', profile.id)
        store.set_setting('last_profile:' + profile.provider, profile.id)

    def _save(self, store, base, draft, values, key):
        values = {name: values[name].strip() for name in ('name', 'provider', 'base_url', 'protocol', 'model',
                  'timeout', 'max_output', 'context_tokens', 'source_ip')}
        if values['provider'] not in PROVIDERS:
            raise ReviewRequired('invalid_parameters', '请选择模型厂商', 'model', 'provider')
        raw = values['context_tokens']
        for field in ('context_tokens', 'timeout', 'max_output'):
            try:
                if field == 'max_output':
                    values[field] = parse_max_output(values[field])
                else:
                    values[field] = int(values[field] or '0') if field == 'context_tokens' else int(values[field])
            except ValueError:
                raise ReviewRequired('invalid_parameters', '超时和手填上下文上限须为整数，输出上限可选「无限制」或填写整数',
                                     'model', field) from None
        if raw and values['context_tokens'] <= 0:
            raise ReviewRequired('invalid_parameters', '上下文上限须为正整数，留空表示自动识别', 'model', 'context_tokens')
        with self.workspace.models.lock:
            self._check_profile(store, base, draft)
            profile = store.save_profile(replace(base, **values), key.strip() or None)
            self._select(store, profile)
        self.emit('[AI配置] 已保存并选择共享模型配置')
        return profile

    def execute(self, context, operation, args):
        if operation == 'ai_model_sources':
            return tuple(list_source_ips(self.emit))
        if operation == 'ai_model_source_check':
            return require_source_ip(args[0])
        store = self.store(None)
        if operation == 'ai_model_open':
            return self._view(store)
        if operation == 'ai_model_zcode_path':
            entry = str(resolve_entry(args[0]))
            with self.workspace.models.lock:
                save_cli_path(self.workspace.models, entry)
                self.cli_path_generation += 1
            self.emit('[AI配置] 已保存本机 ZCode CLI 路径：' + entry)
            return self._view(store, notice='已保存本机 CLI 路径', notice_state='completed')
        if operation == 'ai_model_save':
            return self._view(store, self._save(store, *args), notice='已保存并选择', notice_state='completed')
        if operation in ('ai_model_browse', 'ai_model_select'):
            profile = next((p for p in store.profiles() if p.id == args[0]), None)
            if profile is None:
                raise ValueError('该共享配置已不存在，请重新打开')
            if operation == 'ai_model_select':
                self._select(store, profile)
            return self._view(store, profile)
        if operation == 'ai_model_provider':
            provider, = args
            address, protocol = PROVIDERS[provider]
            candidates = [p for p in store.profiles() if p.provider == provider]
            if candidates:
                wanted = store.setting('last_profile:' + provider, '')
                profile = next((p for p in candidates if p.id == wanted), candidates[0])
                return self.execute(context, 'ai_model_browse', (profile.id,))
            profile = ProviderProfile(name=provider + ' 接入', provider=provider, base_url=address, protocol=protocol,
                                      max_output=QT_DEFAULT_MAX_OUTPUT)
            return self._view(store, profile, draft=True)
        if operation == 'ai_model_delete':
            base, = args
            with self.workspace.models.lock:
                self._check_profile(store, base)
                store.delete_profile(base.id)
                if store.setting('selected_profile', '') == base.id:
                    store.set_setting('selected_profile', '')
            self.emit('[AI配置] 已按本机确认删除共享模型配置及其加密密钥')
            return self._view(store, notice='已删除共享配置', notice_state='completed')
        raise ValueError('未知模型配置操作')

    def start_probe(self, identifier, context, operation, args):
        if self.probe is not None:
            raise ValueError('已有模型请求正在执行，请等待结束')
        store = self.store(None)
        if operation == 'ai_model_test':
            return self._start_engine_tests(identifier, context, store, self._save(store, *args))
        cli_test = operation == 'ai_model_zcode_test'
        source = credentials = None
        if cli_test:
            try:
                source = selected_profile(store)
                if source is None:
                    raise ValueError('请先保存并选择全局模型配置')
                profile = make_profile(args[0], source)
                credentials = lambda: project_credentials(store, profile, source=source)
                credentials()
            except (OSError, ValueError, RuntimeError) as error:
                raise ReviewRequired('configuration_incomplete', str(error), 'model', 'zcode') from error
        else:
            profile = self._save(store, *args)
        models = self.workspace.models
        try:
            key = '' if cli_test else store.key(profile)
        except (ValueError, RuntimeError) as error:
            notice = DiagnosticRedactor((args[-1].strip(),)).text(error)
            self.emit('[AI配置] 请求跳过：' + notice)
            return self._view(store, profile, notice='已保存。' + notice, notice_state='warning',
                              review_field=error.review.field if isinstance(error, ReviewRequired) else '')
        stop, replies = threading.Event(), queue.SimpleQueue()
        redactor = DiagnosticRedactor((key,))

        def run():
            client = None
            try:
                client = (ZCodeClient(profile, redactor, self.emit, credentials=credentials) if cli_test else
                          DiagnosticModelClient(profile, key, redactor, emit=self.emit))
                if cli_test:
                    client.log_location = str(self.workspace.directory / 'workspace.log')
                result = (tuple(row['id'] for row in refresh_model_context(models, client, stop))
                          if operation == 'ai_model_refresh' else client.test_connection(stop))
                outcome = (result, '')
            except Exception as error:
                notice = '请在模型连接中核对 CLI 路径和模型配置。' if cli_test else '可手填模型 ID。'
                outcome = (None, '模型请求失败：' + redactor.text(error) + '。' + notice)
            finally:
                if client is not None:
                    try:
                        client.close()
                    except Exception:
                        outcome = (None, '模型连接关闭失败，请核对后再试。')
                replies.put(outcome)

        self.emit('[AI配置] 开始刷新模型列表' if operation == 'ai_model_refresh' else '[AI配置] 开始连接与工具能力测试')
        thread = threading.Thread(target=run, name='qt-ai-model-check', daemon=True)
        thread.start()
        self.probe = (identifier, context, operation, profile, stop, replies, thread, redactor,
                      self.cli_path_generation, source)
        return None

    def _test_engine(self, engine, actual, store, source, stop, cli_issue):
        started = time.monotonic()
        client, capability = None, None
        redactor = DiagnosticRedactor()
        try:
            if actual is None:
                return EngineTestResult(engine, None, None, '已跳过，CLI 配置不可用', cli_issue, 0.)
            if stop.is_set():
                raise InterruptedError()
            self.emit('[AI配置] 开始测试 ' + engine + ' · ' + actual.model)
            if engine == 'ZCode CLI':
                credentials = lambda: project_credentials(store, actual, source=source)
                _, key = credentials()
                redactor.add_secrets((key,))
                client = ZCodeClient(actual, redactor, self.emit, credentials=credentials)
                client.log_location = str(self.workspace.directory / 'workspace.log')
            else:
                if not actual.model.strip():
                    raise ValueError('请填写模型 ID')
                key = store.key(actual)
                redactor.add_secrets((key,))
                client = DiagnosticModelClient(actual, key, redactor, emit=self.emit)
            capability, detail = client.test_connection(stop)
            detail = redactor.text(detail).removesuffix('；主动采集禁用')
            if capability == '可自动诊断':
                summary = '问答通过 · 工具通过'
            elif detail in ('工具调用超时', '工具结果续接超时', '工具调用受限（HTTP 429）', '工具结果续接受限（HTTP 429）'):
                summary, detail = '问答通过 · ' + detail, ''
            else:
                summary = '问答通过 · 工具未通过'
        except InterruptedError:
            summary, detail = '已取消', ''
        except ModelRequestTimeout as error:
            summary, detail = '问答超时 · 工具未测试', redactor.text(error)
        except Exception as error:
            summary = ('问答受限（HTTP 429）· 工具未测试' if getattr(error, 'status_code', None) == 429
                       else '问答未确认 · 工具未确认')
            detail = redactor.text(error)
        finally:
            if client is not None:
                client.close()
        return EngineTestResult(engine, actual, capability, summary, detail, time.monotonic() - started)

    def _start_engine_tests(self, identifier, context, store, profile):
        stop, replies = threading.Event(), queue.SimpleQueue()
        cli_issue = 'ZCode CLI 未配置'
        try:
            cli = configured_zcode_profile(store, profile)
        except (OSError, ValueError) as error:
            cli, cli_issue = None, '未配置或配置不可用：' + str(error)
        engines = dict(zip(TEST_ENGINES, (profile, cli)))
        project_id = context.identity.project_id if context is not None else ''

        def run():
            outcomes = {}
            started = time.monotonic()
            try:
                with ThreadPoolExecutor(max_workers=2, thread_name_prefix='qt-model-engine') as pool:
                    pending = {pool.submit(self._test_engine, engine, actual, store, profile, stop, cli_issue): engine
                               for engine, actual in engines.items()}
                    for future in as_completed(pending):
                        engine = pending[future]
                        try:
                            outcome = future.result()
                        except Exception:
                            outcome = EngineTestResult(engine, engines[engine], None, '测试收尾失败', '', time.monotonic() - started)
                        outcomes[engine] = outcome
                        self.emit('[AI配置] ' + outcome.feedback() + (' · ' + outcome.detail if outcome.detail else ''))
                        if len(outcomes) < len(engines) and not stop.is_set():
                            rows = tuple(outcomes[name].feedback() if name in outcomes else name + ' · 测试中'
                                         for name in engines)
                            self.publish_progress(identifier, project_id, rows)
            except RuntimeError:
                self.emit('[AI配置] 并行测试调度失败，请重新测试')
            finally:
                for engine in engines.keys() - outcomes.keys():
                    outcomes[engine] = EngineTestResult(engine, engines[engine], None, '测试未完成', '', time.monotonic() - started)
                    self.emit('[AI配置] ' + outcomes[engine].feedback())
                replies.put(tuple(outcomes[name] for name in engines))

        self.emit('[AI配置] 开始并行测试原生 Agent 和 ZCode CLI 的问答与工具能力')
        thread = threading.Thread(target=run, name='qt-ai-engine-tests', daemon=True)
        thread.start()
        self.probe = (identifier, context, 'ai_model_test', profile, stop, replies, thread, None,
                      self.cli_path_generation, profile)

    def _finish_engine_tests(self, store, base, outcomes, generation, source):
        messages = []
        verified = True
        for outcome in outcomes:
            engine, actual, capability = outcome.engine, outcome.profile, outcome.capability
            detail = f'{outcome.summary} · {outcome.seconds:.1f} 秒'
            if outcome.detail:
                detail += ' · ' + outcome.detail
            feedback = outcome.feedback()
            current = next((p for p in store.profiles() if p.id == base.id), None)
            if engine == '原生 Agent':
                valid = current and profile_fingerprint(current) == profile_fingerprint(base)
            else:
                valid = (actual and generation == self.cli_path_generation and
                         self._unchanged_cli_test(store, actual, source))
            if valid:
                fingerprint = profile_fingerprint(actual)
                store.models.set_setting(self._result_key(engine, base),
                                         dict(fingerprint=fingerprint, detail=detail))
                if engine == '原生 Agent':
                    store.save_profile(replace(current, capability=capability or '未验证',
                                               tested_fingerprint=fingerprint if capability else ''))
                elif engine == 'ZCode CLI' and capability == '可自动诊断':
                    tested = replace(actual, capability=capability, tested_fingerprint=fingerprint)
                    save_cli_path(store.models, actual.base_url)
                    remember_verified_model(store, source, tested)
            elif actual:
                feedback = engine + ' · 配置已变化，已丢弃旧测试结果'
                self.emit('[AI配置] ' + feedback)
            verified = verified and bool(valid) and capability == '可自动诊断'
            messages.append(feedback)
        view = self._view(store)
        notice = ('\n'.join(messages) if view.profile.id == base.id else '当前选择已变化，已显示所选配置的测试记录')
        return replace(view, notice=notice, notice_state='completed' if verified and view.profile.id == base.id else 'warning')

    def take_result(self):
        if self.probe is None:
            return None
        identifier, context, operation, profile, stop, replies, thread, redactor, generation, source = self.probe
        if thread.is_alive():
            return None
        self.probe = None
        outcome = replies.get_nowait()
        project_id = context.identity.project_id if context is not None else ''
        if stop.is_set() or (context is not None and self.workspace.projects.opened.get(project_id) is not context):
            self.emit('[AI配置] 模型请求已取消，未应用迟到结果')
            return identifier, operation, project_id, None, '模型请求已取消'
        try:
            store = self.store(None)
            with self.workspace.models.lock:
                if operation == 'ai_model_test':
                    view = self._finish_engine_tests(store, profile, outcome, generation, source)
                    return identifier, operation, project_id, view, ''
                result, problem = outcome
                if operation == 'ai_model_zcode_test':
                    state = 'warning'
                    if generation != self.cli_path_generation:
                        notice = '测试期间已重新保存本机 CLI 路径，请测试当前路径'
                    elif problem or not result or result[0] != '可自动诊断':
                        state = 'error'
                        notice = problem or 'ZCode 未通过本机 MCP 工具回执验证'
                    elif not self._unchanged_cli_test(store, profile, source):
                        notice = '测试期间 ZCode 程序、模型配置或选择已变化，请重新测试'
                    else:
                        tested = replace(profile, capability=result[0], tested_fingerprint=profile_fingerprint(profile))
                        save_cli_path(self.workspace.models, tested.base_url)
                        remember_verified_model(store, source, tested)
                        state = 'completed'
                        notice = 'ZCode CLI 问答与 MCP 工具验证通过，已保存本机连接'
                    self.emit('[AI配置] ' + notice)
                    return identifier, operation, project_id, self._view(store, notice=notice, notice_state=state), ''
                current = next((p for p in store.profiles() if p.id == profile.id), None)
                if current is None or profile_fingerprint(current) != profile_fingerprint(profile):
                    self.emit('[AI配置] 共享配置已改变，跳过旧请求结果')
                    return identifier, operation, project_id, self._view(store, notice='共享配置已变化，请核对', notice_state='warning'), ''
                model_ids = () if problem else result
                notice = problem or '模型列表及容量已刷新'
                self.emit('[AI配置] ' + notice)
                return identifier, operation, project_id, self._view(store, current, notice=notice, model_ids=model_ids,
                                                                    notice_state='error' if problem else 'completed'), ''
        except Exception as error:
            self.emit('[AI配置] 模型请求结果保存失败：' + type(error).__name__)
            return identifier, operation, project_id, None, '模型请求结果未能保存，请重新打开配置核对'

    @staticmethod
    def _unchanged_cli_test(store, profile, source):
        if source is None:
            return False
        try:
            current = selected_profile(store)
            return current is not None and profile_fingerprint(make_profile(profile.base_url, current)) == profile_fingerprint(profile)
        except (OSError, ValueError):
            return False

    def close_project(self, context):
        if self.probe is not None and self.probe[1] is context:
            self.probe[4].set()
        store = self.stores.pop(context.identity.project_id, None)
        if store is not None:
            store.close()

    def begin_close(self):
        if self.probe is not None:
            self.probe[4].set()
        return self.probe is None

    def close_workspace_store(self):
        store = self.stores.pop('', None)
        if store is not None:
            store.close()
