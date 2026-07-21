from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone


ACTION_TYPES = {"key_down", "key_up", "mouse_move", "mouse_down", "mouse_up", "mouse_scroll"}


@dataclass
class WindowSignature:
    title_pattern: str = ""
    process_name: str = ""
    class_name: str = ""
    executable_path: str = ""


@dataclass
class MacroAction:
    type: str
    time_ms: float
    key: int | None = None
    x: int | None = None
    y: int | None = None
    button: str | None = None
    delta: int | None = None
    relative: bool = False
    note: str = ""


@dataclass
class MacroMeta:
    id: str
    name: str
    game_id: str
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    updated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    target: WindowSignature = field(default_factory=WindowSignature)
    screen_width: int = 0
    screen_height: int = 0
    window_width: int = 0
    window_height: int = 0
    dpi: int = 0
    mode: str = "foreground"
    # 录制时窗口客户区左上角的屏幕坐标，用于窗口相对坐标还原（0 表示未记录）
    window_left: int = 0
    window_top: int = 0
    # 坐标语义：absolute=屏幕绝对像素；window_relative=客户区像素偏移
    # 旧 .macro 文件无此字段时默认 "absolute"，向后兼容
    coordinate_mode: str = "absolute"


@dataclass
class Macro:
    meta: MacroMeta
    actions: list[MacroAction] = field(default_factory=list)

    @property
    def duration_ms(self) -> float:
        return max((action.time_ms for action in self.actions), default=0.0)

    def validate(self) -> list[str]:
        errors: list[str] = []
        if not self.meta.id or not self.meta.game_id or not self.meta.name:
            errors.append("宏必须包含 ID、名称和游戏 ID")
        if self.meta.mode != "foreground":
            errors.append("首版只支持前台宏")
        if not self.actions:
            errors.append("宏没有任何动作")
        previous = -1.0
        pressed: set[int] = set()
        for index, action in enumerate(self.actions):
            if action.type not in ACTION_TYPES:
                errors.append(f"第 {index + 1} 个动作类型无效")
            if action.time_ms < previous or action.time_ms < 0:
                errors.append(f"第 {index + 1} 个动作时间无效")
            previous = action.time_ms
            if action.type == "key_down" and action.key is not None:
                pressed.add(action.key)
            if action.type == "key_up" and action.key is not None:
                pressed.discard(action.key)
        if pressed:
            errors.append("存在未释放的按键")
        return errors
