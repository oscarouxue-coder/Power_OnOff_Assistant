"""Selectable native reply text shared by the Qt transcript and report reader."""
import re

from PySide6.QtGui import (QBrush, QColor, QFont, QTextBlockFormat, QTextCharFormat, QTextCursor,
                           QTextFormat, QTextFrameFormat, QTextLength, QTextOption, QTextTableFormat)
from PySide6.QtWidgets import QTextEdit

from src.ui.qt.theme import BACKGROUND, TEXT, V13_PALETTE
from src.ui.qt.typography import base_points
from src.utils.ai_chat_markdown import inline_spans, parse_markdown


_HEADING_SIZE = QTextFormat.Property.UserProperty.value + 4
TABLE_CELL = _HEADING_SIZE + 1
TABLE_START = TABLE_CELL + 1


def _size(block, style, points):
    style.setFontWeight(QFont.Weight.Bold)
    style.setFontPointSize(points * base_points() / 9)
    block.setProperty(_HEADING_SIZE, points)


def _spacing(block, percent=140):
    block.setLineHeight(percent, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)


def _insert_spans(cursor, spans, style):
    for value, flags in spans:
        span = QTextCharFormat(style)
        if 'md_bold' in flags:
            span.setFontWeight(QFont.Weight.Bold)
        if 'md_inline_code' in flags:
            span.setFontFamilies(['Consolas'])
            span.setBackground(QColor(V13_PALETTE.border))
        cursor.insertText(value, span)


def _table(cursor, rows, body, make_block):
    # Keep cell paragraphs outside chat margin reflow. Only the surrounding
    # frame shares the bubble's left and right margins.
    outer = make_block(0)
    fmt = QTextTableFormat()
    fmt.setHeaderRowCount(1)
    fmt.setBorder(1)
    fmt.setBorderBrush(QBrush(QColor(V13_PALETTE.border)))
    fmt.setBorderCollapse(True)
    fmt.setCellSpacing(0)
    fmt.setCellPadding(5)
    fmt.setLeftMargin(outer.leftMargin())
    fmt.setRightMargin(outer.rightMargin())
    cols = len(rows[0])
    fmt.setColumnWidthConstraints([QTextLength(QTextLength.Type.PercentageLength, 100 / cols)] * cols)
    table = cursor.insertTable(len(rows), cols, fmt)
    for row, cells in enumerate(rows):
        for col, spans in enumerate(cells):
            cell = table.cellAt(row, col)
            background = cell.format().toTableCellFormat()
            background.setBackground(QColor(BACKGROUND if not row else V13_PALETTE.surface))
            background.setBottomBorder(1)
            background.setBottomBorderStyle(QTextFrameFormat.BorderStyle.BorderStyle_Solid)
            background.setBottomBorderBrush(QBrush(QColor(V13_PALETTE.border)))
            cell.setFormat(background)
            target = cell.firstCursorPosition()
            block = QTextBlockFormat()
            block.setProperty(TABLE_CELL, True)
            if not row and not col:
                block.setProperty(TABLE_START, True)
            _spacing(block, 120)
            target.setBlockFormat(block)
            style = QTextCharFormat(body)
            if not row:
                style.setFontWeight(QFont.Weight.Bold)
            _insert_spans(target, spans, style)
    cursor.setPosition(table.lastPosition() + 1)
    _spacing(outer, 65)
    outer.setBottomMargin(6)
    cursor.setBlockFormat(outer)
    cursor.setBlockCharFormat(body)


class AiReplyTextEdit(QTextEdit):
    def __init__(self):
        super().__init__()
        self.setReadOnly(True)
        self.setAcceptRichText(False)
        self.setUndoRedoEnabled(False)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)

    def insert_reply(self, cursor, text, body, make_block, *, report=False, lead=False):
        space = self.fontMetrics().horizontalAdvance(' ')
        first = not cursor.position()
        for line in parse_markdown(text, report_sections=report, tables=True):
            if line.kind == 'blank':
                # Preserve paragraph breaks when copying without adding a full row of padding.
                if not first:
                    spacer = make_block(0)
                    _spacing(spacer, 30)
                    cursor.insertBlock(spacer, body)
                continue
            if line.kind == 'table':
                _table(cursor, line.rows, body, make_block)
                first = lead = False
                continue
            indent = 0
            style = QTextCharFormat(body)
            if line.kind.startswith('code'):
                indent = 12
                style.setFontFamilies(['Consolas'])
                style.setBackground(QColor(BACKGROUND))
            elif line.marker:
                indent = 8 + min(24, line.indent) * space
                if line.kind == 'list':
                    indent += self.fontMetrics().horizontalAdvance(line.marker)
            block = make_block(indent)
            _spacing(block)
            if line.kind in ('h1', 'h2'):
                _size(block, style, 13 if line.kind == 'h1' else 11)
                block.setTopMargin(12 if not first else 0)
                block.setBottomMargin(5)
            elif line.kind == 'paragraph':
                block.setBottomMargin(6)
                if lead:
                    value = ''.join(v for v, _ in line.spans)
                    if len(value) <= 80 and not re.search(r'[。！？].+', value) and not value.startswith(('|', '`', '~')):
                        _size(block, style, 11)
            elif line.kind == 'list':
                block.setBottomMargin(2)
                block.setTextIndent(-self.fontMetrics().horizontalAdvance(line.marker))
            elif line.kind == 'quote':
                style.setForeground(QColor(V13_PALETTE.neutral.text))
                block.setBottomMargin(5)
            elif line.kind.startswith('code'):
                _spacing(block, 125)
                if report:
                    block.setBackground(QColor(BACKGROUND))
                block.setTopMargin(5 if 'first' in line.kind else 0)
                block.setBottomMargin(6 if 'last' in line.kind else 0)
            if first:
                cursor.setBlockFormat(block)
                cursor.setBlockCharFormat(style)
            else:
                cursor.insertBlock(block, style)
            first = lead = False
            cursor.insertText(line.marker, style)
            _insert_spans(cursor, line.spans, style)

    def refresh_typography(self):
        cursor = QTextCursor(self.document())
        cursor.beginEditBlock()
        try:
            block = self.document().begin()
            while block.isValid():
                points = block.blockFormat().property(_HEADING_SIZE)
                if points:
                    cursor.setPosition(block.position())
                    cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock, QTextCursor.MoveMode.KeepAnchor)
                    style = QTextCharFormat()
                    style.setFontPointSize(points * base_points() / 9)
                    cursor.mergeCharFormat(style)
                block = block.next()
        finally:
            cursor.endEditBlock()


class ReportAnalysisText(AiReplyTextEdit):
    def __init__(self):
        super().__init__()
        self.document().setDocumentMargin(12)

    def set_analysis(self, text, reading=None):
        self.clear()
        body = QTextCharFormat()
        body.setForeground(QColor(TEXT))
        cursor = QTextCursor(self.document())
        cursor.beginEditBlock()
        try:
            if reading:
                self._overview(cursor, reading, body)
                text = reading.body
            self.insert_reply(cursor, text, body, self._report_block, report=True)
            if reading and reading.records:
                # Tool parameters, prior analyses and device output are literal.
                heading = QTextBlockFormat()
                heading.setTopMargin(14)
                style = QTextCharFormat(body)
                _size(heading, style, 11)
                cursor.insertBlock(heading, style)
                cursor.insertText('排查记录与采样', style)
                block = QTextBlockFormat()
                _spacing(block, 130)
                block.setTopMargin(6)
                cursor.insertBlock(block, body)
                cursor.insertText(reading.records, body)
        finally:
            cursor.endEditBlock()

    def _overview(self, cursor, reading, body):
        style = QTextCharFormat(body)
        block = QTextBlockFormat()
        _size(block, style, 13)
        block.setBottomMargin(8)
        cursor.setBlockFormat(block)
        cursor.insertText(reading.title, style)
        meta = QTextCharFormat(body)
        meta.setForeground(QColor(V13_PALETTE.error.text if reading.status == '失败' else V13_PALETTE.muted))
        cursor.insertText('    诊断任务' + reading.status, meta)
        recovery = reading.recovery
        if recovery and recovery != '无临时修改':
            pending = recovery not in ('已恢复，临时文件已清理', '已恢复/已停止本次采集进程')
            colors = V13_PALETTE.warning if pending else V13_PALETTE.success
            line = QTextBlockFormat()
            _spacing(line, 160)
            line.setBackground(QColor(colors.background))
            line.setBottomMargin(6)
            notice = QTextCharFormat(body)
            notice.setForeground(QColor(colors.text))
            notice.setFontWeight(QFont.Weight.Bold)
            cursor.insertBlock(line, notice)
            cursor.insertText('  ' + ('⚠ ' if pending else '✓ ') + '本地恢复状态　' + recovery, notice)
        elif recovery:
            cursor.insertText('    ' + recovery, meta)
        if reading.confirmed or reading.recovered:
            line = QTextBlockFormat()
            line.setBottomMargin(6)
            cursor.insertBlock(line, body)
            cursor.insertText(('后续业务已恢复　' if reading.recovered else '') +
                              '人工确认根因 · ' + (reading.confirmed or '尚未确认'), body)
        if not reading.summary:
            return
        frame = QTextTableFormat()
        frame.setBorder(0)
        frame.setTopMargin(8)
        frame.setCellSpacing(0)
        frame.setCellPadding(10)
        frame.setWidth(QTextLength(QTextLength.Type.PercentageLength, 100))
        panel = cursor.insertTable(1, 1, frame)
        cell = panel.cellAt(0, 0)
        tint = cell.format()
        tint.setBackground(QColor(V13_PALETTE.hover_background))
        cell.setFormat(tint)
        target = cell.firstCursorPosition()
        for index, (label, value) in enumerate(zip(('AI 判断', '关键依据', '优先检查'), reading.summary)):
            line = QTextBlockFormat()
            _spacing(line, 135)
            label_style = QTextCharFormat(body)
            label_style.setForeground(QColor(V13_PALETTE.selected))
            label_style.setFontWeight(QFont.Weight.Bold)
            value_style = QTextCharFormat(body)
            if not index:
                _size(line, value_style, 11)
                target.setBlockFormat(line)
            else:
                line.setTopMargin(6)
                target.insertBlock(line, body)
            target.insertText(label + '　', label_style)
            _insert_spans(target, inline_spans(value), value_style)
        cursor.setPosition(panel.lastPosition() + 1)
        spacer = QTextBlockFormat()
        _spacing(spacer, 30)
        cursor.setBlockFormat(spacer)

    @staticmethod
    def _report_block(indent):
        block = QTextBlockFormat()
        block.setLeftMargin(indent)
        return block
