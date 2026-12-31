"""DUT target selection and configuration through the original services."""
from src.ui.qt.layout_preferences import layout_store
from PySide6.QtCore import QEvent, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import (QCheckBox, QDialog, QFormLayout, QHBoxLayout, QLineEdit,
    QPlainTextEdit, QScrollArea, QSizePolicy, QSpinBox, QSplitter, QTabBar, QVBoxLayout, QWidget)
from src.models.ai_session_scope import dut_label
from src.models.dut_config_models import DUT_WIFI_BANDS
from src.models.qt_window_placement import (DUT_STATUS_DEFAULT_ROWS, DUT_STATUS_FEATURES, DUT_STATUS_MAX_ROWS,
                                             DUT_STATUS_MIN_ROWS, dut_status_rows)
from src.ui.qt.blocker_review import FeedbackText, focus_widget
from src.ui.qt.showcase_components import ConnectionHeader, ElidedCaption, ModuleHeader, configure_password_field
from src.ui.qt.theme import BACKGROUND, V13_PALETTE, assert_gui_thread, button, card, label


_INCREMENT_REQUIRED = '请在本页「递增位置」下拉框中选择第二台样机的 WiFi 名称。'
_CONFIG_REQUIRED = '请至少填写一项需要下发的配置'
_DUT_TITLES = {'telnet': 'Telnet', 'wan': 'WAN', 'voice': '语音', 'tr069': 'TR069',
               **{feature: band + ' WiFi' for feature, band in DUT_WIFI_BANDS.items()}}
_SELECTED_TARGET_STYLE = f'''
QFrame[card="true"] {{
    background: {V13_PALETTE.selected_background};
    border-color: {V13_PALETTE.brand};
}}
QFrame[card="true"] > QCheckBox {{ color: {V13_PALETTE.selected}; font-weight: 700; }}
'''


def _bind_target_highlight(row, check):
    def update_highlight(checked):
        row.setStyleSheet(_SELECTED_TARGET_STYLE if checked else '')

    update_highlight(check.isChecked())
    check.toggled.connect(update_highlight)


def _radio_detail(radio, info):
    utilization = info.get('utilization')
    usage = f'{utilization}%' if utilization is not None else '未报告'
    power = f"{radio['transmit_power']}%" if radio.get('transmit_power') else '未报告'
    return (
        f"信道 {radio.get('channel') or '未报告'}（实际 {info.get('current_channel') or '未报告'}）"
        f" · 带宽 {radio.get('channel_bandwidth') or '未报告'}（实际 {info.get('current_bandwidth') or '未报告'}）"
        f" · 协议 {radio.get('operating_mode') or '未报告'} · 功率 {power} · 信道利用率 {usage}"
    )


def _wifi_detail(settings):
    info = settings.get('wifi_info') or settings.get('wifi_6g_info') or {}
    enabled = {True: '开启', False: '关闭'}.get(settings.get('enabled'), '未报告')
    kind = next((s.get('kind') for s in info.get('slots', ()) if s['index'] == settings['ssid_index']), '')
    description = ' · '.join(filter(None, (kind, enabled)))
    detail = (
        f"\n{settings['band']} WiFi · SSID {settings['ssid_index']}（{description}） · {settings['ssid']}"
        f" · AP {info.get('ap_status') or '未报告'}"
        f" · {settings.get('security_mode') or '未报告'} / {info.get('encryption') or '未报告'}"
        f" · 最大接入 {settings.get('max_associations') or '未报告'}"
        f"\n{_radio_detail(settings, info)}"
    )
    if settings['band'] != '6G':
        dual = {True: '开启', False: '关闭'}.get(settings.get('dual_band_enabled'), '未报告')
        peer = settings.get('peer_radio')
        detail += f"\n双频合一 {dual} · "
        if peer:
            detail += f"{peer['band']} · {_radio_detail(peer, peer.get('wifi_info') or {})}"
        else:
            detail += '另一频段无对应 SSID 索引'
    return detail


class DutConfigurationDialog(QDialog):
    command_requested = Signal(str, dict)
    status_heights_changed = Signal(dict)
    login_editability_changed = Signal()

    def __init__(self, snapshot, parent=None):
        super().__init__(parent)
        self.token = snapshot['token']
        self.project_id = snapshot['project_id']
        self.busy = False
        self.active = False
        self.can_execute = True
        self.detaching = False
        self._allow_close = False
        self.targets = {}
        self._binding = None
        self._edit_scope = 0
        self._result_job = ''
        self._suppressed = False
        self._blocked_jobs = set()
        self._snapshots = {}
        self._last_snapshot = None
        self._increment_prompt_panel = None
        self._layout_store = layout_store(self)
        self.status_heights = dict(snapshot.get('status_heights', {}))
        self._persist_status_size = False
        self._dragging_status = False
        self._status_layout_timer = QTimer(self)
        self._status_layout_timer.setSingleShot(True)
        self._status_layout_timer.timeout.connect(self._fit_status_height)
        self.setWindowTitle('DUT配置 · ' + snapshot['project_name'])
        self.setStyleSheet('QDialog { background: ' + BACKGROUND + '; }')
        self.resize(1000, 740)
        self.setMinimumSize(530, 430)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.addWidget(ModuleHeader(self, 'devices'))
        tabs = QTabBar()
        tabs.setExpanding(False)
        self.tabs = tabs
        page = QScrollArea()
        page.setWidgetResizable(True)
        page.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.page_scroll = page
        body = QWidget()
        body.setProperty('moduleWorkspace', True)
        page.setWidget(body)
        tabs.addTab('Telnet')
        for feature in DUT_STATUS_FEATURES[1:]:
            index = tabs.addTab(_DUT_TITLES[feature])
            tabs.setTabToolTip(index, '调用原DUT业务服务')
        layout.addWidget(tabs)
        # Only the form and targets scroll away. Keep the handle and status above the actions.
        splitter = QSplitter(Qt.Orientation.Vertical)
        self.status_splitter = splitter
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(12)
        splitter.addWidget(page)
        layout.addWidget(splitter, 1)
        content = QVBoxLayout(body)
        margins = content.contentsMargins()
        splitter.setContentsMargins(margins.left(), 0, margins.right(), 0)
        content.setContentsMargins(0, margins.top(), 0, 0)
        self.profile_toggle = ConnectionHeader()
        content.addWidget(self.profile_toggle)
        self.form_card = card()
        form = QFormLayout(self.form_card)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.username = QLineEdit(snapshot['username'])
        self.password = QLineEdit(snapshot['password'])
        self.saved_parameter_login = snapshot['saved_parameter_login']
        configure_password_field(self.password)
        self.parallel = QSpinBox()
        self.parallel.setRange(1, 8)
        self.parallel.setValue(snapshot.get('parallel_count', 1))
        for title, field in (('UBUS 登录账号', self.username), ('密码', self.password), ('并行数', self.parallel)):
            field.setMaximumWidth(380)
            field.setMinimumWidth(0)
            form.addRow(title, field)
        content.addWidget(self.form_card)
        self.profile_toggle.bind_panel(self.form_card, self._layout_store.dut_connection_expanded())
        self.finished.connect(self._remember_connection_layout)
        from src.ui.qt.dut_wan_panel import DutWanPanel
        self.wan = DutWanPanel()
        content.addWidget(self.wan)
        self.wan.hide()
        from src.ui.qt.dut_wifi_panel import DutWifiPanel
        self.wifi_panels={}
        for feature in DUT_WIFI_BANDS:
            panel=DutWifiPanel(feature)
            self.wifi_panels[feature]=panel
            content.addWidget(panel)
            panel.hide()
            if panel.peer_band:
                panel.dual_changed.connect(lambda checked,name=feature:self._sync_dual(name,checked))
            panel.conflict_changed.connect(self._sync_controls)
            panel.channel_batch_requested.connect(lambda: self.preview('channel_batch'))
            panel.query_index_changed.connect(lambda name=feature:self._invalidate_feature(name))
            panel.input_changed.connect(self._clear_config_prompt)
            panel.increment_position_changed.connect(lambda panel=panel: self._clear_increment_prompt(panel))
        from src.ui.qt.dut_voice_tr069_panel import DutVoiceTr069Panel
        self.voice_tr069_panels = {}
        for feature in ('voice', 'tr069'):
            panel = DutVoiceTr069Panel(feature)
            self.voice_tr069_panels[feature] = panel
            panel.input_changed.connect(self._clear_config_prompt)
            content.addWidget(panel)
            panel.hide()
            if feature == 'voice':
                panel.query_index_changed.connect(lambda: self._invalidate_feature('voice'))
                panel.voice_batch_requested.connect(self._review_voice_assignment)
        tools = QHBoxLayout()
        self.select_all = button('全选', lambda: self.select_targets(True), 'link')
        self.clear_all = button('清除选择', lambda: self.select_targets(False), 'link')
        tools.addWidget(label('目标样机', 'section'))
        tools.addStretch()
        tools.addWidget(self.select_all)
        tools.addWidget(self.clear_all)
        content.addLayout(tools)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.target_area = QWidget()
        self.target_layout = QVBoxLayout(self.target_area)
        self.target_layout.setContentsMargins(4, 4, 4, 4)
        self.target_layout.addStretch()
        self.target_area.setProperty('moduleSurface', True)
        self.scroll.setWidget(self.target_area)
        content.addWidget(self.scroll, 1)
        self.status = QPlainTextEdit()
        self.status.setReadOnly(True)
        self.status.setMaximumBlockCount(300)
        # Keep padding outside the scrolling viewport so the next line doesn't peek through.
        self.status.document().setDocumentMargin(0)
        self.status.setStyleSheet('QPlainTextEdit { padding: 8px; }')
        self.status.setPlaceholderText('尚未查询当前 Telnet 状态')
        self.status.setAccessibleName('当前 DUT 状态')
        self.status.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        splitter.addWidget(self.status)
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 1)
        self._status_handle = splitter.handle(1)
        grip = QWidget(self._status_handle)
        grip.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        grip.setFixedSize(44, 4)
        grip.setStyleSheet(f'background: {V13_PALETTE.disabled}; border-radius: 2px;')
        handle_layout = QHBoxLayout(self._status_handle)
        handle_layout.setContentsMargins(0, 0, 0, 0)
        handle_layout.addWidget(grip, alignment=Qt.AlignmentFlag.AlignCenter)
        self._status_handle.setToolTip('拖动调整本页状态区高度')
        self._status_handle.setAccessibleName('当前状态高度调节条')
        self._status_handle.installEventFilter(self)
        splitter.installEventFilter(self)
        splitter.splitterMoved.connect(self._status_dragged)
        self.feedback = FeedbackText('')
        layout.addWidget(self.feedback)
        actions = QHBoxLayout()
        self.query_button = button('查询当前状态', lambda: self.preview('query'))
        self.enable_button = button('开启 Telnet', lambda: self.preview('enable'), 'primary')
        self.stop_button = button('停止任务', lambda: self.command('stop'), 'danger')
        self.close_button = button('关闭窗口', self.close)
        tabs.currentChanged.connect(self._switch_feature)
        self.username.textChanged.connect(self._invalidate_status)
        self.password.textChanged.connect(self._invalidate_status)
        for field in (self.query_button, self.enable_button, self.stop_button, self.close_button):
            field.setAutoDefault(False)
            actions.addWidget(field)
        layout.addLayout(actions)
        self.apply_snapshot(snapshot)

    def _remember_connection_layout(self):
        self._layout_store.remember_dut_connection_expanded(self.profile_toggle.isChecked())

    def _status_padding(self):
        return 2 * self.status.frameWidth()

    def _status_pixels(self, rows):
        return rows * self.status.fontMetrics().lineSpacing() + self._status_padding()

    def _status_ratio_key(self):
        return f'splitters/v1/projects/{self.project_id}/dut/{self.feature}'

    def refresh_typography(self):
        # Reserve space for the target controls and one complete card on long pages.
        self.scroll.setMinimumHeight(6 * self.scroll.fontMetrics().lineSpacing() + 12)
        self.page_scroll.setMinimumHeight(self.scroll.minimumHeight() + self.select_all.sizeHint().height()
                                          + self.page_scroll.widget().layout().spacing())
        self.status.setMinimumHeight(self._status_pixels(DUT_STATUS_MIN_ROWS))
        self.status.setMaximumHeight(self._status_pixels(DUT_STATUS_MAX_ROWS))
        self._status_layout_timer.start(0)

    def _fit_status_height(self):
        if not self.isVisible() or self._dragging_status:
            return
        height = sum(self.status_splitter.sizes())
        if height <= 0:
            return
        max_pixels = height - self.page_scroll.minimumHeight()
        max_rows = dut_status_rows((max_pixels - self._status_padding()) // self.status.fontMetrics().lineSpacing())
        feature = self.feature
        requested = self.status_heights.get(feature, DUT_STATUS_DEFAULT_ROWS)
        ratios = self._layout_store.ratios(self._status_ratio_key(), 1)
        if ratios and 0 < ratios[0] < 1:
            requested = dut_status_rows(round((height * ratios[0] - self._status_padding()) /
                                              self.status.fontMetrics().lineSpacing()))
        effective = min(requested, max_rows)
        self.status_heights[feature] = effective
        status_pixels = self._status_pixels(effective)
        with QSignalBlocker(self.status_splitter):
            self.status_splitter.setSizes([height - status_pixels, status_pixels])
        if (not ratios and effective != requested) or self._persist_status_size:
            self._persist_status_size = False
            self.status_heights_changed.emit(dict(self.status_heights))

    def _status_dragged(self, _position, _index):
        sizes = self.status_splitter.sizes()
        pixels = sizes[1]
        if sum(sizes) and self._dragging_status:
            self._layout_store.remember_ratios(self._status_ratio_key(), (pixels / sum(sizes),))
        rows = round((pixels - self._status_padding()) / self.status.fontMetrics().lineSpacing())
        self.status_heights[self.feature] = dut_status_rows(rows)

    def eventFilter(self, watched, event):
        if watched is getattr(self, 'status_splitter', None) and event.type() == QEvent.Type.Resize:
            self._status_layout_timer.start(0)
        elif watched is getattr(self, '_status_handle', None):
            kind = event.type()
            if kind == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self._dragging_status = True
            elif self._dragging_status and (kind == QEvent.Type.UngrabMouse or
                    kind == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton):
                self._dragging_status = False
                self._persist_status_size = True
                self._status_layout_timer.start(0)
        return super().eventFilter(watched, event)

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh_typography()

    def select_targets(self, checked):
        for view in self.targets.values():
            view['selected'].setChecked(checked)

    @property
    def feature(self):
        index = self.tabs.currentIndex()
        return DUT_STATUS_FEATURES[index] if index >= 0 else DUT_STATUS_FEATURES[0]

    def focus_review(self, target):
        if target.field == 'channel' and target.channels:
            row = self.targets.get(target.channels[0])
            if row:
                self.scroll.ensureWidgetVisible(row['card'])
                self.feedback.setText('已定位目标，请核对实际勾选范围后再执行', state='info')
                return focus_widget(row['selected'])
            return False
        if target.field in DUT_STATUS_FEATURES:
            self.tabs.setCurrentIndex(DUT_STATUS_FEATURES.index(target.field))
            return focus_widget(self.query_button)
        widget = getattr(self, target.field, None)
        if isinstance(widget, QWidget) and self.form_card.isAncestorOf(widget):
            self.profile_toggle.setChecked(True)
        return focus_widget(widget)

    def _switch_feature(self, index):
        self._clear_config_prompt()
        self._clear_increment_prompt()
        self.wan.setVisible(index == 1)
        for panels in (self.wifi_panels, self.voice_tr069_panels):
            for feature, panel in panels.items():
                panel.setVisible(feature == self.feature)
        feature_name = _DUT_TITLES[self.feature]
        self.enable_button.setText('开启 Telnet' if self.feature == 'telnet' else f'执行 {feature_name} 配置')
        query_names = {'wan': '查询现有 WAN', 'voice': '查询当前语音', 'tr069': '查询当前TR069'}
        self.query_button.setText(query_names.get(self.feature, '查询当前状态'))
        self.status.setPlaceholderText(f'尚未查询当前 {feature_name} 状态')
        self.page_scroll.verticalScrollBar().setValue(0)
        self._status_layout_timer.start(0)
        for view in self.targets.values(): view['result'].setText('待查询 / 执行', state='waiting')
        if self._last_snapshot is not None: self.apply_snapshot(self._last_snapshot)

    def _sync_dual(self,source,checked):
        for feature,panel in self.wifi_panels.items():
            if (feature != source and panel.peer_band and
                    panel.text('ssid_index') == self.wifi_panels[source].text('ssid_index')):
                panel.set_dual(checked)
        self._sync_controls()

    def _invalidate_feature(self,feature):
        self._edit_scope += 1
        snapshot=self._snapshots.get(feature)
        if snapshot and snapshot['job_id']:self._blocked_jobs.add(snapshot['job_id'])
        panels = self.wifi_panels if feature in self.wifi_panels else self.voice_tr069_panels
        if feature in self.wifi_panels:
            panels[feature].invalidate_query(keep_slots=True)
        else:
            panels[feature].invalidate_query()
        self._sync_controls()
        if self.feature==feature:
            self.status.clear()
            for view in self.targets.values():view['result'].setText('待查询 / 执行', state='waiting')

    def _invalidate_status(self, *_):
        self._edit_scope += 1
        self._suppressed = True
        self._blocked_jobs.update(s['job_id'] for s in self._snapshots.values() if s['job_id'])
        self.wan.invalidate_query()
        for panels in (self.wifi_panels, self.voice_tr069_panels):
            for panel in panels.values():
                panel.invalidate_query()
        self.status.clear()
        self._sync_controls()
        for view in self.targets.values():
            view['result'].setText('待查询 / 执行', state='waiting')

    def _clear_increment_prompt(self, panel=None):
        pending = self._increment_prompt_panel
        if pending is None or (panel is not None and panel is not pending):
            return
        pending.set_increment_position_required(False)
        self._increment_prompt_panel = None
        if self.feedback.text() == _INCREMENT_REQUIRED:
            self.feedback.clear()

    def _clear_config_prompt(self):
        if self.feedback.text() == _CONFIG_REQUIRED:
            self.feedback.clear()

    def preview(self, action):
        channel_batch = action == 'channel_batch'
        self._clear_config_prompt()
        self._clear_increment_prompt()
        if self.feature == 'wan': action = 'wan_query' if action == 'query' else 'wan_configure'
        elif self.feature in self.wifi_panels or self.feature in self.voice_tr069_panels:
            action = self.feature + ('_query' if action == 'query' else '_configure')
        arguments = dict(token=self.token, action=action,
            channel_ids=[n for n, view in self.targets.items() if view['selected'].isChecked()],
            username=self.username.text(), password=self.password.text(), parallel_count=self.parallel.value())
        if action == 'wan_configure': arguments.update(settings=self.wan.settings(), query_id=self.wan.query_id)
        elif self.feature in self.wifi_panels:
            panel=self.wifi_panels[self.feature]
            arguments['ssid_index']=panel.text('ssid_index')
            if channel_batch:
                assignments = self._review_channel_assignment(panel, arguments)
                if assignments is not None:
                    panel.set_channel_assignments(assignments)
                return
            elif action.endswith('_configure'):
                if not panel.ready:
                    return
                segment = panel.inputs['ssid_increment_segment']
                if segment.count():
                    if segment.currentIndex() < 0:
                        self._increment_prompt_panel = panel
                        panel.set_increment_position_required(True)
                        self.feedback.show_required(_INCREMENT_REQUIRED)
                        focus_widget(segment)
                        return
                    arguments['ssid_increment_segment'] = segment.currentData()
                arguments.update(settings=panel.settings(),query_id=panel.query_id,
                    increment_ssid=panel.inputs['ssid_increment'].isChecked())
                if panel.channel_assignments:
                    arguments['channel_assignments'] = list(panel.channel_assignments)
        elif self.feature in self.voice_tr069_panels:
            panel = self.voice_tr069_panels[self.feature]
            if self.feature == 'voice':
                arguments['line_index'] = panel.line_index
            if action.endswith('_configure'):
                arguments.update(settings=panel.settings(), query_id=panel.query_id)
                if self.feature == 'voice' and panel.voice_batch is not None:
                    arguments['voice_batch'] = panel.voice_batch
        if (action.endswith('_configure') and self.feature != 'wan'
                and not {'channel_assignments', 'voice_batch'} & arguments.keys()):
            if not arguments['settings'].keys() - {'band', 'ssid_index', 'line_index', 'manual_inform'}:
                self.feedback.show_required(_CONFIG_REQUIRED)
                return
        self.set_busy(True)
        self.command_requested.emit('preview', arguments)

    def _review_voice_assignment(self):
        if self.feature != 'voice' or self.busy or self.active or self.detaching or not self.can_execute:
            return
        panel = self.voice_tr069_panels['voice']
        selected = [number for number, view in self.targets.items() if view['selected'].isChecked()]
        if not selected:
            self.feedback.show_required('请在 DUT 目标列表勾选样机')
            return
        if panel.line_index not in tuple(str(number) for number in range(1, 9)):
            self.feedback.show_required('语音线路索引必须为 1–8')
            focus_widget(panel.inputs['line_index'])
            return
        targets = [row for row in self._last_snapshot['targets'] if row['number'] in selected]
        if len(targets) != len(selected):
            self.feedback.show_required('DUT 目标已变化，请重新选择')
            return
        identity = self._edit_scope, panel.query_id, panel.settings()
        from src.ui.qt.dut_voice_batch_dialog import DutVoiceBatchDialog
        dialog = DutVoiceBatchDialog(targets, panel.line_index, identity[2], panel.voice_batch, self)
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            if (self.feature != 'voice' or self.busy or self.active or self.detaching or not self.can_execute
                    or identity != (self._edit_scope, panel.query_id, panel.settings())):
                self.feedback.show_required('DUT 目标或语音配置已变化，请重新核对')
                return
            panel.set_voice_batch(dialog.batch)
        finally:
            dialog.deleteLater()

    def _review_channel_assignment(self, panel, arguments):
        if self.busy or self.active or self.detaching or not self.can_execute:
            return None
        ids = arguments['channel_ids']
        if not ids:
            self.feedback.show_required('请在 DUT 目标列表勾选样机')
            return None
        snapshot = self._last_snapshot
        targets = [target for target in snapshot['targets'] if target['number'] in ids]
        if len(targets) != len(ids):
            self.feedback.show_required('DUT 目标已变化，请重新选择')
            return None
        feature, scope, query_id = self.feature, self._edit_scope, panel.query_id
        query = snapshot.get('wifi_queries', {}).get(feature, {})
        options = query.get('target_channels', {}) if query_id and query.get('query_id') == query_id else {}
        from src.ui.qt.dut_wifi_panel import DutWifiChannelDialog
        settings = panel.settings()
        peer_band = panel.peer_band if settings.get('dual_band_enabled') else ''
        dialog = DutWifiChannelDialog(panel.band, peer_band, arguments['ssid_index'], targets, options,
                                      settings, panel.channel_assignments, self)
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return None
            selected = [n for n, view in self.targets.items() if view['selected'].isChecked()]
            if (self.busy or self.active or self.detaching or not self.can_execute or selected != ids
                    or scope != self._edit_scope or feature != self.feature or query_id != panel.query_id
                    or arguments['ssid_index'] != panel.text('ssid_index') or arguments['username'] != self.username.text()
                    or arguments['password'] != self.password.text()):
                self.feedback.show_required('DUT 目标或配置已变化，请重新核对信道')
                return None
            return dialog.assignments()
        finally:
            dialog.deleteLater()

    def command(self, action):
        self.set_busy(True)
        self.command_requested.emit(action, dict(token=self.token))

    def set_busy(self, busy):
        self.busy = busy
        self._sync_controls()

    def _sync_controls(self):
        allowed = not (self.busy or self.active or self.detaching)
        for widget in (self.form_card, self.select_all, self.clear_all, self.query_button, self.enable_button):
            widget.setEnabled(allowed)
        self.target_area.setEnabled(allowed)
        self.wan.setEnabled(allowed)
        for panels in (self.wifi_panels, self.voice_tr069_panels):
            for panel in panels.values():
                panel.setEnabled(allowed)
        self.query_button.setEnabled(allowed and self.can_execute)
        panel = self.wifi_panels.get(self.feature)
        ready = panel is None or panel.ready
        self.enable_button.setEnabled(allowed and self.can_execute and ready)
        self.enable_button.setToolTip('' if ready else panel.feedback.text())
        self.stop_button.setEnabled(self.active and not self.busy and not self.detaching)
        self.close_button.setEnabled(not self.busy and not self.detaching)
        self.login_editability_changed.emit()

    def apply_snapshot(self, snapshot):
        assert_gui_thread()
        if snapshot.get('token', self.token) != self.token:
            return
        if snapshot.get('configuration_changed'):
            self._invalidate_status()
            # A tab change displays the last snapshot again. Consume this event once.
            snapshot = dict(snapshot, configuration_changed=False)
        self._last_snapshot = snapshot
        signature = tuple(tuple(t.items()) for t in snapshot['targets'])
        if signature != self._binding:
            selected = {n for n, v in self.targets.items() if v['selected'].isChecked()}
            old_numbers = set(self.targets)
            first = self._binding is None
            if not first:
                self._invalidate_status()
            for view in self.targets.values():
                self.target_layout.removeWidget(view['card'])
                view['card'].deleteLater()
            self.targets.clear()
            for target in snapshot['targets']:
                row = card()
                row.setMinimumWidth(0)
                box = QHBoxLayout(row)
                box.setContentsMargins(10, 5, 10, 5)
                box.setSpacing(8)
                check = QCheckBox(f"{dut_label(target['number'])} · {target['vlan']}")
                check.setChecked(first or target['number'] not in old_numbers or target['number'] in selected)
                check.setToolTip(target['adapter'])
                check.toggled.connect(self._invalidate_status)
                text_value = f"网卡：{target['adapter']} · {target['source']} → {target['host']}"
                text = ElidedCaption()
                text.setTextFormat(Qt.TextFormat.PlainText)
                text.setProperty('role', 'muted')
                text.setText(text_value)
                text.setToolTip(text_value)
                text.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
                result = FeedbackText('待执行', state='waiting')
                box.addWidget(check)
                box.addWidget(text, 1)
                box.addWidget(result)
                _bind_target_highlight(row, check)
                self.target_layout.insertWidget(self.target_layout.count() - 1, row)
                self.targets[target['number']] = dict(card=row, selected=check, result=result)
            self._binding = signature
        self.active = snapshot['active']
        self.can_execute = snapshot['can_execute']
        snapshot_feature = snapshot.get('feature', 'telnet')
        previous = self._snapshots.get(snapshot_feature, {})
        completed = (snapshot['job_id'] and not self.active and
                     (previous.get('job_id') != snapshot['job_id'] or previous.get('active')))
        self._snapshots[snapshot_feature] = snapshot
        invalidated = snapshot.get('invalidated_wifi_query')
        if invalidated:
            for feature, panel in self.wifi_panels.items():
                if panel.peer_band and panel.last_query_id == invalidated:
                    # A later poll or tab switch must not restore old status or
                    # clear a draft entered after the other tab's write.
                    self._snapshots.pop(feature, None)
                    panel.last_query_id = ''
                    panel.invalidate_from_peer()
        self._blocked_jobs.intersection_update(s['job_id'] for s in self._snapshots.values())
        display = self._snapshots.get(self.feature)
        display_job = display['job_id'] if display else ''
        self._suppressed = display_job in self._blocked_jobs
        if snapshot_feature == 'wan' and snapshot.get('wan_query') and not self._suppressed:
            if snapshot['wan_query']['channel_ids'] == [n for n, v in self.targets.items() if v['selected'].isChecked()]:
                self.wan.set_connections(snapshot['wan_query'])
        elif snapshot_feature == 'wan' and not snapshot.get('wan_query'):
            self.wan.invalidate_query()
        selected = [n for n, view in self.targets.items() if view['selected'].isChecked()]
        # The service drops its cache on admission. Keep the disabled draft until
        # completion so a successful re-query can preserve explicit action choices.
        if not self.active:
            for panels, key in ((self.wifi_panels, 'wifi_queries'), (self.voice_tr069_panels, 'voice_tr069_queries')):
                for feature, panel in panels.items():
                    query = snapshot.get(key, {}).get(feature)
                    receipt = self._snapshots.get(feature, {})
                    if not query or (query['all_succeeded'] and receipt.get('state') != 'succeeded'):
                        if feature == snapshot_feature and completed:
                            panel.invalidate_query()
                        continue
                    if receipt.get('job_id') in self._blocked_jobs:
                        continue
                    matches = (query['ssid_index'] == panel.text('ssid_index') if feature in self.wifi_panels
                               else query['line_index'] == panel.line_index)
                    if query['channel_ids'] == selected and matches:
                        panel.set_query(query)
        states = {'idle': '尚未执行', 'queued': '等待执行', 'running': '执行中', 'stop_requested': '停止中',
            'succeeded': '已完成', 'failed': '失败', 'unknown': '结果未知，需人工核实', 'stopped': '已停止'}
        if self.active or completed or self.feedback.text() not in (_CONFIG_REQUIRED, _INCREMENT_REQUIRED):
            self.feedback.setText(states.get(snapshot['state'], snapshot['state']) +
                (' · 任务 ' + snapshot['job_id'][:8] if snapshot['job_id'] else '') +
                (' · ' + snapshot['error'] if snapshot['error'] else ''), state=snapshot['state'])
        details = []
        for row in (() if self._suppressed or display is None else display['rows']):
            stage = {'queued': '等待执行', 'completed': '已完成', 'stopped': '已停止',
                'network': '网络准备', 'exception': '执行异常', 'preflight': '预检失败',
                'voice_unverified': '已下发，待核实', 'voice_mismatch': '回读不一致',
                'query': '查询失败', 'ubus': 'UBUS', 'probe': '端口验证'}.get(row['stage'], row['stage'])
            text = stage + ' · ' + row['message']
            target = next((t for t in snapshot['targets'] if t['number'] == row['number']), None)
            same = target and (row.get('source'), row.get('host'), row.get('vlan', '').lower()) == (
                target['source'], target['host'], target['vlan'].lower())
            if row['number'] in self.targets and (same or row['stage'] == 'queued'):
                self.targets[row['number']]['result'].setText(text, state=row.get('state', 'info'))
            detail = f"{dut_label(row['number'])} · {text}"
            settings = row.get('settings')
            if row.get('source'):
                # Leave one of the four default receipt lines for the other radio.
                separator = ' · ' if settings and settings.get('band') in ('2.4G', '5G') else '\n'
                detail += f"{separator}任务目标：{row['vlan']} · {row['source']} → {row['host']}"
            if settings and 'access_control_enabled' in settings:
                detail += '\n' + ' · '.join((
                    'AccessCtrl=' + ('启用' if settings['access_control_enabled'] else '关闭'),
                    'Telnet规则=' + ('启用' if settings['rule_present'] and settings['rule_enabled'] else '未启用'),
                    'TCP 23=' + ('可达' if settings['tcp_port_open'] else '不可达'),
                    '源接口=' + ', '.join(settings['source_interfaces'])))
            elif settings and 'band' in settings:
                detail += _wifi_detail(settings)
            elif settings and 'line_index' in settings:
                detail += (f"\n语音线路 {settings['line_index']} · {settings['sip_mode']} · {settings['dtmf_method']}"
                           f" · 编码 {', '.join(settings['codecs'])}")
            elif settings and 'acs_url' in settings:
                supported = settings['supported_fields']
                periodic = '未报告'
                if 'periodic_inform_enabled' in supported and settings.get('periodic_inform_enabled') is not None:
                    periodic = '启用' if settings['periodic_inform_enabled'] else '停用'
                interval = settings['periodic_inform_interval']
                detail += (f"\nACS：{settings['acs_url'] or '未报告'} · 周期 Inform：{periodic}"
                           + (f' · 间隔 {interval} 秒' if interval else ' · 间隔未报告'))
            if account := row.get('voice_account'):
                detail += (f"\n线路 {account['line_index']} · 显示名称 {account['display_name'] or '保留原值'}"
                           f" · 认证账号 {account['auth_username'] or '保留原值'} · {account['password_action']}")
                readback = row.get('voice_readback', {})
                if readback:
                    fields = {'display_name': '显示名称', 'auth_username': '认证账号'}
                    detail += '\n回读 ' + ' · '.join(f'{fields[key]} {value or "未报告"}'
                                                     for key, value in readback.items())
            for connection in row.get('connections', ()):
                detail += (f"\n{connection['name']} · VLAN {connection['vlan_id']} · {connection['mode']} · "
                    f"{connection['service_type']} · {connection['access_type']}")
            details.append(detail)
        text = '\n\n'.join(details)
        if self.status.toPlainText() != text:
            self.status.setPlainText(text)
        self._sync_controls()

    def reject(self):
        if self._allow_close:
            super().reject()
        else:
            self.close()

    def closeEvent(self, event):
        if self._allow_close:
            super().closeEvent(event)
        elif not self.busy and not self.detaching:
            self.detaching = True
            self.set_busy(True)
            self.command_requested.emit('detach', dict(token=self.token, username=self.username.text(),
                password=self.password.text(), parallel_count=self.parallel.value()))
            event.ignore()
        else:
            event.ignore()
