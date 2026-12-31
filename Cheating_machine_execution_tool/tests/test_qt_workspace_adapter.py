"""Real project store round trips in temporary directories; no GUI or hardware."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from src.models.project import FORMAT_VERSION
from src.models.workbench_presentation import LogView, matches_project_filter
from src.services.qt_host_inventory import HostInventoryReading
from src.services.qt_workspace_adapter import QtWorkspaceAdapter


SOURCE = Path(__file__).resolve().parents[1]


class QtWorkspaceAdapterTests(unittest.TestCase):
    def setUp(self):
        from qt_execution_fakes import block_live_model_transport, install_native_fixture_locks
        block_live_model_transport(self)
        install_native_fixture_locks(self)
        inventory = patch('src.services.line_check_resources.adapters_ipv4', return_value=[])
        inventory.start()
        self.addCleanup(inventory.stop)
        self.temporary = tempfile.TemporaryDirectory(prefix='qt-project-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.adapter = QtWorkspaceAdapter(SOURCE, directory=self.root / 'workspace')
        self.results = {}
        self.logs = []
        self.projects = ()
        self.addCleanup(self.close_adapter)
        self.wait_for(lambda: any(r.operation == 'ready' for r in self.results.values()))

    def drain(self):
        self.projects, logs, results = self.adapter.take_updates()
        self.logs.extend(logs)
        for result in results:
            self.results[result.identifier, result.operation] = result

    def wait_for(self, predicate):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            self.drain()
            if predicate():
                return
            time.sleep(.01)
        self.fail('project worker did not return the expected result')

    def command(self, operation, *args, expected_error=False):
        identifier = self.adapter.submit(operation, *args)
        self.wait_for(lambda: (identifier, operation) in self.results)
        result = self.results[identifier, operation]
        self.assertEqual(bool(result.error), expected_error, result)
        return result

    def open_pretest(self, project_id):
        from dataclasses import asdict
        from line_check_assistant.test_item_config_store import TelnetSettings
        draft = self.command('configuration_open', project_id).payload
        return dict(token=draft.token, revision=draft.revision, telnet=asdict(TelnetSettings()),
                    order=dict(items=[dict(command='echo fixture', expected_segments=[])]))

    def close_adapter(self):
        if not self.adapter.closed.is_set():
            self.adapter.begin_close({p.project_id: 'discard' for p in self.projects})
            self.assertTrue(self.adapter.wait_closed(5))

    def restart_workspace(self, selected=''):
        self.adapter.begin_close(selected_project=selected)
        self.assertTrue(self.adapter.wait_closed(5))
        self.results.clear()
        self.adapter = QtWorkspaceAdapter(SOURCE, directory=self.root / 'workspace')
        self.wait_for(lambda: (0, 'ready') in self.results)
        return self.results[0, 'ready'].project_id

    def test_layout_migration_requires_closed_project_then_reopens_same_identity(self):
        from test_project_layout_migration import make_legacy_project
        manifest = make_legacy_project(self.root / '待整理')
        project = self.command('open', manifest).project_id
        blocked = self.command('migrate_project_layout', manifest, expected_error=True)
        self.assertIn('关闭该项目', blocked.error)
        self.assertEqual(self.projects[0].project_id, project)
        self.command('close', project)
        result = self.command('migrate_project_layout', manifest)
        self.assertIn('已整理', result.payload)
        self.assertFalse(self.projects)
        self.assertEqual(self.command('open', manifest).project_id, project)
        self.assertTrue((manifest.parent / 'data/draft').is_dir())
        self.assertFalse((manifest.parent / 'draft').exists())

    def recycle_project(self, project_id, *, expected_error=False, revision=None):
        project = next(project for project in self.projects if project.project_id == project_id)
        return self.command('delete_project', project_id, project.directory, project.name,
                            project.saved_revision if revision is None else revision, expected_error=expected_error)

    def test_recycle_moves_exact_directory_with_continuous_lock_and_clears_saved_session(self):
        from src.core.host_resource_lock import HostResourceLock
        from src.services.project_store import ProjectStore
        from test_project_layout_migration import make_legacy_project

        other = self.root / '另一个同名项目'
        other_id = self.command('create', other, '同名项目').project_id
        workspace = self.adapter._service
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                root = self.root / ('旧项目' if legacy else '新项目')
                project = (self.command('open', make_legacy_project(root)) if legacy else
                           self.command('create', root, '同名项目')).project_id
                context = workspace.projects.opened[project]
                file = context.config_dir / 'config.ini'
                original = file.read_bytes() + b'\n; unsaved project draft\n'
                file.write_bytes(original)
                manual = root / '交接记录.txt'
                manual.write_text('项目文件', encoding='utf-8')
                workspace.write_session(workspace.session_snapshot(project))
                destination = self.root / ('回收旧项目' if legacy else '回收新项目')
                namespace = workspace.projects.leases[project].namespace

                def move(folder):
                    self.assertNotIn(project, workspace.projects.opened)
                    self.assertEqual(folder, root)
                    child = subprocess.run([sys.executable, '-c', '''
import sys
from src.core.host_resource_lock import HostResourceBusy, HostResourceLock
try:
    with HostResourceLock([sys.argv[1]], namespace=sys.argv[2], reentrant=False):
        raise SystemExit(2)
except HostResourceBusy as error:
    raise SystemExit(0 if error.external_key == sys.argv[1] else 3)
''', 'project:' + project, namespace], cwd=SOURCE, capture_output=True, timeout=5)
                    self.assertEqual(child.returncode, 0, child.stderr)
                    folder.rename(destination)

                with patch('src.services.qt_workspace_adapter.move_to_recycle_bin', side_effect=move) as recycle:
                    result = self.recycle_project(project)
                recycle.assert_called_once_with(root)
                self.assertEqual(result.payload, ((('同名项目', str(other)),), ''))
                self.assertEqual([p.project_id for p in self.projects], [other_id])
                self.assertEqual(workspace.read_session(), ([dict(project_id=other_id, path=str(other))], ''))
                self.assertEqual((destination / file.relative_to(root)).read_bytes(), original)
                self.assertEqual((destination / manual.name).read_text(encoding='utf-8'), '项目文件')
                with HostResourceLock(['project:' + project], reentrant=False):
                    self.assertFalse(root.exists())
                destination.rename(root)
                reopened = ProjectStore(SOURCE).read_saved_context(root, expected_project_id=project)
                self.assertEqual(reopened.identity.project_id, project)

    def test_recycle_blocks_changed_nested_busy_and_unverified_projects_before_close(self):
        workspace = self.adapter._service
        root = self.root / '待核实'
        project_id = self.command('create', root, '待核实').project_id
        with patch('src.services.qt_workspace_adapter.move_to_recycle_bin') as recycle:
            changed = self.recycle_project(project_id, expected_error=True, revision='stale')
            self.assertIn('已变化', changed.error)
            nested = self.command('create', root / 'nested', '独立项目').project_id
            self.command('close', nested)
            blocked = self.recycle_project(project_id, expected_error=True)
            self.assertIn('目录内还有独立项目', blocked.error)
            (root / 'nested').rename(self.root / 'safe')
            with patch.object(workspace.status, 'snapshot', wraps=workspace.status.snapshot) as snapshots:
                from src.models.project_status import ProjectStatus
                snapshots.return_value = ProjectStatus('running', active_task_count=1)
                self.assertIn('仍有任务', self.recycle_project(project_id, expected_error=True).error)
                snapshots.return_value = ProjectStatus('unknown', unknown_task_count=1)
                self.assertIn('待核实', self.recycle_project(project_id, expected_error=True).error)
            self.command('configuration_open', project_id)
            self.assertIn('配置编辑器', self.recycle_project(project_id, expected_error=True).error)
            recycle.assert_not_called()
        self.assertEqual([p.project_id for p in self.projects], [project_id])
        self.assertTrue((root / 'project.linecheck.json').is_file())

    def test_recycle_failure_keeps_directory_recent_and_unsaved_draft(self):
        root = self.root / '回收失败'
        project_id = self.command('create', root, '回收失败').project_id
        workspace = self.adapter._service
        workspace.write_session(workspace.session_snapshot(project_id))
        config = workspace.projects.opened[project_id].config_dir / 'config.ini'
        draft = config.read_bytes() + b'\n; unsaved project draft\n'
        config.write_bytes(draft)
        with patch('src.services.qt_workspace_adapter.move_to_recycle_bin', side_effect=OSError('fixture')):
            failure = self.recycle_project(project_id, expected_error=True)
        self.assertIn('项目已关闭', failure.error)
        self.assertFalse(self.projects)
        self.assertEqual([item['path'] for item in workspace.recent], [str(root)])
        self.assertEqual(workspace.read_session()[1], project_id)
        self.assertEqual(config.read_bytes(), draft)
        self.assertEqual(self.command('open', root).project_id, project_id)

    def test_recycle_waits_for_idle_service_shutdown_before_moving_files(self):
        from src.services.ai_case_store import open_shared_cases

        root = self.root / '等待项目关闭'
        project_id = self.command('create', root, '等待项目关闭').project_id
        with patch('src.services.ai_case_store.open_shared_cases',
                   side_effect=lambda emit: open_shared_cases(emit, root=self.root / 'case-fixture')):
            self.command('ai_chat_open', project_id)
        chat = self.adapter._ai_chats[project_id]
        project = self.projects[0]
        release = threading.Event()
        original_close = chat.begin_close
        destination = self.root / '回收站项目'
        with patch.object(chat, 'begin_close', side_effect=lambda: release.is_set() and original_close()), \
                patch('src.services.qt_workspace_adapter.move_to_recycle_bin', side_effect=lambda path: path.rename(destination)) as recycle:
            request = self.adapter.submit('delete_project', project_id, project.directory, project.name, project.saved_revision)
            try:
                self.wait_for(lambda: project_id in self.adapter._recycle_receipts)
                self.assertNotIn((request, 'delete_project'), self.results)
                self.assertIn('收尾', self.command('save', project_id, expected_error=True).error)
                self.assertTrue(root.is_dir())
                recycle.assert_not_called()
            finally:
                release.set()
            self.wait_for(lambda: (request, 'delete_project') in self.results)
            self.assertFalse(self.results[request, 'delete_project'].error)
            recycle.assert_called_once_with(root)
        self.assertEqual(self.projects, ())

    def test_independent_load_is_read_only_and_protected(self):
        from line_check_assistant.config_store import ChannelConfigStore, ChannelConfig
        from line_check_assistant.sample_upgrade_settings_store import SampleUpgradeSettingsStore, SampleUpgradeSettings
        from src.services.project_store import ProjectStore
        from src.services.independent_tools import ToolPreferences
        store = ProjectStore(SOURCE)
        context = store.create(self.root / 'source', '同名项目')
        self.addCleanup(store.close, context)
        ChannelConfigStore(context.config_dir / 'network_card_ip.ini').save(
            [ChannelConfig('channel_7', vlan_name='vlan107', serial_port='COM107')], 'COM100')
        config = SampleUpgradeSettingsStore(context.config_dir / 'sample_upgrade_settings.ini')
        config.save(SampleUpgradeSettings(username='saved', password='test-import-credential'))
        store.save(context)
        config.save(SampleUpgradeSettings(username='draft', password='test-draft-credential'))
        def contents():
            return {f: f.read_bytes() for f in context.root.rglob('*') if f.is_file()}
        original = contents()
        key = 'independent-upgrade'
        previous = self.command('tool_read', key).payload
        previous.update(rows=[dict(number=2, adapter_alias='vlan102')], settings=dict(username='before'))
        self.command('tool_apply', key, previous, True)
        data = self.command('tool_import', key, context.root / 'project.linecheck.json', context.identity.project_id).payload
        self.assertEqual(data['import_source'], f'同名项目 · 版本 {context.identity.revision}')
        self.assertEqual(data['settings']['username'], 'saved')
        self.assertEqual(data['settings']['password'], 'test-import-credential')
        self.assertEqual(data['rows'][0]['power_channel'], '7')
        self.command('tool_apply', key, data, False)
        self.assertEqual(self.command('tool_read', key).payload, previous)
        self.command('tool_import', key, context.root, 'different', expected_error=True)
        self.assertEqual(self.command('tool_read', key).payload, previous)
        data['remember'] = True
        self.command('tool_apply', key, data, True)
        preferences = ToolPreferences(self.root / 'workspace', 'upgrade')
        self.assertNotIn('import_source', preferences.read())
        self.assertNotIn(b'test-import-credential', preferences.path.read_bytes())
        self.assertEqual(self.command('tool_read', key).payload['settings']['password'], 'test-import-credential')
        data['remember'] = False
        self.command('tool_apply', key, data, True)
        self.assertNotIn('password', self.command('tool_read', key).payload['settings'])
        self.assertEqual(contents(), original)
        self.assertFalse(self.projects)
        self.assertFalse(self.adapter._service.recent)

    def test_independent_power_conflict_and_dispatch(self):
        from src.services.qt_single_power import SinglePowerTarget, CAPABILITY
        from src.services.workspace_resources import power_registration_owner
        from line_check_assistant.network_ops import CommandResult
        key = 'independent-power'
        data = self.command('tool_read', key).payload
        data['rows'] = [dict(number=4, power_com='COM901', power_channel='3')]
        self.command('tool_apply', key, data, False)
        def prepare(*, expected_error=False):
            choice = self.command('single_power_options', key).payload
            target = SinglePowerTarget(choice.configured_port, 'down', choice.binding)
            return self.command('prepare_execution', key, CAPABILITY, target, expected_error=expected_error)
        resources = self.adapter._service.resources
        physical = 'power-channel:com901:3'
        held = power_registration_owner('peer', physical)
        pending = prepare().payload.token
        resources.acquire(held, 'peer', '占用项目', (physical,))
        with patch('src.services.qt_single_power.set_mapped_channels_power',
                   return_value=CommandResult(True, '模拟成功')) as device:
            try:
                self.command('confirm_execution', key, pending, expected_error=True)
                self.assertIn('占用项目', prepare(expected_error=True).error)
                device.assert_not_called()
            finally:
                resources.release(held)
            self.command('confirm_execution', key, prepare().payload.token)
            execution = self.adapter._executions[key]
            self.wait_for(lambda: execution.idle)
            self.command('refresh')
            device.assert_called_once()
            self.assertEqual(device.call_args.args[0][0].physical_channel, 3)
            self.assertFalse(device.call_args.kwargs['powered_on'])
            self.assertEqual(execution.jobs[execution.latest]['status']['state'], 'succeeded')
            self.assertFalse(resources.registrations)
            self.assertFalse(resources.owners)
            self.assertTrue(list(execution.context.runs.glob('*/run.json')))

    def test_independent_original_jobs_use_isolated_targets(self):
        from qt_dut_fakes import DutHarness
        from qt_execution_fakes import mock_power_interfaces
        from test_qt_firmware_upgrade import UpgradeHarness
        from test_qt_onu_query import OnuHarness
        from test_qt_parameter_writer import make_table, ParameterHarness
        from line_check_assistant.onu_registration_store import OnuRegistrationConfig
        from dataclasses import asdict

        firmware = self.root / 'test.bin'
        firmware.write_bytes(b'simulated firmware')
        table = make_table(self.root / 'test.xlsx')
        dut, upgrade, parameter, olt = DutHarness(), UpgradeHarness(), ParameterHarness(), OnuHarness()
        credentials = dict(parameter_initial_username='fixture', parameter_initial_password='fixture-secret')
        cases = (
            ('upgrade', dict(username='fixture', password='fixture-secret'),
                dict(upgrade=dict(channel_ids=[7], firmware_path=str(firmware), upgrade_type='页面升级',
                                  restore_factory=False)), upgrade),
            ('parameter', credentials, dict(selection=dict(channel_ids=[7], table_path=str(table),
                 clear_parameters=False, exit_aging=False, parallel_count=1)), parameter),
            ('dut', credentials, dict(action='enable', channel_ids=[7], username='fixture',
                 password='fixture-secret', parallel_count=1), dut),
            ('onu', asdict(OnuRegistrationConfig(olt_ip='192.0.2.153', source_ip='192.0.2.30',
                 username='fixture', password='fixture-secret', c300_username='fixture',
                 c300_password='fixture-secret', c300_olt_ip='192.0.2.153', c300_source_ip='192.0.2.30')),
                 dict(family='C300', action='connection'), olt))
        for kind, settings, fields, harness in cases:
            with self.subTest(kind=kind):
                key = 'independent-' + kind
                data = self.command('tool_read', key).payload
                data.update(settings=settings, rows=[dict(number=7, vlan_name='vlan107',
                    adapter_alias='vlan107', serial_port='COM7', network_card_ip='192.0.2.7',
                    device_manage_ip='192.0.2.200', power_com='COM102', power_channel='7')])
                self.command('tool_apply', key, data, False)
                execution = self.adapter._executions[key]
                execution.capabilities.upgrade_dispatch = upgrade.dispatch
                execution.capabilities.parameters.runner = parameter.run
                execution.capabilities.onu.registration_factory = olt.factory
                with mock_power_interfaces(execution.context), \
                        patch('src.services.qt_firmware_upgrade.inspect_upgrade_network', return_value=[]), \
                        patch('src.services.qt_dut_configuration.run_dut_telnet_enable_batch', dut.enable_batch), \
                        patch('serial.Serial', side_effect=AssertionError('hardware not allowed')), \
                        patch('socket.create_connection', side_effect=AssertionError('network not allowed')):
                    token = self.command(kind + '_show', key, {}).payload['token']
                    pending = self.command(kind + '_preview', key, dict(fields, token=token)).payload
                    self.assertNotIn('fixture-secret', str(pending))
                    self.assertFalse(harness.calls)
                    self.command(kind + '_execute', key, dict(token=token, confirmation=pending['confirmation']))
                    self.wait_for(lambda: execution.idle)
                    self.command('refresh')
                    self.assertTrue(harness.calls)
                    self.assertEqual(execution.jobs[execution.latest]['status']['state'], 'succeeded')
                    self.assertFalse(self.projects)

    def test_independent_serial_settings_and_replacement_guard(self):
        from qt_serial_fakes import SerialHarness
        harness = SerialHarness().start()
        self.addCleanup(harness.stop)
        key = 'independent-serial'
        data = self.command('tool_read', key).payload
        data['rows'] = [dict(number=2, serial_port='COM911')]
        data['serial']['baudrate'] = 57600
        self.command('tool_apply', key, data, True)
        token = self.command('serial_show', key, {}).payload['token']
        self.assertFalse(harness.sessions)
        self.command('serial_open_all', key, dict(token=token))
        self.assertEqual(harness.sessions['COM911'].settings.baudrate, 57600)
        preview = self.command('serial_preview_send', key, dict(token=token, target='dut02', text='serial-private')).payload
        self.command('serial_send', key, dict(token=token, confirmation=preview['confirmation']))
        self.assertEqual(harness.drivers['COM911'].writes, [b'serial-private\r'])
        self.assertFalse(any('serial-private' in log.message for log in self.logs))
        self.command('tool_apply', key, data, True, expected_error=True)
        self.assertFalse(harness.drivers['COM911'].closed)
        self.command('serial_detach', key, dict(token=token))
        self.wait_for(lambda: harness.drivers['COM911'].closed)
        self.command('serial_poll', key, dict(token=token, active=''))

    def test_independent_invalid_preferences_preserved_until_explicit_save(self):
        import json
        from src.services.independent_tools import ToolPreferences
        prefs = ToolPreferences(self.root / 'workspace', 'dut')
        prefs.path.parent.mkdir(parents=True, exist_ok=True)
        for changes in (dict(settings={'parameter_initial_password': 'invalid'}),
                        dict(rows=[dict(number='2', adapter_alias='vlan102')]),
                        dict(settings={'parameter_initial_username': []})):
            data = dict(rows=[dict(number=2, adapter_alias='vlan102')], settings={}, remember=False)
            data.update(changes)
            previous = json.dumps(data)
            prefs.path.write_text(previous, encoding='utf-8')
            result = self.command('tool_read', 'independent-dut').payload
            self.assertIn('warning', result)
            self.assertFalse(result['settings'])
            self.assertEqual(prefs.path.read_text(encoding='utf-8'), previous)

    def test_independent_recovery_requires_all_original_hardware_locks(self):
        from src.services.workspace_resources import HostResourceLock
        from src.models.capabilities import CapabilityError
        resources = self.adapter._service.resources
        group = 'a' * 32 + ':independent-serial'
        port = 'serial:com912'
        with resources.fence.db:
            resources.fence.db.execute("INSERT INTO fence(resource, owner, state) VALUES(?,?,'active')", (port, group))
        with HostResourceLock([port], reentrant=False):
            with self.assertRaises(CapabilityError):
                resources.recover_stale('other', (port,), strict=True)
        resources.recover_stale('other', (port,), strict=True)
        self.assertFalse(resources.fence.db.execute('SELECT 1 FROM fence WHERE owner=?', (group,)).fetchone())

    def test_independent_tools_empty_workspace(self):
        from src.services.independent_tools import IDS
        for key, kind in IDS.items():
            with self.subTest(kind=kind):
                data = self.command('tool_read', key).payload
                if kind != 'onu':
                    data['rows'] = [dict(number=1, power_com='COM99', power_channel='2',
                        serial_port='COM101', vlan_name='vlan101', adapter_alias='vlan101',
                        network_card_ip='192.168.1.2', device_manage_ip='192.168.1.1')]
                self.command('tool_apply', key, data, True)
                self.assertEqual(self.projects, ())
                if kind == 'power':
                    from src.services.qt_single_power import SinglePowerTarget, CAPABILITY
                    choice = self.command('single_power_options', key).payload
                    self.assertEqual(choice.power_bindings[0].physical_channel, 2)
                    target = SinglePowerTarget(choice.configured_port, 'down', choice.binding)
                    request = self.command('prepare_execution', key, CAPABILITY, target).payload
                    self.assertIn('COM99/CH2', request.summary)
                    self.command('cancel_confirmation', key, request.token)
                else:
                    snapshot = self.command(kind + '_show', key, {}).payload
                    self.assertEqual(snapshot.get('project', snapshot.get('project_name')), '独立模式')
                    if kind == 'serial':
                        self.assertEqual(snapshot['tabs'][0]['port'], 'COM101')
                    if kind == 'upgrade':
                        settings = dict(snapshot['defaults'], username='operator', password='sample-secret')
                        self.command('upgrade_save', key, dict(token=snapshot['token'], settings=settings))
                    if kind == 'parameter':
                        self.command('parameter_save', key, dict(token=snapshot['token'], settings=snapshot['settings']))
                    if kind == 'onu':
                        self.command('onu_save_profile', key, dict(token=snapshot['token'],
                                     profiles=snapshot['profiles'], family=snapshot['family']))
                    if kind == 'dut':
                        self.command('tool_login', key, snapshot['token'], 'test', 'sample-secret', False)
                self.assertEqual(self.adapter._service.projects.opened, {})
        self.assertEqual(self.restart_workspace(), '')
        self.assertEqual(self.projects, ())
        root = self.root / 'workspace' / 'independent_tools'
        self.assertEqual(len(list(root.glob('*/logs/*/execution.log'))), 6)
        self.assertFalse(any(b'sample-secret' in p.read_bytes() for p in root.rglob('*') if p.is_file()))
        self.assertEqual(self.command('tool_read', 'independent-dut').payload['settings'],
                         dict(parameter_initial_username='test'))

    def test_chat_restores_firmware_confirmation_from_existing_history(self):
        from src.models.ai_diagnostics import ProviderProfile
        project = self.command('create', self.root / 'firmware-history', '升级记录').project_id
        profile = self.adapter._service.models.save_profile(ProviderProfile(model='fixture'), 'fixture-key')
        self.command('ai_model_select', project, profile.id)
        self.command('ai_chat_open', project)
        root = self.command('ai_chat_new', project).payload.selected
        child = self.command('ai_chat_new', project).payload.selected
        store = self.adapter._ai_chats[project].store
        store.update_chat(child, thread_root=root, qt_business_tool='start_firmware_upgrade',
                          batch_targets=[dict(channel=1)], native_terminal='failed',
                          qt_firmware_confirmation='确认固件适配 12345678')
        store.update_chat(root, thread_execution=child)
        def check(view):
            row = next(row for row in view.sessions if row.identifier == root)
            self.assertEqual(row.task_and_status(), ('DUT01 · 固件升级', '等待固件适配确认'))
        check(self.command('ai_chat_new', project).payload)
        check(self.command('ai_chat_select', project, root).payload)
        self.restart_workspace(project)
        check(self.command('ai_chat_open', project).payload)

    def test_chat_reads_saved_project_and_closed_recent_without_selecting_a_dut(self):
        from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore
        from src.models.ai_diagnostics import ProviderProfile
        first = self.command('create', self.root / 'first', 'NP7287XGS').project_id
        ctx = self.adapter._service.projects.opened[first]
        ChannelConfigStore(ctx.config_dir / 'network_card_ip.ini').save([
            ChannelConfig('channel_1', serial_port='COM81', vlan_name='vlan101')])
        self.command('save', first)
        self.command('close', first)
        second = self.command('create', self.root / 'second', '第二项目').project_id
        profile = self.adapter._service.models.save_profile(ProviderProfile(model='fixture'), 'fixture-key')
        self.command('ai_model_select', second, profile.id)
        self.command('ai_chat_open', second)
        sid = self.command('ai_chat_new', second).payload.selected
        self.command('ai_chat_send', second, sid, '查询一下NP7287XGS这个项目的环境配置信息')
        chat = self.adapter._ai_chats[second]
        answer = json.loads(chat.store.chat_items(sid)[-1]['text'])
        self.assertEqual((answer['项目ID'], answer['来源'], answer['环境配置'][0]['serial_port']),
                         (first, '已保存版本', 'COM81'))
        self.assertNotIn(first, self.adapter._service.projects.opened)
        self.command('ai_chat_send', second, sid, '当前项目的测试配置有哪些？')
        answer = json.loads(chat.store.chat_items(sid)[-1]['text'])
        self.assertEqual(answer['项目ID'], second)
        self.assertIn('测试项', answer)
        context = self.adapter._service.projects.opened[second]
        run = self.adapter._service.projects.snapshot(context).name
        ChannelConfigStore(context.config_dir / 'network_card_ip.ini').save([
            ChannelConfig('channel_1', serial_port='COM82', vlan_name='vlan101')])
        self.command('ai_chat_send', second, sid, '查看当前项目草稿的环境配置')
        draft = json.loads(chat.store.chat_items(sid)[-1]['text'])
        self.assertEqual((draft['来源'], draft['环境配置'][0]['serial_port']), ('磁盘草稿', 'COM82'))
        self.command('ai_chat_send', second, sid, '查看当前项目运行快照 ' + run + ' 的环境配置')
        frozen = json.loads(chat.store.chat_items(sid)[-1]['text'])
        self.assertEqual((frozen['来源'], frozen['运行编号']), ('运行快照', run))
        self.assertNotIn('COM82', str(frozen['环境配置']))

    def test_onu_preview_error_is_consistent_in_receipt_display_and_archive(self):
        from src.models.capabilities import CapabilityError
        from src.services.qt_execution_adapter import QtExecutionAdapter
        project = self.command('create', self.root / 'onu', '注册专项').project_id
        reason = '业务映射必须包含网络侧 VLAN 600'
        secret = 'fixture-private-password'
        messages = []
        for error, expected in (
            (CapabilityError('invalid_onu_plan', reason, password=secret), reason),
            (CapabilityError('discovery_expired', '请重新发现未注册 ONU'), '请重新发现未注册 ONU'),
            (CapabilityError('resource_busy', '其他项目正在处理设备任务'), '其他项目正在处理设备任务'),
            (CapabilityError('unexpected', secret), 'CapabilityError'),
            (RuntimeError(secret), 'RuntimeError'),
        ):
            with self.subTest(expected=expected), patch.object(QtExecutionAdapter, 'onu_command', side_effect=error):
                result = self.command('onu_prepare_registration', project, dict(family='C600'), expected_error=True)
                self.assertTrue(result.error.startswith('[ONU注册][C600] 生成命令预览失败'), result.error)
                self.assertIn(expected, result.error)
                self.assertNotIn(secret, result.error)
                self.assertTrue(any(log.level == 'ERROR' and log.project_id == project
                                    and log.message == result.error for log in self.logs))
                messages.append(result.error)
        self.close_adapter()
        archive = (self.root / 'workspace/workspace.log').read_text(encoding='utf-8')
        for message in messages:
            self.assertIn(message, archive)
        self.assertNotIn(secret, archive)

    def test_chat_onu_registration_from_send_uses_confirmed_preview(self):
        from src.models.ai_diagnostics import ProviderProfile
        from src.models.onu_registration_models import DiscoveredOnu, OnuOperationResult
        from src.services.onu_registration_service import OnuRegistrationService
        from line_check_assistant.onu_registration_store import OnuRegistrationConfig, OnuRegistrationStore
        project = self.command('create', self.root / 'onu', '注册专项').project_id
        workspace = self.adapter._service
        context = workspace.projects.opened[project]
        OnuRegistrationStore(context.config_dir / 'onu_registration.ini').save(OnuRegistrationConfig(
            olt_family='C300', olt_ip='192.0.2.1', source_ip='192.0.2.2', username='fixture', password='fixture-secret',
            c300_olt_ip='192.0.2.1', c300_source_ip='192.0.2.2',
            c300_username='fixture', c300_password='fixture-secret'))
        self.command('save', project)
        profile = workspace.models.save_profile(ProviderProfile(model='fixture'), 'fixture-key')
        self.command('ai_model_select', project, profile.id)
        self.command('ai_chat_open', project)
        sid = self.command('ai_chat_new', project).payload.selected
        chat = self.adapter._ai_chats[project]
        execution = chat.conversation.execution
        execution.instance_registry()
        fake = Mock()
        from dataclasses import replace as with_id
        fake.resolve_preview_ids.side_effect = lambda connection, targets, start, stop: tuple(
            with_id(target, onu_id=target.onu_id or start) for target in targets)
        fake.build_preview.side_effect = OnuRegistrationService().build_preview
        fake.query_unregistered.return_value = OnuOperationResult(True, '发现', onus=(
            DiscoveredOnu('C300', 'gpon-olt_1/2/1', 'GPONA62D6F78', onu_interface='gpon-onu_1/2/1:3',
                         suggested_onu_id=3),))
        fake.register.return_value = OnuOperationResult(True, '模拟上线验证成功')
        with patch.object(execution.capabilities.onu, 'registration_factory', return_value=fake):
            first = self.command('ai_chat_send', project, sid, '你帮我登录OLT然后帮我完成样机注册上线').payload
            for step in ('onu.unregistered', 'onu.preview', 'onu.register'):
                if step != 'onu.unregistered':
                    def published():
                        self.command('ai_chat_poll', project)
                        return chat.operator_actions.current_review(sid) is not None
                    deadline = time.monotonic() + 8
                    while not published() and time.monotonic() < deadline:
                        time.sleep(.05)
                    self.assertIsNotNone(chat.operator_actions.current_review(sid),
                        (step, chat.store.chat(sid).get('onu_preparation'),
                         [m['text'] for m in chat.store.chat_items(sid)[-4:]]))
                    first = chat.operator_actions.current_review(sid)
                self.assertIn(step, first.summary)
                self.assertNotIn('fixture-secret', first.summary)
                if step == 'onu.register':
                    self.assertIn('GPONA62D6F78', first.summary)
                    fake.register.assert_not_called()
                self.command('ai_chat_operator_confirm', project, sid, first.token, True)
                self.wait_for(lambda: execution.capabilities.jobs.idle)
            self.command('ai_chat_poll', project)
            fake.register.assert_called_once()
            fake.save_configuration.assert_not_called()

            from dataclasses import replace
            from src.services.ai_store import profile_fingerprint
            profile = workspace.models.save_profile(replace(profile, capability='可自动诊断',
                tested_fingerprint=profile_fingerprint(profile)))
            workspace.remote_projects.add(project)
            chat.enable_direct_platform(lambda src: src.get('sender') == 'member' and project in workspace.remote_projects)
            for platform in ('dingtalk', 'feishu'):
                with self.subTest(platform=platform):
                    source = dict(kind=platform, robot='fixture', group='group', sender='member', corp='tenant', chat_type='group')
                    before = fake.register.call_count
                    conversation = chat.conversation
                    response = conversation.router.send('ONU注册', profile, source=source)
                    remote_sid = response['identifier']
                    seen = []
                    while remote_sid in conversation.running:
                        def pending():
                            actions = chat.store.actions(remote_sid, ('waiting_approval',))
                            return actions[0] if actions else None
                        self.wait_for(lambda: pending() or remote_sid not in conversation.running)
                        action = pending()
                        if action is None:
                            break
                        step = action['params']['capability_id']
                        seen.append(step)
                        if step == 'onu.register':
                            self.assertEqual(before, fake.register.call_count)
                            self.assertTrue(any('GPONA62D6F78' in m['text'] and '预览' in m['text']
                                                for m in chat.store.chat_items(remote_sid)))
                        conversation.actions.decide(remote_sid, action['id'], action['fingerprint'], True,
                                                    operator_source='operator' if action.get('local_only') else platform)
                    self.wait_for(lambda: remote_sid not in conversation.running)
                    self.assertIn('onu.register', seen, [m['text'] for m in chat.store.chat_items(remote_sid)[-4:]])
                    self.assertEqual(before + 1, fake.register.call_count)
                    self.assertIn('模拟上线验证成功', chat.store.chat_items(remote_sid)[-1]['text'])
            fake.save_configuration.assert_not_called()

    def test_chat_save_is_confirmed_once_and_binding_checked(self):
        from src.models.ai_diagnostics import ProviderProfile
        project = self.command('create', self.root / 'management', '项目管理').project_id
        service = self.adapter._service
        profile = service.models.save_profile(ProviderProfile(model='fixture'), 'fixture-key')
        self.command('ai_model_select', project, profile.id)
        self.command('ai_chat_open', project)
        sid = self.command('ai_chat_new', project).payload.selected
        context = service.projects.opened[project]
        revision = context.identity.revision
        review = self.command('ai_chat_send', project, sid, '帮我保存当前项目').payload
        self.assertEqual(revision, context.identity.revision)
        self.command('ai_chat_operator_confirm', project, sid, review.token, True)
        self.assertNotEqual(revision, context.identity.revision)
        self.command('ai_chat_operator_confirm', project, sid, review.token, True, expected_error=True)

    def test_chat_management_uses_workspace_and_resolves_same_name_by_type(self):
        from src.models.ai_diagnostics import ProviderProfile
        project = self.command('create', self.root / 'origin', '工作台').project_id
        ws = self.adapter._service
        profile = ws.models.save_profile(ProviderProfile(model='fixture'), 'fixture-key')
        self.command('ai_model_select', project, profile.id)
        self.command('ai_chat_open', project)
        sid = self.command('ai_chat_new', project).payload.selected
        chat = self.adapter._ai_chats[project]
        def execute(action, arguments):
            text = '/执行业务 project.manage.' + action + ' ' + json.dumps(arguments, ensure_ascii=False)
            review = self.command('ai_chat_send', project, sid, text).payload
            self.command('ai_chat_operator_confirm', project, sid, review.token, True)
            return json.loads(chat.store.chat_items(sid)[-1]['text'])
        created = {}
        for kind in ('power_cycle', 'service_aging'):
            row = execute('create', dict(directory=str(self.root), name='NP7287XGS', test_type=kind))
            created[kind] = row['项目ID']
        self.command('ai_chat_send', project, sid, '当前打开的开关机挂测项目的测试配置都有哪些配置？')
        report = json.loads(chat.store.chat_items(sid)[-1]['text'])
        self.assertEqual((report['项目ID'], report['测试类型']), (created['power_cycle'], '开关机挂测'))
        for key in created.values():
            self.command('close', key)
        self.command('ai_chat_send', project, sid, '当前项目的环境配置有哪些？')
        self.command('ai_chat_send', project, sid, '查看 NP7287XGS 项目的环境配置')
        self.assertIn('请按测试类型或项目 ID 选择', chat.store.chat_items(sid)[-1]['text'])
        self.command('ai_chat_send', project, sid, '全业务老化')
        answer = json.loads(chat.store.chat_items(sid)[-1]['text'])
        self.assertEqual(answer['项目ID'], created['service_aging'])
        self.assertNotIn(answer['项目ID'], ws.projects.opened)
        result = execute('open', dict(project=created['power_cycle']))
        self.assertEqual(result['项目ID'], created['power_cycle'])
        result = execute('rename', dict(name='控制台'))
        self.assertEqual(ws.projects.opened[project].identity.name, '控制台')

    def test_direct_project_reads_check_scope_and_leave_gateway_routes_alone(self):
        from src.models.ai_diagnostics import ProviderProfile
        from src.services.chat_project_configuration import READ_CONFIG
        from src.models.capabilities import CapabilityAuthority, CapabilityError
        project = self.command('create', self.root / 'direct', 'NP7287XGS').project_id
        ws = self.adapter._service
        ws.remote_projects.add(project)
        profile = ws.models.save_profile(ProviderProfile(model='fixture'), 'fixture-key')
        self.command('ai_model_select', project, profile.id)
        self.command('ai_chat_open', project)
        chat = self.adapter._ai_chats[project]
        chat.enable_direct_platform(lambda src: src.get('sender') == 'member' and project in ws.remote_projects)
        conversation = chat.conversation
        for platform in ('dingtalk', 'feishu'):
            source = dict(kind=platform, robot='fixture', group='group', sender='member', corp='tenant', chat_type='group')
            reply = conversation.router.send('当前项目的环境配置有哪些？', profile, source=source)
            self.assertEqual(json.loads(reply['notice'])['项目ID'], project)
            with self.assertRaises(ValueError):
                conversation.router.send('当前项目的环境配置有哪些？', profile, source=dict(source, sender='other'))
            with self.assertRaises(CapabilityError):
                chat.capabilities.execute(READ_CONFIG, {}, CapabilityAuthority('relay', 'sid', 'op', (), source=platform))
        ws.remote_projects.discard(project)
        with self.assertRaises(ValueError):
            conversation.router.send('当前项目的环境配置有哪些？', profile, source=source)

    def test_remote_creation_requires_local_review_of_the_exact_directory(self):
        from dataclasses import replace
        from src.models.ai_diagnostics import ProviderProfile
        from src.services.ai_store import profile_fingerprint
        project = self.command('create', self.root / 'origin', '直连来源').project_id
        ws = self.adapter._service
        profile = ws.models.save_profile(ProviderProfile(model='fixture'), 'fixture-key')
        profile = ws.models.save_profile(replace(profile, capability='可自动诊断', tested_fingerprint=profile_fingerprint(profile)))
        self.command('ai_model_select', project, profile.id)
        self.command('ai_chat_open', project)
        chat = self.adapter._ai_chats[project]
        ws.remote_projects.add(project)
        chat.enable_direct_platform(lambda source: source.get('sender') == 'member' and project in ws.remote_projects)
        source = dict(kind='feishu', robot='fixture', group='group', sender='member', corp='tenant', chat_type='group')
        params = dict(directory=str(self.root), name='来自直连', test_type='power_cycle')
        sid = chat.conversation.router.send('/执行业务 project.manage.create ' + json.dumps(params),
                                            profile, source=source)['identifier']
        self.wait_for(lambda: chat.store.actions(sid, ('waiting_approval',)))
        action = chat.store.actions(sid, ('waiting_approval',))[0]
        self.assertTrue(action['local_only'])
        self.assertEqual(action['scope_extension']['路径'], str(self.root))
        with self.assertRaisesRegex(ValueError, '本地负责人'):
            chat.conversation.actions.decide(sid, action['id'], action['fingerprint'], True, operator_source='feishu')
        self.assertEqual(len(ws.projects.opened), 1)
        self.command('ai_chat_select', project, sid)
        self.command('ai_chat_decide', project, sid, action['id'], action['fingerprint'], True)
        self.wait_for(lambda: sid not in chat.conversation.running)
        self.assertEqual({ctx.identity.name for ctx in ws.projects.opened.values()}, {'直连来源', '来自直连'})
        self.assertEqual(ws.remote_projects, {project})
        closing = chat.conversation.router.send('/执行业务 project.manage.close {}', profile, source=source)['identifier']
        self.wait_for(lambda: chat.store.actions(closing, ('waiting_approval',)))
        action = chat.store.actions(closing, ('waiting_approval',))[0]
        chat.conversation.actions.decide(closing, action['id'], action['fingerprint'], True, operator_source='feishu')
        self.wait_for(lambda: project not in ws.projects.opened)
        self.assertEqual([ctx.identity.name for ctx in ws.projects.opened.values()], ['来自直连'])

    def test_local_business_authorization_resumes_only_original_request_once(self):
        from dataclasses import replace
        from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore
        from src.models.ai_diagnostics import ProviderProfile
        from src.models.qt_ai_chat import ChatAuthorizationReview
        from src.services.ai_store import profile_fingerprint

        project = self.command('create', self.root / 'authorization', '发送授权').project_id
        service = self.adapter._service
        ctx = service.projects.opened[project]
        config = ChannelConfigStore(ctx.config_dir / 'network_card_ip.ini')
        rows = [ChannelConfig('channel_' + str(n), enabled=True, serial_port='COM79' + str(n),
                    vlan_name='vlan10' + str(n), network_card_ip='192.0.2.' + str(n),
                    device_manage_ip='192.0.2.1') for n in (1, 3)]
        config.save(rows)
        profile = service.models.save_profile(ProviderProfile(model='fixture'), 'fixture-key')
        self.command('ai_model_select', project, profile.id)
        self.command('ai_chat_open', project)
        origin = self.command('ai_chat_new', project).payload.selected
        chat = self.adapter._ai_chats[project]
        question = '帮我查一下DUT01的软件版本'
        def prepare(text=question):
            result = self.command('ai_chat_send', project, origin, text).payload
            self.assertIsInstance(result, ChatAuthorizationReview)
            return result.settings
        def confirm(view, channels=(1,), **kwargs):
            return self.command('ai_chat_monitor_apply', project, view['token'], channels, ('ping',),
                                60, (), (), False, 'ask', **kwargs)

        with patch.object(chat, '_dispatch_local_business') as dispatch:
            first = prepare()
            self.assertEqual(first['required_channels'], (1,))
            self.assertEqual(first['active'], [1])
            self.assertIn('尚未确认', first['reason'])
            dispatch.assert_not_called()
            self.assertFalse(chat.access.permission_revision)
            self.command('ai_chat_cancel_authorization', project, first['token'])
            confirm(first, expected_error=True)
            dispatch.assert_not_called()
            # A new send invalidates the old token, and a late confirmation cannot consume the new one.
            second = prepare()
            self.assertNotEqual(first['token'], second['token'])
            confirm(first, expected_error=True)
            dispatch.assert_not_called()
            # A stale confirmation must not consume a different request's token.
            confirm(second, channels=(3,), expected_error=True)
            dispatch.assert_not_called()
            third = prepare()
            confirm(third)
            dispatch.assert_called_once()
            self.assertEqual(dispatch.call_args.args[1:4], (question, question, ('query_device_version', (1,))))
            self.assertFalse(chat.diagnostic.trigger.enabled)
            confirm(third, expected_error=True)
            dispatch.assert_called_once()
            self.command('ai_chat_send', project, origin, question)
            self.assertEqual(dispatch.call_count, 2)
            missing = prepare('查询 DUT03 的版本')
            self.assertEqual(missing['active'], [1, 3])
            self.assertIn('DUT03', missing['reason'])
            config.save(rows[:1])
            confirm(missing, channels=(1, 3), expected_error=True)
            self.assertEqual(dispatch.call_count, 2)
            config.save(rows)
            changed_model = service.models.save_profile(ProviderProfile(model='second'), 'fixture-key-2')
            service.models.save_profile(replace(changed_model, capability='可自动诊断',
                                                tested_fingerprint=profile_fingerprint(changed_model)))
            self.command('ai_model_select', project, changed_model.id)
            replacement = prepare()
            self.assertEqual(dispatch.call_count, 2)
            confirm(replacement)
            self.assertEqual(dispatch.call_count, 3)
            self.assertEqual(dispatch.call_args.args[4].id, changed_model.id)
            mismatch = prepare('查询 DUT03 的版本')
            self.assertEqual(mismatch['model'], changed_model.model)
            service.models.save_profile(changed_model, 'rotated-fixture-key')
            confirm(mismatch, channels=(1, 3), expected_error=True)
            self.assertEqual(dispatch.call_count, 3)

        # A new, untested account reaches the original send boundary exactly once.
        untested = service.models.save_profile(ProviderProfile(model='untested'), 'fixture-key-3')
        self.command('ai_model_select', project, untested.id)
        origin = self.command('ai_chat_new', project).payload.selected
        actual = prepare()
        with patch.object(chat.conversation, 'send') as send:
            confirm(actual)
            send.assert_called_once()
            sid, text = send.call_args.args
            self.assertEqual(text, question)
            self.assertEqual(send.call_args.kwargs['_user_text'], question)
            self.assertTrue(chat.conversation.collection_status(sid)['enabled'])
            self.assertEqual(chat.store.chat(sid)['profile']['id'], untested.id)
            self.assertEqual(chat.store.chat(sid)['qt_business_tool'], 'query_device_version')
            self.assertEqual([target['channel'] for target in chat.store.chat(sid)['batch_targets']], [1])
            confirm(actual, expected_error=True)
            send.assert_called_once()

    def test_feishu_repair_holds_admission_until_finished_and_released(self):
        from src.services.feishu_dependency_repair import FeishuDependencyRepair

        started, release = threading.Event(), threading.Event()
        lease = Mock()

        def install(root, emit):
            emit('[飞书依赖] 模拟校验')
            started.set()
            if not release.wait(5):
                raise RuntimeError('测试超时')

        def repair(root, gate):
            return FeishuDependencyRepair(root, gate, installer=install, lease_factory=lambda _: lease)

        with patch('src.services.qt_feishu_repair.find_spec', return_value=None), \
                patch('src.services.qt_feishu_repair.FeishuDependencyRepair', side_effect=repair), \
                patch('src.services.feishu_dependency_repair.source_environment', return_value=SOURCE):
            self.command('feishu_repair_start')
            try:
                self.assertTrue(started.wait(2))
                self.assertIn('等待重启', self.command('create', self.root / 'project', 'project', expected_error=True).error)
                self.command('feishu_repair_release', expected_error=True)
            finally:
                release.set()
            self.wait_for(lambda: self.adapter.feishu_repair_status()[1] is True)
            self.assertTrue(self.adapter._service.maintenance.active)
            lease.close.assert_not_called()
            self.command('feishu_repair_release')
        self.assertFalse(self.adapter._service.maintenance.active)
        lease.close.assert_called_once()
        self.assertTrue(self.command('create', self.root / 'project', 'project').project_id)

    def test_zcode_path_is_local_shared_and_independent_of_login(self):
        from src.core.zcode_client import stored_profile
        first = self.command('create', self.root / 'first', '项目一').project_id
        second = self.command('create', self.root / 'second', '项目二').project_id
        install = self.root / '其他安装 位置'
        cli = install / 'resources/glm/zcode.cjs'
        cli.parent.mkdir(parents=True)
        cli.touch()
        desktop = install / 'ZCode.exe'
        desktop.touch()
        with patch('src.services.qt_model_settings.installed_cli', return_value='automatic'), \
                patch('src.core.zcode_client.provider_file', return_value=self.root / 'no-provider.json'):
            self.assertEqual(self.command('ai_model_open', first).payload.zcode_path, 'automatic')
            saved = self.command('ai_model_zcode_path', first, '"' + str(desktop) + '"').payload
            self.assertEqual(saved.zcode_path, str(cli.resolve()))
            self.assertEqual(self.command('ai_model_open', second).payload.zcode_path, saved.zcode_path)
            self.command('ai_model_zcode_test', second, saved.zcode_path, expected_error=True)
            self.command('ai_model_zcode_path', second, str(install / 'missing.exe'), expected_error=True)
            self.assertIsNone(stored_profile(self.adapter._service.models))
            self.restart_workspace()
            self.assertEqual(self.command('ai_model_open', first).payload.zcode_path, saved.zcode_path)
            moved = self.root / 'new location' / 'zcode-windows-x64.exe'
            moved.parent.mkdir()
            moved.touch()
            self.command('ai_model_zcode_path', second, str(moved))
            self.assertEqual(self.command('ai_model_open', first).payload.zcode_path, str(moved.resolve()))

    def test_path_change_during_zcode_test_discards_the_old_executable(self):
        from src.core.zcode_client import stored_profile
        first = self.command('create', self.root / 'first', '项目一').project_id
        second = self.command('create', self.root / 'second', '项目二').project_id
        old, new = self.root / 'old.exe', self.root / 'new.exe'
        old.touch()
        new.touch()
        provider = self.root / 'provider.json'
        provider.write_text('{"config":{"defaultModelSelection":{"modelId":"fixture"}}}', encoding='utf-8')
        started, finish = threading.Event(), threading.Event()
        def probe(stop):
            started.set()
            if not finish.wait(5):
                raise AssertionError('fixture probe timed out')
            return '可自动诊断', '模拟验证通过'
        with patch('src.core.zcode_client.provider_file', return_value=provider), \
                patch('src.services.qt_model_settings.ZCodeClient.test_connection', side_effect=probe):
            self.command('ai_model_zcode_path', first, str(old))
            from src.models.ai_diagnostics import ProviderProfile
            source = self.adapter._service.models.save_profile(ProviderProfile(model='fixture'), 'fixture-key')
            self.command('ai_model_select', '', source.id)
            request = self.adapter.submit('ai_model_zcode_test', first, str(old))
            try:
                self.assertTrue(started.wait(4))
                self.command('ai_model_zcode_path', second, str(new))
            finally:
                finish.set()
            self.wait_for(lambda: (request, 'ai_model_zcode_test') in self.results)
            late = self.results[request, 'ai_model_zcode_test'].payload
            self.assertIn('重新保存', late.notice)
            self.assertEqual(late.zcode_path, str(new.resolve()))
            self.assertIsNone(stored_profile(self.adapter._service.models))
            self.command('ai_model_zcode_test', second, str(new))
            from src.services.zcode_model_binding import selected_zcode_profile
            self.assertEqual(selected_zcode_profile(self.adapter._models().store(None)).base_url, str(new.resolve()))

    def test_zcode_turns_follow_workspace_model_and_preserve_verified_connections(self):
        from dataclasses import replace
        from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore
        from src.models.ai_diagnostics import ProviderProfile
        from src.services.zcode_model_binding import frozen_zcode_profile, selected_zcode_profile

        first = self.command('create', self.root / 'zcode-a', '模型项目 A').project_id
        second = self.command('create', self.root / 'zcode-b', '模型项目 B').project_id
        cli = self.root / 'zcode.exe'
        cli.touch()
        models = self.adapter._service.models
        model_a = models.save_profile(ProviderProfile(model='model-a'), 'fake-key-a')
        model_b = models.save_profile(ProviderProfile(model='model-b', protocol='responses'), 'fake-key-b')
        self.command('ai_model_zcode_path', first, str(cli))
        self.command('ai_model_select', first, model_a.id)
        self.command('ai_model_select', second, model_b.id)
        ctx = self.adapter._service.projects.opened[first]
        ChannelConfigStore(ctx.config_dir / 'network_card_ip.ini').save([
            ChannelConfig('channel_7', enabled=True, serial_port='COM797', vlan_name='vlan107',
                          network_card_ip='192.0.2.7', device_manage_ip='192.0.2.1')])
        self.command('ai_chat_open', first)
        self.assertTrue(self.command('ai_chat_new', first, 'zcode').payload.selected)

        tested = []
        def probe(client, stop):
            account, secret = client.credentials()
            tested.append((account.id, secret))
            return '可自动诊断', '模拟验证通过'

        with patch('src.core.zcode_client.provider_file', side_effect=AssertionError('desktop config read')), \
                patch('src.services.qt_model_settings.ZCodeClient.test_connection', autospec=True, side_effect=probe):
            for project, account in ((first, model_a), (second, model_b)):
                self.command('ai_model_select', project, account.id)
                result = self.command('ai_model_zcode_test', project, str(cli)).payload
                self.assertEqual(result.zcode_project_model, account.model)
                self.assertIn('MCP 工具验证通过', result.notice)
        self.assertEqual(tested, [(model_a.id, 'fake-key-a'), (model_b.id, 'fake-key-b')])

        chat = self.adapter._ai_chats[first]
        self.command('ai_model_select', '', model_a.id)
        linked = self.command('workspace_chat_new', first, 'zcode').payload
        old = linked.project_view.selected
        frozen = chat.conversation._profile(chat.store.chat(old))
        self.assertEqual(frozen.model, 'model-a')
        monitor = self.command('ai_chat_set_permission', first, '', 'ask').payload
        self.command('ai_chat_monitor_apply', first, monitor['token'], (7,), ('telnet',),
                     60, (), (), False, 'ask', 'zcode')
        self.command('ai_model_select', first, model_b.id)
        self.assertEqual(chat.access.current_profile(), frozen)
        renewed = self.command('ai_chat_set_permission', first, chat.access.permission_revision, 'full_access').payload
        self.assertIn('token', renewed)
        self.assertEqual(chat.access.profile, frozen)
        self.assertEqual(chat.access.permission_mode, 'ask')
        monitor = self.command('ai_chat_set_permission', first, chat.access.permission_revision, 'ask').payload
        self.assertEqual(monitor['zcode_model'], 'model-b')
        self.command('ai_chat_monitor_apply', first, monitor['token'], (7,), ('telnet',),
                     60, (), (), False, 'ask', 'zcode')
        self.assertEqual(chat.access.current_profile().model, 'model-b')
        new = self.command('ai_chat_new', first, 'zcode').payload.selected
        self.assertEqual(chat.conversation._profile(chat.store.chat(new)).model, 'model-b')
        self.assertEqual(chat.conversation._profile(chat.store.chat(old)), frozen)
        self.assertEqual(chat.conversation.local_route_profile(frozen), frozen)
        self.command('ai_chat_select', first, old)
        self.command('ai_chat_send', first, old, '你用的是什么模型？')
        adopted = chat.conversation._profile(chat.store.chat(old))
        self.assertEqual(adopted.model, 'model-b')
        restored = self.command('workspace_chat_open_scope').payload
        self.assertEqual(restored.root, linked.root)
        self.assertEqual(next(r.model for r in restored.workspace_view.sessions if r.identifier == linked.root), 'model-b')
        from src.services.qt_workspace_chat import zcode_workspace_operation
        self.assertEqual(zcode_workspace_operation('清除默认项目'), 'workspace_chat_send')
        self.command('workspace_chat_send', linked.root, '清除默认项目')
        self.assertIn('指定 ZCode 会话的项目', self.command(
            'workspace_chat_send', linked.root, '接着聊', expected_error=True).error)
        moved = self.command('workspace_chat_send', linked.root, '切换项目 模型项目 B').payload
        self.assertEqual((moved.root, moved.project), (linked.root, second))
        client = chat.diagnostic.client_factory(adopted, '', chat.diagnostic.redactor)
        try:
            self.assertEqual(client.credentials(), (model_b, 'fake-key-b'))
        finally:
            client.close()

        models.save_profile(model_a, 'new-fake-key')
        self.assertIsNone(frozen_zcode_profile(chat.store, frozen))
        self.assertEqual(selected_zcode_profile(chat.model_store).model, 'model-b')
        model_b = models.save_profile(replace(model_b, source_ip='127.0.0.1'))
        self.assertIsNone(selected_zcode_profile(chat.model_store))
        self.assertTrue(self.command('ai_chat_new', first, 'zcode').payload.selected)
        with patch('src.services.qt_model_settings.ZCodeClient.test_connection', autospec=True, side_effect=probe):
            self.assertIn('MCP 工具验证通过', self.command('ai_model_zcode_test', first, str(cli)).payload.notice)
        self.assertEqual(selected_zcode_profile(chat.model_store).model, 'model-b')
        cli.write_bytes(b'updated')
        self.assertIsNone(selected_zcode_profile(chat.model_store))
        self.assertNotIn('fake-key', str(self.logs))

    def test_dual_engine_probe_and_chat_bindings_are_independent(self):
        from dataclasses import replace
        from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore
        from src.models.ai_diagnostics import ProviderProfile
        from src.models.qt_ai_chat import ChatAuthorizationReview

        project = self.command('create', self.root / 'engines', '双引擎').project_id
        ctx = self.adapter._service.projects.opened[project]
        ChannelConfigStore(ctx.config_dir / 'network_card_ip.ini').save([
            ChannelConfig('channel_1', enabled=True, serial_port='COM791', vlan_name='vlan101',
                          network_card_ip='192.0.2.1', device_manage_ip='192.0.2.2')])
        cli = self.root / 'fixture.exe'
        cli.touch()
        self.command('ai_model_zcode_path', project, str(cli))
        values = dict(name='测试', provider='DeepSeek', base_url='https://models.example.invalid',
                      protocol='chat_completions', model='deepseek-flash', timeout='60', max_output='4096',
                      context_tokens='', source_ip='')
        view = self.command('ai_model_save', project, ProviderProfile(), True, values, 'fixture-key').payload
        self.command('ai_chat_open', project)
        question = '帮我查询DUT01的软件版本'
        with patch('src.services.qt_model_settings.DiagnosticModelClient.test_connection',
                   side_effect=ValueError('fixture-key 连接失败')) as native, patch(
                   'src.services.qt_model_settings.ZCodeClient.test_connection',
                   return_value=('可自动诊断', '模拟回执')) as zcode:
            origins = {}
            for engine in ('native', 'zcode'):
                engine_args = () if engine == 'native' else (engine,)
                sid = self.command('ai_chat_new', project, *engine_args).payload.selected
                origins[engine] = sid
                review = self.command('ai_chat_send', project, sid, question).payload
                self.assertIsInstance(review, ChatAuthorizationReview)
                self.assertEqual((review.settings['engine'], review.settings['required_channels']), (engine, (1,)))
                self.command('ai_chat_cancel_authorization', project, review.settings['token'])
            native.assert_not_called()
            zcode.assert_not_called()
            result = self.command('ai_model_test', project, view.profile, False, values, '').payload
            native.assert_called_once()
            zcode.assert_called_once()
            self.assertIn('连接失败', result.engine_results[0])
            self.assertIn('工具通过', result.engine_results[1])
            self.assertNotIn('fixture-key', str(result))
            self.assertEqual(self.command('ai_model_open', project).payload.engine_results, result.engine_results)
            self.command('ai_chat_select', project, origins['native'])
            review = self.command('ai_chat_send', project, origins['native'], question).payload
            self.assertEqual(review.settings['engine'], 'native')
            self.command('ai_chat_cancel_authorization', project, review.settings['token'])
            native.assert_called_once()
            zcode.assert_called_once()
            cli.unlink()
            native.side_effect = None
            native.return_value = '可自动诊断', '模拟原生回执'
            changed = self.command('ai_model_test', project, result.profile, False, values, '').payload
            self.assertIn('工具通过', changed.engine_results[0])
            self.assertIn('配置不可用', changed.engine_results[1])
            zcode.assert_called_once()
        self.adapter._service.models.save_profile(replace(changed.profile, timeout=61))
        self.assertIn('已过期', self.command('ai_model_open', project).payload.engine_results[0])
        pending = self.command('ai_chat_send', project, origins['native'], question).payload
        self.assertIsInstance(pending, ChatAuthorizationReview)
        self.assertEqual(self.adapter._ai_chats[project].store.chat(origins['native'])['profile']['timeout'], 61)

    def test_parallel_model_probe_keeps_one_ticket_and_stops_both_clients_on_exit(self):
        from src.models.ai_diagnostics import ProviderProfile
        cli = self.root / 'fixture.exe'
        cli.touch()
        self.command('ai_model_zcode_path', '', str(cli))
        values = dict(name='并行', provider='DeepSeek', base_url='https://models.example.invalid',
                      protocol='chat_completions', model='fixture', timeout='60', max_output='4096',
                      context_tokens='', source_ip='')
        view = self.command('ai_model_save', '', ProviderProfile(), True, values, 'fixture-key').payload
        entered = [threading.Event(), threading.Event()]
        stopped = [threading.Event(), threading.Event()]
        release = threading.Event()

        def hold(index, stop):
            entered[index].set()
            if stop.wait(8):
                stopped[index].set()
            release.wait(8)
            return '可自动诊断', '迟到结果'

        with patch('src.services.qt_model_settings.DiagnosticModelClient.test_connection', side_effect=lambda stop: hold(0, stop)), \
                patch('src.services.qt_model_settings.ZCodeClient.test_connection', side_effect=lambda stop: hold(1, stop)):
            args = ('', view.profile, False, values, '')
            request = self.adapter.submit('ai_model_test', *args)
            try:
                self.wait_for(lambda: all(event.is_set() for event in entered))
                duplicate = self.command('ai_model_test', *args, expected_error=True)
                self.assertIn('已有模型请求', duplicate.error)
                self.adapter.begin_close()
                self.wait_for(lambda: all(event.is_set() for event in stopped))
                self.assertFalse(self.adapter.closed.is_set())
            finally:
                release.set()
            self.assertTrue(self.adapter.wait_closed(5))
            self.drain()
            self.assertIn('已取消', self.results[request, 'ai_model_test'].error)

    def test_parallel_probe_saves_only_final_current_results(self):
        from src.models.ai_diagnostics import ProviderProfile
        cli = self.root / 'fixture.exe'
        other_cli = self.root / 'alternate.exe'
        cli.touch()
        other_cli.touch()
        self.command('ai_model_zcode_path', '', str(cli))
        values = dict(name='原配置', provider='DeepSeek', base_url='https://models.example.invalid',
                      protocol='chat_completions', model='fixture', timeout='60', max_output='4096',
                      context_tokens='', source_ip='')
        view = self.command('ai_model_save', '', ProviderProfile(), True, values, 'fixture-key').payload
        for switch_account in (False, True):
            release = threading.Event()
            with patch('src.services.qt_model_settings.DiagnosticModelClient.test_connection',
                       return_value=('可自动诊断', '模拟通过')), patch(
                    'src.services.qt_model_settings.ZCodeClient.test_connection',
                    side_effect=lambda stop: ('可自动诊断', '模拟通过') if release.wait(8) else ('可问答', '等待超时')):
                request = self.adapter.submit('ai_model_test', '', view.profile, False, values, '')
                try:
                    self.wait_for(lambda: (request, 'ai_model_test_progress') in self.results)
                    if switch_account:
                        selected = self.command('ai_model_save', '', ProviderProfile(), True,
                                                dict(values, name='新配置'), 'other-key').payload
                    else:
                        saved = self.command('ai_model_open', '').payload
                        self.assertFalse(saved.profile.tested_fingerprint)
                        self.assertIn('未测试', saved.engine_results[0])
                        self.command('ai_model_zcode_path', '', str(other_cli))
                finally:
                    release.set()
                self.wait_for(lambda: (request, 'ai_model_test') in self.results)
                view = self.results[request, 'ai_model_test'].payload
                if switch_account:
                    self.assertEqual(view.profile, selected.profile)
                    self.assertIn('当前选择已变化', view.notice)
                    self.assertTrue(all('未测试' in row for row in view.engine_results))
                else:
                    self.assertTrue(view.profile.tested_fingerprint)
                    self.assertIn('已丢弃旧测试结果', view.notice)
                    self.assertIn('未测试', view.engine_results[1])

    def test_dual_engine_probe_requires_saved_account_key_for_both_engines(self):
        from src.models.ai_diagnostics import ProviderProfile

        project = self.command('create', self.root / 'independent', '本机模型').project_id
        cli, provider = self.root / 'fixture.exe', self.root / 'provider.json'
        cli.touch()
        provider.write_text('{"config":{"defaultModelSelection":{"modelId":"local-model"}}}')
        self.command('ai_model_zcode_path', project, str(cli))
        values = dict(name='项目模型', provider='DeepSeek', base_url='https://models.example.invalid',
                      protocol='chat_completions', model='project-model', timeout='60', max_output='4096',
                      context_tokens='', source_ip='')
        with patch('src.core.zcode_client.provider_file', return_value=provider), patch(
                'src.services.zcode_model_binding.provider_file', return_value=provider), patch(
                'src.services.qt_model_settings.ZCodeClient.test_connection', autospec=True,
                return_value=('可自动诊断', '模拟回执')) as probe:
            result = self.command('ai_model_test', project, ProviderProfile(), True, values, '').payload
            probe.assert_not_called()
            for engine in result.engine_results:
                self.assertIn('project-model', engine)
                self.assertIn('尚未配置密钥', engine)
            self.assertEqual(self.command('ai_model_open', project).payload.engine_results, result.engine_results)

    def test_monitor_learns_via_report_chat_then_reuses_method_in_second_project(self):
        from dataclasses import replace
        from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore
        from src.models.ai_diagnostics import ProviderProfile
        from src.services.ai_store import profile_fingerprint

        models = self.adapter._service.models
        profile = models.save_profile(ProviderProfile(model='learning-test'), 'fixture-key')
        profile = models.save_profile(replace(profile, capability='可自动诊断', tested_fingerprint=profile_fingerprint(profile)))
        self.command('ai_model_select', '', profile.id)
        for index in (1, 2):
            project = self.command('create', self.root / ('platform-' + str(index)), '平台项目' + str(index)).project_id
            context = self.adapter._context(project)
            ChannelConfigStore(context.config_dir / 'network_card_ip.ini').save([
                ChannelConfig('channel_1', enabled=True, serial_port='COM791', vlan_name='vlan101',
                              network_card_ip='192.0.2.1', device_manage_ip='192.0.2.2')])
            self.command('ai_chat_open', project)
            settings = self.command('ai_chat_monitor_settings', project).payload
            self.command('ai_chat_monitor_apply', project, settings['token'], (1,), ('power','telnet','wifi','ping'),
                         60, (), (), True, 'ask')
            diagnostic = self.adapter._ai_chats[project].diagnostic
            diagnostic.observe(dict(type='diagnostic_start', run_id='run-' + str(index),
                                    diagnostic_scope={'software_platform': 'openWRT', 'model': 'model-' + str(index)}))
            for cycle, matched in ((1, True), (2, False)):
                diagnostic.observe(dict(type='ra0_check', channel=1, cycle=cycle, check=1, expected='UP',
                    command='ifconfig ra0', output='ra0 UP' if matched else 'ra0: No such device', matched=matched))
            diagnostic.events.join()
            rid, _, report = diagnostic.store.reports()[0]
            if index == 2:
                self.assertEqual(report['incident']['method']['version'], 1)
                self.assertEqual(report['incident']['method']['rules'][0]['then'], ['串口现场'])
                self.assertNotIn('192.0.2.', str(report['incident']['method']))
                continue
            detail = self.command('ai_report_select', project, rid).payload
            self.assertTrue(detail.incident)
            view = self.command('ai_report_handoff', project, rid, detail.revision, '查看排查方法').payload
            sid = view.selected
            for command in ('整理排查方法', '如果接口缺失，先看串口现场', '回放排查方法', '确认启用方法'):
                self.command('ai_chat_send', project, sid, command)
            view = self.command('ai_report_handoff', project, rid, detail.revision).payload
            self.assertEqual(sid, view.selected)

    def test_project_snapshot_follows_confirmed_monitor_without_creating_an_assistant(self):
        from dataclasses import replace
        from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore
        from src.models.ai_diagnostics import ProviderProfile
        from src.services.ai_store import profile_fingerprint

        first, second = (self.command('create', self.root / key, key).project_id for key in ('first', 'second'))

        def assert_monitored(*expected, paused=''):
            self.command('refresh')
            self.assertEqual({p.project_id for p in self.projects if p.ai_monitor_enabled}, set(expected))
            for p in self.projects:
                self.assertEqual(p.ai_monitor_pause_reason, paused if p.project_id in expected else '')

        assert_monitored()
        self.assertFalse(self.adapter._ai_chats)
        models = self.adapter._service.models
        profile = models.save_profile(ProviderProfile(model='fixture'), 'fixture-key')
        profile = models.save_profile(replace(profile, capability='可自动诊断', tested_fingerprint=profile_fingerprint(profile)))
        self.command('ai_model_select', '', profile.id)
        enabled_projects = []
        for project in (first, second):
            context = self.adapter._context(project)
            ChannelConfigStore(context.config_dir / 'network_card_ip.ini').save([
                ChannelConfig('channel_1', enabled=True, serial_port='COM791', vlan_name='vlan101',
                              network_card_ip='192.0.2.1', device_manage_ip='192.0.2.2')])
            self.command('ai_chat_open', project)
            settings = self.command('ai_chat_monitor_settings', project).payload
            assert_monitored(*enabled_projects)
            self.command('ai_chat_monitor_apply', project, settings['token'], (1,), ('ping',), 60, (), (), True, 'ask')
            enabled_projects.append(project)
        assert_monitored(first, second)
        unverified = models.save_profile(ProviderProfile(model='unverified'), 'fixture-key')
        self.command('ai_model_select', '', unverified.id)
        diagnostic = self.adapter._ai_chats[first].diagnostic
        reason = diagnostic.monitor.pause_reason
        self.assertIn('未通过', reason)
        with patch.object(diagnostic.monitor, 'waiting_count') as approvals:
            assert_monitored(first, second, paused=reason)
            approvals.assert_not_called()
        self.command('ai_chat_monitor_off', first)
        assert_monitored(second, paused=reason)
        self.command('ai_model_select', '', profile.id)
        assert_monitored(second)
        self.command('ai_chat_monitor_off', second)
        assert_monitored()

    def test_armed_monitor_uses_verified_global_model_for_each_new_job(self):
        from dataclasses import replace
        from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore
        from src.models.ai_diagnostics import ProviderProfile
        from src.services.ai_store import profile_fingerprint

        project = self.command('create', self.root / 'monitor', '自动监控').project_id
        context = self.adapter._context(project)
        ChannelConfigStore(context.config_dir / 'network_card_ip.ini').save([
            ChannelConfig('channel_1', enabled=True, serial_port='COM791', vlan_name='vlan101',
                          network_card_ip='192.0.2.1', device_manage_ip='192.0.2.2')])
        models = self.adapter._service.models
        a, b = (models.save_profile(ProviderProfile(model=name), 'fixture-key') for name in ('model-a', 'model-b'))
        a = models.save_profile(replace(a, capability='可自动诊断', tested_fingerprint=profile_fingerprint(a)))
        self.command('ai_model_select', '', a.id)
        self.command('ai_chat_open', project)
        settings = self.command('ai_chat_monitor_settings', project).payload
        self.command('ai_chat_monitor_apply', project, settings['token'], (1,), ('ping',), 60, (), (), True, 'ask')
        diagnostic = self.adapter._ai_chats[project].diagnostic
        diagnostic.observe(dict(type='diagnostic_start', run_id='fixture-run'))
        diagnostic.events.join()
        started, release = threading.Event(), threading.Event()
        jobs = []

        def diagnose(job, key, stop, snapshot):
            jobs.append((job.profile.id, job.run_id, job.target.channel, key))
            if job.profile.id == a.id:
                started.set()
                release.wait(5)
                self.assertFalse(stop.is_set())

        with patch.object(diagnostic, '_diagnose', side_effect=diagnose):
            try:
                diagnostic.submit('第一次异常', 1, automatic=True)
                self.assertTrue(started.wait(3))
                self.command('ai_model_select', '', b.id)
                self.assertIn('未通过', diagnostic.monitor_status().pause_reason)
                with self.assertRaisesRegex(ValueError, '未通过'):
                    diagnostic.submit('尚未验证', 1, automatic=True)
                event = dict(type='diagnostic_event', run_id='fixture-run', channel=1, feature='ping',
                             stage='ping_probe', status='failed', cycle=1)
                diagnostic.observe(dict(event, event_id='paused'))
                diagnostic.events.join()
                self.assertNotIn((1, 'ping_probe', ''), diagnostic.trigger.states)
                b = models.save_profile(replace(b, capability='可自动诊断', tested_fingerprint=profile_fingerprint(b)))
                self.command('ai_model_select', '', b.id)
                self.assertEqual(diagnostic.monitor_status().pause_reason, '')
                diagnostic.observe(dict(event, event_id='resumed'))
                diagnostic.events.join()
                self.assertEqual(diagnostic.monitor.mode, 'ask')
                self.assertTrue(diagnostic.monitor_status().run_active)
            finally:
                release.set()
            diagnostic.jobs.join()
        self.assertEqual(jobs, [(a.id, 'fixture-run', 1, 'fixture-key'), (b.id, 'fixture-run', 1, 'fixture-key')])

    def configure_verified_zcode(self, cli):
        from src.models.ai_diagnostics import ProviderProfile
        account = self.adapter._service.models.save_profile(ProviderProfile(model='fixture'), 'fixture-key')
        self.command('ai_model_select', '', account.id)
        self.command('ai_model_zcode_path', '', str(cli))
        with patch('src.services.qt_model_settings.ZCodeClient.test_connection', return_value=('可自动诊断', 'fixture')):
            self.command('ai_model_zcode_test', '', str(cli))

    def test_natural_zcode_power_waits_for_async_chat_authorization(self):
        from dataclasses import asdict, replace
        from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore
        from src.core.zcode_client import make_profile
        from src.models.ai_diagnostics import ModelReply
        from src.models.qt_ai_chat import ChatAuthorizationReview
        from src.services.ai_store import profile_fingerprint

        project = self.command('create', self.root / 'zcode-business', '自然语言业务').project_id
        ctx = self.adapter._service.projects.opened[project]
        ChannelConfigStore(ctx.config_dir / 'network_card_ip.ini').save([
            ChannelConfig('channel_7', enabled=True, serial_port='COM797', vlan_name='vlan107',
                          network_card_ip='192.0.2.7', device_manage_ip='192.0.2.1')])
        cli = self.root / 'fixture.exe'
        cli.touch()
        provider = self.root / 'provider.json'
        provider.write_text('{"config":{"defaultModelSelection":{"modelId":"fixture"}}}')
        text = '请给 DUT07 上电'
        decision = dict(intent='switch', scope='device', channel=7, question=text, clarification='',
                        workflow='business', business_action='start', operation='power_on', arguments={})
        with patch('src.core.zcode_client.provider_file', return_value=provider), patch(
                'src.services.zcode_model_binding.provider_file', return_value=provider), patch(
                'src.core.zcode_client.ZCodeClient.complete', return_value=ModelReply(json.dumps(decision), [], [])) as model:
            self.configure_verified_zcode(cli)
            self.command('ai_chat_open', project)
            sid = self.command('ai_chat_new', project, 'zcode').payload.selected
            backend = self.adapter._ai_chats[project]
            self.command('ai_chat_send', project, sid, text)
            self.wait_for(lambda: backend._intent is None)
            review = self.command('ai_chat_poll', project).payload
            self.assertIsInstance(review, ChatAuthorizationReview)
            self.assertEqual(review.submitted, (sid, text))
            thread = next(row for row in backend.snapshot().sessions if row.identifier == sid)
            self.assertEqual(thread.task_and_status(), ('DUT07 · 上电', '等待通道授权'))
            self.assertEqual(review.settings['required_channels'], (7,))
            self.assertFalse(backend.store.actions(sid))
            model.assert_called_once()
            self.assertEqual(model.call_args.args[1], [])
            runtime = backend.conversation.execution.capabilities
            original = runtime.execute
            execute = Mock(return_value={'job_id': 'fake'})
            def admit(capability, *args):
                return execute(capability, *args) if capability == 'power.on' else original(capability, *args)
            with patch.object(runtime, 'execute', side_effect=admit):
                token = review.settings['token']
                self.command('ai_chat_monitor_apply', project, token, (7,), ('telnet',),
                             60, (), (), False, 'ask', 'zcode')
                self.wait_for(lambda: backend.store.actions(backend.selected, ('waiting_approval',)))
                action = backend.store.actions(backend.selected, ('waiting_approval',))[0]
                thread = next(row for row in backend.snapshot().sessions if row.identifier == sid)
                self.assertEqual(thread.task_and_status(), ('DUT07 · 上电', '等待操作员批准'))
                execute.assert_not_called()
                self.assertEqual(action['params'], {'channel_ids': [7]})
                backend.conversation.actions.decide(backend.selected, action['id'], action['fingerprint'], True)
                self.wait_for(lambda: backend.store.chat(backend.selected).get('native_job_id') == 'fake')
                execute.assert_called_once()
                self.command('ai_chat_monitor_apply', project, token, (7,), ('telnet',),
                             60, (), (), False, 'ask', 'zcode', expected_error=True)
                execute.assert_called_once()

    def test_zcode_session_uses_only_operator_confirmed_serial_target(self):
        from dataclasses import asdict, replace
        from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore
        from qt_serial_fakes import SerialHarness
        from src.core.zcode_client import make_profile
        from src.services.ai_store import profile_fingerprint

        project = self.command('create', self.root / 'serial', '模拟串口').project_id
        ctx = self.adapter._service.projects.opened[project]
        ChannelConfigStore(ctx.config_dir / 'network_card_ip.ini').save([
            ChannelConfig('channel_7', enabled=True, serial_port='COM797', vlan_name='vlan107',
                          network_card_ip='192.0.2.7', device_manage_ip='192.0.2.1')])
        cli = self.root / 'fixture.exe'
        cli.touch()
        provider = self.root / 'provider.json'
        provider.write_text('{"config":{"defaultModelSelection":{"modelId":"fixture"}}}')
        local_provider = patch('src.core.zcode_client.provider_file', return_value=provider)
        local_provider.start()
        self.addCleanup(local_provider.stop)
        binding_provider = patch('src.services.zcode_model_binding.provider_file', return_value=provider)
        binding_provider.start()
        self.addCleanup(binding_provider.stop)
        self.configure_verified_zcode(cli)
        fake = SerialHarness().start()
        self.addCleanup(fake.stop)
        self.command('ai_chat_open', project)
        sid = self.command('ai_chat_new', project, 'zcode').payload.selected
        settings = self.command('ai_chat_set_permission', project, '', 'ask').payload
        self.command('ai_chat_monitor_apply', project, settings['token'], (7,), ('telnet',),
                     60, (), (), False, 'ask', 'zcode')
        candidate_session, choices = self.command('ai_chat_commands', project, sid).payload
        self.assertEqual(candidate_session, sid)
        self.assertIn(('/串口', '/串口 <DUT> <文本>'), choices)
        self.assertTrue(any(template == '/业务 查询版本 <DUT>' for _, template in choices))
        self.assertFalse(fake.drivers)
        self.command('ai_chat_send', project, sid, '/串口 CH08 fixture', expected_error=True)
        rejected = self.command('ai_chat_send', project, sid, '/串口 CH07 fixture').payload
        self.command('ai_chat_operator_confirm', project, sid, rejected.token, False)
        self.assertFalse(fake.drivers)
        accepted = self.command('ai_chat_send', project, sid, '/串口 DUT07 fixture').payload
        self.assertIn('COM797', accepted.summary)
        view = self.command('ai_chat_open', project).payload
        self.assertEqual(view.operator_review, accepted)
        self.assertEqual(next(row.list_status for row in view.sessions if row.identifier == sid), '等待操作确认')
        self.command('ai_chat_operator_confirm', project, sid, rejected.token, True, expected_error=True)
        self.assertEqual(self.command('ai_chat_open', project).payload.operator_review, accepted)
        self.command('ai_chat_operator_confirm', project, sid, accepted.token, True)
        self.assertEqual(len(fake.drivers['COM797'].writes), 1)

        chat = self.adapter._ai_chats[project]
        revision = chat.access.permission_revision
        grant = self.command('ai_chat_set_permission', project, revision, 'full_access').payload
        full = self.command('ai_chat_monitor_apply', project, grant['token'], (7,), ('telnet',),
                            60, (), (), False, 'full_access', 'zcode').payload
        self.assertFalse(full.monitor_status.enabled)
        self.assertEqual(full.project_permission, 'full_access')
        self.command('ai_chat_set_permission', project, revision, 'ask', expected_error=True)
        send = '/执行业务 power.on {"channel_ids":[7]}'
        with patch.object(chat.access.execution.capabilities, 'execute', return_value={'job_id':'mock-job'}) as execute:
            self.command('ai_chat_send', project, sid, send)
            self.assertEqual(execute.call_count, 1)
            self.assertEqual(execute.call_args.args[2].grant_id, full.permission_revision)
            self.assertFalse(execute.call_args.args[2].approved)
        self.assertEqual(fake.drivers['COM797'].writes[0].rstrip(b'\r\n'), b'fixture')
        self.command('ai_chat_operator_confirm', project, sid, accepted.token, True, expected_error=True)
        self.assertEqual(len(fake.drivers['COM797'].writes), 1)

    def test_feishu_repair_refuses_busy_workspace_before_install(self):
        with patch('src.services.qt_feishu_repair.find_spec', return_value=None), \
                patch.object(self.adapter, '_feishu_repair_busy', return_value=True), \
                patch('src.services.feishu_dependency_repair.source_environment') as source_environment:
            rejected = self.command('feishu_repair_start', expected_error=True)
        self.assertIn('结束当前任务', rejected.error)
        source_environment.assert_not_called()
        self.assertFalse(self.adapter._service.maintenance.active)

    def test_platform_configuration_saves_with_original_stores_without_starting_transport(self):
        from src.services.message_push_config_service import MessagePushConfigService

        project = self.command('create', self.root / 'project', '接入测试项目').project_id
        context = self.adapter._service.projects.opened[project]
        push = MessagePushConfigService(context.config_dir / 'config.ini')
        fixture_secret = 'only-use-inside-the-test'
        webhook = 'https://oapi.dingtalk.com/robot/send?access_token=fixture'
        values = {
            'dingtalk': dict(client_id='fixture', client_secret=fixture_secret, robot_code='robot',
                            webhook=webhook, secret='signature', ai_card_template_id='template'),
            'feishu': dict(app_id='cli_fixture', app_secret=fixture_secret),
        }
        for kind, draft in values.items():
            with self.subTest(kind=kind):
                previous = self.command('platform_configuration_open', project, kind).payload
                pool = self.adapter._service.platforms[kind]
                with patch.object(pool, 'add') as connect:
                    reply = self.command('platform_configuration_save', project, kind,
                                         previous['revision'], draft).payload
                connect.assert_not_called()
                stored = self.adapter._service.platform_config(kind).load()
                secret_key = 'client_secret' if kind == 'dingtalk' else 'app_secret'
                self.assertEqual(stored[secret_key], fixture_secret)
                self.assertEqual(reply['values'][secret_key], '')
                self.assertFalse(stored['enabled'])
                self.assertNotIn(fixture_secret, str(reply))
                self.assertIn('已变化', self.command('platform_configuration_save', project, kind,
                    previous['revision'], draft, expected_error=True).error)
        self.assertEqual(push.load()['webhook'], webhook)
        self.assertTrue(next(row for row in self.projects if row.project_id == project).dirty)
        self.assertNotIn(fixture_secret, '\n'.join(entry.message for entry in self.logs))

    def test_upgrade_uses_saved_direct_switches_and_ignores_legacy_settings(self):
        import os
        from src.services.ai_project_store import project_directory
        from src.services.workspace_platforms import PooledLease
        from src.services.workspace_service import WorkspaceService

        class Transport:
            def __init__(self, *args, **kwargs):
                self.idle = False

            def start(self):
                pass

            def begin_close(self):
                self.idle = True

        def isolated_workspace(*args, **kwargs):
            service = WorkspaceService(*args, **kwargs)
            for pool in service.platforms.values():
                pool.transport_factory, pool.lease_factory = Transport, PooledLease
            return service

        self.close_adapter()
        with patch.dict(os.environ, LOCALAPPDATA=str(self.root / 'local'), LINECHECK_GATEWAY_SLOT='3',
                        DUTPILOT_PROJECT_PEERS='', LINECHECK_DISABLE_CAPABILITIES='0'):
            old = project_directory(SOURCE) / 'instance_startup.json'
            old.parent.mkdir(parents=True, exist_ok=True)
            directory = self.root / 'upgraded-workspace'
            self.results.clear()
            self.adapter = QtWorkspaceAdapter(SOURCE, directory=directory, service_factory=isolated_workspace)
            self.wait_for(lambda: (0, 'ready') in self.results)
            key = self.command('create', self.root / 'existing-project', '升级测试').project_id
            self.command('save', key)
            review = self.command('remote_scope_read').payload
            self.command('remote_scope_save', review.token, [key])
            feishu = self.adapter._service.platform_config('feishu')
            ding = self.adapter._service.platform_config('dingtalk')
            self.close_adapter()

            for saved, active in (('{"mode":"gateway","slot":3}', 'feishu'), ('{', 'dingtalk')):
                with self.subTest(active=active):
                    old.write_text(saved, encoding='utf-8')
                    feishu.save(dict(feishu.defaults(), app_id='cli_fixture', app_secret='fixture',
                                     corp='tenant', group='chat', group_enabled=active == 'feishu'))
                    ding.save(dict(ding.load(), client_id='client', client_secret='fixture', robot_code='robot',
                                   corp='tenant', group='chat', webhook='https://example.invalid/fixture',
                                   enabled=active == 'dingtalk'))
                    self.results.clear()
                    self.adapter = QtWorkspaceAdapter(SOURCE, directory=directory,
                        start_remote_access=True, service_factory=isolated_workspace)
                    try:
                        self.wait_for(lambda: (0, 'ready') in self.results)
                        service = self.adapter._service
                        self.assertIn(key, service.projects.opened)
                        self.assertIsNone(service.peer_runtime)
                        self.assertFalse(service.remote_access_error)
                        self.wait_for(lambda: service.platforms[active].transport is not None)
                        for name, pool in service.platforms.items():
                            self.assertEqual(pool.transport is not None, name == active)
                        self.assertEqual(old.read_text(encoding='utf-8'), saved)
                    finally:
                        self.close_adapter()

    def test_platform_configuration_refuses_save_while_project_route_failed(self):
        project = self.command('create', self.root / 'project', '接入测试项目').project_id
        self.adapter._service.remote_access_error = '项目路由配置无效'
        opened = self.command('platform_configuration_open', project, 'feishu').payload
        self.assertIn('项目路由', opened['blocked'])
        result = self.command('platform_configuration_save', project, 'feishu', opened['revision'],
                              dict(app_id='cli_fixture', app_secret='fixture'), expected_error=True)
        self.assertIn('项目路由', result.error)
        self.assertFalse(self.adapter._service.platform_config('feishu').path.exists())

    def test_platform_edit_reasons_distinguish_enabled_channels_from_disconnecting(self):
        from itertools import product
        from types import SimpleNamespace

        project = self.command('create', self.root / 'project', '平台开关').project_id
        service = self.adapter._service
        for kind in ('feishu', 'dingtalk'):
            store = service.platform_config(kind)
            settings = dict(store.load(), group='fixture-group', corp='tenant', group_name='测试群')
            if kind == 'feishu':
                settings.update(app_id='cli_fixture', app_secret='secret')
            else:
                settings.update(client_id='client', client_secret='secret', robot_code='fixture',
                                webhook='https://oapi.dingtalk.com/robot/send?access_token=fixture')
            pool = service.platforms[kind]
            transport = SimpleNamespace(idle=False)
            with patch.object(pool, 'transport', transport):
                combinations = product((False, True), repeat=3) if kind == 'feishu' else (
                    (False, False, False), (True, False, False))
                for group, private, push in combinations:
                    with self.subTest(kind=kind, group=group, private=private, push=push):
                        if kind == 'feishu':
                            settings.update(group_enabled=group, p2p_enabled=private, push_enabled=push)
                        else:
                            settings.update(enabled=group)
                        store.save(settings)
                        view = self.command('platform_configuration_open', project, kind).payload
                        self.assertTrue(view['bound'])
                        self.assertEqual(view['closing'], not (group or private or push))
                        self.assertIn('正在关闭' if view['closing'] else '请先停用', view['blocked'])
                        if view['closing']:
                            self.assertIsNone(self.command('platform_close_state', project, kind).payload)
                            transport.idle = True
                            refreshed = self.command('platform_close_state', project, kind).payload
                            self.assertFalse(refreshed['closing'])
                            self.assertFalse(refreshed['blocked'])
                            self.assertEqual(refreshed['revision'], view['revision'])
                            transport.idle = False
                        for title, active in (('群聊直连', group), ('单聊直连', private), ('挂测通知', push)):
                            self.assertEqual(title in view['blocked'], active)
                            if active:
                                self.assertIn(title + '已启用', view['connection'])
                        if kind == 'dingtalk':
                            self.assertNotIn('挂测通知', view['connection'])
                        for op, args in (('platform_binding_start', ()), ('platform_configuration_save', (view['values'],))):
                            result = self.command(op, project, kind, view['revision'], *args, expected_error=True)
                            self.assertIn(view['blocked'], result.error)

    def test_platform_binding_checks_the_candidate_and_leaves_direct_access_disabled(self):
        from test_dingtalk_remote import incoming as dingtalk_event
        from test_feishu_remote import incoming as feishu_event
        from src.services.workspace_platforms import PooledLease

        class Transport:
            def __init__(self, *args, **kwargs):
                self.idle = False

            def start(self):
                pass

            def begin_close(self):
                self.idle = True

        project = self.command('create', self.root / 'project', '绑定测试项目').project_id
        other = self.command('create', self.root / 'second', '另一项目').project_id
        values = {
            'dingtalk': dict(client_id='dt-fixture', client_secret='fixture-secret', robot_code='robot1',
                webhook='https://oapi.dingtalk.com/robot/send?access_token=fixture', secret='', ai_card_template_id=''),
            'feishu': dict(app_id='cli_app1', app_secret='fixture-secret'),
        }
        for kind, draft in values.items():
            with self.subTest(kind=kind):
                pool = self.adapter._service.platforms[kind]
                pool.transport_factory, pool.lease_factory = Transport, PooledLease
                loaded = self.command('platform_configuration_open', project, kind).payload
                saved = self.command('platform_configuration_save', project, kind, loaded['revision'], draft).payload
                binding = self.command('platform_binding_start', project, kind, saved['revision']).payload
                self.assertTrue(binding['code'])
                if kind == 'dingtalk':
                    pool.receive(dingtalk_event('绑定 ' + binding['code']))
                else:
                    pool.receive(feishu_event('绑定 ' + binding['code']), 'bot1')
                candidate = self.command('platform_binding_state', project, kind).payload['candidate']
                self.assertIsNotNone(candidate)
                self.command('platform_binding_confirm', other, kind, candidate, expected_error=True)
                self.command('platform_binding_confirm', project, kind, dict(candidate, group='other'), expected_error=True)
                store = self.adapter._service.platform_config(kind)
                self.assertEqual(store.load()['group'], '')
                self.command('platform_binding_confirm', project, kind, candidate)
                self.assertEqual(store.load()['group'], candidate['group'])
                self.assertFalse(store.load()['enabled'])
                self.assertTrue(pool.idle)
                self.command('platform_binding_confirm', project, kind, candidate, expected_error=True)

    def test_feishu_test_send_binds_saved_project_and_group_and_returns_the_worker_result(self):
        from src.services.feishu_notifications import FeishuNotificationService

        project = self.command('create', self.root / 'project', '通知项目').project_id
        context = self.adapter._service.projects.opened[project]
        (context.config_dir / 'test_project_config.ini').write_text('[project_info]\nproject_name=确认项目\n', encoding='utf-8')
        self.command('save', project)
        store = self.adapter._service.platform_config('feishu')
        store.save(dict(store.defaults(), app_id='cli_fixture', app_secret='fixture-secret',
                        group='confirmed-group', corp='tenant', group_name='群'))
        opened = self.command('platform_configuration_open', project, 'feishu').payload
        self.assertEqual(opened['trial'], dict(project='确认项目', group='confirmed-group'))
        api = Mock()

        def notifications(*args, **kwargs):
            return FeishuNotificationService(*args, **kwargs, api_factory=lambda *credentials: api)

        with patch('src.services.feishu_notifications.FeishuNotificationService', side_effect=notifications):
            self.command('platform_trial_start', project, 'feishu', opened['revision'],
                         dict(opened['trial'], group='other'), expected_error=True)
            api.send_text.assert_not_called()
            started = self.command('platform_trial_start', project, 'feishu', opened['revision'], opened['trial']).payload
            self.assertTrue(started['busy'])
            deadline = time.monotonic() + 5
            while True:
                status = self.command('platform_trial_state', project, 'feishu').payload
                if not status['busy'] or time.monotonic() >= deadline:
                    break
                time.sleep(.05)
            self.assertFalse(status['busy'])
        self.assertIn('飞书已接受', status['message'])
        api.send_text.assert_called_once()
        self.assertEqual(api.send_text.call_args.args[0], 'confirmed-group')
        self.assertIn('确认项目', api.send_text.call_args.args[1])

    def test_feishu_automatic_notifications_use_original_worker_and_stop_without_stopping_test(self):
        from src.services.feishu_notifications import FeishuNotificationService

        project = self.command('create', self.root / 'project', '通知项目').project_id
        context = self.adapter._service.projects.opened[project]
        (context.config_dir / 'test_project_config.ini').write_text(
            '[project_info]\nproject_name=确认项目\n', encoding='utf-8')
        self.command('save', project)
        store = self.adapter._service.platform_config('feishu')
        store.save(dict(store.defaults(), app_id='cli_fixture', app_secret='fixture-secret',
                        group='confirmed-group', corp='tenant', group_name='群'))
        execution = self.adapter._execution(context)
        event = dict(type='test_notification', id='automatic-event', channel=4, normal=True)
        api = Mock()
        peer = threading.Event()
        api.send_text.side_effect = lambda *arguments: peer.set()

        def notifications(*args, **kwargs):
            return FeishuNotificationService(*args, **kwargs, api_factory=lambda *credentials: api)

        with patch('src.services.qt_feishu_notifications.FeishuNotificationService', side_effect=notifications) as make:
            execution.observe_ai_event(event)
            make.assert_not_called()
            current = self.command('platform_configuration_open', project, 'feishu').payload
            current = self.command('platform_notifications_set', project, 'feishu', current['revision'], True).payload
            execution.observe_ai_event(event)
            self.assertTrue(peer.wait(3))
            current = self.command('platform_notifications_set', project, 'feishu', current['revision'], False).payload
            execution.observe_ai_event(dict(event, id='after-disable'))
            self.assertFalse(current['notifications_enabled'])
            self.assertFalse(execution.closing)
        api.send_text.assert_called_once()
        self.assertEqual(api.send_text.call_args.args[0], 'confirmed-group')
        self.assertIn('DUT04', api.send_text.call_args.args[1])

    def test_notification_retries_cancel_on_project_close_and_reimport_without_affecting_other_project(self):
        from src.core.feishu_network import FeishuNetworkError
        from src.services.feishu_remote_store import FeishuConfigStore
        from src.services.feishu_notification_network import read_settings

        workspace = self.adapter._service
        first, second = [self.command('create', self.root / name, name).project_id for name in ('alpha', 'beta')]
        store = workspace.platform_config('feishu')
        binding = dict(app_id='cli_fixture', app_secret='test-secret', group='confirmed-group', corp='tenant')
        store.save(dict(binding, push_revision=7, push_enabled=True))
        candidate = FeishuConfigStore(SOURCE, directory=workspace.directory / 'platforms/imported/copy')
        candidate.save(dict(binding, push_revision=6))
        (candidate.directory / 'source.json').write_text('{"name":"copy"}', encoding='utf-8')
        choice = self.command('imported_connection_choices').payload[0][0]
        def count():
            return read_settings(workspace, enumerate_adapters=False)['pending']

        with patch('src.core.feishu_network.DirectRequester.__call__',
                   side_effect=FeishuNetworkError('DNS 失败')) as request:
            for key in (first, second):
                context = workspace.projects.opened[key]
                (context.config_dir / 'test_project_config.ini').write_text(
                    '[project_info]\nproject_name=' + context.identity.name, encoding='utf-8')
                self.command('save', key)
                execution = self.adapter._execution(context)
                execution.observe_ai_event(dict(type='test_notification', id='notice-' + key, channel=1))
            self.wait_for(lambda: count() == 2)
            self.command('close', first)
            self.assertNotIn(first, workspace.projects.opened)
            self.assertEqual(count(), 1)
            self.assertFalse(execution.closing)
            self.assertTrue(execution.ready_to_close)
            self.assertEqual(self.command('imported_connection_select', choice).payload, '飞书')
            self.assertGreater(store.load()['push_revision'], 7)
            self.assertFalse(store.load()['push_enabled'])
            self.assertEqual(count(), 0)
            self.assertEqual(request.call_count, 2)

    def test_controlled_extension_review_binds_project_hash_and_local_decision(self):
        first = self.command('create', self.root / 'first', '原项目').project_id
        second = self.command('create', self.root / 'second', '其它项目').project_id
        path = self.root / 'extension.json'
        manifest = dict(id='fixture_extension', name='查询通道', version='1', description='模拟审阅',
                        target_capability='channels.list', input_schema=dict(type='object', additionalProperties=False),
                        arguments={}, bindings={}, allowed_channels=[1])
        path.write_text(json.dumps(manifest, ensure_ascii=False), encoding='utf-8')
        preview = self.command('extension_review', first, path).payload
        self.assertEqual(preview['review']['manifest'], manifest)
        self.assertFalse(self.command('extension_list', first).payload['rows'])
        self.command('extension_approve', second, preview['token'], expected_error=True)
        self.command('extension_cancel', first, preview['token'])
        self.command('extension_approve', first, preview['token'], expected_error=True)
        preview = self.command('extension_review', first, path).payload
        listed = self.command('extension_approve', first, preview['token']).payload
        row, = listed['rows']
        self.assertEqual(row['reviewed_sha256'], preview['review']['reviewed_sha256'])
        self.assertTrue(row['enabled'])
        self.command('extension_set_enabled', first, row['id'], 'wrong-version', False, expected_error=True)
        closed = self.command('extension_set_enabled', first, row['id'], row['reviewed_sha256'], False).payload
        self.assertFalse(closed['rows'][0]['enabled'])
        self.assertFalse(self.command('extension_list', second).payload['rows'])

    def test_direct_platform_enable_requires_current_local_scope_and_exact_sender_identity(self):
        from src.services.workspace_platforms import PooledLease
        from test_feishu_remote import incoming

        class Transport:
            def __init__(self, *args, **kwargs):
                self.idle = False

            def start(self):
                pass

            def begin_close(self):
                self.idle = True

        project = self.command('create', self.root / 'project', '远程访问项目').project_id
        other = self.command('create', self.root / 'other', '原授权外的项目').project_id
        store = self.adapter._service.platform_config('feishu')
        store.save(dict(store.defaults(), app_id='cli_fixture', app_secret='fixture-secret',
                        group='confirmed-group', corp='tenant', group_name='目标群'))
        pool = self.adapter._service.platforms['feishu']
        pool.transport_factory, pool.lease_factory = Transport, PooledLease
        opened = self.command('platform_configuration_open', project, 'feishu').payload
        rejected = self.command('platform_direct_set', project, 'feishu', opened['revision'],
                                'group', True, expected_error=True)
        self.assertIn('远程访问范围', rejected.error)
        self.assertIsNone(pool.transport)
        self.adapter._service.remote_projects.add(project)
        applied = self.command('platform_direct_set', project, 'feishu', opened['revision'],
                               'group', True).payload
        self.assertTrue(applied['direct']['group'])
        remote = self.adapter._direct_platforms
        source = dict(kind='feishu', robot='cli_fixture', corp='tenant',
                      chat_type='group', group='confirmed-group', sender='member')
        self.assertTrue(remote.authorized(project, source))
        self.assertFalse(remote.authorized(other, source))
        self.assertFalse(remote.authorized(project, dict(source, group='other')))
        self.assertFalse(remote.authorized(project, dict(source, sender='')))
        scope = remote.active[project, 'feishu'][1]
        route = threading.Event()

        def capture(*args, **kwargs):
            route.set()
            raise ValueError('模拟路由，不执行')

        with patch.object(scope, 'reply'), patch.object(scope.conversation.router, 'send', side_effect=capture) as dispatch:
            pool.receive(incoming('项目 ' + project + ' 查看状态', user='member', chat='confirmed-group',
                                  tenant='tenant', app='cli_fixture'), 'bot1')
            self.assertTrue(route.wait(3))
            dispatched = dispatch.call_args.kwargs['source']
            self.assertEqual(dispatched['group'], 'confirmed-group')
            self.assertEqual(dispatched['sender'], 'member')
            pool.receive(incoming('项目 ' + project + ' 查看状态', identifier='other-message',
                                  chat='not-bound', tenant='tenant', app='cli_fixture'), 'bot1')
            self.assertEqual(dispatch.call_count, 1)
        updated = self.command('platform_direct_set', project, 'feishu', applied['revision'],
                               'p2p', True).payload
        self.assertTrue(updated['direct']['group'])
        self.assertTrue(updated['direct']['p2p'])
        self.command('platform_direct_set', project, 'feishu', updated['revision'], 'p2p', False)
        self.assertTrue(remote.authorized(project, source))
        self.adapter._service.remote_projects.remove(project)
        self.assertFalse(remote.authorized(project, source))
        self.wait_for(lambda: scope.stop_event.is_set() and pool.idle)

        dingtalk = self.adapter._service.platform_config('dingtalk')
        dingtalk.save(dict(dingtalk.load(), client_id='client', client_secret='fixture-secret',
                           robot_code='robot', group='target', corp='corp', group_name='目标群',
                           webhook='https://oapi.dingtalk.com/robot/send?access_token=fixture'))
        dt_pool = self.adapter._service.platforms['dingtalk']
        dt_pool.transport_factory, dt_pool.lease_factory = Transport, PooledLease
        self.adapter._service.remote_projects.add(project)
        opened = self.command('platform_configuration_open', project, 'dingtalk').payload
        started = self.command('platform_direct_set', project, 'dingtalk', opened['revision'],
                               'group', True).payload
        principal = dict(kind='dingtalk', robot='robot', corp='corp', group='target', sender='member')
        self.assertTrue(remote.authorized(project, principal))
        self.assertFalse(remote.authorized(project, dict(principal, robot='unbound')))
        self.command('platform_direct_set', project, 'dingtalk', started['revision'], 'group', False)
        self.assertFalse(remote.authorized(project, principal))
        self.assertTrue(dt_pool.idle)

    def test_legacy_unbound_dut_from_creation_can_be_mapped_in_main_channel_editor(self):
        profile = {'test_type': 'service_aging', 'type_config': {'collectors': ['voice']},
                   'duts': [{'label': '旧样机', 'hardware_id': 'LAB-1'}]}
        created = self.command('wizard_create', self.root, '旧草稿恢复', profile).project_id
        view = self.command('wizard_profile_get', created).payload['profile']
        self.assertFalse(view.get('environment_channels'))
        editor = self.command('channels_editor_open', created).payload
        self.assertEqual(editor.values['unbound_duts'], [
            {'dut_id': view['duts'][0]['dut_id'], 'label': '旧样机'}])
        self.command('channels_editor_close', created, {'token': editor.token})

    def test_model_template_only_shares_versioned_defaults_with_independent_new_projects(self):
        profile = {'model': 'AX1', 'test_type': 'power_cycle', 'optional_steps': ['wan'],
                   'type_config': {'target_cycles': 500}, 'requirements': 'private notes',
                   'software_version': 'field-build', 'duts': [{'label': 'bench 3', 'hardware_id': 'unit-1'}]}
        project = self.command('create_typed', self.root / 'source', 'source', profile).project_id
        view = self.command('wizard_profile_get', project).payload
        revision = view['saved_revision']
        saved = self.command('wizard_preset_save', project, revision, 0).payload['presets']
        self.assertEqual(view['profile']['optional_steps'], ['wan'])
        defaults = dict(model='AX1', test_type='power_cycle', optional_steps=[], type_config={'target_cycles': 500})
        self.assertEqual(saved, [dict(defaults, version=1)])
        self.assertEqual(self.command('wizard_draft_get').payload['presets'], saved)
        self.command('wizard_preset_save', project, revision, 0, expected_error=True)
        independent = self.command('create_typed', self.root / 'new', 'new', defaults).project_id
        self.command('wizard_profile_save', project, dict(view['profile'], model='ax1',
                     type_config={'target_cycles': 300}), view['token'])
        self.command('wizard_preset_save', project, revision, 1, expected_error=True)
        self.command('save', project)
        self.command('wizard_preset_save', project, revision, 1, expected_error=True)
        current = self.command('wizard_profile_get', project).payload
        updated = self.command('wizard_preset_save', project, current['saved_revision'], 1).payload['presets']
        self.assertEqual([(r['model'], r['version'], r['type_config']) for r in updated],
                         [('ax1', 2, {'target_cycles': 300})])
        copy = self.command('wizard_profile_get', independent).payload['profile']
        self.assertEqual((copy['type_config'], copy['duts'], copy['software_version'], copy['requirements']),
                         ({'target_cycles': 500}, [], '', ''))
        catalog = self.root / 'workspace/project_model_presets.json'
        catalog.write_text('invalid', encoding='utf-8')
        damaged = self.command('wizard_profile_get', independent).payload
        self.assertEqual(damaged['profile'], copy)
        self.assertTrue(damaged['preset_error'])
        self.command('wizard_preset_save', project, current['saved_revision'], 2, expected_error=True)
        self.assertEqual(catalog.read_text(encoding='utf-8'), 'invalid')

    def test_corrupt_typed_history_is_scoped_to_one_project(self):
        broken = self.command('create_typed', self.root / 'broken', '业务老化', {
            'test_type': 'service_aging', 'duts': [], 'type_config': {'collectors': ['voice']},
        }).project_id
        other = self.command('create', self.root / 'other', '另一个项目').project_id
        context = self.adapter._service.projects.opened[broken]
        (context.history / 'service_aging.sqlite3').write_bytes(b'invalid sqlite file')
        self.command('refresh')
        projects = {project.project_id: project for project in self.projects}
        self.assertFalse(projects[broken].can_start)
        self.assertIn('读取失败', projects[broken].state_text)
        self.assertTrue(projects[other].can_start)

    def test_dut_offline_and_business_alarm_count_the_affected_device_once(self):
        from src.services.aging_observation_source import Observation
        from src.services.service_aging import ServiceAging
        profile = {'test_type': 'service_aging', 'duts': [{'label': 'A'}, {'label': 'B'}],
                   'type_config': {'collectors': ['dut_presence', 'iptv'], 'feed_collectors': ['dut_presence', 'iptv']}}
        identifier = self.command('create_typed', self.root / 'rack', '老化测试架', profile).project_id
        service = ServiceAging(self.adapter._service.projects.opened[identifier])
        plan = service.prepare()
        job = 'rack-run-01'
        service.history.begin(job, plan, 60)
        first, second = [dut['dut_id'] for dut in plan['duts']]
        def observe(dut, collector):
            event = Observation(identifier, job, dut, collector, collector, time.time(), 'abnormal', '隔离测试')
            service.history.observe(job, dut, collector, event.outcome, event.evidence, '',
                                    kind='sample', feed_event=event)
        observe(first, 'iptv')
        observe(first, 'dut_presence')
        self.command('refresh')
        self.assertEqual(self.projects[0].attention_count, 1)
        observe(second, 'dut_presence')
        self.command('refresh')
        self.assertEqual(self.projects[0].attention_count, 2)

    def test_peer_mode_delivers_version_through_project_chat_and_local_approval(self):
        from contextlib import ExitStack
        from dataclasses import replace
        import os
        import socket
        import secrets
        import uuid
        from types import SimpleNamespace
        from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore
        from src.models.ai_actions import ActionAssessment
        from src.models.ai_diagnostics import ModelReply, ProviderProfile
        from src.services.ai_store import profile_fingerprint
        from src.services.device_project_info_service import DeviceProjectInfo
        from src.services.remote_instance_identity import RemoteInstanceIdentity
        from src.core.project_peer_transport import ProjectPeerTransport
        from src.services.project_peer_router import ProjectPeerRouter
        from src.services.project_peer_runtime import PeerPlatforms
        from src.services.project_peer_store import PeerPlatformStore
        from src.services.workspace_gateway import WorkspaceGatewayBridge
        from test_remote_gateway import PRINCIPAL, SCOPES

        self.close_adapter()
        with ExitStack() as scope:
            path = self.root / 'peers.json'
            scope.enter_context(patch.dict(os.environ, LOCALAPPDATA=str(self.root / 'local'),
                DUTPILOT_PROJECT_PEERS=str(path), LINECHECK_GATEWAY_SLOT='4', LINECHECK_DISABLE_CAPABILITIES='0'))
            identity = RemoteInstanceIdentity(SOURCE, slot=1)
            with socket.socket() as probe:
                probe.bind(('127.0.0.1', 0))
                port = probe.getsockname()[1]
            peer_dir = self.root / 'second-instance'
            peer_dir.mkdir()
            peer = SimpleNamespace(directory=peer_dir, instance_id=str(uuid.uuid4()), run_id=str(uuid.uuid4()))
            empty = SimpleNamespace(remote_projects=set(), recent=[], projects=SimpleNamespace(opened={}))
            bridge = WorkspaceGatewayBridge(empty, peer, dict(scopes=SCOPES, channel_ids=[1], capability_ids=['device.version']))
            scope.callback(bridge.close)
            key = secrets.token_hex(32)
            scope.enter_context(patch.dict(os.environ, DUTPILOT_TEST_PEER_AB=key))
            links = {identity.instance_id: dict(host='127.0.0.1', port=port, key=key)}
            router = ProjectPeerRouter(peer, links, bridge, SCOPES, lambda line: None)
            scope.callback(router.close)
            link = ProjectPeerTransport(peer.instance_id, links, ('127.0.0.1', 0), vpn=False, dispatch=router.rpc)
            link.start()
            scope.callback(link.close)
            router.call_peer = link.call
            ledger = PeerPlatformStore(peer_dir / 'platform')
            scope.callback(ledger.close)
            ingress = PeerPlatforms(ledger, {}, router, lambda line: None)
            remote = dict(instance_id=peer.instance_id, host='127.0.0.1', port=link.port, key_env='DUTPILOT_TEST_PEER_AB')
            path.write_text(json.dumps(dict(instance_id=identity.instance_id, host='127.0.0.1', port=port,
                vpn=False, peers=[remote], platforms=['feishu'], scopes=SCOPES, channel_ids=[1],
                capability_ids=['device.version', 'project.configuration.read', 'onu.unregistered',
                                'onu.preview', 'onu.register'])), encoding='utf-8')
            identity.close()
            scope.enter_context(patch('src.services.project_peer_runtime.PeerPlatforms.start'))
            scope.enter_context(patch('src.services.workspace_service.WorkspaceService.platform_config',
                return_value=SimpleNamespace(load=lambda: dict(corp=PRINCIPAL.corp, group=PRINCIPAL.chat,
                                                              app_id=PRINCIPAL.robot, enabled=False))))
            query = scope.enter_context(patch('src.services.capability_device_services.query_device_project_info',
                return_value=DeviceProjectInfo('PEER-TEST-1', 'fixture', 'synthetic')))
            self.results.clear()
            self.adapter = QtWorkspaceAdapter(SOURCE, directory=self.root / 'workspace', start_remote_access=True)
            scope.callback(self.close_adapter)
            self.wait_for(lambda: (0, 'ready') in self.results)
            service = self.adapter._service
            runtime = service.peer_runtime
            self.assertIsNotNone(runtime, service.remote_access_error)
            result = self.command('create', self.root / 'peer-project', '项目A')
            project = result.project_id
            context = service.projects.opened[project]
            ChannelConfigStore(context.config_dir / 'network_card_ip.ini').save([
                ChannelConfig('channel_1', enabled=True, vlan_name='VLAN101', serial_port='COM701',
                              network_card_ip='192.0.2.11', device_manage_ip='192.0.2.1'),
                ChannelConfig('channel_2', enabled=True, vlan_name='VLAN102', serial_port='COM702',
                              network_card_ip='192.0.2.12', device_manage_ip='192.0.2.1')])
            from line_check_assistant.test_item_config_store import TestItemConfigStore
            settings = TestItemConfigStore(context.config_dir / 'test_project_config.ini')
            config = settings.load()
            settings.save(replace(config, telnet=replace(config.telnet, user='fixture-user', password='fixture-password')))
            from line_check_assistant.onu_registration_store import OnuRegistrationConfig, OnuRegistrationStore
            from src.models.onu_registration_models import DiscoveredOnu, OnuOperationResult
            from src.services.onu_registration_service import OnuRegistrationService
            OnuRegistrationStore(context.config_dir / 'onu_registration.ini').save(OnuRegistrationConfig(
                olt_family='C600', olt_ip='192.0.2.18', source_ip='192.0.2.12', username='fixture', password='fixture-password',
                c600_olt_ip='192.0.2.18', c600_source_ip='192.0.2.12', c600_username='fixture', c600_password='fixture-password'))
            self.command('save', project)
            profile = service.models.save_profile(ProviderProfile(model='fixture-peer', context_tokens=65536), 'test-key')
            self.command('ai_model_select', '', profile.id)
            service.models.save_profile(replace(profile, capability='可自动诊断', tested_fingerprint=profile_fingerprint(profile)))
            review = self.command('remote_scope_read').payload
            self.command('remote_scope_save', review.token, [project])
            chat = self.adapter._ai_chats[project]
            chat.diagnostic.client_factory = lambda *args: SimpleNamespace(
                complete=lambda history, tools, stop: ModelReply('模拟查询已完成', [], history), close=lambda: None)
            scope.enter_context(patch.object(chat.conversation, '_review_action',
                return_value=ActionAssessment('ordinary', '模拟版本查询')))
            ingress.receive(PRINCIPAL, 'version-1', '项目A 查询通道1版本')
            ingress.collect_results()
            runtime.platforms.collect_results()
            def pending():
                return next(((row['id'], act) for row in chat.store.chats()
                             for act in chat.store.actions(row['id'], ('waiting_approval',))), None)
            self.wait_for(pending)
            session, action = pending()
            self.assertEqual(chat.conversation.permissions.status(session)['mode'], 'ask')
            query.assert_not_called()
            self.command('ai_chat_select', project, session)
            self.command('ai_chat_decide', project, session, action['id'], action['fingerprint'], True)
            self.wait_for(lambda: query.called and session not in chat.conversation.running)
            runtime.platforms.receive(PRINCIPAL, 'version-1', '项目A 查询通道1版本')
            runtime.platforms.collect_results()
            self.assertTrue(any('PEER-TEST-1' in row[0] for row in runtime.store.db.execute('SELECT payload FROM replies')))
            self.assertFalse(router.deliveries())
            query.assert_called_once()
            ingress.receive(PRINCIPAL, 'read-project', '项目A 当前项目的环境配置有哪些？')
            def outcome(fragment):
                runtime.platforms.collect_results()
                ingress.collect_results()
                rows = [row[0] for row in runtime.store.db.execute('SELECT payload FROM replies')]
                return next((line for line in rows if fragment in line), '')
            self.wait_for(lambda: outcome('COM701'))
            self.assertNotIn('COM702', outcome('COM701'))
            ingress.receive(PRINCIPAL, 'save-denied', '项目A 保存当前项目')
            self.wait_for(lambda: outcome('未授权'))
            self.assertEqual(1, len(chat.capabilities.jobs.runtime_states()))
            query.assert_called_once()
            fake = Mock()
            from dataclasses import replace as with_id
            fake.resolve_preview_ids.side_effect = lambda connection, targets, start, stop: tuple(
                with_id(target, onu_id=target.onu_id or start) for target in targets)
            fake.build_preview.side_effect = OnuRegistrationService().build_preview
            fake.query_unregistered.return_value = OnuOperationResult(True, '发现', onus=(
                DiscoveredOnu('C600', 'gpon_olt-1/1/5', 'GPONA62D6F78', onu_interface='gpon_onu-1/1/5:3',
                              suggested_onu_id=3),))
            fake.register.return_value = OnuOperationResult(True, '模拟对等注册上线成功', output='private-olt-output')
            scope.enter_context(patch.object(chat.capabilities.onu, 'registration_factory', return_value=fake))
            ingress.receive(PRINCIPAL, 'peer-onu', '项目A ONU注册')
            approvals = []
            def registered():
                receipt = outcome('模拟对等注册上线成功')
                candidate = pending()
                if candidate:
                    sid, action = candidate
                    approvals.append(action['params']['capability_id'])
                    self.command('ai_chat_select', project, sid)
                    if approvals[-1] == 'onu.register':
                        fake.register.assert_not_called()
                        self.assertTrue(outcome('GPONA62D6F78'))
                    self.command('ai_chat_decide', project, sid, action['id'], action['fingerprint'], True)
                return receipt
            self.wait_for(registered)
            self.assertIn('onu.register', approvals)
            self.assertNotIn('private-olt-output', outcome('模拟对等注册上线成功'))
            ingress.receive(PRINCIPAL, 'peer-onu', '项目A ONU注册')
            ingress.collect_results()
            runtime.platforms.collect_results()
            fake.register.assert_called_once()
            fake.save_configuration.assert_not_called()

    def test_project_close_waits_for_peer_receipts_and_workbench_waits_for_client(self):
        from unittest.mock import Mock

        first = self.command('create', self.root / 'first', '第一项目').project_id
        second = self.command('create', self.root / 'second', '第二项目').project_id
        workspace = self.adapter._service
        preparing, release_receipt = threading.Event(), threading.Event()
        stopping, client_finished = threading.Event(), threading.Event()

        class Runtime:
            bridge = Mock()
            close = Mock()

            def begin_close(self):
                stopping.set()

            @property
            def idle(self):
                return client_finished.is_set()

        def prepare(key):
            if key == first:
                preparing.set()
                return release_receipt.is_set()
            return True

        gateway = Runtime()
        gateway.bridge.prepare_project_close.side_effect = prepare
        with patch.object(workspace, 'peer_runtime', gateway):
            try:
                request = self.adapter.submit('close', first)
                self.assertTrue(preparing.wait(2))
                scope = self.command('remote_scope_read').payload
                self.assertEqual({row[0] for row in scope.rows}, {first, second})
                self.assertNotIn((request, 'close'), self.results)
                gateway.bridge.detach.assert_not_called()
                release_receipt.set()
                self.wait_for(lambda: (request, 'close') in self.results)
                self.assertFalse(self.results[request, 'close'].error)
                gateway.bridge.detach.assert_called_once_with(first)

                self.adapter.begin_close()
                self.assertTrue(stopping.wait(2))
                self.assertIn(second, workspace.projects.opened)
                self.assertFalse(self.adapter.closed.is_set())
                gateway.close.assert_not_called()
                client_finished.set()
                self.assertTrue(self.adapter.wait_closed(5))
                gateway.bridge.detach.assert_called_with(second)
                gateway.close.assert_called_once()
                self.assertFalse(workspace.projects.opened)
            finally:
                release_receipt.set()
                client_finished.set()

    def test_remote_scope_save_rechecks_open_contexts_and_original_grants(self):
        from unittest.mock import Mock
        first = self.command('create', self.root / 'scope-a', '同名项目').project_id
        second = self.command('create', self.root / 'scope-b', '同名项目').project_id
        workspace = self.adapter._service
        workspace.set_remote_projects([first])
        review = self.command('remote_scope_read').payload
        self.command('close', second)
        self.command('open', self.root / 'scope-b')
        self.command('remote_scope_save', review.token, [second], expected_error=True)
        self.assertEqual(workspace.remote_projects, {first})
        review = self.command('remote_scope_read').payload
        workspace.set_remote_projects([])
        self.command('remote_scope_save', review.token, [second], expected_error=True)
        self.assertFalse(workspace.remote_projects)
        workspace.set_remote_projects([first])
        review = self.command('remote_scope_read').payload
        controller = Mock()
        with patch.dict(workspace.controllers, {first: controller}):
            self.command('remote_scope_save', review.token, [second])
        self.assertEqual([call.args for call in controller.conversation.router.cancel_platform.call_args_list],
                         [('dingtalk',), ('feishu',)])
        self.assertEqual(json.loads((workspace.directory / 'remote_projects.json').read_text(encoding='utf-8')), [second])
        self.command('remote_scope_save', review.token, [first], expected_error=True)
        self.assertEqual(workspace.remote_projects, {second})
        fresh = self.command('remote_scope_read').payload
        self.command('remote_scope_save', fresh.token, ['missing'], expected_error=True)
        self.assertEqual(workspace.remote_projects, {second})

    def test_window_placement_reads_old_state_merges_preferences_and_handles_write_failure(self):
        from src.models.qt_window_placement import WindowPlacement

        project = self.command('create', self.root / 'window-state', '布局项目').project_id
        other = self.command('create', self.root / 'window-state-other', '独立布局项目').project_id
        workspace = self.adapter._service
        serial = workspace.projects.opened[project].ui / 'serial.json'
        dut = workspace.projects.opened[project].ui / 'dut.json'
        serial.parent.mkdir(exist_ok=True)
        raw_serial = dict(geometry='1050x680+80+90', log_dir=str(self.root), unrelated='fixture')
        raw_dut = dict(window_size=dict(width=920, height=630),
                       current_status_heights=dict(telnet=9, wan='99', voice='broken', future='keep'))
        serial.write_text(json.dumps(raw_serial), encoding='utf-8')
        dut.write_text(json.dumps(raw_dut), encoding='utf-8')
        self.assertEqual(self.command('serial_show', project).payload['placement'], WindowPlacement(1050, 680, 80, 90, True))
        legacy_dut = self.command('dut_show', project).payload
        self.assertEqual(legacy_dut['placement'], WindowPlacement(920, 630))
        self.assertEqual(legacy_dut['status_heights'], dict(telnet=9, wan=16, voice=4))
        self.assertIsNone(self.command('serial_show', other).payload['placement'])
        self.assertIsNone(self.command('dut_show', other).payload['placement'])
        with self.adapter.lock:
            self.adapter.remember_window_placement(project, 'serial', WindowPlacement(790, 490, 30, 40))
            self.adapter.remember_window_placement(project, 'serial', WindowPlacement(800, 500, -35, 50))
            self.adapter.remember_window_placement(project, 'dut', WindowPlacement(745, 485, 60, 70))
        self.assertEqual(self.command('serial_show', project).payload['placement'], WindowPlacement(800, 500, -35, 50))
        self.assertEqual(self.command('dut_show', project).payload['placement'], WindowPlacement(745, 485))
        self.assertEqual(json.loads(serial.read_text(encoding='utf-8')), dict(raw_serial,
            qt_geometry=dict(width=800, height=500, x=-35, y=50)))
        self.assertEqual(json.loads(dut.read_text(encoding='utf-8')), dict(raw_dut, window_size=dict(width=745, height=485)))
        with self.adapter.lock:
            self.adapter.remember_window_placement(project, 'dut', status_heights={'telnet': 6})
            self.adapter.remember_window_placement(project, 'dut', status_heights={'wifi_2g': -5, 'wifi_5g': 7})
        self.assertEqual(self.command('dut_show', project).payload['status_heights'],
                         dict(telnet=6, wan=16, wifi_2g=2, wifi_5g=7, voice=4))
        state = json.loads(dut.read_text(encoding='utf-8'))
        self.assertEqual(state['window_size'], dict(width=745, height=485))
        self.assertEqual(state['current_status_heights']['future'], 'keep')
        self.assertEqual(self.command('dut_show', other).payload['status_heights'], {})
        with patch('src.services.qt_window_state.atomic_json', side_effect=PermissionError):
            self.adapter.remember_window_placement(project, 'dut', WindowPlacement(755, 495))
            self.command('close', project)
        self.assertNotIn(project, workspace.projects.opened)
        self.assertEqual(json.loads(dut.read_text(encoding='utf-8'))['window_size'], dict(width=745, height=485))
        self.assertTrue(any(row.level == 'WARN' and '窗口状态保存失败' in row.message for row in self.logs))

    def test_module_sizes_share_the_tk_file_and_save_only_the_current_project(self):
        from src.models.qt_window_placement import WindowPlacement
        from src.ui.window_size_state import load_module_window_size, save_module_window_size

        directory = self.root / 'legacy-window-size'
        project = self.command('create', directory, '原项目').project_id
        other = self.command('create', self.root / 'other-window-size', '其它项目').project_id
        self.command('close', project)
        state = directory / 'data/ui/module_windows.json'
        state.parent.mkdir(exist_ok=True)
        state.write_text(json.dumps({'window_sizes': {'future': {'width': 400, 'height': 300},
            'test_item_config': {'width': 875, 'height': 610, 'screen_width': 0, 'screen_height': 1080},
            'sample_upgrade': {'width': 'broken', 'height': 600}}, 'reserved': True}), encoding='utf-8')
        options = dict(default_width=760, default_height=440, min_width=560, min_height=300)
        self.assertTrue(save_module_window_size(state, 'power_test_channel_history', 823, 491, **options))
        self.assertEqual(self.command('open', directory).project_id, project)
        placement = self.adapter.module_window_placement
        self.assertEqual(placement(project, 'power_test_channel_history'), WindowPlacement(823, 491))
        self.assertEqual(placement(project, 'test_item_config'), WindowPlacement(875, 610))
        self.assertIsNone(placement(project, 'sample_upgrade'))
        self.assertIsNone(placement(other, 'power_test_channel_history'))

        self.adapter.remember_window_placement(project, 'power_test_channel_history', WindowPlacement(801, 501, 80, 70))
        self.assertEqual(placement(project, 'power_test_channel_history').width, 801)
        self.adapter.remember_window_placement(project, 'pipeline', WindowPlacement(924, 600))
        environment = WindowPlacement(905, 616, reference_size=(1920, 1040))
        self.adapter.remember_window_placement(project, 'channel_configuration', environment)
        self.command('close', project)
        self.assertIsNone(placement(project, 'pipeline'))
        self.adapter.remember_window_placement(project, 'pipeline', WindowPlacement(888, 500))
        payload = json.loads(state.read_text(encoding='utf-8'))
        self.assertEqual(payload['window_sizes']['pipeline'], {'width': 924, 'height': 600})
        self.assertEqual(payload['window_sizes']['power_test_channel_history'], {'width': 801, 'height': 501})
        self.assertEqual(payload['window_sizes']['channel_configuration'],
                         dict(width=905, height=616, screen_width=1920, screen_height=1040))
        self.assertEqual(payload['window_sizes']['future'], {'width': 400, 'height': 300})
        self.assertTrue(payload['reserved'])
        self.assertFalse((self.root / 'other-window-size/data/ui/module_windows.json').exists())
        self.assertEqual(load_module_window_size(state, 'power_test_channel_history',
            screen_width=1920, screen_height=1080, **options), (801, 501))
        self.command('open', directory)
        self.assertEqual(placement(project, 'pipeline'), WindowPlacement(924, 600))
        self.assertEqual(placement(project, 'channel_configuration'), environment)
        self.assertIsNone(placement(other, 'channel_configuration'))

    def test_health_tracks_actual_log_failure_and_recovery_separately_from_task_logs(self):
        status = self.adapter.health_snapshot()
        self.assertIsNone(status.task_log_at)
        self.assertIsNone(status.inventory_check)
        self.adapter._emit('普通工作区记录')
        self.assertIsNone(self.adapter.health_snapshot().task_log_at)
        task_log = LogView('09:10:11', 'INFO', 'p1', '工程', '测试任务记录', 'job-1')
        self.assertTrue(self.adapter._log_writer.flush())
        with patch.object(Path, 'open', side_effect=PermissionError('synthetic write denial')):
            self.adapter._record(task_log)
            self.assertTrue(self.adapter._log_writer.flush())
        failed = self.adapter.health_snapshot()
        self.assertIsNotNone(failed.task_log_at)
        self.assertFalse(failed.log_write[1])
        self.assertEqual(failed.log_write_failures, 1)
        self.drain()
        self.assertTrue(any(log.level == 'ERROR' and 'PermissionError' in log.message for log in self.logs))
        self.adapter._emit('写入恢复')
        self.assertTrue(self.adapter._log_writer.flush())
        recovered = self.adapter.health_snapshot()
        self.assertTrue(recovered.log_write[1])
        self.assertEqual(recovered.log_write_failures, 1)
        self.assertEqual(recovered.task_log_at, failed.task_log_at)
        path = self.root / 'workspace' / 'workspace.log'
        self.assertIn('写入恢复', path.read_text(encoding='utf-8'))
        self.assertNotIn('测试任务记录', path.read_text(encoding='utf-8'))

    def test_update_worker_can_log_after_business_close_and_window_waits_for_disk(self):
        from src.services.workspace_event_log import read_workspace_events
        self.adapter.begin_close(update_logs_pending=True)
        self.assertTrue(self.adapter.wait_closed())
        service = self.adapter._service
        writer = self.adapter._log_writer
        self.assertEqual(service.emit, self.adapter._emit)
        self.assertIsNotNone(service.resources.recovery_context)
        self.assertTrue(callable(writer.report))
        self.assertTrue(callable(writer.associate))
        entered, release = threading.Event(), threading.Event()
        write = self.adapter._log_writer._write_text
        def slow(batch):
            entered.set()
            release.wait(5)
            write(batch)
        with patch.object(self.adapter._log_writer, '_write_text', side_effect=slow):
            try:
                self.adapter.record_update_log('更新取消末条原文')
                self.assertTrue(entered.wait(2))
                self.assertFalse(self.adapter.finish_log_close())
                self.assertEqual(service.emit, self.adapter._emit)
                self.assertTrue(callable(writer.associate))
                self.assertEqual(self.adapter.health_snapshot().log_write_failures, 0)
            finally:
                release.set()
                self.adapter._log_writer.close()
        self.assertTrue(self.adapter.finish_log_close())
        self.assertEqual(read_workspace_events(self.root / 'workspace')[0]['message'], '更新取消末条原文')
        self.assertIn('更新取消末条原文', (self.root / 'workspace/workspace.log').read_text(encoding='utf-8'))
        self.assertIsNone(writer.report)
        self.assertIsNone(writer.associate)
        self.assertIsNone(service.resources.recovery_context)
        self.assertNotEqual(service.emit, self.adapter._emit)
        self.assertTrue(self.adapter.finish_log_close())
        self.adapter.begin_close()
        self.assertTrue(self.adapter.wait_closed())

    def test_display_backlog_limits_preserve_the_workspace_file(self):
        self.drain()
        before = self.adapter.health_snapshot().logs_omitted
        for number in range(510):
            self.adapter._emit(f'合成积压记录 #{number:03d}')
        self.assertEqual(self.adapter.health_snapshot().logs_omitted - before, 10)
        _, rows, _ = self.adapter.take_updates()
        self.assertEqual(len(rows), 500)
        self.assertTrue(rows[0].message.endswith('#010'))
        self.assertTrue(rows[-1].message.endswith('#509'))
        self.adapter._emit('大' * (128 * 1024 + 1))
        self.assertEqual(self.adapter.take_updates()[1], ())
        self.assertEqual(self.adapter.health_snapshot().logs_omitted - before, 11)
        self.assertTrue(self.adapter._log_writer.flush())
        contents = (self.root / 'workspace' / 'workspace.log').read_text(encoding='utf-8')
        self.assertEqual(contents.count('合成积压记录 #'), 510)
        self.assertIn('大' * (128 * 1024 + 1), contents)

    def test_dut_log_projection_preserves_archive_and_physical_outputs(self):
        from dataclasses import replace
        from src.ui.qt.log_presentation import project_live_log

        self.adapter._display_log = project_live_log
        self.drain()
        prefix = '[业务任务 67d12ef2][pipeline] '
        old = prefix + '[旧工具Logs][INFO] '
        power = prefix + '[执行开关机测试] '
        pairs = [
            (old + '*******通道 【3】 开始第1次测试*******', old + '******* DUT03 开始第1次测试 *******'),
            (power + '下发程控电源指令：项目 CH01：COM102，CH1，上电', power + '下发程控电源指令：DUT01：COM102，CH1，上电'),
            (power + '下发程控电源指令：项目 CH02：COM102，CH2，上电', power + '下发程控电源指令：DUT02：COM102，CH2，上电'),
            (power + '下发程控电源指令：项目 CH03：COM104，CH10，上电', power + '下发程控电源指令：DUT03：COM104，CH10，上电'),
            (old + '2026-11-28 13:39:10.000000: 通道3下挂的设备在第1次测试时正常', old + '2026-11-28 13:39:10.000000: DUT03 下挂的设备在第1次测试时正常'),
            (old + '通道 16 第 2 次连接telnet 失败，等待10s再连接一次', old + 'DUT16 第 2 次连接telnet 失败，等待10s再连接一次'),
            (old + '通道 3 执行指令：echo CH10 通道3，验证失败', old + 'DUT03 执行指令：echo CH10 通道3，验证失败'),
            (old + 'test在通道3:执行错误时发生异常: timeout', old + 'test在DUT03:执行错误时发生异常: timeout'),
            (old + '[WiFi测试] 通道3 第1轮 WiFi信息：SSID=CH03，密码=通道=[1, 3]', old + '[WiFi测试] DUT03 第1轮 WiFi信息：SSID=CH03，密码=通道=[1, 3]'),
            (power + '程控电源映射 CH03→COM104/CH10、CH01→COM102/CH1；', power + '程控电源映射 DUT03→COM104/CH10、DUT01→COM102/CH1；'),
            (power + '启动旧 Start All 无GUI业务：通信=Telnet，电源映射=CH03→COM104/CH10，通道=[3]，循环=10次', power + '启动旧 Start All 无GUI业务：通信=Telnet，电源映射=DUT03→COM104/CH10，通道=DUT03，循环=10次'),
            (power + '程控电源已下电：项目 CH03→COM104/CH10、项目 CH01→COM102/CH1', power + '程控电源已下电：DUT03→COM104/CH10、DUT01→COM102/CH1'),
            (power + '初始化仅断电已勾选通道：[1, 3]。', power + '初始化仅断电已勾选通道：DUT01、DUT03。'),
            ('[Qt通道续跑] 已确认 CH03，原批次结束后单通道续跑', '[Qt通道续跑] 已确认 DUT03，原批次结束后单通道续跑'),
            ('[批次结果] 已打开 CH03 的批次文件：CH03.log', '[批次结果] 已打开 DUT03 的批次文件：CH03.log'),
        ]
        unchanged = [power + '下发程控电源指令：COM104，CH10，上电',
                     power + '程控电源 COM104 通道 10 操作:上电',
                     power + 'COM104 CH03 已占用', old + '通道 17 登录失败',
                     old + '通道 0 登录失败', old + '通道 100 登录失败',
                     '设备输出：CH03 通道3', '通道3 是用户输入的原文']
        pairs.extend((message, message) for message in unchanged)
        base = LogView('13:38:54', 'ERROR', 'project-fixture', 'NP7287XGS', '', 'job-fixture', 3,
                       dut_id='original-id', step='pipeline', job_id='job-fixture', batch_id='batch-fixture')
        for original, expected in pairs:
            with self.subTest(original=original):
                entry = replace(base, message=original)
                self.assertEqual(project_live_log(entry), replace(entry, message=expected))
                self.assertEqual(project_live_log(project_live_log(entry)), replace(entry, message=expected))
                self.adapter._record(entry)
        raw = replace(base, raw=True, message=pairs[0][0])
        self.assertIs(project_live_log(raw), raw)
        _, shown, _ = self.adapter.take_updates()
        self.assertEqual([entry.message for entry in shown], [expected for _, expected in pairs])
        self.assertTrue(self.adapter._log_writer.flush())
        archive = (self.root / 'workspace' / 'workspace.log').read_text(encoding='utf-8')
        for original, expected in pairs:
            self.assertIn(original, archive)
            if original != expected:
                self.assertNotIn(expected, archive)

    def test_ai_log_projection_preserves_archive_and_does_not_displace_live_alerts(self):
        from src.ui.qt.log_presentation import project_live_log
        from test_main_log_filter import ai_json, ai_recorded_run

        self.adapter._display_log = project_live_log
        self.drain()
        omitted = self.adapter.health_snapshot().logs_omitted
        raw = ai_recorded_run()
        noise = '[AI对话] 会话12345678模型请求成功'
        unknown = ai_json('操作12345678结束', dict(action_state='unknown', stdout='需人工核对的原始输出'))
        broken = '[AI对话] 操作12345678结束：{后端新格式'
        ordinary = '[旧工具Logs][INFO] ' + noise
        explicit = LogView('09:10:12', 'ERROR', 'project-fixture', '合成项目', noise, 'job-a', 7)

        for message in (*raw, unknown, broken, ordinary, *(noise,) * 550):
            self.adapter._record(LogView('09:10:12', 'INFO', 'project-fixture', '合成项目', message, 'job-a', 7))
        self.adapter._record(explicit)
        _, displayed, _ = self.adapter.take_updates()
        self.assertEqual([row.level for row in displayed], ['INFO', 'INFO', 'WARN', 'INFO', 'INFO', 'ERROR'])
        self.assertIn('开始排查（已入队）', displayed[0].message)
        self.assertIn('本轮结束', displayed[1].message)
        self.assertIn('结果待核实', displayed[2].message)
        self.assertNotIn('需人工核对的原始输出', displayed[2].message)
        self.assertEqual(displayed[3].message, broken)
        self.assertEqual(displayed[4].message, ordinary)
        self.assertEqual(displayed[5], explicit)
        self.assertTrue(all((entry.project_id, entry.run_id, entry.channel) == ('project-fixture', 'job-a', 7)
                            for entry in displayed))
        status = self.adapter.health_snapshot()
        self.assertEqual(status.logs_omitted, omitted)
        self.assertIsNotNone(status.task_log_at)
        self.assertTrue(self.adapter._log_writer.flush())
        contents = (self.root / 'workspace/workspace.log').read_text(encoding='utf-8')
        for message in (*raw, unknown, broken, ordinary):
            self.assertIn(message, contents)
        self.assertGreaterEqual(contents.count(noise), 551)

    def test_concurrent_log_burst_keeps_every_record_on_disk_with_bounded_handoff(self):
        from concurrent.futures import ThreadPoolExecutor

        self.drain()
        before = self.adapter.health_snapshot()
        path = self.root / 'workspace' / 'workspace.log'
        self.assertTrue(self.adapter._log_writer.flush())
        previous_length = len(path.read_text(encoding='utf-8')) if path.exists() else 0
        producers, count = 4, 1500

        def write(producer):
            for number in range(count):
                self.adapter._record(LogView('09:10:11', 'INFO', f'p{producer}', f'合成项目 {producer}',
                                             f'合成压力记录 {number:04d}', f'job-{producer}', producer + 1))

        with ThreadPoolExecutor(max_workers=producers) as pool:
            results = [pool.submit(write, producer) for producer in range(producers)]
            for result in results:
                result.result(timeout=25)
        self.assertTrue(self.adapter._log_writer.flush())
        _, rows, _ = self.adapter.take_updates()
        health = self.adapter.health_snapshot()
        self.assertEqual(len(rows), 500)
        self.assertEqual(health.logs_omitted - before.logs_omitted, producers * count - len(rows))
        self.assertEqual(health.log_write_failures, before.log_write_failures)
        self.assertTrue(health.log_write[1])
        self.assertTrue(all(row.channel == int(row.project_id[1:]) + 1 for row in rows))
        self.assertTrue(all(row.run_id == 'job-' + row.project_id[1:] for row in rows))

        self.adapter.begin_close()
        self.assertTrue(self.adapter.wait_closed(5))
        contents = path.read_text(encoding='utf-8')[previous_length:].splitlines()
        burst = [line for line in contents if '合成压力记录' in line]
        self.assertEqual(len(burst), producers * count)
        for producer in range(producers):
            prefix = f'09:10:11 [p{producer}] 合成压力记录 '
            self.assertEqual([line for line in burst if line.startswith(prefix)],
                             [prefix + f'{number:04d}' for number in range(count)])

    def test_model_configuration_shares_workspace_selection_and_keeps_secrets_local(self):
        from src.services.ai_case_store import open_shared_cases

        project = self.command('create', self.root / 'models-a', '模型项目 A').project_id
        other = self.command('create', self.root / 'models-b', '模型项目 B').project_id
        with patch('src.services.ai_project_store.default_ai_data_dir', return_value=self.root / 'legacy-ai'), \
                patch('src.services.ai_case_store.open_shared_cases',
                   side_effect=lambda emit: open_shared_cases(emit, root=self.root / 'case-fixture')):
            initial = self.command('ai_model_open', project).payload
            self.assertTrue(initial.draft)
            self.assertEqual(initial.profile.timeout, 60)
            args = dict(name='模拟账号', provider='DeepSeek', base_url='https://models.example.invalid/v1/',
                        protocol='chat_completions', model='model-fixture', timeout='65', max_output='1024',
                        context_tokens='8192', source_ip='192.0.2.19')
            secret = 'temporary-synthetic-key-test'
            stored = self.command('ai_model_save', project, initial.profile, True, args, secret).payload
            self.assertEqual(stored.profile.base_url, 'https://models.example.invalid/v1')
            self.assertEqual(stored.context_tokens, 8192)
            self.assertNotIn(secret, repr(stored))
            models = self.adapter._service.models
            self.assertEqual(models.key(stored.profile), secret)
            with models.lock:
                credential, = models.db.execute('SELECT credential FROM profiles').fetchone()
            self.assertNotIn(secret.encode(), credential)

            shared = self.command('ai_model_open', other).payload
            self.assertEqual(shared.profiles, (stored.profile,))
            original = self.adapter._models().store(None)
            self.assertEqual(original.setting('selected_profile'), stored.profile.id)
            self.assertEqual(shared.profile, stored.profile)
            updated = self.command('ai_model_save', project, stored.profile, False, dict(args, name='更新账号'), '').payload
            self.assertEqual(models.key(updated.profile), secret)
            self.command('ai_model_delete', other, stored.profile, expected_error=True)
            self.assertEqual(models.profiles(), [updated.profile])
            self.command('ai_model_delete', project, updated.profile)
            self.assertFalse(models.profiles())
            self.assertFalse(any(secret in entry.message for entry in self.logs))

    def test_local_chat_reuses_project_history_and_cancels_before_store_close(self):
        from dataclasses import asdict, replace
        from functools import partial
        from src.core.ai_client import DiagnosticModelClient
        from src.models.ai_diagnostics import ProviderProfile
        from src.services.ai_case_store import open_shared_cases
        from src.services.ai_diagnostic_service import AiDiagnosticService
        from src.services.ai_store import profile_fingerprint

        started, stopping, release = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(release.set)

        class Client(DiagnosticModelClient):
            from qt_execution_fakes import continue_chat_intent as complete

            def complete_stream(self, history, tools, stop, on_text=None):
                if tools:
                    raise AssertionError('ordinary question and answer must not receive tools')
                on_text('模型回复草稿')
                started.set()
                if not stop.wait(6):
                    raise AssertionError('close did not cancel the original conversation')
                stopping.set()
                release.wait(6)
                raise InterruptedError('模拟取消')

        first = self.command('create', self.root / 'local-chat-a', '会话项目 A').project_id
        second = self.command('create', self.root / 'local-chat-b', '会话项目 B').project_id
        workspace = self.adapter._service
        with patch('src.services.ai_project_store.default_ai_data_dir', return_value=self.root / 'legacy-chat'), \
                patch('src.services.ai_case_store.open_shared_cases',
                      side_effect=lambda emit: open_shared_cases(emit, root=self.root / 'chat-case-fixture')), \
                patch('src.services.qt_ai_chat.AiDiagnosticService', side_effect=partial(AiDiagnosticService, client_factory=Client)):
            self.command('ai_chat_open', first)
            profile = workspace.models.save_profile(ProviderProfile(model='fixture-chat', context_tokens=32768), 'chat-fixture-key')
            self.command('ai_model_select', '', profile.id)
            profile = workspace.models.save_profile(replace(profile, capability='可自动诊断',
                tested_fingerprint=profile_fingerprint(profile)))
            fixture = self.adapter._model_settings.stores[first]
            fixture.create_chat(dict(id='old-pc-fixture', created='2026-10-01T08:00:00', title='历史电脑会话', run_id='',
                scope='pc', target=None, profile=asdict(profile), status='可继续', settings={}, pending=None))
            self.command('ai_chat_open', first)
            legacy = self.command('ai_chat_select', first, 'old-pc-fixture').payload
            self.assertFalse(legacy.writable)
            fixture.update_chat(legacy.selected, permission_mode='full_access')
            permission = self.command('ai_chat_permissions', first, legacy.selected).payload
            self.assertEqual(permission, (legacy.selected, '完全访问', '帮我批准', False))
            self.assertEqual(fixture.chat(legacy.selected)['permission_mode'], 'full_access')
            self.command('ai_chat_permissions', second, legacy.selected, expected_error=True)
            conversation = self.adapter._ai_chats[first].conversation
            self.assertEqual(self.command('ai_chat_review', first, legacy.selected).payload, (legacy.selected, None))
            pending = dict(session_id=legacy.selected, id='review-a', fingerprint='fixture-fingerprint')
            with patch.object(conversation.actions, 'pending', return_value=pending), \
                    patch.object(conversation.actions, 'decide') as decide:
                self.command('ai_chat_decide', first, legacy.selected, 'review-a', 'old-fingerprint', True,
                             expected_error=True)
                decide.assert_not_called()
                self.command('ai_chat_decide', first, legacy.selected, 'review-a', 'fixture-fingerprint', False)
                decide.assert_called_once_with(legacy.selected, 'review-a', 'fixture-fingerprint', False)
            self.assertFalse(self.adapter._ai_chats[first].conversation.permissions.grants)
            self.command('ai_chat_send', first, legacy.selected, '不应派发', expected_error=True)
            self.assertFalse(started.is_set())

            view = self.command('ai_chat_new', first).payload
            selected = view.selected
            self.command('ai_chat_permissions', first, legacy.selected, expected_error=True)
            self.assertTrue(view.writable)
            self.assertEqual(fixture.chat(selected)['profile']['id'], profile.id)
            self.assertEqual(self.command('ai_chat_open', second).payload.sessions, ())
            self.command('ai_chat_select', second, selected, expected_error=True)
            self.command('ai_chat_rename', first, selected, '研发回归')
            data = self.root / 'evidence-fixture.txt'
            data.write_text('测试导入原文', encoding='utf-8')
            self.command('ai_chat_import', first, selected, data)
            self.assertIn('测试导入原文', self.command('ai_chat_evidence', first, selected).payload[0][2])
            self.command('ai_chat_send', first, selected, '合成问题')
            try:
                self.assertTrue(started.wait(3))
                view = self.command('ai_chat_poll', first).payload
                self.assertEqual(view.draft, '模型回复草稿')
                self.command('ai_chat_delete', first, selected, expected_error=True)
                close_request = self.adapter.submit('close', first)
                self.assertTrue(stopping.wait(3))
                self.assertIn(first, workspace.projects.opened)
                self.assertIn('合成问题', repr(fixture.chat_items(selected)))
                self.assertNotIn((close_request, 'close'), self.results)
            finally:
                release.set()
            self.wait_for(lambda: (close_request, 'close') in self.results and
                          first not in {project.project_id for project in self.projects})
            self.assertFalse(self.results[close_request, 'close'].error)
            self.command('open', self.root / 'local-chat-a')
            restored = self.command('ai_chat_open', first).payload
            self.assertEqual(restored.selected, selected)
            self.assertIn('研发回归', {item.title for item in restored.sessions})
            self.assertTrue(any('回复未完成' in message.text for message in restored.messages))
            fixture = self.adapter._model_settings.stores[first]
            fixture.append_chat(selected, {'role': 'system', 'kind': 'error', 'text': '分页之外的实际状态'})
            fixture.append_chat(selected, {'role': 'system', 'kind': 'context', 'text': '上下文容量：只显示在容量区'})
            for number in range(121):
                fixture.append_chat(selected, {'role': 'user', 'text': f'分页消息 {number}'})
            newest = self.command('ai_chat_page', first, selected, None).payload
            self.assertIsNone(newest.page_cursor)
            self.assertEqual(newest.latest_status.text, '分页之外的实际状态')
            self.assertEqual([message.text for message in newest.messages],
                             [f'分页消息 {number}' for number in range(1, 121)])
            older = self.command('ai_chat_page', first, selected, newest.next_cursor).payload
            self.assertEqual(older.page_cursor, newest.next_cursor)
            self.assertEqual(older.messages[-1].text, '分页消息 0')
            self.assertIsNone(older.next_cursor)
            reopened = self.command('ai_chat_open', first).payload
            self.assertIsNone(reopened.page_cursor)
            self.assertEqual(reopened.messages, newest.messages)
            self.assertTrue(data.is_file())
            self.command('ai_chat_delete', first, selected)
            self.assertTrue(data.is_file())

    def test_ai_session_manager_rejects_cross_project_and_busy_batches_and_deletes_related_records(self):
        from dataclasses import asdict
        from src.models.ai_diagnostics import ProviderProfile
        from src.services.ai_case_store import open_shared_cases

        project = self.command('create', self.root / 'chat-manage', '会话管理项目').project_id
        other = self.command('create', self.root / 'chat-other', '独立会话项目').project_id
        workspace = self.adapter._service
        with patch('src.services.ai_project_store.default_ai_data_dir', return_value=self.root / 'legacy-manage'), \
                patch('src.services.ai_case_store.open_shared_cases',
                      side_effect=lambda emit: open_shared_cases(emit, root=self.root / 'manager-cases')):
            profile = workspace.models.save_profile(ProviderProfile(model='manage-fixture'), 'synthetic-manager-key')
            self.command('ai_model_select', '', profile.id)
            self.command('ai_chat_open', project)
            self.command('ai_chat_open', other)
            chosen = self.command('ai_chat_new', project).payload.selected
            foreign = self.command('ai_chat_new', other).payload.selected
            chat = self.adapter._ai_chats[project]
            store = chat.store
            common = dict(created='2026-10-05T08:00:00', run_id='fixture', target=None,
                          profile=asdict(profile), status='可继续')
            store.create_chat(dict(common, id='batch-parent', title='旧批量会话', batch_children={'1': 'batch-child'}))
            store.create_chat(dict(common, id='batch-child', title='内部记录', batch_parent='batch-parent'))
            other_local = 'older-session'
            store.create_chat(dict(common, id=other_local, title='另一条历史'))
            store.add_chat_evidence('batch-child', {'source': 'fixture', 'text': '合成子会话证据', 'run_id': 'fixture'})
            store.save_report('manager-report-fixture', dict(report='保留报告'))
            for number in range(121):
                store.append_chat(chosen, {'role': 'user', 'text': f'保留消息 {number}'})
            newest = self.command('ai_chat_page', project, chosen, None).payload
            page = self.command('ai_chat_page', project, chosen, newest.next_cursor).payload
            for invalid in (foreign, 'batch-child'):
                self.command('ai_chat_delete_many', project, (other_local, invalid), expected_error=True)
                self.assertEqual(store.chat(other_local)['title'], '另一条历史')
            with chat.conversation.lock:
                chat.conversation.executors['batch-child'] = object()
            try:
                view = self.command('ai_chat_manage', project).payload
                self.assertNotIn('batch-child', {row.identifier for row in view.sessions})
                self.assertTrue(next(row.busy for row in view.sessions if row.identifier == 'batch-parent'))
                result = self.command('ai_chat_delete_many', project, (other_local, 'batch-parent'), expected_error=True)
                self.assertIn('本次全部会话均未删除', result.error)
                self.assertEqual(store.chat(other_local)['title'], '另一条历史')
            finally:
                with chat.conversation.lock:
                    chat.conversation.executors.pop('batch-child')
            view = self.command('ai_chat_delete_many', project, (other_local, 'batch-parent')).payload
            self.assertEqual(view.deleted, 3)
            self.assertEqual(view.selected, chosen)
            self.assertEqual((view.messages, view.next_cursor), (page.messages, page.next_cursor))
            self.assertEqual([row['id'] for row in store.chats()], [chosen])
            self.assertEqual(store.chat_evidence('batch-child'), [])
            self.assertEqual(store.report('manager-report-fixture')['report'], '保留报告')
            self.assertEqual(self.command('ai_chat_manage', other).payload.selected, foreign)
            self.command('close', project)
            self.wait_for(lambda: project not in workspace.projects.opened)
            self.command('open', self.root / 'chat-manage')
            restored = self.command('ai_chat_open', project).payload
            self.assertEqual([row.identifier for row in restored.sessions], [chosen])

    def test_ai_reports_reuse_project_store_and_reject_a_busy_deletion_batch(self):
        from src.services.ai_case_store import open_shared_cases

        first = self.command('create', self.root / 'reports-a', '报告项目 A').project_id
        second = self.command('create', self.root / 'reports-b', '报告项目 B').project_id
        with patch('src.services.ai_project_store.default_ai_data_dir', return_value=self.root / 'legacy-reports'), \
                patch('src.services.ai_case_store.open_shared_cases',
                      side_effect=lambda emit: open_shared_cases(emit, root=self.root / 'report-case-fixture')):
            for identifier in (first, second):
                self.command('ai_chat_open', identifier)
            stores = self.adapter._model_settings.stores
            store = stores[first]
            payload = dict(report='## 原报告', evidence='[{"tool":"合成探测","evidence":"结果"}]\n原始日志尾部',
                           channel=3, question='报告标题', status='完成')
            store.save_report('report-a', payload)
            store.save_report('report-busy', dict(payload, report='生成中'))
            stores[second].save_report('report-a', dict(payload, report='另一个项目'))
            stores[second].save_report('other-only', payload)
            store.create_chat(dict(id='linked-chat', created='2026-11-20T08:00:00', source_report_id='report-a', status='可继续'))
            store.add_chat_evidence('linked-chat', dict(source='fixture', text='留存材料', run_id='fixture-run'))
            diagnostic = self.adapter._ai_chats[first].diagnostic
            entry = ('report-busy', 3, threading.Event())
            with diagnostic.lock:
                diagnostic.stops.add(entry)
            try:
                view = self.command('ai_report_open', first, 'report-a').payload
                self.assertEqual({row.identifier: row.busy for row in view.rows},
                                 {'report-a': False, 'report-busy': True})
                self.assertEqual(view.detail.analysis, '## 原报告')
                self.assertIn('原始日志尾部', view.detail.evidence)
                self.command('ai_report_select', first, 'other-only', expected_error=True)
                self.command('ai_report_rename', first, 'report-a', '本地显示标题')
                self.assertEqual(store.report('report-a'), payload)
                self.assertEqual(stores[second].record_titles('report'), {})
                self.command('ai_report_delete', first, 'report-a', ('report-a', 'report-busy'), expected_error=True)
                self.assertEqual(len(store.reports()), 2)
            finally:
                with diagnostic.lock:
                    diagnostic.stops.discard(entry)
            self.assertEqual(store.record_titles('report'), {'report-a': '本地显示标题'})
            view = self.command('ai_report_delete', first, 'report-a', ('report-a', 'report-busy')).payload
            self.assertEqual(view.deleted, 2)
            self.assertIsNone(view.detail)
            self.assertEqual(store.chat('linked-chat')['source_report_id'], 'report-a')
            self.assertEqual(store.chat_evidence('linked-chat')[0]['text'], '留存材料')
            self.assertEqual(stores[second].report('report-a')['report'], '另一个项目')

    def test_ai_case_edits_reuse_shared_store_and_preserve_version_protection(self):
        from src.services.ai_case_store import open_shared_cases

        first = self.command('create', self.root / 'case-a', '案例项目 A').project_id
        second = self.command('create', self.root / 'case-b', '案例项目 B').project_id
        with patch('src.services.ai_project_store.default_ai_data_dir', return_value=self.root / 'legacy-cases'), \
                patch('src.services.ai_case_store.open_shared_cases',
                      side_effect=lambda emit: open_shared_cases(emit, root=self.root / 'shared-cases')):
            for identifier in (first, second):
                self.command('ai_chat_open', identifier)
            stores = self.adapter._model_settings.stores
            report = {'report': '未核实的模型假设'}
            stores[first].save_report('case-source', report)
            self.command('ai_case_from_report', second, 'case-source', expected_error=True)
            draft = self.command('ai_case_from_report', first, 'case-source').payload
            self.assertEqual((draft.selected, draft.report_id, draft.rows), (None, 'case-source', ()))
            fields = ('合成案例', '复核原因', '调整后复测', '通过', '测试设备')
            self.command('ai_case_save', first, None, None, draft.report_id, fields[:-1] + ('',), expected_error=True)
            self.assertEqual(stores[first].cases(include_inactive=True), [])
            view = self.command('ai_case_save', first, None, None, draft.report_id, fields).payload
            original, = view.rows
            self.assertEqual(original.identifier, view.selected)
            self.assertEqual(original.report_id, 'case-source')
            self.assertTrue(original.active)
            other = self.command('ai_case_open', second, None, '').payload
            self.assertEqual(other.rows, (original,))
            revision = fields[:-1] + ('设备版本 V2',)
            view = self.command('ai_case_save', second, original.identifier, original.version, original.report_id, revision).payload
            current, = view.rows
            self.assertEqual(current.version, original.version + 1)
            self.assertEqual(current.fields, revision)
            self.command('ai_case_toggle', first, original.identifier, original.version, expected_error=True)
            self.command('ai_case_delete', first, original.identifier, None, expected_error=True)
            latest = self.command('ai_case_toggle', first, current.identifier, current.version).payload.rows[0]
            self.assertFalse(latest.active)
            self.assertEqual(stores[second].cases(), [])
            snapshot = stores[first].case_store.snapshot()['cases'][0]
            self.assertEqual(len(snapshot['revisions']), 2)
            self.assertEqual(snapshot['report_id'], 'case-source')
            self.command('ai_case_delete', first, latest.identifier, latest.version)
            self.assertEqual(stores[second].cases(include_inactive=True), [])
            self.assertEqual(stores[second].case_store.import_snapshot({'schema_version': 1, 'cases': [snapshot]}), 0)
            self.assertEqual(stores[first].report('case-source'), report)

    def test_report_handoff_freezes_reviewed_report_and_legacy_target(self):
        from dataclasses import asdict, replace
        from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore
        from src.models.ai_diagnostics import DiagnosticTarget, ProviderProfile
        from src.services.ai_case_store import open_shared_cases

        first = self.command('create', self.root / 'handoff-a', '报告接手 A').project_id
        second = self.command('create', self.root / 'handoff-b', '报告接手 B').project_id
        with patch('src.services.ai_project_store.default_ai_data_dir', return_value=self.root / 'legacy-handoff'), \
                patch('src.services.ai_case_store.open_shared_cases',
                      side_effect=lambda emit: open_shared_cases(emit, root=self.root / 'handoff-case-fixture')), \
                patch('src.services.ai_conversation_service.AiConversationService.send', side_effect=AssertionError('handoff must not send')) as send, \
                patch('src.services.ai_diagnostic_service.AiDiagnosticService.submit', side_effect=AssertionError('handoff must not collect')) as collect:
            work = self.adapter._service
            profile = work.models.save_profile(ProviderProfile(model='handoff-fixture'), 'synthetic-fixture-key')
            self.command('ai_model_select', '', profile.id)
            for identifier in (first, second):
                self.command('ai_chat_open', identifier)
            stores = self.adapter._model_settings.stores
            store = stores[first]
            channel = ChannelConfig('channel_7', vlan_name='vlan107', network_card_ip='192.0.2.100', device_manage_ip='192.0.2.1')
            config = ChannelConfigStore(work.projects.opened[first].config_dir / 'network_card_ip.ini')
            config.save([channel, ChannelConfig('channel_8', vlan_name='vlan108')])
            original = DiagnosticTarget(7, 'vlan142', 'COM42', '192.0.2.101', '192.0.2.2')
            store.save_report('snap', dict(report='原目标结论', target=asdict(original), channel=7, run_id='original-run'))
            detail = self.command('ai_report_select', first, 'snap').payload
            self.command('ai_report_handoff', second, detail.identifier, detail.revision, expected_error=True)
            view = self.command('ai_report_handoff', first, detail.identifier, detail.revision).payload
            session = store.chat(view.selected)
            self.assertEqual(session['target'], asdict(original))
            self.assertEqual(session['run_id'], 'original-run')
            self.assertTrue(view.writable and view.history_analysis)
            self.assertIn('原目标结论', store.chat_evidence(view.selected)[0]['text'])

            store.save_report('legacy', dict(report='旧报告原文', channel=7))
            detail = self.command('ai_report_select', first, 'legacy').payload
            args = (first, detail.identifier, detail.revision)
            preview = self.command('ai_report_handoff', *args).payload
            self.assertIn('COM7', preview.target)
            self.command('ai_report_handoff_finish', second, preview.token, True, expected_error=True)
            self.assertIsNone(self.command('ai_report_handoff_finish', first, preview.token, False).payload)
            self.command('ai_report_handoff_finish', first, preview.token, True, expected_error=True)
            preview = self.command('ai_report_handoff', *args).payload
            config.save([replace(channel, device_manage_ip='192.0.2.9')])
            self.command('ai_report_handoff_finish', first, preview.token, True, expected_error=True)
            config.save([channel])
            preview = self.command('ai_report_handoff', *args).payload
            store.save_report('legacy', dict(report='确认期间改写', channel=7))
            self.command('ai_report_handoff_finish', first, preview.token, True, expected_error=True)
            self.command('ai_report_handoff', *args, expected_error=True)
            detail = self.command('ai_report_select', first, 'legacy').payload
            preview = self.command('ai_report_handoff', first, detail.identifier, detail.revision).payload
            view = self.command('ai_report_handoff_finish', first, preview.token, True).payload
            legacy = store.chat(view.selected)
            self.assertEqual(legacy['run_id'], 'historical:legacy')
            self.assertEqual((legacy['source_report_id'], legacy['target']['host']), ('legacy', channel.device_manage_ip))
            self.assertEqual(len(store.chats()), 2)
            self.assertEqual(stores[second].chats(), [])
            self.assertFalse(self.adapter._ai_chats[first].conversation.permissions.grants)
            config.save([replace(channel, enabled=False)])
            self.command('ai_report_handoff', first, detail.identifier, detail.revision, expected_error=True)
            send.assert_not_called()
            collect.assert_not_called()

    def test_qt_active_diagnostics_and_serial_batch_use_confirmed_project_targets(self):
        from contextlib import ExitStack
        from dataclasses import replace
        from functools import partial
        from qt_execution_fakes import continue_chat_intent
        from qt_serial_fakes import SerialHarness
        from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore
        from src.core.ai_client import DiagnosticModelClient
        from src.models.ai_diagnostics import ModelReply, ProviderProfile
        from src.services.ai_case_store import open_shared_cases
        from src.services.ai_diagnostic_service import AiDiagnosticService
        from src.services.ai_store import profile_fingerprint

        observations, queries, probes, monitor_calls = [], [], [], []
        pause_probe = threading.Event()
        blocked = threading.Event()
        failed_channels = set()
        class Client(DiagnosticModelClient):
            def complete(self, history, tools, stop):
                instructions = history[0]['content']
                if '只分解多样机任务' in instructions:
                    stage = dict(scope='device', select='all', instruction='读取系统状态', read_only=True, probe='none')
                    return ModelReply(json.dumps({'stages': [stage]}), [], history)
                if '只汇总本次多样机任务结果' in instructions:
                    return ModelReply('模拟跨通道汇总', [], history)
                if '自动监控' not in instructions:
                    return continue_chat_intent(self, history, tools, stop)
                monitor_calls.append({tool['name'] for tool in tools})
                calls = [] if len(monitor_calls) > 1 else [
                    dict(id='monitor-state', name='read_dut_state', arguments={'category': 'system'})]
                return ModelReply('模拟监控报告', calls, history)

            def complete_stream(self, history, tools, stop, on_text=None):
                observations.append({tool['name'] for tool in tools})
                calls = [] if getattr(self, 'queried', False) else [
                    dict(id='read-state', name='read_dut_state', arguments={'category': 'system'})]
                self.queried = True
                return ModelReply('模拟完成' if not calls else '', calls, history)

        def ping(target, settings, path, stop, emit, busy):
            self.assertFalse(stop.is_set() or busy(target))
            probes.append((target.channel, path))
            if pause_probe.is_set():
                blocked.set()
                if not stop.wait(5):
                    raise AssertionError('模拟探测未收到停止')
                raise InterruptedError('模拟探测已停止')
            return {'result': {'ok': target.channel not in failed_channels}}

        with ExitStack() as stack:
            stack.enter_context(patch('src.services.ai_project_store.default_ai_data_dir', return_value=self.root / 'models'))
            stack.enter_context(patch('src.services.ai_case_store.open_shared_cases',
                side_effect=lambda emit: open_shared_cases(emit, root=self.root / 'cases')))
            stack.enter_context(patch('src.services.qt_ai_chat.AiDiagnosticService',
                side_effect=partial(AiDiagnosticService, client_factory=Client)))
            physical = stack.enter_context(patch('serial.Serial', side_effect=AssertionError('physical COM')))
            external = stack.enter_context(patch('socket.socket.connect', side_effect=AssertionError('external connection')))
            harness = SerialHarness().start()
            stack.callback(harness.stop)
            project = self.command('create', self.root / 'diagnostics', '诊断专项').project_id
            service = self.adapter._service
            ctx = service.projects.opened[project]
            config = ChannelConfigStore(ctx.config_dir / 'network_card_ip.ini')
            rows = [ChannelConfig('channel_' + str(n), enabled=True, serial_port='COM79' + str(n),
                        vlan_name='vlan10' + str(n), network_card_ip='192.0.2.' + str(n),
                        device_manage_ip='192.0.2.1') for n in (7, 9)]
            config.save(rows)
            profile = service.models.save_profile(ProviderProfile(model='fixture', context_tokens=65536), 'fixture-key')
            self.command('ai_model_select', '', profile.id)
            service.models.save_profile(replace(profile, capability='可自动诊断', tested_fingerprint=profile_fingerprint(profile)))
            self.command('ai_chat_open', project)
            origin = self.command('ai_chat_new', project).payload.selected
            chat = self.adapter._ai_chats[project]
            saved = dict(threshold=1, channels=[7, 9], features=['ping'], cooldown=45,
                         keywords=['超时'], error_codes=['123'])
            chat.diagnostic.store.set_setting('trigger_policy', saved)
            policy = ((7, 9), ('ping',), 45, ('超时',), ('123',), True, 'ask')
            view = self.command('ai_chat_monitor_settings', project).payload
            self.assertEqual(view['policy'], {k: v for k, v in saved.items() if k != 'threshold'})
            config.save(rows[:1])
            self.command('ai_chat_monitor_apply', project, view['token'], *policy, expected_error=True)
            self.assertFalse(chat.diagnostic.trigger.enabled)
            config.save(rows)
            view = self.command('ai_chat_monitor_settings', project).payload
            self.command('ai_chat_monitor_apply', project, view['token'], *policy)
            self.assertTrue(chat.diagnostic.trigger.enabled)
            persisted = chat.diagnostic.store.setting('trigger_policy')
            self.assertNotIn('threshold', persisted)
            for key in ('channels', 'features', 'cooldown', 'keywords', 'error_codes'):
                self.assertEqual(persisted[key], saved[key])
            self.assertFalse(chat.access.permission_revision)
            self.assertEqual(chat.access.permission_mode, 'auto_review')
            grant = self.command('ai_chat_set_permission', project, '', 'ask').payload
            self.command('ai_chat_monitor_apply', project, grant['token'], (7, 9), ('ping',),
                         60, (), (), False, 'ask')
            self.assertTrue(chat.diagnostic.trigger.enabled)
            revision = chat.access.permission_revision
            self.command('ai_chat_monitor_off', project)
            self.assertFalse(chat.diagnostic.trigger.enabled)
            self.assertEqual(chat.access.permission_revision, revision)
            self.assertTrue(chat.access.active(chat.handoff._target(7)))
            view = self.command('ai_chat_monitor_settings', project).payload
            self.command('ai_chat_monitor_apply', project, view['token'], *policy)
            self.assertEqual(chat.access.permission_revision, revision)
            from src.models.capabilities import CapabilityAuthority, CapabilityError
            remote = CapabilityAuthority('model', 'session', 'test', (7, 9), source='local', approved=True)
            with self.assertRaises(CapabilityError) as denied:
                chat.access.execution.capabilities.execute('diagnostics.qt.configure',
                    dict(token=view['token'], channel_ids=[7, 9], features=['ping'],
                         cooldown=60, keywords=[], codes=[], monitor=True, permission='ask'), remote)
            self.assertEqual(denied.exception.code, 'source_forbidden')
            self.assertEqual(chat.diagnostic.trigger.policy.channels, (7, 9))
            self.assertNotIn('run_dut_command', {tool['name'] for tool in chat.diagnostic.monitor.tools()})

            target = chat.handoff._target(7)
            session, release, stop = chat.access.acquire_serial(target, threading.Event())
            try:
                self.assertTrue(chat.access.execution.manager.control_owner(target.port))
                self.assertFalse(stop.is_set())
            finally:
                release()
            self.assertFalse(chat.access.execution.manager.control_owner(target.port))
            from src.core.ai_debug_transport import DiagnosticTransport
            from test_ai_debug import Session
            from qt_execution_fakes import install_native_fixture_locks
            install_native_fixture_locks(self)
            initialize = DiagnosticTransport.__init__
            def initialize_transport(transport, target, *args, **kwargs):
                class SyntheticDevice(Session):
                    def send_line(self, command, sensitive=False):
                        queries.append((target.channel, command))
                        super().send_line(command, sensitive)
                def connect_device(**connection):
                    self.assertEqual((connection['bind_ip'], connection['device_host']), (target.bind_ip, target.host))
                    return SyntheticDevice()
                initialize(transport, target, *args, telnet_factory=connect_device, **kwargs)
            stack.enter_context(patch.object(DiagnosticTransport, '__init__', initialize_transport))
            selected = self.command('ai_chat_send', project, origin, '切换到通道7').payload.selected
            self.command('ai_chat_send', project, selected, '读取设备系统状态')
            self.wait_for(lambda: chat.store.actions(chat.selected, ('waiting_approval',)))
            pending = self.command('ai_chat_open', project).payload.session_approval
            self.assertEqual(queries, [])
            self.command('ai_chat_set_permission', project, chat.access.permission_revision, 'full_access', expected_error=True)
            self.command('ai_chat_decide', project, selected, pending['id'], 'stale', True, expected_error=True)
            receipt = self.command('ai_chat_decide', project, selected, pending['id'], pending['fingerprint'], True).payload
            self.assertIn('已批准会话操作', receipt.decision_notice)
            self.wait_for(lambda: len(queries) == 1 and not chat.conversation.running)
            self.assertEqual(queries[0][0], 7)
            self.assertIn('uname', queries[0][1])
            self.assertIn('read_dut_state', observations[0])
            self.assertNotIn('run_dut_command', observations[0])

            stack.enter_context(patch('src.services.qt_device_diagnostics.probe_connectivity', ping))
            grant = self.command('ai_chat_set_permission', project, chat.access.permission_revision, 'full_access').payload
            full = self.command('ai_chat_monitor_apply', project, grant['token'], (7, 9), ('ping',),
                                60, (), (), False, 'full_access').payload
            self.assertTrue(full.monitor_status.enabled)
            self.assertEqual(full.project_permission, 'full_access')
            self.assertEqual(chat.diagnostic.monitor.mode, 'ask')
            self.command('ai_chat_send', project, selected, '通道7、9 Ping')
            self.wait_for(lambda: chat._intent is None and chat.selected != selected and not chat.conversation.running)
            parent = chat.store.chat(chat.selected)
            self.assertEqual(probes, [(7, 'wired'), (9, 'wired')], [r.message for r in self.logs[-20:]])
            self.assertEqual([r['status'] for r in parent['batch']['rows']], ['reachable', 'reachable'])
            self.assertTrue(self.command('ai_chat_open', project).payload.writable)
            pause_probe.set()
            self.command('ai_chat_send', project, parent['id'], '通道7、9 Ping')
            self.assertTrue(blocked.wait(5))
            self.command('ai_chat_stop', project, parent['id'])
            self.wait_for(lambda: not chat.conversation.running)
            stopped = chat.store.chat(parent['id'])['batch']['rows']
            self.assertEqual([r['status'] for r in stopped], ['stopped', 'stopped'])
            self.assertEqual(probes[2:], [(7, 'wired')])
            pause_probe.clear()
            self.command('ai_chat_send', project, parent['id'], '继续剩余')
            self.wait_for(lambda: len(probes) == 5 and not chat.conversation.running)
            self.assertEqual(probes[3:], [(7, 'wired'), (9, 'wired')])
            stack.enter_context(patch('src.services.ai_debug_service.DiagnosticToolExecutor.pc_environment',
                                      return_value='synthetic PC'))
            failed_channels.add(9)
            self.command('ai_chat_send', project, parent['id'], '通道7、9 Ping')
            self.wait_for(lambda: len(probes) == 7 and not chat.conversation.running)
            self.assertEqual([r['status'] for r in chat.store.chat(parent['id'])['batch']['rows']], ['reachable', 'unreachable'])
            failed_channels.clear()
            switched = self.command('ai_chat_targets', project, origin, (7,)).payload
            self.assertEqual((switched.selected, switched.selected_targets), (origin, (7,)))
            self.command('ai_chat_send', project, origin, '重查失败通道')
            self.wait_for(lambda: len(probes) == 8 and not chat.conversation.running)
            self.assertEqual(probes[-1], (9, 'wired'))
            self.assertEqual(self.command('ai_chat_open', project).payload.selected_targets, (7,))
            self.command('ai_chat_send', project, parent['id'], '通道7、9 逐台读取设备系统状态')
            self.wait_for(lambda: len(queries) == 3 and not chat.conversation.running)
            inspected = chat.store.chat(parent['id'])['batch']['rows']
            self.assertEqual([(r['channel'], r['status']) for r in inspected], [(7, 'completed'), (9, 'completed')])
            for row in inspected:
                self.assertEqual(row['observations'][0]['tool'], 'read_dut_state')
            self.command('ai_chat_set_permission', project, full.permission_revision, 'ask')
            event = chat.access.execution.observe_ai_event
            event(dict(type='diagnostic_start', run_id='fixture-run'))
            self.wait_for(lambda: chat.diagnostic.run_active)
            from src.models.serial_models import SerialEvent
            observe_serial = chat.access.execution.terminal.diagnostic_receiver
            observe_serial('vlan109', SerialEvent('COM799', 'RX', b'', 'fixture-monitor-serial\n'))
            observe_serial('vlan107', SerialEvent('COM799', 'RX', b'', 'fixture-other-channel\n'))
            self.assertIn('fixture-monitor-serial', chat.diagnostic.trigger.context(9))
            self.assertNotIn('fixture-other-channel', chat.diagnostic.trigger.context(7))
            event(dict(type='diagnostic_event', run_id='fixture-run', channel=9, stage='ping',
                       status='failed', detail='synthetic failure', feature='ping'))
            self.wait_for(lambda: chat.diagnostic.monitor_status().waiting_approval == 1)
            action = self.command('ai_chat_monitor_review', project).payload
            self.assertEqual(action['target']['channel'], 9)
            self.assertEqual(self.command('ai_chat_open', project).payload.monitor_approval, action)
            self.command('ai_chat_monitor_decide', project, action['id'], 'obsolete', True, expected_error=True)
            self.command('ai_chat_monitor_decide', project, action['id'], action['fingerprint'], True)
            self.wait_for(lambda: any(row[2]['status'] == '完成' for row in chat.store.reports()))
            self.assertEqual([n for n, _ in queries], [7, 7, 9, 9])
            self.assertNotIn('run_dut_command', monitor_calls[0])
            self.command('ai_chat_monitor_off', project)
            self.assertFalse(chat.conversation.collection_status(parent['id'])['enabled'])
            self.assertIsNone(chat.access.execution.terminal.diagnostic_receiver)
            with self.assertRaises(ValueError):
                chat.access.acquire_serial(target, threading.Event())
            physical.assert_not_called()
            external.assert_not_called()

    def test_local_channel_passive_serial_rechecks_binding_and_never_writes(self):
        from contextlib import ExitStack
        from dataclasses import replace
        from functools import partial
        from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore
        from qt_serial_fakes import SerialHarness
        from src.core.ai_client import DiagnosticModelClient
        from src.models.ai_diagnostics import ModelReply, ProviderProfile
        from src.models.serial_models import SerialSettings
        from src.services.ai_case_store import open_shared_cases
        from src.services.ai_diagnostic_service import AiDiagnosticService
        from src.services.ai_store import profile_fingerprint

        calls = []
        requested = threading.Event()
        proceed = threading.Event()
        pending = {}
        marker = 'fixture-RX-selected-port'
        other_marker = 'fixture-RX-unrelated-port'

        class Client(DiagnosticModelClient):
            from qt_execution_fakes import continue_chat_intent as complete

            def complete_stream(self, history, tools, stop, on_text=None):
                calls.append({tool['name'] for tool in tools})
                if pending:
                    call = pending.copy()
                    pending.clear()
                    requested.set()
                    if not proceed.wait(5):
                        raise AssertionError('模拟模型等待目标核对超时')
                    return ModelReply('', [call], history)
                return ModelReply('模拟回复', [], history + [dict(role='assistant', content='模拟回复')])

        with ExitStack() as guards:
            guards.enter_context(patch('src.services.ai_project_store.default_ai_data_dir', return_value=self.root / 'models'))
            guards.enter_context(patch('src.services.ai_case_store.open_shared_cases',
                side_effect=lambda emit: open_shared_cases(emit, root=self.root / 'cases')))
            guards.enter_context(patch('src.services.qt_ai_chat.AiDiagnosticService',
                side_effect=partial(AiDiagnosticService, client_factory=Client)))
            physical = guards.enter_context(patch('serial.Serial', side_effect=AssertionError('physical serial')))
            connect = guards.enter_context(patch('socket.socket.connect', side_effect=AssertionError('external request')))
            harness = SerialHarness().start()
            guards.callback(harness.stop)
            project = self.command('create', self.root / 'serial-chat', '模拟串口会话').project_id
            service = self.adapter._service
            ctx = service.projects.opened[project]
            config = ChannelConfigStore(ctx.config_dir / 'network_card_ip.ini')
            channel = ChannelConfig('channel_7', enabled=True, serial_port='COM7963', vlan_name='VLAN107',
                                    network_card_ip='192.0.2.7', device_manage_ip='192.0.2.1')
            config.save([channel])
            profile = service.models.save_profile(ProviderProfile(model='fixture', context_tokens=65536), 'fixture-key')
            self.command('ai_model_select', '', profile.id)
            service.models.save_profile(replace(profile, capability='可自动诊断', tested_fingerprint=profile_fingerprint(profile)))
            self.command('serial_show', project)
            manager = self.adapter._execution(ctx).manager
            for port, text in [(channel.serial_port, marker), ('COM7964', other_marker)]:
                session = manager.acquire_monitor('fixture', SerialSettings(port))
                guards.callback(manager.release, 'fixture', port, wait=True)
                harness.drivers[port].input.put(text.encode('ascii'))
                self.wait_for(lambda: session.cursor() == len(text))
            self.command('ai_chat_open', project)
            general = self.command('ai_chat_new', project).payload.selected
            selected = self.command('ai_chat_send', project, general, '切换到通道7').payload.selected
            chat = self.adapter._ai_chats[project]
            read = guards.enter_context(patch.object(chat.diagnostic, 'serial_read', wraps=chat.diagnostic.serial_read))
            for index, failure in enumerate(('', 'parameters', 'target_change', 'forged_tool')):
                with self.subTest(failure=failure):
                    config.save([channel])
                    requested.clear()
                    proceed.clear()
                    before = len(calls)
                    identifier = 'fixture-' + str(index)
                    params = {'port': 'COM7964'} if failure == 'parameters' else {}
                    name = 'run_dut_command' if failure == 'forged_tool' else 'read_serial_log'
                    pending.update(id=identifier, name=name, arguments=params)
                    self.command('ai_chat_send', project, selected, '只读当前通道已有的串口输出')
                    try:
                        self.assertTrue(requested.wait(4))
                        self.assertEqual(calls[before], {'ask_user', 'read_test_evidence', 'read_serial_log'})
                        if failure == 'target_change':
                            config.save([replace(channel, serial_port='COM7964')])
                    finally:
                        proceed.set()
                    self.wait_for(lambda: not chat._is_running())
                    evidence = next(row for row in chat.store.chat_evidence(chat.selected) if row['source'].endswith('/' + identifier))
                    self.assertNotIn(other_marker, evidence['text'])
                    if failure:
                        self.assertNotIn(marker, evidence['text'])
                        self.assertIn('error', evidence['text'])
                    else:
                        self.assertIn(marker, evidence['text'])
                    self.assertEqual(read.call_count, 1)
            self.assertFalse(any(driver.writes for driver in harness.drivers.values()))
            physical.assert_not_called()
            connect.assert_not_called()

    def test_local_natural_target_routing_cancels_late_results_and_rechecks_project(self):
        import json
        import threading
        from contextlib import ExitStack
        from dataclasses import replace
        from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore
        from src.core.ai_client import DiagnosticModelClient
        from src.models.ai_diagnostics import ModelReply, ProviderProfile
        from src.services.ai_case_store import open_shared_cases
        from src.services.ai_session_router import LOCAL_PC_ROUTE_INSTRUCTIONS as ROUTE_INSTRUCTIONS

        entered, release = threading.Event(), threading.Event()
        decision = dict(intent='switch', scope='device', channel=7, question='', clarification='')
        messages = []

        class Client(DiagnosticModelClient):
            def complete(self, history, tools, stop):
                assert history[0]['content'] == ROUTE_INSTRUCTIONS and not tools
                request = json.loads(history[1]['content'])
                assert [target['channel'] for target in request['targets']] == [7]
                messages.append(request['message'])
                entered.set()
                assert release.wait(6), 'fixture intent was not released'
                return ModelReply(json.dumps(decision), [], history)

            def complete_stream(self, *args, **kwargs):
                raise AssertionError('仅识别目标，不应发送诊断问题')

        with ExitStack() as guards:
            guards.enter_context(patch('src.services.ai_project_store.default_ai_data_dir', return_value=self.root / 'models'))
            guards.enter_context(patch('src.services.ai_case_store.open_shared_cases',
                side_effect=lambda emit: open_shared_cases(emit, root=self.root / 'cases')))
            physical = guards.enter_context(patch('serial.Serial', side_effect=AssertionError('真实串口')))
            network = guards.enter_context(patch('socket.socket.connect', side_effect=AssertionError('外部连接')))
            project = self.command('create', self.root / 'natural', '模拟自然语言选择').project_id
            config = ChannelConfigStore(self.adapter._service.projects.opened[project].config_dir / 'network_card_ip.ini')
            channel = ChannelConfig('channel_7', enabled=True, vlan_name='VLAN107', serial_port='COM7963',
                                    network_card_ip='192.0.2.7', device_manage_ip='192.0.2.1')
            config.save([channel])
            profile = self.adapter._service.models.save_profile(ProviderProfile(model='fixture', context_tokens=65536), 'fixture-key')
            self.command('ai_model_select', '', profile.id)
            self.command('ai_chat_open', project)
            origin = self.command('ai_chat_new', project).payload.selected
            chat = self.adapter._ai_chats[project]
            guards.enter_context(patch.object(chat.diagnostic, 'client_factory', Client))
            submit = guards.enter_context(patch.object(chat.conversation, 'send', side_effect=AssertionError('纯切换不能执行')))
            guards.callback(release.set)
            question = '请把排查对象换到七号测试位'

            def begin():
                entered.clear()
                release.clear()
                view = self.command('ai_chat_send', project, origin, question).payload
                self.assertTrue(entered.wait(2) and view.routing and view.running)
                self.assertEqual(view.messages[-1].text, question)

            def finish():
                release.set()
                self.wait_for(lambda: chat._intent is None)

            begin()
            with self.assertRaises(RuntimeError):
                self.adapter._service.maintenance.begin()
            self.command('refresh')
            self.command('ai_chat_stop', project, origin)
            finish()
            self.assertEqual(chat.selected, origin)
            self.assertEqual(len(chat.store.chats()), 1)
            self.assertEqual(chat.store.chat(origin)['qt_route_usage']['state'], 'cancelled')
            self.assertIsNone(chat.snapshot().context_usage.used)

            begin()
            config.save([replace(channel, serial_port='COM7964')])
            finish()
            self.assertEqual(len(chat.store.chats()), 1)
            self.assertIn('已变化', self.command('ai_chat_open', project).payload.messages[-1].text)
            self.assertFalse(any(row['role'] == 'user' for row in chat.store.chat_items(origin)))

            begin()
            new = self.command('ai_chat_new', project).payload.selected
            finish()
            self.assertEqual(chat.selected, new)
            self.assertEqual(len(chat.store.chats()), 2)
            self.assertIsNone(chat.snapshot().context_usage.used)
            self.assertNotIn('qt_route_usage', chat.store.chat(new))
            self.command('ai_chat_select', project, origin)

            begin()
            finish()
            selected = chat.selected
            self.assertEqual(chat.store.chat(selected)['target']['port'], 'COM7964')
            self.command('ai_chat_select', project, origin)
            begin()
            finish()
            self.assertEqual(chat.selected, selected)
            self.assertEqual(len(chat.store.chats()), 3)
            self.assertEqual(messages, [question] * 5)
            physical.assert_not_called()
            network.assert_not_called()
            submit.assert_not_called()

            self.command('ai_chat_select', project, origin)
            decision.update(scope='batch', channel=None, channels=[7], workflow='business')
            begin()
            finish()
            self.assertIn('具体业务', self.command('ai_chat_open', project).payload.messages[-1].text)
            self.assertEqual(self.command('ai_chat_open', project).payload.selected, origin)
            self.assertEqual(len(chat.store.chats()), 3)
            submit.assert_not_called()

            decision.clear()
            decision.update(scope='device', channel=7, intent='switch', question='模型改写的操作', clarification='')
            submit.side_effect = None
            begin()
            finish()
            self.assertEqual(chat.selected, selected)
            self.assertEqual(submit.call_args.args, (selected, question))
            self.assertEqual(messages, [question] * 7)
            submit.reset_mock()
            decision.update(intent='continue', scope='device', channel=7, question='分析串口记录')
            config.save([replace(channel, serial_port='COM7965')])
            self.command('ai_chat_send', project, selected, '分析串口记录')
            self.wait_for(lambda: chat._intent is None)
            self.assertIn('目标已变化', self.command('ai_chat_open', project).payload.messages[-1].text)
            self.assertEqual(chat.selected, selected)
            self.assertEqual(len(chat.store.chats()), 3)
            submit.assert_not_called()

            self.command('ai_chat_select', project, origin)
            decision.update(intent='switch', scope='pc', channel=None, question='')
            begin()
            finish()
            continuous_pc = self.command('ai_chat_open', project).payload
            self.assertTrue(continuous_pc.writable and continuous_pc.pc_diagnosis)
            self.assertEqual(chat.store.chat(chat.selected)['scope'], 'pc')
            self.assertTrue(chat.store.chat(chat.selected).get('diagnosis_only'))
            # Former operation is retained as an internal compatibility alias.
            ordinary_pc = continuous_pc
            continuous_pc = self.command('ai_chat_new_pc', project).payload
            self.assertTrue(continuous_pc.pc_diagnosis)
            self.assertNotEqual(ordinary_pc.selected, continuous_pc.selected)
            self.command('ai_chat_select', project, origin)
            begin()
            pending = chat._intent
            self.adapter.begin_close({project: 'discard'})
            self.assertTrue(pending.stop.wait(3))
            self.assertFalse(self.adapter.wait_closed(.05))
            self.assertEqual(chat.store.chat(origin)['id'], origin)
            release.set()
            self.assertTrue(self.adapter.wait_closed(5))
            self.assertEqual(self.adapter._service.maintenance.operations, 0)
            submit.assert_not_called()

    def test_merged_pc_chat_switches_mode_without_losing_context_or_granting_permission(self):
        from dataclasses import replace
        from src.core.ai_client import DiagnosticModelClient
        from src.models.ai_diagnostics import ModelReply, ProviderProfile
        from src.services.ai_case_store import open_shared_cases
        from src.services.ai_session_router import LOCAL_PC_ROUTE_INSTRUCTIONS
        from src.services.ai_store import profile_fingerprint

        decisions = {
            '解释 VLAN 的作用': ('general', None),
            '检查本机为什么无法上网': ('pc', None),  # Older model response: safe default.
            '如何修复刚才的问题？': ('pc', 'diagnose'),
            '帮我实际修复刚才的问题': ('pc', 'repair'),
            '修复后继续核对网络': ('pc', 'diagnose'),
            '返回无效模式': ('pc', 'invalid'),
        }
        routes, replies = [], []

        def classify(client, history, tools, stop):
            self.assertEqual(history[0]['content'], LOCAL_PC_ROUTE_INSTRUCTIONS)
            self.assertFalse(tools)
            data = json.loads(history[1]['content'])
            text = data['message']
            scope, mode = decisions[text]
            routes.append(text)
            result = dict(intent='continue' if scope == data['current']['scope'] else 'switch',
                          scope=scope, channel=None, question=text, clarification='')
            if mode is not None:
                result['pc_mode'] = mode
            if mode == 'repair':
                result['intent'] = 'switch'  # Mode-only switch must retain the PC execution record.
            return ModelReply(json.dumps(result), [], history)

        def answer(client, history, tools, stop, on_text=None):
            replies.append({tool['name'] for tool in tools})
            return ModelReply('模拟回复', [], history + [dict(role='assistant', content='模拟回复')])

        with patch('src.services.ai_project_store.default_ai_data_dir', return_value=self.root / 'pc-legacy'), \
                patch('src.services.ai_case_store.open_shared_cases',
                      side_effect=lambda emit: open_shared_cases(emit, root=self.root / 'pc-cases')), \
                patch.object(DiagnosticModelClient, 'complete', classify), \
                patch.object(DiagnosticModelClient, 'complete_stream', answer), \
                patch('src.services.ai_pc_conversation.read_network_state', side_effect=AssertionError('真实网络读取')) as network, \
                patch('src.services.project_diagnostic_transport.ProjectDiagnosticTransport.open', side_effect=AssertionError('DUT I/O')) as device:
            project = self.command('create', self.root / 'merged-pc', '合并本机模拟会话').project_id
            models = self.adapter._service.models
            profile = models.save_profile(ProviderProfile(model='fixture-pc', context_tokens=65536), 'fixture-key')
            self.command('ai_model_select', '', profile.id)
            models.save_profile(replace(profile, capability='可自动诊断', tested_fingerprint=profile_fingerprint(profile)))
            self.command('ai_chat_open', project)
            initial = self.command('ai_chat_new', project).payload.selected
            backend = self.adapter._ai_chats[project]
            self.assertEqual(backend.store.chat(initial)['scope'], 'general')
            self.assertFalse(routes or replies)

            def send(text):
                self.command('ai_chat_send', project, backend.selected, text)
                self.wait_for(lambda: backend._intent is None and not backend._is_running())
                return self.command('ai_chat_open', project).payload

            view = send('解释 VLAN 的作用')
            self.assertFalse(view.pc_diagnosis)
            self.assertNotIn('update_diagnostic_plan', replies[-1])
            view = send('检查本机为什么无法上网')
            root_id = view.selected
            identifier = view.execution_id
            self.assertTrue(view.pc_diagnosis)
            self.assertEqual(backend.store.chat(identifier)['scope'], 'pc')
            self.assertEqual(next(row.target for row in view.sessions if row.identifier == root_id), '本机电脑')
            self.assertIn('update_diagnostic_plan', replies[-1])
            self.assertFalse(replies[-1] & {'run_local_command', 'write_local_file', 'read_dut_state'})
            permission = backend.store.chat(identifier).get('permission_mode')
            backend.conversation.add_evidence(identifier, '模拟证据', '保留证据', 'fixture')
            # A conversation may already carry a prior DUT selection (including
            # an explicit empty selection). PC follow-ups must not rebind it.
            backend.store.update_chat(root_id, dut_selection={})
            for text, diagnostic in (('如何修复刚才的问题？', True), ('帮我实际修复刚才的问题', False),
                                     ('修复后继续核对网络', True)):
                view = send(text)
                self.assertEqual(view.selected, root_id)
                self.assertEqual(view.execution_id, identifier)
                self.assertEqual(view.pc_diagnosis, diagnostic)
                self.assertEqual('update_diagnostic_plan' in replies[-1], diagnostic)
                self.assertEqual(backend.store.chat(identifier).get('permission_mode'), permission)
            self.assertIn('保留证据', repr(backend.store.chat_evidence(identifier)))
            self.assertEqual(len(routes), 5)
            self.assertEqual(len(replies), 5)
            view = send('返回无效模式')
            self.assertTrue(view.pc_diagnosis)
            self.assertIn('本机诊断模式无效', view.messages[-1].text)
            self.assertEqual(len(replies), 5)
            with self.assertRaisesRegex(ValueError, '原诊断已结束'):
                backend.conversation.send(identifier, '迟到补充', diagnosis_only=True, _supplement_only=True)
            self.assertEqual(len(replies), 5)
            network.assert_not_called()
            device.assert_not_called()

    def test_explicit_local_channel_routes_from_send_and_preserves_report_and_project_scope(self):
        from contextlib import ExitStack
        from dataclasses import replace
        from functools import partial
        from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore
        from src.core.ai_client import DiagnosticModelClient
        from src.models.ai_diagnostics import ModelReply, ProviderProfile
        from src.services.ai_case_store import open_shared_cases
        from src.services.ai_diagnostic_service import AiDiagnosticService
        from src.services.ai_store import profile_fingerprint

        replies = []

        class Client(DiagnosticModelClient):
            from qt_execution_fakes import continue_chat_intent as complete

            def complete_stream(self, history, tools, stop, on_text=None):
                replies.append(tuple(tool['name'] for tool in tools))
                return ModelReply('模拟通道回答', [], history + [dict(role='assistant', content='模拟通道回答')])

        with ExitStack() as guards:
            guards.enter_context(patch('src.services.ai_project_store.default_ai_data_dir', return_value=self.root / 'models'))
            guards.enter_context(patch('src.services.ai_case_store.open_shared_cases',
                side_effect=lambda emit: open_shared_cases(emit, root=self.root / 'cases')))
            guards.enter_context(patch('src.services.qt_ai_chat.AiDiagnosticService',
                side_effect=partial(AiDiagnosticService, client_factory=Client)))
            serial_open = guards.enter_context(patch('src.core.serial_transport.PySerialSession.open',
                side_effect=AssertionError('不应访问串口')))
            connect = guards.enter_context(patch('socket.socket.connect', side_effect=AssertionError('不应连接网络')))
            project = self.command('create', self.root / 'channels', '模拟通道').project_id
            context = self.adapter._service.projects.opened[project]
            config = ChannelConfigStore(context.config_dir / 'network_card_ip.ini')
            channel = ChannelConfig('channel_7', enabled=True, vlan_name='VLAN107', serial_port='COM7963',
                                    network_card_ip='192.0.2.7', device_manage_ip='192.0.2.1')
            config.save([channel])
            models = self.adapter._service.models
            profile = models.save_profile(ProviderProfile(model='fixture', context_tokens=65536), 'fixture-key')
            self.command('ai_model_select', '', profile.id)
            profile = models.save_profile(replace(profile, capability='可自动诊断',
                                                   tested_fingerprint=profile_fingerprint(profile)))
            self.command('ai_chat_open', project)
            general = self.command('ai_chat_new', project).payload.selected
            chat = self.adapter._ai_chats[project]
            target = chat.handoff._target(7)
            report = chat.conversation.create_session(target, profile, source_report_id='fixture-report')
            route = self.command('ai_chat_send', project, general, '切换到通道7').payload
            selected = route.selected
            self.assertEqual(selected, general)
            execution = chat.selected
            self.assertNotIn(execution, (general, report))
            self.assertTrue(route.writable and route.passive_serial and not route.history_analysis)
            self.assertEqual(chat.store.chat(execution)['target']['port'], 'COM7963')
            self.assertFalse(chat.conversation.collection_status(execution)['enabled'])
            self.assertEqual(self.command('ai_chat_send', project, selected, '切回通道7').payload.selected, selected)
            self.assertEqual(replies, [])
            clarification = self.command('ai_chat_send', project, selected, '通道8 分析前次超时').payload
            self.assertEqual(clarification.selected, general)
            self.assertIn('有效目标通道：DUT07', clarification.messages[-1].text)
            view = self.command('ai_chat_send', project, general, '通道7').payload
            self.assertEqual(view.selected, selected)
            self.wait_for(lambda: not chat._is_running())
            self.assertTrue(any('分析前次超时' in m['text'] for m in chat.store.chat_items(execution) if m['role'] == 'user'))
            self.assertFalse(chat.store.chat(general).get('routing_pending'))
            self.command('ai_chat_send', project, selected, '日志里出现了通道8')
            self.wait_for(lambda: not chat._is_running())
            self.assertEqual(chat.selected, execution)
            material_tools = ('ask_user', 'read_test_evidence')
            serial_tools = material_tools + ('read_serial_log',)
            self.assertEqual(replies, [serial_tools, serial_tools])
            self.command('ai_chat_select', project, report)
            self.command('ai_chat_send', project, report, '切换到通道7')
            self.wait_for(lambda: not chat._is_running())
            self.assertEqual(chat.selected, report)
            self.command('ai_chat_select', project, selected)
            config.save([replace(channel, serial_port='COM7964')])
            newer = self.command('ai_chat_send', project, selected, '切换到通道7').payload.selected
            self.assertEqual(selected, newer)
            self.assertNotEqual(chat.selected, execution)
            self.assertEqual(chat.store.chat(chat.selected)['target']['port'], 'COM7964')
            other = self.command('create', self.root / 'other', '另一项目').project_id
            self.command('ai_chat_open', other)
            other_general = self.command('ai_chat_new', other).payload.selected
            self.command('ai_chat_send', other, selected, '切换到通道7', expected_error=True)
            self.assertNotEqual(selected, other_general)
            self.assertEqual(replies, [serial_tools, serial_tools, material_tools])
            config.save([replace(channel, serial_port='COM7964'),
                         replace(channel, section='channel_3', serial_port='COM7960', vlan_name='VLAN103')])
            chosen = self.command('ai_chat_targets', project, general, (3, 7)).payload
            self.assertEqual(chosen.selected, general)
            self.command('save', project)
            self.command('close', project)
            self.command('open', self.root / 'channels')
            restored = self.command('ai_chat_open', project).payload
            self.assertEqual((restored.selected, restored.selected_targets), (general, (3, 7)))
            self.assertEqual({row.identifier for row in restored.sessions}, {general, report})
            self.assertTrue(any('【DUT07】模拟通道回答' in item.text for item in restored.messages))
            serial_open.assert_not_called()
            connect.assert_not_called()

    def test_old_local_device_session_accepts_retained_evidence_only(self):
        from dataclasses import replace
        from functools import partial
        from src.core.ai_client import DiagnosticModelClient
        from src.models.ai_diagnostics import DiagnosticTarget, ModelReply, ProviderProfile
        from src.services.ai_case_store import open_shared_cases
        from src.services.ai_diagnostic_service import AiDiagnosticService
        from src.services.ai_store import profile_fingerprint

        calls = []

        class Client(DiagnosticModelClient):
            def complete_stream(self, history, tools, stop, on_text=None):
                calls.append((history, tuple(tool['name'] for tool in tools)))
                reply = '模拟模型已核对旧批次留存串口记录'
                return ModelReply(reply, [], history + [dict(role='assistant', content=reply)])

        with patch('src.services.ai_project_store.default_ai_data_dir', return_value=self.root / 'archived-models'), \
                patch('src.services.ai_case_store.open_shared_cases',
                      side_effect=lambda emit: open_shared_cases(emit, root=self.root / 'archived-cases')), \
                patch('src.services.qt_ai_chat.AiDiagnosticService',
                      side_effect=partial(AiDiagnosticService, client_factory=Client)):
            project = self.command('create', self.root / 'archived-chat', '旧设备对话').project_id
            models = self.adapter._service.models
            profile = models.save_profile(ProviderProfile(model='archived-fixture', context_tokens=65536), 'fixture-key')
            self.command('ai_model_select', '', profile.id)
            profile = models.save_profile(replace(profile, capability='可自动诊断', tested_fingerprint=profile_fingerprint(profile)))
            self.command('ai_chat_open', project)
            chat = self.adapter._ai_chats[project]
            conversation = chat.conversation
            context = conversation.context
            context.observe(dict(type='diagnostic_start', run_id='old-fixture-run'))
            current = conversation.create_session(DiagnosticTarget(3, 'vlan103', 'COM3', '192.0.2.10', '192.0.2.1'), profile)
            # Some pre-migration local records have no explicit source or scope.
            legacy = dict(chat.store.chat(current), id='archived-local')
            for key in ('scope', 'source', 'source_report_id'):
                legacy.pop(key, None)
            chat.store.create_chat(legacy)
            original_message = '会话已创建；默认允许主动采集。发送问题后按需采集。'
            conversation.message(legacy['id'], 'system', original_message)
            conversation.add_evidence(legacy['id'], '旧串口记录', '仅旧批次标记')
            context.observe(dict(type='diagnostic_start', run_id='new-fixture-run'))
            context.observe(dict(type='log', run_id=context.run_id, channel=3, message='新批次禁止带入'))
            with patch.object(context, 'snapshot', side_effect=AssertionError('live context not allowed')) as live, \
                    patch.object(conversation, '_collect', side_effect=AssertionError('no live collection')) as collect:
                view = self.command('ai_chat_select', project, legacy['id']).payload
                self.assertTrue(view.history_analysis and view.writable)
                self.assertNotIn(original_message, [m.text for m in view.messages])
                self.assertIn(original_message, [m['text'] for m in chat.store.chat_items(legacy['id'])])
                self.assertFalse(calls)
                self.command('ai_chat_send', project, legacy['id'], '请解释旧串口记录')
                self.wait_for(lambda: any(row['role'] == 'assistant' and '已核对旧批次' in row['text']
                                          for row in chat.store.chat_items(legacy['id'])))
                self.assertEqual(calls[0][1], ('ask_user', 'read_test_evidence'))
                self.assertIn('仅旧批次标记', str(calls[0][0]))
                self.assertNotIn('新批次禁止带入', str(calls[0][0]))
                self.assertNotIn('diagnosis_only', chat.store.chat(legacy['id']))
                self.wait_for(lambda: conversation.idle)
                chat.store.update_chat(legacy['id'], diagnosis_only=True)
                self.command('ai_chat_send', project, legacy['id'], '保留原会话诊断偏好')
                self.wait_for(lambda: len(calls) == 2 and conversation.idle)
                self.assertTrue(chat.store.chat(legacy['id'])['diagnosis_only'])
                self.assertEqual(set(calls[1][1]), {'ask_user', 'read_test_evidence', 'update_diagnostic_plan'})
                live.assert_not_called()
                collect.assert_not_called()
            for label, fields in [('current', dict(run_id=context.run_id)),
                                  ('missing-run', dict(run_id='')),
                                  ('blank-run', dict(run_id='  ')),
                                  ('remote', dict(source=dict(kind='feishu', sender='fixture')))]:
                entry = dict(legacy, id=label, **fields)
                chat.store.create_chat(entry)
                view = self.command('ai_chat_select', project, label).payload
                self.assertFalse(view.writable or view.history_analysis, label)
                self.command('ai_chat_send', project, label, '不应提交', expected_error=True)
            child = dict(legacy, id='archived-child', batch_parent='parent-fixture')
            chat.store.create_chat(child)
            self.command('ai_chat_select', project, child['id'], expected_error=True)
            self.assertEqual(len(calls), 2)

    def test_report_chat_analyzes_retained_evidence_without_live_collection(self):
        from dataclasses import asdict, replace
        from functools import partial
        from src.core.ai_client import DiagnosticModelClient
        from src.models.ai_diagnostics import DiagnosticTarget, ModelReply, ProviderProfile
        from src.services.ai_case_store import open_shared_cases
        from src.services.ai_diagnostic_service import AiDiagnosticService
        from src.services.ai_store import profile_fingerprint

        requests = []

        class Client(DiagnosticModelClient):
            def complete_stream(self, history, tools, stop, on_text=None):
                requests.append((history, tuple(tool['name'] for tool in tools)))
                if len(requests) == 1:
                    calls = [dict(id='evidence', name='read_test_evidence', arguments='{"query":"留存主题标记"}'),
                             dict(id='device', name='read_dut_state', arguments='{}')]
                    message = dict(role='assistant', content=None, tool_calls=[dict(id=call['id'], type='function',
                        function=dict(name=call['name'], arguments=call['arguments'])) for call in calls])
                    return ModelReply('', calls, history + [message])
                reply = '基于留存材料的合成结论'
                return ModelReply(reply, [], history + [dict(role='assistant', content=reply)])

        with patch('src.services.ai_project_store.default_ai_data_dir', return_value=self.root / 'legacy-analysis'), \
                patch('src.services.ai_case_store.open_shared_cases',
                      side_effect=lambda emit: open_shared_cases(emit, root=self.root / 'analysis-cases')), \
                patch('src.services.qt_ai_chat.AiDiagnosticService', side_effect=partial(AiDiagnosticService, client_factory=Client)), \
                patch('src.services.ai_conversation_service.AiConversationService._collect', side_effect=AssertionError('live collection forbidden')) as collect:
            work = self.adapter._service
            project = self.command('create', self.root / 'report-analysis', '报告分析回归').project_id
            profile = work.models.save_profile(ProviderProfile(model='history-fixture', context_tokens=65536), 'synthetic-analysis-key')
            self.command('ai_model_select', '', profile.id)
            work.models.save_profile(replace(profile, capability='可自动诊断', tested_fingerprint=profile_fingerprint(profile)))
            self.command('ai_chat_open', project)
            chat = self.adapter._ai_chats[project]
            store = chat.store
            target = DiagnosticTarget(3, 'vlan103', 'COM3', '192.0.2.10', '192.0.2.1')
            store.save_report('fixture', dict(report='留存主题标记：历史检查失败', channel=3, target=asdict(target), run_id='fixture-run'))
            store.save_report('unrelated', dict(report='不相关报告不可带入', channel=3))
            detail = self.command('ai_report_select', project, 'fixture').payload
            with patch.object(chat.conversation.context, 'snapshot', side_effect=AssertionError('retained report must not read live context')):
                view = self.command('ai_report_handoff', project, detail.identifier, detail.revision).payload
                self.assertTrue(view.history_analysis)
                self.assertTrue(view.writable)
                source = self.root / 'analysis-log.txt'
                source.write_text('人工补充材料', encoding='utf-8')
                self.command('ai_chat_import', project, view.selected, source)
                self.assertFalse(requests)
                self.command('ai_chat_send', project, view.selected, '请解释留存主题标记')
                self.wait_for(lambda: any(row['text'] == '基于留存材料的合成结论' for row in store.chat_items(view.selected)))
            self.assertEqual(len(requests), 2)
            self.assertEqual(requests[0][1], ('ask_user', 'read_test_evidence'))
            self.assertIn('留存主题标记', str(requests[0][0]))
            self.assertNotIn('不相关报告不可带入', str(requests[1][0]))
            results = {row['tool_call_id']: row['content'] for row in requests[1][0] if row.get('role') == 'tool'}
            self.assertIn('留存主题标记', results['evidence'])
            self.assertIn('工具未开放', results['device'])
            collect.assert_not_called()
            self.assertFalse(chat.conversation.permissions.grants)

            remote = dict(store.chat(view.selected), id='platform-fixture', source={'kind': 'feishu', 'sender': 'fixture'})
            store.create_chat(remote)
            view = self.command('ai_chat_select', project, remote['id']).payload
            self.assertFalse(view.writable or view.history_analysis)
            self.command('ai_chat_send', project, remote['id'], '禁止跨来源发送', expected_error=True)
            self.assertEqual(len(requests), 2)

    def test_model_probe_uses_original_request_profile_and_discards_stale_capability(self):
        from src.services.ai_case_store import open_shared_cases

        first = self.command('create', self.root / 'profile-test-a', 'A').project_id
        second = self.command('create', self.root / 'profile-test-b', 'B').project_id
        entered, release, stopping = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(release.set)

        class Client:
            def __init__(self, profile, key, redactor, emit=None):
                self.profile = profile
                self.key = key

            def close(self):
                pass

            def model_details(self, stop):
                self.assert_model()
                return [{'id': 'model-fixture', 'context_tokens': 65536}]

            def test_connection(self, stop):
                self.assert_model()
                entered.set()
                deadline = time.monotonic() + 8
                while not release.wait(.02) and time.monotonic() < deadline:
                    if stop.is_set():
                        stopping.set()
                if not release.is_set():
                    raise AssertionError('test did not release fake client')
                return '支持工具调用', '模拟返回'

            def assert_model(self):
                if self.profile.source_ip != '192.0.2.12' or self.key != 'fixture-key':
                    raise AssertionError('original network settings did not reach the client')

        with patch('src.services.ai_project_store.default_ai_data_dir', return_value=self.root / 'legacy-ai'), \
                patch('src.services.ai_case_store.open_shared_cases',
                   side_effect=lambda emit: open_shared_cases(emit, root=self.root / 'shared-case-fixture')), \
                patch('src.services.qt_model_settings.DiagnosticModelClient', Client):
            initial = self.command('ai_model_open', first).payload
            args = dict(name='原配置', provider='DeepSeek', base_url='https://models.example.invalid',
                        protocol='chat_completions', model='model-fixture', timeout='60', max_output='1024',
                        context_tokens='', source_ip='192.0.2.12')
            refresh = self.command('ai_model_refresh', first, initial.profile, True, args, 'fixture-key').payload
            self.assertEqual(refresh.model_ids, ('model-fixture',))
            self.assertEqual(refresh.context_tokens, 65536)
            request = self.adapter.submit('ai_model_test', first, refresh.profile, False, args, '')
            try:
                self.assertTrue(entered.wait(3))
                changed = self.command('ai_model_save', second, refresh.profile, False, dict(args, source_ip=''), '').payload
            finally:
                release.set()
            self.wait_for(lambda: (request, 'ai_model_test') in self.results)
            response = self.results[request, 'ai_model_test']
            self.assertIn('配置已变化', response.payload.notice)
            current = self.adapter._service.models.profiles()[0]
            self.assertEqual(current, changed.profile)
            self.assertEqual(current.capability, '未验证')
            restored = self.command('ai_model_save', first, current, False, args, '').payload
            entered.clear()
            release.clear()
            self.adapter.submit('ai_model_test', first, restored.profile, False, args, '')
            try:
                self.assertTrue(entered.wait(3))
                self.adapter.begin_close()
                self.assertTrue(stopping.wait(3))
                self.assertFalse(self.adapter.closed.is_set())
            finally:
                release.set()
            self.assertTrue(self.adapter.wait_closed(5))

    def test_health_uses_current_leases_and_actual_inventory_result(self):
        resources = self.adapter._service.resources
        self.wait_for(lambda: self.adapter.health_snapshot().resources is not None)
        initial = self.adapter.health_snapshot()
        self.assertEqual(initial.resources.serial, 0)
        with resources.lock:
            resources.aliases['ethernet-test'] = 'guid-test'
            resources.owners['synthetic-owner'] = ('p1', ('serial:com102', 'adapter:ethernet-test', 'adapter:guid-test', 'wifi:lab'))
            try:
                self.wait_for(lambda: self.adapter.health_snapshot().worker_tick > initial.worker_tick + 1)
                self.assertEqual(self.adapter.health_snapshot().resources, initial.resources)
            finally:
                resources.owners.pop('synthetic-owner')
        with resources.lock:
            with patch.dict(resources.owners, {'synthetic-owner': ('p1',
                    ('serial:com102', 'adapter:ethernet-test', 'adapter:guid-test', 'wifi:lab'))}), \
                    patch.dict(resources.labels, {'synthetic-owner': '模拟项目'}):
                self.adapter._sample_resources(time.monotonic())
                measured = self.adapter.health_snapshot().resources
                self.assertEqual((measured.serial, measured.adapters, measured.other), (1, 1, 1))
                _, leases = self.adapter.device_inventory_snapshot()
                self.assertEqual(dict(leases.owners), {key: ('模拟项目',) for key in
                    ('serial:com102', 'adapter:ethernet-test', 'adapter:guid-test')})
        readings = (HostInventoryReading(None, ()), HostInventoryReading((), ()))
        with patch('src.services.qt_workspace_adapter.read_host_inventory', side_effect=readings):
            self.command('refresh_inventory')
            self.assertFalse(self.adapter.health_snapshot().inventory_check[1])
            self.command('refresh_inventory')
            self.assertTrue(self.adapter.health_snapshot().inventory_check[1])

    def test_device_inventory_retains_last_success_per_source(self):
        from src.models.network_adapter import AdapterIdentity

        identity = AdapterIdentity('VLAN171', 'fixture-device-guid', 'Up')
        readings = (HostInventoryReading(('COM171',), (identity,)),
                    HostInventoryReading((), None),
                    HostInventoryReading(None, ()))
        with patch('src.services.qt_workspace_adapter.read_host_inventory', side_effect=readings):
            self.command('refresh_inventory')
            first, _ = self.adapter.device_inventory_snapshot()
            self.assertEqual((first.ports, first.adapters), (('COM171',), (identity,)))
            self.assertIsNotNone(first.adapters_at)
            self.assertFalse(first.ports_failed or first.adapters_failed)
            self.command('refresh_inventory')
            second, _ = self.adapter.device_inventory_snapshot()
            self.assertEqual((second.ports, second.adapters), ((), (identity,)))
            self.assertEqual(second.adapters_at, first.adapters_at)
            self.assertFalse(second.ports_failed)
            self.assertTrue(second.adapters_failed)
            self.command('refresh_inventory')
            third, _ = self.adapter.device_inventory_snapshot()
            self.assertEqual((third.ports, third.adapters), ((), ()))
            self.assertEqual(third.ports_at, second.ports_at)
            self.assertTrue(third.ports_failed)
            self.assertFalse(third.adapters_failed)

    def test_adapter_rename_rechecks_guid_and_protects_after_partial_project_write(self):
        from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore
        from src.models.network_adapter import AdapterIdentity

        first = self.command('create', self.root / 'rename-from', '源项目').project_id
        other = self.command('create', self.root / 'rename-other', '另一个引用').project_id
        workspace = self.adapter._service
        contexts = workspace.projects.opened
        stores = [ChannelConfigStore(contexts[key].config_dir / 'network_card_ip.ini') for key in (first, other)]
        old, new, guid = 'Rename Fixture', 'VLAN137', 'qt-rename-guid-fixture'
        stores[0].save([ChannelConfig('channel_1', vlan_name='VLAN131', device_manage_ip='192.168.7.1')])
        stores[1].save([ChannelConfig('channel_2', vlan_name='VLAN141', adapter_alias=old,
                                     device_manage_ip='192.168.7.1', serial_port='COM41')])
        original = [store.config_path.read_bytes() for store in stores]
        draft = self.command('channels_editor_open', first).payload
        rename = self.adapter._adapter_rename.rename_service
        adapters = [AdapterIdentity(old, guid)]
        patches = dict(token=draft.token, revision=draft.revision, number=1, old_name=old, new_name=new)
        def simulated_rename(source, destination):
            self.assertEqual(source, old)
            adapters[:] = [AdapterIdentity(destination, guid)]
        with patch.object(rename, 'reader', side_effect=lambda: tuple(adapters)), \
                patch.object(rename, 'availability', return_value=''), \
                patch.object(rename, 'renamer', side_effect=simulated_rename) as dispatch:
            review = self.command('channels_editor_rename_preview', first, patches).payload
            self.assertIn('另一个引用 · channel_2', review['summary'])
            self.assertIn(guid, review['summary'])
            adapters[:] = [AdapterIdentity(old, 'replacement-guid')]
            confirmed = dict(token=draft.token, confirmation=review['confirmation'])
            result = self.command('channels_editor_rename_confirm', first, confirmed).payload
            self.assertEqual(result['state'], 'failed')
            dispatch.assert_not_called()
            self.assertEqual([store.config_path.read_bytes() for store in stores], original)
            adapters[:] = [AdapterIdentity(old, guid)]
            preview = self.command('channels_editor_rename_preview', first, patches).payload
            stores[1].config_path.write_bytes(original[1] + b'\n')
            confirmed['confirmation'] = preview['confirmation']
            changed = self.command('channels_editor_rename_confirm', first, confirmed, expected_error=True)
            self.assertIn('项目通道已变化', changed.error)
            dispatch.assert_not_called()
            stores[1].config_path.write_bytes(original[1])
            preview = self.command('channels_editor_rename_preview', first, patches).payload
            confirmed['confirmation'] = preview['confirmation']
            save = ChannelConfigStore.save
            def fail_other(store, channels, power):
                if store.config_path == stores[1].config_path:
                    raise PermissionError('synthetic failure')
                return save(store, channels, power)
            with patch.object(ChannelConfigStore, 'save', fail_other):
                result = self.command('channels_editor_rename_confirm', first, confirmed).payload
            dispatch.assert_called_once_with(old, new)
            self.assertEqual(result['state'], 'unknown')
            self.assertIn('另一个引用', result['message'])
            self.assertEqual(stores[1].config_path.read_bytes(), original[1])
            saved = stores[0].load()[0]
            self.assertEqual((saved.vlan_name, saved.serial_port, saved.network_card_ip),
                             (new, 'COM31', '192.168.7.137'))
            owner, label = workspace.resources.unknown_gui()[0]
            self.assertIn(new, label)
            self.assertTrue(owner.startswith('gui:' + first + ':'))
            self.assertEqual({key for key, in workspace.resources.fence.db.execute('SELECT resource FROM fence')},
                             {'adapter:' + guid, 'adapter:' + old.casefold(), 'adapter:' + new.casefold()})
            self.assertEqual(self.adapter.device_inventory_snapshot()[0].adapters[0].alias, new)
            self.command('channels_editor_rename_confirm', first, confirmed, expected_error=True)
            dispatch.assert_called_once()

    def test_original_project_lifecycle_preserves_values_and_identity(self):
        path = self.root / '工程A'
        identifier = self.command('create', path, '工程A').project_id
        manifest = path / 'project.linecheck.json'
        before = json.loads(manifest.read_text(encoding='utf-8'))
        config = path / 'data/draft/Auto_power_on_off_tool/config/test_project_config.ini'
        saved = config.read_bytes()
        self.command('save', identifier)
        after = json.loads(manifest.read_text(encoding='utf-8'))
        self.assertEqual(after['format_version'], FORMAT_VERSION)
        self.assertEqual(after['project_id'], identifier)
        self.assertNotEqual(before['revision'], after['revision'])
        self.assertEqual(config.read_bytes(), saved)
        self.command('rename', identifier, '工程A改')
        self.assertEqual(self.projects[0].name, '工程A改')
        duplicate = self.command('duplicate', identifier, self.root / '副本').project_id
        self.assertNotEqual(duplicate, identifier)
        self.assertEqual(len(self.projects), 2)
        self.command('close', identifier)
        self.command('open', manifest)
        self.assertEqual({p.project_id for p in self.projects}, {identifier, duplicate})
        self.assertTrue(any(e.project_id == identifier and 'save' in e.message for e in self.logs))

    def test_legacy_import_creates_original_backup_and_leaves_source_intact(self):
        import hashlib

        config = self.root / 'legacy' / 'Auto_power_on_off_tool' / 'config'
        config.mkdir(parents=True)
        settings = config / 'test_project_config.ini'
        original = b'[project_info]\nproject_name = Old project\n[telnet]\nrequest_url = http://192.0.2.200\n'
        settings.write_bytes(original)
        path = self.root / 'imported'
        with patch('serial.Serial', side_effect=AssertionError('legacy import cannot open serial')):
            identifier = self.command('import_legacy', config, path, 'Imported project').project_id
        self.assertTrue(identifier)
        self.assertEqual(settings.read_bytes(), original)
        self.assertEqual(self.projects[0].active_task_count, 0)
        self.assertFalse(matches_project_filter(self.projects[0], 'completed'))
        self.assertEqual(self.projects[0].saved_revision, self.adapter._service.projects.opened[identifier].identity.revision)
        self.assertEqual(self.projects[0].name, 'Imported project')
        self.assertEqual(json.loads((path / 'import_state.json').read_text(encoding='utf-8'))['state'], 'complete')
        backup, = (path / 'backups' / 'imports').iterdir()
        receipt = json.loads((backup / 'manifest.json').read_text(encoding='utf-8'))
        self.assertEqual(receipt['state'], 'complete')
        self.assertEqual(receipt['files'][0]['sha256'], hashlib.sha256(original).hexdigest())
        self.assertEqual((backup / 'config' / settings.name).read_bytes(), original)
        self.command('close', identifier)
        self.assertEqual(self.command('open', path).project_id, identifier)

    def test_open_project_directory_rejects_closed_project_and_reports_shell_failure(self):
        folder = self.root / 'directory'
        identifier = self.command('create', folder, '目录项目').project_id
        with patch('os.startfile', side_effect=OSError('shell failure')) as explorer:
            result = self.command('open_project_directory', identifier, expected_error=True)
            self.assertIn('Windows 无法打开项目目录', result.error)
            self.assertEqual(result.project_id, identifier)
            explorer.assert_called_once_with(str(folder), 'explore')
            self.command('close', identifier)
            result = self.command('open_project_directory', identifier, expected_error=True)
            self.assertIn('项目未打开', result.error)
            self.assertEqual(explorer.call_count, 1)

    def test_reopened_monitor_snapshot_uses_original_mapping_revision_and_directory(self):
        from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore
        path = self.root / 'snapshot-project'
        identifier = self.command('create', path, '原批次').project_id
        self.command('close', identifier)
        run_id = 'ad' * 16
        directory = path / 'data/runs' / run_id / 'Auto_power_on_off_tool/config'
        directory.mkdir(parents=True)
        store = ChannelConfigStore(directory / 'network_card_ip.ini')
        store.save_power_mapping([ChannelConfig('channel_1', enabled=True, serial_port='COM3',
                                                power_com='COM101', power_channel='4')])
        identity = ('original-job', run_id, 'old-revision')
        manifest = directory.parents[1] / 'run.json'
        manifest.write_text(json.dumps(dict(project_id=identifier, owner=identity[0], run_id=run_id,
                                            revision=identity[2], state='succeeded', operation='aging.start',
                                            updated_at=100)), encoding='utf-8')
        self.command('open', path)
        view = self.projects[0]
        self.assertEqual(view.configuration_identity, identity)
        sections = dict(view.configuration)
        self.assertIn(('配置版本', 'old-revision'), sections['项目版本'])
        self.assertEqual(dict(sections['程控电源物理输出']), {'DUT01': 'COM101/CH4'})
        self.assertTrue(all(not channel.power_output for channel in view.channels))
        self.assertEqual(view.saved_channel_bindings, ())
        context = self.adapter._service.projects.opened[identifier]
        current = ChannelConfigStore(context.config_dir / 'network_card_ip.ini')
        current.save_power_mapping([ChannelConfig('channel_1', enabled=True, vlan_name='VLAN201', serial_port='COM5',
                                                  power_com='COM105', power_channel='8')])
        self.command('refresh', identifier)
        self.assertEqual(self.projects[0].saved_channel_bindings, ())
        self.command('save', identifier)
        view = self.projects[0]
        binding, = view.saved_channel_bindings
        self.assertEqual((binding.number, binding.enabled, binding.vlan, binding.port, binding.power_output),
                         (1, True, 'VLAN201', 'COM5', 'COM105 / CH8'))
        self.assertEqual(dict(dict(view.configuration)['程控电源物理输出']), {'DUT01': 'COM101/CH4'})
        with patch('os.startfile') as explorer:
            self.command('open_project_directory', identifier, *identity)
            self.command('open_project_directory', identifier, identity[0], 'wrong-run', identity[2], expected_error=True)
            explorer.assert_called_once_with(str(directory), 'explore')

    def test_inventory_uses_committed_wiring_after_failed_save_and_flags_unreadable_revision(self):
        from line_check_assistant.config_store import ChannelConfig, ChannelConfigStore
        identifier = self.command('create', self.root / 'saved', '接线测试').project_id
        projects = self.adapter._service.projects
        context = projects.opened[identifier]
        draft = ChannelConfigStore(context.config_dir / 'network_card_ip.ini')
        draft.save([ChannelConfig('channel_2', vlan_name='VLAN102', enabled=False)])
        self.command('save', identifier)
        saved, = self.projects[0].saved_channel_bindings
        self.assertEqual((saved.number, saved.enabled, saved.vlan), (2, False, 'VLAN102'))
        draft.save([ChannelConfig('channel_2', serial_port='COM2')])
        with patch.object(projects, '_commit', side_effect=OSError('模拟提交失败')):
            self.command('save', identifier, expected_error=True)
        self.command('refresh', identifier)
        self.assertEqual(self.projects[0].saved_channel_bindings, (saved,))
        path = context.saved_root / 'Auto_power_on_off_tool/config/network_card_ip.ini'
        path.unlink()
        self.command('refresh', identifier)
        self.assertIsNone(self.projects[0].saved_channel_bindings)
        path.write_text('[broken', encoding='utf-8')
        self.command('refresh', identifier)
        self.assertIsNone(self.projects[0].saved_channel_bindings)

    def test_recent_projects_persist_reorder_and_forget_keeps_open_project(self):
        first_path, second_path = self.root / '一号工程', self.root / '二号工程'
        first = self.command('create', first_path, '一号工程').project_id
        second = self.command('create', second_path, '二号工程').project_id
        renamed = self.command('rename', first, '改名后的工程')
        expected = (('改名后的工程', str(first_path)), ('二号工程', str(second_path)))
        self.assertEqual(renamed.payload, expected)
        manifest = first_path / 'project.linecheck.json'
        original_manifest = manifest.read_bytes()
        self.close_adapter()
        self.results.clear()
        self.adapter = QtWorkspaceAdapter(SOURCE, directory=self.root / 'workspace')
        self.wait_for(lambda: (0, 'ready') in self.results)
        self.assertEqual(self.results[0, 'ready'].payload, (expected, ''))
        self.assertEqual([p.project_id for p in self.projects], [first, second])
        self.assertEqual(self.command('open', second_path).project_id, second)
        self.assertEqual(self.command('open', first_path).project_id, first)
        self.assertEqual(self.command('forget_recent', first).payload, expected[1:])
        self.assertEqual({p.project_id for p in self.projects}, {first, second})
        self.assertEqual(manifest.read_bytes(), original_manifest)
        recents = json.loads((self.root / 'workspace/recent_projects.json').read_text(encoding='utf-8'))
        self.assertEqual([item['project_id'] for item in recents], [second])

    def test_session_restores_only_open_projects_in_order_and_remembers_empty_dashboard(self):
        first, closed, last = [self.command('create', self.root / name, name).project_id for name in 'ABC']
        self.command('close', closed)
        self.command('forget_recent', first)
        with patch.object(QtWorkspaceAdapter, '_execution', side_effect=AssertionError('unexpected device execution')):
            self.assertEqual(self.restart_workspace(first), first)
            self.assertEqual([p.project_id for p in self.projects], [first, last])
            self.assertEqual(self.restart_workspace(), '')
            self.assertEqual([p.project_id for p in self.projects], [first, last])
        self.command('close', first)
        self.command('close', last)
        self.assertEqual(self.restart_workspace(), '')
        self.assertFalse(self.projects)
        self.assertTrue(self.results[0, 'ready'].payload[0])

    def test_open_project_reports_only_confirmed_external_lease_and_can_retry(self):
        import subprocess
        import sys
        from src.core.host_resource_lock import HostResourceLock
        path = self.root / 'locked'
        current = self.command('create', self.root / 'current', '当前项目').project_id
        project = self.command('create', path, '待打开项目').project_id
        self.command('close', project)
        store = self.adapter._service.projects
        prior = (path / 'project.linecheck.json').read_bytes()
        key = 'project:' + project
        namespace = HostResourceLock([key]).namespace
        script = ('import sys; from src.core.host_resource_lock import HostResourceLock; '
                  'lease = HostResourceLock([sys.argv[1]], sys.argv[2]).acquire(); '
                  'print("ready", flush=True); input(); lease.close()')
        with subprocess.Popen([sys.executable, '-c', script, key, namespace], cwd=SOURCE,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as holder:
            try:
                self.assertEqual(holder.stdout.readline().strip(), 'ready')
                result = self.command('open', path / 'project.linecheck.json', expected_error=True)
                self.assertTrue(result.project_occupied)
                self.assertEqual(result.error_title, '项目已被占用')
                self.assertIn('其他 DUTPilot 实例', result.error)
                self.assertIn('关闭该项目', result.error)
                self.assertEqual(set(store.leases), {current})
                self.assertEqual([p.project_id for p in self.projects], [current])
                self.assertEqual((path / 'project.linecheck.json').read_bytes(), prior)
                messages = [row.message for row in self.logs if row.level == 'ERROR']
                self.assertTrue(any('其他 DUTPilot 实例' in message for message in messages))
                for text in [result.error, *messages]:
                    self.assertNotIn('HostResourceBusy', text)
                    self.assertNotIn(project, text)
            finally:
                holder.communicate('\n', timeout=5)
        self.assertEqual(holder.returncode, 0)
        with HostResourceLock([key], reentrant=False):
            result = self.command('open', path, expected_error=True)
            self.assertFalse(result.project_occupied)
            self.assertEqual(result.error_title, '无法打开项目')
            self.assertIn('系统访问权限', result.error)
        retry = self.command('open', path)
        self.assertEqual(retry.project_id, project)
        self.assertFalse(retry.project_occupied)
        self.assertFalse(retry.error_title)

    def test_open_project_distinguishes_missing_corrupt_and_access_failures(self):
        from src.core.host_resource_lock import HostResourceBusy
        store = self.adapter._service.projects
        path = self.root / 'broken'
        missing = self.command('open', path, expected_error=True)
        self.assertIn('找不到', missing.error)
        self.assertFalse(missing.project_occupied)
        path.mkdir()
        manifest = path / 'project.linecheck.json'
        manifest.write_bytes(b'{invalid')
        invalid = self.command('open', path, expected_error=True)
        self.assertIn('格式', invalid.error)
        self.assertNotIn('JSON', invalid.error)
        self.assertFalse(invalid.project_occupied)
        self.assertEqual(manifest.read_bytes(), b'{invalid')
        for problem in (PermissionError('private'), HostResourceBusy('private'),
                        HostResourceBusy('private', external_key='serial:com17')):
            with patch.object(store, 'open', side_effect=problem):
                result = self.command('open', path, expected_error=True)
                self.assertIn('访问权限', result.error)
                self.assertNotIn('private', result.error)
                self.assertFalse(result.project_occupied)
                self.assertNotEqual(result.error_title, '项目已被占用')
        with patch.object(store, 'open', side_effect=ValueError('项目已被占用')):
            self.assertFalse(self.command('open', path, expected_error=True).project_occupied)
        with patch.object(store, 'open', side_effect=ValueError('private')):
            self.command('open', path, expected_error=True)
        self.assertFalse(store.leases)
        self.assertFalse(any('private' in row.message for row in self.logs))

    def test_session_skips_missing_locked_and_replaced_projects_and_restores_the_next(self):
        from src.core.host_resource_lock import HostResourceLock
        paths = [self.root / name for name in ('missing', 'locked', 'replaced', 'valid')]
        missing, locked, replaced, valid = [self.command('create', path, path.name).project_id for path in paths]
        self.adapter.begin_close(selected_project=missing)
        self.assertTrue(self.adapter.wait_closed(5))
        paths[0].rename(self.root / 'moved')
        manifest = paths[2] / 'project.linecheck.json'
        value = json.loads(manifest.read_text(encoding='utf-8'))
        value['project_id'] = missing
        manifest.write_text(json.dumps(value), encoding='utf-8')
        with HostResourceLock(['project:' + locked], reentrant=False):
            self.results.clear()
            self.adapter = QtWorkspaceAdapter(SOURCE, directory=self.root / 'workspace')
            self.wait_for(lambda: (0, 'ready') in self.results)
        self.assertEqual([p.project_id for p in self.projects], [valid])
        self.assertEqual(self.results[0, 'ready'].project_id, '')
        for path in paths[:3]:
            self.assertTrue(any(str(path) in row.message and row.level == 'WARN' for row in self.logs))
        self.assertEqual(set(self.adapter._service.projects.leases), {valid})
        self.assertEqual(self.adapter.missing_projects, {missing: str(paths[0])})
        wrong = self.command('open', paths[3], missing, expected_error=True)
        self.assertIn('身份', wrong.error)
        self.assertEqual(self.command('open', self.root / 'moved', missing).project_id, missing)
        self.assertFalse(self.adapter.missing_projects)

    def test_unreadable_session_keeps_workspace_available_for_manual_open(self):
        path = self.root / 'manual'
        project = self.command('create', path, '手动').project_id
        self.close_adapter()
        session = self.root / 'workspace/workspace_session.json'
        session.write_bytes(b'{invalid')
        self.results.clear()
        self.adapter = QtWorkspaceAdapter(SOURCE, directory=self.root / 'workspace')
        self.wait_for(lambda: (0, 'ready') in self.results)
        self.assertFalse(self.projects)
        self.assertEqual(session.read_bytes(), b'{invalid')
        self.assertTrue(any('会话无法读取' in row.message for row in self.logs))
        self.assertEqual(self.command('open', path).project_id, project)

    def test_update_rechecks_background_activity_and_requires_session_write(self):
        identifier = self.command('create', self.root / 'data', '更新前项目').project_id
        gate = self.adapter._service.maintenance
        gate.enter()
        try:
            self.adapter.begin_close(for_update=True, selected_project=identifier)
            self.wait_for(lambda: (0, 'close_rejected') in self.results)
            self.assertFalse(self.adapter.closed.is_set())
            self.assertFalse(self.adapter.update_close_complete)
        finally:
            gate.leave()
        self.results.clear()
        with patch.object(self.adapter._service, 'write_session', side_effect=PermissionError('fixture')) as write:
            self.adapter.begin_close({identifier: ''}, for_update=True, selected_project=identifier)
            self.wait_for(lambda: (0, 'close_rejected') in self.results)
        write.assert_called_once()
        self.assertFalse(gate.active)
        self.assertIn(identifier, self.adapter._service.projects.opened)
        self.assertFalse(self.adapter.closed.is_set())

    def test_session_write_failure_keeps_last_clean_exit_and_releases_projects(self):
        first = self.command('create', self.root / 'first', '上次项目').project_id
        self.assertEqual(self.restart_workspace(first), first)
        path = self.root / 'workspace/workspace_session.json'
        previous = path.read_bytes()
        self.command('create', self.root / 'next', '本次项目')
        with patch('src.services.workspace_service.atomic_json', side_effect=PermissionError):
            self.close_adapter()
        self.drain()
        self.assertFalse(self.adapter._service.projects.leases)
        self.assertEqual(path.read_bytes(), previous)
        self.assertTrue(any(row.level == 'WARN' and '会话保存失败' in row.message for row in self.logs))

    def test_corrupt_recents_warn_without_rewriting_at_startup(self):
        self.close_adapter()
        path = self.root / 'workspace/recent_projects.json'
        original = b'{bad fixture'
        path.write_bytes(original)
        self.results.clear()
        self.adapter = QtWorkspaceAdapter(SOURCE, directory=self.root / 'workspace')
        self.wait_for(lambda: (0, 'ready') in self.results)
        projects, warning = self.results[0, 'ready'].payload
        self.assertFalse(projects)
        self.assertIn('最近项目列表无法读取', warning)
        self.assertTrue(any(entry.message == warning for entry in self.logs))
        self.assertEqual(path.read_bytes(), original)

    def _history_project(self, name, event_count=1):
        from src.services.capability_jobs import CapabilityJobs

        project = self.command('create', self.root / name, name).project_id
        context = self.adapter._service.projects.opened[project]
        jobs = CapabilityJobs(context.history / 'ai/business', self.adapter._service.resources)
        try:
            with jobs.db:
                jobs.db.execute('INSERT INTO jobs(id,capability,state,created) VALUES(?,?,?,?)',
                                ('shared-job', 'aging.start', 'succeeded', 1))
                message = json.dumps(dict(channel=7, origin=name))
                jobs.db.executemany('INSERT INTO job_events(job_id,created,stage,message) VALUES(?,?,?,?)',
                                    [('shared-job', 1, 'aging', message)] * event_count)
        finally:
            jobs.close()
        return project

    def test_slow_sql_history_keeps_project_commands_available_and_read_results_in_order(self):
        from src.models.qt_log_history import HistoryEventFilter, job_event_channel

        first = self._history_project('history-A')
        second = self._history_project('history-B')
        started, release = threading.Event(), threading.Event()
        read_order = []

        def observe_query(stage, message):
            origin = json.loads(message)['origin']
            read_order.append(origin)
            if origin == 'history-A':
                started.set()
                if not release.wait(12):
                    raise AssertionError('test did not release the first SQL query')
            return job_event_channel(stage, message)

        with patch('src.services.qt_log_history.job_event_channel', side_effect=observe_query):
            try:
                options = (None, 'shared-job', HistoryEventFilter(channel=7))
                a = self.adapter.submit('history_events', first, *options)
                self.assertTrue(started.wait(3))
                b = self.adapter.submit('history_events', second, *options)
                saved = self.command('save', second)
                self.assertEqual(saved.project_id, second)
                self.assertEqual(read_order, ['history-A'])
                self.assertNotIn((a, 'history_events'), self.results)
                self.assertNotIn((b, 'history_events'), self.results)
            finally:
                release.set()
            self.wait_for(lambda: (a, 'history_events') in self.results and (b, 'history_events') in self.results)
        self.assertEqual(read_order, ['history-A', 'history-B'])
        for request, project, origin in ((a, first, 'history-A'), (b, second, 'history-B')):
            result = self.results[request, 'history_events']
            self.assertFalse(result.error, result.error)
            self.assertEqual(result.project_id, project)
            entry, = result.payload.entries
            self.assertEqual((entry.project_id, entry.run_id, entry.channel), (project, 'shared-job', 7))
            self.assertIn(origin, entry.message)

    def test_close_workspace_interrupts_active_sql_scan_and_settles_each_read_once(self):
        from src.models.qt_log_history import HistoryEventFilter, job_event_channel
        from src.services.qt_log_history import read_log_history

        first = self._history_project('closing-A', event_count=1200)
        second = self._history_project('closing-B')
        entered, finished = threading.Event(), threading.Event()
        cancel_events, interrupted = [], []

        def track_read(context, *args, closing_event=None):
            cancel_events.append(closing_event)
            try:
                return read_log_history(context, *args, closing_event=closing_event)
            except ValueError as error:
                interrupted.append(str(error))
                raise
            finally:
                finished.set()

        def wait_inside_sql(stage, message):
            if not entered.is_set():
                entered.set()
                # Resume the real SQLite scan once shutdown signals cancellation.
                cancel = cancel_events[0]
                if cancel is None or not cancel.wait(6):
                    raise AssertionError('active history read did not receive cancellation')
            return job_event_channel(stage, message)

        with patch('src.services.qt_log_history.read_log_history', side_effect=track_read), \
             patch('src.services.qt_log_history.job_event_channel', side_effect=wait_inside_sql):
            options = (None, 'shared-job', HistoryEventFilter(keyword='absent', channel=7))
            a = self.adapter.submit('history_events', first, *options)
            self.assertTrue(entered.wait(3))
            b = self.adapter.submit('history_events', second, *options)
            self.adapter.begin_close()
            self.assertTrue(self.adapter.wait_closed(4))
            self.assertTrue(finished.wait(3))
        self.assertEqual(len(cancel_events), 1)
        self.assertIsNotNone(cancel_events[0])
        self.assertTrue(cancel_events[0].is_set())
        self.assertTrue(interrupted, 'the running SQLite query must actually terminate on cancellation')
        _, _, results = self.adapter.take_updates()
        reads = [result for result in results if result.operation == 'history_events']
        self.assertCountEqual([(result.identifier, result.project_id) for result in reads], [(a, first), (b, second)])
        self.assertTrue(all(result.error and result.payload is None for result in reads))

    def test_close_project_releases_sql_reader_before_reopen_and_keeps_other_project_reads(self):
        from contextlib import closing, contextmanager
        import sqlite3
        from src.models.qt_log_history import HistoryEventFilter, job_event_channel
        from src.services.qt_log_history import job_database_path

        a = self._history_project('reopen-A')
        b = self._history_project('unaffected-B')
        store = self.adapter._service.projects
        original = store.opened[a]
        database = job_database_path(original)
        entered, release, connection_closed = threading.Event(), threading.Event(), threading.Event()
        close_observations, results = [], []
        close_project, take_updates = store.close, self.adapter.take_updates

        @contextmanager
        def observe_connection(connection):
            path = connection.execute('PRAGMA database_list').fetchone()[2]
            try:
                with closing(connection):
                    yield connection
            finally:
                if Path(path) == database:
                    connection_closed.set()

        def block_first_query(stage, message):
            if 'reopen-A' in message and not entered.is_set():
                entered.set()
                if not release.wait(12):
                    raise AssertionError('test did not release the SQLite query')
            return job_event_channel(stage, message)

        def observe_project_close(context):
            if context is original:
                close_observations.append(connection_closed.is_set())
            return close_project(context)

        def collect_results():
            updates = take_updates()
            results.extend(updates[2])
            return updates

        with patch('src.services.qt_log_history.closing', observe_connection), \
             patch('src.services.qt_log_history.job_event_channel', side_effect=block_first_query), \
             patch.object(store, 'close', side_effect=observe_project_close), \
             patch.object(self.adapter, 'take_updates', side_effect=collect_results):
            options = (None, 'shared-job', HistoryEventFilter(channel=7))
            try:
                active = self.adapter.submit('history_events', a, *options)
                self.assertTrue(entered.wait(3))
                queued = self.adapter.submit('history_events', a, *options)
                other = self.adapter.submit('history_events', b, *options)
                close_request = self.adapter.submit('close', a)
                second_close = self.adapter.submit('close', a)
                self.command('refresh')  # All preceding workspace commands were admitted.
                self.assertIs(store.opened[a], original)
                self.assertFalse(connection_closed.is_set())
                self.assertNotIn((close_request, 'close'), self.results)
                self.assertNotIn((second_close, 'close'), self.results)
                refused = self.command('open', original.root, expected_error=True)
                self.assertIn('正在关闭', refused.error)
            finally:
                release.set()
            self.wait_for(lambda: (second_close, 'close') in self.results and (other, 'history_events') in self.results)
            self.assertNotIn(a, store.opened)
            for receipt in (close_request, second_close):
                self.assertFalse(self.results[receipt, 'close'].error)
            self.assertEqual(close_observations, [True])
            with closing(sqlite3.connect(database)) as connection, connection:
                connection.execute('UPDATE job_events SET message=?', (json.dumps(dict(channel=7, origin='after-reopen')),))
            self.assertEqual(self.command('open', original.root).project_id, a)
            reopened = self.command('history_events', a, *options)
        reads = [r for r in results if r.operation == 'history_events']
        self.assertCountEqual([(r.identifier, r.project_id) for r in reads],
                              [(active, a), (queued, a), (other, b), (reopened.identifier, a)])
        for request in (active, queued):
            cancelled = self.results[request, 'history_events']
            self.assertTrue(cancelled.error)
            self.assertIsNone(cancelled.payload)
        other_result = self.results[other, 'history_events']
        self.assertFalse(other_result.error)
        self.assertIn('unaffected-B', other_result.payload.entries[0].message)
        self.assertIn('after-reopen', reopened.payload.entries[0].message)

    def test_slow_archive_reader_does_not_delay_workspace_work_or_exit(self):
        entered, release = threading.Event(), threading.Event()

        def blocked(directory, cursor):
            entered.set()
            release.wait(10)
            return None

        with patch('src.services.qt_archived_logs.read_workspace_log', side_effect=blocked):
            try:
                request = self.adapter.submit('archive_workspace_log', '', None)
                self.assertTrue(entered.wait(3))
                self.assertIsNotNone(self.command('refresh'))
                self.assertNotIn((request, 'archive_workspace_log'), self.results)
                self.assertIn('已有归档', self.command('archive_workspace_log', '', None, expected_error=True).error)
                self.adapter.begin_close()
                self.assertTrue(self.adapter.wait_closed(3))
                self.drain()
                self.assertIn('已取消归档', self.results[request, 'archive_workspace_log'].error)
            finally:
                release.set()

    def test_imported_connection_uses_original_encrypted_store_and_keeps_platform_disabled(self):
        from src.services.feishu_remote_store import FeishuConfigStore

        workspace = self.adapter._service
        self.assertEqual(self.command('imported_connection_choices').payload, ())
        directory = workspace.directory / 'platforms/imported/123456789abcdefghijk'
        candidate = FeishuConfigStore(SOURCE, directory=directory)
        imported = dict(app_id='cli_imported_fixture', app_secret='fixture-private-secret',
                        isolated=True, group='group-fixture', corp='tenant-fixture')
        candidate.save(imported)
        (directory / 'source.json').write_text(json.dumps({'name': '旧项目'}), encoding='utf-8')
        destination = workspace.platform_config('feishu')
        destination.save(dict(app_id='cli_previous_fixture', app_secret='previous-secret', isolated=True))
        previous = destination.path.read_bytes()
        original_candidate = candidate.path.read_bytes()
        choices = self.command('imported_connection_choices').payload
        identity, description = choices[0]
        self.assertEqual(description, '飞书 · 旧项目 · 12345678')
        self.assertNotIn('fixture-private-secret', repr(choices))
        self.assertEqual(destination.path.read_bytes(), previous)
        with patch('socket.socket', side_effect=AssertionError('selection cannot open a transport')):
            self.assertEqual(self.command('imported_connection_select', identity).payload, '飞书')
        saved = destination.load()
        self.assertEqual(saved['app_id'], 'cli_imported_fixture')
        self.assertEqual(saved['app_secret'], 'fixture-private-secret')
        self.assertTrue(saved['isolated'])
        self.assertFalse(any(saved[name] for name in ('enabled', 'group_enabled', 'p2p_enabled', 'push_enabled')))
        self.assertEqual(candidate.path.read_bytes(), original_candidate)
        self.assertIsNone(workspace.platforms['feishu'].transport)
        self.assertFalse(workspace.remote_projects)
        self.assertNotIn('fixture-private-secret', '\n'.join(entry.message for entry in self.logs))
        self.command('imported_connection_select', identity, expected_error=True)

    def test_imported_connection_rejects_changed_or_enabled_dingtalk_candidate(self):
        from src.services.dingtalk_remote_store import RemoteConfigStore
        from unittest.mock import PropertyMock

        workspace = self.adapter._service
        directory = workspace.directory / 'platforms/imported/123456789abcdefghijk'
        candidate = RemoteConfigStore(SOURCE, directory=directory)
        value = dict(client_id='fixture-app', client_secret='fixture-secret', robot_code='fixture-robot',
                     group='group-fixture', corp='tenant-fixture', webhook='fixture-webhook', isolated=True)
        candidate.save(value)
        (directory / 'source.json').write_text(json.dumps({'name': 'fixture'}), encoding='utf-8')
        destination = workspace.platform_config('dingtalk')
        destination.save(dict(client_id='old-fixture'))
        identity = self.command('imported_connection_choices').payload[0][0]
        pool = workspace.platforms['dingtalk']
        with patch.object(pool, 'transport', object()), patch.object(type(pool), 'idle', new_callable=PropertyMock, return_value=False):
            rejected = self.command('imported_connection_select', identity, expected_error=True)
            self.assertIn('等待连接退出', rejected.error)
        destination.save(dict(client_id='changed-fixture'))
        self.assertIn('已变化', self.command('imported_connection_select', identity, expected_error=True).error)
        identity = self.command('imported_connection_choices').payload[0][0]
        candidate.save(dict(value, enabled=True))
        self.assertIn('已变化', self.command('imported_connection_select', identity, expected_error=True).error)
        identity = self.command('imported_connection_choices').payload[0][0]
        self.assertIn('含有启用设置', self.command('imported_connection_select', identity, expected_error=True).error)
        self.assertEqual(destination.load()['client_id'], 'changed-fixture')

    def test_legacy_import_rejects_an_overlapping_destination_without_writes(self):
        config = self.root / 'legacy' / 'config'
        config.mkdir(parents=True)
        settings = config / 'test_project_config.ini'
        settings.write_bytes(b'[telnet]\n')
        path = config / 'nested'
        result = self.command('import_legacy', config, path, 'Invalid', expected_error=True)
        self.assertIn('不能包含彼此', result.error)
        self.assertFalse(path.exists())
        self.assertEqual(settings.read_bytes(), b'[telnet]\n')
        self.assertFalse(self.projects)

    def test_selected_channels_are_unknown_not_claimed_running(self):
        path = self.root / 'channels'
        identifier = self.command('create', path, 'channels').project_id
        self.assertEqual(self.projects[0].state, 'idle')
        self.assertEqual(self.projects[0].active_task_count, 0)
        self.assertIsNone(self.projects[0].progress)
        self.assertTrue(all(c.state in ('unknown', 'disabled') and c.cycle is None for c in self.projects[0].channels))
        self.assertIsNone(self.projects[0].success_count)

    def test_old_running_and_queued_history_never_starts_hardware(self):
        path = self.root / 'history'
        identifier = self.command('create', path, 'history').project_id
        self.command('close', identifier)
        for index, state in enumerate(('running', 'queued')):
            run = path / 'data/runs' / ('run' + str(index)) / 'run.json'
            run.parent.mkdir(parents=True)
            run.write_text(json.dumps(dict(project_id=identifier, owner='old' + str(index),
                run_id='old' + str(index), state=state, operation='aging.start', updated_at=time.time())), encoding='utf-8')
        with patch('serial.Serial', side_effect=AssertionError('physical serial must never open')):
            self.command('open', path)
            project = self.projects[0]
            self.assertEqual(project.state, 'unknown')
            self.assertEqual(project.active_task_count, 0)
            self.assertTrue(matches_project_filter(project, 'unknown'))
            self.assertFalse(matches_project_filter(project, 'queued'))
            self.assertEqual(project.test_type, '开关机挂测')
            self.assertIsNone(project.progress)
        self.assertEqual(json.loads((path / 'data/runs/run0/run.json').read_text())['state'], 'unknown')

    def test_start_time_follows_project_ledger_after_reopen(self):
        from datetime import datetime
        stamp = 1777777777
        for index, (value, expected) in enumerate((
                (stamp, '开始于 ' + datetime.fromtimestamp(stamp).strftime('%Y-%m-%d %H:%M:%S')),
                (None, '尚无开始时间'), ('broken', '开始时间待核实'))):
            path = self.root / f'archived-{index}'
            project_id = self.command('create', path, path.name).project_id
            self.command('close', project_id)
            run = path / 'data/runs' / f'batch-{index}' / 'run.json'
            run.parent.mkdir(parents=True)
            record = dict(project_id=project_id, owner=f'job-{index}', run_id=run.parent.name,
                          state='succeeded', operation='aging.start', updated_at=stamp + 90)
            if value is not None:
                record['started_at'] = value
            run.write_text(json.dumps(record), encoding='utf-8')
            self.command('open', path)
            project = next(p for p in self.projects if p.project_id == project_id)
            self.assertEqual((project.run_id, project.started_text), (run.parent.name, expected))
            self.assertEqual(project.active_task_count, 0)
            self.assertTrue(matches_project_filter(project, 'completed'))
            self.assertEqual(json.loads(run.read_text(encoding='utf-8')), record)

    def test_reopened_project_attention_uses_its_own_failed_task_receipt(self):
        import sqlite3
        for index, reason in enumerate(('模拟电源初始化失败', '模拟通信失败')):
            path = self.root / f'attention-{index}'
            identifier = self.command('create', path, path.name).project_id
            self.command('close', identifier)
            run_id = f'{index + 1:032x}'
            job_id = f'job-{index}'
            run = path / 'data/runs' / run_id / 'run.json'
            run.parent.mkdir(parents=True)
            run.write_text(json.dumps(dict(project_id=identifier, run_id=run_id, owner=job_id,
                state='failed', operation='aging.start', created_at=1, started_at=2,
                finished_at=3, updated_at=3)), encoding='utf-8')
            database = path / 'data/history/ai/business/capability_jobs.sqlite3'
            database.parent.mkdir(parents=True, exist_ok=True)
            from contextlib import closing
            with closing(sqlite3.connect(database)) as db, db:
                db.executescript('''CREATE TABLE jobs(id TEXT PRIMARY KEY, capability TEXT, state TEXT,
                    stage TEXT, updated REAL, result TEXT, payload TEXT);
                    CREATE TABLE job_events(id INTEGER PRIMARY KEY, job_id TEXT, created REAL, stage TEXT, message TEXT);''')
                db.execute('INSERT INTO jobs VALUES(?,?,?,?,?,?,?)', (job_id, 'aging.start', 'failed',
                    'failed', 3, json.dumps(dict(error=reason if index == 0 else '失败通道：[1]')),
                    json.dumps(dict(arguments=dict(channel_ids=[1])))))
                db.execute('INSERT INTO job_events(job_id,created,stage,message) VALUES(?,?,?,?)',
                           (job_id, 2, 'pipeline', reason))
                if index == 1:
                    db.execute('INSERT INTO job_events(job_id,created,stage,message) VALUES(?,?,?,?)',
                               (job_id, 2.5, 'history', json.dumps(dict(channel=1, cycle=8, status='failed', detail=reason))))
                    db.execute('INSERT INTO job_events(job_id,created,stage,message) VALUES(?,?,?,?)',
                               (job_id, 2.6, 'aging', json.dumps(dict(channel=1, status='failed', detail='测试失败，详细信息请查看执行日志'))))
            self.command('open', path)
            view = next(p for p in self.projects if p.project_id == identifier)
            self.assertEqual(view.attention_count, 1)
            entry, = view.attention_records
            self.assertEqual(entry.reason, reason)
            self.assertIn(reason, entry.related_events[0])
            self.assertEqual(entry.channel, None if index == 0 else 1)
        self.assertEqual({p.attention_records[0].reason for p in self.projects},
                         {'模拟电源初始化失败', '模拟通信失败'})

    def test_overview_reopens_unchecked_pretest_only_with_matching_project_job_evidence(self):
        import sqlite3
        path = self.root / 'overview-history'
        project_id = self.command('create', path, path.name).project_id
        self.command('close', project_id)
        for owner, state, created, updated in (('older', 'succeeded', 1, 5), ('latest', 'skipped', 2, 3)):
            run = path / 'data/runs' / owner / 'run.json'
            run.parent.mkdir(parents=True)
            run.write_text(json.dumps(dict(project_id=project_id, run_id=owner, owner=owner, state=state,
                operation='pretest.start' if state == 'skipped' else 'aging.start',
                started_at=created, created_at=created, updated_at=updated)), encoding='utf-8')
        database = path / 'data/history/ai/business/capability_jobs.sqlite3'
        database.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(database)
        self.addCleanup(connection.close)
        with connection:
            connection.execute('CREATE TABLE jobs(id TEXT PRIMARY KEY, capability TEXT, state TEXT, result TEXT)')
            connection.execute("INSERT INTO jobs VALUES('unrelated','pretest.start','skipped',?)",
                               (json.dumps(dict(outcome='unchecked')),))
        self.command('open', path)
        view, = self.projects
        self.assertFalse(matches_project_filter(view, 'completed'))
        self.assertFalse(matches_project_filter(view, 'unchecked'))
        self.assertEqual(view.overview_state, 'skipped')
        self.assertEqual(view.run_id, 'latest')
        self.assertNotEqual(view.test_type, '开关机挂测')
        from datetime import datetime
        self.assertEqual(view.started_text, datetime.fromtimestamp(2).strftime('开始于 %Y-%m-%d %H:%M:%S'))
        self.command('close', project_id)
        with connection:
            connection.execute("UPDATE jobs SET id='latest'")
        self.command('open', path)
        view, = self.projects
        self.assertTrue(matches_project_filter(view, 'unchecked'))
        self.assertFalse(matches_project_filter(view, 'completed'))
        self.assertTrue(matches_project_filter(view, 'attention'))
        # Earlier service variants returned a successful job plus the original
        # command counters. A positive unchecked count still prevents completion.
        self.command('close', project_id)
        record_path = path / 'data/runs/latest/run.json'
        record = json.loads(record_path.read_text(encoding='utf-8'))
        record_path.write_text(json.dumps(dict(record, state='succeeded')), encoding='utf-8')
        with connection:
            connection.execute("UPDATE jobs SET state='succeeded', result=? WHERE id='latest'",
                               (json.dumps(dict(result={'unchecked': 1})),))
        self.command('open', path)
        self.assertTrue(matches_project_filter(self.projects[0], 'unchecked'))
        self.command('close', project_id)
        with connection:
            connection.execute("UPDATE jobs SET result=? WHERE id='latest'",
                               (json.dumps(dict(result={'unchecked': 0, 'passed': 1})),))
        self.command('open', path)
        self.assertTrue(matches_project_filter(self.projects[0], 'completed'))

    def test_overview_uses_actual_resume_job_state_and_waits_for_cleanup(self):
        from types import SimpleNamespace
        project_id = self.command('create', self.root / 'overview-resume', '续跑').project_id
        project, = self.projects
        self.assertEqual(project.project_id, project_id)
        latest = dict(owner='resume', state='stopped', created_at=2)
        job = dict(status=dict(state='queued'))
        execution = SimpleNamespace(latest='original', jobs={'resume': job}, jobs_idle=False,
                                    resume=SimpleNamespace(recovery_job='resume', has_waiting=False))
        for raw, expected in (('queued', 'queued'), ('running', 'running'), ('stop_requested', 'stopping'),
                              ('stopped', 'stopping')):
            job['status']['state'] = raw
            self.assertEqual(self.adapter._overview_state(project, latest, (), execution), expected)
        execution.jobs_idle = True
        self.assertEqual(self.adapter._overview_state(project, latest, (), execution), 'stopped')
        execution.resume.has_waiting = True
        self.assertEqual(self.adapter._overview_state(project, latest, (), execution), 'queued')


    def test_reopen_releases_stale_serial_sessions_and_keeps_upgrade_verdicts(self):
        from types import SimpleNamespace
        import uuid
        from src.services.capability_jobs import CapabilityJobs
        from test_qt_log_history import QtLogHistoryTests

        identifier = self.command('create', self.root / 'interrupted', 'NP7287XGS').project_id
        context = self.adapter._service.projects.opened[identifier]
        jobs = CapabilityJobs(context.history / 'ai/business', SimpleNamespace())
        try:
            with jobs.db:
                for index, job in enumerate(('f0eb0967-fixture', '95a6b995-fixture')):
                    QtLogHistoryTests.insert_job(jobs, job, index)
                    jobs.db.execute("UPDATE jobs SET capability='firmware.upgrade', state='failed', "
                                    "stage='reconciled' WHERE id=?", (job,))
        finally:
            jobs.close()
        resources = self.adapter._service.resources
        group = uuid.uuid4().hex + ':' + identifier
        ports = ('COM14', 'COM15', 'COM16')
        with resources.lock, resources.fence.db:
            for port in ports:
                key = 'serial:qt-fixture-' + port.lower()
                resources.fence.db.execute('INSERT INTO fence VALUES(?,?,?)', (key, group, 'active'))
                resources.fence.db.execute('INSERT INTO workspace_owners VALUES(?,?,?,?,?)',
                    (f'serial-session:{identifier}:{port}', group, 'active', 'NP7287XGS', json.dumps([key])))
        with patch('src.services.power_worker_lifetime.power_worker_notice', return_value=''), \
                patch('serial.Serial', side_effect=AssertionError('recovery must never open serial')):
            self.restart_workspace(identifier)
            self.assertTrue(self.projects[0].can_start)
            resources = self.adapter._service.resources
            self.assertFalse(resources.unknown_for(identifier))
            self.assertEqual(resources.lease_entries(), ())
            execution = self.adapter._execution(self.adapter._service.projects.opened[identifier])
            execution._prepare_guard()
            history = self.command('history_jobs', identifier, None).payload.entries
        self.assertEqual([(job.job_id, job.state) for job in history],
                         [('95a6b995-fixture', 'failed'), ('f0eb0967-fixture', 'failed')])
        self.assertTrue(any('已释放失效占用' in entry.message for entry in self.logs))
        self.assertIsNone(execution.capabilities)

    def test_recovery_releases_only_unlocked_owners_and_retries_interrupted_transaction(self):
        import sqlite3
        import uuid
        from src.core.host_resource_lock import HostResourceLock

        identifier = self.command('create', self.root / 'release', '模拟资源').project_id
        resources = self.adapter._service.resources
        group = uuid.uuid4().hex + ':' + identifier
        free, held = 'serial:qt-fixture-release-free', 'serial:qt-fixture-release-held'
        with resources.lock, resources.fence.db:
            for owner, key in (('free-owner', free), ('held-owner', held)):
                resources.fence.db.execute('INSERT INTO fence VALUES(?,?,?)', (key, group, 'active'))
                resources.fence.db.execute('INSERT INTO workspace_owners VALUES(?,?,?,?,?)',
                    (owner, group, 'active', '模拟资源', json.dumps([key])))
        with patch('src.services.power_worker_lifetime.power_worker_notice', return_value=''):
            with HostResourceLock([held], reentrant=False):
                resources.recover_stale(identifier)
                self.assertEqual(resources.unknown_for(identifier), ('held-owner',))
                self.assertEqual([row.resource_key for row in resources.lease_entries()], [held])
            with patch.object(resources, '_refresh_fence', side_effect=sqlite3.OperationalError('fixture interrupted')):
                with self.assertRaises(sqlite3.OperationalError):
                    resources.recover_stale(identifier)
            self.assertEqual(resources.unknown_for(identifier), ('held-owner',))
            self.assertEqual([row.resource_key for row in resources.lease_entries()], [held])
            resources.acquire('fresh-owner', identifier, '模拟资源', (held,))
        self.assertFalse(resources.unknown_for(identifier))
        self.assertEqual([row.owner_id for row in resources.lease_entries()], ['fresh-owner'])
        resources.release('fresh-owner')

    def test_history_stops_only_the_selected_live_job_in_its_project(self):
        from test_qt_log_history import QtLogHistoryTests

        one = self.command('create', self.root / 'one', '有活动任务的项目').project_id
        other = self.command('create', self.root / 'other', '其他项目').project_id
        execution = self.adapter._execution(self.adapter._service.projects.opened[one])
        execution.instance_registry()
        jobs = execution.capabilities.jobs
        selected, unrelated, ended = 'active-one', 'active-other', 'already-ended'
        for index, identifier in enumerate((selected, unrelated, ended)):
            QtLogHistoryTests.insert_job(jobs, identifier, index)
        with jobs.lock, jobs.db:
            payload = json.dumps(dict(arguments=dict(channel_ids=[1]), resources=[]))
            jobs.db.execute('UPDATE jobs SET state=?,payload=? WHERE id IN (?,?)',
                            ('running', payload, selected, unrelated))
        def finish_fixture():
            with jobs.lock, jobs.db:
                jobs.threads.pop(selected, None)
                jobs.threads.pop(unrelated, None)
                jobs.db.execute('UPDATE jobs SET state=? WHERE id IN (?,?)',
                                ('stopped', selected, unrelated))

        self.addCleanup(finish_fixture)
        selected_control, other_control = Mock(), Mock()
        workers = {identifier: Mock(is_alive=Mock(return_value=True)) for identifier in (selected, unrelated)}
        with patch.dict(jobs.threads, workers), patch.dict(jobs.controls, {
                selected: selected_control, unrelated: other_control}):
            self.command('job_stop_active', other, selected, expected_error=True)
            self.command('job_stop_active', one, ended, expected_error=True)
            selected_control.request_stop.assert_not_called()
            stopped = self.command('job_stop_active', one, selected)
            self.assertEqual(stopped.payload['state'], 'stop_requested')
            self.command('job_stop_active', one, selected)
            selected_control.request_stop.assert_called_once()
            other_control.request_stop.assert_not_called()
        self.assertEqual(jobs._row(unrelated)['state'], 'running')


    def test_interrupted_power_worker_protects_original_resources_until_exit(self):
        from src.models.capabilities import CapabilityError
        from src.services.power_worker_lifetime import ACTIVE, UNVERIFIED

        first = self.command('create', self.root / 'interrupted-power', '原开关机项目').project_id
        second = self.command('create', self.root / 'other-job', '其它项目').project_id
        service = self.adapter._service
        context = service.projects.opened[first]
        identifier, other = 'interrupted-power-fixture', 'separate-job-fixture'
        snapshot = service.projects.snapshot(context)
        service.status.begin(context, identifier, snapshot, 'aging.start')
        service.status.update(identifier, 'running')
        old_key = 'serial:qt-fixture-interrupted-power'
        service.resources.acquire(identifier, first, context.identity.name, (old_key,))
        with patch('src.services.power_worker_lifetime.power_worker_notice', return_value=ACTIVE):
            self.restart_workspace(first)

        service = self.adapter._service
        context = service.projects.opened[first]
        resources = service.resources
        execution = self.adapter._execution(context)
        resources.acquire(other, second, '其它项目', ('serial:qt-fixture-separate-job',))
        self.addCleanup(lambda: resources.release(other) if not self.adapter.closed.is_set() else None)
        for notice in (ACTIVE, UNVERIFIED):
            with patch('src.services.power_worker_lifetime.power_worker_notice', return_value=notice):
                with self.assertRaisesRegex(CapabilityError, notice):
                    execution._prepare_guard()
                with self.assertRaisesRegex(CapabilityError, notice):
                    resources.acquire('other-request', second, '其它项目', (old_key,))
                self.assertIn(identifier, resources.unknown_for(first))

        with patch('src.services.power_worker_lifetime.power_worker_notice', return_value=''):
            execution._prepare_guard()
        self.assertFalse(resources.unknown_for(first))
        self.assertIn(other, resources.owners)
        ledger = json.loads((snapshot / 'run.json').read_text(encoding='utf-8'))
        self.assertEqual(ledger['state'], 'unknown')
        self.assertFalse(ledger.get('reconciled'))
        resources.release(other)

    def test_unconfirmed_dirty_close_keeps_worker_and_data_until_explicit_choice(self):
        path = self.root / 'dirty'
        identifier = self.command('create', path, 'dirty').project_id
        config = path / 'data/draft/Auto_power_on_off_tool/config/network_card_ip.ini'
        original = config.read_bytes()
        config.write_bytes(original + b'\n# unsaved test draft\n')
        self.command('refresh')
        self.assertTrue(self.projects[0].dirty)
        session = self.root / 'workspace/workspace_session.json'
        previous = b'{"projects":[],"selected_project":""}'
        session.write_bytes(previous)
        self.adapter.begin_close()
        self.wait_for(lambda: (0, 'close_rejected') in self.results)
        self.assertEqual(session.read_bytes(), previous)
        self.assertFalse(self.adapter.closed.is_set())
        self.assertFalse(self.adapter._service.release_closed_callbacks())
        self.assertEqual(self.adapter._service.emit, self.adapter._emit)
        self.assertTrue(callable(self.adapter._log_writer.report))
        self.assertIn(b'unsaved test draft', config.read_bytes())
        self.adapter.begin_close({identifier: 'discard'})
        self.assertTrue(self.adapter.wait_closed(5))
        self.assertEqual(config.read_bytes(), original)
        self.assertIsNone(self.adapter._log_writer.report)
        self.assertIsNone(self.adapter._service.resources.recovery_context)

    def test_invalid_operations_preserve_configuration_and_emit_failure(self):
        path = self.root / 'invalid'
        identifier = self.command('create', path, 'invalid').project_id
        before = (path / 'project.linecheck.json').read_bytes()
        self.command('create', path, 'cannot overwrite', expected_error=True)
        self.assertEqual((path / 'project.linecheck.json').read_bytes(), before)
        self.assertTrue(any(entry.level == 'ERROR' for entry in self.logs))
        self.assertEqual(self.projects[0].project_id, identifier)

    def test_refresh_is_coalesced_and_file_commands_run_off_main_thread(self):
        self.assertNotEqual(self.adapter.thread.ident, threading.main_thread().ident)
        with self.adapter.lock:
            first = self.adapter.submit('refresh')
            second = self.adapter.submit('refresh')
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.wait_for(lambda: (first, 'refresh') in self.results)

    def test_host_refresh_shares_one_reader_and_does_not_delay_project_commands(self):
        from src.models.network_adapter import AdapterIdentity
        entered, release = threading.Event(), threading.Event()
        order = []

        def read_serial():
            order.append('serial')
            entered.set()
            self.assertTrue(release.wait(5))
            return ['COM1800']

        def read_adapters():
            order.append('adapters')
            return (AdapterIdentity('VLAN147', 'fixture-inventory-guid'),)

        with patch('src.core.serial_inventory.list_serial_port_names', side_effect=read_serial), \
             patch('src.core.network_adapter.read_adapter_identities', side_effect=read_adapters):
            first = self.adapter.submit('refresh_inventory')
            self.assertTrue(entered.wait(5))
            second = self.adapter.submit('refresh_inventory')
            try:
                self.command('create', self.root / 'while-reading', '读取期间创建')
                self.assertNotIn((first, 'refresh_inventory'), self.results)
            finally:
                release.set()
            self.wait_for(lambda: (second, 'refresh_inventory') in self.results)
        early, late = (self.results[key, 'refresh_inventory'].payload for key in (first, second))
        self.assertEqual(early, dict(adapters=['VLAN147'], ports=['COM1800'], errors=[]))
        self.assertEqual(late, early)
        self.assertIsNot(late['ports'], early['ports'])
        self.assertEqual(order, ['serial', 'adapters'])
        resources = self.adapter._service.resources
        self.assertTrue(resources.inventory_ready)
        self.assertEqual(resources.aliases['vlan147'], 'fixture-inventory-guid')

    def test_startup_inventory_without_user_request_publishes_verified_identity(self):
        from src.models.network_adapter import AdapterIdentity
        resources = self.adapter._service.resources
        resources.inventory_ready = False
        with patch('src.core.serial_inventory.list_serial_port_names', return_value=['COM1800']), \
             patch('src.core.network_adapter.read_adapter_identities', return_value=(
                 AdapterIdentity('VLAN147', 'startup-fixture-guid'),)):
            # Internal request uses the ordinary refresh reader/publication path,
            # without consuming a GUI command receipt.
            self.adapter._request_inventory(None, 'refresh_inventory', ())
            self.wait_for(lambda: resources.inventory_ready)
        self.assertEqual(resources.aliases['vlan147'], 'startup-fixture-guid')
        self.assertFalse(any(key[0] is None for key in self.results))

    def test_host_refresh_does_not_modify_existing_serial_session_lease(self):
        from src.models.network_adapter import AdapterIdentity
        resources = self.adapter._service.resources
        resources.inventory_ready = False
        owner = 'serial-session:fixture-project:COM1800'
        resources.acquire(owner, 'fixture-project', '模拟串口监控', ('serial:COM1800',))
        try:
            existing = dict(resources.owners)
            with patch('src.core.serial_inventory.list_serial_port_names', return_value=['COM1800']), \
                 patch('src.core.network_adapter.read_adapter_identities', return_value=(
                     AdapterIdentity('VLAN147', 'fixture-verified-guid'),)):
                self.command('refresh_inventory')
            self.assertEqual(resources.owners, existing)
            self.assertTrue(resources.inventory_ready)
            self.assertEqual(resources.aliases['vlan147'], 'fixture-verified-guid')
        finally:
            resources.release(owner)

    def test_host_refresh_keeps_existing_resource_authority_and_ignores_late_results_on_exit(self):
        from src.models.network_adapter import AdapterIdentity
        resources = self.adapter._service.resources
        resources.register_adapter('fixture-inventory', 'old-scan-guid')
        resources.inventory_ready = True
        resources.acquire('inventory-fixture', 'fixture-project', '模拟占用', ('adapter:fixture-inventory',))
        existing = dict(resources.owners)
        try:
            with patch('src.core.serial_inventory.list_serial_port_names', return_value=[]), \
                 patch('src.core.network_adapter.read_adapter_identities', return_value=(
                    AdapterIdentity('fixture-inventory', 'new-scan-guid'),)):
                outcome = self.command('refresh_inventory').payload
            self.assertEqual(outcome['adapters'], ['fixture-inventory'])
            self.assertEqual(resources.aliases['fixture-inventory'], 'old-scan-guid')

            self.assertEqual(resources.owners, existing)
            self.assertTrue(resources.inventory_ready)
        finally:
            resources.release('inventory-fixture')

        entered, release, read_finished = threading.Event(), threading.Event(), threading.Event()

        def blocked_scan():
            entered.set()
            try:
                self.assertTrue(release.wait(5))
                return (AdapterIdentity('fixture-inventory', 'late-scan-guid'),)
            finally:
                read_finished.set()

        with patch('src.core.serial_inventory.list_serial_port_names', return_value=[]), \
             patch('src.core.network_adapter.read_adapter_identities', side_effect=blocked_scan):
            pending = self.adapter.submit('refresh_inventory')
            try:
                self.assertTrue(entered.wait(5))
                self.adapter.begin_close()
                self.assertTrue(self.adapter.wait_closed(4))
                self.drain()
                self.assertIn('已跳过', self.results[pending, 'refresh_inventory'].error)
            finally:
                release.set()
                self.assertTrue(read_finished.wait(5))
            self.assertEqual(resources.aliases['fixture-inventory'], 'old-scan-guid')

    def test_host_refresh_does_not_replace_a_newer_verified_adapter_binding(self):
        from src.models.network_adapter import AdapterIdentity
        resources = self.adapter._service.resources
        entered, release = threading.Event(), threading.Event()

        def read_adapters():
            entered.set()
            self.assertTrue(release.wait(5))
            return (AdapterIdentity('VLAN147', 'earlier-scan-guid'),)

        with patch('src.core.serial_inventory.list_serial_port_names', return_value=[]), \
             patch('src.core.network_adapter.read_adapter_identities', side_effect=read_adapters):
            pending = self.adapter.submit('refresh_inventory')
            try:
                self.assertTrue(entered.wait(5))
                resources.register_adapter('VLAN147', 'newly-verified-guid')
                resources.inventory_ready = True
            finally:
                release.set()
            self.wait_for(lambda: (pending, 'refresh_inventory') in self.results)
        self.assertEqual(resources.aliases['vlan147'], 'newly-verified-guid')
        self.assertTrue(resources.inventory_ready)
        self.assertEqual(self.results[pending, 'refresh_inventory'].payload['adapters'], ['VLAN147'])

    def test_bad_configuration_admission_releases_the_project_lease(self):
        path = self.root / 'bad-config'
        identifier = self.command('create', path, 'bad-config').project_id
        self.command('close', identifier)
        config = path / 'data/draft/Auto_power_on_off_tool/config/network_card_ip.ini'
        original = config.read_bytes()
        config.write_text('not an ini section\n', encoding='utf-8')
        self.command('open', path, expected_error=True)
        self.assertNotIn(identifier, self.adapter._service.projects.opened)
        self.assertEqual(config.read_text(encoding='utf-8'), 'not an ini section\n')
        config.write_bytes(original)
        self.command('open', path)
        self.assertEqual(self.projects[0].project_id, identifier)

    def test_environment_check_can_stop_independently_during_another_pipeline(self):
        from qt_execution_fakes import ControlledPipeline, configure_project
        first = self.command('create', self.root / 'pipeline', '全流程项目').project_id
        second = self.command('create', self.root / 'line', '环境项目').project_id
        workspace = self.adapter._service
        identities = configure_project(workspace, workspace.projects.opened[first], (1,))
        identities += configure_project(workspace, workspace.projects.opened[second], (8,), 'COM103')
        pipeline, line = ControlledPipeline(), ControlledPipeline()

        def factory(config, emit):
            return (pipeline if config.enabled_channels[0].section == 'channel_1' else line).factory(config, emit)

        try:
            with patch('src.core.network_adapter.read_adapter_identities', return_value=identities), \
                    patch('src.services.line_check_resources.adapters_ipv4', return_value=[]), \
                    patch('src.services.capability_device_services.PipelineOrchestrator', factory):
                pending = self.command('prepare_execution', first, 'pipeline.start', ('env_check', 'legacy_power_test')).payload
                self.command('confirm_execution', first, pending.token)
                self.assertTrue(pipeline.started.wait(3))
                pending = self.command('prepare_execution', second, 'pipeline.start', ('env_check',)).payload
                project = next(p for p in self.projects if p.project_id == second)
                self.assertTrue(project.can_start)
                self.assertTrue(project.can_use_single_power)
                job = self.command('confirm_execution', second, pending.token).payload
                self.assertTrue(line.started.wait(3))
                self.command('stop_execution', second, job)
                self.assertTrue(line.stop_observed.wait(3))
                self.assertIn('source-ip:192.0.2.8', workspace.resources.owners[job][1])
                line.release_stop.set()
                self.wait_for(lambda: job not in workspace.resources.owners)
                self.assertEqual({first}, {p for p, _ in workspace.resources.owners.values()})
                self.assertFalse(pipeline.stop_observed.is_set())
        finally:
            for engine in (pipeline, line):
                engine.finish.set()
                engine.release_stop.set()

    def test_version_query_uses_only_confirmed_dut_during_peer_pipeline(self):
        from qt_execution_fakes import ControlledPipeline, configure_project, fixture_ipv4
        from src.services.device_project_info_service import DeviceProjectInfo

        first = self.command('create', self.root / 'aging-version', '后台挂测').project_id
        second = self.command('create', self.root / 'query-version', '版本项目').project_id
        workspace = self.adapter._service
        identities = configure_project(workspace, workspace.projects.opened[first], (1,))
        identities += configure_project(workspace, workspace.projects.opened[second], (7, 8), 'COM103')
        engine = ControlledPipeline()
        self.addCleanup(engine.finish.set)
        self.addCleanup(engine.release_stop.set)
        interfaces = fixture_ipv4(identities)
        with patch('src.core.network_adapter.read_adapter_identities', return_value=identities), \
                patch('src.services.line_check_resources.adapters_ipv4', return_value=interfaces) as read_ips, \
                patch('src.services.capability_device_services.PipelineOrchestrator', engine.factory), \
                patch('src.services.qt_version_query.query_device_project_info',
                      return_value=DeviceProjectInfo('版本 07', '内部版本 07', '编译时间')) as query:
            pending = self.command('prepare_execution', first, 'pipeline.start', ('env_check', 'legacy_power_test')).payload
            running = self.command('confirm_execution', first, pending.token).payload
            self.assertTrue(engine.started.wait(3))
            editor = self.command('configuration_open', second).payload
            values = dict(token=editor.token, revision=editor.revision, channel=7,
                          telnet=dict(editor.values['telnet'], login_success_flag='>'))

            def preview():
                return self.command('configuration_version_preview', second, values).payload

            def execute(prompt, *, blocked=False):
                return self.command('configuration_version_execute', second,
                    dict(token=editor.token, confirmation=prompt['confirmation']), expected_error=blocked)

            for resource in ('adapter:' + identities[1].interface_guid, 'source-ip:192.0.2.7', 'serial:COM7'):
                with self.subTest(resource=resource):
                    prompt = preview()
                    workspace.resources.acquire('late-conflict', first, '后台挂测', (resource,))
                    try:
                        self.assertIn('后台挂测', execute(prompt, blocked=True).error)
                        query.assert_not_called()
                    finally:
                        workspace.resources.release('late-conflict')
            prompt = preview()
            moved = [dict(row, index=row['index'] + 50) if row['name'] == 'VLAN107' else row for row in interfaces]
            read_ips.return_value = moved
            self.assertIn('已变化', execute(prompt, blocked=True).error)
            read_ips.return_value = interfaces
            query.assert_not_called()
            workspace.resources.acquire('unselected', first, '占用未选 DUT', ('serial:COM8',))
            try:
                view = execute(preview()).payload
                version = self.adapter._executions[second].version_query
                self.wait_for(lambda: view.job_id not in workspace.resources.owners)
                self.command('refresh')
                result = version.snapshot()
                self.assertEqual(result.state, 'succeeded', result.error)
                self.assertEqual((result.job_id, result.channel, result.values[0]), (view.job_id, 7, '版本 07'))
                query.assert_called_once()
                self.assertEqual((query.call_args.args[0].bind_ip, query.call_args.args[0].device_host),
                                 ('192.0.2.7', '192.0.2.200'))
                self.assertIn(running, workspace.resources.owners)
                self.assertFalse(engine.stop_observed.is_set())
            finally:
                workspace.resources.release('unselected')

    def test_property_capture_checks_resources_and_stops_independently_during_peer_aging(self):
        from functools import partial
        from qt_execution_fakes import ControlledPipeline, configure_project, configure_property_pretest
        from src.models.property_consistency import FILE_NAME
        from src.services.project_profile_store import read_project_profile, write_project_profile
        from src.services.project_store import atomic_json
        from src.services.property_consistency_run import capture_baseline_rows

        first = self.command('create', self.root / 'aging', '挂测项目').project_id
        second = self.command('create', self.root / 'capture', '采集项目').project_id
        workspace = self.adapter._service
        aging, capture = (workspace.projects.opened[key] for key in (first, second))
        identities = configure_project(workspace, aging, (1,))
        identities += configure_project(workspace, capture, (8, 9, 10), 'COM103')
        settings, history = configure_property_pretest(workspace, capture, captured=(8, 9))
        profile = read_project_profile(capture.config_dir)
        targets = profile['duts'][:2]
        targets[0]['hardware_id'] = 'LAB-8'
        write_project_profile(capture.config_dir, profile)
        settings['items'][0]['dut_ids'] = [target['dut_id'] for target in targets]
        atomic_json(capture.config_dir / FILE_NAME, settings)
        workspace.projects.save(capture)

        interfaces = [dict(name=item.alias, guid=item.interface_guid, up=True, index=index,
                           addresses=[(f'192.0.2.{int(item.alias[4:]) - 100}', 24)])
                      for index, item in enumerate(identities, 1)]
        runtime_inventory = Mock(return_value=interfaces)
        collected = ({settings['items'][0]['id']: '02:01:02:03:04:05'}, '', 1)
        query = Mock(return_value=collected)
        engine = ControlledPipeline()
        self.addCleanup(engine.finish.set)
        self.addCleanup(engine.release_stop.set)

        with patch('src.core.network_adapter.read_adapter_identities', return_value=identities), \
                patch('src.services.line_check_resources.adapters_ipv4', return_value=interfaces) as read_ips, \
                patch('src.services.capability_device_services.PipelineOrchestrator', engine.factory), \
                patch('src.services.qt_property_capture.capture_baseline_rows',
                      partial(capture_baseline_rows, query=query, inventory=runtime_inventory)):
            pending = self.command('prepare_execution', first, 'aging.start').payload
            aging_job = self.command('confirm_execution', first, pending.token).payload
            self.assertTrue(engine.started.wait(3))
            editor = self.command('configuration_open', second).payload
            args = dict(token=editor.token, revision=editor.revision)
            execution = self.adapter._executions[second]

            def submit(expected_error=False):
                return self.command('configuration_property_capture', second, args, expected_error=expected_error)

            def result(view, state):
                job_id = view['job_id']
                self.wait_for(lambda: job_id not in workspace.resources.owners)
                status = execution.capabilities.jobs.status(job_id, execution.jobs[job_id]['authority'])
                self.assertEqual(status['state'], state, status['result'])
                self.command('refresh')
                row = next(row for row in self.projects if row.project_id == second)
                self.assertEqual(row.property_capture['state'], state)
                return status['result']

            for key in ('adapter:' + identities[1].interface_guid, 'source-ip:192.0.2.9', 'serial:COM9',
                        'dut:hardware:lab-8'):
                with self.subTest(resource=key):
                    workspace.resources.acquire('capture-conflict', first, '挂测项目', (key,))
                    try:
                        self.assertIn('挂测项目', submit(expected_error=True).error)
                    finally:
                        workspace.resources.release('capture-conflict')
            with patch.dict(workspace.resources.owners, {aging_job: (first, ('power:com102',))}):
                self.assertIn('任务资源待核实', submit(expected_error=True).error)

            changed = [dict(row, addresses=[*row['addresses'], ('192.0.2.81', 24)])
                       if row['name'] == 'VLAN108' else row for row in interfaces]
            read_ips.side_effect = [interfaces, changed]
            self.assertIn('准入时变化', submit(expected_error=True).error)
            read_ips.side_effect = None
            self.assertEqual(set(workspace.resources.owners), {aging_job})
            query.assert_not_called()

            runtime_inventory.return_value = [dict(row, guid='changed-guid') if row['name'] == 'VLAN109' else row
                                              for row in interfaces]
            self.assertIn('未下发属性查询', result(submit().payload, 'failed')['error'])
            query.assert_not_called()
            self.assertEqual(len(history.page()['rows']), 2)
            runtime_inventory.return_value = interfaces

            workspace.resources.acquire('unselected-dut', first, '挂测项目', ('source-ip:192.0.2.10',))
            try:
                finished = submit().payload
                self.assertEqual(len(result(finished, 'succeeded')['result']), 2)
            finally:
                workspace.resources.release('unselected-dut')
            self.assertEqual([call.args[1]['source'] for call in query.call_args_list], ['192.0.2.8', '192.0.2.9'])
            self.assertEqual({call.args[1]['target'] for call in query.call_args_list}, {'192.0.2.200'})
            confirmed = self.command('configuration_property_confirm', second, dict(token=editor.token)).payload
            self.assertEqual(confirmed['batch'], finished['job_id'])

            entered = threading.Event()
            finish_read = threading.Event()
            self.addCleanup(finish_read.set)

            def wait_for_cancel(directory, binding, items, deadline, cancelled, emit):
                entered.set()
                if not finish_read.wait(5) or not cancelled():
                    raise AssertionError('采集未收到停止请求')
                return {}, 'stop_requested', 1

            query.side_effect = wait_for_cancel
            stopped = submit().payload
            self.assertTrue(entered.wait(3))
            self.assertIn('source-ip:192.0.2.8', workspace.resources.owners[stopped['job_id']][1])
            self.command('configuration_property_stop', second, dict(token=editor.token))
            finish_read.set()
            result(stopped, 'stopped')
            self.assertEqual(set(workspace.resources.owners), {aging_job})
            self.assertFalse(engine.stop_observed.is_set())
            self.assertEqual(len(history.page()['rows']), 2)

    def test_pretest_during_peer_aging_checks_only_confirmed_resources_and_stops_independently(self):
        from src.models.test_item_pretest_models import PretestResult
        from qt_execution_fakes import ControlledPipeline, configure_project

        first = self.command('create', self.root / 'aging', '项目 A').project_id
        second = self.command('create', self.root / 'pretest', '项目 B').project_id
        workspace = self.adapter._service
        identities = configure_project(workspace, workspace.projects.opened[first], (1,))
        identities += configure_project(workspace, workspace.projects.opened[second], (8, 9), 'COM103')
        identity = next(item for item in identities if item.alias == 'VLAN108')
        engine = ControlledPipeline()
        self.addCleanup(engine.finish.set)
        self.addCleanup(engine.release_stop.set)
        entered, stopped = threading.Event(), threading.Event()

        def run(request, cancel, log):
            entered.set()
            if not cancel.wait(4):
                raise AssertionError('预备测试没有收到停止请求')
            stopped.set()
            return PretestResult(total=1, cancelled=True)

        def inventory(address):
            return [dict(name='VLAN108', guid=identity.interface_guid, addresses=((address, 24),))]

        with patch('src.core.network_adapter.read_adapter_identities', return_value=identities), \
                patch('src.services.capability_device_services.PipelineOrchestrator', engine.factory), \
                patch('src.services.line_check_resources.adapters_ipv4', return_value=[]) as read_ips, \
                patch('src.services.qt_pretest.run_pretest', side_effect=run) as runner:
            pending = self.command('prepare_execution', first, 'aging.start').payload
            aging_job = self.command('confirm_execution', first, pending.token).payload
            self.assertTrue(engine.started.wait(3))
            payload = self.open_pretest(second)

            def execute(expected_error=False):
                preview = self.command('configuration_pretest_preview', second, payload).payload
                self.assertEqual([target['number'] for target in preview['targets']], [8, 9])
                return self.command('configuration_pretest_execute', second,
                    dict(token=payload['token'], confirmation=preview['confirmation'], channel_ids=[8]),
                    expected_error=expected_error)

            for key in ('adapter:VLAN108', 'source-ip:192.0.2.8', 'serial:COM8'):
                with self.subTest(key=key):
                    workspace.resources.acquire('fixture-conflict', first, '项目 A', (key,))
                    try:
                        self.assertIn('项目 A', execute(expected_error=True).error)
                    finally:
                        workspace.resources.release('fixture-conflict')
            read_ips.return_value = inventory('192.0.2.1')
            self.assertIn('192.0.2.1', execute(expected_error=True).error)
            read_ips.side_effect = [inventory('192.0.2.80'), inventory('192.0.2.81')]
            self.assertIn('准入时变化', execute(expected_error=True).error)
            self.assertEqual(set(workspace.resources.owners), {aging_job})
            runner.assert_not_called()

            read_ips.side_effect = None
            read_ips.return_value = inventory('192.0.2.80')
            workspace.resources.acquire('unselected', first, '项目 A', ('source-ip:192.0.2.9',))
            try:
                pretest_job = execute().payload
                self.assertTrue(entered.wait(3))
                self.assertEqual([row.section for row in runner.call_args.args[0].channels], ['channel_8'])
                self.assertIn('source-ip:192.0.2.80', workspace.resources.owners[pretest_job][1])
                self.command('configuration_pretest_stop', second, dict(token=payload['token']))
                self.assertTrue(stopped.wait(3))
                self.wait_for(lambda: pretest_job not in workspace.resources.owners)
            finally:
                workspace.resources.release('unselected')
            self.assertIn(aging_job, workspace.resources.owners)
            self.assertFalse(engine.stop_observed.is_set())

    def test_pretest_during_continuous_monitor_blocks_the_same_physical_dut(self):
        from qt_execution_fakes import configure_project
        from src.models.test_item_pretest_models import PretestResult
        from src.services.project_profile_store import write_project_profile

        first = self.command('create', self.root / 'continuous', '持续业务项目').project_id
        second = self.command('create', self.root / 'pretest', '预备测试项目').project_id
        workspace = self.adapter._service
        active, local = (workspace.projects.opened[key] for key in (first, second))
        identities = configure_project(workspace, active, (1,))
        identities += configure_project(workspace, local, (8, 9), 'COM103')
        write_project_profile(active.config_dir, dict(test_type='service_aging',
            type_config=dict(target_hours=1, collectors=['voice']),
            duts=[dict(label='语音样机', hardware_id='LAB-SHARED', channel=1)]))
        write_project_profile(local.config_dir, dict(test_type='power_cycle', type_config=dict(target_cycles=10),
            duts=[dict(label=f'样机 {number}', hardware_id=hardware, channel=number)
                  for number, hardware in ((8, 'LAB-SHARED'), (9, 'LAB-OTHER'))]))
        workspace.projects.save(active)
        workspace.projects.save(local)

        with patch('src.core.network_adapter.read_adapter_identities', return_value=identities), \
                patch('src.services.line_check_resources.adapters_ipv4', return_value=[]), \
                patch('src.services.qt_pretest.run_pretest', return_value=PretestResult(1, 1, passed=1)) as runner:
            pending = self.command('prepare_execution', first, 'service_aging.start').payload
            monitoring_job = self.command('confirm_execution', first, pending.token).payload
            monitor = self.adapter._executions[first].service_aging.service
            self.wait_for(lambda: monitor.snapshot().get('state') == 'running')
            payload = self.open_pretest(second)
            preview = self.command('configuration_pretest_preview', second, payload).payload
            result = self.command('configuration_pretest_execute', second,
                dict(token=payload['token'], confirmation=preview['confirmation'], channel_ids=[8]), expected_error=True)
            self.assertIn('持续业务项目', result.error)
            runner.assert_not_called()

            preview = self.command('configuration_pretest_preview', second, payload).payload
            self.command('configuration_pretest_execute', second,
                         dict(token=payload['token'], confirmation=preview['confirmation'], channel_ids=[9]))
            self.wait_for(lambda: self.adapter._executions[second].idle)
            runner.assert_called_once()
            self.assertEqual([row.section for row in runner.call_args.args[0].channels], ['channel_9'])
            self.assertEqual(monitor.snapshot().get('state'), 'running')
            self.command('stop_execution', first, monitoring_job)
            self.wait_for(lambda: monitor.snapshot().get('state') == 'stopped')

    def test_project_local_tool_settings_save_during_peer_pipeline(self):
        from line_check_assistant.network_ops import factory_bind_ip_for
        from line_check_assistant.onu_registration_store import OnuRegistrationStore
        from line_check_assistant.sample_upgrade_settings_store import SampleUpgradeSettingsStore
        from qt_execution_fakes import ControlledPipeline, configure_project
        from test_qt_parameter_writer import ParameterHarness, make_table

        first = self.command('create', self.root / 'pipeline', '正在运行').project_id
        second = self.command('create', self.root / 'settings', '本地设置').project_id
        workspace = self.adapter._service
        active, local = (workspace.projects.opened[key] for key in (first, second))
        identities = configure_project(workspace, active, (2,))
        identities += configure_project(workspace, local, (1, 7), 'COM103')
        original = {path.name: path.read_bytes() for path in active.config_dir.glob('*.ini')}
        engine = ControlledPipeline()
        self.addCleanup(engine.finish.set)
        self.addCleanup(engine.release_stop.set)

        with patch('src.core.network_adapter.read_adapter_identities', return_value=identities), \
                patch('src.services.capability_device_services.PipelineOrchestrator', engine.factory), \
                patch('serial.Serial', side_effect=AssertionError('physical hardware forbidden')):
            pending = self.command('prepare_execution', first, 'pipeline.start', ('env_check', 'legacy_power_test')).payload
            job = self.command('confirm_execution', first, pending.token).payload
            self.assertTrue(engine.started.wait(3))
            table = make_table(self.root / 'fixture.xlsx')
            parameter = self.command('parameter_show', second, {}).payload
            selection = dict(table_path=str(table), channel_ids=[1, 7], parallel_count=1,
                             clear_parameters=False, exit_aging=False)
            checked = self.command('parameter_select_table', second,
                                   dict(token=parameter['token'], selection=selection)).payload
            self.assertTrue(checked['ok'])
            parameter = self.command('parameter_show', second, {}).payload
            self.command('parameter_save', second, dict(token=parameter['token'],
                settings=dict(parameter['settings'], initial_username='fixture-operator', initial_password='fixture-password')))
            upgrade = self.command('upgrade_show', second, {}).payload
            self.command('upgrade_save', second, dict(token=upgrade['token'],
                settings=dict(upgrade['defaults'], username='fixture-upgrader', password='fixture-upgrade-password')))
            onu = self.command('onu_show', second, {}).payload
            onu['profiles']['C300']['username'] = 'fixture-olt'
            self.command('onu_save_profile', second, dict(token=onu['token'], profiles=onu['profiles'], family='C300'))
            self.command('onu_save_business', second, dict(token=onu['token'], family='C300',
                business=dict(onu['business']['C300'], onu_type='fixture-onu')))

            saved = SampleUpgradeSettingsStore(local.config_dir / 'sample_upgrade_settings.ini').load()
            self.assertEqual((saved.parameter_table_path, saved.parameter_initial_username, saved.username),
                             (str(table), 'fixture-operator', 'fixture-upgrader'))
            saved_onu = OnuRegistrationStore(local.config_dir / 'onu_registration.ini').load()
            self.assertEqual((saved_onu.c300_username, saved_onu.c300_onu_type), ('fixture-olt', 'fixture-onu'))
            self.assertEqual({path.name: path.read_bytes() for path in active.config_dir.glob('*.ini')}, original)
            self.assertEqual(set(workspace.resources.owners), {job})
            self.assertFalse(engine.stop_observed.is_set())
            harness = ParameterHarness()
            worker = self.adapter._executions[second]
            parameter = self.command('parameter_show', second, {}).payload
            with patch.object(worker.capabilities.parameters, 'runner', harness.run):
                prompt = self.command('parameter_preview', second, dict(token=parameter['token'], selection=selection)).payload
                factory = factory_bind_ip_for('192.0.2.7')
                workspace.resources.acquire('factory-source', first, '正在运行', ('source-ip:' + factory,))
                try:
                    result = self.command('parameter_execute', second, dict(token=parameter['token'],
                        confirmation=prompt['confirmation']), expected_error=True)
                    self.assertIn('正在运行', result.error)
                    self.assertFalse(harness.calls)
                finally:
                    workspace.resources.release('factory-source')
                prompt = self.command('parameter_preview', second, dict(token=parameter['token'], selection=selection)).payload
                result = self.command('parameter_execute', second, dict(token=parameter['token'],
                    confirmation=prompt['confirmation'])).payload
                self.assertTrue(harness.entered.wait(3))
                self.wait_for(lambda: worker.idle)
                report = self.command('parameter_poll', second, dict(token=parameter['token'])).payload
                self.assertEqual(report['state'], 'succeeded')
                self.assertEqual(result['job'], report['job'])
            self.command('configuration_pretest_preview', second, self.open_pretest(second))
            self.assertFalse(engine.stop_observed.is_set())

    def test_dut_upgrade_and_olt_follow_their_resources_during_peer_pipeline(self):
        from dataclasses import replace
        from line_check_assistant.sample_upgrade_settings_store import SampleUpgradeSettingsStore
        from qt_dut_fakes import DutHarness
        from qt_execution_fakes import ControlledPipeline, configure_project, fixture_ipv4
        from test_qt_firmware_upgrade import UpgradeHarness
        from test_qt_onu_query import OnuHarness, configure_onu

        first = self.command('create', self.root / 'tool-peer', '挂测项目').project_id
        second = self.command('create', self.root / 'tools-project', '独立资源项目').project_id
        workspace = self.adapter._service
        project = workspace.projects.opened[second]
        identities = configure_project(workspace, workspace.projects.opened[first], (1,))
        identities += configure_project(workspace, project, (8,), 'COM103')
        configure_onu(workspace, project)
        upgrade_store = SampleUpgradeSettingsStore(project.config_dir / 'sample_upgrade_settings.ini')
        upgrade_store.save(replace(upgrade_store.load(), username='test-user', password='test-password'))
        workspace.projects.save(project)
        firmware = self.root / 'fixture.bin'
        firmware.write_bytes(b'fixture firmware')
        network = fixture_ipv4(identities) + [dict(name='OLT fixture', guid='olt-fixture-guid', index=30, up=True,
                                                   addresses=[('192.0.2.30', 24)])]
        engine, dut, upgrade, olt = ControlledPipeline(), DutHarness(), UpgradeHarness(), OnuHarness()
        self.addCleanup(engine.finish.set)
        self.addCleanup(engine.release_stop.set)
        self.addCleanup(dut.release.set)
        with patch('src.core.network_adapter.read_adapter_identities', return_value=identities), \
                patch('src.services.line_check_resources.adapters_ipv4', return_value=network), \
                patch('src.services.capability_device_services.PipelineOrchestrator', engine.factory), \
                patch('src.services.qt_dut_configuration.run_dut_status_query_batch', dut.query_batch), \
                patch('src.services.qt_firmware_upgrade.inspect_upgrade_network', return_value=[]):
            pending = self.command('prepare_execution', first, 'pipeline.start', ('env_check', 'legacy_power_test')).payload
            job = self.command('confirm_execution', first, pending.token).payload
            self.assertTrue(engine.started.wait(3))

            window = self.command('dut_show', second, {}).payload
            token = window['token']
            prompt = self.command('dut_preview', second, dict(token=token, action='query', channel_ids=[8],
                                  username='test-user', password='test-password', parallel_count=1)).payload
            self.command('dut_execute', second, dict(token=token, confirmation=prompt['confirmation']))
            worker = self.adapter._executions[second]
            self.wait_for(lambda: worker.idle)
            self.assertEqual(len(dut.calls), 1)

            window = self.command('upgrade_show', second, {}).payload
            worker.upgrade.observation.engine = upgrade.dispatch
            options = dict(token=window['token'], upgrade=dict(channel_ids=[8], firmware_path=str(firmware),
                           upgrade_type='全包升级', transfer_method='Tftp Put'))
            prompt = self.command('upgrade_preview', second, options).payload
            workspace.resources.acquire('tftp-conflict', first, '挂测项目', ('tftp:192.168.1.108:69',))
            try:
                blocked = self.command('upgrade_execute', second,
                    dict(token=window['token'], confirmation=prompt['confirmation']), expected_error=True)
                self.assertIn('tftp:192.168.1.108:69', blocked.error)
                self.assertFalse(upgrade.calls)
            finally:
                workspace.resources.release('tftp-conflict')
            prompt = self.command('upgrade_preview', second, options).payload
            self.command('upgrade_execute', second, dict(token=window['token'], confirmation=prompt['confirmation']))
            self.assertTrue(upgrade.entered.wait(3))
            self.wait_for(lambda: worker.idle)

            window = self.command('onu_show', second, {}).payload
            worker.capabilities.onu.registration_factory = olt.factory
            options = dict(token=window['token'], action='connection', family='C300')
            workspace.resources.acquire('olt-conflict', first, '挂测项目', ('olt:192.0.2.153',))
            try:
                self.assertIn('挂测项目', self.command('onu_preview', second, options, expected_error=True).error)
                self.assertFalse(olt.calls)
            finally:
                workspace.resources.release('olt-conflict')
            prompt = self.command('onu_preview', second, options).payload
            self.command('onu_execute', second, dict(token=window['token'], confirmation=prompt['confirmation']))
            self.assertTrue(olt.entered.wait(3))
            self.wait_for(lambda: worker.idle)
            self.assertEqual(olt.calls[0][2].source_ip, '192.0.2.30')
            self.assertIn(job, workspace.resources.owners)
            self.assertFalse(engine.stop_observed.is_set())

    def test_qt_serial_admission_and_project_close_wait_for_safe_stop(self):
        from qt_execution_fakes import ControlledPipeline, configure_project
        from line_check_assistant.config_store import ChannelConfigStore
        from src.services.qt_log_history import read_log_history
        first = self.command('create', self.root / 'first-run', '模拟项目A').project_id
        second = self.command('create', self.root / 'second-run', '模拟项目B').project_id
        workspace = self.adapter._service
        first_context = workspace.projects.opened[first]
        second_context = workspace.projects.opened[second]
        identities = configure_project(workspace, first_context, (1,))
        identities += configure_project(workspace, second_context, (8,))
        store = ChannelConfigStore(second_context.config_dir / 'network_card_ip.ini')
        store.save(store.load(), 'COM103')
        workspace.projects.save(second_context)
        engine = ControlledPipeline()
        second_engine = ControlledPipeline()
        def pipeline(config, emit):
            owner = second_engine if config.enabled_channels[0].section == 'channel_8' else engine
            return owner.factory(config, emit)
        try:
            with patch('src.core.network_adapter.read_adapter_identities', return_value=identities), \
                 patch('src.services.capability_device_services.PipelineOrchestrator', pipeline), \
                 patch('serial.Serial', side_effect=AssertionError('physical hardware forbidden')):
                confirmation = self.command('prepare_execution', first, 'aging.start').payload
                self.command('confirm_execution', first, confirmation.token)
                self.assertTrue(engine.started.wait(3))
                with patch('src.services.line_check_resources.adapters_ipv4', return_value=[]):
                    line = self.command('prepare_execution', second, 'network.line_check').payload
                    self.assertTrue(next(p for p in self.projects if p.project_id == second).can_check_environment)
                    self.command('confirm_execution', second, line.token)
                    self.assertTrue(second_engine.started.wait(3))
                    self.assertEqual(second_engine.calls[0][1], {'env_check'})
                    self.assertFalse(engine.stop_observed.is_set())
                    second_engine.finish.set()
                    self.wait_for(lambda: self.adapter._executions[second].idle)
                    second_engine = ControlledPipeline()
                    self.command('refresh')
                self.assertTrue(next(p for p in self.projects if p.project_id == second).can_start)
                confirmation = self.command('prepare_execution', second, 'aging.start').payload
                self.command('confirm_execution', second, confirmation.token)
                self.assertTrue(second_engine.started.wait(3))
                self.assertEqual({project for project, _ in workspace.resources.owners.values()}, {first, second})
                self.assertEqual(len(engine.calls), 1)
                self.command('close', first, expected_error=True)
                reading, release = threading.Event(), threading.Event()

                def delayed_read(*args, **kwargs):
                    reading.set()
                    if not release.wait(8):
                        raise AssertionError('stop did not reach the test engine while reading history')
                    return read_log_history(*args, **kwargs)

                with patch('src.services.qt_log_history.read_log_history', side_effect=delayed_read):
                    request = self.adapter.submit('history_jobs', second, None)
                    try:
                        self.assertTrue(reading.wait(3))
                        self.command('stop_and_close', first, 'discard')
                        self.assertTrue(engine.stop_observed.wait(3))
                        self.assertNotIn((request, 'history_jobs'), self.results)
                    finally:
                        release.set()
                    self.wait_for(lambda: (request, 'history_jobs') in self.results)
                    self.assertFalse(self.results[request, 'history_jobs'].error)
                self.assertIn(first, workspace.projects.opened)
                self.assertTrue(workspace.resources.owners)
                engine.release_stop.set()
                self.wait_for(lambda: first not in workspace.projects.opened)
                self.assertIn(second, workspace.projects.opened)
                self.assertFalse(second_engine.stop_observed.is_set())
                self.assertEqual({project for project, _ in workspace.resources.owners.values()}, {second})
                second_engine.finish.set()
                self.wait_for(lambda: not workspace.resources.owners)
        finally:
            engine.finish.set()
            engine.release_stop.set()
            second_engine.finish.set()
            second_engine.release_stop.set()
