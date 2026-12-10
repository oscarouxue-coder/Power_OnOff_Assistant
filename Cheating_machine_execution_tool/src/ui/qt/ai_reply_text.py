"""Selectable native reply text shared by the Qt transcript and report reader."""
from PySide6.QtGui import QColor, QFont, QTextBlockFormat, QTextCharFormat, QTextCursor, QTextFormat, QTextOption
from PySide6.QtWidgets import QTextEdit

from src.ui.qt.theme import BACKGROUND, TEXT
from src.ui.qt.typography import base_points
from src.utils.ai_chat_markdown import parse_markdown


_HEADING_SIZE = QTextFormat.Property.UserProperty.value + 4


class AiReplyTextEdit(QTextEdit):
    def __init__(self):
        super().__init__()
        self.setReadOnly(True)
        self.setAcceptRichText(False)
        self.setUndoRedoEnabled(False)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)

    def insert_reply(self, cursor, text, body, make_block, *, report=False):
        space = self.fontMetrics().horizontalAdvance(' ')
        for index, line in enumerate(parse_markdown(text, report_sections=report)):
            indent = 0
            style = QTextCharFormat(body)
            if line.kind.startswith('code'):
                indent = 12
                style.setFontFamilies(['Consolas'])
                style.setBackground(QColor(BACKGROUND))
            elif line.marker:
                indent = 8 + min(24, line.indent) * space
            block = make_block(indent)
            if line.kind in ('h1', 'h2'):
                points = 12 if line.kind == 'h1' else 11
                style.setFontWeight(QFont.Weight.Bold)
                style.setFontPointSize(points * base_points() / 9)
                block.setProperty(_HEADING_SIZE, points)
                block.setTopMargin(8 if index else 0)
                block.setBottomMargin(3)
            elif line.kind == 'paragraph':
                block.setBottomMargin(3)
            elif line.kind == 'list':
                block.setBottomMargin(1)
            if report and index == 0:
                cursor.setBlockFormat(block)
                cursor.setBlockCharFormat(style)
            else:
                cursor.insertBlock(block, style)
            cursor.insertText(line.marker, style)
            for value, flags in line.spans:
                span = QTextCharFormat(style)
                if 'md_bold' in flags:
                    span.setFontWeight(QFont.Weight.Bold)
                if 'md_inline_code' in flags:
                    span.setFontFamilies(['Consolas'])
                    span.setBackground(QColor(BACKGROUND))
                cursor.insertText(value, span)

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

    def set_analysis(self, text):
        self.clear()
        body = QTextCharFormat()
        body.setForeground(QColor(TEXT))
        cursor = QTextCursor(self.document())
        cursor.beginEditBlock()
        try:
            self.insert_reply(cursor, text, body, self._report_block, report=True)
        finally:
            cursor.endEditBlock()

    @staticmethod
    def _report_block(indent):
        block = QTextBlockFormat()
        block.setLeftMargin(indent)
        return block
