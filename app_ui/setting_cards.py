"""Consistent Fluent setting cards with fixed-width controls."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QWidget
from qfluentwidgets import SettingCard


class ControlSettingCard(SettingCard):
    def __init__(self, icon, title: str, content: str, control: QWidget, parent=None) -> None:
        super().__init__(icon, title, content, parent)
        control.setFixedWidth(230)
        control.setMinimumHeight(32)
        self.hBoxLayout.addWidget(control, 0, Qt.AlignmentFlag.AlignRight)
        self.hBoxLayout.addSpacing(16)
        self.control = control
