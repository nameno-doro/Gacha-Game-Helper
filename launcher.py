"""Unified launcher for mobile game automation scripts — v2 scheduler edition."""
import ctypes
import json
import os
import queue
import re
import shlex
import sys
import threading
import time
import tkinter as tk
from dataclasses import dataclass, asdict, field
from datetime import datetime, timedelta
from pathlib import Path
from tkinter import messagebox, ttk

import ai_analyzer
import game_wizard
import load_monitor
import log_scanner
import mumu_detector
import process_manager
import update_checker
import updater
import wecom_bot
from config_service import ConfigService
from credential_store import CredentialStore
from scheduler import Scheduler, TaskRequest, SchedulerEvent
from version import __version__, VERSION_LABEL
from bili_tracker import BiliTracker, CalendarWindow, ConfigManager as BiliConfigManager

# ---------------------------------------------------------------------------
# Paths & constants
# ---------------------------------------------------------------------------
# 项目根目录：EXE（PyInstaller 打包）下指向 EXE 所在目录，开发环境下指向项目根目录
if getattr(sys, 'frozen', False):
    BASE_DIR = Path(sys.executable).resolve().parent
else:
    BASE_DIR = Path(__file__).resolve().parent
APP_DIR = BASE_DIR / "auto_mobilegame"
CONFIG_DIR = BASE_DIR / "config"
CONFIG_FILE = CONFIG_DIR / "games.json"
STATE_FILE = CONFIG_DIR / "state.json"
LOG_FILE = BASE_DIR / "launcher.log"

TASK_OPTIONS = ["daily", "login", "weekly", "cleanup"]


# ---------------------------------------------------------------------------
# Data model (must match games.json schema)
# ---------------------------------------------------------------------------
@dataclass
class GameEntry:
    id: str
    name: str
    path: str
    start_type: str = "auto"
    launch_file: str = ""
    launch_args: str = ""
    task_profiles: dict = field(default_factory=dict)
    default_task: str = "daily"
    daily_order: int = 0
    enabled: bool = True
    tracking_only: bool = False  # 仅用于 B站日历追踪，不启动、不检测更新
    close_game_after: bool = False
    game_process_names: list = field(default_factory=list)
    concurrent_group: str = "default"
    pre_launch: str = ""
    exclusive: bool = False
    github_repo: str = ""
    update_exclude: list = field(default_factory=list)
    batch_group: str = ""
    # 启动宏文件相对路径（.macro）：非空时在 pre_launch 后、launch_file 前播放，
    # 用于平台依赖型游戏（胜利女神/尘白等）拉起游戏本体，替代硬编码启动脚本
    launch_macro: str = ""

    def folder_path(self) -> Path:
        return Path(self.path)

    def display_status(self) -> str:
        return "已启用" if self.enabled else "已禁用"


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------
def ensure_default_config() -> None:
    service = ConfigService(BASE_DIR)
    service.config_dir.mkdir(parents=True, exist_ok=True)
    if not any(service.paths[name].exists() for name in service.paths):
        service.save_all(service.defaults())


def load_games() -> list[GameEntry]:
    try:
        raw = ConfigService(BASE_DIR).load_games()
        games = [GameEntry(**item) for item in raw]
        games.sort(key=lambda item: item.daily_order)
        return games
    except Exception:
        return []


def save_games(games: list[GameEntry]) -> None:
    payload = [asdict(game) for game in games]
    ConfigService(BASE_DIR).save_section("games", payload)


def log(message: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n"
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(line)


# ---------------------------------------------------------------------------
# Admin elevation
# ---------------------------------------------------------------------------
def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _get_pythonw_exe() -> str:
    """Return path to pythonw.exe if available, else python.exe."""
    exe_dir = os.path.dirname(sys.executable)
    pythonw = os.path.join(exe_dir, "pythonw.exe")
    if os.path.exists(pythonw):
        return pythonw
    return sys.executable


def relaunch_as_admin() -> None:
    """Relaunch the script with admin privileges via UAC."""
    script = str(Path(__file__).resolve())
    params = " ".join(shlex.quote(arg) for arg in sys.argv[1:])
    minimized = "--minimized" in sys.argv or "--boot" in sys.argv
    # Use pythonw.exe (no console) when minimized
    exe = _get_pythonw_exe() if minimized else sys.executable
    show_cmd = 0 if minimized else 1
    try:
        ret = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", exe, f'"{script}" {params}', None, show_cmd
        )
        if ret > 32:
            sys.exit(0)
    except Exception as exc:
        messagebox.showerror("权限不足", f"无法请求管理员权限: {exc}")


# ---------------------------------------------------------------------------
# UI Application
# ---------------------------------------------------------------------------
class LauncherApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(f"手游脚本总控台 {VERSION_LABEL}")
        self.root.geometry("1120x720")
        self.root.minsize(900, 600)

        self.games = load_games()
        self.batch_selected: dict[str, tk.BooleanVar] = {}
        self.game_statuses: dict[str, str] = {}
        self.selected_game_id = tk.StringVar(value="")
        self.selected_task_name = tk.StringVar(value="daily")
        self.event_queue: queue.Queue = queue.Queue()
        self.scheduler = Scheduler(self.event_queue)

        self._running_games: set[str] = set()
        self._completed_game_names: list[str] = []
        self._total_tasks: int = 0
        self._log_baselines: dict = {}  # {game_id: {str(filepath): int}}
        self._notify_script_var = tk.BooleanVar(value=True)
        self._notify_calendar_var = tk.BooleanVar(value=True)

        # Schedule timer state
        self._scheduled_hm: tuple[int, int] | None = None
        self._last_fired_date: str | None = None
        self._tray_icon = None

        self._build_ui()
        self._refresh_table()
        self._poll_resources()
        self._poll_events()
        self._setup_tray_icon()

        # If launched with --minimized, hide window to tray
        if "--minimized" in sys.argv or "--boot" in sys.argv:
            self.root.withdraw()
            self.append_log("[托盘] 已最小化到系统托盘（开机自启）")

        # 初始化 B站更新跟踪器
        self._tracker = BiliTracker()
        self._calendar_win = None
        if BiliConfigManager.is_any_configured():
            threading.Thread(target=self._bg_bili_sync, daemon=True).start()
            # 定时检查今日更新（2小时间隔），开机后首次延迟30秒等同步完成
            self.root.after(30000, self._schedule_bili_check)

    # ------------------------------------------------------------------
    # State persistence (checked games)
    # ------------------------------------------------------------------
    def _load_state(self) -> set[str]:
        """Return set of game ids that were previously checked."""
        try:
            if STATE_FILE.exists():
                data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                return set(data.get("checked_game_ids", []))
        except Exception:
            pass
        return set()

    def _save_state(self) -> None:
        """Persist currently checked game ids to state.json."""
        try:
            checked = [gid for gid, bv in self.batch_selected.items() if bv.get()]
            STATE_FILE.write_text(
                json.dumps({"checked_game_ids": checked}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(1, weight=1)

        # --- Header ---
        header = ttk.Frame(self.root, padding=(12, 10, 12, 6))
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(0, weight=1)

        title_frame = ttk.Frame(header)
        title_frame.grid(row=0, column=0, sticky="w")
        ttk.Label(
            title_frame, text=f"手游脚本总控台 {VERSION_LABEL}",
            font=("Microsoft YaHei UI", 16, "bold"),
        ).pack(anchor="w")
        ttk.Label(
            title_frame, text="任务编排调度 · 负载感知 · 并行执行 · AI诊断",
            font=("Microsoft YaHei UI", 9),
        ).pack(anchor="w", pady=(2, 0))

        action_frame = ttk.Frame(header)
        action_frame.grid(row=0, column=1, sticky="e")

        task_row = ttk.Frame(action_frame)
        task_row.pack(side="top", anchor="e", pady=(0, 6))
        ttk.Label(task_row, text="任务").pack(side="left", padx=(0, 6))
        self.task_combo = ttk.Combobox(
            task_row, textvariable=self.selected_task_name,
            values=TASK_OPTIONS, state="readonly", width=10,
        )
        self.task_combo.pack(side="left")

        btn_row = ttk.Frame(action_frame)
        btn_row.pack(side="top", anchor="e")
        ttk.Button(btn_row, text="启动全部勾选", command=self.start_all_checked).pack(side="left", padx=2)
        ttk.Button(btn_row, text="单独启动选中", command=self.start_selected).pack(side="left", padx=2)
        self.stop_btn = ttk.Button(btn_row, text="停止调度", command=self.stop_scheduler, state="disabled")
        self.stop_btn.pack(side="left", padx=2)
        ttk.Button(btn_row, text="刷新列表", command=self.reload_games).pack(side="left", padx=2)
        ttk.Button(btn_row, text="检查更新", command=self.check_updates_cmd).pack(side="left", padx=2)
        ttk.Button(btn_row, text="打开配置", command=self.open_config_folder).pack(side="left", padx=2)
        ttk.Button(btn_row, text="📅 更新日历", command=self._open_calendar).pack(side="left", padx=2)
        ttk.Button(btn_row, text="➕ 添加游戏", command=self._add_game).pack(side="left", padx=2)

        # --- Main body ---
        body = ttk.Panedwindow(self.root, orient=tk.HORIZONTAL)
        body.grid(row=1, column=0, sticky="nsew", padx=12, pady=(0, 8))
        left = ttk.Frame(body, padding=4)
        right = ttk.Frame(body, padding=4)
        body.add(left, weight=3)
        body.add(right, weight=1)

        # Left: treeview with group column
        left.rowconfigure(0, weight=1)
        left.columnconfigure(0, weight=1)
        tree_frame = ttk.Frame(left)
        tree_frame.grid(row=0, column=0, sticky="nsew")
        tree_frame.rowconfigure(0, weight=1)
        tree_frame.columnconfigure(0, weight=1)

        self.tree = ttk.Treeview(
            tree_frame,
            columns=("batch", "group", "name", "status", "version"),
            show="headings", selectmode="browse",
        )
        self.tree.heading("batch", text="选择")
        self.tree.heading("group", text="分组")
        self.tree.heading("name", text="名称")
        self.tree.heading("status", text="状态")
        self.tree.heading("version", text="版本")
        self.tree.column("batch", width=45, anchor="center")
        self.tree.column("group", width=100, anchor="center")
        self.tree.column("name", width=120, anchor="w")
        self.tree.column("status", width=70, anchor="center")
        self.tree.column("version", width=90, anchor="center")
        self.tree.grid(row=0, column=0, sticky="nsew")
        tree_scroll = ttk.Scrollbar(tree_frame, orient="vertical", command=self.tree.yview)
        tree_scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=tree_scroll.set)
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        self.tree.bind("<ButtonRelease-1>", self._on_tree_click)

        detail_box = ttk.LabelFrame(left, text="当前选择", padding=8)
        detail_box.grid(row=1, column=0, sticky="ew", pady=(6, 0))

        # Read-only info text
        self.detail_text = tk.Text(detail_box, height=6, wrap="word")
        self.detail_text.pack(fill="x")
        self.detail_text.configure(state="disabled")

        # Editable fields
        self.detail_editor = ttk.Frame(detail_box)
        self.detail_editor.pack(fill="x", pady=(4, 0))

        # Right: resource monitor
        monitor_box = ttk.LabelFrame(right, text="资源监控", padding=8)
        monitor_box.pack(fill="both", expand=True)
        monitor_box.columnconfigure(0, weight=1)

        self.cpu_label = ttk.Label(monitor_box, text="CPU: --", font=("Consolas", 11))
        self.cpu_label.grid(row=0, column=0, sticky="w", pady=(0, 4))
        self.cpu_bar = ttk.Progressbar(monitor_box, length=160, mode="determinate")
        self.cpu_bar.grid(row=1, column=0, sticky="ew", pady=(0, 10))

        self.ram_label = ttk.Label(monitor_box, text="RAM: --", font=("Consolas", 11))
        self.ram_label.grid(row=2, column=0, sticky="w", pady=(0, 4))
        self.ram_bar = ttk.Progressbar(monitor_box, length=160, mode="determinate")
        self.ram_bar.grid(row=3, column=0, sticky="ew", pady=(0, 10))

        self.gpu_label = ttk.Label(monitor_box, text="GPU: --", font=("Consolas", 11))
        self.gpu_label.grid(row=4, column=0, sticky="w", pady=(0, 4))
        self.gpu_bar = ttk.Progressbar(monitor_box, length=160, mode="determinate")
        self.gpu_bar.grid(row=5, column=0, sticky="ew", pady=(0, 10))

        ttk.Separator(monitor_box, orient="horizontal").grid(row=6, column=0, sticky="ew", pady=6)
        self.sched_status_label = ttk.Label(monitor_box, text="调度器: 空闲", font=("Microsoft YaHei UI", 10))
        self.sched_status_label.grid(row=7, column=0, sticky="w")
        self.running_label = ttk.Label(monitor_box, text="运行中: 0", font=("Consolas", 10))
        self.running_label.grid(row=8, column=0, sticky="w")
        self.pending_label = ttk.Label(monitor_box, text="队列: 0", font=("Consolas", 10))
        self.pending_label.grid(row=9, column=0, sticky="w")

        # Timeout threshold
        ttk.Separator(monitor_box, orient="horizontal").grid(row=10, column=0, sticky="ew", pady=6)
        timeout_frame = ttk.Frame(monitor_box)
        timeout_frame.grid(row=11, column=0, sticky="ew")
        ttk.Label(timeout_frame, text="超时(分):").pack(side="left")
        self._timeout_var = tk.StringVar(value="10")
        self._timeout_entry = ttk.Entry(timeout_frame, textvariable=self._timeout_var, width=4)
        self._timeout_entry.pack(side="left", padx=(4, 0))
        ttk.Label(timeout_frame, text="并发数:").pack(side="left", padx=(8, 0))
        self._concurrent_var = tk.StringVar(value="2")
        self._concurrent_entry = ttk.Entry(timeout_frame, textvariable=self._concurrent_var, width=3)
        self._concurrent_entry.pack(side="left", padx=(4, 0))
        self._timeout_save_btn = ttk.Button(timeout_frame, text="保存", width=4, command=self._save_timeout_config)
        self._timeout_save_btn.pack(side="left", padx=(4, 0))

        # 通知开关
        sep = ttk.Separator(timeout_frame, orient="vertical")
        sep.pack(side="left", fill="y", padx=(10, 6))
        self._notify_script_var = tk.BooleanVar(value=True)
        self._notify_calendar_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(timeout_frame, text="脚本通知",
            variable=self._notify_script_var,
            command=self._save_notify_config).pack(side="left", padx=(2, 0))
        ttk.Checkbutton(timeout_frame, text="日历通知",
            variable=self._notify_calendar_var,
            command=self._save_notify_config).pack(side="left", padx=(2, 0))
        self._load_timeout_config()

        # Self-scheduling controls
        schedule_frame = ttk.Frame(monitor_box)
        schedule_frame.grid(row=12, column=0, sticky="ew", pady=(6, 0))
        ttk.Label(schedule_frame, text="定时启动(时:分):").pack(side="left")
        self._schedule_time_var = tk.StringVar()
        self._schedule_entry = ttk.Entry(schedule_frame, textvariable=self._schedule_time_var, width=7)
        self._schedule_entry.pack(side="left", padx=(4, 0))
        self._auto_start_var = tk.BooleanVar(value=False)
        self._auto_start_cb = ttk.Checkbutton(schedule_frame, text="自动启动全部勾选",
            variable=self._auto_start_var)
        self._auto_start_cb.pack(side="left", padx=(8, 4))
        self._schedule_save_btn = ttk.Button(schedule_frame, text="保存", width=4,
            command=self._save_schedule_config)
        self._schedule_save_btn.pack(side="left")
        self._boot_start_var = tk.BooleanVar(value=False)
        self._boot_start_cb = ttk.Checkbutton(schedule_frame, text="开机自启",
            variable=self._boot_start_var, command=self._toggle_boot_start)
        self._boot_start_cb.pack(side="left", padx=(8, 4))

        # AI API Key input
        ai_frame = ttk.Frame(monitor_box)
        ai_frame.grid(row=13, column=0, sticky="ew", pady=(6, 0))
        ttk.Label(ai_frame, text="AI Key(DeepSeek):").pack(side="left")
        self._ai_key_var = tk.StringVar()
        self._ai_key_entry = ttk.Entry(ai_frame, textvariable=self._ai_key_var, width=22, show="*")
        self._ai_key_entry.pack(side="left", padx=(4, 0))
        self._ai_save_btn = ttk.Button(ai_frame, text="保存", width=4, command=self._save_ai_config)
        self._ai_save_btn.pack(side="left", padx=(4, 0))

        # --- Log ---
        log_box = ttk.LabelFrame(self.root, text="运行日志", padding=6)
        log_box.grid(row=2, column=0, sticky="nsew", padx=12, pady=(0, 4))
        log_box.columnconfigure(0, weight=1)
        log_box.rowconfigure(0, weight=1)
        self.log_text = tk.Text(log_box, height=7, wrap="word")
        self.log_text.grid(row=0, column=0, sticky="nsew")
        self.log_text.configure(state="disabled")
        log_scroll = ttk.Scrollbar(log_box, orient="vertical", command=self.log_text.yview)
        log_scroll.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=log_scroll.set)

        # --- Footer ---
        footer = ttk.Frame(self.root, padding=(12, 0, 12, 6))
        footer.grid(row=3, column=0, sticky="ew")
        footer.columnconfigure(0, weight=1)
        self.status_text = tk.StringVar(value="准备就绪")
        ttk.Label(footer, textvariable=self.status_text, font=("Microsoft YaHei UI", 9)).grid(
            row=0, column=0, sticky="w"
        )

        # Load persisted configs *after* log/status widgets exist
        self._load_schedule_config()
        self._load_ai_config()
        self._load_notify_config()
        self._load_boot_start_state()

        self.root.rowconfigure(2, weight=0)

    # ------------------------------------------------------------------
    # Table management
    # ------------------------------------------------------------------
    def _refresh_table(self) -> None:
        checked_ids = self._load_state()
        for item in self.tree.get_children():
            self.tree.delete(item)
        for game in self.games:
            if game.id not in self.batch_selected:
                default = game.id in checked_ids if checked_ids else game.enabled
                self.batch_selected[game.id] = tk.BooleanVar(value=default)
            status = self.game_statuses.get(game.id, game.display_status())
            if game.tracking_only:
                status = "仅追踪"
                self.batch_selected[game.id].set(False)
            if not game.enabled:
                status = "待就绪"
                self.batch_selected[game.id].set(False)
            batch_mark = "[x]" if self.batch_selected[game.id].get() else "[  ]"
            group_label = game.concurrent_group or "-"
            ver_str = self._get_version_str(game)
            iid = self.tree.insert(
                "", "end", iid=game.id,
                values=(batch_mark, group_label, game.name, status, ver_str),
            )
            if not game.enabled or game.tracking_only:
                self.tree.item(iid, tags=("disabled",))
        self.tree.tag_configure("disabled", foreground="gray")
        if self.selected_game_id.get() in {g.id for g in self.games}:
            self.tree.selection_set(self.selected_game_id.get())

    def _selected_game(self) -> GameEntry | None:
        current = self.selected_game_id.get()
        for game in self.games:
            if game.id == current:
                return game
        return self.games[0] if self.games else None

    def _on_select(self, _event=None) -> None:
        selected = self.tree.selection()
        if not selected:
            return
        self.selected_game_id.set(selected[0])
        game = self._selected_game()
        if game:
            self._render_detail(game)

    def _on_tree_click(self, event) -> None:
        """Toggle batch checkbox when clicking the batch column."""
        region = self.tree.identify_region(event.x, event.y)
        column = self.tree.identify_column(event.x)
        item = self.tree.identify_row(event.y)
        if region == "cell" and column == "#1" and item:
            game_id = item
            if game_id in self.batch_selected:
                game = self._find_game_by_id(game_id)
                if game and game.enabled:
                    bv = self.batch_selected[game_id]
                    bv.set(not bv.get())
                    self._save_state()
            self._refresh_table()

    def _find_game_by_id(self, game_id: str) -> GameEntry | None:
        for g in self.games:
            if g.id == game_id:
                return g
        return None

    def _find_game_by_name(self, name: str) -> GameEntry | None:
        for g in self.games:
            if g.name == name:
                return g
        return None

    # ------------------------------------------------------------------
    # Detail panel — read-only info + editable controls
    # ------------------------------------------------------------------
    def _render_detail(self, game: GameEntry) -> None:
        ver_str = self._get_version_str(game)
        target, mode = process_manager.find_launch_target(game)
        target_text = "(未找到)" if target is None else str(target)
        task_profiles_str = (
            ", ".join(f"{k}={v}" for k, v in sorted(game.task_profiles.items())) or "(无)"
        )
        lines = [
            f"名称: {game.name}",
            f"标识: {game.id}  路径: {game.path}",
            f"状态: {game.display_status()}  版本: {ver_str}",
            f"启动文件: {game.launch_file or '(自动识别)'}  默认任务: {game.default_task}",
            f"分组: {game.concurrent_group}{' [独占]' if game.exclusive else ''}  顺序: {game.daily_order}",
            f"实际启动目标 ({mode}): {target_text}",
        ]
        self.detail_text.configure(state="normal")
        self.detail_text.delete("1.0", tk.END)
        self.detail_text.insert(tk.END, "\n".join(lines))
        self.detail_text.configure(state="disabled")

        # --- Editable controls ---
        for w in self.detail_editor.winfo_children():
            w.destroy()

        gid = game.id

        # Row 0: 启动参数
        row0 = ttk.Frame(self.detail_editor)
        row0.pack(fill="x", pady=(0, 3))
        ttk.Label(row0, text="启动参数:").pack(side="left")
        args_var = tk.StringVar(value=game.launch_args)
        args_entry = ttk.Entry(row0, textvariable=args_var, width=28)
        args_entry.pack(side="left", padx=(4, 4))
        ttk.Button(row0, text="保存", width=4,
                   command=lambda g=gid, v=args_var: self._save_game_field(g, "launch_args", v.get())
                   ).pack(side="left")

        # Row 1: 完成后关游戏 + 仅追踪 + 分组
        row1 = ttk.Frame(self.detail_editor)
        row1.pack(fill="x", pady=(0, 3))
        close_var = tk.BooleanVar(value=game.close_game_after)
        ttk.Checkbutton(row1, text="完成后关闭游戏",
                        variable=close_var,
                        command=lambda g=gid, v=close_var: self._save_game_field(g, "close_game_after", v.get())
                        ).pack(side="left")
        track_var = tk.BooleanVar(value=game.tracking_only)
        ttk.Checkbutton(row1, text="仅追踪",
                        variable=track_var,
                        command=lambda g=gid, v=track_var: self._save_game_field(g, "tracking_only", v.get())
                        ).pack(side="left", padx=(8, 0))
        ttk.Separator(row1, orient="vertical").pack(side="left", fill="y", padx=(10, 6))
        ttk.Label(row1, text="分组:").pack(side="left")
        concur_var = tk.StringVar(value=game.concurrent_group)
        concur_combo = ttk.Combobox(row1, textvariable=concur_var,
                                    values=["mumu模拟器（并行）", "mumu模拟器（独立）",
                                            "客户端（并行）", "客户端（独立）"],
                                    state="readonly", width=18)
        concur_combo.pack(side="left", padx=(4, 4))
        ttk.Button(row1, text="保存", width=4,
                   command=lambda g=gid, v=concur_var: self._save_game_field(g, "concurrent_group", v.get())
                   ).pack(side="left")

        # Row 1b: pre_launch 编辑 + MuMu 检测
        row1b = ttk.Frame(self.detail_editor)
        row1b.pack(fill="x", pady=(0, 3))
        ttk.Label(row1b, text="启动命令:").pack(side="left")
        pre_var = tk.StringVar(value=game.pre_launch)
        pre_entry = ttk.Entry(row1b, textvariable=pre_var, width=28)
        pre_entry.pack(side="left", padx=(4, 4))
        ttk.Button(row1b, text="保存", width=4,
                   command=lambda g=gid, v=pre_var: self._save_game_field(g, "pre_launch", v.get())
                   ).pack(side="left")
        ttk.Button(row1b, text="🖥️ MuMu 检测", width=12,
                   command=lambda g=gid, pre_v=pre_var, concur_v=concur_var: self._detect_mumu(g, pre_v, concur_v)
                   ).pack(side="left", padx=(6, 0))

        # Row 2: 关闭进程名（逗号分隔）
        row2 = ttk.Frame(self.detail_editor)
        row2.pack(fill="x", pady=(0, 3))
        ttk.Label(row2, text="关闭进程名:").pack(side="left")
        proc_var = tk.StringVar(value=", ".join(game.game_process_names))
        proc_entry = ttk.Entry(row2, textvariable=proc_var, width=30)
        proc_entry.pack(side="left", padx=(4, 4))
        ttk.Button(row2, text="保存", width=4,
                   command=lambda g=gid, v=proc_var: self._save_game_field(
                       g, "game_process_names",
                       [s.strip() for s in v.get().split(",") if s.strip()]
                   )).pack(side="left")

        # Row 3: 上移 / 下移 / 删除
        row3 = ttk.Frame(self.detail_editor)
        row3.pack(fill="x")
        ttk.Button(row2, text="▲ 上移", width=8,
                   command=lambda g=gid: self._move_game(g, -1)
                   ).pack(side="left", padx=(0, 4))
        ttk.Button(row2, text="▼ 下移", width=8,
                   command=lambda g=gid: self._move_game(g, 1)
                   ).pack(side="left")
        self._order_label = ttk.Label(row2, text=f"顺序: {game.daily_order}")
        self._order_label.pack(side="left", padx=(12, 0))

        # 删除按钮（红色，放右边）
        ttk.Separator(row2, orient="vertical").pack(side="right", fill="y", padx=(12, 0))
        del_btn = ttk.Button(row2, text="🗑️ 删除", command=lambda g=gid: self._delete_game(g))
        del_btn.pack(side="right", padx=(0, 4))

    # ------------------------------------------------------------------
    # Game config save
    # ------------------------------------------------------------------
    def _save_game_field(self, game_id: str, field: str, value) -> None:
        """Save a single field of a game to config/games.json."""
        for g in self.games:
            if g.id == game_id:
                setattr(g, field, value)
                break
        save_games(self.games)
        self.append_log(f"[配置] {game_id}.{field} = {value!r}")
        self._refresh_table()
        # Re-select to update detail panel
        game = self._selected_game()
        if game:
            self._render_detail(game)

    def _move_game(self, game_id: str, direction: int) -> None:
        """Move game up (direction=-1) or down (direction=1) in the order list."""
        idx = None
        for i, g in enumerate(self.games):
            if g.id == game_id:
                idx = i
                break
        if idx is None:
            return
        target = idx + direction
        if target < 0 or target >= len(self.games):
            return
        # Swap
        self.games[idx], self.games[target] = self.games[target], self.games[idx]
        # Reassign daily_order
        for i, g in enumerate(self.games):
            g.daily_order = i + 1
        save_games(self.games)
        self._refresh_table()
        self._render_detail(self.games[target])
        # Select the moved game
        self.tree.selection_set(self.games[target].id)

    def _detect_mumu(self, game_id: str,
                     pre_var: tk.StringVar,
                     concur_var: tk.StringVar) -> None:
        """MuMu 检测按钮回调：检测安装 → 选择实例 → 填入配置。"""
        game = self._find_game_by_id(game_id)
        if not game:
            return

        # Step 1: 检测安装
        self.append_log(f"[MuMu] 正在检测 MuMu 模拟器...")
        install = mumu_detector.detect_installation()
        if install is None:
            messagebox.showwarning(
                "未检测到 MuMu 模拟器",
                "未能找到 MuMu 模拟器安装路径。\n\n"
                "请确认：\n"
                "1. MuMu 模拟器已正确安装\n"
                "2. 已至少启动过一次 MuMuManager.exe\n\n"
                "你也可以手动在「启动命令」字段填入：\n"
                "<MuMu安装目录>\\nx_main\\MuMuManager.exe launch --vmindex 0"
            )
            return

        # Step 2: 查询实例列表
        instances = mumu_detector.list_vm_instances(install)
        if not instances:
            messagebox.showwarning(
                "未找到 MuMu 实例",
                f"已在 {install.install_path} 找到 MuMu 模拟器，\n"
                f"但未能获取实例列表（没有 VM 实例或无权限）。\n\n"
                f"将使用默认实例 (index=0)。"
            )
            chosen_index = 0
        else:
            # Step 3: 用户选择实例
            chosen_index = self._ask_vm_instance(instances)
            if chosen_index is None:
                return  # 用户取消

        # Step 4: 生成启动命令并保存
        cmd = mumu_detector.launch_command(install, chosen_index)
        pre_var.set(cmd)
        self._save_game_field(game_id, "pre_launch", cmd)

        # 自动设置并发分组为 mumu
        mumu_group = "mumu模拟器（并行）"
        concur_var.set(mumu_group)
        self._save_game_field(game_id, "concurrent_group", mumu_group)

        self.append_log(
            f"[MuMu] ✓ 已配置: {install.install_path} (VM {chosen_index})"
        )
        messagebox.showinfo(
            "MuMu 配置完成",
            f"已自动填入以下配置：\n\n"
            f"启动命令: {cmd}\n"
            f"并发分组: {mumu_group}\n\n"
            f"安装路径: {install.install_path}\n"
            f"VM 实例: {chosen_index} ({instances[chosen_index].name if chosen_index < len(instances) else ''})"
        )

    def _ask_vm_instance(self, instances: list[mumu_detector.MuMuVMInstance]
                         ) -> int | None:
        """弹出实例选择对话框，返回用户选择的 VM index，取消返回 None。"""
        import tkinter.simpledialog as sd

        dialog = tk.Toplevel(self.root)
        dialog.title("选择 MuMu 实例")
        dialog.geometry("460x300")
        dialog.transient(self.root)
        dialog.grab_set()
        dialog.resizable(False, False)

        ttk.Label(dialog, text="检测到以下 MuMu 虚拟机实例，请选择要启动的：",
                  wraplength=420).pack(pady=(12, 6))

        frame = ttk.Frame(dialog)
        frame.pack(fill="both", expand=True, padx=12, pady=6)

        # 表格
        columns = ("index", "name", "status")
        tree = ttk.Treeview(frame, columns=columns, show="headings",
                            height=6, selectmode="browse")
        tree.heading("index", text="编号")
        tree.heading("name", text="名称")
        tree.heading("status", text="状态")
        tree.column("index", width=50, anchor="center")
        tree.column("name", width=240)
        tree.column("status", width=100, anchor="center")

        for inst in instances:
            status = "● 运行中" if inst.running else "○ 已停止"
            tree.insert("", "end", values=(inst.index, inst.name, status))

        # 默认选中第一个正在运行的，否则选第一个
        default_idx = 0
        for i, inst in enumerate(instances):
            if inst.running:
                default_idx = i
                break
        tree.selection_set(tree.get_children()[default_idx])
        tree.focus(tree.get_children()[default_idx])

        tree.pack(side="left", fill="both", expand=True)
        scrollbar = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        scrollbar.pack(side="right", fill="y")
        tree.configure(yscrollcommand=scrollbar.set)

        result: int | None = None

        def on_ok():
            nonlocal result
            sel = tree.selection()
            if sel:
                values = tree.item(sel[0], "values")
                result = int(values[0])
            dialog.destroy()

        def on_cancel():
            dialog.destroy()

        btn_frame = ttk.Frame(dialog)
        btn_frame.pack(pady=(6, 12))
        ttk.Button(btn_frame, text="取消", command=on_cancel).pack(side="left", padx=6)
        ttk.Button(btn_frame, text="✓ 确认选择", command=on_ok).pack(side="left", padx=6)

        dialog.protocol("WM_DELETE_WINDOW", on_cancel)
        dialog.wait_window()
        return result

    def _delete_game(self, game_id: str) -> None:
        """确认后从所有配置中删除游戏引用（不删实际脚本文件）。"""
        game = self._find_game_by_id(game_id)
        if not game:
            return

        # 确认对话框
        ok = messagebox.askyesno(
            "确认删除",
            f"确定要删除游戏 '{game.name}' ({game.id}) 吗？\n\n"
            "⚠️ 这将从总控台配置中移除该游戏的所有引用：\n"
            "  • config/games.json\n"
            "  • config/bili_tracker.json（含已缓存的动态事件）\n"
            "  • config/state.json（勾选状态）\n\n"
            "✅ 不会删除 auto_mobilegame/ 下的实际脚本文件。",
            parent=self.root,
        )
        if not ok:
            return

        self.append_log(f"===== 删除游戏: {game.name} ({game.id}) =====")

        # 如果调度器正在运行此游戏，先停止
        if self.scheduler.is_running():
            self.scheduler.stop()
            self.stop_btn.configure(state="disabled")
            self.append_log("已停止调度器")

        ok, msg = game_wizard.remove_game_config(game_id)
        if ok:
            self.append_log(f"[删除] {msg}")
            messagebox.showinfo("删除成功", msg)
            self.reload_games()
        else:
            self.append_log(f"[删除失败] {msg}")
            messagebox.showerror("删除失败", msg)

    # ------------------------------------------------------------------
    # Logging
    # ------------------------------------------------------------------
    def append_log(self, message: str) -> None:
        log(message)
        if hasattr(self, "log_text"):
            self.log_text.configure(state="normal")
            self.log_text.insert(tk.END, message + "\n")
            self.log_text.see(tk.END)
            self.log_text.configure(state="disabled")
        if hasattr(self, "status_text"):
            self.status_text.set(message)

    # ------------------------------------------------------------------
    # Config load/save
    # ------------------------------------------------------------------
    def _load_timeout_config(self) -> None:
        """Load timeout_minutes & max_concurrent_scripts from scheduler.json into UI."""
        try:
            cfg = load_monitor.get_scheduler_config()
            self._timeout_var.set(str(cfg.get("timeout_minutes", 10)))
            self._concurrent_var.set(str(cfg.get("max_concurrent_scripts", 2)))
        except Exception:
            self._timeout_var.set("10")
            self._concurrent_var.set("2")

    def _save_timeout_config(self) -> None:
        """Save timeout & concurrent from UI to scheduler.json."""
        raw_timeout = self._timeout_var.get().strip()
        raw_concurrent = self._concurrent_var.get().strip()
        try:
            timeout_val = int(raw_timeout)
            if timeout_val <= 0:
                raise ValueError
        except ValueError:
            self.append_log(f"超时阈值无效: {raw_timeout}（请输入正整数）")
            return
        try:
            concurrent_val = int(raw_concurrent)
            if concurrent_val <= 0:
                raise ValueError
        except ValueError:
            self.append_log(f"并发数无效: {raw_concurrent}（请输入正整数）")
            return
        try:
            import json as _json
            cfg_path = CONFIG_DIR / "scheduler.json"
            cfg = {}
            if cfg_path.exists():
                cfg = _json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["timeout_minutes"] = timeout_val
            cfg["max_concurrent_scripts"] = concurrent_val
            cfg_path.write_text(
                _json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            load_monitor._scheduler_config = None
            self.append_log(f"超时 {timeout_val}分 | 并发 {concurrent_val} 个")
        except Exception as exc:
            self.append_log(f"保存配置失败: {exc}")

    def _load_schedule_config(self) -> None:
        """Load schedule_time and auto_start from scheduler.json into UI."""
        try:
            cfg = load_monitor.get_scheduler_config()
            st = cfg.get("schedule_time", "")
            auto = cfg.get("auto_start_all_checked", False)
            self._schedule_time_var.set(st)
            self._auto_start_var.set(auto)
            self.append_log(f"[定时] 配置文件: schedule_time={st!r}, auto_start={auto}")
            if st:
                self._start_schedule_timer(st)
        except Exception as exc:
            self.append_log(f"[定时] 加载配置失败: {exc}")
            self._schedule_time_var.set("")
            self._auto_start_var.set(False)

    def _save_schedule_config(self) -> None:
        """Save schedule config to scheduler.json and restart timer."""
        raw = self._schedule_time_var.get().strip()
        if raw and not re.match(r"^\d{2}:\d{2}$", raw):
            self.append_log(f"时间格式无效: {raw}（请使用 HH:MM 格式）")
            return
        try:
            import json as _json
            cfg_path = CONFIG_DIR / "scheduler.json"
            cfg = {}
            if cfg_path.exists():
                cfg = _json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["schedule_time"] = raw
            cfg["auto_start_all_checked"] = self._auto_start_var.get()
            cfg_path.write_text(
                _json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            load_monitor._scheduler_config = None
            if raw:
                self._start_schedule_timer(raw)
                self.append_log(f"定时启动已保存: {raw}")
            else:
                self._cancel_schedule_timer()
                self.append_log("定时启动已禁用")
        except Exception as exc:
            self.append_log(f"保存定时配置失败: {exc}")

    def _load_ai_config(self) -> None:
        """Load the AI key from Windows Credential Manager."""
        try:
            self._ai_key_var.set(CredentialStore().get_secret("deepseek_api_key") or "")
        except Exception:
            self._ai_key_var.set("")

    def _save_ai_config(self) -> None:
        """Save the AI key outside JSON configuration."""
        try:
            CredentialStore().set_secret("deepseek_api_key", self._ai_key_var.get().strip())
            self.append_log("AI Key 已保存")
        except Exception as exc:
            self.append_log(f"保存 AI Key 失败: {exc}")

    def _load_notify_config(self) -> None:
        """从 scheduler.json 加载通知开关"""
        try:
            cfg = load_monitor.get_scheduler_config()
            self._notify_script_var.set(cfg.get("notify_script_log", True))
            self._notify_calendar_var.set(cfg.get("notify_calendar", True))
        except Exception:
            self._notify_script_var.set(True)
            self._notify_calendar_var.set(True)

    def _save_notify_config(self) -> None:
        """保存通知开关到 scheduler.json"""
        try:
            import json as _json
            cfg_path = CONFIG_DIR / "scheduler.json"
            cfg = {}
            if cfg_path.exists():
                cfg = _json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["notify_script_log"] = self._notify_script_var.get()
            cfg["notify_calendar"] = self._notify_calendar_var.get()
            cfg_path.write_text(
                _json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            load_monitor._scheduler_config = None
            self.append_log(f"[通知] 脚本通知={'开' if cfg['notify_script_log'] else '关'}"
                           f", 日历通知={'开' if cfg['notify_calendar'] else '关'}")
        except Exception as exc:
            self.append_log(f"保存通知配置失败: {exc}")

    # ------------------------------------------------------------------
    # Schedule timer (polling-based, runs on UI thread)
    # ------------------------------------------------------------------
    def _start_schedule_timer(self, time_str: str) -> None:
        """Store schedule time; actual checking is done in _poll_events."""
        try:
            h, m = map(int, time_str.split(":"))
            self._scheduled_hm = (h, m)
            import datetime as _dt
            now = _dt.datetime.now()
            target = now.replace(hour=h, minute=m, second=0, microsecond=0)
            if target <= now:
                target += _dt.timedelta(days=1)
            delay = (target - now).total_seconds()
            self.append_log(f"定时启动已设定: {time_str} (约 {delay/60:.0f} 分钟后)")
        except Exception as exc:
            self.append_log(f"定时器设置失败: {exc}")
            self._scheduled_hm = None

    def _cancel_schedule_timer(self) -> None:
        """Clear scheduled time."""
        self._scheduled_hm = None
        self._last_fired_date = None

    def _check_schedule(self) -> None:
        """Check if scheduled time is reached; called from _poll_events on UI thread."""
        hm = getattr(self, "_scheduled_hm", None)
        if not hm:
            return
        import datetime as _dt
        now = _dt.datetime.now()
        cur_hm = (now.hour, now.minute)
        today_str = now.strftime("%Y-%m-%d")
        last_fired_date = getattr(self, "_last_fired_date", None)
        if cur_hm == hm and last_fired_date != today_str:
            self._last_fired_date = today_str
            self._auto_scheduled_start()

    def _auto_scheduled_start(self) -> None:
        """Execute scheduled start on the UI thread."""
        # Restore window from tray if hidden
        if not self.root.winfo_viewable():
            self.root.deiconify()
            self.root.lift()
            self.root.focus_force()
            self.append_log("[定时] 窗口已从托盘恢复")
        st = self._schedule_time_var.get().strip()
        if st:
            self._start_schedule_timer(st)
        if not self._auto_start_var.get():
            self.append_log("[定时] 自动启动全部勾选未启用，跳过")
            return
        if self.scheduler.is_running():
            self.append_log("[定时] 调度器正在运行，跳过定时启动")
            return
        self.append_log("[定时] ⏰ 定时启动触发")
        self.start_all_checked()

    # ------------------------------------------------------------------
    # Boot auto-start (Windows registry)
    # ------------------------------------------------------------------
    _BOOT_REG_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
    _BOOT_REG_NAME = "MobileGameLauncher"

    def _load_boot_start_state(self) -> None:
        """Check if boot auto-start is enabled in registry."""
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self._BOOT_REG_KEY, 0, winreg.KEY_READ) as key:
                winreg.QueryValueEx(key, self._BOOT_REG_NAME)
                self._boot_start_var.set(True)
                self.append_log("[开机自启] 已启用")
        except FileNotFoundError:
            self._boot_start_var.set(False)
        except Exception:
            self._boot_start_var.set(False)

    def _toggle_boot_start(self) -> None:
        """Toggle boot auto-start via Windows registry."""
        try:
            import winreg
            if self._boot_start_var.get():
                exe = _get_pythonw_exe()
                script = os.path.abspath(__file__)
                cmd = f'"{exe}" "{script}" --minimized'
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self._BOOT_REG_KEY, 0, winreg.KEY_SET_VALUE) as key:
                    winreg.SetValueEx(key, self._BOOT_REG_NAME, 0, winreg.REG_SZ, cmd)
                self.append_log("[开机自启] 已设置开机自动启动（最小化到托盘）")
            else:
                try:
                    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self._BOOT_REG_KEY, 0, winreg.KEY_SET_VALUE) as key:
                        winreg.DeleteValue(key, self._BOOT_REG_NAME)
                    self.append_log("[开机自启] 已取消开机自动启动")
                except FileNotFoundError:
                    pass
        except Exception as exc:
            self.append_log(f"[开机自启] 设置失败: {exc}")
            self._boot_start_var.set(not self._boot_start_var.get())

    # ------------------------------------------------------------------
    # System tray (pystray)
    # ------------------------------------------------------------------
    def _create_tray_image(self):
        """Create a 32x32 tray icon image."""
        from PIL import Image, ImageDraw
        img = Image.new("RGB", (32, 32), (30, 120, 200))
        draw = ImageDraw.Draw(img)
        draw.text((8, 6), "M", fill="white")
        return img

    def _setup_tray_icon(self) -> None:
        """Create and start system tray icon in a background thread."""
        try:
            import pystray
            from pystray import MenuItem as TrayItem, Menu as TrayMenu
            menu = TrayMenu(
                TrayItem("显示窗口", self._tray_show_window, default=True),
                TrayItem("退出", self._tray_quit),
            )
            self._tray_icon = pystray.Icon(
                "MobileGameLauncher",
                self._create_tray_image(),
                "手游脚本总控台",
                menu,
            )
            self._tray_icon.run_detached()
            self.root.protocol("WM_DELETE_WINDOW", self._minimize_to_tray)
        except ImportError:
            self._tray_icon = None

    def _tray_show_window(self, _icon=None, _item=None) -> None:
        """Restore window from tray."""
        self.root.after(0, self._do_show_window)

    def _do_show_window(self) -> None:
        """Show window on UI thread."""
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()
        # Also restore console window if it was hidden
        try:
            hwnd = ctypes.windll.kernel32.GetConsoleWindow()
            if hwnd:
                ctypes.windll.user32.ShowWindow(hwnd, 1)  # SW_SHOWNORMAL
        except Exception:
            pass

    def _minimize_to_tray(self) -> None:
        """Hide window and console to tray instead of quitting."""
        self.root.withdraw()
        # Also hide the console window if present (python.exe mode)
        try:
            hwnd = ctypes.windll.kernel32.GetConsoleWindow()
            if hwnd:
                ctypes.windll.user32.ShowWindow(hwnd, 0)  # SW_HIDE
        except Exception:
            pass

    def _tray_quit(self, _icon=None, _item=None) -> None:
        """Quit from tray menu."""
        self.root.after(0, self._do_quit)

    def _do_quit(self) -> None:
        """Quit on UI thread."""
        if self._tray_icon:
            self._tray_icon.stop()
        self.root.quit()

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------
    def reload_games(self) -> None:
        self.games = load_games()
        if self.games and self.selected_game_id.get() not in {g.id for g in self.games}:
            self.selected_game_id.set(self.games[0].id)
        self._refresh_table()
        game = self._selected_game()
        if game:
            self._render_detail(game)
        self.append_log("已刷新脚本列表")
        self._version_cache = {}

    def _get_version_str(self, game) -> str:
        repo = getattr(game, "github_repo", None) or ""
        if not repo:
            return "-"
        if not hasattr(self, "_version_cache"):
            self._version_cache = {}
        cache = self._version_cache.get(game.id)
        if cache:
            return cache
        local = update_checker.get_local_version(game)
        if local == "unknown":
            return "?"
        return local

    def check_updates_cmd(self) -> None:
        self.append_log("正在检查更新...（需要断开代理或使用国际网络）")
        try:
            results = update_checker.check_all(self.games, log_func=lambda m: self.append_log(m))
        except Exception as e:
            self.append_log(f"检查更新失败: {e}")
            return
        self._version_cache = {}
        for game, info in results:
            status = info.get("status", "error")
            if status == "skipped":
                self._version_cache[game.id] = "跳过"
            elif status == "latest":
                self._version_cache[game.id] = info.get("local_version", "最新")
            elif status == "outdated":
                lv = info.get("local_version", "?")
                lv2 = info.get("latest_version", "?")
                # 本地版本不可比较（dev/debug/unknown）时显示"可更新->远程版本"
                if lv == "unknown" or lv.lower() in ("dev", "debug"):
                    self._version_cache[game.id] = f"可更新({lv2})"
                else:
                    self._version_cache[game.id] = f"旧{lv}->新{lv2}"
                self.append_log(f"[更新] {game.name}: {lv} -> {lv2}")
            else:
                # error / unknown 状态：显示错误信息
                err_msg = info.get("error", info.get("status", "未知"))
                self._version_cache[game.id] = "?"
                self.append_log(f"[错误] {game.name}: {err_msg}")
        self._refresh_table()
        self.append_log("更新检查完成")

    def update_single_game(self, game) -> None:
        repo = getattr(game, "github_repo", None) or ""
        if not repo:
            messagebox.showinfo("提示", f"{game.name} 不支持自动更新")
            return
        exclude = getattr(game, "update_exclude", None) or []
        self.append_log(f"正在更新 {game.name}...（需要国际网络/代理）")
        ok, msg = updater.update_game(game, repo, exclude)
        if ok:
            self.append_log(f"更新成功: {msg}")
            messagebox.showinfo("更新成功", f"{game.name} 已更新到 {msg}")
        else:
            self.append_log(f"更新失败: {msg}")
            messagebox.showerror("更新失败", f"{game.name}: {msg}")
        self.reload_games()

    def start_all_checked(self) -> None:
        """Collect all checked games and submit to scheduler."""
        if self.scheduler.is_running():
            messagebox.showwarning("提示", "调度器正在运行中，请先停止")
            return
        tasks = []
        task_name = self.selected_task_name.get().strip() or "daily"
        for game in self.games:
            bv = self.batch_selected.get(game.id)
            if bv and bv.get() and game.enabled and not game.tracking_only:
                tasks.append(TaskRequest(game=game, task_name=task_name))
        if not tasks:
            messagebox.showinfo("提示", "没有勾选可执行的脚本")
            return
        self._reset_statuses()
        self._completed_game_names = []
        self._log_baselines = {}
        for t in tasks:
            log_scanner.record_baseline(t.game, self._log_baselines)
        self._total_tasks = len(tasks)
        self.scheduler.submit_tasks(tasks)
        self.scheduler.start()
        self.stop_btn.configure(state="normal")
        self._refresh_table()
        self.append_log(f"一键启动: {len(tasks)} 个任务 (任务类型: {task_name})")
        self._save_state()
        if self._notify_script_var.get():
            game_list = "；".join(t.game.name for t in tasks)
            ok = wecom_bot.push_start(total=len(tasks), game_list=game_list)
            self.append_log(f"[推送] 开始调度 {'已发送' if ok else '发送失败'}")
        else:
            self.append_log("[推送] 开始调度（已关闭通知）")

    def start_selected(self) -> None:
        game = self._selected_game()
        if not game:
            messagebox.showwarning("提示", "没有可启动的脚本")
            return
        if not game.enabled:
            messagebox.showwarning("提示", f"{game.name} 未就绪，无法启动")
            return
        if game.tracking_only:
            messagebox.showinfo("提示", f"{game.name} 为仅追踪游戏，无法启动")
            return
        if self.scheduler.is_running():
            messagebox.showwarning("提示", "调度器正在运行中，请先停止")
            return
        task_name = self.selected_task_name.get().strip() or "daily"
        self._reset_statuses()
        self._completed_game_names = []
        self._log_baselines = {}
        log_scanner.record_baseline(game, self._log_baselines)
        self._total_tasks = 1
        self.scheduler.submit_tasks([TaskRequest(game=game, task_name=task_name)])
        self.scheduler.start()
        self.stop_btn.configure(state="normal")
        self._refresh_table()
        self.append_log(f"单独启动: [{game.name}] {task_name}")

    def _add_game(self) -> None:
        """弹出游戏名输入框 → 询问完整/仅追踪 → 调用对应向导 → 刷新列表。"""
        from tkinter import simpledialog
        game_name = simpledialog.askstring("添加游戏", "请输入游戏中文名:", parent=self.root)
        if not game_name or not game_name.strip():
            return

        name = game_name.strip()

        # 询问添加模式：完整 vs 仅追踪
        choice = messagebox.askyesnocancel(
            "添加模式",
            f"请选择 '{name}' 的添加模式：\n\n"
            "「是」= 完整添加（克隆脚本仓库 + 安装依赖 + 全部配置）\n"
            "「否」= 仅追踪B站官号（只配置更新日历，不参与调度）\n"
            "「取消」= 放弃添加",
            parent=self.root,
        )

        if choice is None:  # 取消
            return

        if choice:  # 完整添加
            self.append_log(f"===== 完整添加: {name} =====")
            result = game_wizard.run_wizard(self.root, name, log_callback=self.append_log)
        else:  # 仅追踪B站
            self.append_log(f"===== 仅追踪B站: {name} =====")
            result = game_wizard.run_tracking_wizard(self.root, name, log_callback=self.append_log)

        if result:
            self.append_log(result)
            messagebox.showinfo("添加成功", result)
            self.reload_games()
        else:
            self.append_log("添加游戏已取消")

    def stop_scheduler(self) -> None:
        self.scheduler.stop()
        self.stop_btn.configure(state="disabled")

    def open_config_folder(self) -> None:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(CONFIG_DIR))
        except Exception as exc:
            messagebox.showerror("错误", f"无法打开配置目录: {exc}")

    # ------------------------------------------------------------------
    # B站更新跟踪器集成
    # ------------------------------------------------------------------
    def _bg_bili_sync(self) -> None:
        """后台同步 B站动态，发现新事件时 AI 汇总推送（每天最多一次）"""
        try:
            import asyncio
            # 收集新事件，不单独推送
            collected: list[tuple[str, object]] = []
            def collector(gname, evt):
                # 只收集用户关心的类型
                if BiliTracker.is_notifiable_event(evt):
                    collected.append((gname, evt))

            new_events = asyncio.run(self._tracker.sync(push_callback=collector))

            if new_events:
                self.root.after(0, self.append_log,
                    f"[BiliTracker] 同步完成，发现 {len(new_events)} 个新事件")
                self.root.after(0, self._push_batch_summary, collected)

        except Exception as exc:
            self.root.after(0, self.append_log, f"[BiliTracker] 后台同步失败: {exc}")

    def _push_batch_summary(self, items: list[tuple[str, object]]) -> None:
        """将一批新事件汇总成 1~2 条企业微信消息推送（每个事件一生只推一次）"""
        if not items:
            return

        # 持久化已推送 event_id 去重
        state = self._load_bili_state()
        pushed_ids = set(state.get("pushed_event_ids", []))
        new_items = [(g, e) for g, e in items if e.dynamic_id not in pushed_ids]
        if not new_items:
            self.root.after(0, self.append_log,
                "[BiliTracker] 这些事件已推送过，跳过")
            return

        # 每日限频：同一天只推一次 AI 汇总（不影响 event_id 持久化）
        today = time.strftime("%Y-%m-%d")
        if state.get("last_summary_push") == today:
            # 即使日期限频了，也要把 new_items 的 ID 记下来，避免下次再扫到
            new_ids = [e.dynamic_id for _, e in new_items]
            self._save_bili_state({"pushed_event_ids": list(pushed_ids | set(new_ids))})
            self.root.after(0, self.append_log,
                "[BiliTracker] 今日已推送过汇总，新事件 ID 已记录（明天推送）")
            return

        # 日历通知开关
        if not self._notify_calendar_var.get():
            self.root.after(0, self.append_log,
                "[BiliTracker] 日历通知已关闭，跳过推送")
            return

        # 构建 AI 输入数据
        events_data = []
        for gname, evt in new_items:
            events_data.append({
                "game_name": gname,
                "event_type": evt.event_type,
                "title": evt.title,
                "raw_text": evt.raw_text,
                "start_time": evt.start_time.strftime("%Y-%m-%d") if evt.start_time else "",
                "source_url": evt.source_url,
            })

        # 尝试 AI 汇总
        ai_result = ai_analyzer.summarize_updates(events_data)
        if ai_result:
            ok = wecom_bot._send_markdown(ai_result)
            if ok:
                new_ids = [e.dynamic_id for _, e in new_items]
                pushed_ids |= set(new_ids)
                self._save_bili_state({
                    "last_summary_push": today,
                    "pushed_event_ids": list(pushed_ids),
                })
            self.root.after(0, self.append_log,
                f"[BiliTracker] AI 汇总推送 {'OK' if ok else 'FAIL'}")
            return

        # AI 失败或无结果，回退模板
        self._push_batch_template(new_items)

    def _push_batch_template(self, items: list[tuple[str, object]]) -> None:
        """模板汇总推送（AI 失败时的回退方案）"""
        pass

    # ------------------------------------------------------------------
    # state 读写
    # ------------------------------------------------------------------
    def _load_bili_state(self) -> dict:
        """读取 state.json 中 bili_tracker 字段"""
        try:
            if STATE_FILE.exists():
                state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                return state.get("bili_tracker", {})
        except Exception:
            pass
        return {}

    def _save_bili_state(self, updates: dict) -> None:
        """更新 state.json 中 bili_tracker 字段"""
        try:
            state = {}
            if STATE_FILE.exists():
                state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if "bili_tracker" not in state:
                state["bili_tracker"] = {}
            state["bili_tracker"].update(updates)
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            STATE_FILE.write_text(
                json.dumps(state, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 推送逻辑
    # ------------------------------------------------------------------
    def _check_today_updates(self) -> None:
        """今日更新提醒：用 AI 汇总今日事件后推送（每天最多一次，已推事件不重复）"""
        if not self._notify_calendar_var.get():
            return
        try:
            today = time.strftime("%Y-%m-%d")
            bili_state = self._load_bili_state()
            if bili_state.get("today_push_date") == today:
                return

            today_events = self._tracker.get_today_events()
            # 只推送用户关心的类型（版更/维护/活动/卡池/皮肤）
            today_events = [e for e in today_events if BiliTracker.is_notifiable_event(e)]
            if not today_events:
                return

            # 过滤掉已推送过的事件
            pushed_ids = set(bili_state.get("pushed_event_ids", []))
            new_events = [e for e in today_events if e.dynamic_id not in pushed_ids]
            if not new_events:
                # 今日事件全部已推过，只标记日期防重查
                self._save_bili_state({"today_push_date": today})
                return

            # 构建 AI 输入
            events_data = []
            for evt in new_events:
                gname = self._tracker.get_game_name(evt.game_id)
                events_data.append({
                    "game_name": gname,
                    "event_type": evt.event_type,
                    "title": evt.title,
                    "raw_text": evt.raw_text,
                    "start_time": evt.start_time.strftime("%Y-%m-%d") if evt.start_time else "",
                    "source_url": evt.source_url,
                })

            # AI 汇总
            ai_result = ai_analyzer.summarize_updates(events_data)
            content = ai_result if ai_result else self._build_today_template(new_events)
            if not content:
                return

            ok = wecom_bot._send_markdown(content)
            if ok:
                new_ids = [e.dynamic_id for e in new_events]
                pushed_ids |= set(new_ids)
                self._save_bili_state({
                    "today_push_date": today,
                    "pushed_event_ids": list(pushed_ids),
                })
                self.root.after(0, self.append_log,
                    f"[BiliTracker] 今日更新提醒 OK")
            else:
                self.root.after(0, self.append_log,
                    f"[BiliTracker] 今日更新提醒 FAIL")
        except Exception as exc:
            self.root.after(0, self.append_log, f"[BiliTracker] 检查今日更新失败: {exc}")

    def _build_today_template(self, events: list) -> str:
        """今日提醒模板（AI 失败时的回退），每个游戏只取一条"""
        seen_games = set()
        lines = ["## 今日更新提醒\n"]
        for evt in events:
            gname = self._tracker.get_game_name(evt.game_id)
            if gname in seen_games:
                continue
            seen_games.add(gname)
            title_short = evt.title[:60].replace("#", "").strip() or "新内容即将上线"
            lines.append(f"**{gname}**\n> {title_short}\n> [查看详情]({evt.source_url})\n")
        return "\n".join(lines) if len(lines) > 1 else ""

    def _check_tomorrow_alarms(self) -> None:
        """明天更新预告：事件前一天推送提醒（每条每天最多一次）"""
        if not self._notify_calendar_var.get():
            return
        try:
            now = datetime.now()
            tomorrow_str = (now + timedelta(days=1)).strftime("%Y-%m-%d")
            bili_state = self._load_bili_state()
            sent = bili_state.get("calendar_sent", {})

            for evt in self._tracker.get_all_events():
                if not BiliTracker.is_notifiable_event(evt):
                    continue
                if not evt.start_time:
                    continue
                date_str = evt.start_time.strftime("%Y-%m-%d")
                if date_str != tomorrow_str:
                    continue

                gname = self._tracker.get_game_name(evt.game_id)
                alarm_key = f"{evt.game_id}|{evt.event_type}|{date_str}"
                if sent.get(alarm_key) == "tomorrow":
                    continue

                content = (
                    f"## 明天更新预告\n\n"
                    f"**{gname}**\n"
                    f"> {evt.title[:60].replace('#', '').strip()}\n"
                    f"> 明天就要更新啦，提前做好准备哦！\n"
                    f"> [查看详情]({evt.source_url})\n"
                )
                ok = wecom_bot._send_markdown(content)
                if ok:
                    sent[alarm_key] = "tomorrow"

            if sent != bili_state.get("calendar_sent", {}):
                self._save_bili_state({"calendar_sent": sent})

        except Exception as exc:
            self.root.after(0, self.append_log, f"[BiliTracker] 明天预告检查失败: {exc}")

    def _schedule_bili_check(self) -> None:
        """定时检查（每2小时）：今日提醒 + 明天预告"""
        self._check_today_updates()
        self._check_tomorrow_alarms()
        self.root.after(7200 * 1000, self._schedule_bili_check)

    def _open_calendar(self) -> None:
        """打开日历窗口"""
        if self._calendar_win and self._calendar_win.win.winfo_exists():
            self._calendar_win.win.lift()
            self._calendar_win.win.focus()
            return
        try:
            self._calendar_win = CalendarWindow(self.root, self._tracker)
        except Exception as exc:
            messagebox.showerror("错误", f"无法打开日历窗口: {exc}")

    def _reset_statuses(self) -> None:
        for game in self.games:
            self.game_statuses[game.id] = "等待中" if game.enabled else "待就绪"

    # ------------------------------------------------------------------
    # Event polling (scheduler -> UI)
    # ------------------------------------------------------------------
    def _poll_events(self) -> None:
        """Poll scheduler events and check scheduled start time."""
        try:
            while True:
                event: SchedulerEvent = self.event_queue.get_nowait()
                self._handle_event(event)
        except queue.Empty:
            pass
        self._check_schedule()
        self.root.after(200, self._poll_events)

    def _handle_event(self, event: SchedulerEvent) -> None:
        if event.type in ("log", "task_start", "task_done"):
            self.append_log(event.message)
            if hasattr(event, "error_lines") and event.error_lines:
                for line in event.error_lines:
                    self.append_log(f"  ⚠ {line}")
        if event.type == "task_start":
            self.game_statuses[event.game_id] = "运行中"
            self._running_games.add(event.game_id)
        elif event.type == "task_done":
            self.game_statuses[event.game_id] = "已完成"
            self._running_games.discard(event.game_id)
            self._completed_game_names.append(event.game_name)
        elif event.type == "task_timeout":
            self.append_log(event.message)
            if hasattr(event, "error_lines") and event.error_lines:
                for line in event.error_lines:
                    self.append_log(f"  ⚠ {line}")
            if hasattr(event, "ai_diagnosis") and event.ai_diagnosis:
                self.append_log(f"  🤖 AI: {event.ai_diagnosis}")
            if self._notify_script_var.get():
                ok = wecom_bot.push_timeout(
                    completed_games=list(self._completed_game_names),
                    total=self._total_tasks,
                    timeout_game=event.game_name,
                    error_lines=event.error_lines if hasattr(event, "error_lines") else [],
                    ai_diagnosis=event.ai_diagnosis if hasattr(event, "ai_diagnosis") else "",
                )
                self.append_log(f"[推送] 超时告警 {'已发送' if ok else '发送失败'}")
        elif event.type == "schedule_complete":
            self.append_log(event.message)
            self.stop_btn.configure(state="disabled")
            for gid in list(self._running_games):
                self.game_statuses[gid] = "已完成"
            self._running_games.clear()
            # AI summary of failed tasks across all completed games
            ai_summary = ""
            try:
                games_summary = []
                for game_name in self._completed_game_names:
                    game = self._find_game_by_name(game_name)
                    if game:
                        baseline = self._log_baselines.get(game.id, {})
                        summary = log_scanner.scan_task_summary(game, baseline_sizes=baseline)
                        if summary["failed"]:
                            games_summary.append(summary)
                if games_summary:
                    ai_summary = ai_analyzer.analyze_completion(games_summary)
                    if ai_summary:
                        self.append_log(f"  🤖 AI总结: {ai_summary}")
            except Exception:
                pass
            if self._notify_script_var.get():
                ok = wecom_bot.push_completion(
                    completed_games=list(self._completed_game_names),
                    total=self._total_tasks,
                    ai_summary=ai_summary,
                )
                self.append_log(f"[推送] 完成报告 {'已发送' if ok else '发送失败'}")

        if self.scheduler.is_running():
            self.sched_status_label.configure(text="调度器: 运行中")
        else:
            self.sched_status_label.configure(text="调度器: 空闲")
        self.running_label.configure(text=f"运行中: {event.running_count}")
        self.pending_label.configure(text=f"队列: {event.pending_count}")
        self._refresh_table()

    # ------------------------------------------------------------------
    # Resource monitor polling
    # ------------------------------------------------------------------
    def _poll_resources(self) -> None:
        cpu = load_monitor.get_cpu_percent()
        if cpu is not None:
            self.cpu_label.configure(text=f"CPU: {cpu:5.1f}%")
            self.cpu_bar["value"] = cpu
        else:
            self.cpu_label.configure(text="CPU: --")

        avail_mb = load_monitor.get_available_ram_mb()
        total_mb = load_monitor.get_total_ram_mb()
        if total_mb > 0:
            used_pct = 100.0 * (1.0 - avail_mb / total_mb)
            self.ram_label.configure(text=f"RAM: {avail_mb // 1024}GB 可用 / {total_mb // 1024}GB")
            self.ram_bar["value"] = used_pct
        else:
            self.ram_label.configure(text="RAM: --")

        gpu = load_monitor.get_gpu_percent()
        if gpu is not None:
            self.gpu_label.configure(text=f"GPU: {gpu:5.1f}%")
            self.gpu_bar["value"] = gpu
        else:
            self.gpu_label.configure(text="GPU: --")

        self.root.after(2000, self._poll_resources)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main() -> None:
    # 全局崩溃兜底：必须在所有其他逻辑之前安装，
    # 确保后续任何未捕获异常（槽函数/线程/调度器）都写入 crash.log 而非被
    # pythonw 无控制台环境静默吞掉。
    from app_ui.crash_guard import install as _install_crash_guard
    _install_crash_guard()

    if "--version" in sys.argv or "-V" in sys.argv:
        print(f"手游脚本总控台 {VERSION_LABEL}")
        sys.exit(0)

    # If minimized mode, detach from any console window
    minimized = "--minimized" in sys.argv or "--boot" in sys.argv
    if minimized:
        try:
            ctypes.windll.kernel32.FreeConsole()
        except Exception:
            pass

    # Try admin elevation; fall back to non-elevated if user declines UAC
    if not is_admin():
        if not minimized:
            print("提权中... 请在弹出的 UAC 窗口点击 是")
            print("如果 UAC 弹窗未出现，将自动以普通权限运行")
        relaunch_as_admin()

    if not minimized:
        print("正在加载配置...")
    ensure_default_config()
    from ui_entry import run
    try:
        raise SystemExit(run(BASE_DIR, GameEntry))
    except RuntimeError as exc:
        print(str(exc))
        print("请先安装界面依赖后再启动。")


if __name__ == '__main__':
    main()
