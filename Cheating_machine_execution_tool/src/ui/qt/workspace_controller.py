"""Main-thread project command/input adapter; file work stays in the service."""
from collections import defaultdict, deque
from datetime import datetime
from importlib.util import find_spec
from pathlib import Path
import time
from weakref import ref
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QTimer, Qt, Signal, Slot
from PySide6.QtGui import QActionGroup, QKeySequence
from PySide6.QtWidgets import QApplication, QFileDialog, QInputDialog, QMenu, QMessageBox, QToolBar, QToolButton
from shiboken6 import isValid
from src.models.workbench_presentation import LogView
from src.services.workbench_guidance import named_paths, start_reason, review_channels
from src.models.project_review import ReviewTarget
from src.services.qt_single_power import CAPABILITY as SINGLE_POWER
from src.services.qt_controlled_extensions import EXTENSION_OPERATIONS
from src.services.qt_workspace_adapter import (
    PLATFORM_CONFIG_OPERATIONS, RECENT_CHANGES, QtWorkspaceAdapter)
# Load the updater's Requests dependency before the workspace worker can import it.
from src.ui.qt.app_update_dialog import AppUpdateController
from src.ui.qt.blocker_review import BlockerReview
from src.ui.qt.execution_review import draft_choice, review_execution
from src.ui.qt.log_presentation import project_live_log
from src.ui.qt.pretest_review import review_pretest
from src.ui.qt.showcase_components import semantic_icon
from src.ui.qt.theme import V13_PALETTE, apply_theme, assert_gui_thread
from src.ui.qt.typography import FONT_PRESETS, base_points
from src.ui.qt.layout_preferences import window_ratios
from src.ui.qt.window_placement import current_placement, current_window_size, restore_placement


class WorkspaceController(QObject):
    closing_changed = Signal(bool)
    serial_input_ready = Signal(object)
    _WORKSPACE_OWNERS = ('blocker_review', 'independent', 'project_wizard', 'parameter_writer', 'onu_query', 'power_setup',
                         'log_history', 'aging_history', 'channel_history', 'archived_logs',
                         'model_settings', 'ai_chat', 'app_update', 'feishu_repair')

    def __init__(self, window, source_root, *, directory=None, adapter=None, start_remote_access=False):
        super().__init__(window)
        self.window = window
        self.adapter = adapter or QtWorkspaceAdapter(source_root, directory=directory, display_log=project_live_log,
            start_remote_access=start_remote_access)
        self.blocker_review = BlockerReview(self)
        self.ready = False
        self.closing = False
        self._allow_close = False
        self._workspace_refs_released = False
        self._next_refresh = time.monotonic() + 1
        self._receipt_reads = {}
        self._next_health = self._next_refresh - 1
        self._last_gui_poll = None
        self._gui_gap_peak = None
        self._log_batch_peak = 0
        self._preparing = set()
        self._prepare_requests = {}
        self._monitor_requests = {}
        self._stop_requests = {}
        self._refresh_error = ''
        from src.ui.qt.project_wizard_controller import ProjectWizardController
        self.project_wizard = ProjectWizardController(self)
        self.pipeline_windows = {}
        self._pipeline_pending = {}
        self._pipeline_serial_seen = {}
        self.configuration_editors = {}
        self._configuration_requests = {}
        self._configuration_pending = set()
        self._inventory_request = None
        self.device_inventory_dialog = None
        self._recent_projects = ()
        self._project_recycle_request = None
        self._imported_connection_request = None
        self._imported_connection_dialog = None
        self.remote_scope_dialog = None
        self.platform_configuration_dialog = None
        self.extensions_dialog = None
        self._log_export_pending = False
        self._power_options = {}
        self.power_windows = {}
        self.serial_windows = {}
        self._serial_command_histories = defaultdict(lambda: defaultdict(lambda: deque(maxlen=100)))
        self._serial_requests = {}
        self.serial_input_ready.connect(self._serial_input_result, Qt.ConnectionType.QueuedConnection)
        self._serial_pending = set()
        self._serial_next_poll = time.monotonic()
        self.dut_windows = {}
        self._dut_requests = {}
        self._dut_next_poll = time.monotonic()
        self.upgrade_windows = {}
        self.job_serial_windows = {}
        self._job_serial_seen = {}
        self._independent_observations = {}
        self._job_serial_requests = {}
        self._upgrade_requests = {}
        self._upgrade_next_poll = time.monotonic()
        self.window._close_coordinator = self.request_close
        window.detail.feedback_requested.connect(lambda key, text: self._feedback(key, text, 'completed'))
        window.detail.handover_requested.connect(self._export_handover)
        self._handover_export = None
        window.detail.shortcut_requested.connect(self._shortcut)
        window.detail.pipeline_button.setToolTip('选择全流程任务，预检并确认后执行设备操作')
        window.detail.resume_requested.connect(self.resume_channel)
        window.detail.review_requested.connect(self._review_interruption)
        window.detail.receipt_reread_requested.connect(self._reread_task_receipt)
        window.detail.power_log_requested.connect(self.open_power_log)
        window.resource_refresh_action.triggered.connect(self.refresh_resources)
        window.devices_action.triggered.connect(self.open_device_inventory)
        window.sidebar_devices_button.clicked.connect(lambda: self.open_device_inventory(refresh_initial=False))
        window.logs.export_requested.connect(self.export_logs)
        self.window.set_mode_message('正在加载项目服务…')
        self.window.dashboard.new_requested.connect(self.new_project)
        self.window.dashboard.open_requested.connect(self.open_project)
        self.window.dashboard.system_health.show()
        self.window.detail.start_button.clicked.connect(self.start_test)
        self.window.detail.test_type_panel.record_requested.connect(
            lambda project_id, values: self.submit('service_aging_record', project_id, values))
        self.window.detail.environment_button.clicked.connect(self.check_environment)
        self.window.detail.pipeline_button.clicked.connect(self.open_pipeline)
        self.window.detail.stop_button.clicked.connect(self.stop_test)
        self.window.detail.configuration_requested.connect(self.open_configuration)
        self.window.detail.snapshot_directory_requested.connect(self.open_run_configuration)
        self.window.detail.channels_configuration_requested.connect(self.open_channels)
        self.window.detail.single_power_requested.connect(self.open_single_power)
        self.window.detail.serial_requested.connect(self.open_serial)
        self.window.detail.dut_requested.connect(self.open_dut)
        self.window.detail.upgrade_requested.connect(self.open_upgrade)
        from src.ui.qt.parameter_writer_controller import ParameterWriterController
        self.parameter_writer = ParameterWriterController(self)
        from src.ui.qt.onu_query_controller import OnuQueryController
        self.onu_query = OnuQueryController(self)
        from src.ui.qt.independent_tools import IndependentTools
        self.independent = IndependentTools(self)
        from src.ui.qt.log_history_dialog import LogHistoryController
        self.log_history = LogHistoryController(self)
        from src.ui.qt.service_aging_history_dialog import AgingHistoryController
        self.aging_history = AgingHistoryController(self)
        window.detail.test_type_panel.history_requested.connect(self.aging_history.open)
        from src.ui.qt.channel_history_dialog import ChannelHistoryController
        self.channel_history = ChannelHistoryController(self)
        window.detail.channel_history_requested.connect(self.channel_history.open)
        from src.ui.qt.archived_logs_dialog import ArchivedLogsController
        self.archived_logs = ArchivedLogsController(self)
        from src.ui.qt.model_settings_controller import ModelSettingsController
        self.model_settings = ModelSettingsController(self)
        from src.ui.qt.ai_chat_controller import AiChatController
        self.ai_chat = AiChatController(self)
        from src.ui.qt.power_setup_dialog import PowerSetupController
        self.power_setup = PowerSetupController(self)
        window.ai_chat_action.triggered.connect(self.ai_chat.open)
        self.app_update = AppUpdateController(self, source_root, directory)
        from src.ui.qt.feishu_repair_dialog import FeishuRepairController
        self.feishu_repair = FeishuRepairController(self)
        settings = window.settings_action.menu()
        self.font_menu = settings.addMenu('界面字号')
        group = QActionGroup(self.font_menu)
        for points, title in FONT_PRESETS.items():
            action = self.font_menu.addAction(title)
            action.setCheckable(True)
            action.setData(points)
            group.addAction(action)
            action.setChecked(points == base_points())
        group.triggered.connect(self._set_interface_font)
        self.update_action = settings.addAction('检查更新…', self.app_update.open)
        self.extensions_action = settings.addAction('受控扩展…', self.open_extensions)
        self.feishu_repair_action = settings.addAction('安装飞书 SDK…', self.feishu_repair.open)
        self.feishu_repair_action.setVisible(find_spec('lark_oapi') is None)
        self.platform_settings_menu = settings.addMenu('机器人应用配置')
        self.platform_settings_menu.addAction('钉钉应用配置…', lambda: self.open_platform_configuration('dingtalk'))
        self.platform_settings_menu.addAction('飞书应用配置…', lambda: self.open_platform_configuration('feishu'))
        window.sidebar_settings_button.setMenu(settings)
        menu = QMenu(window)
        self.new_action = menu.addAction('新建项目…', self.new_project)
        self.open_action = menu.addAction('打开项目…', self.open_project)
        self.setup_action = menu.addAction('项目设置…', self.open_project_setup)
        self.recent_menu = menu.addMenu('最近项目')
        self.recent_menu.setToolTipsVisible(True)
        self.recent_menu.aboutToShow.connect(self._populate_recent_menu)
        self.import_action = menu.addAction('导入旧配置目录…', self.import_legacy_project)
        self.layout_action = menu.addAction('整理旧项目目录…', self.migrate_project_layout)
        self.imported_connection_action = menu.addAction('选择导入的接入配置…', self.open_imported_connections)
        self.remote_scope_action = menu.addAction('远程可访问项目…', self.open_remote_scope)
        settings.addAction(self.remote_scope_action)
        menu.addSeparator()
        self.save_action = menu.addAction('保存当前项目', self.save_project)
        for action, key in ((self.new_action, QKeySequence.StandardKey.New),
                            (self.open_action, QKeySequence.StandardKey.Open),
                            (self.save_action, QKeySequence.StandardKey.Save)):
            action.setShortcut(QKeySequence(key))
            window.addAction(action)
        self.rename_action = menu.addAction('重命名…', self.rename_project)
        self.duplicate_action = menu.addAction('另存为独立项目…', self.duplicate_project)
        self.directory_action = menu.addAction('打开项目目录', self.open_project_directory)
        self.history_action = menu.addAction('任务历史…', self.log_history.open)
        self.archived_logs_action = menu.addAction('归档日志…', self.archived_logs.open)
        history_menu = QMenu(window.history_button)
        history_menu.addAction(self.history_action)
        history_menu.addAction(self.archived_logs_action)
        history_menu.aboutToShow.connect(self._sync_actions)
        window.history_button.setMenu(history_menu)
        self.close_action = menu.addAction('关闭当前项目', self.close_project)
        self.forget_recent_action = menu.addAction('从最近列表移除', self.forget_recent_project)
        menu.addSeparator()
        self.delete_project_action = menu.addAction('删除当前项目…', self.delete_project)
        menu.setTitle('项目')
        toolbar = window.findChild(QToolBar, 'GlobalHeader')
        toolbar.insertAction(window.resource_group, menu.menuAction())
        menu_button = toolbar.widgetForAction(menu.menuAction())
        self.project_menu_button = menu_button
        menu_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        if window._refreshed:
            menu.setIcon(semantic_icon('projects', '#DDECEF', on_dark=True))
            menu_button.setIconSize(window.settings_button.iconSize())
            menu_button.setAccessibleName('项目')
        window.project_management_button.setMenu(menu)
        menu.aboutToShow.connect(self._sync_actions)
        window.navigation.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        window.navigation.customContextMenuRequested.connect(self.project_menu)
        self.menu = menu
        self.timer = QTimer(self)
        self.timer.setInterval(100)
        self.timer.timeout.connect(self.poll)
        self.timer.start()
        self._sync_actions()
        owner = ref(self)

        def after_window_destroyed(*_):
            def release():
                controller = owner()
                if controller is not None:
                    controller._release_destroyed_workspace()
            # QWidget.destroyed is emitted before all of its children have
            # been destroyed; never detach a child reference in that signal.
            if QCoreApplication.instance() is not None and not QCoreApplication.closingDown():
                QTimer.singleShot(0, release)

        window.destroyed.connect(after_window_destroyed)

    def _terminal_shutdown_complete(self):
        if (not self.closing or not self._allow_close or not self.adapter.closed.is_set()
                or self.adapter.thread.is_alive() or self.app_update.worker.pending_work):
            return False
        service = getattr(self.adapter, '_service', None)
        writer = self.adapter._log_writer
        return (getattr(service, '_closed', False) and
                writer.report is None and writer.associate is None)

    def _release_destroyed_workspace(self):
        """Only the dead Qt object graph may lose its Python owner backrefs."""
        if self._workspace_refs_released:
            return True
        if (not self._terminal_shutdown_complete() or isValid(self.window)
                or isValid(self) or isValid(self.timer)):
            return False
        for name in self._WORKSPACE_OWNERS:
            child = getattr(self, name)
            if child.workspace is self:
                child.workspace = None
        self._workspace_refs_released = True
        return True

    def dispose_closed_window(self):
        """Finalize a successful workspace close after the application loop exits."""
        if self._workspace_refs_released:
            return True
        if not self._terminal_shutdown_complete():
            return False
        if isValid(self.window):
            if self.window.isVisible():
                return False
            self.window.deleteLater()
            # The main event loop has ended. Deliver only this closed window's
            # deferred deletion, not arbitrary queued application events.
            QCoreApplication.sendPostedEvents(self.window, QEvent.Type.DeferredDelete)
        return self._release_destroyed_workspace()

    def open_remote_scope(self):
        if self.closing or not self.ready:
            return
        if self.remote_scope_dialog is None:
            from src.ui.qt.remote_project_scope import RemoteProjectScopeDialog
            self.remote_scope_dialog = RemoteProjectScopeDialog(self)
            self.remote_scope_dialog.finished.connect(lambda _: setattr(self, 'remote_scope_dialog', None))
        self.remote_scope_dialog.showNormal()
        self.remote_scope_dialog.raise_()
        self.remote_scope_dialog.refresh()

    def open_extensions(self):
        project = self._current()
        if project is None or self.closing or not self.ready:
            return
        if self.extensions_dialog is None:
            from src.ui.qt.controlled_extensions_dialog import ControlledExtensionsDialog
            dialog = ControlledExtensionsDialog(self, project)
            self.extensions_dialog = dialog
            dialog.finished.connect(lambda _: setattr(self, 'extensions_dialog', None))
        self.extensions_dialog.showNormal()
        self.extensions_dialog.raise_()

    def open_platform_configuration(self, kind):
        project = self._current()
        if self.closing or not self.ready:
            return
        if self.platform_configuration_dialog is None:
            from src.ui.qt.platform_configuration_dialog import PlatformConfigurationDialog
            dialog = PlatformConfigurationDialog(self, project, kind)
            self.platform_configuration_dialog = dialog
            dialog.finished.connect(lambda _: setattr(self, 'platform_configuration_dialog', None))
        self.platform_configuration_dialog.showNormal()
        self.platform_configuration_dialog.raise_()

    def _current(self):
        return next((p for p in self.window.projects if p.project_id == self.window.selected_project), None)

    def _sync_actions(self):
        allowed = self.ready and not self.closing
        self.feishu_repair_action.setEnabled(allowed)
        self.window.dashboard.new_button.setEnabled(allowed)
        self.window.dashboard.open_button.setEnabled(allowed)
        self.new_action.setEnabled(allowed)
        self.open_action.setEnabled(allowed)
        self.recent_menu.setEnabled(allowed)
        self.import_action.setEnabled(allowed)
        self.layout_action.setEnabled(allowed)
        self.imported_connection_action.setEnabled(allowed and self._imported_connection_request is None)
        self.remote_scope_action.setEnabled(allowed)
        self.window.resource_refresh_action.setEnabled(allowed and self._inventory_request is None)
        self.window.device_tools_action.setEnabled(allowed)
        self.window.devices_action.setEnabled(allowed)
        self.window.sidebar_devices_button.setEnabled(allowed)
        self.window.settings_action.setEnabled(allowed)
        self.window.sidebar_settings_button.setEnabled(allowed)
        self.window.project_management_button.setEnabled(allowed)
        self.window.history_button.setEnabled(allowed)
        self.window.logs.set_export_enabled(allowed and not self._log_export_pending)
        self.log_history.set_export_enabled(allowed and not self._log_export_pending)
        self.archived_logs.set_export_enabled(allowed and not self._log_export_pending)
        self.history_action.setEnabled(allowed and self._current() is not None)
        self.archived_logs_action.setEnabled(allowed)
        for action in (self.save_action, self.rename_action, self.duplicate_action, self.close_action, self.forget_recent_action):
            action.setEnabled(allowed and self._current() is not None)
        project = self._current()
        self.delete_project_action.setEnabled(bool(allowed and project and project.directory
                                                  and self._project_recycle_request is None))
        self.platform_settings_menu.setEnabled(allowed)
        self.extensions_action.setEnabled(bool(allowed and project))
        self.setup_action.setEnabled(bool(allowed and project))
        self.directory_action.setEnabled(allowed and project is not None)
        for action in self.window.detail.power_log_actions.values():
            action.setEnabled(bool(allowed and project))
        self.window.detail.tool_actions[2].setEnabled(bool(allowed and project))
        self.window.detail.tool_actions[2].setToolTip('本项目样机升级与固件预检')
        self.window.detail.tool_actions[3].setEnabled(bool(allowed and project))
        self.window.detail.tool_actions[3].setToolTip('本项目参数表预检与批量写样机参数')
        self.window.detail.tool_actions[4].setEnabled(bool(allowed and project))
        self.window.detail.tool_actions[4].setToolTip('C300/C600 项目配置与 ONU 查询')
        self.window.detail.tool_actions[5].setEnabled(bool(allowed and project))
        self.window.detail.tool_actions[5].setToolTip('当前项目串口监控；打开窗口不自动打开COM')
        self.window.detail.tool_actions[6].setEnabled(bool(allowed and project))
        self.window.detail.tool_actions[6].setToolTip('DUT Telnet、WAN、2.4G/5G WiFi、语音和TR069配置/查询')
        self.window.ai_chat_action.setEnabled(bool(allowed))
        idle = project is not None and not project.active_task_count and not project.editor_open
        for action in (self.save_action, self.rename_action, self.duplicate_action):
            action.setEnabled(allowed and idle)
        ready_to_start = bool(allowed and project and project.project_id not in self._preparing
            and project.project_id not in self._configuration_pending)
        detail = self.window.detail
        power = detail.tool_actions[1]
        choosing_power = bool(project and project.project_id in self._power_options.values())
        power.setEnabled(bool(ready_to_start and project.can_use_single_power and not choosing_power))
        detail.start_button.setEnabled(bool(ready_to_start and project.can_start))
        detail.results.setEnabled(bool(allowed and project))
        detail.tools.setEnabled(bool(allowed and project))
        if project:
            detail.quick_config.setEnabled(bool(allowed and project.can_configure and project.editor_kind != 'channels'))
            reason = start_reason(project) if ready_to_start else '工作区或配置正在处理中，请等待完成'
            power.setToolTip('核对已保存的电源映射和动作，执行一次上电或下电' if power.isEnabled() else
                             '正在读取电源和通道配置' if choosing_power else reason)
            detail.start_button.setToolTip('核对已保存的目标和配置，确认后启动' if detail.start_button.isEnabled() else reason)
            check_reason = project.line_check_blocker if ready_to_start and project.line_check_blocker else reason
            detail.environment_button.setToolTip('检查当前项目测试环境' if ready_to_start and
                                               project.can_check_environment else check_reason)
        detail.environment_button.setEnabled(bool(ready_to_start and project.can_check_environment))
        self.window.detail.pipeline_button.setEnabled(bool(allowed and project))
        for identifier, dialog in self.pipeline_windows.items():
            row = next((item for item in self.window.projects if item.project_id == identifier), None)
            dialog.set_availability(bool(allowed and row and row.can_start and identifier not in self._preparing
                and identifier not in self._configuration_pending and identifier not in self._pipeline_pending.values()))
            dialog.feedback.setText(row.pipeline_detail if row else '', state=row.state if row else 'info')
        self._sync_stop_button(project, allowed)
        edit = getattr(self.window.detail, 'edit_button', None)
        if edit is not None:
            edit.setEnabled(bool(allowed and project and project.can_configure and project.editor_kind != 'channels'))
        self.window.detail.channel_edit_button.setEnabled(bool(allowed and project and project.can_configure
            and project.editor_kind != 'configuration'))
        for row in self.window.projects:
            dialog = self.configuration_editors.get(row.project_id)
            if dialog is not None and getattr(dialog, 'editor_kind', '') == 'configuration':
                dialog.show_pretest(row.pretest_run)
                dialog.set_version_channels(row.channels)
                dialog.show_version_query(row.version_query)
                dialog.show_property_capture(row.property_capture)
                dialog.show_push_trial(row.push_trial)

    def _feedback(self, identifier, message, state='error'):
        self.adapter.record_review(identifier, message, 'ERROR' if state == 'error' else 'INFO')
        self.window.statusBar().showMessage(message, 6000, state=state)

    def _shortcut(self, action, origin, number, record):
        project = self._current()
        key = origin.project_id
        if (not self.ready or self.closing or project is None or
                (project.project_id, project.run_id, project.saved_revision) !=
                (key, origin.run_id, origin.saved_revision)):
            self._feedback(key, '无法定位，项目、版本或任务已变化，请重新选择')
            return
        if action == 'history':
            self.log_history.open()
            return
        if action == 'project_history':
            self.log_history.open_project_history(project)
            return
        if action == 'power_history':
            self.log_history.open_power(project)
            return
        if action == 'aging':
            self.blocker_review.open(key, ReviewTarget('wizard', 'hours'))
            return
        if action == 'prepare':
            numbers = tuple(dict.fromkeys(review_channels(project)))
            self.blocker_review.open(key, ReviewTarget('channels', 'enabled', numbers))
            return
        if action == 'settings':
            self.open_project_setup()
            return
        target = f'DUT{number:02d}' if number is not None else '任务'
        if record:
            target = ' · '.join(filter(None, (target, record.time, record.stage,
                f'第 {record.cycle} 轮' if record.cycle else '', record.event, record.reason)))
        if action == 'copy':
            QApplication.clipboard().setText(f'{origin.caption} · {origin.run_id} · {target}')
            self._feedback(key, '已复制异常摘要', 'completed')
        elif action == 'logs':
            if not origin.history_job:
                self._feedback(key, '无法确认原任务，请从任务历史核对')
                return
            self.log_history.locate(key, origin.history_job, number, record.time if record else '')
        elif action == 'ai':
            self.ai_chat.prepare_analysis(project, target, number, record.cycle if record else None)
        elif number is not None:
            channel = next((c for c in project.channels if c.number == number), None)
            previous = next((c for c in origin.channels if c.number == number), None)
            if (not channel or not previous or (action == 'serial' and not channel.vlan)
                    or (channel.vlan, channel.port) != (previous.vlan, previous.port)):
                self._feedback(key, '无法确认通道映射，请核对环境配置')
                return
            self.blocker_review.open(key, ReviewTarget(action, 'enabled' if action == 'channels' else 'channel',
                                                       (number,), channel.vlan if action == 'serial' else ''))

    def open_upgrade(self):
        project = self._current()
        if not self.ready or self.closing or project is None:
            return
        dialog = self.upgrade_windows.get(project.project_id)
        if dialog is not None:
            dialog.showNormal()
            dialog.raise_()
        elif not any(key == project.project_id for key, _ in self._upgrade_requests.values()):
            self._upgrade_submit(project.project_id, 'show', {})

    def _upgrade_submit(self, identifier, suffix, arguments):
        dialog = self.upgrade_windows.get(identifier)
        if suffix == 'stop':
            accepted = QMessageBox.question(dialog, '请求安全停止', '向原升级任务请求安全停止？',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes
            if not accepted or self.closing:
                if dialog is not None:
                    dialog.set_busy(self.closing)
                return
        request = self.submit('upgrade_' + suffix, identifier, arguments)
        if request is not None:
            self._upgrade_requests[request] = (identifier, suffix)
        elif dialog is not None and suffix != 'poll':
            dialog.detaching = False
            dialog.set_busy(False)
            dialog.feedback.setText('升级操作未提交，请稍后重试', state='error')

    def _upgrade_result(self, result, identifier, suffix):
        dialog = self.upgrade_windows.get(identifier)
        if result.error:
            if suffix != 'poll':
                if dialog is not None:
                    dialog.detaching = False
                    dialog.set_busy(False)
                    dialog.feedback.show_result_error(result)
                if suffix == 'show':
                    self.blocker_review.finish(identifier, 'upgrade', None)
                self.blocker_review.warning(result, '升级操作未完成', dialog, identifier)
            return
        if suffix == 'show' and dialog is None and not self.closing:
            from src.ui.qt.firmware_upgrade_dialog import FirmwareUpgradeDialog
            dialog = FirmwareUpgradeDialog(result.payload, self.window)
            self.bind_module_window(dialog, identifier, 'sample_upgrade')
            dialog.command_requested.connect(lambda action, values, key=identifier: self._upgrade_submit(key, action, values))
            self.upgrade_windows[identifier] = dialog
            def finished(_):
                if self.upgrade_windows.get(identifier) is dialog:
                    self.upgrade_windows.pop(identifier)
                dialog.deleteLater()
            dialog.finished.connect(finished)
            dialog.show()
            self.blocker_review.finish(identifier, 'upgrade', dialog)
        if dialog is None or self.closing:
            return
        if suffix == 'preview':
            preview = result.payload
            manual = preview['manual_restart']
            if manual:
                from src.ui.qt.firmware_upgrade_dialog import confirm_manual_restart
                accepted = confirm_manual_restart(dialog, preview['summary'])
            else:
                accepted = QMessageBox.question(dialog, '确认升级目标及固件适配', preview['summary'],
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes
            if not self.closing and self.upgrade_windows.get(identifier) is dialog:
                fields = dict(token=dialog.token)
                if accepted:
                    fields['confirmation'] = preview['confirmation']
                    if manual:
                        fields['manual_restart_confirmed'] = True
                self._upgrade_submit(identifier, 'execute' if accepted else 'cancel', fields)
            return
        if suffix == 'detach':
            dialog.allow_close = True
            dialog.close()
            return
        if suffix in ('show', 'poll', 'execute', 'stop'):
            dialog.apply_snapshot(result.payload)
        if suffix != 'poll':
            dialog.set_busy(False)
        if suffix == 'cancel':
            dialog.feedback.setText('已取消，未启动升级', state='stopped')
        elif suffix == 'save':
            dialog.saved()

    def _job_serial_result(self, result, identifier, kind, batch):
        if self.closing or result.error:
            return
        snapshot = result.payload
        if snapshot['batch'] != batch:
            return
        dialog = self.job_serial_windows.get(identifier)
        if snapshot['closed']:
            if dialog is not None and dialog.batch == batch:
                dialog.close()
            return
        project = next((item for item in self.window.projects if item.project_id == identifier), None)
        if identifier in self.independent.identifiers:
            if self._independent_observations.get(identifier) != (kind, batch):
                return
            name = '独立模式'
        elif project is None or project.serial_observation != (kind, batch):
            return
        if dialog is None:
            if self._job_serial_seen.get(identifier) == batch:
                return
            from src.ui.qt.serial_observation_dialog import SerialObservationDialog
            title = {'upgrade': '升级', 'parameter': '写参'}[kind]
            dialog = SerialObservationDialog(project.name if project else name, batch, title, self.window)
            self.job_serial_windows[identifier] = dialog
            self._job_serial_seen[identifier] = batch
            def finished(_):
                if self.job_serial_windows.get(identifier) is dialog:
                    self.job_serial_windows.pop(identifier)
                dialog.deleteLater()
            dialog.finished.connect(finished)
            dialog.apply_snapshot(snapshot)
            dialog.show()
        elif dialog.batch == batch:
            dialog.apply_snapshot(snapshot)

    def _poll_job_serial(self, projects):
        pending = {key for key, _, _ in self._job_serial_requests.values()}
        observations = {project.project_id: project.serial_observation for project in projects}
        observations.update(self._independent_observations)
        for key, (kind, batch) in observations.items():
            dialog = self.job_serial_windows.get(key)
            if batch and key not in pending and (dialog or self._job_serial_seen.get(key) != batch):
                fields = dict(batch=batch, active=dialog.active if dialog else '')
                request = self.submit(kind + '_logs', key, fields)
                if request is not None:
                    self._job_serial_requests[request] = (key, kind, batch)

    def open_dut(self):
        project = self._current()
        if not self.ready or self.closing or project is None:
            return
        dialog = self.dut_windows.get(project.project_id)
        if dialog is not None:
            dialog.showNormal()
            dialog.raise_()
        elif not any(item[0] == project.project_id for item in self._dut_requests.values()):
            self._dut_submit(project.project_id, 'show', {})

    def _remember_tool_windows(self, identifier):
        for window, dialogs in (('serial', self.serial_windows), ('dut', self.dut_windows)):
            dialog = dialogs.get(identifier)
            if dialog is not None:
                heights = dialog.status_heights if window == 'dut' else None
                self.adapter.remember_window_placement(identifier, window, current_placement(dialog), status_heights=heights)
        for window, dialogs in (('sample_upgrade', self.upgrade_windows), ('pipeline', self.pipeline_windows),
                                ('sample_parameter_writer', self.parameter_writer.windows),
                                ('onu_registration', self.onu_query.windows)):
            dialog = dialogs.get(identifier)
            if dialog is not None:
                self.adapter.remember_window_placement(identifier, window, current_placement(dialog))
        history = self.channel_history.dialog
        if history is not None and history.target[0] == identifier:
            self.adapter.remember_window_placement(identifier, 'power_test_channel_history', current_placement(history))

    def _place_project_window(self, dialog, identifier, module, placement, *, fallback_ratios=()):
        self.independent.bind(identifier, dialog)
        dialog.setProperty('layoutRole', f'projects/{identifier}/{module}')
        reference = self.window if module == 'serial' else None
        restore_placement(dialog, placement, reference_window=reference,
                          ratios=window_ratios(dialog) or fallback_ratios)
        dialog.setProperty('layoutPrepared', True)

    def bind_module_window(self, dialog, identifier, module, *, size_on_close=False):
        fallback = window_ratios(dialog) if module == 'channel_configuration' else ()
        placement = self.adapter.module_window_placement(identifier, module)
        self._place_project_window(dialog, identifier, module, placement, fallback_ratios=fallback)
        if size_on_close:
            dialog.setProperty('windowSizeOnClose', True)
        capture = current_window_size if size_on_close else current_placement
        dialog.finished.connect(lambda _: self.adapter.remember_window_placement(identifier, module, capture(dialog)))

    def _dut_submit(self, identifier, suffix, arguments):
        request = self.submit('dut_' + suffix, identifier, arguments)
        if request is not None:
            self._dut_requests[request] = (identifier, suffix)
        else:
            dialog = self.dut_windows.get(identifier)
            if dialog is not None:
                dialog.set_busy(False)
                dialog.feedback.setText('DUT操作未提交，请稍后重试', state='error')

    def _dut_result(self, result, identifier, suffix):
        dialog = self.dut_windows.get(identifier)
        if result.error:
            if dialog is not None:
                if suffix != 'poll':
                    dialog.set_busy(False)
                dialog.detaching = False
                dialog.feedback.show_result_error(result)
            if suffix != 'poll':
                if suffix == 'show':
                    self.blocker_review.finish(identifier, 'dut', None)
                self.blocker_review.warning(result, 'DUT操作未完成', dialog, identifier)
            return
        if suffix == 'show' and dialog is None and not self.closing:
            from src.ui.qt.dut_configuration_dialog import DutConfigurationDialog
            dialog = DutConfigurationDialog(result.payload, self.window)
            dialog.command_requested.connect(lambda action, values, key=identifier: self._dut_submit(key, action, values))
            dialog.status_heights_changed.connect(lambda heights, key=identifier:
                self.adapter.remember_window_placement(key, 'dut', status_heights=heights))
            self.dut_windows[identifier] = dialog
            self.parameter_writer.bind_dut(identifier, dialog)
            def finished(_):
                if self.dut_windows.get(identifier) is dialog:
                    self.adapter.remember_window_placement(identifier, 'dut', current_placement(dialog),
                                                           status_heights=dialog.status_heights)
                    self.dut_windows.pop(identifier)
                    self.parameter_writer.sync_login_editability(identifier)
                dialog.deleteLater()
            dialog.finished.connect(finished)
            self._place_project_window(dialog, identifier, 'dut', result.payload['placement'])
            dialog.show()
            self.blocker_review.finish(identifier, 'dut', dialog)
        if dialog is None:
            return
        if suffix == 'preview':
            preview = result.payload
            if 'voice_rows' in preview:
                from src.ui.qt.dut_voice_batch_dialog import confirm_voice_batch
                accepted = confirm_voice_batch(dialog, preview)
            else:
                accepted = QMessageBox.question(dialog, '确认DUT目标与操作', preview['summary'],
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes
            if not self.closing and self.dut_windows.get(identifier) is dialog:
                self._dut_submit(identifier, 'execute' if accepted else 'cancel', dict(token=dialog.token,
                    **({'confirmation': preview['confirmation']} if accepted else {})))
            return
        if suffix == 'detach':
            dialog._allow_close = True
            dialog.close()
            return
        if suffix in ('show', 'poll', 'execute', 'stop'):
            dialog.apply_snapshot(result.payload)
        if suffix == 'execute' and result.payload.get('job_id'):
            dialog.profile_toggle.setChecked(False)
        if suffix != 'poll':
            dialog.set_busy(False)
        if suffix == 'cancel':
            dialog.feedback.setText('已取消，未启动DUT操作', state='stopped')

    def open_serial(self):
        project = self._current()
        if not self.ready or self.closing or project is None:
            return
        dialog = self.serial_windows.get(project.project_id)
        if dialog is not None:
            dialog.showNormal()
            dialog.raise_()
            # Add newly selected tabs without disturbing active sessions.
        if not any(item[0] == project.project_id and item[1] != 'poll' for item in self._serial_requests.values()):
            self._serial_submit(project.project_id, 'show', {})

    def _serial_submit(self, identifier, suffix, arguments, *, submitted_line=None):
        if suffix == 'preview_send':
            # Entry identity belongs to the GUI receipt, not to the device capability.
            submitted_line = arguments
            arguments = {key: value for key, value in arguments.items() if key != 'entry'}
        if suffix in ('preview_send', 'send', 'cancel'):
            request = self.submit('serial_' + suffix, identifier, arguments,
                                  serial_input_receipt=self.serial_input_ready.emit)
        elif suffix == 'show':
            request = self.submit('serial_show', identifier, arguments, 'live_display')
        else:
            request = self.submit('serial_' + suffix, identifier, arguments)
        if request is not None:
            # The send capability takes a confirmation token. Keep the original
            # preview arguments locally on that request until its receipt arrives.
            self._serial_requests[request] = (identifier, suffix, arguments if submitted_line is None else submitted_line)
            self._serial_pending.add(identifier)
            if suffix == 'preview_send':
                self.serial_windows[identifier].feedback.setText('正在发送…', state='running')
        else:
            dialog = self.serial_windows.get(identifier)
            if dialog is not None:
                if suffix not in ('show', 'poll'):
                    dialog.set_busy(False)
                dialog.feedback.setText('串口操作未提交，请稍后重试', state='error')

    @Slot(object)
    def _serial_input_result(self, result):
        assert_gui_thread()
        request = self._serial_requests.pop(result.identifier, None)
        if request is not None:
            self._serial_result(result, *request)

    def _serial_result(self, result, identifier, suffix, arguments):
        if not any(request[0] == identifier for request in self._serial_requests.values()):
            self._serial_pending.discard(identifier)
        dialog = self.serial_windows.get(identifier)
        if suffix == 'send' and not result.error:
            history = self._serial_command_histories[identifier][result.payload['port'], arguments['entry']]
            text = arguments['text']
            if text and (not history or history[-1] != text):
                history.append(text)
        if suffix in ('preview_send', 'send', 'cancel') and (dialog is None or dialog.token != arguments['token']):
            return
        if suffix == 'diagnostics':
            if dialog is None or dialog.token != arguments['token']:
                return
            view = dialog.views.get(arguments['target'])
            if self.closing or dialog.detaching or not view or view['port'] != arguments['port']:
                dialog.set_busy(False)
                return
        if result.error:
            if dialog is not None:
                dialog.detaching = False
                if suffix not in ('show', 'poll'):
                    dialog.set_busy(False)
                dialog.feedback.show_result_error(result)
            if suffix != 'poll':
                if suffix == 'show':
                    self.blocker_review.finish(identifier, 'serial', None)
                self.blocker_review.warning(result, '串口操作未完成', dialog, identifier)
            return
        if suffix == 'show' and dialog is None and not self.closing:
            from src.ui.qt.serial_terminal_dialog import SerialTerminalDialog
            dialog = SerialTerminalDialog(result.payload, self._serial_command_histories[identifier])
            dialog.command_requested.connect(lambda action, values, key=identifier: self._serial_submit(key, action, values))
            dialog.window_state_changed.connect(lambda state, key=identifier, name=result.payload['project_name']:
                self.adapter.record_serial_window_state(key, name, state))
            self.serial_windows[identifier] = dialog
            dialog.finished.connect(lambda _, key=identifier, view=dialog: self._serial_finished(key, view))
            self._place_project_window(dialog, identifier, 'serial', result.payload['placement'])
            dialog.show()
            self.blocker_review.finish(identifier, 'serial', dialog)
        if dialog is None:
            return
        if suffix == 'preview_send':
            preview = result.payload
            accepted = not preview['dangerous'] or QMessageBox.question(dialog, '确认危险命令', preview['summary'],
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes
            if self.closing or self.serial_windows.get(identifier) is not dialog:
                return
            if accepted:
                self._serial_submit(identifier, 'send', dict(token=dialog.token, confirmation=preview['confirmation']),
                                    submitted_line=arguments)
            else:
                self._serial_submit(identifier, 'cancel', dict(token=dialog.token))
            return
        if suffix == 'diagnostics':
            dialog.show_diagnostics(result.payload)
        elif suffix == 'send':
            dialog.send_completed(arguments['target'], result.payload['port'], arguments['entry'])
            dialog.feedback.setText('发送完成', state='completed')
        elif suffix == 'cancel':
            dialog.feedback.setText('取消关闭 ' + arguments['target'] if arguments.get('target') else '已取消，未发送字符',
                                    state='stopped')
        elif suffix == 'directory':
            dialog.path.setText(result.payload['log_dir'])
        elif suffix in ('show', 'poll', 'open_all', 'stop_all', 'detach', 'close_tab'):
            dialog.apply_snapshot(result.payload)
        if suffix not in ('show', 'poll'):
            dialog.set_busy(False)

    def _serial_finished(self, identifier, dialog):
        if self.serial_windows.get(identifier) is dialog:
            self.adapter.remember_window_placement(identifier, 'serial', current_placement(dialog))
            self.serial_windows.pop(identifier, None)
        dialog.deleteLater()

    def _configuration_submit(self, operation, identifier, arguments=None):
        request = self.submit(operation, identifier, arguments or {})
        if request is not None:
            self._configuration_requests[request] = (identifier, operation)
            if operation in ('configuration_open', 'channels_editor_open'):
                self._configuration_pending.add(identifier)
        else:
            dialog = self.configuration_editors.get(identifier)
            if dialog is not None and operation == 'configuration_checkpoint':
                dialog.feedback.setText('恢复草稿暂未写入，请稍后编辑重试', state='warning')
            elif dialog is not None:
                dialog.set_busy(False)
                dialog.feedback.setText('配置操作暂未提交，请稍后重试', state='error')
        self._sync_actions()
        return request

    def open_device_inventory(self, *, refresh_initial=True):
        if not self.ready or self.closing:
            return
        if self.device_inventory_dialog is None:
            from src.ui.qt.device_inventory_dialog import DeviceInventoryDialog
            self.device_inventory_dialog = DeviceInventoryDialog(self.window, self.refresh_resources)
            self.device_inventory_dialog.finished.connect(self._device_inventory_closed)
            inventory, _ = self.adapter.device_inventory_snapshot()
            if refresh_initial and inventory.ports_at is None and inventory.adapters_at is None:
                self.refresh_resources()
            self._show_device_inventory()
        self.device_inventory_dialog.showNormal()
        self.device_inventory_dialog.raise_()

    def _device_inventory_closed(self, _result):
        self.device_inventory_dialog = None

    def _show_device_inventory(self):
        dialog = self.device_inventory_dialog
        if dialog is not None:
            if self.closing:
                dialog.close()
            else:
                inventory, leases = self.adapter.device_inventory_snapshot()
                dialog.update_inventory(inventory, leases, self.window.projects, self._inventory_request is not None)

    def refresh_resources(self):
        if not self.ready or self.closing or self._inventory_request is not None:
            return
        self._inventory_request = self.submit('refresh_inventory')
        if self._inventory_request is not None:
            self.window.statusBar().showMessage('正在读取本机串口和网卡…', state='running')
            for editor in self.configuration_editors.values():
                if editor.editor_kind == 'channels':
                    editor.set_resources_refreshing(True)
        self._sync_actions()
        self._show_device_inventory()

    def _export_handover(self, project, text):
        if self.closing or not self.ready or self._log_export_pending:
            self._feedback(project.project_id, '无法导出，请等待当前操作完成')
            return
        entry = LogView('', 'INFO', project.project_id, project.name, text, raw=True)
        self.export_logs((entry,), project.caption, handover=True)

    def export_logs(self, entries, description, parent=None, *, handover=False):
        if not self.ready or self.closing or self._log_export_pending:
            return
        self._log_export_pending = True
        self._sync_actions()
        name = ('DUTPilot-交接摘要-' if handover else 'DUTPilot-日志-') + datetime.now().strftime('%Y%m%d-%H%M%S') + '.txt'
        path, _ = QFileDialog.getSaveFileName(parent or self.window, '导出交接摘要' if handover else '导出当前筛选日志', name, '文本日志 (*.txt)',
            options=QFileDialog.Option.DontConfirmOverwrite)
        if path and not self.closing:
            if not Path(path).suffix:
                path += '.txt'
            args = (path, description, entries, '交接摘要') if handover else (path, description, entries)
            request = self.submit('export_logs', *args)
            if request is not None:
                if handover:
                    self._handover_export = request
                return
        self._log_export_pending = False
        self._sync_actions()

    def _inventory_finished(self, result):
        if result.identifier != self._inventory_request:
            return
        self._inventory_request = None
        if self.closing:
            return
        wizard = self.project_wizard.dialog
        if wizard is not None and not wizard.project_id:
            wizard.environment.finish_resources(result.payload, result.error)
        for editor in self.configuration_editors.values():
            if editor.editor_kind == 'channels':
                editor.finish_resources(result.payload, result.error)
        message = result.error
        state = 'error'
        if result.payload is not None:
            errors = result.payload['errors']
            updated = result.payload.get('updated', () if errors else ('ports', 'adapters'))
            counts = [f'{name} {len(result.payload[key])} 个' for key, name in
                      (('ports', '串口'), ('adapters', '网卡')) if key in updated and key in result.payload]
            message = ' · '.join([*errors, *counts]) or '串口/网卡候选已更新'
            state = 'error' if errors else 'completed'
            for editor in self.independent.editors.values():
                editor.refresh_choices()
            for dialog in self.power_windows.values():
                dialog.update_inventory(result.payload['ports'])
        self.window.statusBar().showMessage(message, 7000, state=state)

    def open_configuration(self):
        self._open_editor('configuration')

    def open_channels(self):
        self._open_editor('channels')

    def _open_editor(self, kind):
        project = self._current()
        if project is None or not self.ready or self.closing:
            return
        dialog = self.configuration_editors.get(project.project_id)
        if dialog is not None:
            if getattr(dialog, 'editor_kind', 'configuration') != kind:
                field = 'enabled' if kind == 'channels' else 'runtime'
                self.blocker_review.status('请先保存或关闭当前项目的另一个配置窗口', project.project_id,
                                           ReviewTarget(kind, field))
                return
            dialog.showNormal()
            dialog.raise_()
            return
        if project.can_configure and project.project_id not in self._configuration_pending:
            self._configuration_submit('configuration_open' if kind == 'configuration' else 'channels_editor_open', project.project_id)

    def _configuration_result(self, result, identifier, operation):
        dialog = self.configuration_editors.get(identifier)
        if operation in ('configuration_close', 'channels_editor_close'):
            self.blocker_review.editor_closed(identifier, not result.error)
            if not result.error:
                return
        opening = operation in ('configuration_open', 'channels_editor_open')
        kind = 'channels' if operation.startswith('channels_editor_') else 'configuration'
        if operation == 'configuration_checkpoint':
            if dialog is not None and dialog.dirty and not dialog.busy:
                if result.error:
                    dialog.feedback.show_result_error(result)
                elif dialog.feedback.text() == '有未保存的修改':
                    dialog.feedback.setText('恢复草稿已保存，正式配置待提交', state='completed')
            return
        if opening:
            self._configuration_pending.discard(identifier)
        if result.error:
            if dialog is not None:
                dialog.set_busy(False)
                dialog.feedback.show_result_error(result)
                if operation == 'configuration_property_history' and dialog.property_page is not None:
                    dialog.property_page.set_history(dict(error='无法读取属性检测历史'))
            if opening or operation == 'configuration_reload':
                self.blocker_review.finish(identifier, kind, dialog if not opening else None)
            self.blocker_review.warning(result, '配置操作未完成', dialog, identifier)
            return
        if opening:
            if self.closing:
                return
            draft = result.payload
            if operation == 'configuration_open':
                from src.ui.qt.configuration_dialog import ConfigurationDialog
                dialog = ConfigurationDialog(draft, self.window)
                module = 'test_item_config'
                kind, save_op, reload_op = 'configuration', 'configuration_save', 'configuration_reload'
                dialog.defaults_load_requested.connect(lambda values, key=identifier: self._configuration_submit('configuration_check_defaults_load', key, values))
                dialog.defaults_save_requested.connect(lambda values, key=identifier: self._configuration_submit('configuration_check_defaults_save', key, values))
                dialog.checkpoint_requested.connect(lambda values, key=identifier: self._configuration_submit('configuration_checkpoint', key, values))
                dialog.property_history_requested.connect(lambda values, key=identifier: self._configuration_submit('configuration_property_history', key, values))
                dialog.property_export_requested.connect(lambda values, key=identifier: self._configuration_submit('configuration_property_export', key, values))
                dialog.property_capture_requested.connect(lambda values, key=identifier: self._configuration_submit('configuration_property_capture', key, values))
                dialog.property_stop_requested.connect(lambda values, key=identifier: self._configuration_submit('configuration_property_stop', key, values))
                dialog.property_confirm_requested.connect(lambda values, key=identifier: self._configuration_submit('configuration_property_confirm', key, values))
                dialog.wifi_interfaces_requested.connect(lambda values, key=identifier: self._configuration_submit('configuration_wifi_interfaces', key, values))
                dialog.pretest_requested.connect(lambda values, key=identifier: self._configuration_submit('configuration_pretest_preview', key, values))
                dialog.pretest_stop_requested.connect(lambda values, key=identifier: self._configuration_submit('configuration_pretest_stop', key, values))
                dialog.version_requested.connect(lambda values, key=identifier: self._configuration_submit('configuration_version_preview', key, values))
                dialog.push_trial_requested.connect(lambda values, key=identifier: self._configuration_submit('configuration_push_preview', key, values))
            else:
                from src.ui.qt.channel_configuration_dialog import ChannelConfigurationDialog
                dialog = ChannelConfigurationDialog(draft, self.window)
                module = 'channel_configuration'
                kind, save_op, reload_op = 'channels', 'channels_editor_preview', 'channels_editor_reload'
                dialog.resources_requested.connect(self.refresh_resources)
                dialog.rename_requested.connect(lambda values, key=identifier: self._configuration_submit(
                    'channels_editor_rename_preview', key, values))
            self.bind_module_window(dialog, identifier, module, size_on_close=True)
            dialog.editor_kind = kind
            self.configuration_editors[identifier] = dialog
            dialog.save_requested.connect(lambda values, key=identifier, op=save_op: self._configuration_submit(op, key, values))
            dialog.reload_requested.connect(lambda values, key=identifier, op=reload_op: self._configuration_submit(op, key, values))
            dialog.finished.connect(lambda outcome, key=identifier, token=draft.token, editor_kind=kind: self._configuration_closed(
                key, token, editor_kind, getattr(dialog, 'discard_revision', '')))
            if kind == 'configuration' and draft.recovered_values is not None:
                def current():
                    return (not self.closing and self.configuration_editors.get(identifier) is dialog
                            and dialog.draft is draft)

                def recover():
                    if not current():
                        return
                    choice = draft_choice(dialog, '恢复未保存的配置草稿',
                        '上次有未保存的页面输入。恢复后仍需手动保存。放弃草稿会清除恢复记录并加载已保存的配置。',
                        ('恢复草稿', '放弃草稿', '保留草稿并关闭'))
                    if not current():
                        return
                    dialog.set_busy(False)
                    if not dialog.isVisible() or choice not in (QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No):
                        dialog.close()
                        return
                    dialog.finished.disconnect(closed_before_recovery)
                    if choice == QMessageBox.StandardButton.Yes:
                        dialog.set_draft(draft, restore=True)
                    else:
                        dialog.reload_discarding_recovery()
                        if dialog.busy:
                            return
                    self.blocker_review.finish(identifier, kind, dialog)

                def closed_before_recovery(_):
                    self.blocker_review.finish(identifier, kind, None)

                dialog.finished.connect(closed_before_recovery)
                dialog.defer_recovery(recover)
                dialog.show()
                return
            dialog.show()
            if kind == 'channels':
                if self._inventory_request is not None:
                    dialog.set_resources_refreshing(True)
                else:
                    dialog.request_resources()
            self.blocker_review.finish(identifier, kind, dialog)
        elif dialog is not None:
            if operation.startswith('configuration_pretest_'):
                self._pretest_result(identifier, dialog, operation.removeprefix('configuration_pretest_'), result.payload)
                return
            if operation.startswith('configuration_version_'):
                self._version_result(identifier, dialog, operation.removeprefix('configuration_version_'), result.payload)
                return
            if operation.startswith('configuration_push_'):
                self._push_trial_result(identifier, dialog, operation.removeprefix('configuration_push_'), result.payload)
                return
            if operation.startswith('channels_editor_rename_'):
                self._adapter_rename_result(identifier, dialog, operation.removeprefix('channels_editor_rename_'), result.payload)
                return
            if operation == 'channels_editor_preview':
                preview = result.payload
                token = dialog.draft.token
                def decided(approved):
                    if self.configuration_editors.get(identifier) is dialog and dialog.draft.token == token and not self.closing:
                        arguments = dict(token=token)
                        if approved:
                            arguments['confirmation'] = preview['confirmation']
                        self._configuration_submit('channels_editor_save' if approved else 'channels_editor_cancel',
                                                   identifier, arguments)
                dialog.show_save_review(preview, decided)
                return
            dialog.set_busy(False)
            if operation == 'configuration_wifi_interfaces':
                dialog.set_wifi_interfaces(result.payload)
            elif operation == 'configuration_check_defaults_load':
                dialog.apply_default_checks(result.payload)
            elif operation == 'configuration_check_defaults_save':
                dialog.feedback.setText(f'已保存 {result.payload} 项本机默认检查项', state='completed')
            elif operation == 'configuration_property_history':
                dialog.property_page.set_history(result.payload)
            elif operation == 'configuration_property_export':
                dialog.feedback.setText(f'已导出 {result.payload} 条属性检测记录', state='completed')
            elif operation in ('configuration_property_capture', 'configuration_property_stop'):
                dialog.show_property_capture(result.payload)
            elif operation == 'configuration_property_confirm':
                dialog.property_page.select_capture(result.payload['batch'], result.payload['item_ids'])
                dialog.feedback.setText('基准已确认，请保存项目配置后使用', state='completed')
            elif operation == 'channels_editor_cancel':
                dialog.feedback.setText('已取消保存，界面输入保留，未写入文件', state='stopped')
            elif operation == 'channels_editor_save':
                dialog.set_draft(result.payload, keep_rows=True)
                dialog.feedback.setText('保存成功，项目版本已更新', state='completed')
            else:
                dialog.set_draft(result.payload)
                if operation == 'configuration_reload':
                    self.blocker_review.finish(identifier, kind, dialog)
                dialog.feedback.setText('保存成功，项目版本已更新' if operation == 'configuration_save' else '已重新加载磁盘配置',
                                        state='completed')

    def _adapter_rename_result(self, identifier, dialog, operation, payload):
        if operation == 'preview':
            yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
            accepted = (not self.closing and self.window.selected_project == identifier
                        and QMessageBox.question(dialog, '确认 Windows 网卡改名', payload['summary'], yes | no, no) == yes)
            suffix = 'confirm' if accepted else 'cancel'
            arguments = dict(token=dialog.draft.token)
            if accepted:
                arguments['confirmation'] = payload['confirmation']
            self._configuration_submit('channels_editor_rename_' + suffix, identifier, arguments)
            return
        dialog.set_busy(False)
        if operation == 'cancel':
            dialog.feedback.setText('已取消改名，原选择和通道配置保留', state='stopped')
            return
        if payload['state'] == 'done':
            inventory, _ = self.adapter.device_inventory_snapshot()
            dialog.adapters = [adapter.alias for adapter in inventory.adapters]
            dialog.apply_rename(payload)
        else:
            self.blocker_review.warnings.enqueue(
                dialog, '网卡改名未完成', payload['message'],
                lambda: self.blocker_review.open(identifier, ReviewTarget('channels', 'resources')))
        extra = '\n有未保存的通道修改' if dialog.dirty else ''
        dialog.feedback.setText(payload['message'] + extra,
                                state='warning' if payload['state'] != 'done' or dialog.dirty else 'completed')

    def _pretest_result(self, identifier, dialog, action, payload):
        if action == 'preview':
            selected = ()
            if not self.closing and self.window.selected_project == identifier:
                selected = review_pretest(dialog, payload)
            if not self.closing and self.configuration_editors.get(identifier) is dialog:
                accepted = selected and self.window.selected_project == identifier
                arguments = dict(token=dialog.draft.token)
                if accepted:
                    arguments.update(confirmation=payload['confirmation'], channel_ids=list(selected))
                self._configuration_submit('configuration_pretest_execute' if accepted else 'configuration_pretest_cancel',
                    identifier, arguments)
            return
        dialog.set_busy(False)
        if action == 'execute':
            dialog.show_pretest((payload, 'queued', True, ''))
        elif action == 'cancel':
            dialog.feedback.setText('已取消，未启动预备测试', state='stopped')
        elif action == 'stop' and payload.get('state') == 'stop_requested':
            dialog.show_pretest((payload['job_id'], 'stop_requested', True, ''))

    def _version_result(self, identifier, dialog, action, payload):
        if action == 'preview':
            yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
            summary = payload['summary']
            current = not self.closing and self.window.selected_project == identifier
            accepted = current and (not summary or
                QMessageBox.question(dialog, '确认查询样机版本', summary, yes | no, no) == yes)
            if not self.closing and self.configuration_editors.get(identifier) is dialog:
                execute = accepted and self.window.selected_project == identifier
                operation = 'configuration_version_execute' if execute else 'configuration_version_cancel'
                self._configuration_submit(operation, identifier,
                    dict(token=dialog.draft.token, confirmation=payload['confirmation']))
            return
        dialog.set_busy(False)
        if action == 'execute':
            dialog.show_version_query(payload)
        elif action == 'cancel':
            dialog.feedback.setText('已取消，未查询样机版本', state='stopped')

    def _push_trial_result(self, identifier, dialog, action, payload):
        if action == 'preview':
            yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
            accepted = (not self.closing and self.window.selected_project == identifier and
                QMessageBox.question(dialog, '确认发送测试消息', payload['summary'], yes | no, no) == yes)
            if not self.closing and self.configuration_editors.get(identifier) is dialog:
                execute = accepted and self.window.selected_project == identifier
                operation = 'configuration_push_execute' if execute else 'configuration_push_cancel'
                self._configuration_submit(operation, identifier,
                    dict(token=dialog.draft.token, confirmation=payload['confirmation']))
            return
        dialog.set_busy(False)
        if action == 'execute':
            dialog.show_push_trial(payload)
        elif action == 'cancel':
            dialog.feedback.setText('已取消，未发送测试消息', state='stopped')

    def _configuration_closed(self, identifier, token, kind='configuration', discard_revision=''):
        self.configuration_editors.pop(identifier, None)
        arguments = dict(token=token)
        if discard_revision:
            arguments['discard_revision'] = discard_revision
        operation = 'configuration_close' if kind == 'configuration' else 'channels_editor_close'
        if self.blocker_review.waiting_for_editor and self.blocker_review.pending[0] == identifier:
            if self._configuration_submit(operation, identifier, arguments) is None:
                self.blocker_review.editor_closed(identifier, False)
        else:
            self.submit(operation, identifier, arguments)

    def _close_editor(self, identifier):
        if identifier in self._configuration_pending:
            self.window.statusBar().showMessage('正在加载配置，请等待后关闭', state='waiting')
            return False
        dialog = self.configuration_editors.get(identifier)
        return dialog is None or dialog.close()

    def _prepare_test(self, operation, tasks=()):
        project = self._current()
        return self.prepare_project_test(project, operation, tasks)

    def prepare_project_test(self, project, operation, tasks=(), *, inspect_blockers=False):
        if not self.ready or self.closing or project is None or project.project_id in self._preparing:
            return
        if operation == 'network.line_check':
            if not project.can_check_environment:
                return
        elif operation == SINGLE_POWER:
            if not project.can_use_single_power or project.project_id in self._configuration_pending:
                return
        elif not (inspect_blockers or project.can_start):
            return
        request = self.submit('prepare_execution', project.project_id, operation, tasks)
        if request is not None:
            self._preparing.add(project.project_id)
            self._prepare_requests[request] = project.project_id
        self._sync_actions()
        return request

    def start_test(self):
        project = self._current()
        if project is not None:
            return self._prepare_test('service_aging.start' if project.project_type == 'service_aging' else 'aging.start')

    def open_single_power(self):
        project = self._current()
        if project and project.can_use_single_power and project.project_id not in self._configuration_pending:
            self.open_power_for(project.project_id)

    def open_power_for(self, identifier):
        if not self.ready or self.closing or identifier in self._preparing or identifier in self._power_options.values():
            return
        dialog = self.power_windows.get(identifier)
        if dialog is not None:
            dialog.showNormal()
            dialog.raise_()
            dialog.activateWindow()
            return
        request = self.submit('single_power_options', identifier)
        if request is not None:
            self._power_options[request] = identifier
        self._sync_actions()

    def _power_scope(self, identifier):
        if identifier == 'independent-power':
            from types import SimpleNamespace
            return SimpleNamespace(project_id=identifier, name='独立模式', can_use_single_power=True)
        return next((p for p in self.window.projects if p.project_id == identifier), None)

    def _show_single_power(self, result):
        project = self._power_scope(result.project_id)
        if self.closing or project is None:
            return
        from src.ui.qt.single_power_dialog import SinglePowerDialog
        dialog = SinglePowerDialog(project, result.payload, self.window)
        self.power_windows[result.project_id] = dialog
        self.independent.bind(result.project_id, dialog)
        dialog.review_requested.connect(lambda target: self.prepare_project_test(
            self._power_scope(dialog.project_id), SINGLE_POWER, target))
        dialog.inventory_requested.connect(self.refresh_resources)
        dialog.finished.connect(lambda _: self.power_windows.pop(result.project_id, None))
        dialog.show()
        self.blocker_review.finish(project.project_id, 'single_power', dialog)

    def resume_channel(self, identifier, number):
        project = self._current()
        if (not self.ready or self.closing or project is None or project.project_id != identifier
                or identifier in self._preparing or not any(c.number == number and c.can_resume for c in project.channels)):
            return
        request = self.submit('prepare_execution', identifier, 'aging.resume', (number,))
        if request is not None:
            self._preparing.add(identifier)
            self._prepare_requests[request] = identifier
        self._sync_actions()

    def open_power_log(self, identifier, number, kind):
        if self.ready and not self.closing and any(project.project_id == identifier for project in self.window.projects):
            self.submit('open_power_log', identifier, number, kind)

    def check_environment(self):
        self._prepare_test('network.line_check')

    def open_pipeline(self):
        project = self._current()
        if not self.ready or self.closing or project is None:
            return
        identifier = project.project_id
        dialog = self.pipeline_windows.get(identifier)
        if dialog is None:
            from src.ui.qt.pipeline_dialog import PipelineDialog
            dialog = PipelineDialog(project.name, self.window)
            self.bind_module_window(dialog, identifier, 'pipeline')
            self.pipeline_windows[identifier] = dialog
            dialog.start_requested.connect(lambda tasks: self._start_pipeline(identifier, tasks))
            dialog.configuration_requested.connect(lambda code: self._pipeline_configure(identifier, code))
            dialog.review_requested.connect(lambda target: self.blocker_review.open(identifier, target))
            dialog.refresh_requested.connect(lambda: self._refresh_pipeline(identifier))
            dialog.finished.connect(lambda _: self._forget_pipeline(identifier, dialog))
        dialog.showNormal()
        dialog.raise_()
        self._refresh_pipeline(identifier)

    def _forget_pipeline(self, identifier, dialog):
        if self.pipeline_windows.get(identifier) is dialog:
            self.pipeline_windows.pop(identifier)
        dialog.deleteLater()

    def _refresh_pipeline(self, identifier):
        if identifier not in self._pipeline_pending.values() and not self.closing:
            request = self.submit('pipeline_status', identifier)
            if request is not None:
                self._pipeline_pending[request] = identifier
        self._sync_actions()

    def _start_pipeline(self, identifier, tasks):
        self.window.select_project(identifier)
        self._prepare_test('pipeline.start', tasks)

    def _pipeline_configure(self, identifier, code):
        self.window.select_project(identifier)
        self.pipeline_windows[identifier].hide()
        if code == 'legacy_power_test':
            self.open_configuration()
        elif code == 'serial_terminal':
            self.open_serial()
        else:
            self.open_channels()

    def _stop_phase(self, project):
        if (project.project_id, project.run_id) in self._stop_requests.values():
            return 'submitting'
        if not project.resume_waiting and (project.state == 'stopping' or
                (not project.can_stop and project.overview_state == 'stopping')):
            return 'stopping'
        return ''

    def _sync_stop_button(self, project, allowed):
        control = self.window.detail.stop_button
        phase = self._stop_phase(project) if project else ''
        control.setEnabled(bool(allowed and project and project.can_stop and not phase))
        if not project:
            return
        normal = '停止监测' if project.project_type == 'service_aging' else '停止测试'
        control.setText({'submitting': '正在提交…', 'stopping': '安全收尾中'}.get(phase, normal))
        control.setToolTip('正在提交安全停止请求' if phase == 'submitting' else
                           '已请求安全停止，等待原业务收尾完成' if phase else
                           '请求当前任务安全停止，等待原业务确认终态')
        if bool(phase) != bool(control.property('stopPending')):
            control.setProperty('stopPending', bool(phase))
            control.setIcon(semantic_icon('stop-clock', V13_PALETTE.warning.text) if phase else
                            semantic_icon('stop', V13_PALETTE.error.text))

    def stop_test(self):
        project = self._current()
        if project is None or not project.can_stop or self.closing or self._stop_phase(project):
            return
        queued = ('\n取消等待续跑的通道：' + '、'.join(f'DUT{number:02d}' for number in project.resume_waiting)
            if project.resume_waiting else '')
        answer = QMessageBox.question(self.window, '停止测试',
            '请求项目“' + project.caption + '”的当前任务安全停止？\n任务：' + project.run_id + queued + '\n将等待原业务收尾完成。',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes or self.closing:
            return
        current = self._current()
        if (not current or (current.project_id, current.run_id, current.resume_waiting) !=
                (project.project_id, project.run_id, project.resume_waiting) or not current.can_stop):
            self.window.statusBar().showMessage('任务或续跑队列已变化，请重新核对停止目标', 6000, state='warning')
            return
        if not self._stop_phase(current):
            request = self.submit('stop_execution', current.project_id, current.run_id)
            if request is not None:
                self._stop_requests[request] = (current.project_id, current.run_id)
                self._sync_stop_button(current, self.ready)

    def submit(self, operation, *args, **options):
        assert_gui_thread()
        if self.feishu_repair.dialog is not None and operation != 'feishu_repair_release':
            return None
        try:
            if operation in ('upgrade_save', 'parameter_save', 'onu_save_profile', 'onu_save_business') and args[0] in self.independent.identifiers:
                dialog = self.independent.window(args[0])
                if dialog:
                    args = (*args, dialog.remember_password.isChecked())
            return self.adapter.submit(operation, *args, **options)
        except (ValueError, RuntimeError) as error:
            self.window.statusBar().showMessage(str(error), state='error')
            return None

    def _reread_task_receipt(self, project_id, run_id):
        project = self._current()
        if project and (project.project_id, project.run_id) == (project_id, run_id) and not self.closing:
            request = self.submit('refresh')
            message = '等待工作台自动刷新'
            if request is not None:
                self._receipt_reads[request] = (project_id, project.name, run_id)
                message = '已请求重新读取任务回执'
            self.window.logs.append_batch((LogView(datetime.now().strftime('%H:%M:%S'), 'INFO', project_id,
                                                  project.name, '[当前异常] ' + message, run_id),))

    def _receipt_read_finished(self, scope, projects, error):
        identifier, name, run = scope
        project = next((p for p in projects if (p.project_id, p.run_id) == (identifier, run)), None)
        if project is None:
            message = '原批次已切换'
        elif error:
            message = error
        else:
            error = next((r.receipt_read_error for r in project.attention_records or () if r.receipt_read_error), '')
            message = error or '已刷新原批次异常详情'
        self.window.logs.append_batch((LogView(datetime.now().strftime('%H:%M:%S'), 'WARN' if error else 'INFO',
                                              identifier, name, '[当前异常] 重新读取：' + message, run),))

    def _review_interruption(self, target, note):
        project = self._current()
        identifier = None
        if project and project.project_id == target.project_id and not self.closing:
            identifier = self.submit('review_interruption', target.project_id, target, note)
        self.window.detail.review_submitted(identifier)

    def _set_interface_font(self, action):
        points = action.data()
        if points == base_points():
            return
        apply_theme(QApplication.instance(), points)
        message = f'界面字号已切换为{action.text()}（{points} 磅）'
        self.window.logs.append_batch((LogView(datetime.now().strftime('%H:%M:%S'), 'INFO', '', '工作区', message),))

    def new_project(self):
        self.project_wizard.open()

    def open_project_setup(self):
        project = self._current()
        if project is not None:
            self.project_wizard.open(project)

    def open_project(self, path=None):
        if not self.ready or self.closing:
            return
        if not path:
            path, selected = QFileDialog.getOpenFileName(self.window, '打开项目', '', 'DUTPilot 项目 (project.linecheck.json)')
        if path:
            self.submit('open', path)

    def _populate_recent_menu(self):
        self.recent_menu.clear()
        for name, path in named_paths(self._recent_projects):
            action = self.recent_menu.addAction(str(name).replace('&', '&&'), lambda checked=False, path=path: self.open_project(path))
            action.setToolTip(path)
        missing = self.adapter.missing_projects.copy()
        for identifier, old in missing.items():
            action = self.recent_menu.addAction('重新定位 · ' + Path(old).name,
                lambda checked=False, key=identifier: self._relocate_project(key))
            action.setToolTip(old)
        if not self._recent_projects and not missing:
            self.recent_menu.addAction('暂无最近项目').setEnabled(False)

    def _relocate_project(self, identifier):
        path, _ = QFileDialog.getOpenFileName(self.window, '重新定位原项目', '', 'DUTPilot 项目 (project.linecheck.json)')
        if path:
            self.submit('open', path, identifier)

    def forget_recent_project(self):
        project = self._current()
        if self.ready and not self.closing and project is not None:
            self.submit('forget_recent', project.project_id)

    def import_legacy_project(self, source=None):
        if not self.ready or self.closing:
            return
        source = source or QFileDialog.getExistingDirectory(self.window, '选择旧程序目录或配置目录')
        if not source:
            return
        name, accepted = QInputDialog.getText(self.window, '导入旧项目', '新项目名称')
        if not accepted or not name.strip():
            return
        destination = QFileDialog.getExistingDirectory(self.window, '选择新的空项目文件夹')
        if destination:
            return self.submit('import_legacy', source, destination, name.strip())

    def migrate_project_layout(self):
        if not self.ready or self.closing:
            return
        path, _ = QFileDialog.getOpenFileName(self.window, '选择已关闭的项目', '',
                                             'DUTPilot 项目 (project.linecheck.json)')
        if not path or self.closing:
            return
        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
        summary = (f'{path}\n\n'
                   '整理会把草稿、已保存版本、运行快照、历史和界面状态移到 data 文件夹。'
                   '顶层日志和输入文件保留。完成后需用支持新目录的 DUTPilot 打开。\n\n'
                   '请先停止该项目的挂测、串口记录和其他任务，并关闭项目。'
                   '若上次整理中断，本次会先恢复。')
        if QMessageBox.question(self.window, '确认整理旧项目目录', summary, yes | no, no) == yes and not self.closing:
            if self.submit('migrate_project_layout', path) is not None:
                self.window.statusBar().showMessage('已提交目录整理', state='running')

    def open_imported_connections(self):
        if not self.ready or self.closing or self._imported_connection_request is not None:
            return
        if self._imported_connection_dialog is not None:
            self._imported_connection_dialog.showNormal()
            self._imported_connection_dialog.raise_()
            return
        self._imported_connection_request = self.submit('imported_connection_choices')
        self._sync_actions()

    def _select_imported_connection(self, identity):
        dialog = self._imported_connection_dialog
        if dialog is not None and not self.closing and self._imported_connection_request is None:
            self._imported_connection_request = self.submit('imported_connection_select', identity)
            if self._imported_connection_request is not None:
                dialog.set_busy(True)
                self._sync_actions()

    def _imported_connection_result(self, result):
        if result.identifier != self._imported_connection_request:
            return
        self._imported_connection_request = None
        if self.closing:
            return
        if result.operation == 'imported_connection_choices':
            if result.error:
                self.window.statusBar().showMessage(result.error, 10000, state='error')
                return
            from src.ui.qt.imported_connection_dialog import ImportedConnectionDialog
            dialog = ImportedConnectionDialog(result.payload, self.window)
            self._imported_connection_dialog = dialog
            dialog.selection_requested.connect(self._select_imported_connection)
            dialog.finished.connect(lambda _: setattr(self, '_imported_connection_dialog', None))
            dialog.show()
        elif self._imported_connection_dialog is not None:
            dialog = self._imported_connection_dialog
            dialog.set_busy(False)
            if result.error:
                dialog.feedback.show_result_error(result)
            else:
                self.window.statusBar().showMessage(result.payload + '接入配置已保存，启用须重启后在本机确认', 10000, state='completed')
                dialog.accept()

    def open_project_directory(self):
        project = self._current()
        if project is not None and self.ready and not self.closing:
            self.submit('open_project_directory', project.project_id)

    def open_run_configuration(self, project_id, job_id, run_id, revision):
        project = self._current()
        if (self.ready and not self.closing and project and project.project_id == project_id
                and project.configuration_identity == (job_id, run_id, revision)):
            self.submit('open_project_directory', project_id, job_id, run_id, revision)

    def save_project(self):
        project = self._current()
        if project is not None:
            self.submit('save', project.project_id)

    def rename_project(self):
        project = self._current()
        if project is None:
            return
        name, accepted = QInputDialog.getText(self.window, '重命名项目', '项目名称', text=project.name)
        if accepted and name.strip():
            self.submit('rename', project.project_id, name)

    def duplicate_project(self):
        project = self._current()
        if project is None:
            return
        choice = ''
        if project.dirty:
            answer = QMessageBox.question(self.window, '保存后另存为', '先保存当前项目配置，再创建独立副本？',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return
            choice = 'save'
        path = QFileDialog.getExistingDirectory(self.window, '另存为：选择空项目文件夹')
        if path:
            self.submit('duplicate', project.project_id, path, choice)

    def _close_choice(self, project):
        if not project.dirty:
            return ''
        answer = draft_choice(self.window, '保存项目配置', '项目“' + project.caption + '”有未保存的草稿。',
                              ('保存并关闭', '放弃草稿并关闭', '取消关闭'))
        return ('save' if answer == QMessageBox.StandardButton.Yes else
                'discard' if answer == QMessageBox.StandardButton.No else None)

    def close_project(self):
        project = self._current()
        if project is None:
            return
        wizard = self.project_wizard.dialog
        if wizard is not None and wizard.project_id == project.project_id and not wizard.close():
            return
        if not self._close_editor(project.project_id):
            return
        choice = self._close_choice(project)
        if choice is not None:
            operation = 'close'
            if project.active_task_count:
                answer = QMessageBox.question(self.window, '停止并关闭项目',
                    '项目“' + project.caption + '”仍有任务。请求安全停止，收尾完成后关闭项目？',
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
                if answer != QMessageBox.StandardButton.Yes:
                    return
                operation = 'stop_and_close'
            if self.ai_chat.can_close_case(project.project_id):
                self._remember_tool_windows(project.project_id)
                self.submit(operation, project.project_id, choice)

    def delete_project(self):
        project = self._current()
        if project is None or not project.directory or self.closing or self._project_recycle_request is not None:
            return
        wizard = self.project_wizard.dialog
        if (project.editor_open or project.project_id in self.configuration_editors
                or (wizard is not None and wizard.project_id == project.project_id)):
            self.window.statusBar().showMessage('请先关闭本项目配置编辑器，再删除项目', 7000, state='warning')
            return
        if not self.ai_chat.can_close_case(project.project_id):
            return
        buttons = QMessageBox.StandardButton
        box = QMessageBox(QMessageBox.Icon.Warning, '删除当前项目', '', buttons.Yes | buttons.Cancel, self.window)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(f'项目：{project.name}\n目录：{project.directory}\n\n'
                    '整个项目文件夹将移入 Windows 回收站，包括配置草稿、任务记录、日志和手动存放的文件。')
        box.button(buttons.Yes).setText('移到回收站')
        box.button(buttons.Cancel).setText('取消')
        box.setDefaultButton(buttons.Cancel)
        box.setEscapeButton(buttons.Cancel)
        try:
            if box.exec() != buttons.Yes or self.closing:
                return
        finally:
            box.deleteLater()
        self._remember_tool_windows(project.project_id)
        self._project_recycle_request = self.submit('delete_project', project.project_id, project.directory,
                                                    project.name, project.saved_revision)
        if self._project_recycle_request is not None:
            self.window.statusBar().showMessage('正在核对项目状态和回收站操作…', 7000, state='running')
            self._sync_actions()

    def project_menu(self, point):
        index = self.window.navigation.indexAt(point)
        identifier = index.data(Qt.ItemDataRole.UserRole)
        if identifier:
            self.window.select_project(identifier)
        self._sync_actions()
        self.menu.popup(self.window.navigation.viewport().mapToGlobal(point))

    def poll(self):
        assert_gui_thread()
        with self.blocker_review.warnings.batch():
            self._poll_updates()

    def _poll_updates(self):
        self.app_update.poll()
        now = time.monotonic()
        if self._last_gui_poll is not None:
            self._gui_gap_peak = max(self._gui_gap_peak or 0, (now - self._last_gui_poll) * 1000)
        self._last_gui_poll = now
        projects, logs, results = self.adapter.take_updates()
        wizard = self.project_wizard.dialog
        creating = wizard is not None and not wizard.project_id
        if self.configuration_editors or creating:
            _, leases = self.adapter.device_inventory_snapshot()
            if creating:
                wizard.environment.set_power_claims(leases.entries)
            for dialog in tuple(self.configuration_editors.values()):
                if getattr(dialog, 'editor_kind', '') == 'channels':
                    dialog.set_power_claims(leases.entries)
        self._log_batch_peak = max(self._log_batch_peak, len(logs))
        if now >= self._next_health:
            self.window.dashboard.system_health.update_status(self.adapter.health_snapshot(),
                now, self._gui_gap_peak, self._log_batch_peak, projects)
            self._next_health = now + 1
            self._gui_gap_peak = None
            self._log_batch_peak = 0
        self.window.set_projects(projects)
        if logs:
            self.window.logs.append_batch(logs)
        for result in results:
            if result.operation == 'import_legacy':
                self.app_update.import_finished(result.identifier)
            if self.independent.handle(result):
                continue
            scope = self._receipt_reads.pop(result.identifier, None)
            if scope:
                self._receipt_read_finished(scope, projects, result.error)
            if result.operation == 'refresh':
                self.window.set_refresh_status(result.error)
                status = self.window.statusBar()
                if result.error:
                    if not self._refresh_error and not status.currentMessage():
                        self._refresh_error = '自动刷新失败，当前显示上次取得的项目状态。' + result.error
                        status.showMessage(self._refresh_error, 5000, state='error')
                else:
                    if self._refresh_error and status.currentMessage() == self._refresh_error:
                        status.clearMessage()
                    self._refresh_error = ''
                continue
            if result.operation == 'stop_execution':
                self._stop_requests.pop(result.identifier, None)
            if result.operation == 'review_interruption':
                self.window.detail.review_finished(result)
                self.window.statusBar().showMessage(result.error or '现场核对已保存', 7000,
                                                    state='error' if result.error else 'completed')
                continue
            if self.feishu_repair.handle_result(result):
                continue
            if result.operation in EXTENSION_OPERATIONS:
                if self.extensions_dialog is not None:
                    self.extensions_dialog.handle_result(result)
                continue
            if result.operation in PLATFORM_CONFIG_OPERATIONS:
                if self.platform_configuration_dialog is not None:
                    self.platform_configuration_dialog.handle_result(result)
                continue
            if self.project_wizard.handle_result(result):
                continue
            if result.operation in ('remote_scope_read', 'remote_scope_save'):
                if self.remote_scope_dialog is not None and not self.closing:
                    self.remote_scope_dialog.show_result(result)
                continue
            if self.power_setup.handle_result(result) or self.ai_chat.handle_result(result):
                continue
            if self.model_settings.handle_result(result):
                continue
            if result.operation in ('imported_connection_choices', 'imported_connection_select'):
                self._imported_connection_result(result)
                continue
            if (self.aging_history.handle_result(result) or self.log_history.handle_result(result) or self.archived_logs.handle_result(result)
                    or self.channel_history.handle_result(result)):
                continue
            if result.operation in ('open_power_log', 'open_project_directory', 'migrate_project_layout'):
                self.window.statusBar().showMessage(result.error or result.payload, 7000,
                                                    state='error' if result.error else 'completed')
                continue
            if result.operation == 'delete_project':
                self._project_recycle_request = None
                if result.error:
                    self.window.statusBar().showMessage(result.error, 10000, state='error')
                else:
                    self._recent_projects, warning = result.payload
                    message = '项目已移入回收站。可在 Windows 中还原，再通过「打开项目…」打开。'
                    if warning:
                        message += ' ' + warning + '。'
                    self.window.statusBar().showMessage(message, 10000, state='warning' if warning else 'completed')
                continue
            if result.operation == 'export_logs':
                self._log_export_pending = False
                is_handover = result.identifier == self._handover_export
                self._handover_export = None
                message = result.error or ('已导出交接摘要' if is_handover else f'已导出 {result.payload} 项筛选日志')
                self.window.statusBar().showMessage(message, 7000,
                                                    state='required' if result.input_required else 'error' if result.error else 'completed')
                continue
            if result.operation == 'refresh_inventory':
                self._inventory_finished(result)
                continue
            if result.operation == 'single_power_options':
                self._power_options.pop(result.identifier, None)
                if not result.error:
                    self._show_single_power(result)
                    continue
                self.blocker_review.finish(result.project_id, 'single_power', None)
            if self.parameter_writer.handle_result(result) or self.onu_query.handle_result(result):
                continue
            observation = self._job_serial_requests.pop(result.identifier, None)
            if observation is not None:
                self._job_serial_result(result, *observation)
                continue
            upgrade = self._upgrade_requests.pop(result.identifier, None)
            if upgrade is not None:
                self._upgrade_result(result, *upgrade)
                continue
            dut = self._dut_requests.pop(result.identifier, None)
            if dut is not None:
                self._dut_result(result, *dut)
                continue
            serial = self._serial_requests.pop(result.identifier, None)
            if serial is not None:
                self._serial_result(result, *serial)
                continue
            if (not result.error and result.project_id in self.pipeline_windows
                    and result.operation in ('configuration_save', 'channels_editor_save', 'serial_directory')):
                self._refresh_pipeline(result.project_id)
            configuration = self._configuration_requests.pop(result.identifier, None)
            if configuration is not None:
                self._configuration_result(result, *configuration)
                continue
            if result.operation == 'prepare_execution':
                self._preparing.discard(self._prepare_requests.pop(result.identifier, result.project_id))
            if result.operation == 'pipeline_status':
                identifier = self._pipeline_pending.pop(result.identifier, '')
                dialog = self.pipeline_windows.get(identifier)
                if dialog is not None and not result.error and not self.closing:
                    dialog.show_status(result.payload)
                    continue
            if result.operation == 'confirm_execution':
                monitor = self._monitor_requests.pop(result.identifier, None)
                if (monitor and not self.closing and not result.error and result.payload
                        and monitor == result.project_id == self.window.selected_project):
                    self.window.follow_admitted_run(monitor, result.payload)
                self.ai_chat.power_request_feedback(result.identifier, result.error or '原挂测任务已受理，可查询当前批次进度。',
                                                    state='failed' if result.error else 'submitted')
                identifier = self._pipeline_pending.pop(result.identifier, '')
                dialog = self.pipeline_windows.get(identifier)
                if dialog is not None and not result.error and not self.closing:
                    dialog.hide()
            if result.error:
                if result.operation == 'prepare_execution':
                    self.ai_chat.power_request_feedback(result.identifier, result.error)
                if result.operation == 'close_rejected':
                    self.closing = False
                    self.closing_changed.emit(False)
                    self.feishu_repair.cancel_restart()
                    self.app_update.restart_version = None
                    self.parameter_writer.set_closing(False)
                    self.onu_query.set_closing(False)
                    for dialog in self.serial_windows.values():
                        dialog.set_busy(False)
                    for dialog in self.dut_windows.values():
                        dialog.set_busy(False)
                    for dialog in self.upgrade_windows.values():
                        dialog.set_busy(False)
                self.window.statusBar().showMessage(result.error,
                                                    state='required' if result.input_required else 'error')
                if result.operation == 'initialization_failed':
                    self.window.set_mode_message('项目服务加载失败')
                    if self.app_update.trial_token:
                        self.request_close()
                    self.window.logs.append_batch((LogView(datetime.now().strftime('%H:%M:%S'), 'ERROR', '', '工作区', result.error),))
                if result.operation != 'initialization_failed':
                    self.blocker_review.warning(result, '项目操作未完成')
                continue
            if result.operation == 'ready':
                self.ready = True
                self.app_update.workspace_ready()
                if result.project_id:
                    self.window.select_project(result.project_id)
                self._recent_projects, recent_error = result.payload
                if recent_error:
                    self.window.statusBar().showMessage(recent_error, 10000, state='warning')
                self.window.set_mode_message('')
                self.window.dashboard.new_button.setToolTip('通过原项目服务创建独立项目')
                self.window.dashboard.open_button.setToolTip('打开原项目格式，不自动恢复设备任务')
                self.window.logs.append_batch((LogView(datetime.now().strftime('%H:%M:%S'), 'INFO', '',
                    '工作区', 'Qt工作区已就绪；测试须核对已保存配置并明确确认'),))
            elif result.operation == 'prepare_execution':
                confirmation = result.payload
                def still_targeted():
                    if confirmation.operation == SINGLE_POWER:
                        return self._power_scope(confirmation.project_id) is not None
                    return confirmation.project_id == self.window.selected_project

                if (self.closing or not still_targeted()
                        or not self.ai_chat.power_request_current(result.identifier)):
                    self.ai_chat.power_request_feedback(result.identifier, '原请求上下文已变化，本次未启动。', state='not_started')
                    if not self.closing:
                        self.blocker_review.status('项目已切换，本次测试确认未执行，请在目标项目重新操作',
                                                   confirmation.project_id, ReviewTarget('project', 'start'))
                        self.submit('cancel_confirmation', confirmation.project_id, confirmation.token)
                    continue
                title = {'aging.resume': '确认通道续跑', SINGLE_POWER: '确认单次自动上/下电'}.get(
                    confirmation.operation, '确认测试目标与配置')
                self.ai_chat.power_preview_opened(result.identifier)
                if confirmation.targets:
                    answer = review_execution(self.window, title, confirmation)
                else:
                    answer = QMessageBox.question(self.window, title, confirmation.summary,
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
                if (answer == QMessageBox.StandardButton.Yes and not self.closing
                        and still_targeted()
                        and self.ai_chat.power_request_current(result.identifier)):
                    request = self.submit('confirm_execution', confirmation.project_id, confirmation.token)
                    if request is not None and (confirmation.operation in ('aging.start', 'aging.resume', 'service_aging.start')
                            or confirmation.operation == 'pipeline.start' and 'legacy_power_test' in confirmation.tasks):
                        self._monitor_requests[request] = confirmation.project_id
                    self.ai_chat.power_request_feedback(result.identifier, '正在等待原挂测任务受理回执。' if request is not None else '挂测请求未提交。',
                                                        state='forwarding' if request is not None else 'not_started', next_request=request)
                    if request is not None and confirmation.operation == 'pipeline.start':
                        self._pipeline_pending[request] = confirmation.project_id
                else:
                    self.ai_chat.power_request_feedback(result.identifier, '已取消原挂测启动确认，本次未提交。', state='cancelled')
                    self.submit('cancel_confirmation', confirmation.project_id, confirmation.token)
            elif result.operation in RECENT_CHANGES:
                self._recent_projects = result.payload
                if result.operation == 'forget_recent':
                    self.window.statusBar().showMessage('已从最近列表移除，项目文件保留', 7000, state='completed')
                elif result.project_id:
                    self.window.select_project(result.project_id)
                    if result.operation == 'import_legacy':
                        self.window.statusBar().showMessage('旧配置已导入独立项目，原目录已保留。请核对网卡、COM 和文件路径。', 15000,
                                                            state='warning')
        self._sync_actions()
        self._show_device_inventory()
        opened = {project.project_id for project in projects}
        self.project_wizard.prune(opened)
        for identifier, dialog in tuple(self.pipeline_windows.items()):
            if identifier not in opened or self.closing and self.adapter.closed.is_set():
                dialog.close()
        for identifier in self._pipeline_serial_seen.keys() - opened:
            self._pipeline_serial_seen.pop(identifier)
        if not self.closing:
            for project in projects:
                identifier, run = project.project_id, project.pipeline_serial_run
                if (run and self._pipeline_serial_seen.get(identifier) != run
                        and not any(entry[0] == identifier for entry in self._serial_requests.values())):
                    self._pipeline_serial_seen[identifier] = run
                    self._serial_submit(identifier, 'show', {})
        tools_open = opened.union(self.independent.identifiers)
        self.parameter_writer.prune(tools_open, self.closing and self.adapter.closed.is_set())
        self.onu_query.prune(tools_open, self.closing and self.adapter.closed.is_set())
        self.log_history.prune(opened)
        self.aging_history.prune(opened)
        self.feishu_repair.poll()
        self.app_update.discover_if_due()
        self.channel_history.poll(projects)
        self.archived_logs.prune(opened)
        self.model_settings.prune(opened)
        self.ai_chat.poll(opened)
        for key, dialog in tuple(self.power_windows.items()):
            if self.closing or key not in tools_open:
                dialog.close()
        if self.closing:
            self.independent.close()
        if self.independent.active:
            self._independent_observations = self.adapter.tool_observations()
        current_batches = {project.project_id: project.serial_observation[1] for project in projects}
        current_batches.update({key: value[1] for key, value in self._independent_observations.items()})
        for identifier, dialog in tuple(self.job_serial_windows.items()):
            if current_batches.get(identifier) != dialog.batch or self.closing and self.adapter.closed.is_set():
                dialog.close()
        for identifier in self._job_serial_seen.keys() - tools_open:
            self._job_serial_seen.pop(identifier)
        for identifier, dialog in tuple(self.upgrade_windows.items()):
            if identifier not in tools_open or self.closing and self.adapter.closed.is_set():
                dialog.allow_close = True
                dialog.close()
        for identifier, dialog in tuple(self.dut_windows.items()):
            if identifier not in tools_open or self.closing and self.adapter.closed.is_set():
                dialog._allow_close = True
                dialog.close()
        for identifier, dialog in tuple(self.serial_windows.items()):
            if identifier not in tools_open or self.closing and self.adapter.closed.is_set():
                dialog._allow_close = True
                dialog.close()
        if (self.closing and self.adapter.closed.is_set() and self.app_update.worker.finish_close()
                and self.adapter.finish_log_close()):
            self.timer.stop()
            self._allow_close = True
            self.window._close_coordinator = None
            self.window.close()
            return
        if self.ready and not self.closing and time.monotonic() >= self._next_refresh:
            self._next_refresh = time.monotonic() + 1
            self.submit('refresh')
        if self.ready and not self.closing and time.monotonic() >= self._serial_next_poll:
            self._serial_next_poll = time.monotonic() + .2
            for identifier, dialog in tuple(self.serial_windows.items()):
                if identifier not in self._serial_pending and not dialog.busy:
                    self._serial_submit(identifier, 'poll', dict(token=dialog.token, active=dialog.active))
        if self.ready and not self.closing and time.monotonic() >= self._dut_next_poll:
            self._dut_next_poll = time.monotonic() + .3
            pending = {item[0] for item in self._dut_requests.values()}
            for identifier, dialog in tuple(self.dut_windows.items()):
                if identifier not in pending and not dialog.busy and not dialog.detaching:
                    self._dut_submit(identifier, 'poll', dict(token=dialog.token))
        if self.ready and not self.closing and time.monotonic() >= self._upgrade_next_poll:
            self._upgrade_next_poll = time.monotonic() + .3
            pending = {key for key, _ in self._upgrade_requests.values()}
            for identifier, dialog in tuple(self.upgrade_windows.items()):
                if identifier not in pending and not dialog.busy and not dialog.detaching:
                    self._upgrade_submit(identifier, 'poll', dict(token=dialog.token))
            self._poll_job_serial(projects)
            self.parameter_writer.poll()
            self.onu_query.poll()

    def request_close(self, *, update_version=None):
        assert_gui_thread()
        if self.closing or self.feishu_repair.dialog is not None:
            return
        if self.project_wizard.dialog is not None and not self.project_wizard.dialog.close():
            return
        if self.extensions_dialog is not None and not self.extensions_dialog.close():
            return
        if self.platform_configuration_dialog is not None and not self.platform_configuration_dialog.close():
            return
        if self.remote_scope_dialog is not None and not self.remote_scope_dialog.close():
            self.window.statusBar().showMessage('正在保存远程项目范围，请等待实际写入结果', 5000, state='running')
            return
        if self._imported_connection_dialog is not None and not self._imported_connection_dialog.close():
            return
        if any(not self._close_editor(project.project_id) for project in self.window.projects):
            return
        active = [project.name for project in self.window.projects if project.active_task_count]
        if self.independent.active:
            active.extend(self.adapter.active_tool_names())
        if active and update_version:
            self.app_update.worker.log('[检查更新] 检测到活动测试，已推迟重启。')
            return
        if active:
            answer = QMessageBox.question(self.window, '停止任务并退出',
                '仍有测试任务运行。请求安全停止所有当前Qt任务，收尾完成后退出？\n' + '\n'.join(active),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return
        choices = {}
        for project in self.window.projects:
            choice = self._close_choice(project)
            if choice is None:
                return
            choices[project.project_id] = choice
        if any(not self.ai_chat.can_close_case(identifier) for identifier in choices):
            return
        for identifier in choices:
            self._remember_tool_windows(identifier)
        if update_version and self.app_update.blocked_reason():
            self.app_update.worker.log('[检查更新] ' + self.app_update.blocked_reason())
            return
        self.app_update.restart_version = update_version
        if update_version:
            self.app_update.worker.log(f'[检查更新] 操作员确认切换至 {update_version}，正在保存工作区。')
        self.closing = True
        self.closing_changed.emit(True)
        self.app_update.begin_close()
        self.parameter_writer.set_closing(True)
        self.onu_query.set_closing(True)
        for dialog in self.serial_windows.values():
            dialog.set_busy(True)
        for dialog in self.dut_windows.values():
            dialog.set_busy(True)
        for dialog in self.upgrade_windows.values():
            dialog.set_busy(True)
        self.window.set_mode_message('正在等待测试、串口、项目和更新操作收尾…')
        self._sync_actions()
        self.adapter.begin_close(choices, update_logs_pending=self.app_update.worker.pending_work,
                                 selected_project=self.window.selected_project, for_update=bool(update_version))
