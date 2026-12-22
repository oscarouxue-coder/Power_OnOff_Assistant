"""Bounded, project/run-associated display buffer; no business log persistence."""
from collections import Counter, deque
from html import escape
import re
from PySide6.QtCore import QPoint, QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import QBoxLayout, QCheckBox, QComboBox, QFrame, QHBoxLayout, QLineEdit, QPlainTextEdit, QSizePolicy, QVBoxLayout, QWidget
from PySide6.QtGui import QColor, QSyntaxHighlighter, QTextCharFormat, QTextCursor
from src.models.ai_session_scope import dut_label
from src.ui.qt.showcase_components import ElidedCaption, ElidedProjectCombo, StatusBadge
from src.ui.qt.typography import set_terminal_font
from src.ui.qt.theme import DANGER, SUCCESS, WARNING, assert_gui_thread, button, label


def _matches_task(entry, identifier):
    # Live views use the job owner, reopened views use its saved batch ID.
    if identifier:
        return identifier in (entry.job_id, entry.run_id, entry.batch_id)
    return not (entry.run_id or entry.batch_id or entry.job_id)


class OutcomeHighlight(QSyntaxHighlighter):
    def __init__(self, document):
        super().__init__(document)
        self.formats = {}
        for level, color in (('SUCCESS', SUCCESS), ('WARN', WARNING), ('ERROR', DANGER)):
            style = QTextCharFormat()
            style.setForeground(QColor(color))
            self.formats[level] = style

    def highlightBlock(self, text):
        match = re.match(r'^(?:\d{4}-\d{2}-\d{2} )?\S+\s+(SUCCESS|WARN|ERROR)\s+\[', text)
        if match:
            self.setFormat(0, len(text), self.formats[match[1]])


class ProjectLogFilter(ElidedProjectCombo):
    opening = Signal()

    def refresh_caption(self):
        self.setToolTip(self.currentData(Qt.ItemDataRole.ToolTipRole) or self.currentText())
        self.updateGeometry()

    def showPopup(self):
        self.opening.emit()
        super().showPopup()


class LogPanel(QFrame):
    expanded_changed = Signal(bool)
    export_requested = Signal(object, str)
    MAX_LINES = 5000
    MAX_CHARS = 1024 * 1024

    def __init__(self, parent=None, *, history=False, raw=False, global_project_filter=False):
        super().__init__(parent)
        self.setProperty('card', True)
        self.entries = deque()
        self._chars = 0
        self._blocks = 0
        self.scope_id = ''
        self.scope_name = ''
        self.run_id = ''
        self.channels = ()
        self._selected = deque()
        self._export_enabled = False
        self.history = history
        self.raw = raw
        self.expanded = True
        self._updating_text = False
        self._unread = 0
        self._folded_errors = 0
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 7, 10, 8)
        layout.setSpacing(5)
        self.toolbar = QWidget(self)
        self.toolbar.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.toolbar_rows = QBoxLayout(QBoxLayout.Direction.LeftToRight, self.toolbar)
        self.toolbar_rows.setContentsMargins(0, 0, 0, 0)
        header = self.filter_row = QHBoxLayout()
        self.toolbar_rows.addLayout(header, 1)
        self.title = label('历史日志' if history else '实时日志（全局）', 'section')
        self.title.setTextFormat(Qt.TextFormat.PlainText)
        self.title.setToolTip('原批次历史记录 · 当前页' if history else '全局实时日志 · 当前显示缓冲')
        self.title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        header.addWidget(self.title)
        self.error_count = StatusBadge('error', self)
        self.error_count.hide()
        header.addWidget(self.error_count)
        self.preview = ElidedCaption(self)
        self.preview.setTextFormat(Qt.TextFormat.PlainText)
        self.preview.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.preview.hide()
        header.addWidget(self.preview, 1)
        header.setStretch(0, 1)
        self.project_filter = None
        self._open_project_names = {}
        if global_project_filter:
            self.project_filter = ProjectLogFilter()
            self.project_filter.setAccessibleName('按项目筛选实时日志')
            self.project_filter.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            self.project_filter.setMinimumContentsLength(6)
            self.project_filter.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
            self.project_filter.setMaximumWidth(300)
            self.project_filter.currentIndexChanged.connect(self.project_filter.refresh_caption)
            self.project_filter.opening.connect(self._refresh_project_choices)
            self._refresh_project_choices()
            self.project_filter.currentIndexChanged.connect(self.render)
            header.addWidget(self.project_filter)
        self.scope = QComboBox()
        self.scope.setToolTip('已关联任务时按当前任务筛选通道，否则按项目筛选通道')
        if history:
            self.scope.setToolTip('筛选当前页中的通道记录')
        self.scope.setAccessibleName('日志范围')
        self.scope.setVisible(False)
        header.addWidget(self.scope)
        self.level = QComboBox(self)
        self.level.addItems(('全部级别', 'INFO', 'WARN', 'ERROR', 'SUCCESS'))
        self.level.setVisible(not raw)
        header.addWidget(self.level)
        self.search = QLineEdit()
        self.search.setPlaceholderText('搜索日志关键字…')
        self.search.setMaximumWidth(240)
        self.search.setClearButtonEnabled(True)
        header.addWidget(self.search)
        header = self.action_row = QHBoxLayout()
        header.addStretch()
        self.toolbar_rows.addLayout(header)
        if not history:
            self.latest_button = button('', self._show_latest, 'link', parent=self)
            self.latest_button.hide()
            header.addWidget(self.latest_button)
        self.auto_scroll = QCheckBox('自动滚动')
        self.auto_scroll.setChecked(True)
        header.addWidget(self.auto_scroll)
        if not history:
            clear = self.clear_button = button('清空显示', self.clear_display)
            clear.setToolTip('清空此窗口的实时显示缓冲，原始日志和结果文件保留')
            header.addWidget(clear)
        self.export_button = button('导出', self.request_export)
        self.export_button.setEnabled(False)
        self.export_button.setToolTip('将当前历史页的筛选日志保存到新的文本文件' if history
                                      else '将当前显示缓冲的筛选日志保存到新的文本文件')
        header.addWidget(self.export_button)
        self.fold_button = button('收起', self.toggle_expanded, parent=self)
        self.fold_button.setVisible(not history)
        header.addWidget(self.fold_button)
        layout.addWidget(self.toolbar)
        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        self.text.setMaximumBlockCount(self.MAX_LINES)
        self.outcome_highlight = OutcomeHighlight(self.text.document())
        set_terminal_font(self.text, 9)
        self.text.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        layout.addWidget(self.text, 1)
        self.level.currentIndexChanged.connect(self.render)
        self.scope.currentIndexChanged.connect(self.render)
        self.search.textChanged.connect(self.render)
        if not history:
            self.text.verticalScrollBar().valueChanged.connect(self._reading_changed)
            self.text.selectionChanged.connect(self._reading_changed)
            self.auto_scroll.toggled.connect(self._auto_scroll_changed)

    def _update_unread(self, count):
        if self.history:
            return
        self._unread = count
        visible = self.expanded and count > 0
        if visible:
            caption = f'新增 {count} 条 · 回到最新'
            self.latest_button.setText(caption)
            self.latest_button.setAccessibleName(caption)
        if self.latest_button.isHidden() == visible:
            self.latest_button.setVisible(visible)
            self.refresh_typography()

    def _reading_changed(self):
        if self._updating_text or not self._unread:
            return
        bar = self.text.verticalScrollBar()
        if bar.value() == bar.maximum() and not self.text.textCursor().hasSelection():
            self._update_unread(0)

    def _auto_scroll_changed(self, enabled):
        if enabled and not self.text.textCursor().hasSelection():
            self._show_latest()

    def _show_latest(self):
        # One jump is independent of the operator's auto-scroll preference.
        cursor = self.text.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        self.text.setTextCursor(cursor)
        bar = self.text.verticalScrollBar()
        bar.setValue(bar.maximum())
        self._update_unread(0)

    def refresh_typography(self):
        # Reserve readable space for the title even though it can elide.
        width = (self.title.sizeHint().width() + self.filter_row.sizeHint().width()
                 + self.action_row.sizeHint().width() + self.toolbar_rows.spacing())
        available = self.width() - self.layout().contentsMargins().left() - self.layout().contentsMargins().right()
        direction = QBoxLayout.Direction.TopToBottom if available < width else QBoxLayout.Direction.LeftToRight
        if not self.expanded:
            direction = QBoxLayout.Direction.LeftToRight
        if self.toolbar_rows.direction() != direction:
            self.toolbar_rows.setDirection(direction)
            self.toolbar_rows.activate()
            self.toolbar.updateGeometry()
        if not self.expanded:
            self.setMinimumHeight(self.minimumSizeHint().height())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.refresh_typography()

    def append_batch(self, entries):
        assert_gui_thread()
        batch = tuple(entries)
        removed_blocks = 0
        for entry in batch:
            self.entries.append(entry)
            self._chars += len(entry.message) + len(entry.project_name) + 80
            self._blocks += self._display_text(entry).count('\n') + 1
            while self._blocks > self.MAX_LINES or self._chars > self.MAX_CHARS:
                old = self.entries.popleft()
                blocks = self._display_text(old).count('\n') + 1
                self._blocks -= blocks
                self._chars -= len(old.message) + len(old.project_name) + 80
                if self._selected and old is self._selected[0]:
                    self._selected.popleft()
                    removed_blocks += blocks
        # Retention only removes a prefix, including any new entries evicted by this batch.
        kept = min(len(batch), len(self.entries))
        added = tuple(self._filtered(batch[-kept:])) if kept else ()
        if removed_blocks or added:
            self._append_visible(removed_blocks, added)

    @staticmethod
    def _display_text(entry):
        text = entry.message if entry.raw else f'{entry.time}   {entry.level:<5}   [{entry.project_name}]  {entry.message}'
        return text.replace('\r\n', '\n').replace('\r', '\n').replace('\u2029', '\n')

    def _append_visible(self, removed_blocks, added):
        scrollbar = self.text.verticalScrollBar()
        position = scrollbar.value()
        selection = self.text.textCursor()
        selecting = not self.history and selection.hasSelection()
        automatic = self.auto_scroll.isChecked()
        follow = automatic and (self.history or (position == scrollbar.maximum() and not selecting))
        # While reading with auto-scroll on, follow the same wrapped line as
        # older blocks expire. With it off, preserve the manual scrollbar value.
        anchor = None
        if removed_blocks and not follow and (automatic or selecting):
            anchor = self.text.cursorForPosition(QPoint(0, 0))
            offset = position - anchor.block().firstLineNumber()
        self._updating_text = True
        try:
            self._edit_document(removed_blocks, added, selection if selecting else None)
            if anchor is not None:
                position = anchor.block().firstLineNumber() + offset
            scrollbar.setValue(scrollbar.maximum() if follow else min(position, scrollbar.maximum()))
        finally:
            self._updating_text = False
        self._selected.extend(added)
        if not self.expanded:
            self._folded_errors += sum(entry.level == 'ERROR' for entry in added)
            self._update_preview()
        if not self.history:
            paused = selecting or scrollbar.value() < scrollbar.maximum()
            self._update_unread(self._unread + len(added) if paused else 0)
        self.export_button.setEnabled(self._export_enabled and bool(self._selected))

    def _edit_document(self, removed_blocks, added, selection):
        document = self.text.document()
        cursor = QTextCursor(document)
        # A selection ending at the last character must not grow on insert.
        protect_end = selection is not None and selection.selectionEnd() == document.characterCount() - 1
        if protect_end:
            start, end = selection.anchor(), selection.position()
        boundary = 0
        if removed_blocks:
            retained = document.findBlockByNumber(removed_blocks)
            boundary = retained.position() if retained.isValid() else document.characterCount() - 1
            cursor.setPosition(boundary, QTextCursor.MoveMode.KeepAnchor)
            cursor.removeSelectedText()
        if added:
            cursor.movePosition(QTextCursor.MoveOperation.End)
            separator = '\n' if self._selected else ''
            cursor.insertText(separator + '\n'.join(map(self._display_text, added)))
            if protect_end:
                selection.setPosition(max(0, start - boundary))
                selection.setPosition(max(0, end - boundary), QTextCursor.MoveMode.KeepAnchor)
                self.text.setTextCursor(selection)

    def set_global_projects(self, projects):
        assert_gui_thread()
        names = {project.project_id: getattr(project, 'caption', project.name) for project in projects}
        if self.project_filter is not None and names != self._open_project_names:
            self._open_project_names = names
            self._refresh_project_choices()

    def _refresh_project_choices(self):
        combo = self.project_filter
        selected = combo.currentData()
        name_role = Qt.ItemDataRole.UserRole + 1
        names = {entry.project_id: entry.project_name for entry in self.entries if entry.project_id}
        names.update(self._open_project_names)
        if selected:
            names.setdefault(selected, combo.currentData(name_role))
        counts = Counter(names.values())
        with QSignalBlocker(combo):
            combo.clear()
            combo.addItem('全部项目', None)
            combo.addItem('仅工作区', '')
            for project_id, name in sorted(names.items(), key=lambda pair: (pair[1], pair[0])):
                caption = f'{name}（{project_id}）' if counts[name] > 1 else name
                combo.addItem(caption, project_id)
                index = combo.count() - 1
                combo.setItemData(index, name, name_role)
                combo.setItemData(index, f'{name}（{project_id}）', Qt.ItemDataRole.ToolTipRole)
            combo.setCurrentIndex(0 if selected is None else combo.findData(selected))
        combo.refresh_caption()
        self._update_preview()

    def set_scope(self, project_id='', name='', run_id='', channels=()):
        assert_gui_thread()
        if (project_id, run_id, channels, name) == (self.scope_id, self.run_id, self.channels, self.scope_name):
            return
        previous = self.scope.currentData() if self.scope_id == project_id else None
        self.scope_id = project_id
        self.scope_name = name
        self.run_id = run_id
        self.channels = channels
        if not self.history:
            self.title.setText('项目日志' if project_id else '实时日志（全局）')
        self.title.setToolTip(name or self.title.text())
        with QSignalBlocker(self.scope):
            self.scope.clear()
            self.scope.addItem('本页全部' if self.history else '项目全部', 'project')
            if run_id and not self.history:
                self.scope.addItem('当前任务', 'run')
            for number in channels:
                self.scope.addItem(dut_label(number), number)
            self.scope.setCurrentIndex(max(0, self.scope.findData(previous)))
        self.scope.setVisible(self.expanded and bool(project_id and (run_id or channels)))
        if self.project_filter is not None:
            self.project_filter.setVisible(self.expanded and not project_id)
        self.render()
        self.refresh_typography()

    def _filtered(self, entries):
        keyword, level = self.search.text().casefold(), self.level.currentText()
        scope = self.scope.currentData()
        task_scope = scope == 'run' or type(scope) is int
        project_id = self.scope_id or None
        if project_id is None and self.project_filter is not None:
            project_id = self.project_filter.currentData()
        return (entry for entry in entries if
                    (project_id is None or entry.project_id == project_id) and
                    (not task_scope or _matches_task(entry, self.run_id)) and
                    (type(scope) is not int or entry.channel == scope) and
                    (level == '全部级别' or entry.level == level) and
                    (not keyword or keyword in (entry.message + entry.project_name).casefold()))

    def render(self):
        assert_gui_thread()
        if not self.history:
            self._folded_errors = 0
            self._update_unread(0)
            scope = self.scope.currentData()
            if self.scope_id:
                title = '通道实时日志' if type(scope) is int else '任务实时日志' if scope == 'run' else '项目实时日志'
                context = self.scope_name
                if type(scope) is int or scope == 'run':
                    context = ' · '.join(filter(None, (context, self.run_id, self.scope.currentText())))
            else:
                pinned = self.project_filter is not None and self.project_filter.currentData() is not None
                title = '筛选实时日志' if pinned else '实时日志（全局）'
                context = self.project_filter.currentText() if pinned else ''
            self.title.setText(title)
            description = ' · '.join(filter(None, (title, context, '当前显示缓冲')))
            self.title.setToolTip(description)
            self.text.setAccessibleName(description)
        selected = deque(self._filtered(self.entries))
        if selected == self._selected:
            self._update_preview()
            return
        self._selected = selected
        self._update_preview()
        self.export_button.setEnabled(self._export_enabled and bool(selected))
        scroll = self.text.verticalScrollBar()
        position = scroll.value()
        self.text.setPlainText('\n'.join(map(self._display_text, selected)))
        scroll.setValue(scroll.maximum() if self.auto_scroll.isChecked() else min(position, scroll.maximum()))

    def set_export_enabled(self, enabled):
        self._export_enabled = enabled
        self.export_button.setEnabled(enabled and bool(self._selected))

    def request_export(self):
        if self._export_enabled and self._selected:
            scope = self.scope.currentData()
            description = self.title.text() if self.history else self.title.text() + ' · 当前显示缓冲'
            if self.scope_name:
                description += ' · ' + self.scope_name
            elif self.project_filter is not None and self.project_filter.currentData() is not None:
                description += ' · ' + (self.project_filter.currentData(Qt.ItemDataRole.ToolTipRole)
                                         or self.project_filter.currentText())
            if self.history or scope == 'run' or type(scope) is int:
                if self.run_id:
                    description += ' · 任务 ' + self.run_id
                if type(scope) is int:
                    description += ' · ' + dut_label(scope)
            if not self.raw:
                description += ' · ' + self.level.currentText()
            self.export_requested.emit(tuple(self._selected), description)

    def clear_display(self):
        assert_gui_thread()
        self.entries.clear()
        self._chars = 0
        self._blocks = 0
        if self.project_filter is not None:
            self._refresh_project_choices()
        self.render()

    def _update_preview(self):
        if self.expanded:
            return
        if self._folded_errors:
            self.error_count.set_project_state('failed', f'新增 {self._folded_errors} 条错误')
        self.error_count.setVisible(bool(self._folded_errors))
        filters = []
        if self.scope_id:
            if self.scope.currentIndex() > 0:
                filters.append(self.scope.currentText())
        elif self.project_filter is not None and self.project_filter.currentData() is not None:
            filters.append(self.project_filter.currentText())
        if self.level.currentIndex() > 0:
            filters.append(self.level.currentText())
        if self.search.text():
            filters.append('关键词“' + self.search.text() + '”')
        entry = self._selected[-1] if self._selected else None
        text = '当前筛选范围暂无日志'
        if entry is not None:
            # Bound formatting independently of the retained log and its export.
            text = ' '.join(self._display_text(entry)[:512].split())
        text = ' · '.join((*filters, text))
        self.preview.setText(text)
        self.preview.setAccessibleName(text)
        self.preview.setToolTip('<qt>' + escape(text) + '</qt>')
        color = {'ERROR': DANGER, 'WARN': WARNING, 'SUCCESS': SUCCESS}.get(entry.level) if entry else None
        style = f'color: {color}' if color else ''
        if style != self.preview.styleSheet():
            self.preview.setStyleSheet(style)

    def toggle_expanded(self):
        if self.history:
            return
        self.expanded = not self.expanded
        self._folded_errors = 0
        self.error_count.hide()
        for widget in (self.search, self.auto_scroll, self.clear_button, self.export_button):
            widget.setVisible(self.expanded)
        self.scope.setVisible(self.expanded and bool(self.scope_id and (self.run_id or self.channels)))
        if self.project_filter is not None:
            self.project_filter.setVisible(self.expanded and not self.scope_id)
        self.level.setVisible(self.expanded and not self.raw)
        self.preview.setVisible(not self.expanded)
        self.filter_row.setStretch(0, int(self.expanded))
        self._update_unread(self._unread)
        self.title.setSizePolicy(QSizePolicy.Policy.Ignored if self.expanded else QSizePolicy.Policy.Preferred,
                                 QSizePolicy.Policy.Preferred)
        self._update_preview()
        self.text.setVisible(self.expanded)
        self.fold_button.setText('收起' if self.expanded else '展开')
        self.refresh_typography()
        self.expanded_changed.emit(self.expanded)
