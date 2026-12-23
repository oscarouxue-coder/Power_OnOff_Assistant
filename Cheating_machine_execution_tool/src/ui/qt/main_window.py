"""Qt workbench shell. It owns views, never devices or test execution."""
from datetime import datetime

from src.ui.qt.typography import set_sized_style
from src.ui.qt.layout_preferences import SplitterLayout, layout_store
from PySide6.QtCore import QEasingCurve, QEvent, QPoint, QPropertyAnimation, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QKeySequence, QPainter, QShortcut, QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (QAbstractItemView, QGridLayout, QHBoxLayout, QLineEdit, QMainWindow, QMenu,
    QSplitter, QStackedWidget, QStyleOptionViewItem, QToolBar, QToolButton, QTreeView, QVBoxLayout, QWidget)
from src.services.workbench_guidance import project_captions
from src.models.workbench_presentation import LogView, matches_project_filter
from src.ui.qt.blocker_review import FeedbackStatusBar
from src.ui.qt.dashboard import Dashboard
from src.ui.qt.log_panel import LogPanel
from src.ui.qt.project_detail import ProjectDetail, TOOL_ITEMS
from src.ui.qt.project_templates_page import ProjectTemplatesPage
from src.ui.qt.showcase_components import project_status_icon, semantic_icon
from src.ui.qt.theme import BRAND, GAP, V13_PALETTE, WORKBENCH_QSS, TreeRowHighlight, assert_gui_thread, button, label


class ProjectNavigationDelegate(TreeRowHighlight):
    monitor_role = Qt.ItemDataRole.UserRole + 2
    attention_role = Qt.ItemDataRole.UserRole + 4
    monitor_paused_role = Qt.ItemDataRole.UserRole + 5

    def paint(self, painter, option, index):
        count = index.data(self.attention_role)
        if count:
            caption = str(count) if count < 100 else '99+'
            width = max(20, option.fontMetrics.horizontalAdvance(caption) + 10)
            reserved = QStyleOptionViewItem(option)
            reserved.rect.adjust(0, 0, -width - 4, 0)
            super().paint(painter, option, index, content=reserved)
            rect = QRectF(option.rect.right() - width - 3, option.rect.center().y() - 9, width, 18)
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor('#FFE0DE'))
            painter.drawRoundedRect(rect, 9, 9)
            painter.setPen(QColor(V13_PALETTE.error.text))
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, caption)
            painter.restore()
        else:
            super().paint(painter, option, index)
        if not index.data(self.monitor_role):
            return
        # Center the badge inside the existing project indentation, before the status icon.
        badge = QRectF((option.rect.left() - 18) / 2, option.rect.y() + (option.rect.height() - 14) / 2, 18, 14)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        paused = index.data(self.monitor_paused_role)
        painter.setBrush(QColor(V13_PALETTE.warning.background if paused else '#A8E9E1'))
        painter.drawRoundedRect(badge, 3, 3)
        font = QFont(option.font)
        font.setBold(True)
        font.setPixelSize(9 if paused else 10)
        painter.setFont(font)
        painter.setPen(QColor(V13_PALETTE.warning.text if paused else V13_PALETTE.navigation))
        painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, 'AI!' if paused else 'AI')
        painter.restore()


class _UpdateBadge(QWidget):
    """Paint in the menu button's existing padding without taking clicks or layout space."""

    def __init__(self, control):
        super().__init__(control)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setFixedSize(8, 8)
        self.hide()
        control.installEventFilter(self)

    def eventFilter(self, control, event):
        if event.type() in (QEvent.Type.Resize, QEvent.Type.Show):
            self.move(control.width() - self.width() - 2, 2)
        return False

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(V13_PALETTE.brand).lighter(170))
        painter.drawEllipse(QRectF(self.rect()))
        painter.end()


class MainWindow(QMainWindow):
    project_context_updated = Signal()

    def __init__(self, projects=(), logs=(), *, demo=True, refreshed=True, parent=None):
        super().__init__(parent)
        self._refreshed = refreshed
        self._compact = False
        self._applying_compact = False
        self._user_sidebar = False
        self._user_log_visibility = False
        self.setWindowTitle('DUTPilot（演示）' if demo else 'DUTPilot')
        self.setMinimumSize(800, 440)
        self.projects = ()
        self._navigation_structure = None
        self._navigation_attributes = {}
        self.selected_project = ''
        self.demo = demo
        self._last_log_height = 180
        self._layout_store = layout_store(self)
        self.setStatusBar(FeedbackStatusBar(self))
        self._last_refresh = ''
        self.refresh_warning = label('', parent=self.statusBar())
        self.refresh_warning.setTextFormat(Qt.TextFormat.PlainText)
        self.refresh_warning.setStyleSheet(f'color: {V13_PALETTE.error.text};')
        self.refresh_icon = label('', parent=self.statusBar())
        self.refresh_icon.setPixmap(semantic_icon('warning', V13_PALETTE.error.text).pixmap(15, 15))
        for widget in (self.refresh_icon, self.refresh_warning):
            self.statusBar().addPermanentWidget(widget)
            widget.hide()
        self.project_status = label('', 'muted')
        self.statusBar().addPermanentWidget(self.project_status)
        header = QWidget(self)
        header.setObjectName('WorkbenchHeader')
        header.setMinimumHeight(48)
        self.setMenuWidget(header)
        row = QHBoxLayout(header)
        row.setContentsMargins(10, 0, 0, 0)
        row.setSpacing(4)
        collapse = QToolButton(header)
        collapse.setText('☰')
        collapse.setToolTip('折叠 / 展开项目导航')
        collapse.setAccessibleName(collapse.toolTip())
        collapse.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        collapse.clicked.connect(self.toggle_sidebar)
        row.addWidget(collapse)
        if refreshed and not self.windowIcon().isNull():
            logo = label('')
            logo.setPixmap(self.windowIcon().pixmap(24, 24))
            row.addWidget(logo)
        brand = label('DUTPilot')
        set_sized_style(brand, 'QLabel { font-size: 19px; font-weight: 700; padding: 0 12px; }')
        row.addWidget(brand)
        row.addWidget(label('综合测试工作台'))
        row.addStretch()
        toolbar = QToolBar('全局工具栏', header)
        toolbar.setObjectName('GlobalHeader')
        toolbar.setMovable(False)
        row.addWidget(toolbar)
        view_menu = QMenu('视图', header)
        toolbar_visibility = toolbar.toggleViewAction()
        toolbar_visibility.setText('显示全局工具栏')
        toolbar_visibility.setShortcut(QKeySequence('Ctrl+Shift+T'))
        toolbar_visibility.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
        self.addAction(toolbar_visibility)
        view_menu.addAction(toolbar_visibility)
        view_shortcut = QShortcut(QKeySequence('Alt+V'), self)
        def open_view_menu():
            view_menu.popup(header.mapToGlobal(header.rect().bottomLeft()))
            view_menu.setActiveAction(toolbar_visibility)
        view_shortcut.activated.connect(open_view_menu)
        header.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        header.customContextMenuRequested.connect(lambda pos: view_menu.popup(header.mapToGlobal(pos)))
        self.mode_label = label('演示模式 · 未连接硬件' if demo else '正在加载工作区')
        self.mode_label.setStyleSheet('QLabel { color: #FDE68A; padding: 0 10px; font-weight: 600; }')
        self._mode_action = toolbar.addWidget(self.mode_label)
        self.resource_group = toolbar.addSeparator()
        self.resource_refresh_action = toolbar.addAction('刷新串口/网卡')
        self.resource_refresh_action.setEnabled(False)
        self.resource_refresh_action.setToolTip('只读刷新本机串口和网卡候选')
        self.device_tools_menu = QMenu('独立工具', toolbar)
        self.device_tool_actions = [self.device_tools_menu.addAction(semantic_icon(icon), title)
                                    for title, icon in TOOL_ITEMS]
        toolbar.addAction(self.device_tools_menu.menuAction())
        self.device_tools_action = self.device_tools_menu.menuAction()
        self.device_tools_action.setEnabled(False)
        self.device_tools_button = toolbar.widgetForAction(self.device_tools_action)
        self.device_tools_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.device_tools_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.devices_action = toolbar.addAction('设备管理')
        self.devices_action.setEnabled(False)
        toolbar.addSeparator()
        self.ai_chat_action = toolbar.addAction('Ai助手')
        self.ai_chat_action.setEnabled(False)
        toolbar.addSeparator()
        settings = QMenu('全局设置', toolbar)
        self.settings_action = settings.menuAction()
        self.settings_action.setEnabled(False)
        toolbar.addAction(self.settings_action)
        self.settings_button = toolbar.widgetForAction(self.settings_action)
        self.settings_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.settings_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        if refreshed:
            set_sized_style(header, WORKBENCH_QSS)
            toolbar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            toolbar.setIconSize(QSize(16, 16))
            collapse.setIcon(semantic_icon('navigation', '#DDECEF', on_dark=True))
            for action, symbol in ((self.resource_refresh_action, 'refresh'),
                                   (self.ai_chat_action, 'chat'),
                                    (self.device_tools_action, 'toolbox'),
                                   (self.devices_action, 'devices')):
                action.setIcon(semantic_icon(symbol, '#DDECEF', on_dark=True))
                control = toolbar.widgetForAction(action)
                control.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
                control.setAccessibleName(action.text())
            more = toolbar.findChild(QToolButton, 'qt_toolbar_ext_button')
            if more is not None:
                more.setIcon(semantic_icon('more', '#DDECEF', on_dark=True))
                more.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
                more.setAccessibleName('更多工具栏操作')
            settings.setIcon(semantic_icon('settings', '#DDECEF', on_dark=True))
            self.settings_button.setIconSize(toolbar.iconSize())
            self.settings_button.setAccessibleName('全局设置')
        root = QWidget()
        root.setObjectName('WorkbenchRoot')
        if refreshed:
            root.setStyleSheet(f'QWidget#WorkbenchRoot {{ background: {V13_PALETTE.background}; }}')
        self.setCentralWidget(root)
        root_layout = QVBoxLayout(root)
        root_layout.setContentsMargins(0, 0, 0, 0)
        self.horizontal = QSplitter(Qt.Orientation.Horizontal)
        self.horizontal.setChildrenCollapsible(False)
        root_layout.addWidget(self.horizontal)
        self.sidebar = QWidget()
        self.sidebar.setObjectName('Sidebar')
        self.sidebar.setMinimumWidth(150)
        side_layout = QVBoxLayout(self.sidebar)
        side_layout.setContentsMargins(10, 16, 10, 12)
        side_layout.setSpacing(8)
        self.overview_button = button('▦  总览工作台', self.show_all_projects)
        if refreshed:
            self.overview_button.setText('总览工作台')
            self.overview_button.setIcon(semantic_icon('dashboard', '#DDECEF', on_dark=True))
            self.overview_button.setAccessibleName('总览工作台')
        self.overview_button.setCheckable(True)
        self.overview_button.setChecked(True)
        side_layout.addWidget(self.overview_button)
        self.project_management_button = button('项目管理')
        self.project_management_button.setEnabled(False)
        side_layout.addWidget(self.project_management_button)
        self.sidebar_search = QLineEdit()
        self.sidebar_search.setPlaceholderText('筛选项目树…')
        self.sidebar_search.setClearButtonEnabled(True)
        side_layout.addWidget(self.sidebar_search)
        self.navigation = QTreeView()
        self.navigation.setObjectName('ProjectNavigation')
        self.navigation.setHeaderHidden(True)
        self.navigation.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.navigation.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.navigation.setIndentation(12)
        self.navigation.setItemDelegate(ProjectNavigationDelegate(self.navigation, selected='#156761' if refreshed else BRAND,
            hover='#144E58' if refreshed else None, radius=5 if refreshed else 0))
        self.navigation_model = QStandardItemModel(self)
        self.navigation.setModel(self.navigation_model)
        self.navigation.clicked.connect(self._navigation_selected)
        self.navigation.activated.connect(self._navigation_selected)
        side_layout.addWidget(self.navigation, 1)
        self.templates_button = button('测试模板', self.toggle_templates)
        self.templates_button.setCheckable(True)
        self.history_button = button('历史记录')
        self.sidebar_settings_button = button('全局设置')
        self.sidebar_devices_button = button('设备管理')
        self.sidebar_devices_button.setToolTip('查看已有串口、网卡及工作区资源占用快照')
        shortcuts = QGridLayout()
        shortcuts.setSpacing(4)
        for index, control in enumerate((self.templates_button, self.history_button,
                                         self.sidebar_devices_button, self.sidebar_settings_button)):
            control.setEnabled(control is self.templates_button)
            shortcuts.addWidget(control, index // 2, index % 2)
        side_layout.addLayout(shortcuts)
        self._update_badges = (_UpdateBadge(self.settings_button), _UpdateBadge(self.sidebar_settings_button))
        self.horizontal.addWidget(self.sidebar)
        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(16, 14, 16, 10)
        self.vertical = QSplitter(Qt.Orientation.Vertical)
        self.vertical.setChildrenCollapsible(False)
        self.pages = QStackedWidget()
        self.dashboard = Dashboard(refreshed=refreshed)
        self.detail = ProjectDetail(refreshed=refreshed)
        self.project_context_updated.connect(self._sync_channel_snapshots)
        self.templates_page = ProjectTemplatesPage()
        self.pages.addWidget(self.dashboard)
        self.pages.addWidget(self.detail)
        self.pages.addWidget(self.templates_page)
        self.vertical.addWidget(self.pages)
        self.logs = LogPanel(global_project_filter=True)
        if refreshed:
            for surface in (self.sidebar, self.dashboard, self.detail, self.logs):
                set_sized_style(surface, WORKBENCH_QSS)
            self.logs.layout().setContentsMargins(12, 7, 12, 8)
        self.logs.setMinimumHeight(60)
        self.vertical.addWidget(self.logs)
        self.vertical.setStretchFactor(0, 1)
        self.vertical.setStretchFactor(1, 0)
        self.vertical.setSizes((620, 180))
        self.vertical.splitterMoved.connect(self._log_dragged)
        self._layout_timer = QTimer(self)
        self._layout_timer.setSingleShot(True)
        self._layout_timer.timeout.connect(self._fit_log)
        self.dashboard.system_health.layout_changed.connect(lambda: self._layout_timer.start(0))
        self.logs.expanded_changed.connect(self._log_expanded)
        content_layout.addWidget(self.vertical, 1)
        self.horizontal.addWidget(content)
        self._sidebar_width = 220
        self._slide_clip = QWidget(self.horizontal.parentWidget())
        self._slide_clip.setObjectName('SidebarSlide')
        self._slide_clip.hide()
        self._slide = label('', parent=self._slide_clip)
        self._sidebar_animation = QPropertyAnimation(self._slide, b'pos', self)
        self._sidebar_animation.setDuration(180)
        self._sidebar_animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._sidebar_animation.finished.connect(self._finish_slide)
        self.horizontal.setStretchFactor(0, 0)
        self.horizontal.setStretchFactor(1, 1)
        self.horizontal.setSizes((220, 1380))
        SplitterLayout(self.horizontal, 'workbench/sidebar')
        self.dashboard.project_requested.connect(self.select_project)
        self.dashboard.attention_requested.connect(self._locate_attention)
        self.templates_page.project_requested.connect(self.select_project)
        self.detail.back_requested.connect(self.show_dashboard)
        self.detail.metric_detail_opened.connect(self._record_metric_detail_open)
        self.sidebar_search.textChanged.connect(self._filter_navigation)
        self.dashboard.new_button.setEnabled(False)
        self.dashboard.open_button.setEnabled(False)
        self.dashboard.new_button.setToolTip('演示原型不创建或修改真实项目')
        self.dashboard.open_button.setToolTip('在正式工作区打开已有项目' if demo else '打开已有项目')
        self.set_projects(projects)
        self.logs.append_batch(logs)
        self.show_dashboard()

    def set_mode_message(self, text):
        self.mode_label.setText(text)
        self._mode_action.setVisible(bool(text))

    def set_update_badge(self, visible: bool, version: str = ''):
        assert_gui_thread()
        notice = f'发现 DUTPilot 新版本 {version}'.rstrip() if visible else ''
        self.settings_action.setToolTip(notice or self.settings_action.text())
        self.sidebar_settings_button.setToolTip(notice)
        for badge in self._update_badges:
            badge.parentWidget().setAccessibleDescription(notice)
            badge.setVisible(visible)

    def set_refresh_status(self, error):
        if not error:
            self._last_refresh = datetime.now().strftime('%H:%M:%S')
        elif self.refresh_warning.isHidden():
            suffix = f' · 上次更新 {self._last_refresh}' if self._last_refresh else ''
            self.refresh_warning.setText('项目状态未更新' + suffix)
        self.refresh_warning.setToolTip(str(error or ''))
        self.refresh_warning.setVisible(bool(error))
        self.refresh_icon.setVisible(bool(error))

    def follow_admitted_run(self, project_id, run_id):
        if self.selected_project == project_id and self.pages.currentWidget() is self.detail:
            self.detail.follow_admitted_run(project_id, run_id)

    def _record_metric_detail_open(self, project, title, has_records):
        result = '已显示记录' if has_records else '暂无可显示的记录'
        entry = LogView(datetime.now().strftime('%H:%M:%S'), 'INFO', project.project_id, project.name,
                        f'[运行概览] 打开{title}详情 · {result}', project.run_id)
        self.logs.append_batch((entry,))

    def _log_key(self):
        if self.pages.currentWidget() is self.detail:
            return 'logs/v1/detail'
        if self.pages.currentWidget() is self.dashboard:
            return 'logs/v1/overview'
        return ''

    def _log_ratio(self):
        key = self._log_key()
        values = self._layout_store.ratios(key, 1) if key else ()
        return values[0] if values and 0 < values[0] < 1 else None

    def _log_dragged(self, position, index):
        sizes = self.vertical.sizes()
        key = self._log_key()
        if key and self.logs.expanded and sum(sizes):
            self._layout_store.remember_ratios(key, (sizes[1] / sum(sizes),))
        self._layout_timer.start(0)

    def refresh_typography(self):
        self._layout_timer.start(0)

    def _fit_log(self):
        if self._refreshed:
            self._fit_log_visibility()
        current_top, current_log = self.vertical.sizes()
        total = current_top + current_log
        if total <= 0:
            return
        ratio = self._log_ratio()
        if ratio is not None and self.logs.expanded:
            target = round(total * ratio)
            self.vertical.setSizes((total - target, target))
            current_top = self.vertical.sizes()[0]
        automatic_split = ratio is None and self.logs.expanded
        dashboard_visible = self.pages.currentWidget() is self.dashboard
        health = self.dashboard.system_health
        if dashboard_visible and not health.isHidden():
            health.fit_body(total if automatic_split else current_top)
        if not automatic_split:
            return
        ceiling = int(total * .74)
        if dashboard_visible:
            width = max(1, self.dashboard.cards.viewport().width())
            columns = max(1, min(len(self.projects) or 1, 4, width // 310))
            rows = (len(self.projects) + columns - 1) // columns
            preferred = 180 + min(2, max(1, rows)) * 194
            if not health.isHidden():
                self.dashboard.layout().activate()
                views = self.dashboard.views
                non_project_height = self.dashboard.sizeHint().height() - views.sizeHint().height()
                card_height = self.dashboard.cards.gridSize().height()
                preferred = non_project_height + min(2, max(1, rows)) * card_height
                ceiling = total - max(self.logs.minimumHeight(), self.logs.minimumSizeHint().height())
        elif self._refreshed:
            log_height = min(190, max(130, round(total * .19)))
            preferred = total - log_height
            ceiling = total
        else:
            preferred = 510
        top = max(0, min(ceiling, preferred))
        self.vertical.setSizes((top, total - top))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, '_layout_timer'):
            if not self._slide_clip.isHidden():
                self._finish_slide()
            if self._refreshed:
                self._set_compact(event.size().width() < 1000 and event.size().height() < 650)
            self._layout_timer.start(0)

    def _set_compact(self, compact):
        if compact == self._compact:
            return
        self._compact = compact
        if not self._user_sidebar:
            self._set_sidebar_visible(not compact)
        self._fit_log_visibility()

    def _fit_log_visibility(self):
        if self._user_log_visibility:
            return
        project = self.detail.project
        aging = project is not None and project.project_type == 'service_aging'
        detail_compact = self.pages.currentWidget() is self.detail and (self.height() < 850 or aging)
        auto_collapse = self._log_ratio() is None and (self._compact or detail_compact)
        if self.logs.expanded == auto_collapse:
            self._applying_compact = True
            try:
                self.logs.toggle_expanded()
            finally:
                self._applying_compact = False

    def set_projects(self, projects):
        assert_gui_thread()
        projects = tuple(project_captions(tuple({p.project_id: p for p in projects}.values())))
        if projects == self.projects and self.navigation_model.rowCount():
            return
        self.projects = projects
        self.dashboard.set_projects(projects)
        self.logs.set_global_projects(projects)
        if self.pages.currentWidget() is self.templates_page:
            self.templates_page.set_projects(projects)
        self._sync_navigation(projects)
        self.project_status.setText(('演示快照 · ' if self.demo else '') + f'{len(projects)} 个项目 · ' +
                                    ('未连接真实硬件' if self.demo else f'{sum(p.overview_task_count for p in projects)} 个活动任务'))
        if self.selected_project:
            project = next((p for p in projects if p.project_id == self.selected_project), None)
            if project is None:
                self.show_dashboard()
            else:
                self._show_project_context(project)
        else:
            self._sync_channel_snapshots()
        if hasattr(self, '_layout_timer'):
            self._layout_timer.start(0)

    def _sync_channel_snapshots(self):
        self.detail.sync_channel_snapshots(self.projects, self.selected_project)

    @staticmethod
    def _set_navigation_status(item, project):
        description = project.state_text + ' · ' + project.test_type
        if project.attention_count:
            description += f' · 当前异常 {project.attention_count} 项'
        item.setData(project.attention_count, ProjectNavigationDelegate.attention_role)
        if project.display_name:
            description += ' · ' + project.directory
        paused = project.ai_monitor_enabled and bool(project.ai_monitor_pause_reason)
        if paused:
            description += ' · AI 监控已启用，新异常暂停自动诊断：' + project.ai_monitor_pause_reason
        elif project.ai_monitor_enabled:
            description += ' · AI 自动诊断与监控已启用'
        item.setData(project.ai_monitor_enabled, ProjectNavigationDelegate.monitor_role)
        item.setData(paused, ProjectNavigationDelegate.monitor_paused_role)
        item.setToolTip(description)
        item.setAccessibleDescription(description)

    def _sync_navigation(self, projects):
        running, other = [], []
        for project in projects:
            group = running if matches_project_filter(project, 'active') else other
            group.append(project)
        groups = (running, other)
        structure = tuple(tuple(p.project_id for p in group) for group in groups)
        attributes = {p.project_id: (p.caption, p.state, p.state_text, p.test_type,
                                     (p.ai_monitor_enabled, p.ai_monitor_pause_reason), p.dut, p.attention_count)
                      for p in projects}
        if self._navigation_structure == structure:
            if attributes != self._navigation_attributes:
                for group_index, group in enumerate(groups):
                    parent = self.navigation_model.item(group_index)
                    for index, project in enumerate(group):
                        previous = self._navigation_attributes[project.project_id]
                        if previous == attributes[project.project_id]:
                            continue
                        item = parent.child(index)
                        item.setText(project.caption)
                        item.setData(project.dut, Qt.ItemDataRole.UserRole + 3)
                        if previous[1] != project.state:
                            item.setIcon(project_status_icon(project.state))
                        self._set_navigation_status(item, project)
                        if previous[4] != attributes[project.project_id][4]:
                            # Native item invalidation can exclude the indentation.
                            rect = self.navigation.visualRect(item.index())
                            if rect.isValid():
                                rect.setLeft(0)
                                self.navigation.viewport().update(rect)
                self._filter_navigation(self.sidebar_search.text())
                self._navigation_attributes = attributes
            return
        self._navigation_structure = structure
        self._navigation_attributes = attributes
        expanded = [self.navigation.isExpanded(self.navigation_model.index(row, 0))
                    for row in range(self.navigation_model.rowCount())]
        scroll = self.navigation.verticalScrollBar().value()
        self.navigation_model.clear()
        for title, entries, active_group in (('活动项目', running, True), ('其他项目', other, False)):
            group = QStandardItem(f'{title}（{len(entries)}）')
            group.setFlags(Qt.ItemFlag.ItemIsEnabled)
            if active_group:
                group.setData('active', Qt.ItemDataRole.UserRole + 1)
                group.setToolTip('查看有活动任务的项目，包含等待及收尾中的任务')
            self.navigation_model.appendRow(group)
            for project in entries:
                item = QStandardItem(project_status_icon(project.state), project.caption)
                item.setData(project.dut, Qt.ItemDataRole.UserRole + 3)
                item.setData(project.project_id, Qt.ItemDataRole.UserRole)
                self._set_navigation_status(item, project)
                group.appendRow(item)
        for row in range(self.navigation_model.rowCount()):
            group = self.navigation_model.item(row)
            self.navigation.setExpanded(group.index(), expanded[row] if row < len(expanded) else True)
            for child_row in range(group.rowCount()):
                child = group.child(child_row)
                if child.data(Qt.ItemDataRole.UserRole) == self.selected_project:
                    self.navigation.setCurrentIndex(child.index())
        self.navigation.verticalScrollBar().setValue(scroll)
        self._filter_navigation(self.sidebar_search.text())

    def _locate_attention(self, identifier):
        self.select_project(identifier)
        if self.selected_project == identifier:
            self.detail.focus_attention()

    def closeEvent(self, event):
        coordinator = getattr(self, '_close_coordinator', None)
        if coordinator is not None:
            event.ignore()
            coordinator()
        else:
            event.accept()

    def _filter_navigation(self, text):
        for group_row in range(self.navigation_model.rowCount()):
            group = self.navigation_model.item(group_row)
            for row in range(group.rowCount()):
                self.navigation.setRowHidden(row, group.index(), text.casefold() not in (
                    group.child(row).text() + ' ' + (group.child(row).data(Qt.ItemDataRole.UserRole + 3) or '')).casefold())

    def _navigation_selected(self, index):
        identifier = index.data(Qt.ItemDataRole.UserRole)
        if identifier:
            self.select_project(identifier)
        elif index.data(Qt.ItemDataRole.UserRole + 1) == 'active':
            self.show_dashboard()
            self.dashboard.show_active_projects()

    def select_project(self, identifier):
        assert_gui_thread()
        self._finish_slide()
        project = next((project for project in self.projects if project.project_id == identifier), None)
        if project is None:
            return
        if not self._show_project_context(project, entering=self.selected_project != identifier):
            return
        self._layout_timer.start(0)
        for group_row in range(self.navigation_model.rowCount()):
            group = self.navigation_model.item(group_row)
            for row in range(group.rowCount()):
                item = group.child(row)
                if item.data(Qt.ItemDataRole.UserRole) == identifier:
                    self.navigation.setCurrentIndex(item.index())

    def _show_project_context(self, project, *, entering=False):
        self.selected_project = ''
        try:
            self.detail.set_project(project, entering=entering)
            self.logs.set_scope(project.project_id, project.name, project.run_id,
                                tuple(channel.number for channel in project.channels if channel.selected))
            self.pages.setCurrentWidget(self.detail)
        except Exception as error:
            self.show_dashboard()
            self.navigation.setCurrentIndex(self.navigation.rootIndex())
            self.statusBar().showMessage(f'无法显示项目“{project.name}”（{type(error).__name__}），已返回总览', state='error')
            return False
        self.overview_button.setChecked(False)
        self.templates_button.setChecked(False)
        self.selected_project = project.project_id
        self.project_context_updated.emit()
        return True

    def show_dashboard(self):
        assert_gui_thread()
        self.selected_project = ''
        self.navigation.clearSelection()
        self.pages.setCurrentWidget(self.dashboard)
        self.overview_button.setChecked(True)
        self.templates_button.setChecked(False)
        self.logs.set_scope()
        self.project_context_updated.emit()
        self._layout_timer.start(0)

    def show_all_projects(self):
        self.show_dashboard()
        self.dashboard.clear_project_filter()

    def toggle_templates(self):
        if self.pages.currentWidget() is self.templates_page:
            self.show_all_projects()
        else:
            self.show_templates()

    def show_templates(self):
        assert_gui_thread()
        self.selected_project = ''
        self.navigation.clearSelection()
        self.templates_page.set_projects(self.projects)
        self.pages.setCurrentWidget(self.templates_page)
        self.templates_button.setChecked(True)
        self.overview_button.setChecked(False)
        self.logs.set_scope()
        self.project_context_updated.emit()
        self._layout_timer.start(0)

    def toggle_sidebar(self):
        self._user_sidebar = True
        opening = self.sidebar.isHidden()
        self._finish_slide()
        if not self.isVisible() or not self._refreshed:
            self._set_sidebar_visible(opening)
            return
        if opening:
            self._set_sidebar_visible(True)
        # Animate only a transient copy. The splitter and its saved ratio change once.
        rect = self.sidebar.rect()
        self._slide_clip.move(self.sidebar.mapTo(self._slide_clip.parentWidget(), QPoint()))
        self._slide_clip.resize(rect.size())
        self._slide_clip.setStyleSheet(
            f'QWidget#SidebarSlide {{background: {V13_PALETTE.background};}}' if opening else '')
        origin, outside = QPoint(), QPoint(-rect.width(), 0)
        self._slide.resize(rect.size())
        self._slide.setPixmap(self.sidebar.grab())
        if not opening:
            self._set_sidebar_visible(False)
        self._slide.move(outside if opening else origin)
        self._slide_clip.raise_()
        self._slide_clip.show()
        self._sidebar_animation.setStartValue(self._slide.pos())
        self._sidebar_animation.setEndValue(origin if opening else outside)
        self._sidebar_animation.start()

    def _finish_slide(self):
        self._sidebar_animation.stop()
        self._slide_clip.hide()
        self._slide.clear()

    def _set_sidebar_visible(self, visible):
        if not visible and not self.sidebar.isHidden() and self.horizontal.sizes()[0] > 0:
            self._sidebar_width = self.horizontal.sizes()[0]
        self.sidebar.setVisible(visible)
        if visible:
            self.horizontal.setSizes((self._sidebar_width, max(300, self.horizontal.width() -
                                      self.horizontal.handleWidth() - self._sidebar_width)))

    def _log_expanded(self, expanded):
        if not self._applying_compact:
            self._user_log_visibility = True
        sizes = self.vertical.sizes()
        total = sum(sizes)
        if expanded:
            self.logs.setMinimumHeight(100)
            self._layout_timer.start(0)
            self.vertical.setSizes((max(100, total - self._last_log_height), self._last_log_height))
        else:
            self._last_log_height = sizes[1]
            height = max(44, self.logs.minimumSizeHint().height())
            self.logs.setMinimumHeight(height)
            self.vertical.setSizes((max(100, total - height), height))
