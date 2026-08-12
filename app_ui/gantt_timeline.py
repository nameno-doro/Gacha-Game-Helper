"""Frozen-pane Gantt timeline for Bilibili game update events."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
import re
from typing import Callable

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor, QBrush, QFont, QFontMetrics, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QFrame,
    QGraphicsPathItem,
    QGraphicsScene,
    QGraphicsView,
    QGridLayout,
    QLabel,
    QMenu,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import isDarkTheme


PRIMARY_COLORS = {
    "version": "#e74c3c",
    "maintenance": "#e67e22",
    "activity": "#3498db",
}
TYPE_LABELS = {"version": "版本", "maintenance": "维护", "activity": "活动"}
SUBTYPE_COLORS = {
    "版本更新": "#e74c3c", "维护": "#e67e22", "赛事竞技": "#ff7043",
    "卡池开放": "#9b59b6", "皮肤售卖": "#e91e63", "角色展示": "#ce93d8",
    "游戏内活动": "#3498db", "版本前瞻": "#5c6bc0", "线上活动": "#1abc9c",
    "线下活动": "#2ecc71", "福利签到": "#f39c12", "周边售卖": "#8d6e63",
    "其他": "#90a4ae",
}


class _TimelineView(QGraphicsView):
    def __init__(
        self,
        scene: QGraphicsScene,
        on_click: Callable[[object], None],
        parent=None,
        on_context_menu: Callable[[object, QPoint], None] | None = None,
    ) -> None:
        super().__init__(scene, parent)
        self._on_click = on_click
        self._on_context_menu = on_context_menu

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.RightButton:
            if self._on_context_menu:
                self._on_context_menu(
                    self.itemAt(event.position().toPoint()),
                    event.globalPosition().toPoint(),
                )
            event.accept()
            return
        self._on_click(self.itemAt(event.position().toPoint()))
        super().mousePressEvent(event)


class GanttTimeline(QWidget):
    """Daily Gantt view with frozen date header and game-name column."""

    LABEL_WIDTH = 172
    HEADER_HEIGHT = 52
    LANE_HEIGHT = 30
    GAME_GAP = 6
    DAY_WIDTH = 42
    CARD_RADIUS = 6
    CARD_SHADOW_OFFSET = 2
    CARD_GAP = 3

    def __init__(
        self,
        on_event_selected: Callable[[object], None],
        parent=None,
        on_event_hidden: Callable[[object], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._on_event_selected = on_event_selected
        self._on_event_hidden = on_event_hidden
        self._events: list[object] = []
        self._game_names: dict[str, str] = {}
        self._start = self._default_start()
        self._end = self._default_end()
        self._blocks: dict[object, object] = {}

        self._header_scene = QGraphicsScene(self)
        self._side_scene = QGraphicsScene(self)
        self._main_scene = QGraphicsScene(self)
        self._corner = QLabel("游戏 / 事件", self)
        self._corner.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._corner.setFixedWidth(self.LABEL_WIDTH)
        self._corner.setFixedHeight(self.HEADER_HEIGHT)
        self._header_view = self._new_view(self._header_scene)
        self._side_view = self._new_view(self._side_scene)
        self._side_view.setFixedWidth(self.LABEL_WIDTH)
        self._main_view = _TimelineView(
            self._main_scene,
            self._select_item,
            self,
            self._show_context_menu,
        )
        self._configure_main_view()

        grid = QGridLayout(self)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(0)
        grid.addWidget(self._corner, 0, 0)
        grid.addWidget(self._header_view, 0, 1)
        grid.addWidget(self._side_view, 1, 0)
        grid.addWidget(self._main_view, 1, 1)
        grid.setRowStretch(1, 1)
        grid.setColumnStretch(1, 1)

        self._main_view.horizontalScrollBar().valueChanged.connect(
            self._header_view.horizontalScrollBar().setValue
        )
        self._main_view.verticalScrollBar().valueChanged.connect(
            self._side_view.verticalScrollBar().setValue
        )
        self._apply_theme()
        self.set_events([])

    @staticmethod
    def _default_start() -> datetime:
        return datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=7)

    @staticmethod
    def _default_end() -> datetime:
        return datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=28)

    @classmethod
    def legend_html(cls) -> str:
        items = [
            ("版本", PRIMARY_COLORS["version"]), ("维护", PRIMARY_COLORS["maintenance"]),
            ("活动", PRIMARY_COLORS["activity"]), *SUBTYPE_COLORS.items(),
        ]
        return "&nbsp;&nbsp;".join(
            f'<span style="color:{color}">&#9632;</span> {name}' for name, color in items
        )

    def _new_view(self, scene: QGraphicsScene) -> QGraphicsView:
        view = QGraphicsView(scene, self)
        view.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.TextAntialiasing)
        view.setFrameShape(QFrame.Shape.NoFrame)
        view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        view.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        return view

    def _configure_main_view(self) -> None:
        self._main_view.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.TextAntialiasing)
        self._main_view.setFrameShape(QFrame.Shape.NoFrame)
        self._main_view.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self._main_view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._main_view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

    def _apply_theme(self) -> None:
        dark = isDarkTheme()
        self._colors = {
            "body": "#202126" if dark else "#ffffff",
            "header": "#292b32" if dark else "#f5f7fa",
            "row": "#25272d" if dark else "#fafbfd",
            "text": "#f1f3f5" if dark else "#20242a",
            "muted": "#b6bdc8" if dark else "#68707b",
            "grid": "#3a3d45" if dark else "#e1e6eb",
            "weekend": "#24262c" if dark else "#f7f8fa",
        }
        self.setStyleSheet(f"background:{self._colors['body']};")
        self._corner.setStyleSheet(
            f"background:{self._colors['header']}; color:{self._colors['muted']};"
            f"border-right:1px solid {self._colors['grid']}; border-bottom:1px solid {self._colors['grid']};"
        )
        for view in (self._header_view, self._side_view, self._main_view):
            view.setBackgroundBrush(QColor(self._colors["body"]))

    def refresh_theme(self) -> None:
        """Repaint the custom scene after the application theme changes."""
        self._apply_theme()
        self._render()

    def set_date_range(self, start: datetime, end: datetime) -> None:
        self._start = start.replace(hour=0, minute=0, second=0, microsecond=0)
        self._end = end.replace(hour=0, minute=0, second=0, microsecond=0)
        if self._end < self._start:
            self._start, self._end = self._end, self._start
        self._render()

    def set_events(self, events: list[object], game_names: dict[str, str] | None = None) -> None:
        self._events = list(events)
        self._game_names = game_names or {}
        self._render()

    def _event_range(self, event: object) -> tuple[datetime | None, datetime | None]:
        start = getattr(event, "ai_start", None) or getattr(event, "start_time", None)
        if not start:
            return None, None
        end = getattr(event, "ai_end", None) or getattr(event, "end_time", None)
        if end:
            return start, max(start, end)
        ai_type_aliases = {"版本更新": "version", "维护": "maintenance", "活动": "activity"}
        event_type = ai_type_aliases.get(getattr(event, "ai_type", None), getattr(event, "event_type", "activity"))
        fallback = timedelta(hours=12) if event_type == "maintenance" else timedelta(days=7 if event_type == "activity" else 1)
        return start, start + fallback

    def _event_color(self, event: object) -> str:
        subtype = self.infer_subtype(event)
        if subtype in SUBTYPE_COLORS:
            return SUBTYPE_COLORS[subtype]
        ai_type = getattr(event, "ai_type", None)
        if ai_type in SUBTYPE_COLORS:
            return SUBTYPE_COLORS[ai_type]
        aliases = {"版本更新": "version", "维护": "maintenance", "活动": "activity"}
        return PRIMARY_COLORS.get(aliases.get(ai_type, getattr(event, "event_type", "")), "#90a4ae")

    @staticmethod
    def infer_subtype(event: object) -> str | None:
        """AI 尚未返回结果时，按原项目关键词规则提供稳定的视觉分类。"""
        explicit = getattr(event, "ai_subtype", None)
        if explicit in SUBTYPE_COLORS:
            return explicit
        text = " ".join(
            str(getattr(event, field, "") or "")
            for field in ("title", "raw_text")
        ).lower()
        # 顺序很重要：时装抽取应归到“皮肤售卖”，而不是被“抽取”
        # 误归到卡池；版本尾巴中的“活动”也不能盖过正文子类型。
        rules = (
            ("皮肤售卖", (r"皮肤", r"时装", r"装扮", r"服装", r"外观", r"售卖", r"上架", r"发售", r"购买方式")),
            ("卡池开放", (r"卡池", r"抽取", r"招募", r"唤取", r"寻访", r"召唤", r"构建", r"调度")),
            ("角色展示", (r"角色展示", r"角色介绍", r"立绘", r"共鸣者介绍", r"过场动画", r"剧情动画", r"战斗演示", r"角色PV", r"\bCG\b")),
            ("版本前瞻", (r"前瞻", r"特别节目", r"版本直播", r"版本预告", r"预告PV", r"版本介绍PV", r"\bPV\b")),
            ("赛事竞技", (r"赛事", r"比赛", r"竞技", r"联赛")),
            ("线下活动", (r"线下", r"漫展", r"展会", r"见面会", r"演唱会", r"音乐会", r"现场", r"出行指南")),
            ("周边售卖", (r"周边", r"明信片", r"手办", r"周边店", r"旗舰店", r"模型", r"发货")),
            ("福利签到", (r"签到", r"登录奖励", r"每日奖励", r"每日签到")),
            ("维护", (r"维护", r"停机", r"停服", r"热修复", r"闪断更新")),
            ("线上活动", (r"转发", r"抽奖", r"评论区活动", r"线上活动", r"直播", r"创作征集", r"投稿", r"预约活动")),
            ("游戏内活动", (r"游戏内活动", r"活动", r"副本", r"\bboss\b", r"挑战", r"玩法", r"关卡", r"限时", r"测试")),
            ("其他", (r"壁纸", r"表情包", r"资格查询", r"预下载", r"下载指引")),
        )
        for subtype, patterns in rules:
            if any(re.search(pattern, text, re.IGNORECASE) for pattern in patterns):
                return subtype
        # AI 的“其他”是合法子分类；没有命中具体规则时也保持颜色和筛选
        # 稳定，不再返回灰色未分类。
        return "其他"

    def _render(self) -> None:
        self._apply_theme()
        for scene in (self._header_scene, self._side_scene, self._main_scene):
            scene.clear()
        self._blocks.clear()

        total_days = max((self._end.date() - self._start.date()).days + 1, 1)
        total_width = total_days * self.DAY_WIDTH
        grouped: dict[str, list[tuple[object, datetime, datetime]]] = defaultdict(list)
        for event in self._events:
            start, end = self._event_range(event)
            if not start or not end or end < self._start or start > self._end + timedelta(days=1):
                continue
            grouped[str(getattr(event, "game_id", "未知游戏"))].append((event, start, end))

        rows: list[tuple[str, str, int, int, list[tuple[object, datetime, datetime, int]]]] = []
        y = 0
        for game_id in sorted(grouped, key=lambda key: self._game_names.get(key, key)):
            lanes: list[date | None] = []
            positioned: list[tuple[object, datetime, datetime, int]] = []
            # 固化日历阅读顺序：同一游戏内先显示持续时间较长的事件，
            # 时长相同时按开始时间和标题稳定排序，避免刷新后色块跳动。
            for event, start, end in sorted(
                grouped[game_id],
                key=lambda item: (-self._duration_seconds(item[1], item[2]), item[1], str(getattr(item[0], "title", ""))),
            ):
                start_day = start.date()
                end_day = end.date()
                lane = next((index for index, lane_end in enumerate(lanes) if lane_end is None or start_day > lane_end), None)
                if lane is None:
                    lane = len(lanes)
                    lanes.append(None)
                lanes[lane] = end_day
                positioned.append((event, start, end, lane))
            height = max(1, len(lanes)) * self.LANE_HEIGHT + self.GAME_GAP
            rows.append((game_id, self._game_names.get(game_id, game_id), y, height, positioned))
            y += height
        content_height = max(y, 180)

        self._draw_header(total_days, total_width)
        self._draw_grid(total_days, total_width, content_height)
        if rows:
            for _, game_name, row_y, row_height, positioned in rows:
                self._side_scene.addRect(0, row_y, self.LABEL_WIDTH, row_height, QPen(QColor(self._colors["grid"])), QBrush(QColor(self._colors["row"])))
                label = self._side_scene.addSimpleText(game_name, QFont("Microsoft YaHei UI", 9, QFont.Weight.DemiBold))
                label.setBrush(QBrush(QColor(self._colors["text"])))
                label.setPos(12, row_y + max(5, (row_height - label.boundingRect().height()) / 2))
                for event, start, end, lane in positioned:
                    self._draw_event(event, start, end, row_y + lane * self.LANE_HEIGHT + 3)
        else:
            empty = self._main_scene.addSimpleText("当前筛选条件下没有可显示的事件", QFont("Microsoft YaHei UI", 10))
            empty.setBrush(QBrush(QColor(self._colors["muted"])))
            empty.setPos(18, 18)

        self._draw_today_line(total_width, content_height)
        self._header_scene.setSceneRect(0, 0, total_width, self.HEADER_HEIGHT)
        self._side_scene.setSceneRect(0, 0, self.LABEL_WIDTH, content_height)
        self._main_scene.setSceneRect(0, 0, total_width, content_height)

    def _draw_header(self, total_days: int, total_width: int) -> None:
        self._header_scene.addRect(0, 0, total_width, self.HEADER_HEIGHT, QPen(Qt.PenStyle.NoPen), QBrush(QColor(self._colors["header"])))
        for offset in range(total_days + 1):
            day = self._start + timedelta(days=offset)
            x = offset * self.DAY_WIDTH
            pen = QPen(QColor(self._colors["grid"] if offset == 0 or day.day == 1 else self._colors["weekend"]))
            self._header_scene.addLine(x, 0, x, self.HEADER_HEIGHT, pen)
            if offset == total_days:
                continue
            label = day.strftime("%m/%d") if day.day == 1 or day.weekday() == 0 else str(day.day)
            text = self._header_scene.addSimpleText(label, QFont("Microsoft YaHei UI", 8))
            text.setBrush(QBrush(QColor(self._colors["text"] if day.weekday() < 5 else self._colors["muted"])))
            text.setPos(x + (self.DAY_WIDTH - text.boundingRect().width()) / 2, 23)
            if day.day == 1:
                month = self._header_scene.addSimpleText(day.strftime("%Y年%m月"), QFont("Microsoft YaHei UI", 8, QFont.Weight.DemiBold))
                month.setBrush(QBrush(QColor(self._colors["muted"])))
                month.setPos(x + 4, 4)
        self._header_scene.addLine(0, self.HEADER_HEIGHT - 1, total_width, self.HEADER_HEIGHT - 1, QPen(QColor(self._colors["grid"])))

    def _draw_grid(self, total_days: int, total_width: int, content_height: int) -> None:
        for offset in range(total_days):
            day = self._start + timedelta(days=offset)
            x = offset * self.DAY_WIDTH
            if day.weekday() >= 5:
                self._main_scene.addRect(x, 0, self.DAY_WIDTH, content_height, QPen(Qt.PenStyle.NoPen), QBrush(QColor(self._colors["weekend"])))
            self._main_scene.addLine(x, 0, x, content_height, QPen(QColor(self._colors["grid"])))
        self._main_scene.addLine(total_width, 0, total_width, content_height, QPen(QColor(self._colors["grid"])))

    def _draw_event(self, event: object, start: datetime, end: datetime, y: int) -> None:
        clip_start = max(start.date(), self._start.date())
        clip_end = min(end.date(), self._end.date())
        start_offset = (clip_start - self._start.date()).days
        span = max((clip_end - clip_start).days + 1, 1)
        x = start_offset * self.DAY_WIDTH + self.CARD_GAP
        width = max(span * self.DAY_WIDTH - self.CARD_GAP * 2, 12)
        color = self._event_color(event)
        height = self.LANE_HEIGHT - 6
        group_color = QColor(self._event_group_color(event))

        # QGraphicsRectItem 不支持圆角；使用路径绘制圆角卡片，并在下方
        # 放置一个低透明度偏移轮廓，形成细微投影而不影响滚动性能。
        card_path = QPainterPath()
        card_path.addRoundedRect(x, y, width, height, self.CARD_RADIUS, self.CARD_RADIUS)
        shadow_path = QPainterPath()
        shadow_path.addRoundedRect(
            x, y + self.CARD_SHADOW_OFFSET, width, height,
            self.CARD_RADIUS, self.CARD_RADIUS,
        )
        shadow = QGraphicsPathItem(shadow_path)
        shadow.setPen(QPen(Qt.PenStyle.NoPen))
        shadow.setBrush(QBrush(QColor(0, 0, 0, 48 if not isDarkTheme() else 82)))
        shadow.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        shadow.setZValue(0)
        self._main_scene.addItem(shadow)

        item = QGraphicsPathItem(card_path)
        item.setPen(QPen(group_color, 1.2))
        item.setBrush(QBrush(QColor(color)))
        item.setZValue(1)
        self._main_scene.addItem(item)
        item.setToolTip(self._tooltip_for(event, start, end))
        self._blocks[item] = event
        title = str(getattr(event, "ai_summary", None) or getattr(event, "title", ""))
        metrics = QFontMetrics(QFont("Microsoft YaHei UI", 8))
        label = metrics.elidedText(title, Qt.TextElideMode.ElideRight, max(int(width - 10), 8))
        if label:
            text = self._main_scene.addSimpleText(label, QFont("Microsoft YaHei UI", 8))
            text.setBrush(QBrush(QColor("#ffffff")))
            text.setPos(x + 5, y + 4)
            text.setZValue(2)
            text.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
            # 文本位于色块上方，右键命中文本时也要能找到对应事件。
            self._blocks[text] = event

    @staticmethod
    def _duration_seconds(start: datetime, end: datetime) -> float:
        return max((end - start).total_seconds(), 0.0)

    def _event_group_color(self, event: object) -> str:
        """返回事件所属分组主题色，用于卡片描边。"""
        subtype = self.infer_subtype(event)
        if subtype in SUBTYPE_COLORS:
            return SUBTYPE_COLORS[subtype]
        ai_type = getattr(event, "ai_type", None)
        if ai_type in SUBTYPE_COLORS:
            return SUBTYPE_COLORS[ai_type]
        aliases = {"版本更新": "version", "维护": "maintenance", "活动": "activity"}
        return PRIMARY_COLORS.get(aliases.get(ai_type, getattr(event, "event_type", "")), "#90a4ae")

    def _draw_today_line(self, total_width: int, content_height: int) -> None:
        today = datetime.now().date()
        if not self._start.date() <= today <= self._end.date():
            return
        x = (today - self._start.date()).days * self.DAY_WIDTH
        pen = QPen(QColor("#e74c3c"), 2, Qt.PenStyle.DashLine)
        header_line = self._header_scene.addLine(x, 0, x, self.HEADER_HEIGHT, pen)
        header_line.setZValue(20)
        marker = self._header_scene.addSimpleText("今天", QFont("Microsoft YaHei UI", 8, QFont.Weight.DemiBold))
        marker.setBrush(QBrush(QColor("#e74c3c")))
        marker.setPos(x + 3, 4)
        marker.setZValue(21)
        body_line = self._main_scene.addLine(x, 0, x, content_height, pen)
        body_line.setZValue(20)

    def _tooltip_for(self, event: object, start: datetime, end: datetime) -> str:
        event_type = getattr(event, "event_type", "")
        subtype = getattr(event, "ai_subtype", None)
        label = TYPE_LABELS.get(event_type, event_type)
        if subtype:
            label += f" · {subtype}"
        return f"{getattr(event, 'title', '')}\n{label}\n{start:%Y-%m-%d %H:%M} - {end:%Y-%m-%d %H:%M}"

    def _select_item(self, item: object) -> None:
        event = self._blocks.get(item)
        if event is not None:
            self._on_event_selected(event)

    def _show_context_menu(self, item: object, global_pos: QPoint) -> None:
        """在事件色块上提供软删除入口，其他区域不弹菜单。"""
        event = self._blocks.get(item)
        if event is None or self._on_event_hidden is None:
            return
        menu = QMenu(self)
        action = menu.addAction("从日历隐藏（保留缓存）")
        action.setToolTip("不再显示在甘特图，也不参与信息推送")
        if menu.exec(global_pos) is action:
            self._on_event_hidden(event)
