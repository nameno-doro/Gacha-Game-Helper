"""宏动作表格编辑器对话框。

录制结束或选中已保存宏后弹出，允许在 GUI 内编辑动作列表：
增删行、上下移动、双击编辑延迟(ms)与备注。操作直接修改传入的
list[MacroAction]，取消则保持原列表不变。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from macro_engine.models import MacroAction


# 操作类型中英文映射（仅用于界面展示，模型内部仍存英文）
_ACTION_TYPE_CN: dict[str, str] = {
    "key_down": "按键按下",
    "key_up": "按键抬起",
    "mouse_move": "鼠标移动",
    "mouse_down": "鼠标按下",
    "mouse_up": "鼠标抬起",
    "mouse_scroll": "滚轮滚动",
}

_MOUSE_BUTTON_CN: dict[str, str] = {
    "left": "左键",
    "right": "右键",
    "middle": "中键",
}


# 列定义：(字段名, 表头, 列宽, 对齐方式)
_COLUMNS = (
    ("index", "#", 40, Qt.AlignmentFlag.AlignCenter),
    ("delay", "延迟(ms)", 90, Qt.AlignmentFlag.AlignCenter),
    ("type", "操作类型", 120, Qt.AlignmentFlag.AlignCenter),
    ("params", "参数", 180, Qt.AlignmentFlag.AlignLeft),
    ("note", "备注", 120, Qt.AlignmentFlag.AlignLeft),
    ("delete", "删除", 60, Qt.AlignmentFlag.AlignCenter),
)

# 列索引常量，便于点击/双击判定
_COL_DELAY = 1
_COL_NOTE = 4
_COL_DELETE = 5


class MacroEditorDialog(QDialog):
    """宏动作表格编辑器：增删改移动作行，双击编辑延迟与备注。"""

    def __init__(self, actions: list[MacroAction], title: str = "编辑宏动作", parent=None, coordinate_mode: str = "absolute") -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(720, 480)
        # 持有外部列表引用，编辑直接作用于它
        self._actions = actions
        # 坐标语义：absolute / window_relative / （旧文件 absolute 下 relative=True 为鼠标位移）
        self._coordinate_mode = coordinate_mode
        self._build_ui()
        self.refresh()

    # ---- 界面构建 ----

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        # 工具栏
        toolbar = QHBoxLayout()
        add_btn = QPushButton("+ 添加", self)
        add_btn.clicked.connect(self._add_action)
        del_btn = QPushButton("× 删除选中", self)
        del_btn.clicked.connect(self._delete_selected)
        up_btn = QPushButton("↑ 上移", self)
        up_btn.clicked.connect(self._move_up)
        down_btn = QPushButton("↓ 下移", self)
        down_btn.clicked.connect(self._move_down)
        for btn in (add_btn, del_btn, up_btn, down_btn):
            toolbar.addWidget(btn)
        toolbar.addStretch(1)
        layout.addLayout(toolbar)

        # 表格
        self._table = QTableWidget(self)
        self._table.setColumnCount(len(_COLUMNS))
        self._table.setHorizontalHeaderLabels([c[1] for c in _COLUMNS])
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._table.setAlternatingRowColors(True)
        self._table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self._table.verticalHeader().setVisible(False)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        # 双击编辑延迟/备注；点击删除列删除单行
        self._table.cellDoubleClicked.connect(self._on_double_click)
        self._table.cellClicked.connect(self._on_click)
        layout.addWidget(self._table)

        # 提示
        layout.addWidget(QLabel("双击“延迟(ms)”编辑距上一动作的间隔；双击“备注”编辑备注；点击“删除”列删除单行。", self))

        # 确认/取消按钮
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    # ---- 数据刷新 ----

    def refresh(self) -> None:
        """根据当前动作列表重建表格。

        “延迟(ms)”列展示的是与前一个动作的步间延迟（time_ms - prev_time），
        而非绝对时间戳，让用户直觉地编辑间隔。accept() 时会累积回写为绝对戳。
        """
        self._table.setRowCount(len(self._actions))
        prev_ts = 0.0
        for i, action in enumerate(self._actions):
            step_delay = action.time_ms - prev_ts
            prev_ts = action.time_ms
            delay_item = QTableWidgetItem(f"{step_delay:.1f}")
            delay_item.setData(Qt.ItemDataRole.UserRole, i)
            type_item = QTableWidgetItem(_ACTION_TYPE_CN.get(action.type, action.type))
            params_item = QTableWidgetItem(self._format_params(action))
            note_item = QTableWidgetItem(action.note)
            delete_item = QTableWidgetItem("✕")
            delete_item.setForeground(Qt.GlobalColor.red)
            self._table.setItem(i, 0, QTableWidgetItem(str(i + 1)))
            self._table.setItem(i, _COL_DELAY, delay_item)
            self._table.setItem(i, 2, type_item)
            self._table.setItem(i, 3, params_item)
            self._table.setItem(i, _COL_NOTE, note_item)
            self._table.setItem(i, _COL_DELETE, delete_item)

    def _format_params(self, action: MacroAction) -> str:
        """格式化动作参数用于显示，按钮名用中文方便小白用户。

        坐标语义按 coordinate_mode 区分：
        - window_relative 且 relative：显示客户区坐标 (x, y)
        - absolute 且 relative（旧文件）：显示 dx/dy 位移
        - 非相对：显示绝对坐标 (x, y)
        """
        parts: list[str] = []
        if action.key is not None:
            char = chr(action.key) if 32 <= action.key <= 126 else ""
            parts.append(f"按键=0x{action.key:02X}{f'({char})' if char else ''}")
        if action.button is not None:
            parts.append(f"按钮={_MOUSE_BUTTON_CN.get(action.button, action.button)}")
        if action.x is not None and action.y is not None:
            if action.relative and self._coordinate_mode == "window_relative":
                parts.append(f"({action.x}, {action.y})")
            elif action.relative:
                parts.append(f"dx={action.x}, dy={action.y}")
            else:
                parts.append(f"({action.x}, {action.y})")
        if action.delta is not None:
            parts.append(f"滚动Δ={action.delta}")
        return " ".join(parts)

    # ---- 编辑操作 ----

    def _on_double_click(self, row: int, column: int) -> None:
        """双击延迟或备注列时进入编辑状态。"""
        if column not in (_COL_DELAY, _COL_NOTE):
            return
        if row < 0 or row >= len(self._actions):
            return
        # 打开单元格编辑
        self._table.editItem(self._table.item(row, column))

    def _on_click(self, row: int, column: int) -> None:
        """点击删除列时删除对应行。"""
        if column != _COL_DELETE:
            return
        if 0 <= row < len(self._actions):
            del self._actions[row]
            self.refresh()

    def _delete_selected(self) -> None:
        """删除所有选中行（倒序删除以保持索引有效）。"""
        rows = sorted({idx.row() for idx in self._table.selectedIndexes() if idx.isValid()})
        for row in reversed(rows):
            if 0 <= row < len(self._actions):
                del self._actions[row]
        self.refresh()

    def _add_action(self) -> None:
        """在末尾添加一对默认按键动作（按下+抬起），避免保存时未释放按键校验失败。"""
        base_ts = self._actions[-1].time_ms if self._actions else 0.0
        self._actions.append(MacroAction(type="key_down", time_ms=base_ts + 1000, key=65))
        self._actions.append(MacroAction(type="key_up", time_ms=base_ts + 1100, key=65))
        self.refresh()
        # 选中新增的第一行
        self._table.selectRow(len(self._actions) - 2)

    def _move_up(self) -> None:
        """将选中行上移一格。"""
        rows = sorted({idx.row() for idx in self._table.selectedIndexes() if idx.isValid()})
        if len(rows) != 1:
            return
        idx = rows[0]
        if idx > 0 and idx < len(self._actions):
            self._actions[idx], self._actions[idx - 1] = self._actions[idx - 1], self._actions[idx]
            self.refresh()
            self._table.selectRow(idx - 1)

    def _move_down(self) -> None:
        """将选中行下移一格。"""
        rows = sorted({idx.row() for idx in self._table.selectedIndexes() if idx.isValid()})
        if len(rows) != 1:
            return
        idx = rows[0]
        if 0 <= idx < len(self._actions) - 1:
            self._actions[idx], self._actions[idx + 1] = self._actions[idx + 1], self._actions[idx]
            self.refresh()
            self._table.selectRow(idx + 1)

    # ---- 提交编辑 ----

    def accept(self) -> None:
        """确认前把表格中编辑过的步间延迟累积回写为绝对时间戳，并回写备注。

        延迟列展示的是步间延迟（距上一动作的毫秒数），这里从第一行开始
        逐行累加还原为绝对 time_ms。负值或非法输入保留原步间延迟。
        """
        cumulative = 0.0
        for row in range(self._table.rowCount()):
            if row >= len(self._actions):
                break
            # 延迟列：步间延迟 → 累积为绝对时间戳
            delay_item = self._table.item(row, _COL_DELAY)
            if delay_item is not None:
                try:
                    step = float(delay_item.text())
                    if step < 0:
                        step = 0.0  # 负延迟按 0 处理，保证时间戳单调
                    cumulative += step
                    self._actions[row].time_ms = cumulative
                except ValueError:
                    # 非法输入：沿用原值继续累积
                    cumulative = self._actions[row].time_ms
            else:
                cumulative = self._actions[row].time_ms
            # 备注列
            note_item = self._table.item(row, _COL_NOTE)
            if note_item is not None:
                self._actions[row].note = note_item.text()
        super().accept()


def capture_cursor_pos() -> tuple[int, int]:
    """获取当前鼠标光标位置，用于回放起始坐标捕获。"""
    point = wintypes.POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(point))
    return point.x, point.y
