"""Consistent Fluent setting cards with fixed-width controls."""
from __future__ import annotations

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import QHBoxLayout, QSizePolicy, QToolButton, QVBoxLayout, QWidget
from qfluentwidgets import CardWidget, SettingCard, SettingCardGroup, SwitchSettingCard


class ControlSettingCard(SettingCard):
    def __init__(self, icon, title: str, content: str, control: QWidget, parent=None) -> None:
        super().__init__(icon, title, content, parent)
        control.setFixedWidth(230)
        control.setMinimumHeight(32)
        self.hBoxLayout.addWidget(control, 0, Qt.AlignmentFlag.AlignRight)
        self.hBoxLayout.addSpacing(16)
        self.control = control


class CollapsiblePanel(QWidget):
    """Reusable collapsed section for settings and credential subgroups."""

    def __init__(self, title: str, content: QWidget, parent=None, *, expanded: bool = False) -> None:
        super().__init__(parent)
        self._expanded = False
        self.setObjectName("CollapsiblePanel")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self.setMinimumHeight(70)
        self.root_layout = QVBoxLayout(self)
        self.root_layout.setContentsMargins(0, 0, 0, 0)
        self.root_layout.setSpacing(4)

        if isinstance(content, SettingCardGroup):
            # The wrapper owns the section title; keep the original Fluent
            # group only as a card layout to avoid duplicate headings.
            content.titleLabel.hide()
            content.vBoxLayout.setSpacing(0)

        self.header_card = CardWidget(self)
        self.header_card.setObjectName("CollapsiblePanelHeader")
        self.header_card.setBorderRadius(8)
        self.header_card.setMinimumHeight(70)
        header_layout = QHBoxLayout(self.header_card)
        header_layout.setContentsMargins(14, 0, 14, 0)
        self.header_button = QToolButton(self.header_card)
        self.header_button.setText(title)
        self.header_button.setCheckable(True)
        self.header_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.header_button.setArrowType(Qt.ArrowType.RightArrow)
        self.header_button.setMinimumHeight(58)
        self.header_button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.header_button.setStyleSheet(
            "QToolButton { text-align: left; border: none; background: transparent; padding: 6px 8px; "
            "font-size: 20px; font-weight: 600; }"
        )
        self.header_button.clicked.connect(self._toggle)
        header_layout.addWidget(self.header_button)
        self.root_layout.addWidget(self.header_card)

        self.content_widget = content
        self.root_layout.addWidget(self.content_widget)
        self.content_widget.hide()
        if expanded:
            self.header_button.setChecked(True)
            self._toggle(True)

    def _toggle(self, checked: bool) -> None:
        self._expanded = bool(checked)
        self.content_widget.setVisible(self._expanded)
        self.header_button.setArrowType(Qt.ArrowType.DownArrow if self._expanded else Qt.ArrowType.RightArrow)
        self.root_layout.activate()
        self.adjustSize()
        self.updateGeometry()
        parent = self.parentWidget()
        if parent is not None and parent.layout() is not None:
            parent.layout().invalidate()
            parent.adjustSize()

    def sizeHint(self) -> QSize:
        hint = self.root_layout.sizeHint()
        return QSize(max(0, hint.width()), max(self.minimumHeight(), hint.height()))


class CollapsibleChannelCard(QWidget):
    """A channel switch row whose credential cards can be expanded on demand."""

    def __init__(
        self,
        switch_card: SwitchSettingCard,
        credential_cards: list[QWidget],
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._expanded = False
        self.setObjectName("CollapsibleChannelCard")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self.setMinimumHeight(switch_card.minimumHeight())
        self.root_layout = QVBoxLayout(self)
        self.root_layout.setContentsMargins(0, 0, 0, 0)
        self.root_layout.setSpacing(6)

        header = QWidget(self)
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(0, 0, 0, 0)
        header_layout.setSpacing(8)
        header.setMinimumHeight(switch_card.minimumHeight())
        header_layout.addWidget(switch_card, 1)
        self.expand_button = QToolButton(header)
        self.expand_button.setText("展开配置")
        self.expand_button.setCheckable(True)
        self.expand_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.expand_button.setArrowType(Qt.ArrowType.RightArrow)
        self.expand_button.clicked.connect(self._toggle)
        header_layout.addWidget(self.expand_button)
        self.root_layout.addWidget(header)

        self.credential_panel = QWidget(self)
        credential_layout = QVBoxLayout(self.credential_panel)
        credential_layout.setContentsMargins(24, 0, 0, 0)
        credential_layout.setSpacing(6)
        for card in credential_cards:
            credential_layout.addWidget(card)
        self.root_layout.addWidget(self.credential_panel)
        self.credential_panel.hide()

    def _toggle(self, checked: bool) -> None:
        self._expanded = bool(checked)
        self.credential_panel.setVisible(self._expanded)
        self.expand_button.setArrowType(Qt.ArrowType.DownArrow if self._expanded else Qt.ArrowType.RightArrow)
        self.expand_button.setText("收起配置" if self._expanded else "展开配置")
        self.root_layout.activate()
        self.adjustSize()
        self.updateGeometry()
        parent = self.parentWidget()
        if parent is not None and parent.layout() is not None:
            parent.layout().invalidate()
            parent.adjustSize()

    def sizeHint(self) -> QSize:
        hint = self.root_layout.sizeHint()
        return QSize(max(0, hint.width()), max(self.minimumHeight(), hint.height()))
