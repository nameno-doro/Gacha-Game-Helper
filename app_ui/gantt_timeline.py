"""Frozen-pane Gantt timeline for Bilibili game update events."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Callable

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QBrush, QFont, QFontMetrics, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QFrame,
    QGraphicsPathItem,
    QGraphicsScene,
    QGraphicsView,
    QGridLayout,
    QLabel,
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
    def __init__(self, scene: QGraphicsScene, on_click: Callable[[object], None], parent=None) -> None:
        super().__init__(scene, parent)
        self._on_click = on_click

    def mousePressEvent(self, event) -> None:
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

    def __init__(self, on_event_selected: Callable[[object], None], parent=None) -> None:
        super().__init__(parent)
        self._on_event_selected = on_event_selected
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
        self._main_view = _TimelineView(self._main_scene, self._select_item, self)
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
        event_type = getattr(event, "event_type", "activity")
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
        rules = (
            ("卡池开放", ("卡池", "抽取", "招募", "唤取", "寻访", "召唤")),
            ("皮肤售卖", ("皮肤", "时装", "服装", "外观")),
            ("角色展示", ("角色展示", "角色介绍", "立绘", "共鸣者介绍")),
            ("版本前瞻", ("前瞻", "特别节目", "版本直播", "pv")),
            ("赛事竞技", ("赛事", "比赛", "竞技", "联赛")),
            ("线下活动", ("线下", "漫展", "展会", "见面会")),
            ("周边售卖", ("周边", "明信片", "手办", "周边店")),
            ("福利签到", ("签到", "登录奖励", "每日奖励")),
            ("维护", ("维护", "停机", "停服", "更新维护")),
            ("线上活动", ("转发", "抽奖", "评论区活动", "线上活动")),
            ("游戏内活动", ("活动", "副本", "boss", "挑战", "玩法", "限时")),
        )
        for subtype, keywords in rules:
            if any(keyword.lower() in text for keyword in keywords):
                return subtype
        return None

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
