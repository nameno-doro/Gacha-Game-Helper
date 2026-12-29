"""L3 E2E / GUI 冒烟测试（docs/自动化测试方案.md 第 2.4 节）。

从黑盒清单 83 项中挑选可在 headless（``QT_QPA_PLATFORM=offscreen``）复现的
核心项自动化，覆盖启动、游戏库、设置、日历、宏库、托盘六大类。

真机项（真实宏回放、真实 MuMu 启动、真实通知送达、真实更新下载）继续留在
``docs/黑盒测试清单.md`` 人工执行，不在此文件自动化。

约定：
- 只断言状态（事件数、文案、落盘 JSON 值），不断言像素，避免 CI 抖动；
- 全部通过 ``tmp_path`` 隔离，绝不写用户真实 config/data/macros。
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.e2e

PROJECT_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# 公共 fixture
# ---------------------------------------------------------------------------

@pytest.fixture()
def gui_env(tmp_path: Path, monkeypatch):
    """把 bili_tracker 全局路径重定向到 tmp，避免窗口构造读取真实日历缓存。"""
    import bili_tracker

    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(bili_tracker, "BASE_DIR", tmp_path)
    monkeypatch.setattr(bili_tracker, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(bili_tracker, "CONFIG_PATH", config_dir / "bili_tracker.json")
    return tmp_path


@pytest.fixture()
def main_window(gui_env, monkeypatch, qtbot):
    """构造一个 offscreen MainWindow；托盘、开机自启、网络能力全部打桩。"""
    import tray_service
    from app_ui import main_window as mw
    from launcher import GameEntry

    monkeypatch.setattr(tray_service.TrayService, "start", lambda self: True)
    monkeypatch.setattr(tray_service.TrayService, "stop", lambda self: None)
    monkeypatch.setattr(mw, "set_boot_start", lambda *a, **k: None)

    window = mw.MainWindow(gui_env, GameEntry)
    qtbot.addWidget(window)
    try:
        yield window
    finally:
        # 停掉所有周期定时器，避免测试间事件循环被后台任务干扰。
        for timer_name in (
            "timer", "resource_timer", "calendar_timer", "code_sync_timer",
            "calendar_reminder_timer", "status_reset_timer",
        ):
            timer = getattr(window, timer_name, None)
            if timer is not None:
                timer.stop()
        window._quitting = True


def stop_timers(window) -> None:
    """显式停止窗口内的周期定时器（供未使用 main_window fixture 的用例）。"""
    for timer_name in (
        "timer", "resource_timer", "calendar_timer", "code_sync_timer",
        "calendar_reminder_timer", "status_reset_timer",
    ):
        timer = getattr(window, timer_name, None)
        if timer is not None:
            timer.stop()


# ---------------------------------------------------------------------------
# 一、启动
# ---------------------------------------------------------------------------

class StartupSmokeTests:
    """黑盒 1.1 / 1.2 / 1.3 / 1.4：启动、版本号、首次创建配置、窗口标题。"""

    def test_main_window_starts_offscreen_without_crash(self, main_window):
        """1.1 主窗口 offscreen 启动不崩溃，六个页面全部注册。"""
        window = main_window
        window.show()
        assert window.isVisible() is True
        assert "抽卡手游助手" in window.windowTitle()
        titles = {
            window.stackedWidget.widget(index).objectName()
            for index in range(window.stackedWidget.count())
        }
        assert len(titles) >= 6, f"页面数量异常：{titles}"

    def test_version_flag_prints_label_without_side_effects(self, monkeypatch, capsys):
        """1.2 ``--version`` 输出版本号后正常退出（不触发提权/UI）。"""
        import app_ui.crash_guard as crash_guard
        import launcher
        from version import VERSION_LABEL

        # 不安装崩溃兜底：避免把 crash.log 写进项目根目录。
        monkeypatch.setattr(crash_guard, "install", lambda *a, **k: None)
        monkeypatch.setattr(launcher, "is_admin", lambda: True)
        monkeypatch.setattr(sys, "argv", ["launcher.py", "--version"])

        with pytest.raises(SystemExit) as excinfo:
            launcher.main()
        assert excinfo.value.code == 0
        assert VERSION_LABEL in capsys.readouterr().out

    def test_first_launch_creates_default_config_files(self, tmp_path: Path, monkeypatch):
        """1.3 首次启动自动创建 config/ 与全部默认配置文件。"""
        import launcher

        monkeypatch.setattr(launcher, "BASE_DIR", tmp_path)
        launcher.ensure_default_config()

        config_dir = tmp_path / "config"
        assert config_dir.is_dir()
        for name in (
            "games.json", "scheduler.json", "state.json", "macros.json",
            "bili_tracker.json", "network.json", "bili_codes.json", "bili_guides.json",
        ):
            assert (config_dir / name).is_file(), f"缺少默认配置 {name}"
        # 幂等：再次调用不会冲掉已有内容。
        (config_dir / "scheduler.json").write_text(
            json.dumps({"timeout_minutes": 33}), encoding="utf-8"
        )
        launcher.ensure_default_config()
        assert json.loads((config_dir / "scheduler.json").read_text(encoding="utf-8"))["timeout_minutes"] == 33


class OverviewSmokeTests:
    """黑盒 2.x：概览页资源监控与调度状态显示。"""

    def test_resource_row_shows_cpu_memory_and_queue(self, main_window, monkeypatch):
        """2.1 / 2.2 概览页显示 CPU、内存、GPU 与运行/队列数量。"""
        import load_monitor

        monkeypatch.setattr(load_monitor, "get_cpu_percent", lambda: 12.5)
        monkeypatch.setattr(load_monitor, "get_available_ram_mb", lambda: 8192)
        monkeypatch.setattr(load_monitor, "get_total_ram_mb", lambda: 16384)
        monkeypatch.setattr(load_monitor, "get_gpu_percent", lambda: 33.0)

        window = main_window
        window._refresh_resources()

        text = window.resource_label.text()
        # _refresh_resources 用 f"{cpu:.0f}%" 格式化，12.5 会按银行家舍入显示为 12%。
        assert "CPU: 12%" in text
        assert "8192/16384 MB" in text
        assert "GPU: 33%" in text
        assert "运行: 0" in text and "队列: 0" in text
        assert window.resource_bars["cpu"][0].value() == 12

    def test_switching_every_page_does_not_crash(self, main_window):
        """页面切换（概览→游戏库→宏库→日历→攻略图→设置）不抛异常。"""
        window = main_window
        window.show()
        for index in range(window.stackedWidget.count()):
            # FluentWindow 的 StackedWidget 会拦截直接 setCurrentIndex，
            # 必须通过 switchTo() 走导航栏切换流程。
            window.switchTo(window.stackedWidget.widget(index))
            assert window.stackedWidget.currentIndex() == index


class GuideLibrarySmokeTests:
    """黑盒：攻略图状态筛选按钮切换不崩溃、可回退到全部可见。"""

    def test_guide_status_filter_buttons_toggle_without_crash(self, main_window):
        """攻略图状态筛选：依次切换各状态按钮，界面保持可用。"""
        window = main_window
        for key in (None, "candidate", "confirmed", "failed"):
            window._set_guide_status_filter(key)
            assert window._guide_status_filter == key
        window._set_guide_status_filter(None)
        assert window._guide_status_filter is None

    def test_share_image_text_visible_under_dark_theme(self, tmp_path: Path, qtbot):
        """回归：深色主题下一键分享生成的图片里，AI 分析文字必须可见。

        根因：``QTextDocument.setDefaultStyleSheet()`` 只对 ``setHtml()`` 生效，
        对 ``setMarkdown()`` 无效。分享图底图固定白色，样式表失效后文字颜色
        退回 QApplication 调色板的文本色——深色主题下是白色，于是「白底白字」。
        """
        from datetime import datetime

        from PySide6.QtGui import QColor, QImage, QPalette
        from PySide6.QtWidgets import QApplication

        from app_ui.guide_library import _build_share_image
        from guide_ai_service import GuideAnalysis

        # 模拟 qfluentwidgets 深色主题：把调色板文本色设为白色。
        app = QApplication.instance()
        assert app is not None, "需要 QApplication 实例（由 qtbot fixture 提供）"
        original = QPalette(app.palette())
        dark = QPalette(app.palette())
        for role in (QPalette.ColorRole.Text, QPalette.ColorRole.WindowText,
                     QPalette.ColorRole.ButtonText):
            dark.setColor(role, QColor("#ffffff"))
        app.setPalette(dark)
        try:
            # 纯色源图，便于区分「图片区」和「文字区」。
            source_path = tmp_path / "source.png"
            source = QImage(800, 400, QImage.Format.Format_RGB32)
            source.fill(QColor("#2b6cb0"))
            assert source.save(str(source_path), "PNG")

            candidate = SimpleNamespace(
                local_preview_path=str(source_path),
                thumbnail_path=None,
                video_title="测试攻略一图流",
                author_name="测试作者",
                primary_subject="测试角色",
                source_url="https://example.invalid/BV1test",
                source_type="video_cover",
                published_at=datetime.now(),
                score=0.9,
                status="candidate",
                candidate_id="share-test",
            )
            analysis = GuideAnalysis(
                candidate_id="share-test",
                bvid="BV1test",
                page=1,
                status="success",
                content="### 核心结论\n这是一段必须能看清的 AI 分析正文。\n\n- 要点一\n- 要点二",
            )
            image = _build_share_image(candidate, "测试游戏", analysis, tmp_path / "share.png")

            # AI 分析区背景固定为 #f7f9fc；统计该区域与背景不同的像素。
            analysis_top = None
            for y in range(image.height()):
                if image.pixelColor(5, y).name().lower() == "#f7f9fc":
                    analysis_top = y
                    break
            assert analysis_top is not None, "未找到 AI 分析区"

            footer_top = image.height()
            for y in range(analysis_top, image.height()):
                if image.pixelColor(5, y).name().lower() == "#18202b":
                    footer_top = y
                    break

            # 关键：不能只统计「非背景色」像素——深色主题下文字本身是 #ffffff，
            # 也属于「非背景色」，会被误判为可见。必须检查文字与浅色背景的
            # 亮度对比：白字与 #f7f9fc 背景几乎无差异，深灰字则差异明显。
            bg_luminance = 0.299 * 0xF7 + 0.587 * 0xF9 + 0.114 * 0xFC  # ≈ 248
            visible_pixels = 0
            for y in range(analysis_top, footer_top, 2):
                for x in range(0, image.width(), 2):
                    color = image.pixelColor(x, y)
                    if color.name().lower() in {"#f7f9fc", "#ffffff"}:
                        continue
                    luminance = 0.299 * color.red() + 0.587 * color.green() + 0.114 * color.blue()
                    if abs(bg_luminance - luminance) > 60:   # 有足够对比度才算可读
                        visible_pixels += 1
            # 修复前该区域只有白字，对比度不足 → 计数为 0。
            assert visible_pixels > 200, (
                f"AI 分析区可读文字像素仅 {visible_pixels}，疑似白底白字"
            )
        finally:
            app.setPalette(original)


# ---------------------------------------------------------------------------
# 二、游戏库
# ---------------------------------------------------------------------------

class GameLibrarySmokeTests:
    """黑盒 3.x：扫描本地脚本、删除只删配置、勾选状态保存。"""

    def test_scan_finds_prepared_fake_script(self, tmp_path: Path):
        """3.1.1 扫描 auto_mobilegame/：预制假脚本目录被识别为候选。"""
        import discovery_service

        scripts_dir = tmp_path / "auto_mobilegame" / "demo-script"
        scripts_dir.mkdir(parents=True)
        (scripts_dir / "main.py").write_text("print('demo')\n", encoding="utf-8")

        candidates = discovery_service.DiscoveryService(tmp_path).discover_scripts()
        assert [item.name for item in candidates] == ["demo-script"]
        assert candidates[0].path == str(scripts_dir)

    def test_delete_game_removes_config_but_keeps_user_files(
        self, tmp_path: Path, main_window, monkeypatch
    ):
        """3.x 删除游戏只删总控配置，绝不删除用户脚本目录。"""
        from PySide6.QtWidgets import QMessageBox

        window = main_window
        script_dir = tmp_path / "user_scripts" / "demo"
        script_dir.mkdir(parents=True)
        marker = script_dir / "main.py"
        marker.write_text("print('keep me')\n", encoding="utf-8")

        config = window.service.load_all()
        config["games"] = [{
            "id": "demo", "name": "演示游戏", "path": str(script_dir),
            "launch_file": "main.py", "daily_order": 1, "enabled": True,
        }]
        assert window.service.save_all(config).is_healthy
        window.reload_data()
        assert window.games_table.rowCount() == 1

        window.games_table.selectRow(0)
        monkeypatch.setattr(
            QMessageBox, "question",
            lambda *a, **k: QMessageBox.StandardButton.Yes,
        )
        window.delete_selected_game()

        assert window.service.load_all()["games"] == []
        assert window.games_table.rowCount() == 0
        # 用户文件必须原样保留。
        assert script_dir.is_dir()
        assert marker.read_text(encoding="utf-8") == "print('keep me')\n"

    def test_check_state_is_persisted_across_restart(self, tmp_path: Path):
        """3.x 勾选状态保存：写盘后新服务实例读回同样的集合。"""
        from game_library_service import GameLibraryService

        library = GameLibraryService(tmp_path)
        library.set_checked("alpha", True)
        library.set_checked("beta", True)
        library.set_checked("alpha", False)

        assert GameLibraryService(tmp_path).checked_ids() == {"beta"}

    def test_public_task_combo_collects_profile_names(self, main_window):
        """3.x 公共任务下拉：汇总各游戏任务配置名，并保留「使用游戏默认任务」。"""
        window = main_window
        config = window.service.load_all()
        config["games"] = [
            {"id": "a", "name": "甲", "path": "x", "daily_order": 1,
             "task_profiles": {"日常": "", "周常": ""}, "default_task": "daily"},
            {"id": "b", "name": "乙", "path": "y", "daily_order": 2,
             "task_profiles": {}, "default_task": "领体力"},
        ]
        assert window.service.save_all(config).is_healthy

        window.reload_data()

        options = [window.overview_task_combo.itemText(i)
                   for i in range(window.overview_task_combo.count())]
        assert options[0] == "使用游戏默认任务"
        assert {"日常", "周常", "daily", "领体力"} <= set(options)

    def test_unknown_game_config_field_does_not_break_library_load(self, main_window):
        """3.x 回归：games.json 带 dataclass 未知字段（如 post_import_advice）时
        仍要能加载游戏库，不能整页崩掉。

        根因：``reload_data()`` 直接 ``GameEntry(**item)``，而在线导入会把 registry
        的 ``post_import_advice`` 提示写进游戏条目，导致
        ``TypeError: GameEntry.__init__() got an unexpected keyword argument``。
        """
        window = main_window
        config = window.service.load_all()
        config["games"] = [{
            "id": "baiyincity",
            "name": "白银之城",
            "path": "D:/Silver Palace",
            "daily_order": 1,
            "enabled": True,
            "post_import_advice": ["这是 registry 的导入后建议，不属于游戏条目"],
            "some_future_field": {"nested": True},
        }]
        assert window.service.save_all(config).is_healthy

        window.reload_data()

        assert window.games_table.rowCount() == 1
        assert [game.id for game in window.games] == ["baiyincity"]
        assert window.games[0].name == "白银之城"
        # 多余字段只是被忽略，不应被从磁盘上删除。
        stored = window.service.load_all()["games"][0]
        assert stored["post_import_advice"] == ["这是 registry 的导入后建议，不属于游戏条目"]

    def test_disabled_games_do_not_show_update_hint(self, main_window):
        """3.x 回归：被禁用/仅追踪的游戏不该显示「可更新」提示。

        用户反馈：禁用的游戏还会显示脚本更新，看起来像是这些小游戏也要更新。
        """
        window = main_window
        config = window.service.load_all()
        base = {
            "path": "D:/demo",
            "daily_order": 1,
            "github_repo": "owner/demo",
            "script_version": "1.0.0",
            "script_latest_version": "2.0.0",
            "script_version_status": "outdated",
        }
        config["games"] = [
            {**base, "id": "enabled-game", "name": "启用游戏", "daily_order": 1,
             "enabled": True, "tracking_only": False},
            {**base, "id": "disabled-game", "name": "禁用游戏", "daily_order": 2,
             "enabled": False, "tracking_only": False},
            {**base, "id": "tracking-game", "name": "仅追踪", "daily_order": 3,
             "enabled": True, "tracking_only": True},
        ]
        assert window.service.save_all(config).is_healthy

        window.reload_data()

        # 版本列在索引 4。
        def version_cell(row: int) -> str:
            """读取第 row 行「版本」列的文本。"""
            item = window.games_table.item(row, 4)
            return item.text() if item else ""

        rows = {window.games_table.item(row, 1).text(): version_cell(row)
                for row in range(window.games_table.rowCount())}
        assert "可更新" in rows["启用游戏"]
        assert rows["禁用游戏"] == "-"
        assert rows["仅追踪"] == "-"

    def test_update_progress_reaches_ui_log_and_progress_bar(self, main_window, qtbot):
        """3.x 回归：脚本更新过程必须在 UI 上可见（日志 + 进度条 + 状态文案）。

        以前 ``updater.update_game`` 只在后台线程 print，界面完全没有反馈，
        用户点完「更新」后不知道到底有没有在更新。
        """
        window = main_window
        progress_bar = window.update_progress_bar
        status_label = window.update_status_label
        # 用 isHidden() 判断自身可见状态：父窗口未 show 时 isVisible() 恒为 False。
        assert progress_bar.isHidden() is True
        assert status_label.isHidden() is True

        window._begin_update_ui(type("G", (), {"name": "演示游戏", "github_repo": "owner/demo"})())
        assert window._update_running is True
        assert progress_bar.isHidden() is False
        assert status_label.isHidden() is False

        # 模拟后台线程上报进度（真实路径是 update_progress 信号跨线程投递）。
        window.update_progress.emit(40, "正在通过 GitHub 下载更新包：1.0/2.0 MB")
        qtbot.waitUntil(lambda: progress_bar.value() == 40, timeout=3000)
        assert progress_bar.minimum() == 0 and progress_bar.maximum() == 100
        assert "40" in progress_bar.text() or "%p" in progress_bar.format()
        assert "下载" in status_label.text()
        log_text = window.log_view.toPlainText()
        assert "[脚本更新]" in log_text
        assert "下载更新包" in log_text

        # -1 表示进度不确定：进度条切回忙碌动画而不是停在一个假百分比上。
        window.update_progress.emit(-1, "正在通过国内镜像下载更新包…")
        qtbot.waitUntil(lambda: progress_bar.maximum() == 0 and progress_bar.minimum() == 0, timeout=3000)

        window._on_update_finished(False, "Download/extract failed")
        assert window._update_running is False
        assert "失败" in status_label.text()
        assert "更新失败" in window.log_view.toPlainText()

        # 结束后延迟隐藏进度区，避免残留误导。
        window._hide_update_progress()
        assert progress_bar.isHidden() is True
        assert status_label.isHidden() is True


# ---------------------------------------------------------------------------
# 三、设置
# ---------------------------------------------------------------------------

class SettingsSmokeTests:
    """黑盒 6.x：修改超时/并发/阈值落盘、损坏配置自愈。"""

    def test_scheduler_settings_are_written_to_json(self, main_window, tmp_path):
        """6.x 修改超时/并发/阈值后，config/scheduler.json 中值正确。"""
        window = main_window
        window.timeout_input.setValue(17)
        window.concurrent_input.setValue(4)
        window.cpu_threshold_input.setValue(65)
        window.ram_threshold_input.setValue(8192)
        window.gpu_threshold_input.setValue(75)

        window.save_scheduler_settings()

        saved = json.loads((tmp_path / "config" / "scheduler.json").read_text(encoding="utf-8"))
        assert saved["timeout_minutes"] == 17
        assert saved["max_concurrent_scripts"] == 4
        assert saved["cpu_threshold"] == 65
        assert saved["ram_threshold_mb"] == 8192
        assert saved["gpu_threshold"] == 75

    def test_corrupted_config_starts_with_defaults_instead_of_crashing(
        self, gui_env, monkeypatch, qtbot
    ):
        """6.x 损坏配置启动自愈：坏文件被隔离，窗口仍能正常构造。"""
        import tray_service
        from app_ui import main_window as mw
        from launcher import GameEntry

        config_dir = gui_env / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "games.json").write_text("{ broken json", encoding="utf-8")

        monkeypatch.setattr(tray_service.TrayService, "start", lambda self: True)
        monkeypatch.setattr(tray_service.TrayService, "stop", lambda self: None)
        monkeypatch.setattr(mw, "set_boot_start", lambda *a, **k: None)

        window = mw.MainWindow(gui_env, GameEntry)
        qtbot.addWidget(window)
        try:
            window.show()
            assert window.isVisible() is True
            assert window.games_table.rowCount() == 0
            quarantined = list((config_dir / "backups" / "invalid").glob("games-*.json"))
            assert len(quarantined) == 1
        finally:
            stop_timers(window)
            window._quitting = True


# ---------------------------------------------------------------------------
# 四、日历
# ---------------------------------------------------------------------------

def _calendar_event(dynamic_id: str, title: str, start: datetime, game_id: str = "demo"):
    """构造与 GameUpdateEvent 字段对齐的日历事件替身。"""
    return SimpleNamespace(
        dynamic_id=dynamic_id,
        game_id=game_id,
        event_type="activity",
        title=title,
        raw_text=f"{title} 原文",
        source_url=f"https://example.invalid/{dynamic_id}",
        start_time=start,
        end_time=start + timedelta(days=2),
        confidence=0.9,
        ai_type=None,
        ai_subtype=None,
        ai_summary=None,
        ai_start=None,
        ai_end=None,
        calendar_hidden=False,
    )


@pytest.fixture()
def calendar_window(main_window, monkeypatch):
    """给 MainWindow 注入预制日历缓存（不访问网络）。"""
    import bili_tracker

    today = datetime.now().replace(hour=10, minute=0, second=0, microsecond=0)
    events = [
        _calendar_event("today-pool", "今日限定寻访开启", today),
        _calendar_event("future-activity", "未来限时活动", today + timedelta(days=6)),
    ]

    class FakeTracker:
        def get_all_events(self):
            return list(events)

        @staticmethod
        def get_game_name(_game_id):
            return "演示游戏"

    class FakeConfigManager:
        @staticmethod
        def load():
            return {"max_dynamics": 30}

    monkeypatch.setattr(bili_tracker, "BiliTracker", FakeTracker)
    monkeypatch.setattr(bili_tracker, "ConfigManager", FakeConfigManager)
    main_window.reload_calendar()
    main_window._calendar_events = events
    return main_window


class CalendarSmokeTests:
    """黑盒 5.x：预制缓存渲染甘特图、点击事件看图详情、筛选生效。"""

    def test_cached_events_render_into_gantt(self, calendar_window):
        """5.x 用预制缓存数据渲染甘特图：事件块数量与状态文案一致。"""
        window = calendar_window
        gantt = window.calendar_gantt
        assert len(gantt._events) == 2
        # _blocks 同时登记卡片与卡片上的文本项（都指向同一事件），
        # 所以按去重后的事件数量断言，而不按 graphics item 数量。
        assert {getattr(event, "dynamic_id", "") for event in gantt._blocks.values()} == {
            "today-pool", "future-activity",
        }
        assert "当前显示 2 条" in window.calendar_status_label.text()

    def test_clicking_event_block_shows_detail(self, calendar_window):
        """5.x 点击色块弹详情：详情面板包含事件标题与来源链接。"""
        window = calendar_window
        gantt = window.calendar_gantt
        block = next(
            item
            for item, event in gantt._blocks.items()
            if getattr(event, "dynamic_id", "") == "today-pool"
        )
        gantt._select_item(block)

        detail_html = window.calendar_event_detail.toHtml()
        assert "今日限定寻访开启" in detail_html
        assert "example.invalid/today-pool" in detail_html

    def test_today_filter_narrows_events(self, calendar_window):
        """5.x 筛选生效：切到「今日」后只保留当天事件。"""
        window = calendar_window
        window.calendar_view_filter.setCurrentText("今日")
        window.reload_calendar()

        assert len(window.calendar_gantt._events) == 1
        assert window.calendar_gantt._events[0].dynamic_id == "today-pool"
        assert "当前显示 1 条" in window.calendar_status_label.text()


# ---------------------------------------------------------------------------
# 五、宏库
# ---------------------------------------------------------------------------

class MacroLibrarySmokeTests:
    """黑盒 4.x：宏列表加载、宏文件缺失显示异常标记而不崩溃。"""

    def test_macro_list_loads_saved_macro(self, main_window, tmp_path):
        """4.x 宏列表加载：索引中的宏正常显示动作数与时长。"""
        from macro_engine.models import Macro, MacroAction, MacroMeta, WindowSignature
        from macro_engine.storage import save_macro

        window = main_window
        macro = Macro(
            MacroMeta(id="macro-ok", name="领取日常", game_id="demo",
                      target=WindowSignature(title_pattern="demo")),
            # 宏必须至少有一个动作，否则 save_macro 会按格式校验拒绝。
            [MacroAction(type="key_down", time_ms=0.0, key=65),
             MacroAction(type="key_up", time_ms=120.0, key=65)],
        )
        relative = Path("macros") / "demo" / "macro-ok.macro"
        save_macro(macro, tmp_path / relative)

        config = window.service.load_all()
        config["macros"] = {"schema_version": 1, "macros": [{
            "id": "macro-ok", "game_id": "demo", "name": "领取日常",
            "file": str(relative).replace("\\", "/"), "enabled": True,
            "schedule_enabled": False, "sequence_order": 1,
        }]}
        assert window.service.save_all(config).is_healthy

        window.reload_data()

        assert window.macros_table.rowCount() == 1
        assert window.macros_table.item(0, 1).text() == "领取日常"
        assert window.macros_table.item(0, 5).text() == "可用"

    def test_missing_macro_file_shows_repair_marker_without_crash(self, main_window):
        """4.x 宏文件缺失时不崩溃，状态列显示「需要修复」。"""
        window = main_window
        config = window.service.load_all()
        config["macros"] = {"schema_version": 1, "macros": [{
            "id": "macro-lost", "game_id": "demo", "name": "丢失的宏",
            "file": "macros/demo/macro-lost.macro", "enabled": True,
            "schedule_enabled": False, "sequence_order": 1,
        }]}
        assert window.service.save_all(config).is_healthy

        window.reload_data()  # 不应抛异常

        assert window.macros_table.rowCount() == 1
        assert window.macros_table.item(0, 5).text() == "需要修复"
        # 健康检查必须同时把缺失宏文件报成错误。
        report = window.service.health_check()
        assert not report.is_healthy


# ---------------------------------------------------------------------------
# 六、托盘
# ---------------------------------------------------------------------------

class TraySmokeTests:
    """黑盒 7.x：最小化到托盘 / 恢复显示（offscreen 下验证状态切换）。"""

    def test_close_minimizes_to_tray_when_configured(self, main_window):
        """7.x close_behavior=tray 时关闭窗口只隐藏，不退出应用。"""
        from PySide6.QtGui import QCloseEvent

        window = main_window
        config = window.service.load_all()
        config["state"]["close_behavior"] = "tray"
        assert window.service.save_all(config).is_healthy
        window.tray_available = True
        window.show()
        assert window.isVisible() is True

        event = QCloseEvent()
        window.closeEvent(event)

        assert event.isAccepted() is False, "托盘模式下关闭事件不应被接受"
        assert window.isVisible() is False, "窗口应被隐藏"
        assert window._quitting is False, "应用不应退出"

    def test_restore_from_tray_shows_window_again(self, main_window):
        """7.x 从托盘恢复：窗口重新可见。"""
        window = main_window
        window.show()
        window.hide()
        assert window.isVisible() is False

        window._show_window()

        assert window.isVisible() is True

    def test_close_exits_when_behavior_is_quit(self, main_window):
        """7.x close_behavior=quit 时关闭窗口真正退出（接受关闭事件）。"""
        from PySide6.QtGui import QCloseEvent

        window = main_window
        config = window.service.load_all()
        config["state"]["close_behavior"] = "quit"
        assert window.service.save_all(config).is_healthy
        window.show()

        event = QCloseEvent()
        window.closeEvent(event)

        assert event.isAccepted() is True


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-v"]))
