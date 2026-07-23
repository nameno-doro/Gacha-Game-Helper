from __future__ import annotations

import html
import os
import queue
import re
import asyncio
import threading
import json
from datetime import datetime, timedelta
from pathlib import Path

from PySide6.QtCore import QDate, QTimer, Qt, Signal
from PySide6.QtWidgets import QApplication, QAbstractScrollArea, QCheckBox, QComboBox, QDateEdit, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QFrame, QGroupBox, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QSizePolicy, QSpinBox, QSplitter, QTableWidget, QTableWidgetItem, QTextBrowser, QVBoxLayout, QWidget
from qfluentwidgets import (
    BodyLabel, CardWidget, FluentIcon, FluentWindow, InfoBar, InfoBarPosition, PrimaryPushButton,
    PushButton, SettingCardGroup, StrongBodyLabel, SwitchSettingCard, TableWidget, TitleLabel,
)

from config_service import ConfigService
from calendar_notification_service import CalendarNotificationService
from app_ui.crash_guard import safe_slot
from credential_store import CredentialStore
from discovery_service import DiscoveryCandidate, DiscoveryService
import mumu_detector
from game_library_service import GameLibraryService
from app_ui.gantt_timeline import GanttTimeline, SUBTYPE_COLORS, TYPE_LABELS
from app_ui.setting_cards import ControlSettingCard
from macro_engine.storage import load_macro
from macro_service import MacroService
from online_import_service import OnlineImportService, RepositoryCandidate
from scheduler import Scheduler, TaskRequest
from tray_service import TrayService, set_boot_start
from version import VERSION_LABEL


class Page(QWidget):
    def __init__(self, title: str, subtitle: str = "") -> None:
        super().__init__()
        self.setObjectName(title)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(28, 24, 28, 24)
        layout.setSpacing(14)
        layout.addWidget(TitleLabel(title, self))
        if subtitle:
            layout.addWidget(BodyLabel(subtitle, self))
        self.content = QVBoxLayout()
        layout.addLayout(self.content)
        layout.addStretch(1)


class ScrollablePage(QWidget):
    """Page with a fixed viewport; overflowing content scrolls vertically."""

    def __init__(self, title: str, subtitle: str = "") -> None:
        super().__init__()
        self.setObjectName(title)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.scroll_area = QScrollArea(self)
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_area.setSizeAdjustPolicy(QAbstractScrollArea.SizeAdjustPolicy.AdjustIgnored)
        self.scroll_area.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.scroll_area.setMinimumSize(0, 0)
        self.scroll_area.verticalScrollBar().setSingleStep(28)
        outer.addWidget(self.scroll_area)

        content_widget = QWidget(self.scroll_area)
        content_widget.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout = QVBoxLayout(content_widget)
        layout.setContentsMargins(28, 24, 28, 24)
        layout.setSpacing(14)
        layout.addWidget(TitleLabel(title, content_widget))
        if subtitle:
            layout.addWidget(BodyLabel(subtitle, content_widget))
        self.content = QVBoxLayout()
        self.content.setSpacing(14)
        layout.addLayout(self.content)
        layout.addStretch(1)
        self.scroll_area.setWidget(content_widget)


GAME_GROUP_OPTIONS = ["mumu模拟器（并行）", "mumu模拟器（独立）", "客户端（并行）", "客户端（独立）"]


class NoWheelComboBox(QComboBox):
    """避免浏览表格时滚轮误改下拉框值。"""

    def wheelEvent(self, event) -> None:
        event.ignore()


class SectionCard(CardWidget):
    """Common visual container used by all non-settings pages."""

    def __init__(self, title: str = "", subtitle: str = "", parent=None) -> None:
        super().__init__(parent)
        self.content = QVBoxLayout(self)
        self.content.setContentsMargins(16, 14, 16, 14)
        self.content.setSpacing(10)
        if title:
            self.content.addWidget(StrongBodyLabel(title, self))
        if subtitle:
            label = BodyLabel(subtitle, self)
            label.setWordWrap(True)
            self.content.addWidget(label)


class MainWindow(FluentWindow):
    calendar_sync_finished = Signal(str, bool)
    online_candidates_ready = Signal(str, list)
    online_import_progress = Signal(str)
    online_import_finished = Signal(bool, str)
    update_check_finished = Signal(list)
    update_finished = Signal(bool, str)
    calendar_ai_finished = Signal(str)
    calendar_reminder_finished = Signal(str)
    notification_finished = Signal(str)
    tray_show_requested = Signal()
    tray_quit_requested = Signal()

    def __init__(self, base_dir: Path, game_factory: type) -> None:
        super().__init__()
        self.base_dir = base_dir
        self.game_factory = game_factory
        self.service = ConfigService(base_dir)
        self.library = GameLibraryService(base_dir)
        self.credentials = CredentialStore()
        self.discovery = DiscoveryService(base_dir)
        self.macro_service = MacroService(base_dir)
        self.online_import = OnlineImportService(base_dir)
        self.calendar_notifications = CalendarNotificationService(self.service)
        self.events: queue.Queue = queue.Queue()
        self.scheduler = Scheduler(self.events)
        self._last_auto_start_key = ""
        self._last_status_reset_date = ""
        self._run_log_baselines: dict[str, dict] = {}
        self._loading_games = False
        self.runtime_status: dict[str, str] = {}
        self.version_status: dict[str, str] = {}
        self._quitting = False
        self._calendar_syncing = False
        # 宏录制前先锁定目标窗口，避免延迟倒计时结束时误抓到总控台或其它窗口。
        self._record_target_handle: int | None = None
        self._record_target_info = None
        self._record_target_game_id = ""
        self._record_target_capture_pending = False
        self.tray = TrayService("手游脚本总控台", self._restore_from_tray, self._quit_from_tray)
        self.games = []
        self.setWindowTitle(f"手游脚本总控台 {VERSION_LABEL}")
        self.resize(1220, 790)
        self._build_pages()
        self.overview_task_combo.currentTextChanged.connect(self._sync_task_selection)
        self.games_task_combo.currentTextChanged.connect(self._sync_task_selection)
        self.calendar_sync_finished.connect(self._on_calendar_sync_finished)
        self.online_candidates_ready.connect(self._on_online_candidates_ready)
        self.online_import_progress.connect(self._on_online_import_progress)
        self.online_import_finished.connect(self._on_online_import_finished)
        self.update_check_finished.connect(self._on_update_check_finished)
        self.update_finished.connect(self._on_update_finished)
        self.calendar_ai_finished.connect(self._on_calendar_ai_finished)
        self.calendar_reminder_finished.connect(self._on_calendar_reminder_finished)
        self.notification_finished.connect(self._on_notification_finished)
        self.tray_show_requested.connect(self._show_window)
        self.tray_quit_requested.connect(self._quit_application)
        self.reload_data()
        self.tray_available = self.tray.start()
        self.tray_status_label.setText("托盘状态：可用" if self.tray_available else f"托盘状态：{self.tray.error}")
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._poll_events)
        self.timer.start(300)
        self.resource_timer = QTimer(self)
        self.resource_timer.timeout.connect(self._refresh_resources)
        self.resource_timer.start(1000)
        self.calendar_timer = QTimer(self)
        self.calendar_timer.timeout.connect(lambda: self.sync_calendar(False))
        self.calendar_timer.start(6 * 60 * 60 * 1000)
        QTimer.singleShot(60 * 1000, lambda: self.sync_calendar(False))
        self.calendar_reminder_timer = QTimer(self)
        self.calendar_reminder_timer.timeout.connect(self.check_calendar_reminders)
        self.calendar_reminder_timer.start(2 * 60 * 60 * 1000)
        QTimer.singleShot(5000, self.check_calendar_reminders)
        self.status_reset_timer = QTimer(self)
        self.status_reset_timer.timeout.connect(self._reset_daily_statuses)
        self.status_reset_timer.start(60 * 1000)

    def _build_pages(self) -> None:
        self.overview = Page("概览", "调度状态、系统资源与最近任务")
        overview_status_card = SectionCard("运行状态", "实时显示调度器与系统资源占用", self.overview)
        self.overview_status = BodyLabel("调度器：空闲", self.overview)
        overview_status_card.content.addWidget(self.overview_status)
        self.resource_label = BodyLabel("CPU: -- | 内存: -- | GPU: -- | 运行: 0 | 队列: 0", self.overview)
        overview_status_card.content.addWidget(self.resource_label)
        self.overview.content.addWidget(overview_status_card)
        disclaimer_card = SectionCard("免责声明", "使用前请确认你理解以下风险", self.overview)
        disclaimer = BodyLabel(
            "本项目属于 vibe coding 项目，请不要对项目完成度、稳定性或适用范围抱有过高预期。在线获取的脚本来自网络，项目不对脚本内容、质量或后续行为负责。使用第三方程序存在风险，由此造成的任何游戏账号损失，项目作者不承担责任。",
            self.overview,
        )
        disclaimer.setWordWrap(True)
        disclaimer_card.content.addWidget(disclaimer)
        self.overview.content.addWidget(disclaimer_card)
        overview_action_card = SectionCard("快捷运行", "选择公共任务；不支持时自动回退到游戏默认任务", self.overview)
        controls = QHBoxLayout()
        start = PrimaryPushButton(FluentIcon.PLAY, "启动已选", self.overview)
        start.clicked.connect(self.start_checked)
        stop = PushButton(FluentIcon.CLOSE, "停止调度", self.overview)
        stop.clicked.connect(self.stop_scheduler)
        controls.addWidget(start)
        controls.addWidget(stop)
        self.overview_task_combo = QComboBox(self.overview)
        controls.insertWidget(0, self.overview_task_combo)
        controls.addStretch(1)
        overview_action_card.content.addLayout(controls)
        self.overview.content.addWidget(overview_action_card)

        self.games_page = Page("游戏库", "已发现和已导入的自动化任务")
        game_tools_card = SectionCard("导入与管理", "导入操作只建立引用，不移动或删除原脚本目录", self.games_page)
        toolbar = QHBoxLayout()
        refresh = PushButton(FluentIcon.SYNC, "刷新", self.games_page)
        refresh.clicked.connect(self.reload_data)
        scan = PushButton(FluentIcon.SEARCH, "扫描本地脚本", self.games_page)
        scan.clicked.connect(self.scan_local_scripts)
        import_external = PushButton(FluentIcon.FOLDER, "导入外部脚本目录", self.games_page)
        import_external.clicked.connect(self.import_external_script)
        online = PrimaryPushButton(FluentIcon.SYNC, "在线获取脚本", self.games_page)
        online.clicked.connect(self.search_online_scripts)
        check_updates = PushButton(FluentIcon.UPDATE, "检查更新", self.games_page)
        check_updates.clicked.connect(self.check_updates)
        add_game = PushButton(FluentIcon.ADD, "添加游戏", self.games_page)
        add_game.clicked.connect(self.add_game_without_script)
        add_tracking = PushButton(FluentIcon.CALENDAR, "仅追踪动态", self.games_page)
        add_tracking.clicked.connect(self.add_tracking_game)
        selected = PrimaryPushButton(FluentIcon.PLAY, "启动选中", self.games_page)
        selected.clicked.connect(self.start_selected)
        self.games_task_combo = QComboBox(self.games_page)
        toolbar.addWidget(refresh)
        toolbar.addWidget(scan)
        toolbar.addWidget(import_external)
        toolbar.addWidget(online)
        toolbar.addWidget(check_updates)
        toolbar.addWidget(add_game)
        toolbar.addWidget(add_tracking)
        toolbar.addStretch(1)
        game_tools_card.content.addLayout(toolbar)
        run_toolbar = QHBoxLayout()
        run_toolbar.addStretch(1)
        run_toolbar.addWidget(BodyLabel("公共任务", self.games_page))
        run_toolbar.addWidget(self.games_task_combo)
        run_toolbar.addWidget(selected)
        game_tools_card.content.addLayout(run_toolbar)
        self.online_progress_bar = QProgressBar(self.games_page)
        self.online_progress_bar.setRange(0, 0)
        self.online_progress_bar.setFormat("在线导入处理中…")
        self.online_progress_bar.setTextVisible(True)
        self.online_progress_bar.setVisible(False)
        game_tools_card.content.addWidget(self.online_progress_bar)
        self.games_page.content.addWidget(game_tools_card)
        self.games_table = TableWidget(self.games_page)
        self.games_table.setColumnCount(7)
        self.games_table.setHorizontalHeaderLabels(["选择", "名称", "分组", "任务", "状态", "版本", "路径"])
        self.games_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.games_table.setAlternatingRowColors(True)
        self.games_table.horizontalHeader().setStretchLastSection(True)
        self.games_table.itemChanged.connect(self._on_game_item_changed)
        self.games_table.currentCellChanged.connect(self._on_game_selection_changed)
        game_splitter = QSplitter(Qt.Orientation.Horizontal, self.games_page)
        game_splitter.addWidget(self.games_table)
        detail_panel = QFrame(game_splitter)
        detail_layout = QVBoxLayout(detail_panel)
        detail_title = QHBoxLayout()
        detail_title.addWidget(TitleLabel("游戏详情", detail_panel))
        detail_title.addStretch(1)
        help_button = PushButton("!", detail_panel)
        help_button.setToolTip("查看配置项说明")
        help_button.setFixedWidth(32)
        help_button.clicked.connect(self.show_game_config_help)
        detail_title.addWidget(help_button)
        detail_layout.addLayout(detail_title)
        self.game_detail = QPlainTextEdit(detail_panel)
        self.game_detail.setReadOnly(True)
        detail_layout.addWidget(self.game_detail)
        detail_actions = QHBoxLayout()
        record_launch = PrimaryPushButton(FluentIcon.CAMERA, "录制启动宏", detail_panel)
        record_launch.clicked.connect(self.record_launch_macro)
        edit = PushButton(FluentIcon.EDIT, "编辑", detail_panel)
        edit.clicked.connect(self.edit_selected_game)
        move_up = PushButton(FluentIcon.UP, "上移", detail_panel)
        move_up.clicked.connect(lambda: self.move_selected_game(-1))
        move_down = PushButton(FluentIcon.DOWN, "下移", detail_panel)
        move_down.clicked.connect(lambda: self.move_selected_game(1))
        update = PrimaryPushButton(FluentIcon.UPDATE, "更新", detail_panel)
        update.clicked.connect(self.update_selected_game)
        remove = PushButton(FluentIcon.DELETE, "删除", detail_panel)
        remove.clicked.connect(self.delete_selected_game)
        for button in (record_launch, edit, move_up, move_down, update, remove):
            detail_actions.addWidget(button)
        detail_layout.addLayout(detail_actions)
        game_splitter.addWidget(detail_panel)
        game_splitter.setSizes([820, 360])
        game_splitter.setMinimumHeight(340)
        game_content_card = SectionCard("游戏与任务详情", "勾选项会加入批量启动；右侧可编辑总控层配置", self.games_page)
        game_content_card.content.addWidget(game_splitter)
        self.games_page.content.addWidget(game_content_card)

        self.macros_page = Page("宏库", "前台输入宏。运行前会验证目标窗口、分辨率和 DPI。")
        macro_action_card = SectionCard("宏操作", "宏按游戏分组并依照顺序加入计划任务", self.macros_page)
        macro_tools = QHBoxLayout()
        self.record_macro_btn = PrimaryPushButton(FluentIcon.CAMERA, "录制宏", self.macros_page)
        self.record_macro_btn.clicked.connect(self.record_macro)
        # “停止录制”按钮：录制期间显示，避免只能依赖 F7 全局钩子
        self.stop_record_btn = PushButton(FluentIcon.CANCEL, "停止录制（F7）", self.macros_page)
        self.stop_record_btn.clicked.connect(self._stop_and_save_recording)
        self.stop_record_btn.setVisible(False)
        # “暂停/继续”按钮：录制期间用于暂停或继续录制
        self.pause_record_btn = PushButton(FluentIcon.PAUSE, "暂停录制", self.macros_page)
        self.pause_record_btn.clicked.connect(self._toggle_pause_recording)
        self.pause_record_btn.setVisible(False)
        # “停止播放”按钮：宏播放期间显示，用于停止当前宏
        self.stop_play_btn = PushButton(FluentIcon.CLOSE, "停止播放", self.macros_page)
        self.stop_play_btn.clicked.connect(self._stop_playback)
        self.stop_play_btn.setVisible(False)
        # “暂停/继续播放”按钮：宏播放期间暂停或继续回放
        self.pause_play_btn = PushButton(FluentIcon.PAUSE, "暂停播放", self.macros_page)
        self.pause_play_btn.clicked.connect(self._toggle_pause_playback)
        self.pause_play_btn.setVisible(False)
        run_macro = PushButton(FluentIcon.PLAY, "运行选中宏", self.macros_page)
        run_macro.clicked.connect(self.run_selected_macro)
        edit_macro = PushButton(FluentIcon.EDIT, "编辑宏", self.macros_page)
        edit_macro.clicked.connect(self.edit_selected_macro)
        delete_macro = PushButton(FluentIcon.DELETE, "删除宏", self.macros_page)
        delete_macro.clicked.connect(self.delete_selected_macro)
        schedule_macro = PushButton(FluentIcon.CALENDAR, "切换计划任务", self.macros_page)
        schedule_macro.clicked.connect(self.toggle_macro_schedule)
        move_up = PushButton(FluentIcon.UP, "上移", self.macros_page)
        move_up.clicked.connect(lambda: self.move_selected_macro(-1))
        move_down = PushButton(FluentIcon.DOWN, "下移", self.macros_page)
        move_down.clicked.connect(lambda: self.move_selected_macro(1))
        macro_tools.addWidget(self.record_macro_btn)
        macro_tools.addWidget(self.stop_record_btn)
        macro_tools.addWidget(self.pause_record_btn)
        macro_tools.addWidget(self.stop_play_btn)
        macro_tools.addWidget(self.pause_play_btn)
        macro_tools.addWidget(run_macro)
        macro_tools.addWidget(edit_macro)
        macro_tools.addWidget(delete_macro)
        macro_tools.addWidget(schedule_macro)
        macro_tools.addWidget(move_up)
        macro_tools.addWidget(move_down)
        macro_tools.addStretch(1)
        # 录制设置开关：录制前/中可切换绝对坐标模式与是否记录鼠标移动
        self.abs_mode_check = QCheckBox("绝对坐标", self.macros_page)
        self.abs_mode_check.setChecked(True)
        self.abs_mode_check.setToolTip("勾选：坐标锁定到屏幕位置，窗口移动后可能点偏\n不勾选：坐标相对窗口客户区，窗口移动后仍可正确定位")
        self.record_move_check = QCheckBox("记录鼠标移动", self.macros_page)
        self.record_move_check.setChecked(True)
        self.record_move_check.setToolTip("不勾选时只记录按键和点击，忽略纯移动事件")
        record_settings = QHBoxLayout()
        record_settings.addWidget(QLabel("录制选项：", self.macros_page))
        record_settings.addWidget(self.abs_mode_check)
        record_settings.addWidget(self.record_move_check)
        record_settings.addStretch(1)
        macro_action_card.content.addLayout(macro_tools)
        macro_action_card.content.addLayout(record_settings)

        # 录制绑定目标：在宏库内显式选择游戏并锁定当前游戏窗口。
        record_target_row = QHBoxLayout()
        record_target_row.addWidget(QLabel("绑定游戏", self.macros_page))
        self.record_game_combo = NoWheelComboBox(self.macros_page)
        self.record_game_combo.setMinimumWidth(180)
        self.record_game_combo.currentIndexChanged.connect(self._on_record_game_changed)
        record_target_row.addWidget(self.record_game_combo)
        self.record_target_label = BodyLabel("当前选中游戏窗口：未绑定，请先选择目标窗口", self.macros_page)
        self.record_target_label.setWordWrap(True)
        record_target_row.addWidget(self.record_target_label, 1)
        self.capture_record_target_btn = PushButton(FluentIcon.GAME, "选择当前游戏窗口（3秒）", self.macros_page)
        self.capture_record_target_btn.setToolTip("点击后 3 秒内切换到游戏窗口，系统会锁定当时的前台窗口")
        self.capture_record_target_btn.clicked.connect(self.capture_record_target)
        record_target_row.addWidget(self.capture_record_target_btn)
        self.clear_record_target_btn = PushButton(FluentIcon.CANCEL, "清除绑定", self.macros_page)
        self.clear_record_target_btn.clicked.connect(self._clear_record_target)
        record_target_row.addWidget(self.clear_record_target_btn)
        macro_action_card.content.addLayout(record_target_row)
        self.macros_page.content.addWidget(macro_action_card)
        self.macros_table = TableWidget(self.macros_page)
        self.macros_table.setColumnCount(6)
        self.macros_table.setHorizontalHeaderLabels(["顺序", "名称", "游戏", "动作数", "时长", "状态"])
        self.macros_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.macros_table.setAlternatingRowColors(True)
        self.macros_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.macros_table.setMinimumHeight(260)
        macro_table_card = SectionCard("已保存宏", "选择一项后可运行、排序或切换计划状态", self.macros_page)
        macro_table_card.content.addWidget(self.macros_table)
        self.macros_page.content.addWidget(macro_table_card)

        self.calendar_page = Page("更新日历", "B 站游戏更新事件在此查看和筛选。")
        calendar_tools = QHBoxLayout()
        refresh_calendar = PushButton(FluentIcon.SYNC, "读取缓存", self.calendar_page)
        refresh_calendar.clicked.connect(self.reload_calendar)
        sync_calendar = PrimaryPushButton(FluentIcon.UPDATE, "后台刷新", self.calendar_page)
        sync_calendar.clicked.connect(lambda: self.sync_calendar(True))
        self.calendar_ai_button = PushButton(FluentIcon.INFO, "AI 精炼", self.calendar_page)
        self.calendar_ai_button.clicked.connect(self.analyze_calendar)
        self.calendar_max_dynamics = QSpinBox(self.calendar_page)
        self.calendar_max_dynamics.setRange(1, 100)
        self.calendar_max_dynamics.setPrefix("抓取 ")
        self.calendar_max_dynamics.setSuffix(" 条")
        self.calendar_max_dynamics.editingFinished.connect(self.save_calendar_fetch_limit)
        self.calendar_game_filter = QComboBox(self.calendar_page)
        self.calendar_type_filter = QComboBox(self.calendar_page)
        self.calendar_view_filter = QComboBox(self.calendar_page)
        self.calendar_start_date = QDateEdit(QDate.currentDate().addDays(-7), self.calendar_page)
        self.calendar_end_date = QDateEdit(QDate.currentDate().addDays(28), self.calendar_page)
        for date_input in (self.calendar_start_date, self.calendar_end_date):
            date_input.setCalendarPopup(True)
            date_input.setDisplayFormat("yyyy-MM-dd")
        self.calendar_type_filter.addItem("全部类型", ("all", ""))
        for event_type, label in TYPE_LABELS.items():
            self.calendar_type_filter.addItem(label, ("type", event_type))
        for subtype in SUBTYPE_COLORS:
            self.calendar_type_filter.addItem(f"细分：{subtype}", ("subtype", subtype))
        self.calendar_view_filter.addItems(["全部日期", "今日", "明日"])
        for combo in (self.calendar_game_filter, self.calendar_type_filter, self.calendar_view_filter):
            combo.currentTextChanged.connect(self.reload_calendar)
        self.calendar_start_date.dateChanged.connect(self.reload_calendar)
        self.calendar_end_date.dateChanged.connect(self.reload_calendar)
        calendar_tools.addWidget(refresh_calendar)
        calendar_tools.addWidget(sync_calendar)
        calendar_tools.addWidget(self.calendar_ai_button)
        calendar_tools.addWidget(self.calendar_max_dynamics)
        calendar_tools.addWidget(self.calendar_game_filter)
        calendar_tools.addWidget(self.calendar_type_filter)
        calendar_tools.addWidget(self.calendar_view_filter)
        calendar_tools.addWidget(self.calendar_start_date)
        calendar_tools.addWidget(self.calendar_end_date)
        calendar_tools.addStretch(1)
        self.calendar_page.content.addLayout(calendar_tools)
        self.calendar_status_label = BodyLabel("", self.calendar_page)
        self.calendar_page.content.addWidget(self.calendar_status_label)
        self.calendar_gantt = GanttTimeline(
            self._show_calendar_event,
            self.calendar_page,
            self._hide_calendar_event,
        )
        # 日历内部使用甘特图自己的滚动条承载事件行；固定外框高度，
        # 避免读取/筛选动态后根据 sceneRect 重新计算总窗口高度。
        self.calendar_gantt.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.calendar_gantt.setFixedHeight(430)
        self.calendar_page.content.addWidget(self.calendar_gantt)
        self.calendar_legend = BodyLabel(self.calendar_page)
        self.calendar_legend.setWordWrap(True)
        self.calendar_legend.setText("<b>颜色图例：</b>" + GanttTimeline.legend_html() + "&nbsp;&nbsp;<span style='color:#e74c3c'>|</span> 今天")
        self.calendar_page.content.addWidget(self.calendar_legend)
        self.calendar_event_detail = QTextBrowser(self.calendar_page)
        self.calendar_event_detail.setOpenExternalLinks(True)
        self.calendar_event_detail.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.calendar_event_detail.setFixedHeight(112)
        self.calendar_event_detail.setPlaceholderText("点击甘特图中的事件可查看详情；B 站来源链接可直接打开。")
        self.calendar_page.content.addWidget(self.calendar_event_detail)

        self.logs_page = Page("运行日志", "调度、宏与配置健康事件")
        log_card = SectionCard("实时日志", "仅显示本次总控台运行期间产生的消息", self.logs_page)
        log_tools = QHBoxLayout()
        copy_log = PushButton(FluentIcon.COPY, "复制全部", self.logs_page)
        copy_log.clicked.connect(lambda: QApplication.clipboard().setText(self.log_view.toPlainText()))
        clear_log = PushButton(FluentIcon.DELETE, "清空", self.logs_page)
        clear_log.clicked.connect(lambda: self.log_view.clear())
        log_tools.addWidget(copy_log)
        log_tools.addWidget(clear_log)
        log_tools.addStretch(1)
        log_card.content.addLayout(log_tools)
        self.log_view = QPlainTextEdit(self.logs_page)
        self.log_view.setReadOnly(True)
        self.log_view.setMinimumHeight(420)
        log_card.content.addWidget(self.log_view)
        self.logs_page.content.addWidget(log_card)

        self.settings_page = ScrollablePage("设置", "调度、通知、凭据和配置健康")
        self._replace_settings_with_unified_cards()
        self.addSubInterface(self.overview, FluentIcon.HOME, "概览")
        self.addSubInterface(self.games_page, FluentIcon.GAME, "游戏库")
        self.addSubInterface(self.macros_page, FluentIcon.COMMAND_PROMPT, "宏库")
        self.addSubInterface(self.calendar_page, FluentIcon.CALENDAR, "更新日历")
        self.addSubInterface(self.logs_page, FluentIcon.DOCUMENT, "运行日志")
        self.addSubInterface(self.settings_page, FluentIcon.SETTING, "设置")
        return

    def _replace_settings_with_unified_cards(self) -> None:
        """Rebuild settings with one consistent card-and-control layout."""
        while self.settings_page.content.count():
            item = self.settings_page.content.takeAt(0)
            if widget := item.widget():
                widget.deleteLater()

        scheduler_group = SettingCardGroup("常规调度", self.settings_page)
        self.timeout_input = QSpinBox(scheduler_group)
        self.timeout_input.setRange(1, 1440)
        self.concurrent_input = QSpinBox(scheduler_group)
        self.concurrent_input.setRange(1, 16)
        schedule_time_widget = QWidget(scheduler_group)
        schedule_time_layout = QHBoxLayout(schedule_time_widget)
        schedule_time_layout.setContentsMargins(0, 0, 0, 0)
        schedule_time_layout.setSpacing(8)
        self.schedule_hour_combo = QComboBox(schedule_time_widget)
        self.schedule_minute_combo = QComboBox(schedule_time_widget)
        self.schedule_hour_combo.addItems([f"{hour:02d}" for hour in range(24)])
        self.schedule_minute_combo.addItems([f"{minute:02d}" for minute in range(60)])
        schedule_time_layout.addWidget(self.schedule_hour_combo)
        schedule_time_layout.addWidget(BodyLabel("时", schedule_time_widget))
        schedule_time_layout.addWidget(self.schedule_minute_combo)
        schedule_time_layout.addWidget(BodyLabel("分", schedule_time_widget))
        self.auto_start_check = SwitchSettingCard(
            FluentIcon.PLAY, "每日自动启动", "到设定时间启动已勾选的游戏和计划宏", parent=scheduler_group
        )
        scheduler_group.addSettingCard(ControlSettingCard(FluentIcon.SETTING, "脚本超时（分钟）", "单个脚本允许的最长运行时间", self.timeout_input, scheduler_group))
        scheduler_group.addSettingCard(ControlSettingCard(FluentIcon.SETTING, "最大并发（任务数）", "同时运行的脚本任务数量", self.concurrent_input, scheduler_group))
        scheduler_group.addSettingCard(ControlSettingCard(FluentIcon.CALENDAR, "每日自启动时间", "关闭每日自动启动开关则不会触发", schedule_time_widget, scheduler_group))
        scheduler_group.addSettingCard(self.auto_start_check)
        self.settings_page.content.addWidget(scheduler_group)

        advanced_group = SettingCardGroup("高级调度阈值", self.settings_page)
        self.cpu_threshold_input = QSpinBox(advanced_group)
        self.cpu_threshold_input.setRange(1, 100)
        self.ram_threshold_input = QSpinBox(advanced_group)
        self.ram_threshold_input.setRange(128, 1048576)
        self.gpu_threshold_input = QSpinBox(advanced_group)
        self.gpu_threshold_input.setRange(1, 100)
        self.load_interval_input = QSpinBox(advanced_group)
        self.load_interval_input.setRange(1, 60)
        advanced_group.addSettingCard(ControlSettingCard(FluentIcon.SETTING, "CPU 阈值（%）", "高于此占用时暂缓开始新任务", self.cpu_threshold_input, advanced_group))
        advanced_group.addSettingCard(ControlSettingCard(FluentIcon.SETTING, "可用内存下限（MB）", "可用内存不足时暂缓开始新任务", self.ram_threshold_input, advanced_group))
        advanced_group.addSettingCard(ControlSettingCard(FluentIcon.SETTING, "GPU 阈值（%）", "高于此占用时暂缓开始新任务", self.gpu_threshold_input, advanced_group))
        advanced_group.addSettingCard(ControlSettingCard(FluentIcon.SYNC, "负载检查间隔（秒）", "资源阈值的轮询频率", self.load_interval_input, advanced_group))
        self.settings_page.content.addWidget(advanced_group)

        notify_group = SettingCardGroup("通知与 AI", self.settings_page)
        self.notify_script_check = SwitchSettingCard(FluentIcon.DOCUMENT, "脚本运行通知", "推送脚本完成、失败和超时日志", parent=notify_group)
        self.notify_calendar_check = SwitchSettingCard(FluentIcon.CALENDAR, "日历更新通知", "仅推送尚未通知过的更新事件", parent=notify_group)
        self.ai_enabled_check = SwitchSettingCard(FluentIcon.INFO, "启用 AI 分析", "分析脚本异常日志和日历内容", parent=notify_group)
        self.ai_model_input = QLineEdit(notify_group)
        self.ai_model_input.setPlaceholderText("默认 deepseek-chat")
        self.ai_key_input = QLineEdit(notify_group)
        self.ai_key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.ai_key_input.setPlaceholderText("DeepSeek API Key")
        self.wecom_input = QLineEdit(notify_group)
        self.wecom_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.wecom_input.setPlaceholderText("企业微信机器人 Webhook")
        save_credentials = PrimaryPushButton(FluentIcon.SAVE, "保存凭据", notify_group)
        save_credentials.clicked.connect(self.save_credentials)
        notify_group.addSettingCard(self.notify_script_check)
        notify_group.addSettingCard(self.notify_calendar_check)
        notify_group.addSettingCard(self.ai_enabled_check)
        notify_group.addSettingCard(ControlSettingCard(FluentIcon.INFO, "AI 模型", "兼容 DeepSeek 的模型名；默认 deepseek-chat", self.ai_model_input, notify_group))
        notify_group.addSettingCard(ControlSettingCard(FluentIcon.INFO, "DeepSeek API Key", "启用 AI 后用于分析日志和更新；仅保存到 Windows 凭据管理器", self.ai_key_input, notify_group))
        notify_group.addSettingCard(ControlSettingCard(FluentIcon.DOCUMENT, "企业微信 Webhook", "把运行结果和日历更新推送至指定群聊；仅保存到 Windows 凭据管理器", self.wecom_input, notify_group))
        notify_group.addSettingCard(ControlSettingCard(FluentIcon.SAVE, "保存敏感凭据", "凭据不会写入 JSON 配置文件", save_credentials, notify_group))
        self.settings_page.content.addWidget(notify_group)

        background_group = SettingCardGroup("后台运行", self.settings_page)
        self.close_behavior_combo = QComboBox(background_group)
        self.close_behavior_combo.addItem("最小化到托盘", "tray")
        self.close_behavior_combo.addItem("直接退出", "quit")
        self.boot_start_check = SwitchSettingCard(FluentIcon.PLAY, "Windows 开机自动启动", "使用当前启动器在登录后打开总控", parent=background_group)
        self.tray_status_label = BodyLabel("正在检测", background_group)
        background_group.addSettingCard(ControlSettingCard(FluentIcon.CLOSE, "关闭窗口时", "默认保留在系统托盘，以继续日历提醒", self.close_behavior_combo, background_group))
        background_group.addSettingCard(self.boot_start_check)
        background_group.addSettingCard(ControlSettingCard(FluentIcon.INFO, "托盘状态", "托盘菜单提供显示窗口和退出", self.tray_status_label, background_group))
        self.settings_page.content.addWidget(background_group)

        maintenance_group = SettingCardGroup("配置维护", self.settings_page)
        self.health_label = BodyLabel("正在检查", maintenance_group)
        rescan = PushButton(FluentIcon.SYNC, "重新扫描", maintenance_group)
        rescan.clicked.connect(self.show_environment_status)
        open_config = PushButton(FluentIcon.FOLDER, "打开目录", maintenance_group)
        open_config.clicked.connect(self.open_config_folder)
        save_scheduler = PrimaryPushButton(FluentIcon.SAVE, "保存全部设置", maintenance_group)
        save_scheduler.clicked.connect(self.save_scheduler_settings)
        maintenance_group.addSettingCard(ControlSettingCard(FluentIcon.INFO, "配置健康", "自动校验、备份与兼容迁移状态", self.health_label, maintenance_group))
        maintenance_group.addSettingCard(ControlSettingCard(FluentIcon.FOLDER, "配置目录", str(self.service.config_dir), open_config, maintenance_group))
        maintenance_group.addSettingCard(ControlSettingCard(FluentIcon.SYNC, "环境发现", "重新扫描本机上的脚本运行环境", rescan, maintenance_group))
        maintenance_group.addSettingCard(ControlSettingCard(FluentIcon.SAVE, "应用设置", "保存调度、通知和后台运行选项", save_scheduler, maintenance_group))
        self.settings_page.content.addWidget(maintenance_group)

        # ── 关于与更新 ────────────────────────────
        about_group = SettingCardGroup("关于与更新", self.settings_page)
        self.version_label = BodyLabel(VERSION_LABEL, about_group)
        check_app_update = PushButton(FluentIcon.UPDATE, "检查应用更新", about_group)
        check_app_update.clicked.connect(self._check_app_update)
        about_group.addSettingCard(ControlSettingCard(FluentIcon.INFO, "当前版本", f"Gacha Game Helper {VERSION_LABEL}", self.version_label, about_group))
        about_group.addSettingCard(ControlSettingCard(FluentIcon.UPDATE, "应用更新", "从 GitHub 检查新版本并自动更新", check_app_update, about_group))
        self.settings_page.content.addWidget(about_group)

    @safe_slot
    def reload_data(self) -> None:
        config = self.service.load_all()
        self.games = sorted((self.game_factory(**item) for item in config["games"]), key=lambda game: game.daily_order)
        checked_ids = self.library.checked_ids()
        self._loading_games = True
        self.games_table.setRowCount(len(self.games))
        for row, game in enumerate(self.games):
            checked = QTableWidgetItem()
            checked.setFlags(checked.flags() | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            checked.setCheckState(Qt.CheckState.Checked if game.id in checked_ids else Qt.CheckState.Unchecked)
            checked.setData(Qt.ItemDataRole.UserRole, game.id)
            self.games_table.setItem(row, 0, checked)
            values = [game.name, ", ".join(game.task_profiles.keys()) or game.default_task, self.runtime_status.get(game.id, game.display_status()), self.version_status.get(game.id, "-"), game.path]
            for column, value in enumerate(values, start=1):
                self.games_table.setItem(row, column, QTableWidgetItem(str(value)))
            group_combo = NoWheelComboBox(self.games_table)
            group_combo.addItems(GAME_GROUP_OPTIONS)
            group_combo.setCurrentText(game.concurrent_group)
            group_combo.currentTextChanged.connect(
                lambda value, game_id=game.id: self._update_game_group(game_id, value)
            )
            self.games_table.setCellWidget(row, 2, group_combo)
        self._loading_games = False
        # 宏库的录制游戏选择与游戏库当前行保持同步；如果当前行不存在则保留原选择。
        record_game_id = self.record_game_combo.currentData()
        if not record_game_id:
            selected_game = self._selected_game()
            record_game_id = selected_game.id if selected_game else ""
        self.record_game_combo.blockSignals(True)
        self.record_game_combo.clear()
        for game in self.games:
            self.record_game_combo.addItem(game.name, game.id)
        selected_index = self.record_game_combo.findData(record_game_id)
        if selected_index < 0 and self.record_game_combo.count():
            selected_index = 0
        if selected_index >= 0:
            self.record_game_combo.setCurrentIndex(selected_index)
        self.record_game_combo.blockSignals(False)
        self._update_record_target_label()
        if self._record_target_game_id and self.record_game_combo.currentData() != self._record_target_game_id:
            self._clear_record_target()
        options = self.library.task_options(self.games)
        for combo in (self.overview_task_combo, self.games_task_combo):
            current = combo.currentText() or "使用游戏默认任务"
            combo.blockSignals(True)
            combo.clear()
            combo.addItems(options)
            combo.setCurrentText(current if current in options else "使用游戏默认任务")
            combo.blockSignals(False)
        macros = sorted(config["macros"].get("macros", []), key=lambda item: (str(item.get("game_id", "")), int(item.get("sequence_order", 0)), str(item.get("id", ""))))
        self.macro_entries = macros
        game_names = {game.id: game.name for game in self.games}
        self.macros_table.setRowCount(len(macros))
        for row, entry in enumerate(macros):
            macro_path = self.base_dir / entry.get("file", "")
            try:
                macro = load_macro(macro_path)
                values = [entry.get("sequence_order", "-"), entry.get("name", macro.meta.name), game_names.get(entry.get("game_id", ""), entry.get("game_id", "")), len(macro.actions), f"{macro.duration_ms / 1000:.1f}s", "计划中" if entry.get("schedule_enabled") else "可用"]
            except Exception as exc:
                values = [entry.get("sequence_order", "-"), entry.get("name", "未知宏"), entry.get("game_id", ""), "-", "-", "需要修复"]
            for column, value in enumerate(values):
                self.macros_table.setItem(row, column, QTableWidgetItem(str(value)))
        report = self.service.health_check()
        self.health_label.setText("配置健康：正常" if report.is_healthy else "配置健康：" + "；".join(issue.message for issue in report.issues))
        self._load_scheduler_settings(config["scheduler"])
        self.reload_calendar()

    def _update_game_group(self, game_id: str, value: str) -> None:
        if self._loading_games:
            return
        self.library.update_game(game_id, {"concurrent_group": value})
        old_pre_launch = ""
        for game in self.games:
            if game.id == game_id:
                old_pre_launch = game.pre_launch
                game.concurrent_group = value
                break
        self._show_game_detail(self.games_table.currentRow(), 2)

        # 改为 mumu 组但 pre_launch 为空时自动触发模拟器检测
        if "mumu" in value and not old_pre_launch:
            threading.Thread(target=self._auto_detect_mumu, args=(game_id,), daemon=True).start()

    def _auto_detect_mumu(self, game_id: str) -> None:
        """后台检测 MuMu 模拟器，找到后询问用户是否自动配置前置启动。"""
        import mumu_detector
        install = mumu_detector.detect_installation()
        if install is None:
            return
        instances = mumu_detector.list_vm_instances(install)
        if not instances:
            return
        game_name = next((g.name for g in self.games if g.id == game_id), game_id)
        # 用 QTimer 把弹窗调度到主线程（避免 Qt 线程安全问题）
        from PySide6.QtCore import QTimer
        QTimer.singleShot(0, lambda: self._show_mumu_dialog(game_id, game_name, install, instances))

    @safe_slot
    def start_checked(self) -> None:
        if self.scheduler.is_running():
            self._info("调度器正在运行", "请先停止当前任务")
            return
        requested = self.overview_task_combo.currentText() or "使用游戏默认任务"
        checked_ids = self.library.checked_ids()
        tasks = []
        for game in self.games:
            if game.id not in checked_ids or not game.enabled or game.tracking_only or not game.launch_file:
                continue
            task_name, fallback = self.library.resolve_task(game, requested)
            if fallback:
                self.log_view.appendPlainText(f"{game.name} 不支持任务“{requested}”，已使用默认任务“{task_name}”")
            tasks.append(TaskRequest(game=game, task_name=task_name))
        games_by_id = {game.id: game for game in self.games}
        tasks.extend(self.macro_service.scheduled_task_requests({
            game_id: game for game_id, game in games_by_id.items() if game.enabled and game_id in checked_ids
        }))
        if not tasks:
            self._info("没有可运行任务", "请先在游戏库导入游戏或完成首次扫描")
            return
        self._prepare_run(tasks)
        self.scheduler.submit_tasks(tasks)
        self.scheduler.start()
        self.overview_status.setText(f"调度器：运行中（{len(tasks)} 个任务）")

    @safe_slot
    def start_selected(self) -> None:
        """启动游戏库中当前选中行的游戏任务。

        @safe_slot 自动捕获异常并写入日志面板和 crash.log，
        避免 pythonw 无控制台下槽函数异常被静默吞掉。
        """
        self.log_view.appendPlainText("[启动选中] 按钮已触发，开始处理…")
        row = self.games_table.currentRow()
        if row < 0 or row >= len(self.games):
            self._info("请选择游戏", "在游戏库中选择一个可运行的游戏")
            return
        game = self.games[row]
        if not game.enabled:
            self._info("游戏未启用", f"{game.name} 已禁用，无法启动")
            return
        if game.tracking_only:
            self._info("仅追踪动态", f"{game.name} 不包含可运行任务")
            return
        if not game.launch_file:
            self._info("启动配置不完整", "请先编辑游戏并填写启动文件，或在宏库运行已绑定的宏")
            return
        if self.scheduler.is_running():
            self._info("调度器正在运行", "请先停止当前任务")
            return
        task_name, fallback = self.library.resolve_task(game, self.games_task_combo.currentText())
        if fallback:
            self.log_view.appendPlainText(f"{game.name} 不支持所选任务，已使用默认任务“{task_name}”")
        tasks = [TaskRequest(game=game, task_name=task_name)]
        self._prepare_run(tasks)
        self.scheduler.submit_tasks(tasks)
        self.scheduler.start()
        self.log_view.appendPlainText(f"已提交启动：{game.name} / {task_name}")

    def _prepare_run(self, tasks: list[TaskRequest]) -> None:
        self.runtime_status.clear()
        for game in self.games:
            self._refresh_game_status_row(game.id)
        self._run_log_baselines = {}
        try:
            import log_scanner
            for task in tasks:
                if task.kind != "macro":
                    log_scanner.record_baseline(task.game, self._run_log_baselines)
        except Exception as exc:
            self.log_view.appendPlainText(f"日志基线记录失败：{exc}")
        if self.service.load_all()["scheduler"].get("notify_script_log", True):
            names = "、".join(task.game.name for task in tasks)
            threading.Thread(
                target=self._push_start_notification,
                args=(len(tasks), names), daemon=True, name="notify-start",
            ).start()

    def _push_start_notification(self, total: int, names: str) -> None:
        try:
            import wecom_bot
            ok = wecom_bot.push_start(total, names)
            self.notification_finished.emit("启动通知已发送" if ok else "启动通知发送失败")
        except Exception as exc:
            self.notification_finished.emit("启动通知发送失败：" + str(exc))

    @safe_slot
    def stop_scheduler(self) -> None:
        self.scheduler.stop()

    def _selected_game(self):
        row = self.games_table.currentRow()
        return self.games[row] if 0 <= row < len(self.games) else None

    def _selected_record_game(self):
        game_id = self.record_game_combo.currentData() if hasattr(self, "record_game_combo") else None
        if game_id:
            return next((game for game in self.games if game.id == game_id), None)
        return self._selected_game()

    def _on_game_selection_changed(self, row: int, column: int, *_args) -> None:
        self._show_game_detail(row, column)
        if not hasattr(self, "record_game_combo") or not 0 <= row < len(self.games):
            return
        game_id = self.games[row].id
        index = self.record_game_combo.findData(game_id)
        if index >= 0 and self.record_game_combo.currentIndex() != index:
            self.record_game_combo.setCurrentIndex(index)

    def _on_record_game_changed(self, *_args) -> None:
        """切换录制绑定游戏时清除旧窗口，防止把宏保存到错误的游戏下。"""
        game_id = self.record_game_combo.currentData() if hasattr(self, "record_game_combo") else None
        if self._record_target_game_id and game_id != self._record_target_game_id:
            self._clear_record_target()
        elif not self._record_target_handle:
            self._update_record_target_label()

    def _update_record_target_label(self) -> None:
        game = self._selected_record_game()
        game_name = game.name if game else "未选择游戏"
        info = self._record_target_info
        if not info or not self._record_target_handle:
            self.record_target_label.setText(
                f"当前选中游戏窗口：{game_name} / 未绑定，请点击“选择当前游戏窗口（3秒）”"
            )
            return
        title = info.title or "无标题窗口"
        process = info.process_name or "未知进程"
        class_name = info.class_name or "未知类名"
        self.record_target_label.setText(
            f"当前选中游戏窗口：{game_name} ｜ {title} ｜ 进程：{process} ｜ 类名：{class_name} ｜ 句柄：0x{int(info.handle):X}"
        )

    @safe_slot
    def capture_record_target(self) -> None:
        """倒计时后读取前台窗口，并将其作为本次录制的固定目标。"""
        if self._record_target_capture_pending:
            return
        game = self._selected_record_game()
        if game is None:
            self._info("请选择绑定游戏", "请先在宏库中选择要录制宏的游戏")
            return
        # 重新选择期间不保留旧句柄，避免用户误以为新倒计时已经完成绑定。
        self._clear_record_target()
        self._record_target_capture_pending = True
        self.capture_record_target_btn.setEnabled(False)
        self.record_target_label.setText(
            f"当前选中游戏窗口：请在 3 秒内切换到“{game.name}”，倒计时结束后自动锁定前台窗口"
        )
        QTimer.singleShot(3000, self._finish_capture_record_target)

    def _finish_capture_record_target(self) -> None:
        self._record_target_capture_pending = False
        self.capture_record_target_btn.setEnabled(True)
        game = self._selected_record_game()
        target = self.macro_service.guard.foreground()
        if game is None or target is None:
            self._clear_record_target()
            self._info("选择窗口失败", "未找到前台窗口，请重新选择游戏窗口")
            return

        # 不允许把总控台自身绑定成游戏窗口。
        try:
            main_handle = int(self.winId())
        except (TypeError, ValueError):
            main_handle = 0
        if main_handle and int(target.handle) == main_handle:
            self._clear_record_target()
            self._info("选择窗口失败", "当前前台是总控台，请在倒计时结束前切换到游戏窗口")
            return

        expected_processes = {
            os.path.basename(str(name)).lower()
            for name in getattr(game, "game_process_names", [])
            if str(name).strip()
        }
        actual_process = os.path.basename(str(target.process_name or "")).lower()
        if expected_processes and actual_process not in expected_processes:
            self._clear_record_target()
            self._info(
                "游戏窗口不匹配",
                f"当前窗口进程为“{target.process_name or '未知'}”，不在“{game.name}”配置的游戏进程名中。\n"
                "请重新选择，或先在游戏库配置正确的游戏进程名。",
            )
            return

        self._record_target_handle = int(target.handle)
        self._record_target_info = target
        self._record_target_game_id = game.id
        self._update_record_target_label()
        self._info("目标窗口已绑定", f"录制宏将绑定到：{target.title or target.process_name or '当前窗口'}")

    def _clear_record_target(self) -> None:
        self._record_target_handle = None
        self._record_target_info = None
        self._record_target_game_id = ""
        if hasattr(self, "record_target_label"):
            self._update_record_target_label()

    def _sync_task_selection(self, value: str) -> None:
        sender = self.sender()
        target = self.games_task_combo if sender is self.overview_task_combo else self.overview_task_combo
        if target.currentText() != value:
            target.setCurrentText(value)

    def _on_game_item_changed(self, item: QTableWidgetItem) -> None:
        if self._loading_games or item.column() != 0:
            return
        game_id = str(item.data(Qt.ItemDataRole.UserRole) or "")
        if game_id:
            self.library.set_checked(game_id, item.checkState() == Qt.CheckState.Checked)

    def _show_game_detail(self, row: int, _column: int, *_args) -> None:
        if not 0 <= row < len(self.games):
            self.game_detail.clear()
            return
        game = self.games[row]
        lines = [
            f"名称：{game.name}", f"标识：{game.id}", f"脚本路径：{game.path}",
            f"启动文件：{game.launch_file or '自动识别'}", f"启动参数：{game.launch_args or '-'}",
            f"启动宏：{game.launch_macro or '无'}",
            f"默认任务：{game.default_task}", f"任务：{', '.join(game.task_profiles) or '-'}",
            f"分组：{game.concurrent_group}", f"版本：{self.version_status.get(game.id, '-')}",
            f"运行状态：{self.runtime_status.get(game.id, game.display_status())}",
            f"前置启动：{game.pre_launch or '-'}", f"进程名：{', '.join(game.game_process_names) or '-'}",
            f"更新仓库：{game.github_repo or '-'}", f"启动类型：{game.start_type}",
        ]
        self.game_detail.setPlainText("\n".join(lines))

    def show_game_config_help(self) -> None:
        QMessageBox.information(
            self,
            "游戏详情配置说明",
            "名称：游戏在总控台中的显示名称。\n"
            "脚本路径：自动化项目或启动器所在目录。\n"
            "启动类型：auto 自动识别、gui 图形界面、batch 批处理。\n"
            "启动文件：指定启动脚本；留空时自动识别。\n"
            "启动参数：启动脚本需要的命令行参数。\n"
            "默认任务 / 任务配置：启动时使用的任务名称及其参数。\n"
            "并发分组：决定哪些游戏可以并行运行；“独立”表示该组内互斥。\n"
            "前置启动命令：启动游戏前执行的命令。\n"
            "批次分组：用于批量启动时的自定义批次标记。\n"
            "游戏进程名：完成后关闭游戏时需要结束的进程名。\n"
            "更新排除项：检查更新时忽略的文件或目录。\n"
            "启用 / 仅追踪动态 / 完成后关闭 / 独占运行：分别控制是否参与调度、是否只同步动态、任务完成后的进程处理及全局互斥。",
        )

    @safe_slot
    def edit_selected_game(self) -> None:
        game = self._selected_game()
        if game is None:
            self._info("请选择游戏", "请先从游戏库选择一项")
            return
        if QMessageBox.question(self, "确认编辑", f"即将修改“{game.name}”的启动和调度配置。是否继续？") != QMessageBox.StandardButton.Yes:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(f"编辑游戏：{game.name}")
        form = QFormLayout(dialog)
        fields = {}
        for key, label, value in (
            ("name", "名称", game.name),
            ("path", "脚本路径", game.path),
            ("start_type", "启动类型（auto/gui/batch）", game.start_type),
            ("launch_file", "启动文件", game.launch_file),
            ("launch_args", "启动参数", game.launch_args),
            ("default_task", "默认任务", game.default_task),
            ("task_profiles", "任务配置 JSON", json.dumps(game.task_profiles, ensure_ascii=False)),
            ("pre_launch", "前置启动命令", game.pre_launch),
            ("launch_macro", "启动宏路径（相对路径，可用录制按钮自动填）", game.launch_macro),
            ("batch_group", "批次分组", game.batch_group),
            ("github_repo", "GitHub 仓库（owner/repo）", game.github_repo),
            ("game_process_names", "游戏进程名（逗号分隔）", ", ".join(game.game_process_names)),
            ("update_exclude", "更新排除项（逗号分隔）", ", ".join(game.update_exclude)),
        ):
            if key in ("path", "launch_file", "pre_launch", "launch_macro"):
                # 文件/目录路径字段：带浏览按钮的复合控件
                container = QWidget(dialog)
                layout = QHBoxLayout(container)
                layout.setContentsMargins(0, 0, 0, 0)
                edit = QLineEdit(str(value), container)
                layout.addWidget(edit)
                btn = QPushButton("浏览...", container)
                if key == "path":
                    btn.clicked.connect(lambda e=edit: e.setText(
                        QFileDialog.getExistingDirectory(dialog, "选择脚本目录", e.text() or ".")))
                else:
                    btn.clicked.connect(lambda e=edit: e.setText(
                        QFileDialog.getOpenFileName(dialog, "选择文件", e.text() or ".")[0]))
                layout.addWidget(btn)
                fields[key] = edit
                form.addRow(label, container)
            else:
                fields[key] = QLineEdit(str(value), dialog)
                form.addRow(label, fields[key])
        group_values = ["mumu模拟器（并行）", "mumu模拟器（独立）", "客户端（并行）", "客户端（独立）"]
        group_combo = NoWheelComboBox(dialog)
        group_combo.addItems(group_values)
        group_combo.setCurrentText(game.concurrent_group)
        form.insertRow(7, "并发分组", group_combo)
        enabled = QCheckBox("启用此游戏", dialog); enabled.setChecked(game.enabled); form.addRow(enabled)
        tracking = QCheckBox("仅追踪动态", dialog); tracking.setChecked(game.tracking_only); form.addRow(tracking)
        close_after = QCheckBox("完成后关闭游戏进程", dialog); close_after.setChecked(game.close_game_after); form.addRow(close_after)
        exclusive = QCheckBox("独占运行", dialog); exclusive.setChecked(game.exclusive); form.addRow(exclusive)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel, dialog)
        buttons.accepted.connect(dialog.accept); buttons.rejected.connect(dialog.reject); form.addRow(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            profiles = json.loads(fields["task_profiles"].text() or "{}")
            if not isinstance(profiles, dict):
                raise ValueError("任务配置必须是 JSON 对象")
        except (ValueError, json.JSONDecodeError) as exc:
            self._info("任务配置无效", str(exc))
            return
        changes = {key: field.text().strip() for key, field in fields.items() if key not in {"task_profiles", "game_process_names", "update_exclude"}}
        changes.update({
            "concurrent_group": group_combo.currentText(),
            "task_profiles": profiles,
            "game_process_names": [item.strip() for item in fields["game_process_names"].text().split(",") if item.strip()],
            "update_exclude": [item.strip() for item in fields["update_exclude"].text().split(",") if item.strip()],
            "enabled": enabled.isChecked(), "tracking_only": tracking.isChecked(),
            "close_game_after": close_after.isChecked(), "exclusive": exclusive.isChecked(),
        })
        self.library.update_game(game.id, changes)
        self.reload_data()

    @safe_slot
    def move_selected_game(self, direction: int) -> None:
        game = self._selected_game()
        if game and self.library.move_game(game.id, direction):
            selected_id = game.id
            self.reload_data()
            for row, current in enumerate(self.games):
                if current.id == selected_id:
                    self.games_table.setCurrentCell(row, 1)
                    self.games_table.selectRow(row)
                    self._show_game_detail(row, 1)
                    break

    @safe_slot
    def delete_selected_game(self) -> None:
        game = self._selected_game()
        if game is None:
            return
        if QMessageBox.question(self, "确认删除", f"删除“{game.name}”的总控配置？不会删除脚本文件。") == QMessageBox.StandardButton.Yes:
            self.library.delete_game(game.id)
            self.reload_data()

    @safe_slot
    def check_updates(self) -> None:
        if QMessageBox.question(self, "检查更新", "将连接 GitHub 查询脚本版本。请确认已启用可用代理。") != QMessageBox.StandardButton.Yes:
            return
        threading.Thread(target=self._check_updates_worker, daemon=True, name="update-check").start()

    def _check_updates_worker(self) -> None:
        try:
            import update_checker
            results = update_checker.check_all(self.games)
            self.update_check_finished.emit([(game.id, info) for game, info in results])
        except Exception as exc:
            self.update_finished.emit(False, str(exc))

    def _on_update_check_finished(self, results: list) -> None:
        for game_id, info in results:
            status = info.get("status", "error")
            if status == "outdated":
                self.version_status[game_id] = f"可更新 {info.get('local_version', '?')} -> {info.get('latest_version', '?')}"
            elif status == "latest":
                self.version_status[game_id] = info.get("local_version", "最新")
            elif status == "skipped":
                self.version_status[game_id] = "-"
            else:
                self.version_status[game_id] = "检查失败"
        self.reload_data()
        self._info("更新检查完成", "版本结果已显示在游戏库")

    @safe_slot
    def update_selected_game(self) -> None:
        game = self._selected_game()
        if game is None or not game.github_repo:
            self._info("无法更新", "该游戏没有配置 GitHub 仓库")
            return
        if QMessageBox.question(self, "确认更新", "更新会覆盖脚本文件，并保留配置的更新排除项。连接 GitHub 时请启用可用代理。") != QMessageBox.StandardButton.Yes:
            return
        threading.Thread(target=self._update_worker, args=(game,), daemon=True, name="game-update").start()

    def _update_worker(self, game: object) -> None:
        try:
            import updater
            ok, message = updater.update_game(game, game.github_repo, game.update_exclude)
            self.update_finished.emit(ok, message)
        except Exception as exc:
            self.update_finished.emit(False, str(exc))

    def _on_update_finished(self, ok: bool, message: str) -> None:
        self.log_view.appendPlainText(f"更新：{message}")
        self._info("更新完成" if ok else "更新失败", message)

    @safe_slot
    def scan_local_scripts(self) -> None:
        candidates = self.discovery.discover_scripts()
        if not candidates:
            self._info("没有发现本地脚本", "可先添加脚本目录，或选择已有游戏后录制自定义宏")
            return
        labels = [f"{item.name}（{item.kind}）{item.path}" for item in candidates]
        choice, accepted = QInputDialog.getItem(self, "导入本地脚本", "请选择要导入的候选项：", labels, 0, False)
        if not accepted:
            return
        candidate = candidates[labels.index(choice)]
        if QMessageBox.question(self, "确认导入", f"将以安全默认值导入：\n{candidate.path}\n\n之后可在游戏详情调整启动方式和分组。") != QMessageBox.StandardButton.Yes:
            return
        config = self.service.load_all()
        game_id = re.sub(r"[^a-z0-9-]+", "-", candidate.name.lower()).strip("-") or "new-game"
        existing = {item.get("id") for item in config["games"]}
        suffix = 2
        base_id = game_id
        while game_id in existing:
            game_id = f"{base_id}-{suffix}"
            suffix += 1
        folder = Path(candidate.path)
        launch_file = candidate.detail or ("MFAAvalonia.exe" if candidate.kind == "MaaFramework" else "main.py" if candidate.kind == "python-script" else next((item.name for item in folder.glob("*.bat")), ""))
        config["games"].append({"id": game_id, "name": candidate.name, "path": candidate.path, "start_type": "gui" if candidate.kind == "MaaFramework" else "auto", "launch_file": launch_file, "launch_args": "", "task_profiles": {"daily": ""}, "default_task": "daily", "daily_order": len(config["games"]) + 1, "enabled": True, "tracking_only": False, "close_game_after": False, "game_process_names": [], "concurrent_group": "客户端（并行）", "pre_launch": "", "exclusive": False, "github_repo": "", "update_exclude": [], "batch_group": ""})
        report = self.service.save_all(config)
        if report.is_healthy:
            self.reload_data()
            self._info("导入完成", "已生成推荐默认配置；没有现成任务时可录制自定义宏。")
        else:
            self._info("导入失败", "；".join(issue.message for issue in report.issues))

    @safe_slot
    def _check_app_update(self) -> None:
        """检查主程序更新（self_updater）。"""
        from self_updater import check_self_update, download_update, apply_update

        result = check_self_update()

        if result["status"] == "dev":
            QMessageBox.information(self, "开发环境", "当前为开发环境，请先构建 .exe 再检查更新。")
            return

        if result["status"] == "error":
            QMessageBox.warning(self, "检查失败", f"无法检查更新：{result['error']}")
            return

        if result["status"] == "latest":
            QMessageBox.information(self, "已是最新", f"当前版本 {result['current']}，无需更新。")
            return

        # status == "available"
        reply = QMessageBox.question(
            self, "发现新版本",
            f"当前版本：{result['current']}\n"
            f"最新版本：{result['latest']}\n"
            f"更新说明：{result.get('body', '无')[:200]}\n\n"
            f"是否下载并安装更新？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        # 下载
        self._info("正在下载...", f"新版本 {result['latest']}")
        import tempfile
        zip_path = Path(tempfile.gettempdir()) / f"Gacha-Game-Helper_{result['latest']}.zip"
        if not download_update(result["asset_url"], zip_path):
            QMessageBox.warning(self, "下载失败", "请检查网络连接后重试。")
            return

        # 应用更新
        self._info("正在安装...", "更新完成后会自动重启")
        if apply_update(zip_path):
            QMessageBox.information(self, "更新即将完成", "程序将关闭，更新完成后会自动重启。")
            self._quit_application()
        else:
            QMessageBox.warning(self, "更新失败", "安装更新时出错，请重试。")

    @safe_slot
    def import_external_script(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "选择外部脚本目录")
        if not folder:
            return
        candidate = self.discovery.inspect_script_directory(folder)
        if candidate is None:
            self._info("未识别脚本", "请选择包含 main.py、MFAAvalonia.exe 或 .bat 启动文件的脚本目录")
            return
        if QMessageBox.question(
            self,
            "确认导入外部脚本",
            f"将引用外部目录，不会复制或移动文件：\n{candidate.path}",
        ) != QMessageBox.StandardButton.Yes:
            return
        self._save_external_script_candidate(candidate)

    def _save_external_script_candidate(self, candidate: DiscoveryCandidate) -> None:
        config = self.service.load_all()
        game_id = re.sub(r"[^a-z0-9-]+", "-", candidate.name.lower()).strip("-") or "new-game"
        existing = {item.get("id") for item in config["games"]}
        base_id, suffix = game_id, 2
        while game_id in existing:
            game_id = f"{base_id}-{suffix}"
            suffix += 1
        folder = Path(candidate.path)
        launch_file = candidate.detail or ("MFAAvalonia.exe" if candidate.kind == "MaaFramework" else "main.py" if candidate.kind == "python-script" else next((item.name for item in folder.glob("*.bat")), ""))
        config["games"].append({"id": game_id, "name": candidate.name, "path": candidate.path, "start_type": "gui" if candidate.kind == "MaaFramework" else "auto", "launch_file": launch_file, "launch_args": "", "task_profiles": {"daily": ""}, "default_task": "daily", "daily_order": len(config["games"]) + 1, "enabled": True, "tracking_only": False, "close_game_after": False, "game_process_names": [], "concurrent_group": "客户端（并行）", "pre_launch": "", "exclusive": False, "github_repo": "", "update_exclude": [], "batch_group": ""})
        report = self.service.save_all(config)
        if report.is_healthy:
            self.reload_data()
            self._info("外部脚本已导入", "已保留原目录引用；脚本不会被复制到 auto_mobilegame")
        else:
            self._info("导入失败", "；".join(issue.message for issue in report.issues))

    @safe_slot
    def search_online_scripts(self) -> None:
        name, accepted = QInputDialog.getText(self, "在线获取脚本", "游戏名称：")
        if not accepted or not name.strip():
            return
        game_name = name.strip()
        self._info("正在搜索", "正在查询本地注册表和 GitHub，请稍候。")
        threading.Thread(target=self._online_search_worker, args=(game_name,), daemon=True, name="script-search").start()

    def _online_search_worker(self, game_name: str) -> None:
        try:
            candidates = self.online_import.find_candidates(game_name)
            self.online_candidates_ready.emit(game_name, candidates)
        except Exception as exc:
            self.online_import_finished.emit(False, "搜索失败：" + str(exc))

    def _on_online_candidates_ready(self, game_name: str, candidates: list) -> None:
        if not candidates:
            self._info("未找到现成脚本", "可使用“添加游戏”后在宏库录制自定义宏。")
            return
        labels = [candidate.label for candidate in candidates]
        choice, accepted = QInputDialog.getItem(self, "选择脚本仓库", "候选仓库：", labels, 0, False)
        if not accepted:
            return
        candidate = candidates[labels.index(choice)]
        prompt = "将优先下载脚本 Release；失败后会尝试 GitHub clone 和已配置镜像，并安装声明的 Python 依赖。请确认信任该仓库来源。"
        if QMessageBox.question(self, "确认在线导入", prompt) != QMessageBox.StandardButton.Yes:
            return
        self._info("正在导入", "正在下载脚本、扫描配置并安装依赖，请等待。")
        self.online_progress_bar.setRange(0, 0)
        self.online_progress_bar.setFormat("在线导入处理中…")
        self.online_progress_bar.setVisible(True)
        threading.Thread(target=self._online_import_worker, args=(game_name, candidate), daemon=True, name="script-import").start()

    def _online_import_worker(self, game_name: str, candidate: RepositoryCandidate) -> None:
        ok, message = self.online_import.import_repository(
            game_name,
            candidate,
            log=lambda text: self.online_import_progress.emit(f"[在线导入] {game_name}: {text}"),
        )
        self.online_import_finished.emit(ok, message)

    def _on_online_import_progress(self, message: str) -> None:
        self.log_view.appendPlainText(message)
        self.overview_status.setText(message[-120:])
        match = re.search(r"(?<!\d)(\d{1,3})%", message)
        if match:
            percent = max(0, min(100, int(match.group(1))))
            self.online_progress_bar.setRange(0, 100)
            self.online_progress_bar.setValue(percent)
            self.online_progress_bar.setFormat("在线导入 %p%")

    def _on_online_import_finished(self, ok: bool, message: str) -> None:
        self.online_progress_bar.setRange(0, 100)
        self.online_progress_bar.setValue(100 if ok else self.online_progress_bar.value())
        self.online_progress_bar.setFormat("在线导入完成" if ok else "在线导入失败")
        QTimer.singleShot(2500, self.online_progress_bar.hide)
        if ok:
            self.reload_data()
            self._info("在线导入完成", message)
        else:
            self._info("在线导入失败", message)

    @safe_slot
    def add_game_without_script(self) -> None:
        name, accepted = QInputDialog.getText(self, "添加游戏", "游戏名称：")
        if not accepted or not name.strip():
            return
        folder = QFileDialog.getExistingDirectory(self, "选择游戏或启动器目录")
        if not folder:
            return
        game_id = self._add_game_entry(name.strip(), folder, tracking_only=False)

        # 添加后自动检测 MuMu 模拟器
        self._offer_mumu_config(game_id, name.strip())

        self._info("游戏已添加", "未找到现成脚本时，请在宏库录制自定义宏。")

    @safe_slot
    def add_tracking_game(self) -> None:
        name, accepted = QInputDialog.getText(self, "仅追踪 B 站动态", "游戏名称：")
        if not accepted or not name.strip():
            return
        uid, accepted = QInputDialog.getText(self, "仅追踪 B 站动态", "B 站官方账号 UID：")
        if not accepted or not uid.strip().isdigit():
            self._info("UID 无效", "请输入 B 站主页地址中的纯数字 UID。")
            return
        game_id = self._add_game_entry(name.strip(), "", tracking_only=True)
        config = self.service.load_all()
        config["bili"].setdefault("games", {})[game_id] = {"uid": int(uid), "name": name.strip()}
        report = self.service.save_all(config)
        if report.is_healthy:
            self.reload_data()
            self._info("追踪已添加", "请到“更新日历”点击“后台刷新”获取最新动态。")

    def _add_game_entry(self, name: str, folder: str, tracking_only: bool) -> str:
        config = self.service.load_all()
        game_id = re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-") or "game"
        existing = {item.get("id") for item in config["games"]}
        suffix = 2
        base_id = game_id
        while game_id in existing:
            game_id = f"{base_id}-{suffix}"
            suffix += 1
        config["games"].append({"id": game_id, "name": name, "path": folder or f"C:/tracking/{game_id}", "start_type": "auto", "launch_file": "", "launch_args": "", "task_profiles": {}, "default_task": "daily", "daily_order": len(config["games"]) + 1, "enabled": not tracking_only, "tracking_only": tracking_only, "close_game_after": False, "game_process_names": [], "concurrent_group": "客户端（独立）", "pre_launch": "", "exclusive": tracking_only, "github_repo": "", "update_exclude": [], "batch_group": ""})
        report = self.service.save_all(config)
        if not report.is_healthy:
            raise RuntimeError("；".join(issue.message for issue in report.issues))
        self.reload_data()
        return game_id

    def _offer_mumu_config(self, game_id: str, game_name: str) -> None:
        """检测 MuMu 模拟器，如果找到则询问用户是否自动配置。

        在添加游戏后自动调用，检测成功时弹出实例选择对话框。
        """
        # 异步运行检测避免阻塞 UI
        def _detect():
            import mumu_detector
            install = mumu_detector.detect_installation()
            if install is None:
                return  # 未检测到，静默跳过
            instances = mumu_detector.list_vm_instances(install)
            if not instances:
                return  # 无可用实例，静默跳过

            # 用 QTimer 把弹窗调度到主线程（避免 Qt 线程安全问题）
            from PySide6.QtCore import QTimer
            QTimer.singleShot(0, lambda: self._show_mumu_dialog(game_id, game_name, install, instances))

        threading.Thread(target=_detect, daemon=True).start()

    def _show_mumu_dialog(self, game_id: str, game_name: str,
                          install: mumu_detector.MuMuInstallation,
                          instances: list[mumu_detector.MuMuVMInstance]) -> None:
        """显示 MuMu 配置确认对话框（在主线程运行）。"""
        from PySide6.QtWidgets import QDialog, QVBoxLayout, QHBoxLayout, QLabel, QComboBox, QPushButton, QMessageBox

        dialog = QDialog(self)
        dialog.setWindowTitle("检测到 MuMu 模拟器")
        dialog.setMinimumWidth(480)

        layout = QVBoxLayout(dialog)

        # 提示文字
        layout.addWidget(QLabel(
            f"已为「{game_name}」检测到 MuMu 模拟器：\n"
            f"📂 {install.install_path}\n"
            f"📋 {len(instances)} 个虚拟机实例"
        ))

        # 实例选择
        combo = QComboBox()
        for inst in instances:
            status = "● 运行中" if inst.running else "○ 已停止"
            combo.addItem(f"[{inst.index}] {inst.name}  {status}", inst.index)
        # 默认选中正在运行的实例
        running_idx = next((i for i, inst in enumerate(instances) if inst.running), 0)
        combo.setCurrentIndex(running_idx)
        layout.addWidget(QLabel("选择要启动的虚拟机实例："))
        layout.addWidget(combo)

        # 按钮
        btn_layout = QHBoxLayout()
        skip_btn = QPushButton("暂不配置")
        confirm_btn = QPushButton("✓ 自动配置")
        confirm_btn.setDefault(True)
        btn_layout.addWidget(skip_btn)
        btn_layout.addWidget(confirm_btn)
        layout.addLayout(btn_layout)

        def on_confirm():
            vm_index = combo.currentData()
            cmd = mumu_detector.launch_command(install, vm_index)

            # 更新配置
            config = self.service.load_all()
            for game in config.get("games", []):
                if game.get("id") == game_id:
                    game["pre_launch"] = cmd
                    game["concurrent_group"] = "mumu模拟器（并行）"
                    break
            report = self.service.save_all(config)
            if report.is_healthy:
                self.reload_data()
                QMessageBox.information(dialog, "配置完成",
                    f"已自动配置：\n\n"
                    f"启动命令: {cmd}\n"
                    f"并发分组: mumu模拟器（并行）\n\n"
                    f"录制启动宏后即可一键启动！")
            else:
                QMessageBox.warning(dialog, "保存失败",
                    "配置写入失败，请稍后手动配置。")
            dialog.accept()

        def on_skip():
            dialog.reject()

        confirm_btn.clicked.connect(on_confirm)
        skip_btn.clicked.connect(on_skip)
        dialog.exec()

    @safe_slot
    def show_environment_status(self) -> None:
        status = self.discovery.environment_status()
        text = "；".join(f"{item.name}: {item.confidence}" for item in status)
        self.log_view.appendPlainText("环境扫描：" + text)
        self._info("环境扫描完成", text)

    @safe_slot
    def open_config_folder(self) -> None:
        self.service.config_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(self.service.config_dir))
        except Exception as exc:
            self._info("无法打开配置目录", str(exc))

    def _load_scheduler_settings(self, scheduler: dict) -> None:
        self.timeout_input.setValue(int(scheduler.get("timeout_minutes", 10)))
        self.concurrent_input.setValue(int(scheduler.get("max_concurrent_scripts", 2)))
        self._set_schedule_time_controls(str(scheduler.get("schedule_time", "")))
        self.auto_start_check.setChecked(bool(scheduler.get("auto_start_all_checked", False)))
        self.notify_script_check.setChecked(bool(scheduler.get("notify_script_log", True)))
        self.notify_calendar_check.setChecked(bool(scheduler.get("notify_calendar", True)))
        self.ai_enabled_check.setChecked(bool(scheduler.get("ai_enabled", False)))
        self.cpu_threshold_input.setValue(int(scheduler.get("cpu_threshold", 80)))
        self.ram_threshold_input.setValue(int(scheduler.get("ram_threshold_mb", 4096)))
        self.gpu_threshold_input.setValue(int(scheduler.get("gpu_threshold", 90)))
        self.load_interval_input.setValue(int(scheduler.get("load_check_interval_sec", 3)))
        self.ai_model_input.setText(str(scheduler.get("ai_model", "deepseek-chat")))
        state = self.service.load_all()["state"]
        index = self.close_behavior_combo.findData(state.get("close_behavior", "tray"))
        self.close_behavior_combo.setCurrentIndex(max(index, 0))
        self.boot_start_check.setChecked(bool(state.get("boot_start", False)))

    def _set_schedule_time_controls(self, schedule_time: str) -> None:
        hour = "08"
        minute = "00"
        if len(schedule_time) == 5 and schedule_time[2] == ":":
            candidate_hour, candidate_minute = schedule_time.split(":", 1)
            if candidate_hour in {f"{value:02d}" for value in range(24)}:
                hour = candidate_hour
            if candidate_minute in {f"{value:02d}" for value in range(60)}:
                minute = candidate_minute
        self.schedule_hour_combo.setCurrentText(hour)
        self.schedule_minute_combo.setCurrentText(minute)

    def _schedule_time_value(self) -> str:
        return f"{self.schedule_hour_combo.currentText()}:{self.schedule_minute_combo.currentText()}"

    @safe_slot
    def save_scheduler_settings(self) -> None:
        schedule_time = self._schedule_time_value()
        config = self.service.load_all()
        scheduler = config["scheduler"]
        scheduler.update({
            "timeout_minutes": self.timeout_input.value(),
            "max_concurrent_scripts": self.concurrent_input.value(),
            "cpu_threshold": self.cpu_threshold_input.value(),
            "ram_threshold_mb": self.ram_threshold_input.value(),
            "gpu_threshold": self.gpu_threshold_input.value(),
            "load_check_interval_sec": self.load_interval_input.value(),
            "schedule_time": schedule_time,
            "auto_start_all_checked": self.auto_start_check.isChecked(),
            "notify_script_log": self.notify_script_check.isChecked(),
            "notify_calendar": self.notify_calendar_check.isChecked(),
            "ai_enabled": self.ai_enabled_check.isChecked(),
            "ai_model": self.ai_model_input.text().strip() or "deepseek-chat",
        })
        config["state"]["close_behavior"] = self.close_behavior_combo.currentData()
        config["state"]["boot_start"] = self.boot_start_check.isChecked()
        report = self.service.save_all(config)
        if not report.is_healthy:
            self._info("保存失败", "；".join(issue.message for issue in report.issues))
            return
        try:
            import load_monitor
            load_monitor._scheduler_config = None
        except Exception:
            pass
        try:
            set_boot_start(self.base_dir, self.boot_start_check.isChecked())
        except Exception as exc:
            self.log_view.appendPlainText(f"开机自启动设置失败：{exc}")
        self._info("设置已保存", "调度、通知与 AI 开关将在下一次检查时生效")

    @safe_slot
    def save_credentials(self) -> None:
        if self.ai_key_input.text().strip():
            self.credentials.set_secret("deepseek_api_key", self.ai_key_input.text().strip())
        if self.wecom_input.text().strip():
            self.credentials.set_secret("wecom_webhook", self.wecom_input.text().strip())
        self.ai_key_input.clear()
        self.wecom_input.clear()
        self._info("凭据已保存", "敏感值已存入 Windows Credential Manager，不会写入 JSON。")

    @safe_slot
    def record_launch_macro(self) -> None:
        """为当前选中游戏录制启动宏（平台依赖型游戏拉起游戏本体的操作）。

        录制的宏保存为 macros/<game_id>/launch.macro 并写入 game.launch_macro 字段，
        后续 launch_script 会在 pre_launch 后播放此宏把游戏拉到前台。
        流程复用 record_macro 的延迟录制机制，用 _record_is_launch 标志区分保存路径。
        """
        row = self.games_table.currentRow()
        if row < 0 or row >= len(self.games):
            self._info("请选择游戏", "请先在游戏库选择要录制启动宏的游戏")
            return
        if self.games[row].launch_file and not self.games[row].pre_launch:
            reply = QMessageBox.question(self, "确认", "该游戏未配置前置启动命令（pre_launch）。启动宏通常需要先启动平台，是否继续录制？")
            if reply != QMessageBox.StandardButton.Yes:
                return
        self._record_game_id = self.games[row].id
        self._record_name = "launch"
        self._record_is_launch = True
        # 启动宏通常绑定游戏平台窗口，不复用普通宏的旧目标；倒计时结束时会显式锁定当前前台窗口。
        self._clear_record_target()
        self._info("准备录制启动宏", "请先手动打开游戏平台并定位到游戏图标页面。3 秒后开始录制，录制完成后游戏应已在前台。按 F7 或点击“停止录制（F7）”停止。")
        QTimer.singleShot(3000, self._start_delayed_recording)

    @safe_slot
    def record_macro(self) -> None:
        game = self._selected_record_game()
        if game is None:
            self._info("请选择游戏", "请先在宏库中选择要绑定宏的游戏")
            return
        if not self._record_target_handle or self._record_target_game_id != game.id:
            self._info("请先绑定游戏窗口", "请点击“选择当前游戏窗口（3秒）”，锁定目标游戏窗口后再录制")
            return
        name, accepted = QInputDialog.getText(self, "录制宏", "宏名称：")
        if not accepted:
            return
        self._record_game_id = game.id
        self._record_name = name or "未命名宏"
        self._record_is_launch = False
        self._info("准备录制", "目标窗口已锁定，3 秒后开始录制；按 F7 或点击“停止录制（F7）”按钮停止，可点“暂停录制”暂停。")
        QTimer.singleShot(3000, self._start_delayed_recording)

    def _start_delayed_recording(self) -> None:
        # 录制前读取界面开关，赋值给录制引擎
        self.macro_service.recorder.absolute_mode = self.abs_mode_check.isChecked()
        self.macro_service.recorder.record_mouse_move = self.record_move_check.isChecked()
        target_handle = self._record_target_handle
        if not target_handle:
            # 启动宏沿用旧的倒计时流程，但仍把倒计时结束时的前台窗口显式传入服务。
            target = self.macro_service.guard.foreground()
            target_handle = int(target.handle) if target is not None else None
        if not target_handle:
            self._info("无法开始录制", "未找到录制目标窗口，请重新选择游戏窗口")
            return
        started, message = self.macro_service.begin_recording(target_handle=target_handle)
        if not started:
            self._info("无法开始录制", message)
            return
        if self._record_target_handle == target_handle:
            self._update_record_target_label()
        # 窗口相对坐标模式：若原点未注入（客户区原点为 0,0，窗口贴左上角或取值失败），
        # 提示用户但允许继续，避免阻塞录制流程
        if not self.abs_mode_check.isChecked():
            origin = self.macro_service.recorder.window_origin
            if origin == (0, 0):
                self._info("录制提示", "未能获取窗口客户区位置（可能窗口贴近屏幕左上角）。将按窗口相对坐标录制，若回放异常请改用绝对坐标。")
        # 录制就绪：显示“停止录制”和“暂停录制”按钮，隐藏“录制宏”按钮
        self.record_macro_btn.setVisible(False)
        self.stop_record_btn.setVisible(True)
        self.pause_record_btn.setVisible(True)
        self.pause_record_btn.setText("暂停录制")
        self._record_saving = False
        self._record_poll = QTimer(self)
        self._record_poll.timeout.connect(self._finish_recording_if_requested)
        self._record_poll.start(250)

    def _toggle_pause_recording(self) -> None:
        """切换录制暂停/继续状态，并更新按钮文案。"""
        recorder = self.macro_service.recorder
        if not recorder.recording:
            return
        if recorder.paused:
            self.macro_service.resume_recording()
            self.pause_record_btn.setText("暂停录制")
        else:
            self.macro_service.pause_recording()
            self.pause_record_btn.setText("继续录制")

    # ---- 回放控制 ----

    def _toggle_pause_playback(self) -> None:
        """切换宏回放暂停/继续状态，并更新按钮文案。"""
        if self.scheduler.is_macro_paused():
            self.scheduler.resume_macro()
            self.pause_play_btn.setText("暂停播放")
        else:
            self.scheduler.pause_macro()
            self.pause_play_btn.setText("继续播放")

    def _stop_playback(self) -> None:
        """停止当前宏回放。"""
        if self.scheduler.stop_macro():
            self.log_view.appendPlainText("已停止宏回放")
        else:
            self.scheduler.stop()
            self.log_view.appendPlainText("已停止调度")

    def _finish_recording_if_requested(self) -> None:
        # F7 钩子触发 stop_requested 后进入保存流程
        if not self.macro_service.recorder.stop_requested:
            return
        self._stop_and_save_recording()

    def _stop_and_save_recording(self) -> None:
        """停止录制，弹出编辑器后再保存宏（供“停止录制”按钮和 F7 钩子共用）。

        用 _record_saving 标志防止按钮与 F7 同时触发的重复保存。
        """
        if getattr(self, "_record_saving", False):
            return
        self._record_saving = True
        if hasattr(self, "_record_poll") and self._record_poll:
            self._record_poll.stop()
        # 恢复按钮显示
        self.record_macro_btn.setVisible(True)
        self.stop_record_btn.setVisible(False)
        self.pause_record_btn.setVisible(False)
        try:
            macro = self.macro_service.finish_recording(self._record_game_id, self._record_name)
        except Exception as exc:
            self._info("录制结束失败", str(exc))
            return
        # 弹出动作编辑器；用户确认后才保存，取消则丢弃
        from app_ui.macro_editor_dialog import MacroEditorDialog
        editor = MacroEditorDialog(macro.actions, title=f"编辑宏：{macro.meta.name}", parent=self, coordinate_mode=macro.meta.coordinate_mode)
        if editor.exec() != QDialog.DialogCode.Accepted:
            self._info("宏未保存", "已取消编辑，录制内容已丢弃")
            return
        # 启动宏走独立保存路径：存为 launch.macro 并写入 game.launch_macro 字段
        if getattr(self, "_record_is_launch", False):
            try:
                self._save_launch_macro(macro)
            except Exception as exc:
                self._info("启动宏未保存", str(exc))
                return
            self._record_is_launch = False
            self.reload_data()
            self._info("启动宏已保存", "该游戏启动时会先播放此宏拉起游戏")
            return
        try:
            self.macro_service.save(macro)
        except Exception as exc:
            self._info("宏未保存", str(exc))
            return
        self.reload_data()
        self._info("宏已保存", "可在宏库查看或加入计划")

    def _save_launch_macro(self, macro: Macro) -> None:
        """保存启动宏到 macros/<game_id>/launch.macro 并写入 game.launch_macro 字段。"""
        from macro_engine.storage import save_macro
        rel_path = f"macros/{macro.meta.game_id}/launch.macro"
        path = self.base_dir / rel_path
        save_macro(macro, path)
        self.library.update_game(macro.meta.game_id, {"launch_macro": rel_path})

    @safe_slot
    def edit_selected_macro(self) -> None:
        """编辑宏库中当前选中的已保存宏。

        从 .macro 文件载入动作列表，弹出编辑器，确认后覆盖回原路径。
        """
        row = self.macros_table.currentRow()
        if row < 0 or row >= len(getattr(self, "macro_entries", [])):
            self._info("请选择宏", "请在宏库中选择一个已保存宏")
            return
        entry = self.macro_entries[row]
        macro_path = self.base_dir / entry.get("file", "")
        try:
            macro = load_macro(macro_path)
        except Exception as exc:
            self._info("无法加载宏", str(exc))
            return
        from app_ui.macro_editor_dialog import MacroEditorDialog
        editor = MacroEditorDialog(macro.actions, title=f"编辑宏：{macro.meta.name}", parent=self, coordinate_mode=macro.meta.coordinate_mode)
        if editor.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            from macro_engine.storage import save_macro
            save_macro(macro, macro_path)
        except Exception as exc:
            self._info("宏未保存", str(exc))
            return
        self.reload_data()
        self._info("宏已更新", "编辑后的动作已保存")

    @safe_slot
    def run_selected_macro(self) -> None:
        """播放宏库中当前选中的宏，手动试运行时可设置循环/速度/起始坐标。

        @safe_slot 自动捕获异常并写入日志面板和 crash.log。
        宏播放要求前台窗口与录制时一致，否则会异步返回失败事件。
        """
        row = self.macros_table.currentRow()
        if row < 0 or row >= len(getattr(self, "macro_entries", [])):
            self._info("请选择宏", "请在宏库中选择一个已保存宏")
            return
        if self.scheduler.is_running():
            self._info("调度器正在运行", "前台宏必须独占执行")
            return
        entry = self.macro_entries[row]
        game = next((item for item in self.games if item.id == entry.get("game_id")), None)
        if game is None:
            self._info("宏关联游戏不存在", "请在游戏库恢复该游戏或删除宏")
            return
        # 弹出回放参数对话框（仅本次试运行生效，不写入宏文件）
        loop_count, speed, start_pos = self._prompt_playback_params()
        if loop_count is None:
            return  # 用户取消
        # 提交前自动激活目标游戏窗口：总控台点击后自身仍是前台，
        # 若不切换，MacroPlayer.start 的前台进程校验会因总控台进程不匹配而失败。
        activated = self._activate_target_game_window(entry.get("file", ""))
        if not activated:
            self.log_view.appendPlainText("⚠ 未找到目标游戏窗口，请手动切换到游戏窗口后再播放")
        tasks = [TaskRequest(game=game, task_name=entry.get("name", "宏"), kind="macro", macro_path=entry.get("file", ""), task_id=entry.get("id", ""), loop_count=loop_count, speed=speed, start_pos=start_pos)]
        self._prepare_run(tasks)
        self.scheduler.submit_tasks(tasks)
        self.scheduler.start()
        params_desc = f"循环{loop_count if loop_count > 0 else '∞'}、{speed}x"
        if start_pos:
            params_desc += f"、起始({start_pos[0]},{start_pos[1]})"
        self.log_view.appendPlainText(f"已提交播放宏：{entry.get('name', '宏')}（{params_desc}，请确保目标游戏窗口在前台）")

    def _activate_target_game_window(self, macro_file: str) -> bool:
        """加载宏的录制签名，查找并激活目标游戏窗口到前台。

        在提交宏播放任务前调用，避免总控台自身占据前台导致 player 前台校验失败。
        返回 True 表示成功找到并尝试激活了窗口（不代表 SetForegroundWindow 一定成功，
        但窗口已还原并提到 Z 序顶部，后续校验有较高概率通过）。
        """
        if not macro_file:
            return False
        macro_path = self.base_dir / macro_file
        try:
            macro = load_macro(macro_path)
        except Exception as exc:
            self.log_view.appendPlainText(f"加载宏签名失败：{exc}")
            return False
        handle = self.macro_service.guard.find_window(macro.meta.target)
        if not handle:
            return False
        self.macro_service.guard.bring_to_forefront(handle)
        # 给窗口切换留一点时间让系统完成焦点迁移，再提交调度
        import time as _t
        _t.sleep(0.3)
        return True

    def _prompt_playback_params(self) -> tuple[int | None, float, tuple[int, int] | None]:
        """弹出回放参数对话框，返回 (循环数, 速度, 起始坐标)；取消则循环数为 None。"""
        from app_ui.macro_editor_dialog import capture_cursor_pos
        dialog = QDialog(self)
        dialog.setWindowTitle("回放参数")
        dialog.setMinimumWidth(320)
        layout = QFormLayout(dialog)
        loop_combo = QComboBox(dialog)
        loop_combo.addItems(["1", "2", "3", "5", "10", "∞"])
        loop_combo.setEditable(True)
        layout.addRow("循环次数：", loop_combo)
        speed_combo = QComboBox(dialog)
        speed_combo.addItems(["0.5x", "1.0x", "1.5x", "2.0x", "3.0x", "5.0x"])
        speed_combo.setCurrentText("1.0x")
        layout.addRow("速度倍率：", speed_combo)
        pos_row = QHBoxLayout()
        sx_edit = QLineEdit(dialog)
        sx_edit.setPlaceholderText("X")
        sy_edit = QLineEdit(dialog)
        sy_edit.setPlaceholderText("Y")
        capture_btn = QPushButton("捕获", dialog)
        def _capture() -> None:
            x, y = capture_cursor_pos()
            sx_edit.setText(str(x))
            sy_edit.setText(str(y))
        capture_btn.clicked.connect(_capture)
        pos_row.addWidget(sx_edit)
        pos_row.addWidget(sy_edit)
        pos_row.addWidget(capture_btn)
        layout.addRow("起始坐标：", pos_row)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel, parent=dialog)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addRow(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None, 1.0, None
        # 解析循环数：∞/inf/空 → -1（无限）
        loop_text = loop_combo.currentText().strip()
        if not loop_text or loop_text in ("∞", "inf"):
            loop_count = -1
        else:
            try:
                loop_count = max(1, int(loop_text))
            except ValueError:
                loop_count = 1
        # 解析速度
        try:
            speed = float(speed_combo.currentText().replace("x", ""))
        except ValueError:
            speed = 1.0
        # 解析起始坐标
        start_pos = None
        sx, sy = sx_edit.text().strip(), sy_edit.text().strip()
        if sx and sy:
            try:
                start_pos = (int(sx), int(sy))
            except ValueError:
                start_pos = None
        return loop_count, speed, start_pos

    @safe_slot
    def toggle_macro_schedule(self) -> None:
        row = self.macros_table.currentRow()
        if row < 0 or row >= len(getattr(self, "macro_entries", [])):
            self._info("请选择宏", "请在宏库中选择一个已保存宏")
            return
        entry = self.macro_entries[row]
        config = self.service.load_all()
        for item in config["macros"]["macros"]:
            if item.get("id") == entry.get("id"):
                item["schedule_enabled"] = not bool(item.get("schedule_enabled"))
                enabled = item["schedule_enabled"]
                break
        else:
            return
        report = self.service.save_all(config)
        if report.is_healthy:
            self.reload_data()
            self._info("计划任务已更新", "宏将在“启动已选”和定时启动时执行" if enabled else "宏已从计划任务移除")

    @safe_slot
    def move_selected_macro(self, direction: int) -> None:
        row = self.macros_table.currentRow()
        if row < 0 or row >= len(getattr(self, "macro_entries", [])):
            self._info("请选择宏", "请在宏库中选择一个已保存宏")
            return
        moved = self.macro_service.move_in_sequence(self.macro_entries[row].get("id", ""), direction)
        if moved:
            self.reload_data()
        else:
            self._info("无法调整顺序", "该宏已经位于当前游戏流程的边界")

    @safe_slot
    def delete_selected_macro(self) -> None:
        """删除宏库中当前选中的宏，带二次确认。

        从配置索引移除条目并删除 .macro 文件，操作不可撤销。
        """
        row = self.macros_table.currentRow()
        if row < 0 or row >= len(getattr(self, "macro_entries", [])):
            self._info("请选择宏", "请在宏库中选择一个已保存宏")
            return
        entry = self.macro_entries[row]
        name = entry.get("name", "该宏")
        if QMessageBox.question(self, "确认删除", f"即将删除宏“{name}”，该操作不可撤销。是否继续？") != QMessageBox.StandardButton.Yes:
            return
        try:
            deleted = self.macro_service.delete_macro(entry.get("id", ""))
        except Exception as exc:
            self._info("删除失败", str(exc))
            return
        if deleted:
            self.reload_data()
            self._info("宏已删除", f"宏“{name}”已从宏库移除")
        else:
            self._info("未找到宏", "该宏可能已被删除，已刷新列表")
            self.reload_data()

    @safe_slot
    def reload_calendar(self) -> None:
        try:
            from bili_tracker import BiliTracker, ConfigManager
            tracker = BiliTracker()
            all_events = tracker.get_all_events()
            events = [event for event in all_events if not getattr(event, "calendar_hidden", False)]
            self.calendar_max_dynamics.blockSignals(True)
            self.calendar_max_dynamics.setValue(int(ConfigManager.load().get("max_dynamics", 30)))
            self.calendar_max_dynamics.blockSignals(False)
            self.calendar_game_names = {
                event.game_id: tracker.get_game_name(event.game_id) for event in events
            }
        except Exception:
            all_events = []
            events = []
            self.calendar_game_names = {}
        type_filter = self.calendar_type_filter.currentData() or ("all", "")
        view_filter = self.calendar_view_filter.currentText()
        game_ids = sorted({event.game_id for event in events})
        current_game = self.calendar_game_filter.currentData()
        current_game = current_game if current_game in game_ids else None
        self.calendar_game_filter.blockSignals(True)
        self.calendar_game_filter.clear()
        self.calendar_game_filter.addItem("全部游戏", None)
        for game_id in sorted(game_ids, key=lambda item: self.calendar_game_names.get(item, item)):
            self.calendar_game_filter.addItem(self.calendar_game_names.get(game_id, game_id), game_id)
        self.calendar_game_filter.setCurrentIndex(max(self.calendar_game_filter.findData(current_game), 0))
        self.calendar_game_filter.blockSignals(False)
        today = datetime.now().date()
        filtered = []
        for event in events:
            event_type = getattr(event, "event_type", getattr(event, "type", ""))
            if current_game and event.game_id != current_game:
                continue
            filter_kind, filter_value = type_filter
            subtype = getattr(event, "ai_subtype", None) or GanttTimeline.infer_subtype(event)
            ai_type = getattr(event, "ai_type", None)
            ai_type_aliases = {"版本更新": "version", "维护": "maintenance", "活动": "activity"}
            normalized_ai_type = ai_type_aliases.get(ai_type, ai_type)
            if filter_kind == "type" and event_type != filter_value and normalized_ai_type != filter_value:
                continue
            if filter_kind == "subtype" and subtype != filter_value:
                continue
            if view_filter == "今日" and (not event.start_time or event.start_time.date() != today):
                continue
            if view_filter == "明日" and (not event.start_time or event.start_time.date() != today + timedelta(days=1)):
                continue
            filtered.append(event)
        start = datetime.combine(self.calendar_start_date.date().toPython(), datetime.min.time())
        end = datetime.combine(self.calendar_end_date.date().toPython(), datetime.min.time())
        self.calendar_gantt.set_date_range(start, end)
        self.calendar_gantt.set_events(filtered, self.calendar_game_names)
        hidden_count = len(all_events) - len(events)
        hidden_suffix = f"（已隐藏 {hidden_count} 条）" if hidden_count else ""
        self.calendar_status_label.setText(
            f"当前显示 {len(filtered)} 条，共缓存 {len(all_events)} 条事件{hidden_suffix}"
        )
        self.calendar_event_detail.setHtml(
            "<span style='color:#8a8f98'>点击甘特图中的事件可查看详情；B 站来源链接可直接打开。</span>"
            if filtered else "<span style='color:#8a8f98'>当前筛选条件下没有可显示的日历事件。</span>"
        )

    def _hide_calendar_event(self, event: object) -> None:
        """软删除日历事件：保留 B 站原文缓存，但从日历和通知中移除。"""
        dynamic_id = str(getattr(event, "dynamic_id", ""))
        if not dynamic_id:
            return
        title = str(getattr(event, "title", "未命名事件"))
        reply = QMessageBox.question(
            self,
            "从日历隐藏事件",
            f"确定要隐藏“{title[:80]}”吗？\n\n事件原文仍会保留，但之后不再显示在甘特图或参与信息推送。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            from bili_tracker import BiliTracker
            changed = BiliTracker().set_calendar_hidden(dynamic_id, True)
            if changed:
                self.reload_calendar()
                self.log_view.appendPlainText(f"日历：已隐藏事件 {dynamic_id}，缓存仍保留")
                self._info("日历事件已隐藏", "该事件已从甘特图移除，也不会再参与信息推送。")
            else:
                self._info("日历事件未改变", "缓存中没有找到该事件，日历已刷新。")
                self.reload_calendar()
        except Exception as exc:
            QMessageBox.warning(self, "隐藏失败", f"无法更新事件状态：{exc}")

    def _show_calendar_event(self, event: object) -> None:
        start_time = getattr(event, "ai_start", None) or getattr(event, "start_time", None)
        end_time = getattr(event, "ai_end", None) or getattr(event, "end_time", None)
        event_type = getattr(event, "event_type", getattr(event, "type", "未分类"))
        game_id = str(getattr(event, "game_id", "未知游戏"))
        game_name = getattr(self, "calendar_game_names", {}).get(game_id, game_id)
        subtype = getattr(event, "ai_subtype", None) or GanttTimeline.infer_subtype(event)
        type_display = {"version": "版本", "maintenance": "维护", "activity": "活动"}.get(event_type, event_type)
        if subtype:
            type_display += f" 路 {subtype}"
        source_url = str(getattr(event, "source_url", ""))
        link = f"<a href='{html.escape(source_url, quote=True)}'>打开 B 站动态</a>" if source_url else "暂无来源链接"
        self.calendar_event_detail.setHtml(
            f"<h4 style='margin:0 0 6px 0'>{html.escape(str(getattr(event, 'title', '')))}</h4>"
            f"<p style='margin:0; line-height:1.55'>"
            f"游戏：{html.escape(game_name)}&nbsp;&nbsp; 类型：{html.escape(type_display)}&nbsp;&nbsp; 置信度：{getattr(event, 'confidence', 0):.0%}<br>"
            f"开始：{start_time.strftime('%Y-%m-%d %H:%M') if start_time else '未定'}&nbsp;&nbsp; "
            f"结束：{end_time.strftime('%Y-%m-%d %H:%M') if end_time else '未定'}<br>"
            f"来源：{link}</p>"
        )

    def save_calendar_fetch_limit(self) -> None:
        try:
            from bili_tracker import ConfigManager
            config = ConfigManager.load()
            config["max_dynamics"] = self.calendar_max_dynamics.value()
            ConfigManager.save(config)
            self.calendar_status_label.setText(f"每个游戏最多抓取 {self.calendar_max_dynamics.value()} 条动态")
        except Exception as exc:
            self.calendar_status_label.setText(f"抓取条数保存失败：{exc}")

    @safe_slot
    def analyze_calendar(self) -> None:
        self.calendar_ai_button.setEnabled(False)
        self.calendar_status_label.setText("AI 正在精炼日历事件…")
        game_id = self.calendar_game_filter.currentData()
        threading.Thread(target=self._analyze_calendar_worker, args=(game_id,), daemon=True, name="calendar-ai").start()

    def _analyze_calendar_worker(self, game_id: str | None) -> None:
        try:
            from bili_tracker import BiliTracker
            tracker = BiliTracker()
            count = tracker.ai_enrich(game_id)
            if count:
                message = f"AI 精炼完成：更新 {count} 条事件"
            else:
                message = {
                    "disabled": "AI 未启用或未配置 API Key，未执行分析",
                    "api_failed": "AI 请求失败，未写入分析结果，请检查网络和 API 配置",
                    "api_empty": "AI 返回了空结果，未标记为已分析",
                    "no_todo": "当前筛选范围内的事件已有 AI 结果",
                }.get(tracker.last_ai_status, "AI 未产生有效结果，未标记为已分析")
        except Exception as exc:
            message = "AI 分析失败：" + str(exc)
        self.calendar_ai_finished.emit(message)

    def _on_calendar_ai_finished(self, message: str) -> None:
        self.calendar_ai_button.setEnabled(True)
        self.reload_calendar()
        self.calendar_status_label.setText(message)
        self.log_view.appendPlainText("日历：" + message)
        self._info("日历 AI 分析", message)

    def sync_calendar(self, announce: bool = True) -> None:
        if self._calendar_syncing:
            if announce:
                self._info("日历正在刷新", "请等待当前后台同步完成。")
            return
        self._calendar_syncing = True
        if announce:
            self._info("正在刷新日历", "同步在后台进行，完成后会自动更新列表。")
        self.calendar_status_label.setText("正在同步 B 站动态…")
        threading.Thread(target=self._sync_calendar_worker, args=(announce,), daemon=True, name="calendar-sync").start()

    def _sync_calendar_worker(self, announce: bool) -> None:
        try:
            from bili_tracker import BiliTracker
            tracker = BiliTracker()
            events = asyncio.run(tracker.sync(force=True))
            visible_events = [event for event in events if not getattr(event, "calendar_hidden", False)]
            summary = self.calendar_notifications.push_new_event_summary(visible_events, tracker)
            config = self.service.load_all()
            tracker_state = config["state"].setdefault("bili_tracker", {})
            tracker_state["last_sync"] = datetime.now().isoformat()
            self.service.save_all(config)
            self.calendar_sync_finished.emit(f"已同步 {len(visible_events)} 条新事件：{summary}", announce)
        except Exception as exc:
            self.calendar_sync_finished.emit("同步失败：" + str(exc), announce)

    def _on_calendar_sync_finished(self, message: str, announce: bool) -> None:
        self._calendar_syncing = False
        self.reload_calendar()
        self.calendar_status_label.setText(message)
        self.log_view.appendPlainText("日历：" + message)
        if announce:
            self._info("日历刷新完成", message)

    def check_calendar_reminders(self) -> None:
        threading.Thread(target=self._calendar_reminder_worker, daemon=True, name="calendar-reminders").start()

    def _calendar_reminder_worker(self) -> None:
        try:
            from bili_tracker import BiliTracker
            message = self.calendar_notifications.push_date_reminders(BiliTracker())
        except Exception as exc:
            message = "日期提醒检查失败：" + str(exc)
        self.calendar_reminder_finished.emit(message)

    def _on_calendar_reminder_finished(self, message: str) -> None:
        self.log_view.appendPlainText("日历提醒：" + message)

    def _poll_events(self) -> None:
        self._maybe_auto_start()
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            self.log_view.appendPlainText(event.message)
            scheduler_config = self.service.load_all()["scheduler"]
            if event.game_id:
                if event.type == "task_start":
                    self.runtime_status[event.game_id] = "运行中"
                    if event.kind == "macro":
                        self.stop_play_btn.setVisible(True)
                        self.pause_play_btn.setVisible(True)
                        self.pause_play_btn.setText("暂停播放")
                elif event.type == "task_done":
                    self.runtime_status[event.game_id] = "已完成"
                elif event.type == "task_timeout":
                    self.runtime_status[event.game_id] = "超时"
                elif event.type == "log" and event.message.startswith("fail"):
                    self.runtime_status[event.game_id] = "失败"
                self._refresh_game_status_row(event.game_id)
            if event.type == "task_timeout" and scheduler_config.get("notify_script_log", True):
                try:
                    import wecom_bot
                    wecom_bot.push_timeout(
                        completed_games=event.completed_games,
                        total=event.total,
                        timeout_game=event.timeout_game or event.game_name,
                        error_lines=event.error_lines,
                        ai_diagnosis=event.ai_diagnosis,
                    )
                except Exception as exc:
                    self.log_view.appendPlainText(f"通知发送失败：{exc}")
            if event.type == "schedule_complete":
                self.overview_status.setText("调度器：空闲")
                self.stop_play_btn.setVisible(False)
                self.pause_play_btn.setVisible(False)
                if scheduler_config.get("notify_script_log", True):
                    threading.Thread(
                        target=self._push_completion_notification,
                        args=(list(event.completed_games), event.total), daemon=True, name="notify-completion",
                    ).start()
            elif event.type == "task_start":
                self.overview_status.setText(f"调度器：运行中（{event.running_count}）")

    def _push_completion_notification(self, completed_games: list[str], total: int) -> None:
        ai_summary = ""
        try:
            import ai_analyzer
            import log_scanner
            summaries = []
            for game_name in completed_games:
                game = next((item for item in self.games if item.name == game_name), None)
                if game is None:
                    continue
                summary = log_scanner.scan_task_summary(game, baseline_sizes=self._run_log_baselines.get(game.id, {}))
                if summary.get("failed"):
                    summaries.append(summary)
            if summaries:
                ai_summary = ai_analyzer.analyze_completion(summaries)
            import wecom_bot
            ok = wecom_bot.push_completion(completed_games, total, ai_summary=ai_summary)
            message = "完成报告已发送" if ok else "完成报告发送失败"
            if ai_summary:
                message += "（含 AI 异常摘要）"
        except Exception as exc:
            message = "完成报告发送失败：" + str(exc)
        self.notification_finished.emit(message)

    def _on_notification_finished(self, message: str) -> None:
        self.log_view.appendPlainText("通知：" + message)

    def _maybe_auto_start(self) -> None:
        scheduler = self.service.load_all()["scheduler"]
        schedule_time = str(scheduler.get("schedule_time", ""))
        if not scheduler.get("auto_start_all_checked") or not schedule_time or self.scheduler.is_running():
            return
        now = datetime.now()
        key = f"{now.date().isoformat()}-{schedule_time}"
        if now.strftime("%H:%M") == schedule_time and key != self._last_auto_start_key:
            self._last_auto_start_key = key
            self.start_checked()

    def _reset_daily_statuses(self) -> None:
        today = datetime.now().date().isoformat()
        if not self._last_status_reset_date:
            self._last_status_reset_date = today
            return
        if self._last_status_reset_date == today:
            return
        self._last_status_reset_date = today
        self.runtime_status.clear()
        config = self.service.load_all()
        config["state"]["status_reset_date"] = today
        self.service.save_all(config)
        self.reload_data()
        self.log_view.appendPlainText("已重置新一天的任务状态")

    def _refresh_resources(self) -> None:
        try:
            import load_monitor
            cpu = load_monitor.get_cpu_percent()
            available = load_monitor.get_available_ram_mb()
            total = load_monitor.get_total_ram_mb()
            gpu = load_monitor.get_gpu_percent()
            cpu_text = "--" if cpu is None else f"{cpu:.0f}%"
            gpu_text = "--" if gpu is None else f"{gpu:.0f}%"
            self.resource_label.setText(
                f"CPU: {cpu_text} | 内存可用: {available}/{total} MB | GPU: {gpu_text} | "
                f"运行: {self.scheduler.running_count} | 队列: {self.scheduler.pending_count}"
            )
        except Exception:
            self.resource_label.setText(f"资源监控不可用 | 运行: {self.scheduler.running_count} | 队列: {self.scheduler.pending_count}")

    def _refresh_game_status_row(self, game_id: str) -> None:
        for row, game in enumerate(self.games):
            if game.id == game_id:
                item = self.games_table.item(row, 4)
                if item:
                    item.setText(self.runtime_status.get(game_id, game.display_status()))
                if self.games_table.currentRow() == row:
                    self._show_game_detail(row, 0)
                break

    def _info(self, title: str, content: str) -> None:
        InfoBar.info(title, content, parent=self, position=InfoBarPosition.TOP, duration=3000)

    def closeEvent(self, event) -> None:
        behavior = self.service.load_all()["state"].get("close_behavior", "tray")
        if not self._quitting and behavior == "tray" and self.tray_available:
            event.ignore()
            self.hide()
            self._info("已最小化到托盘", "可从托盘菜单恢复窗口或退出")
            return
        self.tray.stop()
        event.accept()

    def _restore_from_tray(self) -> None:
        self.tray_show_requested.emit()

    def _show_window(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _quit_from_tray(self) -> None:
        self.tray_quit_requested.emit()

    def _quit_application(self) -> None:
        self._quitting = True
        self.close()

