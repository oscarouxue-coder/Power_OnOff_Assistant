"""Select the port and direction for one explicitly reviewed power operation."""
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QComboBox, QDialog, QFormLayout, QHBoxLayout, QVBoxLayout

from src.models.channel_resource_options import POWER_SERIAL_OPTIONS
from src.services.qt_single_power import POWER_ACTIONS, SinglePowerTarget
from src.ui.qt.showcase_components import ModuleHeader
from src.ui.qt.theme import button, card, label


class SinglePowerDialog(QDialog):
    review_requested = Signal(object)
    inventory_requested = Signal()

    def __init__(self, project, selection, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.project_id = project.project_id
        self.selection = selection
        self.setWindowTitle('单次自动上/下电 · ' + project.name)
        self.resize(470, 225)
        layout = QVBoxLayout(self)
        layout.addWidget(ModuleHeader(self, 'power-cycle'))
        panel = card()
        form = QFormLayout(panel)
        targets = label('、'.join(f'DUT{number:02d}' for number in selection.numbers))
        targets.setWordWrap(True)
        form.addRow('目标通道', targets)
        self.port = label('\n'.join(f'DUT{b.project_channel:02d} → {b.port}/CH{b.physical_channel}'
                                    for b in selection.power_bindings) or '手动重启（未配置电源）')
        self.port.setWordWrap(True)
        form.addRow('程控电源', self.port)
        self.action = QComboBox()
        for action, text in POWER_ACTIONS.items():
            self.action.addItem(text, action)
        form.addRow('操作', self.action)
        layout.addWidget(panel)

        actions = QHBoxLayout()
        actions.addStretch()
        actions.addWidget(button('取消', self.reject))
        self.review_button = button('核对并继续…', self._review, 'primary')
        actions.addWidget(self.review_button)
        layout.addLayout(actions)

    def update_inventory(self, ports):
        pass  # No temporary selection: only the saved mapping is displayed.

    def _review(self):
        self.review_requested.emit(SinglePowerTarget(self.selection.configured_port, self.action.currentData(), self.selection.binding))
        self.accept()
