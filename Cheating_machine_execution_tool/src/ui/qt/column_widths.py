"""Windows-user layout settings and interactive Qt table and tree headers."""
import math

from PySide6.QtCore import QEvent, QMetaObject, QObject, QSettings, Qt, QTimer, Slot
from PySide6.QtWidgets import (QApplication, QCheckBox, QHeaderView, QLineEdit, QStyle,
                               QStyledItemDelegate, QStyleOptionButton, QStylePainter)

from src.ui.qt.table_sorting import TableSorting

MAX_WIDTH = 4096


class CenteredCellDelegate(QStyledItemDelegate):
    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        option.displayAlignment = Qt.AlignmentFlag.AlignCenter

    def createEditor(self, parent, option, index):
        editor = super().createEditor(parent, option, index)
        if isinstance(editor, QLineEdit):
            editor.setAlignment(Qt.AlignmentFlag.AlignCenter)
        return editor


class CenteredCellCheckBox(QCheckBox):
    """Keep the native indicator and hit target centered in an unlabeled cell."""

    def _centered_option(self):
        option = QStyleOptionButton()
        self.initStyleOption(option)
        option.rect = QStyle.alignedRect(self.layoutDirection(), Qt.AlignmentFlag.AlignCenter,
                                         self.sizeHint().boundedTo(self.size()), self.rect())
        return option

    def paintEvent(self, event):
        painter = QStylePainter(self)
        painter.drawControl(QStyle.ControlElement.CE_CheckBox, self._centered_option())

    def hitButton(self, position):
        area = self.style().subElementRect(QStyle.SubElement.SE_CheckBoxClickRect, self._centered_option(), self)
        return area.contains(position)


class ColumnWidthPreferences(QObject):
    def __init__(self, app, filename=None):
        super().__init__(app)
        self._settings = QSettings(str(filename), QSettings.Format.IniFormat, self) if filename else None
        self._widths = {}
        self._values = {}
        self._pending = {}
        if self._settings is not None:
            self._sync = QTimer(self, interval=250, singleShot=True)
            self._sync.timeout.connect(self.flush)
            app.aboutToQuit.connect(self.flush)

    def width(self, key):
        if key not in self._widths and self._settings is not None:
            value = self._settings.value(key)
            try:
                value = int(value)
            except (TypeError, ValueError, OverflowError):
                value = 0
            self._widths[key] = value if 0 < value <= MAX_WIDTH else None
        return self._widths.get(key)

    def remember(self, key, width):
        self._widths[key] = width
        if self._settings is not None:
            self._pending[key] = width
            self._sync.start()

    def font_points(self):
        try:
            return int(self._value('appearance/fontPoints'))
        except (ValueError, TypeError, OverflowError):
            return 9

    def remember_font_points(self, points):
        self._store('appearance/fontPoints', points)

    def onu_connection_expanded(self):
        return self._value('onu/connectionPanel') != 'collapsed'

    def remember_onu_connection_expanded(self, expanded):
        self._store('onu/connectionPanel', 'expanded' if expanded else 'collapsed')

    def dut_connection_expanded(self):
        return self._value('dut/connectionPanel') != 'collapsed'

    def remember_dut_connection_expanded(self, expanded):
        self._store('dut/connectionPanel', 'expanded' if expanded else 'collapsed')

    def sort_preference(self, key):
        return self._value(key)

    def remember_sort(self, key, value):
        self._store(key, value)

    def ratios(self, key, count):
        raw = self._value(key)
        if not isinstance(raw, str):
            return ()
        try:
            values = tuple(float(part) for part in raw.split(','))
        except ValueError:
            return ()
        if len(values) != count or not all(math.isfinite(v) and 0 <= v <= MAX_WIDTH for v in values):
            return ()
        return values if any(values) else ()

    def remember_ratios(self, key, values):
        self._store(key, ','.join(str(value) for value in values))

    def _value(self, key):
        if key not in self._values and self._settings is not None:
            self._values[key] = self._settings.value(key)
        return self._values.get(key)

    def _store(self, key, value):
        self._values[key] = value
        if self._settings is not None:
            self._pending[key] = value
            self._sync.start()

    def flush(self):
        if self._pending:
            for key, value in self._pending.items():
                if value is None:
                    self._settings.remove(key)
                else:
                    self._settings.setValue(key, value)
            self._settings.sync()
            if self._settings.status() == QSettings.Status.NoError:
                self._pending.clear()


def install_column_width_preferences(app, filename=None):
    preferences = ColumnWidthPreferences(app, filename)
    app.dutpilot_column_widths = preferences
    return preferences


def column_width_preferences():
    app = QApplication.instance()
    preferences = getattr(app, 'dutpilot_column_widths', None)
    return preferences if preferences is not None else install_column_width_preferences(app)


class ResizableColumns(QObject):
    def __init__(self, view, key, *, sortable=True):
        super().__init__(view)
        self._preferences = column_width_preferences()
        self._view = view
        self._key = key
        self._header = view.horizontalHeader() if hasattr(view, 'horizontalHeader') else view.header()
        self._header.setDefaultAlignment(Qt.AlignmentFlag.AlignCenter)
        view.setItemDelegate(CenteredCellDelegate(view))
        self.sorting = TableSorting(view, self._header, key, self._preferences) if sortable else None
        self._header_viewport = self._header.viewport()
        self._view_viewport = view.viewport()
        self._columns = ()
        self._variant = ''
        self._press = False
        self._fitting = False
        self._fit_queued = False
        self._header.sectionResized.connect(self._section_resized)
        self._header_viewport.installEventFilter(self)
        self._view_viewport.installEventFilter(self)
        view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

    def set_columns(self, columns, *, variant='main', stretch=(), content=(), widths=()):
        columns = tuple(columns)
        if (columns, variant) != (self._columns, self._variant):
            self._press = False
            if self.sorting is not None:
                self.sorting.set_columns(columns, variant)
        self._columns = columns
        self._variant = variant
        self._stretch = tuple(stretch)
        self._content = tuple(content)
        self._widths = tuple(widths)
        self._header.setStretchLastSection(False)
        self._header.setMaximumSectionSize(MAX_WIDTH)
        self._header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self._fit()
        self.refresh_defaults()

    def refresh_defaults(self):
        if not self._fit_queued:
            self._fit_queued = True
            QMetaObject.invokeMethod(self, '_refit', Qt.ConnectionType.QueuedConnection)

    @Slot()
    def _refit(self):
        self._fit_queued = False
        self._fit()

    def eventFilter(self, target, event):
        event_type = event.type()
        if event_type == QEvent.Type.Resize and target is self._view_viewport:
            if target.isVisible() and event.size().width() != event.oldSize().width():
                self._fit()
            self.refresh_defaults()
        elif event_type == QEvent.Type.FontChange:
            self.refresh_defaults()
        elif target is self._header_viewport:
            if event_type in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick):
                if event.button() == Qt.MouseButton.LeftButton:
                    self._press = True
            elif event_type in (QEvent.Type.MouseButtonRelease, QEvent.Type.UngrabMouse, QEvent.Type.Hide):
                if self._press:
                    self._press = False
                    self.refresh_defaults()
        return super().eventFilter(target, event)

    def _storage_key(self, logical, version):
        return f'columns/{version}/{self._key}/{self._variant}/{self._columns[logical]}'

    def _section_resized(self, logical, _previous, size):
        if self._press and not self._fitting and 0 <= logical < len(self._columns) and size > 0:
            viewport = self._view_viewport.width()
            if viewport > 0:
                self._preferences.remember_ratios(self._storage_key(logical, 'v2'), (size / viewport,))

    def _fit(self):
        header = self._header
        if self._press or self._fitting or not self._columns or header.count() != len(self._columns):
            return
        sizes, flexible = {}, []
        for logical in range(header.count()):
            if header.isSectionHidden(logical):
                continue
            ratio = self._preferences.ratios(self._storage_key(logical, 'v2'), 1)
            saved = (round(ratio[0] * self._view_viewport.width()) if ratio
                     else self._preferences.width(self._storage_key(logical, 'v1')))
            if saved is None:
                hint = header.sectionSizeHint(logical)
                if logical in self._content:
                    hint = max(hint, self._view.sizeHintForColumn(logical))
                if logical < len(self._widths):
                    hint = max(hint, self._widths[logical])
                elif logical not in self._content and logical not in self._stretch:
                    hint = max(hint, header.defaultSectionSize())
                if logical in self._stretch:
                    flexible.append(logical)
                saved = hint
            sizes[logical] = min(MAX_WIDTH, max(header.minimumSectionSize(), saved))
        extra = max(0, self._view_viewport.width() - sum(sizes.values()))
        if flexible and extra:
            share, remainder = divmod(extra, len(flexible))
            for position, logical in enumerate(flexible):
                sizes[logical] = min(MAX_WIDTH, sizes[logical] + share + int(position < remainder))
        changed = [(logical, size) for logical, size in sizes.items() if header.sectionSize(logical) != size]
        if changed:
            self._fitting = True
            try:
                for logical, size in changed:
                    header.resizeSection(logical, size)
                # Qt queues its scrollbar update after sectionResized. Apply the
                # final geometry together so a scaled viewport never uses old widths.
                self._view.updateGeometries()
            finally:
                self._fitting = False


def resizable_columns(view, key, columns=(), *, sortable=True, **layout):
    controller = ResizableColumns(view, key, sortable=sortable)
    if columns:
        controller.set_columns(columns, **layout)
    return controller
