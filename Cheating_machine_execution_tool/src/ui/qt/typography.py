"""Scale Qt typography from the original design sizes for each user preference."""
import re

from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication


FONT_PRESETS = {9: '标准', 10: '较大', 12: '大'}
_FONT_SIZE = re.compile(r'(font-size:\s*)(\d+)px')


def base_points():
    return getattr(QApplication.instance(), 'dutpilot_base_points', 9)


def scaled(value):
    return round(value * base_points() / 9)


def sized_stylesheet(source):
    if base_points() == 9:
        return source
    return _FONT_SIZE.sub(lambda m: f'{m[1]}{scaled(int(m[2]))}px', source)


def set_sized_style(widget, source):
    if getattr(widget, '_design_style', None) == source:
        return
    widget._design_style = source
    widget.setStyleSheet(sized_stylesheet(source))


def set_terminal_font(widget, points):
    widget._terminal_points = points
    font = QFont('Consolas')
    font.setPointSizeF(points * base_points() / 9)
    widget.setFont(font)


def set_row_height(table, height):
    table._design_row_height = height
    table.verticalHeader().setDefaultSectionSize(scaled(height))


def refresh_widgets(app):
    # Only an explicit preference change visits open widgets. Project polling
    # and incoming log lines never trigger a global style or layout pass.
    widgets = app.allWidgets()
    for widget in widgets:
        if hasattr(widget, '_design_style'):
            widget.setStyleSheet(sized_stylesheet(widget._design_style))
        if hasattr(widget, '_terminal_points'):
            set_terminal_font(widget, widget._terminal_points)
        if hasattr(widget, '_design_row_height'):
            set_row_height(widget, widget._design_row_height)
    for widget in widgets:
        refresh = getattr(widget, 'refresh_typography', None)
        if refresh:
            refresh()
