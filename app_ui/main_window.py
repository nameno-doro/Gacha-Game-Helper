from __future__ import annotations

import html
import os
import queue
import re
import asyncio
import threading
import json
import sys
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

from PySide6.QtCore import QDate, QTimer, Qt, Signal, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QIcon, QPalette, QPixmap
from PySide6.QtWidgets import QApplication, QAbstractScrollArea, QCheckBox, QComboBox, QDateEdit, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QFrame, QGraphicsDropShadowEffect, QGridLayout, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QSizePolicy, QDoubleSpinBox, QSpinBox, QSplitter, QTabWidget, QTableWidget, QTableWidgetItem, QTextBrowser, QVBoxLayout, QWidget
from qfluentwidgets import (
    BodyLabel, CardWidget, FluentIcon, FluentWindow, InfoBar, InfoBarPosition, PrimaryPushButton,
    PushButton, SettingCardGroup, StrongBodyLabel, SwitchButton, SwitchSettingCard, TableWidget,
    TitleLabel,
)

from config_service import ConfigService
from calendar_notification_service import CalendarNotificationService
from ai_analyzer import AI_PROVIDER_PRESETS
from app_ui.crash_guard import safe_slot
from bili_qr_login import (
    BiliQrLoginCancelled,
    BiliQrLoginError,
    BiliQrLoginService,
    clear_bili_cookies,
    has_bili_cookies,
    save_bili_cookies,
)
from credential_store import CredentialStore
from discovery_service import DiscoveryCandidate, DiscoveryService
import mumu_detector
from game_library_service import GameLibraryService
from app_ui.gantt_timeline import GanttTimeline, SUBTYPE_COLORS, TYPE_LABELS
from app_ui.guide_library import ExcludedGuidesDialog, GuideCard, GuideDetailDialog
from app_ui.setting_cards import CollapsibleChannelCard, CollapsiblePanel, ControlSettingCard
from macro_engine.storage import load_macro
from macro_service import MacroService
from manual_macro_runner import ManualMacroRunner
from online_import_service import OnlineImportService, RepositoryCandidate
import script_adapters
import power_mode_controller
from scheduler import Scheduler, TaskRequest
from tray_service import TrayService, set_boot_start
from version import VERSION_LABEL


class Page(QWidget):
    def __init__(self, title: str, subtitle: str = "") -> None:
        super().__init__()
        self.setObjectName(title)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)
        layout.addWidget(TitleLabel(title, self))
        if subtitle:
            layout.addWidget(BodyLabel(subtitle, self))
        self.content = QVBoxLayout()
        layout.addLayout(self.content, 1)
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
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)
        layout.addWidget(TitleLabel(title, content_widget))
        if subtitle:
            layout.addWidget(BodyLabel(subtitle, content_widget))
        self.content = QVBoxLayout()
        self.content.setSpacing(14)
        layout.addLayout(self.content, 1)
        self.scroll_area.setWidget(content_widget)


GAME_GROUP_OPTIONS = ["mumu模拟器（并行）", "mumu模拟器（独立）", "客户端（并行）", "客户端（独立）"]


def calendar_event_blocks_scheduling(event) -> bool:
    """Return whether a calendar event should exclude a game from daily scheduling.

    The parser's low-level ``event_type`` can retain a release/update hint even
    after the calendar AI has classified the visible event as an activity.  If
    an AI classification is present, it is the user-facing source of truth;
    only fall back to the parser type when no classification is available.
    """
    preview_text = " ".join(
        str(getattr(event, field, "") or "")
        for field in ("ai_subtype", "title", "raw_text")
    ).casefold()
    # A version preview/teaser announces future content; it is not a
    # maintenance window and must not suppress the daily game script.
    if any(token in preview_text for token in ("版本前瞻", "版本预告", "version preview", "version teaser")):
        return False
    ai_type = str(getattr(event, "ai_type", "") or "").strip()
    if ai_type:
        return ai_type in ("版本更新", "维护")
    return str(getattr(event, "event_type", "") or "").strip() in ("version", "maintenance")


def should_schedule_daily_retry(
    *,
    is_daily_auto_run: bool,
    retry_enabled: bool,
    retry_used: bool,
    retry_task_count: int,
) -> bool:
    """判断本轮调度结束后是否还要再跑一轮失败重试。

    "失败/超时后自动重试"的语义是每日首轮结束后**再跑一次**，
    而不是只要还失败就无限续跑。重试轮本身必须消费掉这个预算，
    否则重试轮写入的 last_failed_tasks 会再次触发新一轮重试
    （2026-11-19 实际跑了 3 轮：08:05 → 09:06 → 09:58）。

    Args:
        is_daily_auto_run: 本轮是否为每日自动调度（手动启动不重试）。
        retry_enabled: 设置里的"失败/超时后自动重试"开关是否打开。
        retry_used: 今天的重试预算是否已被重试轮消费。
        retry_task_count: 本轮终态失败/超时任务解析出的可重试任务数。

    Returns:
        True 表示需要立即提交一轮重试，否则 False。
    """
    if not is_daily_auto_run or not retry_enabled or retry_used:
        return False
    return retry_task_count > 0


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
    # 脚本更新进度：percent（0~100，-1 表示不确定进度）+ 状态文案
    update_progress = Signal(int, str)
    calendar_reminder_finished = Signal(str)
    notification_finished = Signal(str)
    tray_show_requested = Signal()
    tray_quit_requested = Signal()
    tracking_search_finished = Signal(str, object)  # game_name, result_or_None
    code_scan_finished = Signal(str, str)
    code_sync_finished = Signal(str)
    guide_query_finished = Signal(str, object, str)
    guide_titles_ready = Signal()
    calendar_guide_search_finished = Signal(str)
    manual_launch_finished = Signal(str, bool, str)
    # 宏库手动试运行（不经过调度器）的终态：game_name, macro_name, status, detail,
    # 最后一个参数是运行体引用，用于忽略迟到的旧终态。
    manual_macro_finished = Signal(str, str, str, str, object)
    bili_qr_ready = Signal(bytes)
    bili_qr_status = Signal(str)
    bili_qr_finished = Signal(bool, str)
    # 后台 MuMu 检测线程跨线程回主线程弹窗（QTimer.singleShot 在后台线程不触发）
    mumu_config_ready = Signal(str, str, object, object, object)  # game_id, game_name, install, instances, on_configured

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
        self._active_daily_auto_run = False
        self._shutdown_scheduled = False
        self._power_mode_restore_pending = False
        self._daily_retry_tasks: list[TaskRequest] = []
        # 每日失败重试预算：记录"今天已经跑过重试轮"的日期，
        # 保证首轮失败后只重试一次，而不是无限续跑。
        self._daily_retry_used_date = ""
        self._last_calendar_trigger_date = ""
        self._last_calendar_trigger_scan_at: datetime | None = None
        self._last_status_reset_date = ""
        self._run_log_baselines: dict[str, dict] = {}
        self._manual_launch_handles: list[object] = []
        # 宏库手动试运行体：运行期间"暂停播放/停止播放"直接作用于它。
        # 它不进入调度器，因此结束后不会触发游戏/模拟器的收尾清理。
        self._manual_macro_runner: ManualMacroRunner | None = None
        self._loading_games = False
        self.runtime_status: dict[str, str] = {}
        self.version_status: dict[str, str] = {}
        self._quitting = False
        self._update_running = False
        self._calendar_syncing = False
        self._code_syncing = False
        self._bili_qr_login_running = False
        self._bili_qr_cancel_event: threading.Event | None = None
        self._bili_qr_dialog: QDialog | None = None
        self._theme_loading = True
        # 宏录制前先锁定目标窗口，避免延迟倒计时结束时误抓到总控台或其它窗口。
        self._record_target_handle: int | None = None
        self._record_target_info = None
        self._record_target_game_id = ""
        self._record_target_capture_pending = False
        self.icon_path = self._resource_path("assets/gacha-game-helper.ico")
        self.icon_png_path = self._resource_path("assets/gacha-game-helper-icon.png")
        self.setWindowIcon(QIcon(str(self.icon_path)))
        self.navigationInterface.setExpandWidth(220)
        self.navigationInterface.setMinimumExpandWidth(900)
        self.setMinimumSize(900, 520)
        self.tray = TrayService("抽卡手游助手", self._restore_from_tray, self._quit_from_tray, self.icon_png_path)
        self.games = []
        self.setWindowTitle(f"抽卡手游助手 {VERSION_LABEL}")
        self.resize(1180, 700)
        self._build_pages()
        self.stackedWidget.currentChanged.connect(self._on_current_page_changed)
        self.overview_task_combo.currentTextChanged.connect(self._sync_task_selection)
        self.games_task_combo.currentTextChanged.connect(self._sync_task_selection)
        self.calendar_sync_finished.connect(self._on_calendar_sync_finished)
        self.online_candidates_ready.connect(self._on_online_candidates_ready)
        self.online_import_progress.connect(self._on_online_import_progress)
        self.online_import_finished.connect(self._on_online_import_finished)
        self.update_check_finished.connect(self._on_update_check_finished)
        self.update_finished.connect(self._on_update_finished)
        self.update_progress.connect(self._on_update_progress)
        self.calendar_reminder_finished.connect(self._on_calendar_reminder_finished)
        self.notification_finished.connect(self._on_notification_finished)
        self.tray_show_requested.connect(self._show_window)
        self.tray_quit_requested.connect(self._quit_application)
        self.tracking_search_finished.connect(self._on_tracking_search_result)
        self.code_scan_finished.connect(self._on_code_scan_finished)
        self.code_sync_finished.connect(self._on_code_sync_finished)
        self.guide_query_finished.connect(self._on_guide_query_finished)
        self.guide_titles_ready.connect(self._reload_local_guide_candidates)
        self.calendar_guide_search_finished.connect(self._on_calendar_guide_search_finished)
        self.manual_launch_finished.connect(self._on_manual_launch_finished)
        self.manual_macro_finished.connect(self._on_manual_macro_finished)
        self.bili_qr_ready.connect(self._on_bili_qr_ready)
        self.bili_qr_status.connect(self._on_bili_qr_status)
        self.bili_qr_finished.connect(self._on_bili_qr_finished)
        self.mumu_config_ready.connect(self._on_mumu_config_ready)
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
        self.code_sync_timer = QTimer(self)
        self.code_sync_timer.timeout.connect(self.sync_codes_background)
        self.code_sync_timer.start(6 * 60 * 60 * 1000)
        QTimer.singleShot(60 * 1000, lambda: self.sync_calendar(False))
        QTimer.singleShot(90 * 1000, self.sync_codes_background)
        self.calendar_reminder_timer = QTimer(self)
        self.calendar_reminder_timer.timeout.connect(self.check_calendar_reminders)
        self.calendar_reminder_timer.start(2 * 60 * 60 * 1000)
        QTimer.singleShot(5000, self.check_calendar_reminders)
        self.status_reset_timer = QTimer(self)
        self.status_reset_timer.timeout.connect(self._reset_daily_statuses)
        self.status_reset_timer.start(60 * 1000)

    def _resource_path(self, relative: str) -> Path:
        root = Path(getattr(sys, "_MEIPASS", self.base_dir))
        return root / relative

    def _build_pages(self) -> None:
        self.overview = ScrollablePage("概览", "调度状态、系统资源与最近任务")
        overview_status_card = SectionCard("运行状态", "实时显示调度器与系统资源占用", self.overview)
        self.overview_status = BodyLabel("调度器：空闲", self.overview)
        overview_status_card.content.addWidget(self.overview_status)
        self.resource_label = BodyLabel("CPU: -- | 内存: -- | GPU: -- | 运行: 0 | 队列: 0", self.overview)
        overview_status_card.content.addWidget(self.resource_label)
        self.resource_bars = {}
        for key, label in (("cpu", "CPU"), ("ram", "内存"), ("gpu", "GPU")):
            row = QHBoxLayout()
            row.addWidget(BodyLabel(label, self.overview))
            bar = QProgressBar(self.overview)
            bar.setRange(0, 100)
            bar.setValue(0)
            bar.setTextVisible(False)
            bar.setFixedHeight(10)
            row.addWidget(bar, 1)
            value_label = BodyLabel("--", self.overview)
            value_label.hide()
            row.addWidget(value_label)
            overview_status_card.content.addLayout(row)
            self.resource_bars[key] = (bar, value_label)
        self.resource_threshold_label = BodyLabel("阈值：CPU -- | 可用内存下限 -- | GPU --", self.overview)
        overview_status_card.content.addWidget(self.resource_threshold_label)
        self.overview.content.addWidget(overview_status_card)
        disclaimer_card = SectionCard("免责声明", "使用前请确认你理解以下风险", self.overview)
        disclaimer = BodyLabel(
            "本项目属于 vibe coding 项目，请不要对项目完成度、稳定性或适用范围抱有过高预期。在线获取的脚本来自网络，项目不对脚本内容、质量或后续行为负责。使用第三方程序存在风险，由此造成的任何游戏账号损失，项目作者不承担责任。",
            self.overview,
        )
        disclaimer.setWordWrap(True)
        disclaimer_card.content.addWidget(disclaimer)
        overview_action_card = SectionCard("快捷运行", "选择公共任务；不支持时自动回退到游戏默认任务", self.overview)
        controls = QHBoxLayout()
        start = PrimaryPushButton(FluentIcon.PLAY, "调度器批量启动", self.overview)
        start.clicked.connect(self.start_checked)
        stop = PushButton(FluentIcon.CLOSE, "停止调度", self.overview)
        stop.clicked.connect(self.stop_scheduler)
        controls.addWidget(start)
        controls.addWidget(stop)
        self.overview_task_combo = QComboBox(self.overview)
        controls.insertWidget(0, self.overview_task_combo)
        for control in (self.overview_task_combo, start, stop):
            control.setFixedHeight(36)
        controls.addStretch(1)
        overview_action_card.content.addLayout(controls)
        self.overview.content.addWidget(overview_action_card)

        self.games_page = ScrollablePage("游戏库", "已发现和已导入的自动化任务")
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
        check_updates = PrimaryPushButton(FluentIcon.UPDATE, "检查更新", self.games_page)
        check_updates.clicked.connect(self.check_updates)
        add_game = PushButton(FluentIcon.ADD, "添加游戏", self.games_page)
        add_game.clicked.connect(self.add_game_without_script)
        add_tracking = PushButton(FluentIcon.CALENDAR, "仅追踪动态", self.games_page)
        add_tracking.clicked.connect(self.add_tracking_game)
        selected = PrimaryPushButton(FluentIcon.PLAY, "调度器启动选中", self.games_page)
        selected.clicked.connect(self.start_selected)
        manual_start = PushButton(FluentIcon.PLAY, "仅启动", self.games_page)
        manual_start.setToolTip("启动选中脚本，不加入调度器、日志或推送")
        manual_start.clicked.connect(self.start_selected_only)
        self.games_task_combo = QComboBox(self.games_page)
        for button in (refresh, scan, import_external, online, check_updates, add_game, add_tracking):
            button.setFixedHeight(36)
        for control in (self.games_task_combo, manual_start, selected):
            control.setFixedHeight(36)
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
        run_toolbar.addWidget(manual_start)
        run_toolbar.addWidget(selected)
        game_tools_card.content.addLayout(run_toolbar)
        self.online_progress_bar = QProgressBar(self.games_page)
        self.online_progress_bar.setRange(0, 0)
        self.online_progress_bar.setFormat("在线导入处理中…")
        self.online_progress_bar.setTextVisible(True)
        self.online_progress_bar.setVisible(False)
        game_tools_card.content.addWidget(self.online_progress_bar)
        # 脚本更新进度区：状态文案 + 进度条，更新期间可见，完成 2.5 秒后自动隐藏。
        self.update_status_label = BodyLabel("", self.games_page)
        self.update_status_label.setWordWrap(True)
        self.update_status_label.setVisible(False)
        game_tools_card.content.addWidget(self.update_status_label)
        self.update_progress_bar = QProgressBar(self.games_page)
        self.update_progress_bar.setRange(0, 0)
        self.update_progress_bar.setFormat("脚本更新中…")
        self.update_progress_bar.setTextVisible(True)
        self.update_progress_bar.setVisible(False)
        game_tools_card.content.addWidget(self.update_progress_bar)
        self.games_page.content.addWidget(game_tools_card)
        self.games_table = TableWidget(self.games_page)
        self.games_table.setColumnCount(5)
        self.games_table.setHorizontalHeaderLabels(["选择", "名称", "分组", "状态", "版本"])
        self.games_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        # Disable hover tracking so a row under the mouse cannot look like the
        # selected game or affect the launch target.
        self.games_table.setMouseTracking(False)
        self.games_table.viewport().setMouseTracking(False)
        self.games_table.setAlternatingRowColors(True)
        self.games_table.horizontalHeader().setStretchLastSection(True)
        self.games_table.itemChanged.connect(self._on_game_item_changed)
        self.games_table.itemSelectionChanged.connect(self._on_game_selection_changed)
        game_splitter = QSplitter(Qt.Orientation.Horizontal, self.games_page)
        task_panel = QFrame(game_splitter)
        task_panel.setMinimumWidth(300)
        task_layout = QVBoxLayout(task_panel)
        task_layout.setContentsMargins(0, 0, 0, 0)
        task_layout.setSpacing(8)
        task_header = QWidget(task_panel)
        task_header.setFixedHeight(32)
        task_header_layout = QHBoxLayout(task_header)
        task_header_layout.setContentsMargins(0, 0, 0, 0)
        task_header_layout.addWidget(StrongBodyLabel("任务详情", task_header))
        task_header_layout.addStretch(1)
        task_layout.addWidget(task_header)
        task_layout.addWidget(self.games_table, 1)
        game_splitter.addWidget(task_panel)
        detail_panel = QFrame(game_splitter)
        detail_panel.setMinimumWidth(300)
        detail_layout = QVBoxLayout(detail_panel)
        detail_header = QWidget(detail_panel)
        detail_header.setFixedHeight(32)
        detail_title = QHBoxLayout(detail_header)
        detail_title.setContentsMargins(0, 0, 0, 0)
        detail_title.addWidget(StrongBodyLabel("游戏详情", detail_header))
        detail_title.addStretch(1)
        detail_layout.addWidget(detail_header)
        self.game_detail_tabs = QTabWidget(detail_panel)
        detail_tab = QWidget(self.game_detail_tabs)
        detail_tab_layout = QVBoxLayout(detail_tab)
        detail_tab_layout.setContentsMargins(0, 0, 0, 0)
        self.game_detail = QPlainTextEdit(detail_tab)
        self.game_detail.setReadOnly(True)
        detail_tab_layout.addWidget(self.game_detail)
        self.game_detail_tabs.addTab(detail_tab, "总控配置")

        code_tab = QWidget(self.game_detail_tabs)
        code_tab_layout = QVBoxLayout(code_tab)
        code_tab_layout.setContentsMargins(0, 0, 0, 0)
        code_toolbar = QHBoxLayout()
        self.code_status_label = BodyLabel("兑换码：尚未读取", code_tab)
        self.code_clear_copied_button = PushButton(FluentIcon.DELETE, "一键清除", code_tab)
        self.code_clear_copied_button.setToolTip("隐藏当前游戏所有已经复制过的兑换码")
        self.code_clear_copied_button.clicked.connect(self.clear_copied_redemption_codes)
        self.code_scan_button = PrimaryPushButton(FluentIcon.SYNC, "立即扫描", code_tab)
        self.code_scan_button.clicked.connect(self.scan_selected_codes)
        code_toolbar.addWidget(self.code_status_label, 1)
        code_toolbar.addWidget(self.code_clear_copied_button)
        code_toolbar.addWidget(self.code_scan_button)
        code_tab_layout.addLayout(code_toolbar)
        self.code_table = QTableWidget(code_tab)
        self.code_table.setColumnCount(6)
        self.code_table.setHorizontalHeaderLabels(["兑换码", "操作", "状态", "有效期", "来源", "置信度"])
        self.code_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.code_table.setAlternatingRowColors(True)
        self.code_table.horizontalHeader().setStretchLastSection(True)
        code_tab_layout.addWidget(self.code_table)
        self.game_detail_tabs.addTab(code_tab, "兑换码")
        detail_layout.addWidget(self.game_detail_tabs)
        detail_actions = QVBoxLayout()
        detail_actions_row1 = QHBoxLayout()
        detail_actions_row2 = QHBoxLayout()
        record_launch = PushButton(FluentIcon.CAMERA, "录制启动宏", detail_panel)
        record_launch.clicked.connect(self.record_launch_macro)
        record_stop = PushButton(FluentIcon.CAMERA, "录制结束宏", detail_panel)
        record_stop.clicked.connect(self.record_stop_macro)
        open_folder = PushButton(FluentIcon.FOLDER, "打开目录", detail_panel)
        open_folder.setToolTip("在文件管理器中打开当前游戏脚本目录")
        open_folder.clicked.connect(self.open_selected_game_folder)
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
        for button in (open_folder, edit, move_up, move_down, remove):
            detail_actions_row1.addWidget(button)
        for button in (record_launch, record_stop, update):
            detail_actions_row2.addWidget(button)
        for button in (open_folder, edit, move_up, move_down, remove, record_launch, record_stop, update):
            button.setFixedHeight(36)
        detail_actions.addLayout(detail_actions_row1)
        detail_actions.addLayout(detail_actions_row2)
        detail_layout.addLayout(detail_actions)
        game_splitter.addWidget(detail_panel)
        game_splitter.setSizes([500, 500])
        game_splitter.setStretchFactor(0, 1)
        game_splitter.setStretchFactor(1, 1)
        game_splitter.setCollapsible(0, False)
        game_splitter.setCollapsible(1, False)
        game_splitter.setMinimumHeight(220)
        game_splitter.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        game_content_card = SectionCard(parent=self.games_page)
        game_content_card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        game_content_card.content.addWidget(game_splitter, 1)
        self.games_page.content.addWidget(game_content_card, 1)

        self.macros_page = ScrollablePage("宏库", "前台输入宏。运行前会验证目标窗口、分辨率和 DPI；窗口尺寸允许 ±10% 偏差并自动等比映射坐标；手动运行不受调度器管理，结束后不会关闭游戏。")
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
        self.abs_mode_check = SwitchButton("", self.macros_page)
        self.abs_mode_check.setOnText("")
        self.abs_mode_check.setOffText("")
        self.abs_mode_check.setChecked(True)
        self.abs_mode_check.setToolTip("勾选：坐标锁定到屏幕位置，窗口移动后可能点偏\n不勾选：坐标相对窗口客户区，窗口移动后仍可正确定位")
        self.record_move_check = SwitchButton("", self.macros_page)
        self.record_move_check.setOnText("")
        self.record_move_check.setOffText("")
        self.record_move_check.setChecked(True)
        self.record_move_check.setToolTip("不勾选时只记录按键和点击，忽略纯移动事件")
        record_settings = QHBoxLayout()
        record_settings.addWidget(QLabel("录制选项：", self.macros_page))
        record_settings.addWidget(QLabel("绝对坐标", self.macros_page))
        record_settings.addWidget(self.abs_mode_check)
        record_settings.addWidget(QLabel("记录鼠标移动", self.macros_page))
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
        self.macros_table.setMinimumHeight(180)
        macro_table_card = SectionCard("已保存宏", "选择一项后可运行、排序或切换计划状态", self.macros_page)
        macro_table_card.content.addWidget(self.macros_table)
        self.macros_page.content.addWidget(macro_table_card)

        self.calendar_page = ScrollablePage("游戏日历", "游戏事件在此查看和筛选（基于B站官号动态）")
        calendar_tools = QHBoxLayout()
        refresh_calendar = PushButton(FluentIcon.SYNC, "读取缓存", self.calendar_page)
        refresh_calendar.clicked.connect(self.reload_calendar)
        sync_calendar = PrimaryPushButton(FluentIcon.UPDATE, "后台刷新", self.calendar_page)
        sync_calendar.clicked.connect(lambda: self.sync_calendar(True))
        self.calendar_guide_button = PushButton(FluentIcon.SEARCH, "到攻略图页", self.calendar_page)
        self.calendar_guide_button.setToolTip("带入当前事件的游戏和主题，不会立即访问 B 站")
        self.calendar_guide_button.clicked.connect(self.prepare_guide_query_from_event)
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
        calendar_tools.addWidget(self.calendar_guide_button)
        calendar_tools.addWidget(self.calendar_max_dynamics)
        calendar_tools.addWidget(self.calendar_game_filter)
        calendar_tools.addWidget(self.calendar_type_filter)
        calendar_tools.addWidget(self.calendar_view_filter)
        calendar_tools.addWidget(self.calendar_start_date)
        calendar_tools.addWidget(self.calendar_end_date)
        calendar_tools.addStretch(1)
        for control in (
            refresh_calendar, sync_calendar, self.calendar_guide_button,
            self.calendar_max_dynamics, self.calendar_game_filter,
            self.calendar_type_filter, self.calendar_view_filter,
            self.calendar_start_date, self.calendar_end_date,
        ):
            control.setFixedHeight(36)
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
        # Ignore the scene's row-based size hint so the calendar can shrink to
        # the available viewport and use extra height when the window grows.
        self.calendar_gantt.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        self.calendar_gantt.setMinimumHeight(180)
        self.calendar_page.content.addWidget(self.calendar_gantt, 1)
        self.calendar_legend = BodyLabel(self.calendar_page)
        self.calendar_legend.setWordWrap(True)
        self.calendar_legend.setText("<b>颜色图例：</b>" + GanttTimeline.legend_html() + "&nbsp;&nbsp;<span style='color:#e74c3c'>|</span> 今天")
        self.calendar_page.content.addWidget(self.calendar_legend)
        self.calendar_event_detail = QTextBrowser(self.calendar_page)
        self.calendar_event_detail.setOpenExternalLinks(True)
        self.calendar_event_detail.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.calendar_event_detail.setMinimumHeight(100)
        self.calendar_event_detail.setPlaceholderText("点击甘特图中的事件可查看详情；B 站来源链接可直接打开。")
        self.calendar_page.content.addWidget(self.calendar_event_detail)

        self.guides_page = ScrollablePage("攻略图", "浏览游戏攻略图，支持B站在线查询和缓存")
        self._guide_status_filter: str | None = None
        self._guide_title_backfill_started: set[str] = set()
        self._guide_current_page = 1
        self._guide_page_size = 12
        self._guide_status_buttons: dict[str, PushButton] = {}

        guide_query_card = SectionCard(parent=self.guides_page)
        guide_query_card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        guide_query_row = QHBoxLayout()
        self.guide_query_game_combo = QComboBox(self.guides_page)
        self.guide_query_game_combo.setMinimumWidth(220)
        self.guide_query_game_combo.currentIndexChanged.connect(self._on_guide_game_changed)
        self.guide_query_character = QComboBox(self.guides_page)
        self.guide_query_character.setEditable(True)
        self.guide_query_character.setFixedWidth(220)
        self.guide_query_character.lineEdit().setPlaceholderText("角色（自动追加攻略词）")
        self.guide_query_character.currentTextChanged.connect(lambda text: self._on_guide_query_input_changed(self.guide_query_character, text))
        self.guide_query_subject = QComboBox(self.guides_page)
        self.guide_query_subject.setEditable(True)
        self.guide_query_subject.setFixedWidth(220)
        self.guide_query_subject.lineEdit().setPlaceholderText("主题（不追加攻略词）")
        self.guide_query_subject.currentTextChanged.connect(lambda text: self._on_guide_query_input_changed(self.guide_query_subject, text))
        self.guide_query_button = PrimaryPushButton(FluentIcon.SEARCH, "在线搜索攻略", self.guides_page)
        self.guide_query_button.clicked.connect(self.query_guides_manually)
        guide_query_row.addWidget(BodyLabel("游戏", self.guides_page))
        guide_query_row.addWidget(self.guide_query_game_combo)
        guide_query_row.addWidget(BodyLabel("角色", self.guides_page))
        guide_query_row.addWidget(self.guide_query_character)
        guide_query_row.addWidget(BodyLabel("主题", self.guides_page))
        guide_query_row.addWidget(self.guide_query_subject)
        guide_query_row.addStretch(1)
        guide_query_row.addWidget(self.guide_query_button)
        guide_query_card.content.addLayout(guide_query_row)
        self.guides_page.content.addWidget(guide_query_card)

        guide_result_card = SectionCard(parent=self.guides_page)
        guide_result_card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        status_row = QHBoxLayout()
        for key, label in ((None, "全部可见"), ("candidate", "待验证"), ("confirmed", "已确认"), ("failed", "抓取失败")):
            button = PushButton(label, self.guides_page)
            button.setCheckable(True)
            button.clicked.connect(lambda _checked=False, value=key: self._set_guide_status_filter(value))
            self._guide_status_buttons[str(key)] = button
            status_row.addWidget(button)
        status_row.addStretch(1)
        excluded = PushButton("查看已排除", self.guides_page)
        excluded.clicked.connect(self._show_excluded_guides)
        status_row.addWidget(excluded)
        guide_result_card.content.addLayout(status_row)
        self.guide_status_label = BodyLabel("尚未读取本地候选", self.guides_page)
        guide_result_card.content.addWidget(self.guide_status_label)
        self.guide_grid_widget = QWidget(self.guides_page)
        self.guide_grid_widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.guide_grid = QGridLayout(self.guide_grid_widget)
        self.guide_grid.setContentsMargins(0, 4, 0, 4)
        self.guide_grid.setHorizontalSpacing(12)
        self.guide_grid.setVerticalSpacing(12)
        for column in range(3):
            self.guide_grid.setColumnStretch(column, 1)
        guide_result_card.content.addWidget(self.guide_grid_widget, 1)
        self.guide_pagination = QHBoxLayout()
        self.guide_pagination.addStretch(1)
        guide_result_card.content.addLayout(self.guide_pagination)
        self.guides_page.content.addWidget(guide_result_card, 1)

        self.logs_page = Page("运行日志", "调度、宏与配置健康事件")
        log_card = SectionCard("实时日志", "仅显示本次运行期间产生的消息", self.overview)
        log_tools = QHBoxLayout()
        copy_log = PushButton(FluentIcon.COPY, "复制全部", self.overview)
        copy_log.clicked.connect(lambda: QApplication.clipboard().setText(self.log_view.toPlainText()))
        clear_log = PushButton(FluentIcon.DELETE, "清空", self.overview)
        clear_log.clicked.connect(lambda: self.log_view.clear())
        log_tools.addWidget(copy_log)
        log_tools.addWidget(clear_log)
        log_tools.addStretch(1)
        log_card.content.addLayout(log_tools)
        self.log_view = QPlainTextEdit(self.overview)
        self.log_view.setReadOnly(True)
        self.log_view.setMinimumHeight(140)
        log_card.content.addWidget(self.log_view)
        self.overview.content.addWidget(log_card)
        self.overview.content.addWidget(disclaimer_card)

        self.settings_page = ScrollablePage("设置", "调度、通知、凭据和配置健康")
        self._replace_settings_with_unified_cards()
        self.addSubInterface(self.overview, FluentIcon.HOME, "概览")
        self.addSubInterface(self.games_page, FluentIcon.GAME, "游戏库")
        self.addSubInterface(self.macros_page, FluentIcon.COMMAND_PROMPT, "宏库")
        self.addSubInterface(self.calendar_page, FluentIcon.CALENDAR, "更新日历")
        self.addSubInterface(self.guides_page, FluentIcon.PHOTO, "攻略图")
        self.addSubInterface(self.settings_page, FluentIcon.SETTING, "设置")
        return

    def _replace_settings_with_unified_cards(self) -> None:
        """Rebuild settings with one consistent card-and-control layout."""
        while self.settings_page.content.count():
            item = self.settings_page.content.takeAt(0)
            if widget := item.widget():
                widget.deleteLater()

        self.settings_sections: dict[str, CollapsiblePanel] = {}

        def add_settings_section(title: str, group: SettingCardGroup) -> CollapsiblePanel:
            panel = CollapsiblePanel(title, group, self.settings_page)
            self.settings_sections[title] = panel
            self.settings_page.content.addWidget(panel)
            return panel

        scheduler_group = SettingCardGroup("常规调度", self.settings_page)
        self.timeout_input = QSpinBox(scheduler_group)
        self.timeout_input.setRange(1, 1440)
        # 日志多久没有新增就认定脚本卡死：先截图，再把截图和 AI 诊断推给用户
        self.stall_input = QSpinBox(scheduler_group)
        self.stall_input.setRange(0, 120)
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
        self.calendar_exclude_check = SwitchSettingCard(
            FluentIcon.CALENDAR,
            "维护/版本更新时跳过",
            "日历检测到维护事件时，自动跳过对应游戏的每日定时调度；版本前瞻不会跳过",
            parent=scheduler_group,
        )
        self.retry_failed_check = SwitchSettingCard(
            FluentIcon.SYNC,
            "失败/超时后自动重试",
            "每日首次调度结束后，再运行上一轮失败或超时的游戏脚本一次",
            parent=scheduler_group,
        )
        self.shutdown_after_schedule_check = SwitchSettingCard(
            FluentIcon.CLOSE,
            "自动调度完成后关机",
            "每日自动调度全部成功完成后，延迟 60 秒关机；失败、超时或手动停止不会关机",
            parent=scheduler_group,
        )
        self.mechrevo_power_mode_check = SwitchSettingCard(
            FluentIcon.SPEED_HIGH,
            "调度器控制电脑功率模式",
            "仅针对机械革命：调度开始前切换到游戏模式，全部任务结束后恢复办公模式；其他电脑或切换失败不会影响调度",
            parent=scheduler_group,
        )
        scheduler_group.addSettingCard(ControlSettingCard(FluentIcon.SETTING, "脚本超时（分钟）", "单个脚本允许的最长运行时间", self.timeout_input, scheduler_group))
        scheduler_group.addSettingCard(ControlSettingCard(
            FluentIcon.SYNC,
            "无响应判定（分钟）",
            "脚本日志这么久没有新增就认为卡死：先截图，再终结脚本并推送截图与 AI 诊断；设为 0 关闭该检测",
            self.stall_input,
            scheduler_group,
        ))
        scheduler_group.addSettingCard(ControlSettingCard(FluentIcon.SETTING, "最大并发（任务数）", "同时运行的脚本任务数量", self.concurrent_input, scheduler_group))
        scheduler_group.addSettingCard(ControlSettingCard(FluentIcon.CALENDAR, "每日自启动时间", "关闭每日自动启动开关则不会触发", schedule_time_widget, scheduler_group))
        scheduler_group.addSettingCard(self.auto_start_check)
        scheduler_group.addSettingCard(self.calendar_exclude_check)
        scheduler_group.addSettingCard(self.retry_failed_check)
        scheduler_group.addSettingCard(self.shutdown_after_schedule_check)
        scheduler_group.addSettingCard(self.mechrevo_power_mode_check)
        add_settings_section("常规调度", scheduler_group)

        proxy_group = SettingCardGroup("代理设置", self.settings_page)
        self.proxy_start_command_input = QLineEdit(proxy_group)
        self.proxy_start_command_input.setPlaceholderText("例如：代理程序.exe --start")
        self.proxy_stop_command_input = QLineEdit(proxy_group)
        self.proxy_stop_command_input.setPlaceholderText("例如：代理程序.exe --stop")
        proxy_group.addSettingCard(ControlSettingCard(
            FluentIcon.SETTING,
            "代理启动命令",
            "启用游戏详情中的代理开关后执行；没有命令行接口可留空",
            self.proxy_start_command_input,
            proxy_group,
        ))
        proxy_group.addSettingCard(ControlSettingCard(
            FluentIcon.SETTING,
            "代理关闭命令",
            "脚本完成、失败或超时后执行；没有命令行接口可留空",
            self.proxy_stop_command_input,
            proxy_group,
        ))
        add_settings_section("代理设置", proxy_group)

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
        add_settings_section("高级调度阈值", advanced_group)

        notify_group = SettingCardGroup("通知与 AI", self.settings_page)
        self.notify_script_check = SwitchSettingCard(FluentIcon.DOCUMENT, "脚本运行通知", "推送脚本完成、失败和超时日志", parent=notify_group)
        self.notify_calendar_check = SwitchSettingCard(FluentIcon.CALENDAR, "日历更新通知", "仅推送尚未通知过的更新事件", parent=notify_group)
        self.ai_enabled_check = SwitchSettingCard(FluentIcon.INFO, "启用 AI 分析", "分析脚本异常日志和日历内容", parent=notify_group)
        self.ai_provider_input = QComboBox(notify_group)
        self.ai_provider_input.addItems(list(AI_PROVIDER_PRESETS))
        self.ai_model_input = QComboBox(notify_group)
        self.ai_provider_input.currentTextChanged.connect(self._on_ai_provider_changed)
        self.ai_key_input = QLineEdit(notify_group)
        self.ai_key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.ai_key_input.setPlaceholderText("当前 AI 供应商 API Key")

        # Each domestic channel owns one visible switch.  Credentials are
        # separate setting-card rows so they remain usable at narrow widths.
        self.notification_channel_checks: dict[str, SwitchSettingCard] = {}
        channel_specs = [
            ("wecom", "企业微信", "推送脚本结果和日历更新"),
            ("dingtalk", "钉钉", "机器人 Webhook，支持加签"),
            ("feishu", "飞书", "机器人 Webhook，支持签名模式"),
            ("wxpusher", "WxPusher", "AppToken + UID 或 SPT"),
            ("serverchan", "Server酱", "SendKey 推送"),
            ("qmsg", "Qmsg", "服务地址、Key、QQ 用户和机器人 QQ"),
            ("email", "QQ/163 邮箱", "授权码发送；SMTP 仅作为底层传输"),
        ]
        for channel, title, description in channel_specs:
            switch = SwitchSettingCard(FluentIcon.SYNC, title, description)
            self.notification_channel_checks[channel] = switch

        self.notification_credential_fields: dict[str, QLineEdit] = {}
        self.notification_credential_cards: dict[str, ControlSettingCard] = {}
        def add_credential(key: str, title: str, description: str, placeholder: str, *, password: bool = True) -> QLineEdit:
            field = QLineEdit(notify_group)
            field.setEchoMode(QLineEdit.EchoMode.Password if password else QLineEdit.EchoMode.Normal)
            field.setPlaceholderText(placeholder)
            self.notification_credential_fields[key] = field
            self.notification_credential_cards[key] = ControlSettingCard(
                FluentIcon.DOCUMENT, title, description, field, notify_group
            )
            return field

        self.wecom_input = add_credential(
            "wecom_webhook", "企业微信 Webhook", "企业微信机器人地址；仅保存到 Windows 凭据管理器", "企业微信机器人 Webhook"
        )
        add_credential("dingtalk_token", "钉钉 Token", "机器人 access_token；仅保存到 Windows 凭据管理器", "钉钉机器人 Token")
        add_credential("dingtalk_secret", "钉钉加签 Secret", "启用机器人加签时填写", "钉钉加签 Secret")
        add_credential("feishu_webhook", "飞书 Webhook", "飞书机器人地址；仅保存到 Windows 凭据管理器", "飞书机器人 Webhook")
        add_credential("feishu_secret", "飞书签名 Secret", "飞书机器人启用签名模式时填写", "飞书签名 Secret")
        add_credential("wxpusher_app_token", "WxPusher AppToken", "普通推送模式使用", "WxPusher AppToken")
        add_credential("wxpusher_uids", "WxPusher UID", "多个 UID 用逗号分隔", "UID1,UID2", password=False)
        add_credential("wxpusher_spt", "WxPusher SPT", "简易推送模式；填写后优先使用 SPT", "WxPusher SPT")
        add_credential("serverchan_sendkey", "Server酱 SendKey", "仅保存到 Windows 凭据管理器", "SendKey")
        add_credential("qmsg_server", "Qmsg 服务地址", "默认 https://qmsg.zendee.cn", "Qmsg 服务地址", password=False)
        add_credential("qmsg_key", "Qmsg Key", "Qmsg 接口 Key", "Qmsg Key")
        add_credential("qmsg_qq", "Qmsg QQ 用户", "接收消息的 QQ 号码", "QQ 号码", password=False)
        add_credential("qmsg_bot_qq", "Qmsg 机器人 QQ", "可选机器人 QQ 号码", "机器人 QQ 号码", password=False)
        add_credential("email_account", "QQ/163 邮箱", "邮箱账号；按域名自动选择 SMTP", "例如 user@qq.com", password=False)
        add_credential("email_to", "邮件接收地址", "留空则发送给邮箱账号自身", "接收地址（可选）", password=False)
        add_credential("email_authorization_code", "邮箱授权码", "QQ/163 邮箱授权码，不是登录密码", "邮箱授权码")
        add_credential("smtp_host", "SMTP 主机", "可选；QQ/163 留空自动匹配", "smtp.qq.com（可选）", password=False)
        add_credential("smtp_port", "SMTP 端口", "465 使用 SSL，587 使用 STARTTLS", "465 或 587", password=False)
        add_credential("smtp_ssl", "SMTP SSL", "可选，填 1/0；默认按端口判断", "1 或 0", password=False)
        add_credential("smtp_starttls", "SMTP STARTTLS", "可选，填 1/0；587 默认启用", "1 或 0", password=False)

        channel_credentials = {
            "wecom": ["wecom_webhook"],
            "dingtalk": ["dingtalk_token", "dingtalk_secret"],
            "feishu": ["feishu_webhook", "feishu_secret"],
            "wxpusher": ["wxpusher_app_token", "wxpusher_uids", "wxpusher_spt"],
            "serverchan": ["serverchan_sendkey"],
            "qmsg": ["qmsg_server", "qmsg_key", "qmsg_qq", "qmsg_bot_qq"],
            "email": [
                "email_account", "email_to", "email_authorization_code",
                "smtp_host", "smtp_port", "smtp_ssl", "smtp_starttls",
            ],
        }
        notify_group.addSettingCard(self.notify_script_check)
        notify_group.addSettingCard(self.notify_calendar_check)
        notify_group.addSettingCard(self.ai_enabled_check)
        self.notification_channel_panels: dict[str, CollapsibleChannelCard] = {}
        for channel, *_ in channel_specs:
            panel = CollapsibleChannelCard(
                self.notification_channel_checks[channel],
                [self.notification_credential_cards[key] for key in channel_credentials[channel]],
                notify_group,
            )
            self.notification_channel_panels[channel] = panel
            notify_group.addSettingCard(panel)
        notify_group.addSettingCard(ControlSettingCard(FluentIcon.INFO, "AI 供应商", "选择供应商后，模型下拉框会自动更新；Base URL 使用内置预设", self.ai_provider_input, notify_group))
        notify_group.addSettingCard(ControlSettingCard(FluentIcon.INFO, "AI 模型", "按供应商选择可用模型规格", self.ai_model_input, notify_group))
        notify_group.addSettingCard(ControlSettingCard(FluentIcon.INFO, "AI API Key", "当前 AI 供应商 API Key；仅保存到 Windows 凭据管理器", self.ai_key_input, notify_group))
        save_credentials = PrimaryPushButton(FluentIcon.SAVE, "保存凭据", notify_group)
        save_credentials.clicked.connect(self.save_credentials)
        notify_group.addSettingCard(ControlSettingCard(FluentIcon.SAVE, "保存敏感凭据", "凭据不会写入 JSON 配置文件", save_credentials, notify_group))
        add_settings_section("通知与 AI", notify_group)

        code_discovery_group = SettingCardGroup("兑换码抓取", self.settings_page)
        self.bili_codes_enabled = SwitchSettingCard(FluentIcon.SYNC, "启用兑换码抓取", "扫描官号动态和 B 站全站搜索；不读取官号投稿列表", parent=code_discovery_group)
        self.bili_codes_search_pages = QSpinBox(code_discovery_group)
        self.bili_codes_search_pages.setRange(1, 3)
        self.bili_codes_comment_pages = QSpinBox(code_discovery_group)
        self.bili_codes_comment_pages.setRange(1, 20)
        self.bili_codes_comment_posts = QSpinBox(code_discovery_group)
        self.bili_codes_comment_posts.setRange(0, 50)
        self.bili_codes_interval = QSpinBox(code_discovery_group)
        self.bili_codes_interval.setRange(2000, 60000)
        self.bili_codes_interval.setSuffix(" ms")

        login_controls = QWidget(code_discovery_group)
        login_controls_layout = QHBoxLayout(login_controls)
        login_controls_layout.setContentsMargins(0, 0, 0, 0)
        login_controls_layout.setSpacing(6)
        self.bili_qr_login_button = PrimaryPushButton("扫码登录", login_controls)
        self.bili_qr_login_button.clicked.connect(self.start_bili_qr_login)
        self.bili_clear_login_button = PushButton("清除登录", login_controls)
        self.bili_clear_login_button.clicked.connect(self.clear_bili_login)
        login_controls_layout.addWidget(self.bili_qr_login_button)
        login_controls_layout.addWidget(self.bili_clear_login_button)
        self.bili_login_status_label = BodyLabel("", code_discovery_group)
        self.bili_login_status_label.setWordWrap(True)

        cookie_fields_panel = QWidget(code_discovery_group)
        cookie_fields_layout = QVBoxLayout(cookie_fields_panel)
        cookie_fields_layout.setContentsMargins(0, 0, 0, 0)
        cookie_fields_layout.setSpacing(6)
        self.bili_cookie_fields: dict[str, QLineEdit] = {}
        for cookie_name in ("SESSDATA", "bili_jct", "buvid3", "buvid4", "DedeUserID", "ac_time_value"):
            field = QLineEdit(cookie_fields_panel)
            field.setEchoMode(QLineEdit.EchoMode.Password)
            field.setPlaceholderText("粘贴等号后面的 Cookie 值")
            card = ControlSettingCard(
                FluentIcon.INFO,
                f"B 站 Cookie：{cookie_name}",
                "仅保存到 Windows Credential Manager，不写入 JSON",
                field,
                cookie_fields_panel,
            )
            cookie_fields_layout.addWidget(card)
            self.bili_cookie_fields[cookie_name] = field
        manual_cookie_actions = QWidget(cookie_fields_panel)
        manual_cookie_actions_layout = QHBoxLayout(manual_cookie_actions)
        manual_cookie_actions_layout.setContentsMargins(8, 4, 8, 4)
        save_bili_credentials = PrimaryPushButton(FluentIcon.SAVE, "保存手动凭据", manual_cookie_actions)
        save_bili_credentials.clicked.connect(self.save_bili_credentials)
        bili_cookie_help = PushButton(FluentIcon.INFO, "获取步骤说明", manual_cookie_actions)
        bili_cookie_help.clicked.connect(self.show_bili_cookie_help)
        manual_cookie_actions_layout.addStretch(1)
        manual_cookie_actions_layout.addWidget(bili_cookie_help)
        manual_cookie_actions_layout.addWidget(save_bili_credentials)
        cookie_fields_layout.addWidget(manual_cookie_actions)
        self.bili_cookie_panel = CollapsiblePanel(
            "高级手动填写 B 站 Cookie",
            cookie_fields_panel,
            code_discovery_group,
        )
        code_discovery_group.addSettingCard(self.bili_codes_enabled)
        code_discovery_group.addSettingCard(ControlSettingCard(FluentIcon.SEARCH, "搜索页数", "默认 1 页；2～3 页用于可选深度搜索", self.bili_codes_search_pages, code_discovery_group))
        code_discovery_group.addSettingCard(ControlSettingCard(FluentIcon.DOCUMENT, "评论页数", "仅在正文命中兑换相关内容后读取评论", self.bili_codes_comment_pages, code_discovery_group))
        code_discovery_group.addSettingCard(ControlSettingCard(FluentIcon.DOCUMENT, "评论来源上限", "每次扫描最多读取多少条动态或搜索结果的评论；设为 0 可关闭评论抓取", self.bili_codes_comment_posts, code_discovery_group))
        code_discovery_group.addSettingCard(ControlSettingCard(FluentIcon.SYNC, "请求间隔", "请求间隔越短越容易触发 B 站风控", self.bili_codes_interval, code_discovery_group))
        code_discovery_group.addSettingCard(ControlSettingCard(FluentIcon.SYNC, "B 站账号登录", "使用手机 B 站扫码确认，Cookie 将自动安全保存", login_controls, code_discovery_group))
        code_discovery_group.addSettingCard(ControlSettingCard(FluentIcon.INFO, "登录状态", "这里只显示是否保存凭据，不会显示 Cookie 内容", self.bili_login_status_label, code_discovery_group))
        code_discovery_group.addSettingCard(self.bili_cookie_panel)
        self._refresh_bili_login_status()
        add_settings_section("兑换码抓取", code_discovery_group)

        guide_discovery_group = SettingCardGroup("攻略图抓取", self.settings_page)
        self.bili_guides_enabled = SwitchSettingCard(FluentIcon.SEARCH, "启用攻略图抓取", "读取优先账号动态和 B 站全站搜索；不读取账号投稿列表", parent=guide_discovery_group)
        self.bili_guides_frame_fallback = SwitchSettingCard(FluentIcon.INFO, "允许视频抽帧兜底", "直接图片不可用时才尝试首尾抽帧，可能产生不准确候选", parent=guide_discovery_group)
        self.bili_guides_search_pages = QSpinBox(guide_discovery_group)
        self.bili_guides_search_pages.setRange(1, 20)
        self.bili_guides_comment_pages = QSpinBox(guide_discovery_group)
        self.bili_guides_comment_pages.setRange(1, 20)
        self.bili_guides_comment_posts = QSpinBox(guide_discovery_group)
        self.bili_guides_comment_posts.setRange(0, 50)
        self.bili_guides_max_images = QSpinBox(guide_discovery_group)
        self.bili_guides_max_images.setRange(1, 50)
        self.bili_guides_max_images.setSuffix(" 张")
        self.bili_guides_cache_max = QSpinBox(guide_discovery_group)
        self.bili_guides_cache_max.setRange(16, 10240)
        self.bili_guides_cache_max.setSuffix(" MB")
        self.bili_guides_cache_ttl = QSpinBox(guide_discovery_group)
        self.bili_guides_cache_ttl.setRange(1, 3650)
        self.bili_guides_cache_ttl.setSuffix(" 天")
        guide_discovery_group.addSettingCard(self.bili_guides_enabled)
        guide_discovery_group.addSettingCard(self.bili_guides_frame_fallback)
        guide_discovery_group.addSettingCard(ControlSettingCard(FluentIcon.SEARCH, "搜索页数", "每条攻略查询最多读取的 B 站搜索页数", self.bili_guides_search_pages, guide_discovery_group))
        guide_discovery_group.addSettingCard(ControlSettingCard(FluentIcon.DOCUMENT, "评论页数", "命中攻略内容后，每个来源最多读取的评论页数", self.bili_guides_comment_pages, guide_discovery_group))
        guide_discovery_group.addSettingCard(ControlSettingCard(FluentIcon.DOCUMENT, "评论来源上限", "每次查找最多读取多少条动态或搜索结果的评论；设为 0 可关闭评论抓取", self.bili_guides_comment_posts, guide_discovery_group))
        guide_discovery_group.addSettingCard(ControlSettingCard(FluentIcon.PHOTO, "攻略图数量上限", "累计到此数量后停止后续搜索和评论抓取；默认 4 张", self.bili_guides_max_images, guide_discovery_group))
        guide_discovery_group.addSettingCard(ControlSettingCard(FluentIcon.FOLDER, "预览缓存上限", "仅缓存本地预览；来源链接和候选元数据会保留", self.bili_guides_cache_max, guide_discovery_group))
        guide_discovery_group.addSettingCard(ControlSettingCard(FluentIcon.DELETE, "缓存保留时间", "用于后续清理未确认的媒体预览", self.bili_guides_cache_ttl, guide_discovery_group))
        add_settings_section("攻略图抓取", guide_discovery_group)

        appearance_group = SettingCardGroup("项目视觉", self.settings_page)
        self.theme_mode_combo = QComboBox(appearance_group)
        self.theme_mode_combo.addItems(["深色", "浅色"])
        self.theme_mode_combo.currentTextChanged.connect(self._on_theme_mode_changed)
        appearance_group.addSettingCard(
            ControlSettingCard(
                FluentIcon.BRUSH,
                "项目视觉",
                "选择项目整体使用的浅色或深色界面",
                self.theme_mode_combo,
                appearance_group,
            )
        )
        add_settings_section("项目视觉", appearance_group)

        background_group = SettingCardGroup("后台运行", self.settings_page)
        self.close_behavior_combo = QComboBox(background_group)
        self.close_behavior_combo.addItem("最小化到托盘", "tray")
        self.close_behavior_combo.addItem("直接退出", "quit")
        self.boot_start_check = SwitchSettingCard(FluentIcon.PLAY, "Windows 开机自动启动", "使用当前启动器在登录后打开总控", parent=background_group)
        self.tray_status_label = BodyLabel("正在检测", background_group)
        background_group.addSettingCard(ControlSettingCard(FluentIcon.CLOSE, "关闭窗口时", "默认保留在系统托盘，以继续日历提醒", self.close_behavior_combo, background_group))
        background_group.addSettingCard(self.boot_start_check)
        background_group.addSettingCard(ControlSettingCard(FluentIcon.INFO, "托盘状态", "托盘菜单提供显示窗口和退出", self.tray_status_label, background_group))
        add_settings_section("后台运行", background_group)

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
        add_settings_section("配置维护", maintenance_group)

        # ── 关于与更新 ────────────────────────────
        about_group = SettingCardGroup("关于与更新", self.settings_page)
        self.version_label = BodyLabel(VERSION_LABEL, about_group)
        check_app_update = PushButton(FluentIcon.UPDATE, "检查应用更新", about_group)
        check_app_update.clicked.connect(self._check_app_update)
        about_group.addSettingCard(ControlSettingCard(FluentIcon.INFO, "当前版本", f"gacha-game-helper {VERSION_LABEL}", self.version_label, about_group))
        about_group.addSettingCard(ControlSettingCard(FluentIcon.UPDATE, "应用更新", "从 GitHub 检查新版本并自动更新", check_app_update, about_group))
        add_settings_section("关于与更新", about_group)

    @safe_slot
    def reload_data(self) -> None:
        config = self.service.load_all()
        # games.json 可能带 dataclass 不认识的字段（例如 registry 的
        # post_import_advice）。直接 **item 会抛 TypeError 让整个游戏库加载失败，
        # 因此这里先按 GameEntry 字段白名单过滤。
        from launcher import game_entry_kwargs

        self.games = sorted(
            (self.game_factory(**game_entry_kwargs(self.game_factory, item)) for item in config["games"]),
            key=lambda game: game.daily_order,
        )
        self.version_status = {
            game.id: self._format_script_version(game)
            for game in self.games
        }
        checked_ids = self.library.checked_ids()
        self._loading_games = True
        self.games_table.setRowCount(len(self.games))
        for row, game in enumerate(self.games):
            checked = QTableWidgetItem()
            checked.setFlags(checked.flags() | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            checked.setCheckState(Qt.CheckState.Checked if game.id in checked_ids else Qt.CheckState.Unchecked)
            checked.setData(Qt.ItemDataRole.UserRole, game.id)
            self.games_table.setItem(row, 0, checked)
            values = [game.name, self.runtime_status.get(game.id, game.display_status()), self.version_status.get(game.id, "-")]
            # 列顺序：0选择 1名称 2分组(下拉框) 3状态 4版本
            for col_idx, value in zip([1, 3, 4], values):
                self.games_table.setItem(row, col_idx, QTableWidgetItem(str(value)))
            group_combo = NoWheelComboBox(self.games_table)
            group_combo.addItems(GAME_GROUP_OPTIONS)
            group_combo.setCurrentText(game.concurrent_group)
            group_combo.setAutoFillBackground(False)
            group_combo.setStyleSheet(
                "NoWheelComboBox { background: transparent; border: none; }"
                "NoWheelComboBox::drop-down { border: none; }"
            )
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
        current_row = self._selected_game_row()
        if current_row < 0 and self.games:
            current_row = 0
            self.games_table.setCurrentCell(0, 1)
            self.games_table.selectRow(0)
        if 0 <= current_row < len(self.games):
            self._show_game_detail(current_row, self.games_table.currentColumn())
        else:
            self._show_game_detail(-1, 0)

    @staticmethod
    def _format_script_version(game: object) -> str:
        """Format persisted script-version metadata for the game-library column.

        已禁用或仅追踪的动态游戏不参与调度，也不显示版本更新提示，
        避免用户看到一堆用不到的脚本在喊「可更新」。
        """
        if not getattr(game, "enabled", True) or getattr(game, "tracking_only", False):
            return "-"
        current = str(getattr(game, "script_version", "") or "").strip()
        latest = str(getattr(game, "script_latest_version", "") or "").strip()
        status = str(getattr(game, "script_version_status", "") or "").strip()
        if status == "outdated":
            return f"可更新 {current or '?'} -> {latest or '?'}"
        if status == "latest":
            return current or latest or "最新"
        if status == "error":
            return f"{current}（检查失败）" if current else "检查失败"
        if status == "skipped":
            return "-"
        return current or "-"

    def _update_game_group(self, game_id: str, value: str) -> None:
        if self._loading_games:
            return
        self.library.update_game(game_id, {"concurrent_group": value})
        old_pre_launch = ""
        for game in self.games:
            if game.id == game_id:
                old_pre_launch = getattr(game, "mumu_pre_launch", "") or game.pre_launch
                game.concurrent_group = value
                break
        self._show_game_detail(self._selected_game_row(), 2)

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
        # 跨线程回到主线程弹窗：Signal 是线程安全的，QTimer.singleShot 在后台线程不触发
        self.mumu_config_ready.emit(game_id, game_name, install, instances, None)

    @safe_slot
    def start_checked(self, excluded_game_ids: set[str] | None = None,
                      excluded_events: dict[str, str] | None = None,
                      send_start_notification: bool = True,
                      is_daily_auto: bool = False) -> None:
        """启动所有已勾选游戏的任务。

        Args:
            excluded_game_ids: 每日自动调度时被日历事件排除的游戏 ID 集合。
            excluded_events: game_id → event_title 映射，用于通知中说明排除原因。
            send_start_notification: 是否发送本次调度的待运行清单。
            is_daily_auto: 是否为每日自动调度首轮，用于首轮结束后的失败重试。
        """
        if self.scheduler.is_running():
            self._info("调度器正在运行", "请先停止当前任务")
            return
        requested = self.overview_task_combo.currentText() or "使用游戏默认任务"
        checked_ids = self.library.checked_ids()
        exclude_set = excluded_game_ids or set()
        event_map = excluded_events or {}
        excluded_info: list[dict[str, str]] = []
        tasks = []
        for game in self.games:
            if game.id not in checked_ids or not game.enabled or game.tracking_only or not game.launch_file:
                continue
            if game.id in exclude_set:
                excluded_info.append({
                    "game_name": game.name,
                    "event_title": event_map.get(game.id, ""),
                })
                continue
            task_name, fallback = self.library.resolve_task(game, requested)
            if fallback:
                self.log_view.appendPlainText(f"{game.name} 不支持任务“{requested}”，已使用默认任务“{task_name}”")
            tasks.append(TaskRequest(game=game, task_name=task_name))
        games_by_id = {game.id: game for game in self.games}
        tasks.extend(self.macro_service.scheduled_task_requests({
            game_id: game for game_id, game in games_by_id.items() if game.enabled and game_id in checked_ids and game_id not in exclude_set
        }))
        if excluded_info:
            names = "、".join(item["game_name"] for item in excluded_info)
            self.log_view.appendPlainText(f"⏭️ 因日历事件跳过 {len(excluded_info)} 个游戏：{names}")
            self._info("已跳过维护/更新游戏", f"跳过 {len(excluded_info)} 个：{names}")
        if not tasks:
            self._info("没有可运行任务", "请先在游戏库导入游戏或完成首次扫描")
            return
        self._prepare_run(tasks, excluded_info=excluded_info if excluded_info else None)
        if not self._begin_run_with_power_mode(tasks):
            self._info("调度器忙碌", "已有调度任务正在提交或运行")
            return
        self._active_daily_auto_run = is_daily_auto
        if send_start_notification and self.service.load_all()["scheduler"].get("notify_script_log", True):
            self._notify_scheduler_start(tasks, excluded_info or None)
        self.overview_status.setText(f"调度器：运行中（{len(tasks)} 个任务）")

    @safe_slot
    def start_selected(self) -> None:
        """启动游戏库中当前选中行的游戏任务。

        @safe_slot 自动捕获异常并写入日志面板和 crash.log，
        避免 pythonw 无控制台下槽函数异常被静默吞掉。
        """
        self.log_view.appendPlainText("[启动选中] 按钮已触发，开始处理…")
        row = self._selected_game_row()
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
        if not game.launch_file and not getattr(game, "adapter_id", "") and not getattr(game, "task_mode", ""):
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
        if not self._begin_run_with_power_mode(tasks):
            self._info("调度器忙碌", "已有调度任务正在提交或运行")
            return
        self._notify_scheduler_start(tasks)
        self.log_view.appendPlainText(f"已提交启动：{game.name} / {task_name}")

    @safe_slot
    def start_selected_only(self) -> None:
        """Start the selected script without entering the Scheduler."""
        row = self._selected_game_row()
        if row < 0 or row >= len(self.games):
            self._info("未选择游戏", "请先在游戏库中选择一个可运行的游戏")
            return
        game = self.games[row]
        if not game.enabled:
            self._info("游戏未启用", f"{game.name} 已禁用，无法启动")
            return
        if game.tracking_only:
            self._info("仅追踪动态", f"{game.name} 不包含可运行任务")
            return
        if not game.launch_file and not getattr(game, "adapter_id", "") and not getattr(game, "task_mode", ""):
            self._info("启动配置不完整", "请先编辑游戏并填写启动文件")
            return
        task_name, fallback = self.library.resolve_task(game, self.games_task_combo.currentText())
        if fallback:
            task_name = task_name or getattr(game, "default_task", "") or ""
        threading.Thread(
            target=self._start_selected_only_worker,
            args=(game, task_name),
            daemon=True,
            name="manual-script-launch",
        ).start()

    def _start_selected_only_worker(self, game, task_name: str) -> None:
        try:
            from task_runtime import ProcessTaskHandle
            mumu_pre_launch = str(getattr(game, "mumu_pre_launch", "") or "").strip()
            handle = ProcessTaskHandle(
                game,
                task_name,
                pre_launch_override=mumu_pre_launch or None,
            )
            started, message = handle.start()
            if started:
                # Keep the runtime object alive, but deliberately do not poll
                # or terminate it: this launch is outside Scheduler control.
                self._manual_launch_handles.append(handle)
            self.manual_launch_finished.emit(game.name, started, message)
        except Exception as exc:
            self.manual_launch_finished.emit(game.name, False, f"启动异常: {exc}")

    def _on_manual_launch_finished(self, game_name: str, ok: bool, message: str) -> None:
        if ok:
            self._info("脚本已启动", f"{game_name} 已启动（不受调度器管理）")
        else:
            self._info("脚本启动失败", f"{game_name}: {message}")

    def _prepare_run(self, tasks: list[TaskRequest], excluded_info: list[dict[str, str]] | None = None) -> None:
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
        # Scheduler-start notification, when requested, is sent after
        # begin_run() accepts the task list. The standalone "仅启动" path
        # never calls this helper.

    def _notify_scheduler_start(
        self,
        tasks: list[TaskRequest],
        excluded_info: list[dict[str, str]] | None = None,
    ) -> None:
        if not self.service.load_all()["scheduler"].get("notify_script_log", True):
            return
        names = "、".join(dict.fromkeys(task.game.name for task in tasks))
        threading.Thread(
            target=self._push_start_notification,
            args=(len(tasks), names, excluded_info),
            daemon=True,
            name="notify-scheduler-start",
        ).start()

    def _push_start_notification(self, total: int, names: str, excluded_info: list[dict[str, str]] | None = None) -> None:
        try:
            import wecom_bot
            if excluded_info:
                ok = wecom_bot.push_start_with_exclusions(total, names, excluded_info)
            else:
                ok = wecom_bot.push_start(total, names)
            detail = wecom_bot.last_notification_failure()
            self.notification_finished.emit(
                "启动通知已发送" if ok else "启动通知发送失败" + (f"：{detail}" if detail else "")
            )
        except Exception as exc:
            self.notification_finished.emit("启动通知发送失败：" + str(exc))

    @safe_slot
    def stop_scheduler(self) -> None:
        self.scheduler.stop()

    def _begin_run_with_power_mode(self, tasks: list[TaskRequest]) -> bool:
        """Switch before the scheduler thread starts and roll back on rejection."""
        # 前台宏独占输入流：宏库手动试运行还没结束时不再接受调度任务，
        # 否则调度器里的脚本会和手动宏抢键盘鼠标。
        if self._manual_macro_playback_busy():
            self.log_view.appendPlainText("宏库手动试运行仍在播放，已拒绝本次调度提交")
            return False
        restore_was_pending = self._power_mode_restore_pending
        self._activate_scheduler_power_mode()
        try:
            accepted = self.scheduler.begin_run(tasks)
        except Exception:
            if not restore_was_pending:
                self._restore_scheduler_power_mode()
            raise
        if not accepted and not restore_was_pending:
            self._restore_scheduler_power_mode()
        return accepted

    def _activate_scheduler_power_mode(self) -> None:
        """Best-effort Mechrevo game mode; never blocks task submission."""
        if self._power_mode_restore_pending:
            return
        config = self.service.load_all().get("scheduler", {})
        if not config.get("mechrevo_power_mode_enabled", False):
            return
        # Even an unverified request may have changed firmware state. Always
        # attempt the office-mode restore when this scheduler run terminates.
        self._power_mode_restore_pending = True
        try:
            ok = power_mode_controller.set_mode(power_mode_controller.MECHREVO_MODE_GAME)
        except Exception as exc:  # defensive boundary around OEM integration
            ok = False
            self.log_view.appendPlainText(f"功率模式联动忽略异常：{exc}")
        if ok:
            self.log_view.appendPlainText("功率模式联动：已确认切换到游戏模式")
        else:
            self.log_view.appendPlainText(
                f"功率模式联动：未能切换到游戏模式（{power_mode_controller.describe_capability()}），继续调度"
            )

    def _restore_scheduler_power_mode(self) -> None:
        """Restore office mode after the final scheduler run, best effort."""
        if not self._power_mode_restore_pending:
            return
        try:
            ok = power_mode_controller.set_mode(power_mode_controller.MECHREVO_MODE_OFFICE)
        except Exception as exc:
            ok = False
            self.log_view.appendPlainText(f"功率模式恢复忽略异常：{exc}")
        self._power_mode_restore_pending = False
        self.log_view.appendPlainText(
            "功率模式联动：已确认恢复办公模式" if ok else "功率模式联动：恢复办公模式失败，不影响调度"
        )

    def _selected_game(self):
        row = self._selected_game_row()
        return self.games[row] if 0 <= row < len(self.games) else None

    def _selected_game_row(self) -> int:
        """Return the explicitly selected row, not a hover/current index."""
        selection_model = self.games_table.selectionModel()
        if selection_model is None:
            return -1
        rows = selection_model.selectedRows()
        return rows[0].row() if rows else -1

    @safe_slot
    def open_selected_game_folder(self) -> None:
        """Open the selected game's directory in Windows Explorer."""
        game = self._selected_game()
        if game is None:
            self._info("未选择游戏", "请先在游戏库中选择一个游戏")
            return
        path = Path(str(getattr(game, "path", ""))).expanduser()
        if path.is_file():
            path = path.parent
        if not path.exists():
            self._info("目录不存在", str(path))
            return
        try:
            # os.startfile is the most reliable Windows Explorer hand-off. Qt is
            # retained as a fallback for packaged/runtime environments where it
            # is unavailable.
            os.startfile(str(path))
        except Exception:
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
                self._info("无法打开游戏目录", str(path))

    def _selected_record_game(self):
        game_id = self.record_game_combo.currentData() if hasattr(self, "record_game_combo") else None
        if game_id:
            return next((game for game in self.games if game.id == game_id), None)
        return self._selected_game()

    def _on_game_selection_changed(self, *_args) -> None:
        row = self._selected_game_row()
        self._show_game_detail(row, self.games_table.currentColumn())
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
            self.code_table.setRowCount(0)
            self.code_status_label.setText("兑换码：未选择游戏")
            return
        game = self.games[row]
        lines = [
            f"名称：{game.name}", f"标识：{game.id}", f"脚本路径：{game.path}",
            f"启动文件：{game.launch_file or '自动识别'}", f"启动参数：{game.launch_args or '-'}",
            f"启动宏：{game.launch_macro or '无'}",
            f"结束宏：{getattr(game, 'stop_macro', '') or '无'}",
            f"默认任务：{game.default_task}", f"任务：{', '.join(game.task_profiles) or '-'}",
            f"分组：{game.concurrent_group}", f"版本：{self.version_status.get(game.id, '-')}",
            f"运行状态：{self.runtime_status.get(game.id, game.display_status())}",
            f"前置启动：{game.pre_launch or '-'}",
            f"MuMu 前置：{getattr(game, 'mumu_pre_launch', '') or '-'}",
            f"结束前置启动：{getattr(game, 'stop_pre_launch', '') or '-'}",
            f"结束后保留前置软件：{'是' if getattr(game, 'keep_pre_launch_after', False) else '否'}",
            f"进程名：{', '.join(game.game_process_names) or '-'}",
            f"更新仓库：{game.github_repo or '-'}",
            f"运行时：{(getattr(game, 'runtime_spec', {}) or {}).get('kind', '-') if isinstance(getattr(game, 'runtime_spec', {}), dict) else '-'}",
            f"任务模式：{getattr(game, 'task_mode', '') or '-'}",
            f"启动提示：{'；'.join(getattr(game, 'adapter_warnings', []) or []) or '-'}",
        ]
        timeout_override = getattr(game, "timeout_minutes", None)
        lines.insert(8, f"脚本超时：{timeout_override} 分钟" if timeout_override else "脚本超时：跟随全局")
        self.game_detail.setPlainText("\n".join(lines))
        self._refresh_code_panel(game.id)

    def _refresh_code_panel(self, game_id: str) -> None:
        """Render only local code state; network work is always explicit/background."""
        try:
            from bili_code_service import BiliCodeService
            service = BiliCodeService(self.base_dir)
            service.reconcile_games()
            records = service.records(game_id, include_expired=True)
            status = service.get_game_status(game_id)
        except Exception as exc:
            self.code_table.setRowCount(0)
            self.code_status_label.setText("兑换码：本地状态读取失败")
            self.log_view.appendPlainText(f"兑换码：读取本地状态失败：{str(exc)[:160]}")
            return
        official = service._module_config().get("games", {}).get(game_id, {}).get("official_uid")
        prefix = "已配置官方账号" if official else "未配置官方账号，当前使用 B 站全站搜索"
        state = status.get("status", "未扫描")
        last = status.get("last_success_at") or "-"
        self.code_status_label.setText(f"兑换码：{state} ｜ {prefix} ｜ 上次成功：{last}")
        self.code_table.setRowCount(len(records))
        for row, record in enumerate(records):
            first_evidence = record.evidence[0] if record.evidence else None
            source = (first_evidence.author_name if first_evidence else "未知来源") or "未知来源"
            source_url = first_evidence.source_url if first_evidence else ""
            expiry = record.expires_at.strftime("%Y-%m-%d %H:%M") if record.expires_at else "未注明"
            status_text = {"candidate": "待验证", "confirmed": "已确认", "invalid": "已作废", "expired": "已过期"}.get(record.status, record.status)
            copied = bool(record.copied_at)
            for column, value in (
                (0, record.code),
                (2, status_text),
                (3, expiry),
                (4, source),
                (5, f"{record.confidence:.0%}"),
            ):
                item = QTableWidgetItem(str(value))
                if copied:
                    item.setForeground(QColor("gray"))
                self.code_table.setItem(row, column, item)
            action = QWidget(self.code_table)
            action_layout = QHBoxLayout(action)
            action_layout.setContentsMargins(2, 0, 2, 0)
            copy_button = PushButton("已复制" if copied else "一键复制", action)
            copy_button.setEnabled(not copied)
            copy_button.clicked.connect(lambda _checked=False, rid=record.record_id: self.copy_redemption_code(rid))
            reset_button = PushButton("恢复", action)
            reset_button.setVisible(copied)
            reset_button.clicked.connect(lambda _checked=False, rid=record.record_id: self.reset_redemption_code(rid))
            action_layout.addWidget(copy_button)
            action_layout.addWidget(reset_button)
            self.code_table.setCellWidget(row, 1, action)

    @safe_slot
    def scan_selected_codes(self) -> None:
        game = self._selected_game()
        if game is None:
            self._info("请选择游戏", "请先从游戏库选择一项")
            return
        if not self.code_scan_button.isEnabled():
            return
        self.code_scan_button.setEnabled(False)
        self.code_status_label.setText("兑换码：正在后台扫描…")
        threading.Thread(target=self._scan_codes_worker, args=(game.id,), daemon=True, name="code-discovery").start()

    def _scan_codes_worker(self, game_id: str) -> None:
        try:
            from bili_code_service import BiliCodeService
            service = BiliCodeService(self.base_dir)
            records = asyncio.run(service.scan_game(game_id, force=True))
            status = service.get_game_status(game_id)
            state = str(status.get("status", "success"))
            if state in {"failed", "partial"}:
                reason = str(status.get("error_message", "未提供具体原因")).strip()
                message = f"{game_id} 扫描{state}：{reason}；当前保留 {len(records)} 条兑换码"
            else:
                message = f"{game_id} 扫描完成：发现 {len(records)} 条兑换码"
        except Exception as exc:
            message = "扫描失败：" + str(exc)[:160]
        self.code_scan_finished.emit(game_id, message)

    def sync_codes_background(self) -> None:
        if self._code_syncing:
            return
        self._code_syncing = True
        threading.Thread(target=self._sync_codes_worker, daemon=True, name="code-sync").start()

    def _sync_codes_worker(self) -> None:
        try:
            from bili_code_service import BiliCodeService
            service = BiliCodeService(self.base_dir)
            result = asyncio.run(service.scan_all(force=False))
            failures: list[str] = []
            for game_id in result:
                status = service.get_game_status(game_id) or service.last_status.get(game_id, {})
                state = str(status.get("status", "success"))
                if state in {"failed", "partial"}:
                    reason = str(status.get("error_message", "未提供具体原因")).strip()
                    failures.append(f"{game_id} {state}：{reason}")
            message = f"后台兑换码同步完成：处理 {len(result)} 个游戏"
            if failures:
                message += "；失败/部分失败：" + " | ".join(failures[:8])
        except Exception as exc:
            message = "后台兑换码同步失败：" + str(exc)[:160]
        self.code_sync_finished.emit(message)

    def _on_code_sync_finished(self, message: str) -> None:
        self._code_syncing = False
        game = self._selected_game()
        if game:
            self._refresh_code_panel(game.id)
        self.log_view.appendPlainText("兑换码：" + message)

    def _on_code_scan_finished(self, game_id: str, message: str) -> None:
        self.code_scan_button.setEnabled(True)
        self._refresh_code_panel(game_id)
        self.log_view.appendPlainText("兑换码：" + message)
        self._info("兑换码扫描", message)

    def copy_redemption_code(self, record_id: str) -> None:
        try:
            from bili_code_service import BiliCodeService
            service = BiliCodeService(self.base_dir)
            record = next((item for item in service.records(include_expired=True, include_low_confidence=True) if item.record_id == record_id), None)
            if record is None:
                return
            clipboard = QApplication.clipboard()
            clipboard.setText(record.code)
            if clipboard.text() != record.code:
                self._info("复制失败", "剪贴板未确认写入，兑换码仍保持可复制状态")
                return
            service.set_copied(record_id, True)
            self._refresh_code_panel(record.game_id)
        except Exception as exc:
            self._info("复制失败", str(exc))

    def reset_redemption_code(self, record_id: str) -> None:
        try:
            from bili_code_service import BiliCodeService
            service = BiliCodeService(self.base_dir)
            if service.set_copied(record_id, False):
                game = self._selected_game()
                if game:
                    self._refresh_code_panel(game.id)
        except Exception as exc:
            self._info("恢复失败", str(exc))

    @safe_slot
    def clear_copied_redemption_codes(self) -> None:
        game = self._selected_game()
        if game is None:
            self._info("请选择游戏", "请先从游戏库选择一项")
            return
        try:
            from bili_code_service import BiliCodeService
            count = BiliCodeService(self.base_dir).exclude_copied(game.id)
            self._refresh_code_panel(game.id)
            self._info("兑换码已清除", f"已隐藏 {count} 条复制过的兑换码")
        except Exception as exc:
            self._info("清除失败", str(exc))

    @staticmethod
    def _browse_start_directory(value: str) -> str:
        """Resolve a usable directory for a relative or stale path field."""
        raw = str(value or "").strip().strip('"')
        if not raw or any(token in raw for token in (" control ", " launch", " shutdown", " python ")):
            return str(Path.cwd())
        candidate = Path(os.path.expandvars(os.path.expanduser(raw)))
        if candidate.is_file():
            candidate = candidate.parent
        elif not candidate.exists() and candidate.suffix:
            candidate = candidate.parent
        if not candidate.exists() or not candidate.is_dir():
            candidate = Path.cwd()
        return str(candidate)

    @staticmethod
    def _pick_directory(parent, current: str) -> str:
        picker = QFileDialog(parent, "选择脚本目录", MainWindow._browse_start_directory(current))
        picker.setFileMode(QFileDialog.FileMode.Directory)
        picker.setOption(QFileDialog.Option.ShowDirsOnly, True)
        return picker.selectedFiles()[0] if picker.exec() and picker.selectedFiles() else ""

    @staticmethod
    def _pick_file(parent, current: str) -> str:
        picker = QFileDialog(parent, "选择文件", MainWindow._browse_start_directory(current))
        picker.setFileMode(QFileDialog.FileMode.ExistingFile)
        return picker.selectedFiles()[0] if picker.exec() and picker.selectedFiles() else ""

    def _edit_selected_game_simplified(self, game) -> None:
        """Edit the small user-facing set of game options first.

        Adapter/runtime fields remain available under the collapsed advanced
        section so imported projects can still be repaired without making the
        normal edit flow look like a raw games.json editor.
        """
        dialog = QDialog(self)
        dialog.setWindowTitle(f"编辑游戏：{game.name}")
        dialog.resize(760, 680)
        outer = QVBoxLayout(dialog)
        scroll = QScrollArea(dialog)
        scroll.setWidgetResizable(True)
        content = QWidget(scroll)
        content_layout = QVBoxLayout(content)
        form = QFormLayout()
        content_layout.addLayout(form)
        scroll.setWidget(content)
        outer.addWidget(scroll, 1)
        fields = {}
        field_help = {
            "name": "游戏库中的显示名称，仅影响界面和日志。",
            "path": "脚本或项目所在文件夹，不是模拟器内的 APK 路径。",
            "launch_file": "实际启动入口。Maa 项目这里填写宿主程序；自动识别错误时直接修改此项。留空可自动扫描。",
            "launch_args": "传给启动入口的参数；没有参数时留空。",
            "default_task": "未指定任务时使用的任务名；纯宏项目可以留空。",
            "pre_launch": "启动脚本前执行的程序或命令，例如 MuMu、游戏平台或代理。",
        }

        def add_line(key: str, label: str, value: object, browse: str = ""):
            edit = QLineEdit(str(value or ""), content)
            description = field_help.get(key, "")
            if description:
                edit.setToolTip(description)
            label_widget = QLabel(label, content)
            if description:
                label_widget.setToolTip(description)
            if not browse:
                fields[key] = edit
                form.addRow(label_widget, edit)
                return edit
            container = QWidget(content)
            layout = QHBoxLayout(container)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.addWidget(edit, 1)
            browse_button = QPushButton("浏览…", container)
            if browse == "directory":
                browse_button.clicked.connect(
                    lambda _checked=False, e=edit: (
                        e.setText(selected)
                        if (selected := self._pick_directory(dialog, e.text()))
                        else None
                    )
                )
            else:
                browse_button.clicked.connect(
                    lambda _checked=False, e=edit: (
                        e.setText(selected)
                        if (selected := self._pick_file(dialog, e.text()))
                        else None
                    )
                )
            layout.addWidget(browse_button)
            fields[key] = edit
            form.addRow(label_widget, container)
            return edit

        add_line("name", "名称", game.name)
        add_line("path", "项目路径", game.path, "directory")
        add_line("launch_file", "启动入口", game.launch_file, "file")
        add_line("launch_args", "启动参数", game.launch_args)
        add_line("default_task", "默认任务", game.default_task)
        add_line("pre_launch", "启动前置软件", game.pre_launch, "file")

        enabled = QCheckBox("启用此游戏", content)
        enabled.setChecked(bool(game.enabled))
        enabled.setToolTip("关闭后不参加自动调度，但不会删除配置。")
        form.addRow(enabled)
        close_after = QCheckBox("完成后关闭游戏进程", content)
        close_after.setChecked(bool(game.close_game_after))
        close_after.setToolTip("任务完成、失败、超时或手动停止后，按进程名清理游戏进程。")
        form.addRow(close_after)
        keep_pre_launch = QCheckBox("结束后保留前置软件", content)
        keep_pre_launch.setChecked(bool(getattr(game, "keep_pre_launch_after", False)))
        keep_pre_launch.setToolTip("跳过结束前置命令，并保留已启动的 MuMu 实例或前置软件。")
        form.addRow(keep_pre_launch)
        proxy_enabled = QCheckBox("启用全局代理命令", content)
        proxy_enabled.setChecked(bool(getattr(game, "proxy_enabled", False)))
        proxy_enabled.setToolTip("使用“设置 → 代理设置”中的全局启动/关闭命令；仅控制本游戏任务期间的代理生命周期。")
        form.addRow(proxy_enabled)

        game_timeout = QSpinBox(content)
        game_timeout.setRange(0, 1440)
        game_timeout.setSuffix(" 分钟")
        game_timeout.setSpecialValueText("跟随全局")
        game_timeout.setValue(max(0, min(1440, int(getattr(game, "timeout_minutes", 0) or 0))))
        timeout_label = QLabel("脚本超时", content)
        timeout_label.setToolTip("单个任务允许运行的最长时间；设为 0 表示跟随设置页中的全局超时。")
        game_timeout.setToolTip(timeout_label.toolTip())
        form.addRow(timeout_label, game_timeout)

        mumu_container = QWidget(content)
        mumu_layout = QHBoxLayout(mumu_container)
        mumu_layout.setContentsMargins(0, 0, 0, 0)
        mumu_value = QLineEdit(str(getattr(game, "mumu_pre_launch", "") or ""), mumu_container)
        mumu_value.setReadOnly(True)
        mumu_value.setPlaceholderText("未配置，点击右侧自动识别")
        mumu_value.setToolTip("自动生成 MuMu 启动命令。请先打开目标 MuMu 实例，再点击右侧按钮。")
        mumu_layout.addWidget(mumu_value, 1)
        mumu_button = QPushButton("自动识别当前 MuMu 实例", mumu_container)
        mumu_button.setToolTip("扫描 MuMu 安装和实例；默认选择正在运行的实例，多实例时可手动选择。")
        mumu_button.clicked.connect(
            lambda: self._offer_mumu_config(
                game.id, game.name, lambda command: mumu_value.setText(command)
            )
        )
        mumu_layout.addWidget(mumu_button)
        mumu_label = QLabel("MuMu 前置", content)
        mumu_label.setToolTip("MuMu 前置由项目自动识别和生成，不建议手动编辑。")
        form.addRow(mumu_label, mumu_container)

        advanced_toggle = QPushButton("显示高级设置", content)
        advanced_toggle.setCheckable(True)
        advanced_toggle.setChecked(False)
        form.addRow(advanced_toggle)
        advanced_panel = QWidget(content)
        advanced_form = QFormLayout(advanced_panel)
        advanced_panel.setVisible(False)
        form.addRow(advanced_panel)

        def add_advanced_line(key: str, label: str, value: object):
            edit = QLineEdit(str(value or ""), advanced_panel)
            description = {
                "task_profiles": "任务名到启动参数的 JSON 映射；普通项目没有特殊任务时留空。",
                "stop_pre_launch": "结束阶段需要唤起或操作的前置程序命令；GUI 前置通常配合结束宏使用。",
                "launch_macro": "启动宏相对项目根目录的路径，用于点击平台、登录或进入游戏。",
                "github_repo": "用于检查和更新脚本的 GitHub 仓库，格式为 owner/repo。",
                "game_process_names": "任务结束时允许清理的进程名，多个名称用逗号分隔。",
                "update_exclude": "更新时保留不覆盖的文件或目录，多个项目用逗号分隔。",
                "stop_macro": "结束宏相对项目根目录的路径，用于通过 GUI 关闭平台或代理。",
            }.get(key, "")
            if description:
                edit.setToolTip(description)
            label_widget = QLabel(label, advanced_panel)
            if description:
                label_widget.setToolTip(description)
            fields[key] = edit
            advanced_form.addRow(label_widget, edit)
            return edit

        add_advanced_line("task_profiles", "任务配置 JSON", json.dumps(game.task_profiles, ensure_ascii=False))
        add_advanced_line("stop_pre_launch", "结束前置软件命令", getattr(game, "stop_pre_launch", ""))
        add_advanced_line("launch_macro", "启动宏路径", game.launch_macro)
        add_advanced_line("github_repo", "GitHub 仓库", game.github_repo)
        add_advanced_line("game_process_names", "清理进程名（逗号分隔）", ",".join(game.game_process_names))
        add_advanced_line("update_exclude", "更新排除项（逗号分隔）", ",".join(game.update_exclude))
        stop_macro = add_advanced_line("stop_macro", "结束宏路径", getattr(game, "stop_macro", ""))

        group_combo = NoWheelComboBox(advanced_panel)
        group_combo.addItems(GAME_GROUP_OPTIONS)
        group_combo.setCurrentText(game.concurrent_group)
        group_label = QLabel("并发分组", advanced_panel)
        group_label.setToolTip("控制同一平台或模拟器实例之间的调度关系；不确定时保持自动配置的分组。")
        group_combo.setToolTip(group_label.toolTip())
        advanced_form.addRow(group_label, group_combo)
        tracking = QCheckBox("仅追踪动态", advanced_panel)
        tracking.setChecked(bool(game.tracking_only))
        tracking.setToolTip("只检查更新和日历，不启动脚本或宏。")
        advanced_form.addRow(tracking)

        def toggle_advanced(checked: bool) -> None:
            advanced_panel.setVisible(checked)
            advanced_toggle.setText("隐藏高级设置" if checked else "显示高级设置")

        advanced_toggle.toggled.connect(toggle_advanced)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel,
            dialog,
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        outer.addWidget(buttons)

        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            profiles = json.loads(fields["task_profiles"].text() or "{}")
            if not isinstance(profiles, dict):
                raise ValueError("任务配置必须是 JSON 对象")
        except (ValueError, json.JSONDecodeError) as exc:
            self._info("任务配置无效", str(exc))
            return

        changes = {
            key: field.text().strip()
            for key, field in fields.items()
            if key not in {"task_profiles", "game_process_names", "update_exclude"}
        }
        changes.update({
            "task_profiles": profiles,
            "game_process_names": [item.strip() for item in fields["game_process_names"].text().split(",") if item.strip()],
            "update_exclude": [item.strip() for item in fields["update_exclude"].text().split(",") if item.strip()],
            "timeout_minutes": game_timeout.value() or None,
            "enabled": enabled.isChecked(),
            "close_game_after": close_after.isChecked(),
            "keep_pre_launch_after": keep_pre_launch.isChecked(),
            "concurrent_group": group_combo.currentText(),
            "tracking_only": tracking.isChecked(),
            "proxy_enabled": proxy_enabled.isChecked(),
            "mumu_pre_launch": mumu_value.text().strip(),
            "stop_macro": stop_macro.text().strip(),
        })
        self.library.update_game(game.id, changes)
        self.reload_data()

    @safe_slot
    def edit_selected_game(self) -> None:
        game = self._selected_game()
        if game is not None:
            self._edit_selected_game_simplified(game)
            return
        if game is None:
            self._info("请选择游戏", "请先从游戏库选择一项")
            return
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
        checked_at = datetime.now().isoformat(timespec="seconds")
        persisted: dict[str, dict] = {}
        game_by_id = {game.id: game for game in self.games}
        for game_id, info in results:
            game = game_by_id.get(game_id)
            if game is not None and (
                not getattr(game, "enabled", True) or getattr(game, "tracking_only", False)
            ):
                # 禁用/仅追踪的游戏不参与更新检查，也不清空它原有的版本记录：
                # 用户重新启用后可直接看到上次结果。
                continue
            status = info.get("status", "error")
            values = {
                "script_version_status": status,
                "script_version_checked_at": checked_at,
            }
            if status == "outdated":
                values["script_version"] = str(info.get("local_version", "") or "")
                values["script_latest_version"] = str(info.get("latest_version", "") or "")
            elif status == "latest":
                current = str(info.get("local_version", "") or info.get("latest_version", "") or "")
                values["script_version"] = current
                values["script_latest_version"] = str(info.get("latest_version", "") or current)
            elif status == "skipped":
                values["script_version"] = ""
                values["script_latest_version"] = ""
            persisted[game_id] = values
        if persisted:
            self.library.update_version_info(persisted)
        self.reload_data()
        self._info("更新检查完成", "版本结果已显示在游戏库")

    @safe_slot
    def update_selected_game(self) -> None:
        game = self._selected_game()
        if game is None or not game.github_repo:
            self._info("无法更新", "该游戏没有配置 GitHub 仓库")
            return
        if self._update_running:
            self._info("更新正在进行", "请等待当前脚本更新完成后再试")
            return
        if QMessageBox.question(self, "确认更新", "更新会覆盖脚本文件，并保留配置的更新排除项。连接 GitHub 时请启用可用代理。") != QMessageBox.StandardButton.Yes:
            return
        self._begin_update_ui(game)
        threading.Thread(target=self._update_worker, args=(game,), daemon=True, name="game-update").start()

    def _begin_update_ui(self, game: object) -> None:
        """进入更新状态：置忙标记、显示进度区并写入起始日志。"""
        self._update_running = True
        self.update_status_label.setText(f"正在更新 {game.name} …")
        self.update_status_label.setVisible(True)
        self.update_progress_bar.setRange(0, 0)
        self.update_progress_bar.setFormat("脚本更新准备中…")
        self.update_progress_bar.setVisible(True)
        self.log_view.appendPlainText(f"[脚本更新] 开始更新 {game.name}（{game.github_repo}）")
        self.overview_status.setText(f"脚本更新中：{game.name}")

    def _on_update_progress(self, percent: int, message: str) -> None:
        """主线程接收更新进度：刷新文案与进度条，并写一条日志。"""
        self.update_status_label.setText(message)
        if percent < 0:
            # -1 表示进度不确定（下载大文件、重试镜像时）：切回忙碌动画。
            self.update_progress_bar.setRange(0, 0)
            self.update_progress_bar.setFormat("脚本更新中…")
        else:
            self.update_progress_bar.setRange(0, 100)
            self.update_progress_bar.setValue(max(0, min(100, percent)))
            self.update_progress_bar.setFormat("脚本更新 %p%")
        self.log_view.appendPlainText(f"[脚本更新] {message}")

    def _update_worker(self, game: object) -> None:
        try:
            import updater
            ok, message = updater.update_game(
                game,
                game.github_repo,
                game.update_exclude,
                progress=lambda percent, text: self.update_progress.emit(percent, text),
            )
            if ok:
                version = str(getattr(game, "script_version", "") or "").strip()
                if not version:
                    import update_checker
                    detected = update_checker.get_local_version(game)
                    version = "" if detected == "unknown" else str(detected)
                self.library.update_version_info({
                    game.id: {
                        "script_version": version,
                        "script_latest_version": version,
                        "script_version_status": "latest",
                        "script_version_checked_at": datetime.now().isoformat(timespec="seconds"),
                    }
                })
            self.update_finished.emit(ok, message)
        except Exception as exc:
            self.update_finished.emit(False, str(exc))

    def _on_update_finished(self, ok: bool, message: str) -> None:
        was_running = self._update_running
        self._update_running = False
        self.log_view.appendPlainText(f"[脚本更新] 更新{'成功' if ok else '失败'}：{message}")
        if not was_running and self.update_progress_bar.isHidden():
            # 该信号也被「检查更新」失败路径复用；此时没有展示更新进度区，
            # 只写日志+提示，避免显示一条无来源的「脚本更新失败」。
            self._info("更新完成" if ok else "更新失败", message)
            return
        self.update_progress_bar.setRange(0, 100)
        if ok:
            self.update_progress_bar.setValue(100)
            self.update_progress_bar.setFormat("脚本更新完成")
            self.update_status_label.setText("脚本更新完成")
            self.reload_data()
        else:
            self.update_progress_bar.setFormat("脚本更新失败")
            self.update_status_label.setText(f"脚本更新失败：{message}")
        self._restore_overview_status()
        # 完成/失败提示保留 2.5 秒后隐藏，避免残留误导。
        QTimer.singleShot(2500, self._hide_update_progress)
        self._info("更新完成" if ok else "更新失败", message)

    def _restore_overview_status(self) -> None:
        """更新结束后恢复概览页的状态文案，避免覆盖调度器的实时状态。"""
        if self.scheduler.is_running():
            self.overview_status.setText("调度器：运行中")
        else:
            self.overview_status.setText("调度器：空闲")

    def _hide_update_progress(self) -> None:
        """隐藏进度区（更新结束后延时调用）。"""
        self.update_progress_bar.setVisible(False)
        self.update_status_label.setVisible(False)

    def _show_script_import_advice(
        self,
        title: str,
        summary: str,
        folder: Path,
        probe,
    ) -> None:
        """Show the script/scheduler integration checklist after import."""
        advice = script_adapters.project_integration_advice(folder, probe)
        if not advice:
            self._info(title, summary)
            return
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Information)
        box.setWindowTitle(title)
        box.setText(summary)
        box.setInformativeText(
            "导入完成，但运行前请在脚本/宿主中确认：\n"
            + "\n".join(f"• {item}" for item in advice)
            + "\n\n控制台不会直接改写第三方脚本配置；这些提示也已保存到游戏详情。"
        )
        open_button = box.addButton("打开脚本目录", QMessageBox.ButtonRole.ActionRole)
        box.addButton("稍后处理", QMessageBox.ButtonRole.AcceptRole)
        box.exec()
        if box.clickedButton() is open_button:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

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
        probe = script_adapters.probe_project(folder)
        integration_advice = script_adapters.project_integration_advice(folder, probe)
        adapter_warnings = list(dict.fromkeys([*probe.warnings, *integration_advice]))
        launch_file = candidate.detail or probe.host_entrypoint or probe.entrypoint
        profiles = probe.task_profiles or ({"daily": ""} if probe.task_mode == "gui" else {})
        config["games"].append({"id": game_id, "name": candidate.name, "path": candidate.path, "start_type": "gui" if candidate.kind == "MaaFramework" else "auto", "launch_file": launch_file, "launch_args": "", "task_profiles": profiles, "default_task": probe.default_task, "daily_order": len(config["games"]) + 1, "enabled": True, "tracking_only": False, "close_game_after": False, "game_process_names": probe.game_process_names, "concurrent_group": "客户端（并行）", "pre_launch": "", "exclusive": False, "github_repo": "", "update_exclude": [], "batch_group": "", "adapter_id": probe.adapter_id, "package_kind": probe.package_kind, "host_entrypoint": probe.host_entrypoint, "interface_path": probe.interface_path, "task_mode": probe.task_mode, "runtime_spec": probe.runtime.to_dict(), "dependency_policy": probe.dependency_policy, "adapter_warnings": adapter_warnings})
        report = self.service.save_all(config)
        if report.is_healthy:
            self.reload_data()
            self._show_script_import_advice(
                "导入完成",
                "已生成推荐默认配置；没有现成任务时可录制自定义宏。",
                folder,
                probe,
            )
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
        probe = script_adapters.probe_project(folder)
        integration_advice = script_adapters.project_integration_advice(folder, probe)
        adapter_warnings = list(dict.fromkeys([*probe.warnings, *integration_advice]))
        launch_file = candidate.detail or probe.host_entrypoint or probe.entrypoint
        profiles = probe.task_profiles or ({"daily": ""} if probe.task_mode == "gui" else {})
        config["games"].append({"id": game_id, "name": candidate.name, "path": candidate.path, "start_type": "gui" if candidate.kind == "MaaFramework" else "auto", "launch_file": launch_file, "launch_args": "", "task_profiles": profiles, "default_task": probe.default_task, "daily_order": len(config["games"]) + 1, "enabled": True, "tracking_only": False, "close_game_after": False, "game_process_names": probe.game_process_names, "concurrent_group": "客户端（并行）", "pre_launch": "", "exclusive": False, "github_repo": "", "update_exclude": [], "batch_group": "", "adapter_id": probe.adapter_id, "package_kind": probe.package_kind, "host_entrypoint": probe.host_entrypoint, "interface_path": probe.interface_path, "task_mode": probe.task_mode, "runtime_spec": probe.runtime.to_dict(), "dependency_policy": probe.dependency_policy, "adapter_warnings": adapter_warnings})
        report = self.service.save_all(config)
        if report.is_healthy:
            self.reload_data()
            self._show_script_import_advice(
                "外部脚本已导入",
                "已保留原目录引用；脚本不会被复制到 auto_mobilegame。",
                folder,
                probe,
            )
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
        name = name.strip()

        # 开线程自动搜索 B站 官号 UID，结果通过 signal 回主线程
        self.log_view.appendPlainText(f"🔍 正在搜索「{name}」的 B站 官号…")

        def _search_thread(n: str, sig: Signal):
            from bili_tracker import discover_official_account_sync
            result = discover_official_account_sync(n)
            sig.emit(n, result)

        threading.Thread(
            target=_search_thread, args=(name, self.tracking_search_finished),
            daemon=True,
        ).start()

    @safe_slot
    def _on_tracking_search_result(self, name: str, result: object) -> None:
        """自动搜索完成后的回调（通过 signal 调度到主线程执行）。"""
        uid_str = ""
        if result is not None:
            try:
                uid, uname = result
                uid_str = str(uid)
                self.log_view.appendPlainText(f"✅ 自动发现「{name}」→ {uname} (UID={uid})")
            except (TypeError, ValueError):
                pass
        if not uid_str:
            self.log_view.appendPlainText(f"⚠️ 未自动找到「{name}」的 B站 官号，请手动输入 UID")

        # 如果自动发现没找到，弹窗让用户手动输入
        if not uid_str:
            uid, accepted = QInputDialog.getText(self, "仅追踪 B 站动态",
                "未自动找到官号，请手动输入 B站 UID：\n（space.bilibili.com/ 后面的数字）")
            if not accepted or not uid.strip().isdigit():
                self._info("UID 无效", "请输入纯数字 UID。取消添加。")
                return
            uid_str = uid.strip()

        game_id = self._add_game_entry(name, "", tracking_only=True)
        config = self.service.load_all()
        config["bili"].setdefault("games", {})[game_id] = {"uid": int(uid_str), "name": name}
        report = self.service.save_all(config)
        if report.is_healthy:
            self.reload_data()
            self._info("追踪已添加",
                f"「{name}」(UID={uid_str})" + (
                    " 已添加到更新日历。\n请点击「后台刷新」获取最新动态。" if uid_str else ""
                ))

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

    def _offer_mumu_config(self, game_id: str, game_name: str, on_configured=None) -> None:
        """检测 MuMu 模拟器，如果找到则询问用户是否自动配置。

        在添加游戏后自动调用，检测成功时弹出实例选择对话框。
        """
        # 异步运行检测避免阻塞 UI
        def _detect():
            import mumu_detector
            try:
                install = mumu_detector.detect_installation()
                if install is None:
                    return  # 未检测到，静默跳过
                if not getattr(install, "manager_path", None):
                    return
                instances = mumu_detector.list_vm_instances(install)
                if not instances:
                    return  # 无可用实例，静默跳过
                # 跨线程回到主线程弹窗：Signal 线程安全，QTimer.singleShot 在后台线程不触发
                self.mumu_config_ready.emit(
                    game_id, game_name, install, instances, on_configured
                )
            except Exception as exc:  # 检测异常不要静默吞掉
                from PySide6.QtCore import QTimer
                QTimer.singleShot(0, lambda: self._info(
                    "MuMu 检测失败", str(exc)))

        threading.Thread(target=_detect, daemon=True).start()

    def _on_mumu_config_ready(self, game_id: str, game_name: str,
                              install: "mumu_detector.MuMuInstallation",
                              instances: list,
                              on_configured=None) -> None:
        """Signal 槽（主线程）：收到后台检测结果后弹出 MuMu 配置对话框。"""
        self._show_mumu_dialog(game_id, game_name, install, instances, on_configured)

    def _show_mumu_dialog(self, game_id: str, game_name: str,
                          install: mumu_detector.MuMuInstallation,
                          instances: list[mumu_detector.MuMuVMInstance],
                          on_configured=None) -> None:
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
                    game["mumu_pre_launch"] = cmd
                    game["concurrent_group"] = "mumu模拟器（并行）"
                    break
            report = self.service.save_all(config)
            if report.is_healthy:
                self.reload_data()
                if on_configured is not None:
                    on_configured(cmd)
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

    def _populate_ai_models(self, provider: str, selected_model: str = "") -> None:
        """Refresh the model dropdown from the selected provider preset."""
        preset = AI_PROVIDER_PRESETS.get(provider, {})
        models = list(preset.get("models", []))
        if not models:
            fallback = str(preset.get("model", selected_model or ""))
            models = [fallback] if fallback else [selected_model]
        self.ai_model_input.blockSignals(True)
        self.ai_model_input.clear()
        self.ai_model_input.addItems(models)
        index = self.ai_model_input.findText(selected_model) if selected_model else -1
        self.ai_model_input.setCurrentIndex(index if index >= 0 else 0)
        self.ai_model_input.blockSignals(False)

    def _on_ai_provider_changed(self, provider: str) -> None:
        self._populate_ai_models(provider.strip().lower())

    def _apply_theme(self, mode: str) -> None:
        from qfluentwidgets import Theme, setTheme

        setTheme(Theme.LIGHT if mode == "浅色" else Theme.DARK)
        app = QApplication.instance()
        if app is None:
            return

        light = mode == "浅色"
        colors = {
            "window": "#eef2f6" if light else "#202126",
            "base": "#ffffff" if light else "#292b32",
            "alternate": "#f7f9fc" if light else "#25272d",
            "text": "#20242a" if light else "#f1f3f5",
            "muted": "#68707b" if light else "#b6bdc8",
            "border": "#cfd8e3" if light else "#3a3d45",
            "highlight": "#3794ff",
        }
        palette = QPalette(app.palette())
        palette.setColor(QPalette.ColorRole.Window, QColor(colors["window"]))
        palette.setColor(QPalette.ColorRole.Base, QColor(colors["base"]))
        palette.setColor(QPalette.ColorRole.AlternateBase, QColor(colors["alternate"]))
        palette.setColor(QPalette.ColorRole.Text, QColor(colors["text"]))
        palette.setColor(QPalette.ColorRole.WindowText, QColor(colors["text"]))
        palette.setColor(QPalette.ColorRole.Button, QColor(colors["base"]))
        palette.setColor(QPalette.ColorRole.ButtonText, QColor(colors["text"]))
        palette.setColor(QPalette.ColorRole.PlaceholderText, QColor(colors["muted"]))
        palette.setColor(QPalette.ColorRole.Mid, QColor(colors["border"]))
        palette.setColor(QPalette.ColorRole.Highlight, QColor(colors["highlight"]))
        palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
        app.setPalette(palette)
        self.setPalette(palette)
        # SectionCard uses CardWidget's custom paint path, so its light-theme
        # surface and elevation need to be set explicitly instead of relying
        # on a stylesheet background rule.
        card_surface = QColor(colors["base"])
        for card in self.findChildren(SectionCard):
            card.setBackgroundColor(card_surface)
            if light:
                effect = card.graphicsEffect()
                if not isinstance(effect, QGraphicsDropShadowEffect):
                    effect = QGraphicsDropShadowEffect(card)
                    card.setGraphicsEffect(effect)
                effect.setBlurRadius(16)
                effect.setOffset(0, 3)
                effect.setColor(QColor(31, 41, 55, 38))
            elif isinstance(card.graphicsEffect(), QGraphicsDropShadowEffect):
                card.setGraphicsEffect(None)
        # These are native Qt surfaces; Fluent widgets follow setTheme above.
        # Keeping this selector list narrow avoids overriding Fluent button/card
        # states while making editors and tables readable in either theme.
        self.setStyleSheet(
            f"""
            FluentWindow, FluentWindowBase, MainWindow,
            FluentTitleBar, NavigationInterface {{
                background-color: {colors['window']};
                color: {colors['text']};
            }}
            QScrollArea, QScrollArea > QWidget#qt_scrollarea_viewport {{
                background-color: {colors['window']};
                border: none;
            }}
            QPlainTextEdit, QTextEdit, QTextBrowser,
            QTableWidget, QTableView,
            QComboBox, QLineEdit, QSpinBox, QDoubleSpinBox, QDateEdit {{
                background-color: {colors['base']};
                color: {colors['text']};
                border: 1px solid {colors['border']};
                selection-background-color: {colors['highlight']};
                selection-color: #ffffff;
            }}
            QHeaderView::section {{
                background-color: {colors['alternate']};
                color: {colors['text']};
                border: 1px solid {colors['border']};
            }}
            """
        )
        if hasattr(self, "calendar_gantt"):
            self.calendar_gantt.refresh_theme()
        self.update()

    def _on_theme_mode_changed(self, mode: str) -> None:
        if self._theme_loading:
            return
        self._apply_theme(mode)
        config = self.service.load_all()
        config["state"]["theme_mode"] = "light" if mode == "浅色" else "dark"
        self.service.save_all(config)

    def _load_scheduler_settings(self, scheduler: dict) -> None:
        self.timeout_input.setValue(int(scheduler.get("timeout_minutes", 10)))
        self.stall_input.setValue(int(scheduler.get("stall_timeout_minutes", 5)))
        self.concurrent_input.setValue(int(scheduler.get("max_concurrent_scripts", 2)))
        self.proxy_start_command_input.setText(str(scheduler.get("proxy_start_command", "") or ""))
        self.proxy_stop_command_input.setText(str(scheduler.get("proxy_stop_command", "") or ""))
        self._set_schedule_time_controls(str(scheduler.get("schedule_time", "")))
        self.auto_start_check.setChecked(bool(scheduler.get("auto_start_all_checked", False)))
        self.retry_failed_check.setChecked(bool(scheduler.get("retry_failed_on_next_auto_start", False)))
        self.shutdown_after_schedule_check.setChecked(bool(scheduler.get("shutdown_after_schedule", False)))
        self.mechrevo_power_mode_check.setChecked(bool(scheduler.get("mechrevo_power_mode_enabled", False)))
        self.calendar_exclude_check.setChecked(bool(scheduler.get("calendar_exclude_scheduling", True)))
        self.notify_script_check.setChecked(bool(scheduler.get("notify_script_log", True)))
        self.notify_calendar_check.setChecked(bool(scheduler.get("notify_calendar", True)))
        self.ai_enabled_check.setChecked(bool(scheduler.get("ai_enabled", False)))
        channels = scheduler.get("notification_channels", ["wecom"])
        if isinstance(channels, str):
            channels = [item.strip().lower() for item in channels.split(",") if item.strip()]
        for channel, switch in self.notification_channel_checks.items():
            switch.setChecked(channel in channels if isinstance(channels, list) else channel == "wecom")
        provider = str(scheduler.get("ai_provider", "deepseek"))
        provider_index = self.ai_provider_input.findText(provider)
        self.ai_provider_input.setCurrentIndex(max(provider_index, 0))
        self.cpu_threshold_input.setValue(int(scheduler.get("cpu_threshold", 80)))
        self.ram_threshold_input.setValue(int(scheduler.get("ram_threshold_mb", 4096)))
        self.gpu_threshold_input.setValue(int(scheduler.get("gpu_threshold", 90)))
        self.load_interval_input.setValue(int(scheduler.get("load_check_interval_sec", 3)))
        self._populate_ai_models(provider if provider in AI_PROVIDER_PRESETS else "deepseek", str(scheduler.get("ai_model", "")))
        state = self.service.load_all()["state"]
        theme_mode = "浅色" if state.get("theme_mode", "dark") == "light" else "深色"
        self.theme_mode_combo.blockSignals(True)
        self.theme_mode_combo.setCurrentText(theme_mode)
        self.theme_mode_combo.blockSignals(False)
        self._apply_theme(theme_mode)
        self._theme_loading = False
        index = self.close_behavior_combo.findData(state.get("close_behavior", "tray"))
        self.close_behavior_combo.setCurrentIndex(max(index, 0))
        self.boot_start_check.setChecked(bool(state.get("boot_start", False)))
        codes = self.service.load_all().get("bili_codes", {})
        code_global = codes.get("global", {}) if isinstance(codes, dict) else {}
        self.bili_codes_enabled.setChecked(bool(code_global.get("enabled", True)))
        self.bili_codes_search_pages.setValue(int(code_global.get("search_page_limit", 1)))
        self.bili_codes_comment_pages.setValue(int(code_global.get("comment_page_limit", 2)))
        self.bili_codes_comment_posts.setValue(int(code_global.get("comment_post_limit", 5)))
        self.bili_codes_interval.setValue(max(2000, int(code_global.get("request_interval_ms", 2000))))
        guides = self.service.load_all().get("bili_guides", {})
        guide_global = guides.get("global", {}) if isinstance(guides, dict) else {}
        self.bili_guides_enabled.setChecked(bool(guide_global.get("enabled", True)))
        self.bili_guides_frame_fallback.setChecked(bool(guide_global.get("video_frame_fallback", True)))
        self.bili_guides_search_pages.setValue(int(guide_global.get("search_page_limit", 3)))
        self.bili_guides_comment_pages.setValue(int(guide_global.get("comment_page_limit", 2)))
        self.bili_guides_comment_posts.setValue(int(guide_global.get("comment_post_limit", 12)))
        self.bili_guides_max_images.setValue(int(guide_global.get("max_image_results", 4)))
        self.bili_guides_cache_max.setValue(int(guide_global.get("cache_max_mb", 512)))
        self.bili_guides_cache_ttl.setValue(int(guide_global.get("cache_ttl_days", 30)))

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
        provider = self.ai_provider_input.currentText().strip().lower() or "deepseek"
        provider_preset = AI_PROVIDER_PRESETS.get(provider, {})
        scheduler.update({
            "timeout_minutes": self.timeout_input.value(),
            "stall_timeout_minutes": self.stall_input.value(),
            "max_concurrent_scripts": self.concurrent_input.value(),
            "proxy_start_command": self.proxy_start_command_input.text().strip(),
            "proxy_stop_command": self.proxy_stop_command_input.text().strip(),
            "cpu_threshold": self.cpu_threshold_input.value(),
            "ram_threshold_mb": self.ram_threshold_input.value(),
            "gpu_threshold": self.gpu_threshold_input.value(),
            "load_check_interval_sec": self.load_interval_input.value(),
            "schedule_time": schedule_time,
            "auto_start_all_checked": self.auto_start_check.isChecked(),
            "retry_failed_on_next_auto_start": self.retry_failed_check.isChecked(),
            "shutdown_after_schedule": self.shutdown_after_schedule_check.isChecked(),
            "mechrevo_power_mode_enabled": self.mechrevo_power_mode_check.isChecked(),
            "calendar_exclude_scheduling": self.calendar_exclude_check.isChecked(),
            "notify_script_log": self.notify_script_check.isChecked(),
            "notify_calendar": self.notify_calendar_check.isChecked(),
            "notification_channels": [
                channel for channel, switch in self.notification_channel_checks.items()
                if switch.isChecked()
            ],
            "ai_enabled": self.ai_enabled_check.isChecked(),
            "ai_provider": provider,
            # Keep endpoint selection internal; users only choose provider and model.
            "ai_base_url": provider_preset.get("base_url", scheduler.get("ai_base_url", "")),
            "ai_model": self.ai_model_input.currentText().strip() or provider_preset.get("model", "deepseek-chat"),
        })
        config["state"]["theme_mode"] = "light" if self.theme_mode_combo.currentText() == "浅色" else "dark"
        config["bili_codes"].setdefault("schema_version", 1)
        config["bili_codes"].setdefault("global", {}).update({
            "enabled": self.bili_codes_enabled.isChecked(),
            "request_concurrency": 1,
            "search_page_limit": self.bili_codes_search_pages.value(),
            "comment_page_limit": self.bili_codes_comment_pages.value(),
            "comment_post_limit": self.bili_codes_comment_posts.value(),
            "request_interval_ms": self.bili_codes_interval.value(),
        })
        config["bili_guides"].setdefault("schema_version", 1)
        config["bili_guides"].setdefault("global", {}).update({
            "enabled": self.bili_guides_enabled.isChecked(),
            "video_frame_fallback": self.bili_guides_frame_fallback.isChecked(),
            "search_page_limit": self.bili_guides_search_pages.value(),
            "comment_page_limit": self.bili_guides_comment_pages.value(),
            "comment_post_limit": self.bili_guides_comment_posts.value(),
            "max_image_results": self.bili_guides_max_images.value(),
            "cache_max_mb": self.bili_guides_cache_max.value(),
            "cache_ttl_days": self.bili_guides_cache_ttl.value(),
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
            provider = self.ai_provider_input.currentText().strip().lower() or "deepseek"
            api_key = self.ai_key_input.text().strip()
            self.credentials.set_secret(f"ai_api_key_{provider}", api_key)
            # Keep the original name for old integrations and installations.
            if provider == "deepseek":
                self.credentials.set_secret("deepseek_api_key", api_key)
        for name, field in self.notification_credential_fields.items():
            value = field.text().strip()
            if value:
                self.credentials.set_secret(name, value)
        self.ai_key_input.clear()
        self.wecom_input.clear()
        for field in self.notification_credential_fields.values():
            field.clear()
        self._info("凭据已保存", "敏感值已存入 Windows Credential Manager，不会写入 JSON。")

    def _refresh_bili_login_status(self) -> None:
        if not hasattr(self, "bili_login_status_label"):
            return
        has_login = has_bili_cookies(self.credentials)
        if has_login:
            self.bili_login_status_label.setText("已保存 B 站登录凭据")
        else:
            self.bili_login_status_label.setText("未登录；公开内容仍会优先匿名访问")
        self.bili_clear_login_button.setEnabled(has_login)

    @safe_slot
    def start_bili_qr_login(self) -> None:
        if self._bili_qr_login_running:
            if self._bili_qr_dialog is not None:
                self._bili_qr_dialog.show()
                self._bili_qr_dialog.raise_()
                self._bili_qr_dialog.activateWindow()
            return

        dialog = QDialog(self)
        dialog.setWindowTitle("B 站扫码登录")
        dialog.setModal(True)
        dialog.setMinimumWidth(360)
        dialog_layout = QVBoxLayout(dialog)
        description = QLabel("请使用手机 B 站客户端扫描二维码，并在手机上确认登录。", dialog)
        description.setWordWrap(True)
        dialog_layout.addWidget(description)

        self._bili_qr_image_label = QLabel("正在生成二维码…", dialog)
        self._bili_qr_image_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._bili_qr_image_label.setFixedSize(280, 280)
        self._bili_qr_image_label.setStyleSheet(
            "QLabel { background: white; color: #333; border: 1px solid #d0d0d0; padding: 8px; }"
        )
        image_row = QHBoxLayout()
        image_row.addStretch(1)
        image_row.addWidget(self._bili_qr_image_label)
        image_row.addStretch(1)
        dialog_layout.addLayout(image_row)

        self._bili_qr_status_label = QLabel("正在连接 B 站…", dialog)
        self._bili_qr_status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._bili_qr_status_label.setWordWrap(True)
        dialog_layout.addWidget(self._bili_qr_status_label)
        privacy = QLabel("登录凭据只保存到 Windows Credential Manager，不会显示或写入 JSON。", dialog)
        privacy.setWordWrap(True)
        dialog_layout.addWidget(privacy)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel, parent=dialog)
        cancel_button = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        if cancel_button is not None:
            cancel_button.setText("取消")
        buttons.rejected.connect(dialog.reject)
        dialog_layout.addWidget(buttons)

        self._bili_qr_dialog = dialog
        dialog.finished.connect(lambda _result, current=dialog: self._on_bili_qr_dialog_finished(current))
        self._bili_qr_cancel_event = threading.Event()
        self._bili_qr_login_running = True
        self.bili_qr_login_button.setEnabled(False)
        threading.Thread(
            target=self._bili_qr_login_worker,
            args=(self._bili_qr_cancel_event,),
            daemon=True,
            name="bili-qr-login",
        ).start()
        dialog.show()

    def _bili_qr_login_worker(self, cancel_event: threading.Event) -> None:
        try:
            service = BiliQrLoginService(self.credentials)
            asyncio.run(service.login(
                on_qrcode=self.bili_qr_ready.emit,
                on_status=self.bili_qr_status.emit,
                cancel_event=cancel_event,
            ))
        except BiliQrLoginCancelled:
            self.bili_qr_finished.emit(False, "")
        except BiliQrLoginError as exc:
            self.bili_qr_finished.emit(False, str(exc))
        except Exception:
            # Third-party exceptions can contain request details. Keep them
            # out of the UI and logs because the QR token is also sensitive.
            self.bili_qr_finished.emit(False, "二维码登录请求失败，请检查网络后重试")
        else:
            self.bili_qr_finished.emit(True, "登录成功，凭据已安全保存")

    def _on_bili_qr_ready(self, image_bytes: bytes) -> None:
        if self._bili_qr_dialog is None or not hasattr(self, "_bili_qr_image_label"):
            return
        pixmap = QPixmap()
        if not pixmap.loadFromData(image_bytes):
            self._bili_qr_status_label.setText("二维码图片加载失败，请重新生成")
            return
        self._bili_qr_image_label.setPixmap(
            pixmap.scaled(
                260,
                260,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.FastTransformation,
            )
        )

    def _on_bili_qr_status(self, message: str) -> None:
        if self._bili_qr_dialog is not None and hasattr(self, "_bili_qr_status_label"):
            self._bili_qr_status_label.setText(message)

    def _on_bili_qr_finished(self, success: bool, message: str) -> None:
        self._bili_qr_login_running = False
        self._bili_qr_cancel_event = None
        self.bili_qr_login_button.setEnabled(True)
        if success:
            self._refresh_bili_login_status()
            dialog = self._bili_qr_dialog
            if dialog is not None:
                dialog.accept()
            self._info("B 站登录成功", message)
        elif message:
            if self._bili_qr_dialog is not None and hasattr(self, "_bili_qr_status_label"):
                self._bili_qr_status_label.setText(message)
            self._info("B 站扫码登录失败", message)

    def _on_bili_qr_dialog_finished(self, dialog: QDialog) -> None:
        if dialog is not self._bili_qr_dialog:
            return
        if self._bili_qr_login_running and self._bili_qr_cancel_event is not None:
            self._bili_qr_cancel_event.set()
        self._bili_qr_dialog = None
        dialog.deleteLater()

    @safe_slot
    def clear_bili_login(self) -> None:
        if QMessageBox.question(
            self,
            "清除 B 站登录",
            "确定要删除本机保存的全部 B 站登录凭据吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        if self._bili_qr_cancel_event is not None:
            self._bili_qr_cancel_event.set()
        clear_bili_cookies(self.credentials)
        self._refresh_bili_login_status()
        self._info("B 站登录已清除", "本机保存的 B 站 Cookie 已删除。")

    @safe_slot
    def save_bili_credentials(self) -> None:
        cookies = {
            cookie_name: field.text().strip()
            for cookie_name, field in self.bili_cookie_fields.items()
        }
        save_bili_cookies(self.credentials, cookies)
        for cookie_name in self.bili_cookie_fields:
            self.bili_cookie_fields[cookie_name].clear()
        self._refresh_bili_login_status()
        if cookies.get("SESSDATA"):
            self._info("B 站凭据已保存", "手动填写的 Cookie 已存入 Windows Credential Manager。")
        else:
            self._info("B 站登录已清除", "未填写 SESSDATA，已清除现有 B 站登录凭据。")

    def show_bili_cookie_help(self) -> None:
        QMessageBox.information(
            self,
            "高级手动获取 B 站 Cookie",
            "推荐优先使用上方的“扫码登录”。仅在扫码不可用时按以下步骤手动填写：\n\n"
            "1. 在浏览器中登录 bilibili.com。\n"
            "2. 按 F12 打开开发者工具，切换到 Network（网络）。\n"
            "3. 刷新 B 站页面，点击任意 bilibili.com 请求。\n"
            "4. 在 Headers → Request Headers → Cookie 中找到对应字段。\n"
            "5. 只复制等号后面的值，分别粘贴到 SESSDATA、bili_jct、buvid3 等字段。\n"
            "6. 点击“保存手动凭据”，再重新扫描兑换码。\n\n"
            "Cookie 等同于登录凭证，请勿发送给他人、截图或粘贴到第三方网站。"
        )

    @safe_slot
    def record_launch_macro(self) -> None:
        """为当前选中游戏录制启动宏（平台依赖型游戏拉起游戏本体的操作）。

        录制的宏保存为 macros/<game_id>/launch.macro 并写入 game.launch_macro 字段，
        后续 launch_script 会在 pre_launch 后播放此宏把游戏拉到前台。
        流程复用 record_macro 的延迟录制机制，用 _record_is_launch 标志区分保存路径。
        """
        row = self._selected_game_row()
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
        self._record_is_stop = False
        # 启动宏通常绑定游戏平台窗口，不复用普通宏的旧目标；倒计时结束时会显式锁定当前前台窗口。
        self._clear_record_target()
        self._info("准备录制启动宏", "请先手动打开游戏平台并定位到游戏图标页面。3 秒后开始录制，录制完成后游戏应已在前台。按 F7 或点击“停止录制（F7）”停止。")
        QTimer.singleShot(3000, self._start_delayed_recording)

    @safe_slot
    def record_stop_macro(self) -> None:
        """Record the GUI actions used to finish a game's lifecycle."""
        row = self._selected_game_row()
        if row < 0 or row >= len(self.games):
            self._info("请选择游戏", "请先在游戏库选择要录制结束宏的游戏")
            return
        self._record_game_id = self.games[row].id
        self._record_name = "stop"
        self._record_is_launch = False
        self._record_is_stop = True
        self._clear_record_target()
        self._info(
            "准备录制结束宏",
            "请先手动打开结束时要操作的程序并定位到目标页面。3 秒后开始录制，完成后按 F7 或点击“停止录制（F7）”。",
        )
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
        self._record_is_stop = False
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
        self._info("已开始录制", "宏录制已正式开始，请执行操作；完成后按 F7 或点击“停止录制（F7）”。")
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
        """切换宏回放暂停/继续状态，并更新按钮文案。

        宏库手动试运行优先：它不经过调度器，暂停要落在独立的
        ManualMacroRunner 上；没有手动运行时才控制调度器里的宏任务。
        """
        runner = self._manual_macro_runner
        if runner is not None:
            # 手动运行体存在时只作用于它：即使它刚结束，也不要落到
            # 调度器分支去误改按钮文案或误停调度。
            if not runner.running:
                return
            if runner.paused:
                runner.resume()
                self.pause_play_btn.setText("暂停播放")
            else:
                runner.pause()
                self.pause_play_btn.setText("继续播放")
            return
        if self.scheduler.is_macro_paused():
            self.scheduler.resume_macro()
            self.pause_play_btn.setText("暂停播放")
        else:
            self.scheduler.pause_macro()
            self.pause_play_btn.setText("继续播放")

    def _stop_playback(self) -> None:
        """停止当前宏回放（宏库手动试运行优先，其次调度器内的宏任务）。"""
        runner = self._manual_macro_runner
        if runner is not None:
            # 同上：手动运行体优先，避免回退到 scheduler.stop() 误停调度。
            if runner.running:
                runner.stop("用户停止")
                self.log_view.appendPlainText("已停止宏回放（游戏进程保持原状，未做清理）")
            return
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
        # Lifecycle macros use independent paths and game fields.
        if getattr(self, "_record_is_launch", False):
            try:
                self._save_launch_macro(macro)
            except Exception as exc:
                self._info("启动宏未保存", str(exc))
                return
            self._record_is_launch = False
            self._record_is_stop = False
            self.reload_data()
            self._info("启动宏已保存", "该游戏启动时会先播放此宏拉起游戏")
            return
        if getattr(self, "_record_is_stop", False):
            try:
                self._save_stop_macro(macro)
            except Exception as exc:
                self._info("结束宏未保存", str(exc))
                return
            self._record_is_stop = False
            self.reload_data()
            self._info("结束宏已保存", "该游戏结束时会先启动结束程序，再播放此宏")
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

    def _save_stop_macro(self, macro: Macro) -> None:
        """Save an end macro and bind it to game.stop_macro."""
        from macro_engine.storage import save_macro
        rel_path = f"macros/{macro.meta.game_id}/stop.macro"
        path = self.base_dir / rel_path
        save_macro(macro, path)
        self.library.update_game(macro.meta.game_id, {"stop_macro": rel_path})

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
        这里是"手动试运行"：不经过调度器，结束后不会关闭游戏或模拟器，
        游戏保持原状由用户接管（见 manual_macro_runner 模块文档）。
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
            self.log_view.appendPlainText(
                "⚠ 未找到目标游戏窗口。宏需要游戏窗口在前台，请手动打开游戏并切换到前台后再试"
                "（手动试运行不会自动启动游戏）"
            )
        # 宏库手动试运行走独立通道：不进调度器，跑完不做关闭收尾，
        # 游戏/模拟器保持原状交还给用户接管。
        self._start_manual_macro_playback(entry, game, loop_count, speed, start_pos)

    def _manual_macro_playback_busy(self) -> bool:
        """当前是否有宏库手动试运行正在播放。"""
        runner = self._manual_macro_runner
        return bool(runner is not None and runner.running)

    def _start_manual_macro_playback(
        self,
        entry: dict,
        game,
        loop_count: int,
        speed: float,
        start_pos: tuple[int, int] | None,
    ) -> None:
        """在独立通道启动宏回放，不经过 Scheduler，也不做任何收尾清理。

        与调度器运行的差别（见 manual_macro_runner 模块文档）：结束后不关闭
        游戏进程、不关闭模拟器实例、不执行 stop_pre_launch/stop_macro，
        也不切换功率模式与发送调度通知，只负责前台宏回放本身。
        """
        if self._manual_macro_playback_busy():
            self._info("宏正在播放", "请先停止当前宏回放再开始新的试运行")
            return
        runner = ManualMacroRunner(
            self.base_dir / entry.get("file", ""),
            loop_count=loop_count,
            speed=speed,
            start_pos=start_pos,
        )
        self._manual_macro_runner = runner
        params_desc = f"循环{loop_count if loop_count > 0 else '∞'}、{speed}x"
        if start_pos:
            params_desc += f"、起始({start_pos[0]},{start_pos[1]})"
        self.log_view.appendPlainText(
            f"开始播放宏：{entry.get('name', '宏')}（{params_desc}，不受调度器管理，"
            f"结束后不会关闭游戏）"
        )
        self.pause_play_btn.setText("暂停播放")
        threading.Thread(
            target=self._manual_macro_worker,
            args=(runner, game.name, entry.get("name", "宏")),
            daemon=True,
            name="manual-macro-playback",
        ).start()

    def _manual_macro_worker(self, runner: ManualMacroRunner, game_name: str, macro_name: str) -> None:
        """后台线程：启动回放并轮询到结束，只回报结果、不做任何进程清理。"""
        try:
            started, message = runner.start()
            if not started:
                self.manual_macro_finished.emit(game_name, macro_name, "failed", message, runner)
                return
            runner.run_until_finished()
            status, detail = runner.result()
        except Exception as exc:
            status, detail = "failed", f"运行异常: {exc}"
        self.manual_macro_finished.emit(game_name, macro_name, status, detail, runner)

    def _on_manual_macro_finished(self, game_name: str, macro_name: str, status: str, detail: str, runner=None) -> None:
        """UI 槽：手动宏回放结束后的日志输出与按钮复位。

        终态信号会带上自己的运行体：若已有更新的试运行接管了
        ``_manual_macro_runner``，这次迟到的结果只记日志、不抢状态。
        """
        if runner is not None and self._manual_macro_runner is not runner:
            # 迟到的旧终态：只留一行日志，不抢状态、不改按钮。
            self.log_view.appendPlainText(f"（忽略迟到的宏回放结果：{macro_name}）")
            return
        self._manual_macro_runner = None
        self.pause_play_btn.setText("暂停播放")
        if status == "success":
            self.log_view.appendPlainText(
                f"宏回放完成：{macro_name}（{game_name} 保持运行，未做关闭清理）"
            )
            return
        if status == "stopped":
            self.log_view.appendPlainText(f"已停止宏回放：{macro_name}（{detail}）")
            return
        self.log_view.appendPlainText(f"宏回放失败：{macro_name}（{detail}）")
        self._info("宏回放失败", detail or "宏未完成回放")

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
        self._reload_guide_query_games()

    def _reload_guide_query_games(self) -> None:
        if not hasattr(self, "guide_query_game_combo"):
            return
        config = self.service.load_all()
        current = self.guide_query_game_combo.currentData()
        self.guide_query_game_combo.blockSignals(True)
        self.guide_query_game_combo.clear()
        for game in config.get("games", []):
            if isinstance(game, dict) and game.get("id"):
                self.guide_query_game_combo.addItem(str(game.get("name", game["id"])), str(game["id"]))
        index = self.guide_query_game_combo.findData(current)
        if index >= 0:
            self.guide_query_game_combo.setCurrentIndex(index)
        elif self.guide_query_game_combo.count():
            self.guide_query_game_combo.setCurrentIndex(0)
        self.guide_query_game_combo.blockSignals(False)
        self._reload_guide_subjects()
        self._reload_local_guide_candidates()

    def _reload_guide_subjects(self, preferred: str | None = None) -> None:
        if not hasattr(self, "guide_query_subject"):
            return
        game_id = str(self.guide_query_game_combo.currentData() or "")
        current = preferred if preferred is not None else self.guide_query_subject.currentText()
        try:
            from bili_guide_service import GuideDiscoveryService
            subjects = GuideDiscoveryService(self.base_dir).list_subjects(game_id) if game_id else []
        except Exception:
            subjects = []
        self.guide_query_subject.blockSignals(True)
        self.guide_query_subject.clear()
        self.guide_query_subject.addItem("全部主题", "")
        for subject in subjects:
            self.guide_query_subject.addItem(subject, subject)
        if current and self.guide_query_subject.findText(current) >= 0:
            self.guide_query_subject.setCurrentText(current)
        elif len(subjects) == 1:
            self.guide_query_subject.setCurrentText(subjects[0])
        else:
            self.guide_query_subject.setCurrentIndex(0)
        self.guide_query_subject.blockSignals(False)

    def _on_guide_game_changed(self, _index: int) -> None:
        self._reload_guide_subjects()
        self._reload_local_guide_candidates()

    def _guide_subject_filter(self) -> str:
        from bili_guide_service import normalize_subject_query
        character = normalize_subject_query(self.guide_query_character.currentText())
        value = character or normalize_subject_query(self.guide_query_subject.currentText())
        return "" if value in {"", "全部主题"} else value

    def _on_guide_query_input_changed(self, source: QComboBox, text: str) -> None:
        if not text:
            self._reload_local_guide_candidates()
            return
        other = self.guide_query_subject if source is self.guide_query_character else self.guide_query_character
        other.blockSignals(True)
        other.setEditText("")
        other.blockSignals(False)
        self._reload_local_guide_candidates()

    def _set_guide_status_filter(self, status: str | None) -> None:
        self._guide_status_filter = status
        self._guide_current_page = 1
        self._reload_local_guide_candidates()

    def _reload_local_guide_candidates(self, *_args) -> None:
        if not hasattr(self, "guide_grid"):
            return
        game_id = str(self.guide_query_game_combo.currentData() or "")
        if not game_id:
            self.guide_status_label.setText("没有可用游戏")
            self._render_guide_gallery([])
            return
        try:
            from bili_guide_service import GuideDiscoveryService
            service = GuideDiscoveryService(self.base_dir)
            visible = service.list_library(game_id=game_id, statuses={"candidate", "confirmed", "failed"}, subject=self._guide_subject_filter())
            for candidate in visible:
                if not getattr(candidate, "thumbnail_path", None):
                    thumbnail = service.ensure_thumbnail(candidate.candidate_id)
                    if thumbnail:
                        candidate.thumbnail_path = thumbnail
            missing_titles = [
                candidate.candidate_id for candidate in visible
                if not getattr(candidate, "video_title", "") and candidate.candidate_id not in self._guide_title_backfill_started
            ]
            if missing_titles:
                self._guide_title_backfill_started.update(missing_titles)
                threading.Thread(
                    target=self._backfill_guide_titles_worker,
                    args=(missing_titles,),
                    daemon=True,
                    name="guide-title-backfill",
                ).start()
            counts = {status: sum(1 for item in visible if item.status == status) for status in ("candidate", "confirmed", "failed")}
            total = len(visible)
            self.guide_status_label.setText(f"{self.guide_query_game_combo.currentText()} · {self._guide_subject_filter() or '全部主题'}    共 {total} 条本地攻略")
            for key, label in ((None, "全部可见"), ("candidate", "待验证"), ("confirmed", "已确认"), ("failed", "抓取失败")):
                count = total if key is None else counts.get(key, 0)
                button = self._guide_status_buttons.get(str(key))
                if button:
                    button.setText(f"{label}  {count}")
                    button.setChecked(self._guide_status_filter == key)
            candidates = visible if self._guide_status_filter is None else [item for item in visible if item.status == self._guide_status_filter]
            self._render_guide_gallery(candidates)
        except Exception as exc:
            self.guide_status_label.setText("本地候选读取失败")
            self._render_guide_gallery([])
            self.log_view.appendPlainText("攻略：读取本地候选失败：" + str(exc)[:160])

    def _backfill_guide_titles_worker(self, candidate_ids: list[str]) -> None:
        try:
            from bili_guide_service import GuideDiscoveryService
            service = GuideDiscoveryService(self.base_dir)
            updated = asyncio.run(service.backfill_video_titles(candidate_ids))
            if updated:
                self.guide_titles_ready.emit()
        except Exception as exc:
            self.log_view.appendPlainText("攻略：回填视频标题失败：" + str(exc)[:160])

    def _render_guide_gallery(self, candidates: list[object]) -> None:
        while self.guide_grid.count():
            item = self.guide_grid.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        total_pages = max(1, (len(candidates) + self._guide_page_size - 1) // self._guide_page_size)
        self._guide_current_page = min(max(1, self._guide_current_page), total_pages)
        start = (self._guide_current_page - 1) * self._guide_page_size
        visible = candidates[start:start + self._guide_page_size]
        game_name = self.guide_query_game_combo.currentText() or "当前游戏"
        if not visible:
            empty = BodyLabel("当前筛选条件下暂无本地攻略图。可以保留筛选条件后点击“在线搜索攻略”补充图库。", self.guide_grid_widget)
            empty.setWordWrap(True)
            self.guide_grid.addWidget(empty, 0, 0, 1, 3)
        else:
            for index, candidate in enumerate(visible):
                card = GuideCard(candidate, game_name, self.guide_grid_widget)
                card.open_requested.connect(self._open_guide_detail)
                self.guide_grid.addWidget(card, index // 3, index % 3)
        self._render_guide_pagination(total_pages)

    def _render_guide_pagination(self, total_pages: int) -> None:
        while self.guide_pagination.count():
            item = self.guide_pagination.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self.guide_pagination.addStretch(1)
        previous = PushButton("上一页", self.guides_page)
        previous.setEnabled(self._guide_current_page > 1)
        previous.clicked.connect(lambda: self._change_guide_page(-1))
        self.guide_pagination.addWidget(previous)
        self.guide_pagination.addWidget(BodyLabel(f"{self._guide_current_page} / {total_pages}", self.guides_page))
        next_button = PushButton("下一页", self.guides_page)
        next_button.setEnabled(self._guide_current_page < total_pages)
        next_button.clicked.connect(lambda: self._change_guide_page(1))
        self.guide_pagination.addWidget(next_button)
        self.guide_pagination.addWidget(BodyLabel("每页显示 12", self.guides_page))

    def _change_guide_page(self, delta: int) -> None:
        self._guide_current_page += delta
        self._reload_local_guide_candidates()

    def _guide_game_name(self, game_id: str) -> str:
        for item in self.service.load_all().get("games", []):
            if isinstance(item, dict) and str(item.get("id")) == str(game_id):
                return str(item.get("name", game_id))
        return str(game_id)

    def _open_guide_detail(self, candidate) -> None:
        from bili_guide_service import GuideDiscoveryService
        service = GuideDiscoveryService(self.base_dir)
        latest = service.get_candidate(candidate.candidate_id) or candidate
        dialog = GuideDetailDialog(latest, service, self._guide_game_name(latest.game_id), self)
        dialog.updated.connect(self._reload_local_guide_candidates)
        dialog.exec()

    def _show_excluded_guides(self) -> None:
        from bili_guide_service import GuideDiscoveryService
        service = GuideDiscoveryService(self.base_dir)
        game_id = str(self.guide_query_game_combo.currentData() or "")
        dialog = ExcludedGuidesDialog(service.list_excluded(game_id), service, self._guide_game_name, self)
        dialog.updated.connect(self._reload_local_guide_candidates)
        dialog.exec()

    def _on_current_page_changed(self, _index: int) -> None:
        if self.stackedWidget.currentWidget() is self.guides_page:
            self._reload_local_guide_candidates()

    @safe_slot
    def query_guides_manually(self) -> None:
        game_id = self.guide_query_game_combo.currentData()
        from bili_guide_service import normalize_subject_query
        character = normalize_subject_query(self.guide_query_character.currentText())
        theme = normalize_subject_query(self.guide_query_subject.currentText())
        subject_kind = "character" if character else "theme"
        subject = character or theme
        active_input = self.guide_query_character if character else self.guide_query_subject
        active_input.setEditText(subject)
        intent = "综合攻略"
        if not game_id:
            self._info("无法查询攻略", "请先选择游戏")
            return
        # 不设最少字数下限：单字角色名（如「诀」）也允许查询，只拦空输入。
        if not subject:
            active_input.setFocus()
            self._info("无法查询攻略", "请输入角色或主题")
            return
        if not self.guide_query_button.isEnabled():
            return
        self.guide_query_button.setEnabled(False)
        self.guide_status_label.setText("正在后台查询 B 站攻略…")
        threading.Thread(target=self._guide_query_worker, args=(str(game_id), subject, intent, subject_kind), daemon=True, name="guide-query").start()

    def _guide_query_worker(self, game_id: str, subject: str, intent: str, subject_kind: str) -> None:
        try:
            from bili_guide_service import GuideDiscoveryService
            service = GuideDiscoveryService(self.base_dir)
            query_id = service.create_manual_query(game_id, subject, intent, subject_kind)
            # The explicit online-search button is a user-requested refresh;
            # do not let the 24-hour local query cache hide newly discovered
            # pinned guide images.
            candidates = asyncio.run(service.discover_manual(game_id, subject, intent, subject_kind=subject_kind, force_refresh=True))
            status = service.last_status.get(query_id, {})
            if status.get("status") == "partial":
                detail = str(status.get("error_message", "评论读取部分失败"))[:160]
                message = f"查询部分完成，共 {len(candidates)} 个候选；{detail}"
            else:
                message = f"查询完成，共 {len(candidates)} 个候选"
            self.guide_query_finished.emit(query_id, candidates, message)
        except Exception as exc:
            self.guide_query_finished.emit("", [], "查询失败：" + str(exc)[:160])

    def _on_guide_query_finished(self, trigger_id: str, candidates: object, message: str) -> None:
        self.guide_query_button.setEnabled(True)
        self._reload_guide_subjects(preferred=self.guide_query_subject.currentText())
        self._reload_local_guide_candidates()
        self.guide_status_label.setText(message)
        self.log_view.appendPlainText("攻略：" + message)
        self._info("攻略查询", message)

    @safe_slot
    def prepare_guide_query_from_event(self) -> None:
        event = getattr(self, "_selected_calendar_event", None)
        if event is None:
            self._info("未选择事件", "请先点击甘特图中的卡池/活动事件")
            return
        game_id = str(getattr(event, "game_id", "") or "")
        game_config = {}
        try:
            from bili_guide_service import GuideDiscoveryService
            service = GuideDiscoveryService(self.base_dir)
            game_config = service.reconcile_games().get(game_id, {})
            subjects = service.event_subjects(event, game_config)
        except Exception as exc:
            subjects = []
            self.log_view.appendPlainText("攻略：无法提取日历事件主题：" + str(exc)[:160])
        game_index = self.guide_query_game_combo.findData(game_id)
        if game_index < 0:
            self._reload_guide_query_games()
            game_index = self.guide_query_game_combo.findData(game_id)
        if game_index < 0:
            self._info("无法带入事件", "事件所属游戏不在当前游戏库中")
            return
        self.guide_query_game_combo.setCurrentIndex(game_index)
        game_labels = {
            re.sub(r"\s+", "", str(value)).lower()
            for value in [game_id, self.guide_query_game_combo.currentText(), *game_config.get("game_aliases", [])]
            if str(value).strip()
        }
        subject = next(
            (
                value for value in subjects
                if re.sub(r"\s+", "", value).lower() not in game_labels
            ),
            str(getattr(event, "title", "") or "").strip(),
        )
        self.guide_query_subject.setEditText(subject)
        self.switchTo(self.guides_page)
        self.guide_query_subject.lineEdit().setFocus()

    @staticmethod
    def _guide_candidates_html(candidates: list[object]) -> str:
        if not candidates:
            return "<span style='color:#8a8f98'>暂无候选。可能尚未扫描、没有结果，或当前来源暂不可用。</span>"
        parts = ["<b>攻略图候选</b>"]
        for candidate in candidates:
            score = float(getattr(candidate, "score", 0) or 0)
            status = {"candidate": "待验证", "confirmed": "已确认", "hidden": "已隐藏", "failed": "抓取失败"}.get(getattr(candidate, "status", ""), getattr(candidate, "status", ""))
            source = str(getattr(candidate, "source_url", ""))
            link = f"<a href='{html.escape(source, quote=True)}'>打开来源</a>" if source else "无来源链接"
            failure = f"；{html.escape(str(getattr(candidate, 'failure_reason', '')))}" if getattr(candidate, "failure_reason", None) else ""
            parts.append(
                f"<p style='margin:5px 0'><b>{html.escape(status)}</b> {score:.0%} ｜ "
                f"{html.escape(str(getattr(candidate, 'author_name', '未知作者')))} ｜ "
                f"{html.escape(str(getattr(candidate, 'source_id', '')))} ｜ {link}<br>"
                f"匹配：{html.escape('、'.join(getattr(candidate, 'match_reasons', []) or []))}{failure}</p>"
            )
        return "".join(parts)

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
        self._selected_calendar_event = event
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
        raw_text = str(getattr(event, "raw_text", "") or "").strip()
        raw_html = (
            html.escape(raw_text)
            .replace("\r\n", "\n")
            .replace("\r", "\n")
            .replace("\n", "<br>")
            if raw_text
            else "暂无缓存的动态原文。"
        )
        link = f"<a href='{html.escape(source_url, quote=True)}'>打开 B 站动态</a>" if source_url else "暂无来源链接"
        self.calendar_event_detail.setHtml(
            f"<h4 style='margin:0 0 6px 0'>{html.escape(str(getattr(event, 'title', '')))}</h4>"
            f"<p style='margin:0; line-height:1.55'>"
            f"游戏：{html.escape(game_name)}&nbsp;&nbsp; 类型：{html.escape(type_display)}&nbsp;&nbsp; 置信度：{getattr(event, 'confidence', 0):.0%}<br>"
            f"开始：{start_time.strftime('%Y-%m-%d %H:%M') if start_time else '未定'}&nbsp;&nbsp; "
            f"结束：{end_time.strftime('%Y-%m-%d %H:%M') if end_time else '未定'}<br>"
            f"来源：{link}</p>"
            f"<p style='margin:10px 0 4px 0'><b>动态原文</b></p>"
            f"<div style='line-height:1.55; white-space:pre-wrap'>{raw_html}</div>"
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
            # 同步前先自动发现缺失的 UID（已有手动填写的不覆盖）
            asyncio.run(tracker.auto_discover_missing())
            events = asyncio.run(tracker.sync(force=True))
            visible_events = [event for event in events if not getattr(event, "calendar_hidden", False)]
            # Queue only card-pool-like events; ordinary calendar activities
            # must not silently trigger media discovery.
            try:
                from bili_guide_service import GuideDiscoveryService, is_pool_event, should_retry_trigger
                guide_service = GuideDiscoveryService(self.base_dir)
                for event in visible_events:
                    # 与日历联动共用同一套卡池判定，避免两条路径口径不一致。
                    if not is_pool_event(event):
                        continue
                    trigger_id = str(getattr(event, "dynamic_id", "") or "")
                    if not trigger_id:
                        continue
                    # 已完成（成功/不适合检索）的事件不再重复检索，避免白白消耗 B 站请求。
                    retry, _reason = should_retry_trigger(guide_service.get_trigger_status(trigger_id))
                    if not retry:
                        continue
                    guide_service.enqueue(
                        "calendar_event",
                        trigger_id,
                        game_id=str(event.game_id),
                        event_snapshot=self._guide_event_snapshot(event),
                    )
                asyncio.run(guide_service.run_queue())
            except Exception as exc:
                # 过去这里只 print 到 stdout，GUI 启动时根本看不到，改为写进界面日志。
                self.log_view.appendPlainText("[日历联动] 攻略图入队失败：" + str(exc)[:160])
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
        self._process_calendar_triggers()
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
                elif event.type == "task_failed":
                    self.runtime_status[event.game_id] = "失败"
                elif event.type == "task_timeout":
                    self.runtime_status[event.game_id] = "超时"
                elif event.type == "log" and event.message.startswith("fail"):
                    self.runtime_status[event.game_id] = "失败"
                self._refresh_game_status_row(event.game_id)
            retry_after_terminal = False
            shutdown_after_completion = False
            if event.type in {"schedule_complete", "schedule_failed"}:
                # 先保存本轮结果，再根据本轮失败/超时结果决定是否重试。
                self._save_last_failed_tasks(event)
                shutdown_after_completion = (
                    event.type == "schedule_complete"
                    and self._active_daily_auto_run
                    and bool(scheduler_config.get("shutdown_after_schedule", False))
                )
                if self._active_daily_auto_run:
                    retry_config = self.service.load_all()["scheduler"]
                    today = datetime.now().date().isoformat()
                    retry_tasks = (
                        self._load_retry_tasks(retry_config)
                        if retry_config.get("retry_failed_on_next_auto_start", False)
                        else []
                    )
                    # 重试预算：每日只补跑一轮。重试轮自身的失败结果会再次写入
                    # last_failed_tasks，若不消费预算就会无限续跑。
                    if should_schedule_daily_retry(
                        is_daily_auto_run=self._active_daily_auto_run,
                        retry_enabled=bool(retry_config.get("retry_failed_on_next_auto_start", False)),
                        retry_used=self._daily_retry_used_date == today,
                        retry_task_count=len(retry_tasks),
                    ):
                        self._daily_retry_tasks = retry_tasks
                        self._daily_retry_used_date = today
                    else:
                        self._daily_retry_tasks = []
                        if retry_tasks:
                            self.log_view.appendPlainText(
                                "🔁 今日失败重试已执行过一次，本轮不再重复重试："
                                + "、".join(task.game.name for task in retry_tasks)
                            )
                    retry_after_terminal = bool(self._daily_retry_tasks)
                self._active_daily_auto_run = False
                if not retry_after_terminal:
                    self._restore_scheduler_power_mode()
            if False and event.type == "task_timeout" and scheduler_config.get("notify_script_log", True):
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
            if False and event.type == "task_failed" and scheduler_config.get("notify_script_log", True):
                threading.Thread(
                    target=self._push_error_notification,
                    args=(event.game_name, list(event.error_lines) or [event.message],
                          list(event.completed_games), event.total),
                    daemon=True, name="notify-task-failure",
                ).start()
            if event.type == "schedule_complete":
                self.overview_status.setText("调度器：空闲")
                self.stop_play_btn.setVisible(False)
                self.pause_play_btn.setVisible(False)
                if shutdown_after_completion:
                    self._schedule_system_shutdown()
                if scheduler_config.get("notify_script_log", True):
                    threading.Thread(
                        target=self._push_run_completion_notification,
                        args=(event,), daemon=True, name="notify-completion",
                    ).start()
            elif event.type == "schedule_failed":
                self.overview_status.setText("璋冨害鍣細绌洪棽")
                self.stop_play_btn.setVisible(False)
                self.pause_play_btn.setVisible(False)
                if scheduler_config.get("notify_script_log", True):
                    threading.Thread(
                        target=self._push_failure_notification,
                        args=(event,), daemon=True, name="notify-run-failure",
                    ).start()
            elif event.type == "task_start":
                self.overview_status.setText(f"调度器：运行中（{event.running_count}）")
            if retry_after_terminal:
                self._start_daily_retry()

    def _push_run_completion_notification(self, event) -> None:
        try:
            import wecom_bot
            completed = [item.get("game_name", "") for item in event.succeeded_tasks]
            ok = wecom_bot.push_completion(completed, event.total)
            detail = wecom_bot.last_notification_failure()
            self.notification_finished.emit(
                "完成通知已发送" if ok else "完成通知发送失败" + (f"：{detail}" if detail else "")
            )
        except Exception as exc:
            self.notification_finished.emit("完成通知发送失败：" + str(exc))

    def _push_failure_notification(self, event) -> None:
        try:
            import ai_analyzer
            import wecom_bot
            failure_items = (
                list(event.failed_tasks)
                + list(event.timeout_tasks)
                + list(event.unfinished_tasks)
            )
            ai_summary = ai_analyzer.analyze_failure_report(failure_items)
            ai_enabled = False
            try:
                ai_enabled = bool(ai_analyzer._load_scheduler().get("ai_enabled", False))
            except Exception:
                ai_enabled = bool(ai_summary)
            ok = wecom_bot.push_failure(
                succeeded_games=[item.get("game_name", "") for item in event.succeeded_tasks],
                total=event.total,
                failed_tasks=event.failed_tasks,
                timeout_tasks=event.timeout_tasks,
                unfinished_tasks=event.unfinished_tasks,
                ai_diagnosis=ai_summary,
                ai_enabled=ai_enabled,
            )
            detail = wecom_bot.last_notification_failure()
            self.notification_finished.emit(
                "失败/超时通知已发送" if ok else "失败/超时通知发送失败" + (f"：{detail}" if detail else "")
            )
        except Exception as exc:
            self.notification_finished.emit("失败/超时通知发送失败：" + str(exc))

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
            detail = wecom_bot.last_notification_failure()
            message = "完成报告已发送" if ok else "完成报告发送失败" + (f"：{detail}" if detail else "")
            if ai_summary:
                message += "（含 AI 异常摘要）"
        except Exception as exc:
            message = "完成报告发送失败：" + str(exc)
        self.notification_finished.emit(message)

    def _push_error_notification(self, game_name: str, error_lines: list[str],
                                  completed_games: list[str], total: int) -> None:
        try:
            import wecom_bot
            ok = wecom_bot.push_error(game_name, error_lines, completed_games, total)
            detail = wecom_bot.last_notification_failure()
            self.notification_finished.emit(
                f"{game_name} 失败通知已发送" if ok else f"{game_name} 失败通知发送失败" + (f"：{detail}" if detail else "")
            )
        except Exception as exc:
            self.notification_finished.emit(f"{game_name} 失败通知发送失败：{exc}")

    def _on_notification_finished(self, message: str) -> None:
        self.log_view.appendPlainText("通知：" + message)

    def _load_retry_tasks(self, scheduler_config: dict) -> list[TaskRequest]:
        """Resolve persisted failures against the current game library."""
        saved = scheduler_config.get("last_failed_tasks", [])
        if not isinstance(saved, list):
            return []
        games_by_id = {str(game.id): game for game in self.games}
        tasks: list[TaskRequest] = []
        seen: set[str] = set()
        for item in saved:
            if not isinstance(item, dict):
                continue
            game_id = str(item.get("game_id", "")).strip()
            game = games_by_id.get(game_id)
            if not game or game.id in seen or not game.enabled or game.tracking_only:
                continue
            if not game.launch_file and not getattr(game, "adapter_id", "") and not getattr(game, "task_mode", ""):
                continue
            task_name = str(item.get("task_name", "") or "")
            if not task_name:
                task_name, _ = self.library.resolve_task(game, "使用游戏默认任务")
            tasks.append(TaskRequest(game=game, task_name=task_name))
            seen.add(game.id)
        return tasks

    def _save_last_failed_tasks(self, event) -> None:
        """Persist only terminal failed/timeout game tasks for the next run."""
        failures = []
        seen: set[str] = set()
        for item in list(event.failed_tasks) + list(event.timeout_tasks) + list(event.unfinished_tasks):
            if not isinstance(item, dict):
                continue
            if str(item.get("kind", "script") or "script") != "script":
                continue
            game_id = str(item.get("game_id", "")).strip()
            if not game_id or game_id in seen:
                continue
            failures.append({
                "game_id": game_id,
                "task_name": str(item.get("task_name", "") or ""),
                "kind": "script",
                "status": str(item.get("status", "failed") or "failed"),
            })
            seen.add(game_id)
        config = self.service.load_all()
        scheduler = config["scheduler"]
        scheduler["last_failed_tasks"] = failures
        scheduler["last_failed_at"] = datetime.now().isoformat(timespec="seconds") if failures else ""
        report = self.service.save_section("scheduler", scheduler)
        if not report.is_healthy:
            self.log_view.appendPlainText("失败任务重试记录保存失败：" + "；".join(issue.message for issue in report.issues))

    def _schedule_system_shutdown(self) -> None:
        """Schedule a delayed Windows shutdown after a successful daily run."""
        if self._shutdown_scheduled:
            return
        command = [
            "shutdown.exe", "/s", "/t", "60",
            "/c", "Automatic game schedule completed",
        ]
        try:
            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creation_flags,
                close_fds=True,
            )
        except Exception as exc:
            self.log_view.appendPlainText(f"自动调度完成后关机启动失败：{exc}")
            return
        self._shutdown_scheduled = True
        self.log_view.appendPlainText("自动调度已全部完成，系统将在 60 秒后关机；可执行 shutdown /a 取消")

    def _start_daily_retry(self) -> None:
        tasks = list(self._daily_retry_tasks)
        self._daily_retry_tasks = []
        if not tasks or self.scheduler.is_running():
            return
        self._prepare_run(tasks)
        if not self._begin_run_with_power_mode(tasks):
            self.log_view.appendPlainText("上一轮失败/超时任务重试提交失败")
            return
        self.log_view.appendPlainText(
            "🔁 每日首轮调度结束，开始重试上一轮失败/超时任务：" +
            "、".join(task.game.name for task in tasks)
        )
        self._active_daily_auto_run = True
        self._notify_scheduler_start(tasks)

    def _maybe_auto_start(self) -> None:
        scheduler = self.service.load_all()["scheduler"]
        schedule_time = str(scheduler.get("schedule_time", ""))
        if not scheduler.get("auto_start_all_checked") or not schedule_time or self.scheduler.is_running():
            return
        now = datetime.now()
        key = f"{now.date().isoformat()}-{schedule_time}"
        if now.strftime("%H:%M") == schedule_time and key != self._last_auto_start_key:
            self._last_auto_start_key = key
            self._shutdown_scheduled = False

            # 候选重试任务在首轮结束后从本轮 terminal event 生成。
            self._daily_retry_tasks = []
            # 新的一天开始，重置重试预算（今天允许一次重试）。
            self._daily_retry_used_date = ""

            # ① 日历联动：检查今天是否有版本更新/维护事件，自动排除对应游戏
            excluded_game_ids: set[str] = set()
            excluded_events: dict[str, str] = {}
            if scheduler.get("calendar_exclude_scheduling", True):
                try:
                    from bili_tracker import BiliTracker
                    tracker = BiliTracker()
                    today_events = tracker.get_today_events()
                    for evt in today_events:
                        if evt.calendar_hidden:
                            continue
                        # AI 分类是日历上展示给用户的最终分类；仅在没有 AI 分类时
                        # 才回退到解析器的低层 event_type，避免“活动”被旧的
                        # version 标记误判为版本更新。
                        if calendar_event_blocks_scheduling(evt):
                            excluded_game_ids.add(evt.game_id)
                            if evt.game_id not in excluded_events:
                                excluded_events[evt.game_id] = evt.title
                except Exception as exc:
                    self.log_view.appendPlainText(f"[日历联动] 检查日历事件失败：{exc}")

            if excluded_game_ids:
                names = "、".join(
                    next((g.name for g in self.games if g.id == gid), gid)
                    for gid in excluded_game_ids
                )
                self.log_view.appendPlainText(
                    f"[日历联动] 检测到 {len(excluded_game_ids)} 个游戏存在版本更新/维护，已自动排除：{names}")

            self.start_checked(
                excluded_game_ids=excluded_game_ids or None,
                excluded_events=excluded_events or None,
                send_start_notification=True,
                is_daily_auto=True,
            )

    # 卡池联动的扫描间隔（秒）。事件入库时间不可控（可能当天很晚才同步到），
    # 因此不再"每天只查一次"，而是周期扫描 + 用持久化状态去重/重试。
    _CALENDAR_TRIGGER_SCAN_SECONDS = 10 * 60

    def _process_calendar_triggers(self) -> None:
        """日历联动扫描：前瞻直播次日→兑换码扫描，卡池开放当天→攻略图搜索。

        由 _poll_events（每 300ms）驱动，用 _last_calendar_trigger_scan_at 节流，
        每 _CALENDAR_TRIGGER_SCAN_SECONDS 真正扫描一次。去重与重试依靠攻略索引里
        持久化的触发状态（而非内存的"今天已跑过"标记），所以：当天晚入库的事件
        会被补触发，上次请求失败的事件也能重试。
        """
        now = datetime.now()
        if self._last_calendar_trigger_scan_at is not None:
            if (now - self._last_calendar_trigger_scan_at).total_seconds() < self._CALENDAR_TRIGGER_SCAN_SECONDS:
                return
        self._last_calendar_trigger_scan_at = now

        try:
            from bili_tracker import BiliTracker
            tracker = BiliTracker()
            all_events = tracker.get_all_events()
        except Exception as exc:
            self.log_view.appendPlainText(f"[日历联动] 获取日历事件失败：{exc}")
            return

        today = now.date()
        # ② 前瞻直播/活动次日 → 兑换码扫描（仍保持每天一次语义）
        if self.service.load_all()["scheduler"].get("calendar_auto_code_scan", True):
            self._scan_preview_code_triggers(tracker, all_events, today)
        # ③ 卡池开放当天 → 攻略图搜索（增量 + 失败重试）
        self._scan_pool_guide_triggers(tracker, all_events, today)

    def _scan_preview_code_triggers(self, tracker, all_events: list, today) -> None:
        """版本前瞻次日 → 兑换码扫描；只有真正入队成功才记当天已扫。"""
        today_str = today.isoformat()
        if self._last_calendar_trigger_date == today_str:
            return
        yesterday = today - timedelta(days=1)
        code_game_ids: list[str] = []
        for evt in all_events:
            if evt.calendar_hidden:
                continue
            # 判断是否为"版本前瞻"类事件：ai_subtype 或标题含关键词
            is_preview = (
                evt.ai_subtype == "版本前瞻"
                or (evt.ai_type == "版本更新" and "前瞻" in (evt.title or ""))
                or (evt.event_type == "version" and "前瞻" in (evt.title or ""))
            )
            if not is_preview:
                continue
            # 事件昨天开始 → 今天触发扫描
            evt_start = (evt.ai_start or evt.start_time).date() if (evt.ai_start or evt.start_time) else None
            if evt_start != yesterday:
                continue
            code_game_ids.append(evt.game_id)
            game_name = tracker.get_game_name(evt.game_id)
            self.log_view.appendPlainText(
                f"[日历联动] 📢 检测到昨日“{evt.title}”，已自动触发 {game_name} 的兑换码扫描")

        if not code_game_ids:
            # 不写当天标记：今天晚些时候同步进来的前瞻事件还能补触发。
            return
        try:
            from bili_code_service import BiliCodeService
            code_service = BiliCodeService(self.base_dir)
            for gid in code_game_ids:
                code_service.enqueue(gid, force=True)
            threading.Thread(
                target=lambda: asyncio.run(code_service.run_queue()),
                daemon=True, name="code-calendar-trigger",
            ).start()
        except Exception as exc:
            self.log_view.appendPlainText(f"[日历联动] 兑换码扫描触发失败：{exc}")
            return
        self._last_calendar_trigger_date = today_str

    def _scan_pool_guide_triggers(self, tracker, all_events: list, today) -> None:
        """卡池开放当天 → 攻略图搜索：增量补触发 + 失败重试 + 全链路留痕。"""
        if not self.service.load_all()["scheduler"].get("calendar_auto_guide_search", True):
            return
        try:
            from bili_guide_service import GuideDiscoveryService, due_calendar_guide_events
            guide_service = GuideDiscoveryService(self.base_dir)
        except Exception as exc:
            self.log_view.appendPlainText(f"[日历联动] 创建攻略图服务失败：{exc}")
            return
        try:
            pending = due_calendar_guide_events(all_events, today, guide_service.get_trigger_status)
        except Exception as exc:
            self.log_view.appendPlainText(f"[日历联动] 筛选待检索卡池事件失败：{exc}")
            return
        for evt, reason in pending:
            trigger_id = str(getattr(evt, "dynamic_id", "") or "")
            if not trigger_id:
                continue
            # 同步入库路径可能已经把它排进队列，避免同一事件重复检索。
            try:
                if guide_service.is_queued(trigger_id):
                    continue
                attempts = guide_service.mark_trigger_attempt(trigger_id)
            except Exception as exc:
                self.log_view.appendPlainText(f"[日历联动] 记录检索尝试失败：{exc}")
                attempts = 1
            game_name = tracker.get_game_name(evt.game_id)
            self.log_view.appendPlainText(
                f"[日历联动] 📢 检测到今天“{evt.title}”卡池开放（{reason}，第 {attempts} 次），"
                f"已触发 {game_name} 的攻略图搜索")
            try:
                # 在后台线程中执行攻略图搜索（带异常捕获，失败结果回写界面日志）。
                threading.Thread(
                    target=self._guide_event_search_worker,
                    args=(trigger_id, self._guide_event_snapshot(evt)),
                    daemon=True, name="guide-calendar-trigger",
                ).start()
            except Exception as exc:
                self.log_view.appendPlainText(f"[日历联动] 攻略图搜索触发失败：{exc}")

    @staticmethod
    def _guide_event_snapshot(event) -> dict:
        """构造字段完整的事件快照（含 AI 对象与起止时间）供检索使用。

        过去缺 ai_subjects/ai_start，服务侧只能从标题重新猜对象，很容易猜空后
        静默跳过；这里直接带上 AI 已提取的对象。
        """
        def iso(value):
            return value.isoformat() if value else None

        return {
            "dynamic_id": str(getattr(event, "dynamic_id", "") or ""),
            "game_id": str(getattr(event, "game_id", "") or ""),
            "event_type": str(getattr(event, "event_type", "activity") or "activity"),
            "title": str(getattr(event, "title", "") or ""),
            "raw_text": str(getattr(event, "raw_text", "") or ""),
            "ai_subtype": str(getattr(event, "ai_subtype", "") or ""),
            "ai_summary": str(getattr(event, "ai_summary", "") or ""),
            "ai_subjects": list(getattr(event, "ai_subjects", []) or []),
            "ai_start": iso(getattr(event, "ai_start", None)),
            "ai_end": iso(getattr(event, "ai_end", None)),
            "start_time": iso(getattr(event, "start_time", None)),
            "end_time": iso(getattr(event, "end_time", None)),
        }

    def _guide_event_search_worker(self, trigger_id: str, snapshot: dict) -> None:
        """后台执行一次日历事件检索，把结果（含失败原因）回写 UI 日志。"""
        try:
            from bili_guide_service import GuideDiscoveryService
            service = GuideDiscoveryService(self.base_dir)
            asyncio.run(service.discover_for_event(snapshot, force_refresh=True))
            status = service.get_trigger_status(trigger_id) or service.last_status.get(trigger_id, {})
            state = str(status.get("status", "") or "unknown")
            detail = str(status.get("error_message", "") or "")
            message = f"[日历联动] 攻略图检索结束：{state}"
            if detail:
                message += f"（{detail[:120]}）"
        except Exception as exc:
            message = f"[日历联动] 攻略图检索异常：{str(exc)[:160]}"
        self.calendar_guide_search_finished.emit(message)

    def _on_calendar_guide_search_finished(self, message: str) -> None:
        self.log_view.appendPlainText(message)
        self._reload_local_guide_candidates()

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
            ram_used = None
            if available is not None and total:
                ram_used = max(0, min(100, (1 - available / total) * 100))
            for key, value, text, threshold in (
                ("cpu", cpu, cpu_text, getattr(self, "cpu_threshold_input", None)),
                ("ram", ram_used, f"可用 {available}/{total} MB", getattr(self, "ram_threshold_input", None)),
                ("gpu", gpu, gpu_text, getattr(self, "gpu_threshold_input", None)),
            ):
                if key not in self.resource_bars:
                    continue
                bar, value_label = self.resource_bars[key]
                bar.setValue(int(value or 0))
                value_label.setText(text)
                limit = threshold.value() if threshold is not None else 80
                danger = key == "ram" and available is not None and available < limit
                danger = danger or (key != "ram" and value is not None and value >= limit)
                near_limit = (
                    key == "ram" and available is not None and available < limit * 1.2
                ) or (
                    key != "ram" and value is not None and value >= limit * 0.8
                )
                color = "#e85d5d" if danger else ("#f59e0b" if near_limit else "#3b82f6")
                bar.setStyleSheet(f"QProgressBar::chunk {{ background: {color}; border-radius: 4px; }}")
            self.resource_threshold_label.setText(
                f"阈值：CPU {self.cpu_threshold_input.value()}% | "
                f"可用内存下限 {self.ram_threshold_input.value()} MB | "
                f"GPU {self.gpu_threshold_input.value()}%"
            )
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
                if self._selected_game_row() == row:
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
        # A real application exit must stop the scheduler before the UI
        # process disappears; otherwise its independently spawned Python
        # scripts can remain alive after the controller closes.
        if self._bili_qr_cancel_event is not None:
            self._bili_qr_cancel_event.set()
        if self.scheduler.is_running():
            self.scheduler.stop()
            self.scheduler.wait(5.0)
        # 宏库手动试运行也必须在真正退出前停下，避免前台键鼠状态残留。
        runner = self._manual_macro_runner
        if runner is not None and runner.running:
            runner.stop("应用退出")
        self._restore_scheduler_power_mode()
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
        # The window may already be hidden in tray mode, so closing it does
        # not necessarily trigger Qt's last-window shutdown automatically.
        app = QApplication.instance()
        if app is not None:
            app.quit()
