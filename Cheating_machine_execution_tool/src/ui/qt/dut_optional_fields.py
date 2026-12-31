"""Qt controls shared by the DUT pages that support partial writes."""
from PySide6.QtCore import QSignalBlocker, QSize, Qt, Signal
from PySide6.QtWidgets import QCheckBox, QComboBox, QFrame, QLineEdit, QMenu, QSizePolicy

from src.ui.qt.blocker_review import FeedbackText
from src.ui.qt.dut_wan_panel import AdaptiveWanForm
from src.ui.qt.showcase_components import configure_password_field


class OptionalChoice(QComboBox):
    """Index zero is always empty. The literal WiFi option 'None' is a real value."""

    def __init__(self, *, switch=False):
        super().__init__()
        self.switch = switch
        self.addItem('')
        # The standard item delegate can give an empty string a zero-height row.
        self.setItemData(0, QSize(1, self.fontMetrics().height() + 6), Qt.ItemDataRole.SizeHintRole)
        self.setItemData(0, '不下发', Qt.ItemDataRole.ToolTipRole)
        self.setItemData(0, '不下发', Qt.ItemDataRole.AccessibleTextRole)
        if switch:
            self.addItem('开启', True)
            self.addItem('关闭', False)

    def set_options(self, choices, value, *, manual=False, allow_empty=False):
        choices = tuple(dict.fromkeys(item for item in choices if item))
        with QSignalBlocker(self):
            if choices != tuple(self.itemText(i) for i in range(1, self.count())):
                if self.count() > 1:
                    self.model().removeRows(1, self.count() - 1)
                self.addItems(choices)
            if manual:
                if self.currentText() != (value or ''):
                    self.setEditText(value or '')
            else:
                self.setCurrentIndex(self.findText(value) if value in choices else 0)
            self.setEnabled(manual or allow_empty or bool(choices))

    def keyPressEvent(self, event):
        if not self.isEditable() and event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            self.setCurrentIndex(0)
            event.accept()
            return
        super().keyPressEvent(event)


def field_value(widget):
    """Keep explicit False and significant whitespace in names and passwords."""
    if isinstance(widget, OptionalChoice) and widget.switch:
        return widget.currentData()
    text = widget.currentText() if isinstance(widget, QComboBox) else widget.text()
    return text if text.strip() else None


def load_field(widget, value):
    """Programmatic changes must not mirror a switch or invalidate another query."""
    with QSignalBlocker(widget):
        if isinstance(widget, OptionalChoice) and widget.switch:
            widget.setCurrentIndex(1 if value is True else 2 if value is False else 0)
        elif isinstance(widget, QCheckBox):
            widget.setChecked(bool(value))
        else:
            widget.setText(value or '')


class OptionalDutPanel(QFrame):
    query_index_changed = Signal()
    input_changed = Signal()

    def __init__(self, feature, parent=None):
        super().__init__(parent)
        self.feature = feature
        self.setProperty('card', True)
        self.form = AdaptiveWanForm(self)
        self.inputs = {}
        self.query_id = self.last_query_id = ''

    def add_field(self, title, widget, *, password=False):
        widget.setMaximumWidth(380)
        widget.setMinimumWidth(0)
        if isinstance(widget, (QComboBox, QLineEdit)):
            widget.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        if password:
            configure_password_field(widget)
        if isinstance(widget, QComboBox):
            widget.currentIndexChanged.connect(self.input_changed)
        elif isinstance(widget, QLineEdit):
            widget.textChanged.connect(self.input_changed)
        else:
            widget.toggled.connect(self.input_changed)
        widget.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        widget.customContextMenuRequested.connect(self._show_field_menu)
        self.form.addRow('' if isinstance(widget, QCheckBox) else title, widget)
        return widget

    def finish_form(self):
        self.feedback = FeedbackText(role='muted')
        self.form.addRow(self.feedback)
        self.form.finish_initial_layout()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, 'form'):
            self.form.reflow()

    def create_page_menu(self, field=None):
        if isinstance(field, QLineEdit):
            menu = field.createStandardContextMenu()
            menu.addSeparator()
        else:
            menu = QMenu(self)
        menu.addAction('清空本页配置', self.clear_page)
        return menu

    def _show_field_menu(self, point):
        field = self.sender()
        self._show_page_menu(field.mapToGlobal(point), field)

    def contextMenuEvent(self, event):
        self._show_page_menu(event.globalPos())
        event.accept()

    def _show_page_menu(self, point, field=None):
        if self.isEnabled():
            menu = self.create_page_menu(field)
            menu.exec(point)
            menu.deleteLater()
