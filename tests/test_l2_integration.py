"""L2 集成测试：5 条主链路（docs/自动化测试方案.md 第 2.3 节）。

覆盖范围：
1. 调度全链路：真实假脚本 → 提交 → 运行 → 结果汇总 → 通知（mock webhook）→ 进程树无残留；
2. 日历同步链路：mock B 站动态 → 解析 → 写缓存 → 攻略图预填联动 → 通知去重；
3. MuMu 生命周期：实例列表 UTF-8 解码 → 引用计数 → 最后一个任务结束后清理；
4. 在线导入回退：GitHub 直连失败 → 镜像回退 → 发布包解压校验 → 注册进游戏库；
5. 配置损坏自愈：坏 JSON → 服务层重建 → 坏文件隔离 + 默认值启动 + 其余分区无损。

设计约束（方案 2.1）：
- 外部网络（B 站 / GitHub / webhook）全部 mock；
- 键鼠、真实进程、MuMu 控制使用替身或受控假脚本；
- 绝不触碰用户真实 config/data/macros（由 tests/conftest.py 的会话守卫兜底）。
"""
from __future__ import annotations

import asyncio
import json
import queue
import subprocess
import sys
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.integration


# ---------------------------------------------------------------------------
# 公共辅助
# ---------------------------------------------------------------------------

def make_game(folder: Path, *, game_id: str = "fake", name: str = "假游戏", **overrides) -> SimpleNamespace:
    """构造一个最小可用的游戏条目替身（字段与 GameEntry 对齐，无真实依赖）。"""
    base = dict(
        id=game_id,
        name=name,
        path=str(folder),
        launch_file="daily.py",
        launch_args="",
        task_profiles={},
        default_task="daily",
        concurrent_group="客户端（并行）",
        pre_launch="",
        mumu_pre_launch="",
        launch_macro="",
        stop_macro="",
        stop_pre_launch="",
        close_game_after=False,
        keep_pre_launch_after=False,
        game_process_names=[],
        daily_order=1,
        enabled=True,
        tracking_only=False,
        adapter_id="",
        host_entrypoint="",
        proxy_enabled=False,
        folder_path=lambda: folder,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def drain_events(event_queue: queue.Queue) -> list:
    """取出事件队列中当前所有调度器事件。"""
    events = []
    while True:
        try:
            events.append(event_queue.get_nowait())
        except queue.Empty:
            break
    return events


def pid_alive(pid: int) -> bool:
    """返回 Windows 进程是否仍存在（用 psutil，缺失时退化为 tasklist）。"""
    try:
        import psutil

        return psutil.pid_exists(pid)
    except ImportError:  # pragma: no cover - psutil 是运行期依赖，通常存在
        result = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}"], capture_output=True, text=True
        )
        return str(pid) in (result.stdout or "")


# ---------------------------------------------------------------------------
# 链路 1：调度全链路
# ---------------------------------------------------------------------------

class SchedulerPipelineChainTests:
    """调度全链路：真实脚本 → 结果汇总 → 通知 → 进程树清理。"""

    def test_full_schedule_chain_reports_completion_and_reaps_process_tree(
        self, tmp_path: Path, scheduler_config, monkeypatch
    ):
        """跑通一条完整调度：脚本成功 → 通知（mock）→ 子进程树无残留。"""
        import load_monitor
        import process_manager
        import scheduler as scheduler_module
        import wecom_bot

        child_pid_file = tmp_path / "child.pid"
        # 假脚本故意留下一个长命子进程，用来验证调度器回收整棵进程树。
        # 运行时长必须超过 5 秒：task_runtime 会把「启动后 5 秒内退出」判定为
        # 启动失败（真实产品语义），这里要覆盖的是正常成功链路。
        (tmp_path / "daily.py").write_text(
            "import subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"open(r'{child_pid_file}', 'w', encoding='utf-8').write(str(child.pid))\n"
            "print('daily task done')\n"
            "time.sleep(6)\n",
            encoding="utf-8",
        )
        game = make_game(tmp_path)
        scheduler_config["load_check_interval_sec"] = 1
        # 负载检查必须放行：CI 机器可能刚好高负载。
        monkeypatch.setattr(load_monitor, "can_start", lambda *a, **k: (True, "OK"))

        notifications: list[str] = []
        monkeypatch.setattr(
            wecom_bot, "_send_markdown",
            lambda content, attachments=None: not notifications.append(content),
        )

        events_queue: queue.Queue = queue.Queue()
        scheduler = scheduler_module.Scheduler(events_queue)
        try:
            assert scheduler.begin_run([scheduler_module.TaskRequest(game=game, task_name="daily")])
            assert scheduler.wait(timeout=60), "调度器线程未在 60 秒内结束"
        finally:
            scheduler.stop()
            if child_pid_file.exists():
                stray = int(child_pid_file.read_text(encoding="utf-8").strip() or 0)
                if stray:
                    process_manager._terminate_pid(stray)

        events = drain_events(events_queue)
        types = [event.type for event in events]
        assert "task_start" in types
        assert "schedule_complete" in types, f"未收到完成事件：{types}"
        assert "schedule_failed" not in types

        terminal = next(event for event in events if event.type == "schedule_complete")
        assert [item["game_name"] for item in terminal.succeeded_tasks] == ["假游戏"]
        assert terminal.total == 1

        # 通知（webhook 全部 mock）只发一次，且带上成功清单。
        assert wecom_bot.push_completion(["假游戏"], terminal.total) is True
        assert len(notifications) == 1
        assert "假游戏" in notifications[0]

        # 进程树无残留：调度器结束后子脚本派生的子进程必须已被回收。
        child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
        deadline = datetime.now() + timedelta(seconds=10)
        while pid_alive(child_pid) and datetime.now() < deadline:
            import time as _t

            _t.sleep(0.2)
        assert not pid_alive(child_pid), f"子进程 {child_pid} 未被回收"
        assert scheduler.running_count == 0 and scheduler.pending_count == 0
        assert scheduler.is_running() is False

    def test_failing_script_produces_failure_result_and_notification(
        self, tmp_path: Path, scheduler_config, monkeypatch
    ):
        """脚本非 0 退出 → 判定为失败 → 失败通知包含该游戏（不误报成功）。"""
        import load_monitor
        import scheduler as scheduler_module
        import wecom_bot

        (tmp_path / "daily.py").write_text(
            "import sys\nprint('boom')\nsys.exit(3)\n", encoding="utf-8"
        )
        game = make_game(tmp_path, game_id="broken", name="坏脚本")
        scheduler_config["load_check_interval_sec"] = 1
        monkeypatch.setattr(load_monitor, "can_start", lambda *a, **k: (True, "OK"))

        notifications: list[str] = []
        monkeypatch.setattr(
            wecom_bot, "_send_markdown",
            lambda content, attachments=None: not notifications.append(content),
        )

        events_queue: queue.Queue = queue.Queue()
        scheduler = scheduler_module.Scheduler(events_queue)
        try:
            assert scheduler.begin_run([scheduler_module.TaskRequest(game=game, task_name="daily")])
            assert scheduler.wait(timeout=60)
        finally:
            scheduler.stop()

        events = drain_events(events_queue)
        assert any(event.type == "schedule_failed" for event in events), \
            f"未收到失败终态：{[e.type for e in events]}"
        terminal = next(event for event in events if event.type == "schedule_failed")
        assert [item["game_name"] for item in terminal.failed_tasks] == ["坏脚本"]
        assert terminal.succeeded_tasks == []

        assert wecom_bot.push_failure(
            succeeded_games=[], total=1,
            failed_tasks=terminal.failed_tasks, timeout_tasks=[], ai_diagnosis="",
        ) is True
        assert len(notifications) == 1
        assert "坏脚本" in notifications[0]


# ---------------------------------------------------------------------------
# 链路 2：日历同步链路
# ---------------------------------------------------------------------------

class CalendarSyncChainTests:
    """日历同步：mock 动态 → 解析 → 缓存 → 攻略图预填 → 通知去重。"""

    @pytest.fixture()
    def tracker_env(self, tmp_path: Path, monkeypatch):
        """把 bili_tracker 的配置/根目录重定向到 tmp_path。"""
        import bili_tracker

        config_dir = tmp_path / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(bili_tracker, "BASE_DIR", tmp_path)
        monkeypatch.setattr(bili_tracker, "CONFIG_DIR", config_dir)
        monkeypatch.setattr(bili_tracker, "CONFIG_PATH", config_dir / "bili_tracker.json")
        # 游戏库中登记一个游戏，get_all_events/sync 都会按库过滤。
        (config_dir / "games.json").write_text(
            json.dumps([{"id": "demo", "name": "演示游戏", "path": "x", "tracking_only": True}],
                       ensure_ascii=False),
            encoding="utf-8",
        )
        (config_dir / "bili_tracker.json").write_text(
            json.dumps({
                "games": {"demo": {"uid": 12345, "name": "演示游戏"}},
                "events": {},
                "cache": {"last_fetch": None},
                "max_dynamics": 30,
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        return tmp_path, config_dir

    def test_sync_persists_events_and_feeds_guide_prefill(self, tracker_env, monkeypatch):
        """同步链路：动态 → 事件 → 持久化缓存 → 卡池事件可入队攻略图预填。"""
        import bili_tracker
        from bili_guide_service import GuideDiscoveryService, is_pool_event

        raw_dynamics = [
            bili_tracker.RawDynamic(
                dynamic_id="dyn-maint",
                uid=12345,
                text="《演示游戏》停服维护公告\n维护时间：2026年7月20日 07:50 ～ 12:30",
                timestamp=0,
                url="https://example.invalid/dyn-maint",
            ),
            bili_tracker.RawDynamic(
                dynamic_id="dyn-pool",
                uid=12345,
                text="《演示游戏》限定寻访开启！活动时间：2026年7月21日10:00 ~ 2026年8月5日03:59",
                timestamp=0,
                url="https://example.invalid/dyn-pool",
            ),
        ]

        async def fake_fetch(uid, limit=30):
            return list(raw_dynamics)

        monkeypatch.setattr(bili_tracker.DynamicFetcher, "fetch", staticmethod(fake_fetch))
        monkeypatch.setattr(bili_tracker.asyncio, "sleep", _instant_sleep)
        # AI 精炼默认关闭（无 key），显式关掉以免污染断言。
        monkeypatch.setattr(bili_tracker.BiliTracker, "_auto_ai_enrich", lambda self, events: 0)

        tracker = bili_tracker.BiliTracker()
        new_events = asyncio.run(tracker.sync(force=True))
        assert {event.dynamic_id for event in new_events} == {"dyn-maint", "dyn-pool"}

        # 写盘校验：坏在这里说明缓存链路断了。
        cached = json.loads((tracker_env[1] / "bili_tracker.json").read_text(encoding="utf-8"))
        assert set(cached["events"]["demo"]["dynamic_ids"]) == {"dyn-maint", "dyn-pool"}
        assert cached["cache"]["last_fetch"]

        # 重新读取（模拟重启）仍能还原事件对象。
        restored = bili_tracker.BiliTracker().get_all_events()
        assert {event.dynamic_id for event in restored} == {"dyn-maint", "dyn-pool"}

        # 攻略图预填联动：卡池事件入队，普通维护事件不入队。
        pool_event = next(event for event in restored if event.dynamic_id == "dyn-pool")
        maintenance_event = next(event for event in restored if event.dynamic_id == "dyn-maint")
        assert is_pool_event(pool_event) is True
        assert is_pool_event(maintenance_event) is False

        from app_ui.main_window import MainWindow

        guide_service = GuideDiscoveryService(tracker_env[0])
        assert guide_service.enqueue(
            "calendar_event",
            "dyn-pool",
            game_id="demo",
            event_snapshot=MainWindow._guide_event_snapshot(pool_event),
        ) is True
        assert guide_service.is_queued("dyn-pool") is True

    def test_calendar_notification_is_persistently_deduplicated(self, tracker_env, monkeypatch):
        """通知去重：同日重复同步不会重复推送同一条事件。"""
        import ai_analyzer
        from calendar_notification_service import CalendarNotificationService
        from config_service import ConfigService

        # AI 汇总会访问外部 LLM 接口；测试只关心去重逻辑，直接回落模板。
        monkeypatch.setattr(ai_analyzer, "summarize_updates", lambda _payloads: "")
        events = [
            SimpleNamespace(
                game_id="demo",
                dynamic_id="dyn-pool",
                event_type="activity",
                title="限定寻访开启",
                start_time=datetime(2026, 7, 21, 10, 0),
                source_url="https://example.invalid/dyn-pool",
                raw_text="",
            )
        ]
        tracker = SimpleNamespace(
            is_notifiable_event=staticmethod(lambda _event: True),
            get_game_name=staticmethod(lambda game_id: "演示游戏"),
            get_all_events=lambda: list(events),
        )
        config = ConfigService(tracker_env[0])
        sent: list[str] = []
        service = CalendarNotificationService(
            config,
            now=lambda: datetime(2026, 7, 17, 9, 0),
            send_markdown=lambda text: not sent.append(text),
        )

        assert "1" in service.push_new_event_summary(events, tracker)
        assert len(sent) == 1
        # 第二次（同日、同一事件）必须被持久化标识拦截。
        assert "没有需要推送" in service.push_new_event_summary(events, tracker)
        assert len(sent) == 1
        # 重启后（新实例）依然去重，说明标识真的落盘了。
        restarted = CalendarNotificationService(
            config,
            now=lambda: datetime(2026, 7, 17, 9, 5),
            send_markdown=lambda text: not sent.append(text),
        )
        assert "没有需要推送" in restarted.push_new_event_summary(events, tracker)
        assert len(sent) == 1


async def _instant_sleep(_seconds, *args, **kwargs) -> None:
    """把链路中的限流 sleep 替换为瞬时返回，避免测试变慢。"""
    return None


# ---------------------------------------------------------------------------
# 链路 3：MuMu 生命周期
# ---------------------------------------------------------------------------

class MumuLifecycleChainTests:
    """MuMu 生命周期：实例解析编码 → 引用计数 → 最后一个任务结束后清理。"""

    def test_list_vm_instances_decodes_utf8_and_parses_chinese_names(self, tmp_path: Path, monkeypatch):
        """实例列表必须按 UTF-8 解码：GBK 解码会崩成"无按钮反应"。"""
        import mumu_detector

        captured: dict = {}

        def fake_run(args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({
                    "0": {"index": 0, "name": "主实例", "is_process_started": True, "adb_port": 16384},
                    "1": {"index": 1, "name": "副实例·刷图", "is_process_started": False, "adb_port": 16416},
                }, ensure_ascii=False),
                stderr="",
            )

        monkeypatch.setattr(mumu_detector.subprocess, "run", fake_run)
        install = mumu_detector.MuMuInstallation(
            install_path=tmp_path,
            manager_path=tmp_path / "MuMuManager.exe",
            adb_path=tmp_path / "adb.exe",
        )

        instances = mumu_detector.list_vm_instances(install)

        assert captured["kwargs"].get("encoding") == "utf-8"
        assert captured["kwargs"].get("errors") == "replace"
        assert [(item.index, item.name) for item in instances] == [(0, "主实例"), (1, "副实例·刷图")]
        assert instances[0].running is True
        assert instances[1].adb_port == 16416

    def test_ref_counted_instance_is_closed_only_after_last_task(self, monkeypatch):
        """共享实例按引用计数释放：前一个任务结束不关，最后一个结束才关。"""
        import process_manager
        from scheduler import Scheduler, TaskRequest

        cli = r"D:\mumu\MuMuPlayer\nx_main\mumu-cli control -v 2 launch"
        common = dict(
            concurrent_group="mumu模拟器（并行）",
            mumu_pre_launch=cli,
            pre_launch="",
            daily_order=1,
            keep_pre_launch_after=False,
        )
        game_a = SimpleNamespace(id="a", name="入场游戏", **common)
        game_b = SimpleNamespace(id="b", name="收尾游戏", **common)

        scheduler = Scheduler(queue.Queue())
        assert scheduler._accept_tasks_locked([
            TaskRequest(game_a, "daily"), TaskRequest(game_b, "daily"),
        ])
        assert scheduler._mumu_instance_refs == {2: 2}
        assert scheduler._mumu_instance_cli_paths == {2: r"D:\mumu\MuMuPlayer\nx_main\mumu-cli.exe"}

        calls: list[tuple] = []
        monkeypatch.setattr(
            process_manager, "kill_mumu_instance",
            lambda index, cli_path=None: calls.append((index, cli_path)) or [f"mumu-v{index}"],
        )
        monkeypatch.setattr(process_manager, "kill_mumu", lambda: [])

        scheduler._release_mumu_task(game_a)
        assert calls == [], "首个任务结束时不应关闭共享实例"
        assert scheduler._mumu_instance_refs == {2: 1}

        scheduler._release_mumu_task(game_b)
        assert calls == [(2, r"D:\mumu\MuMuPlayer\nx_main\mumu-cli.exe")]
        assert scheduler._mumu_instance_refs == {}
        assert scheduler._mumu_instance_cli_paths == {}

    def test_cli_failure_falls_back_to_full_cleanup(self, monkeypatch):
        """mumu-cli 失败时必须回退到全量进程清理，不能留下模拟器残留。"""
        import process_manager
        from scheduler import Scheduler

        scheduler = Scheduler(queue.Queue())
        scheduler._mumu_instance_refs = {0: -1}
        scheduler._mumu_instance_cli_paths = {0: r"D:\mumu\mumu-cli.exe"}
        killed: list[str] = []
        monkeypatch.setattr(process_manager, "kill_mumu_instance", lambda index, cli_path=None: [])
        monkeypatch.setattr(
            process_manager, "kill_mumu",
            lambda: killed.append("mumuremotebackend.exe") or ["mumuremotebackend.exe"],
        )

        scheduler._cleanup_mumu_instances()

        assert killed == ["mumuremotebackend.exe"]
        assert scheduler._mumu_instance_refs == {}


# ---------------------------------------------------------------------------
# 链路 4：在线导入回退
# ---------------------------------------------------------------------------

class OnlineImportFallbackChainTests:
    """在线导入：直连失败 → 镜像回退 → 发布包解压校验 → 注册进游戏库。"""

    def test_direct_download_failure_falls_back_to_mirror_and_registers_game(
        self, tmp_path: Path, monkeypatch
    ):
        """直连下载失败时走 config/network.json 镜像，发布包解压后注册进游戏库。"""
        import game_wizard
        import online_import_service as ois

        base_dir = tmp_path
        auto_dir = base_dir / "auto_mobilegame"
        auto_dir.mkdir()
        # 只保留用户配置的镜像，验证「读 config/network.json」这条链路。
        config_dir = base_dir / "config"
        config_dir.mkdir()
        (config_dir / "network.json").write_text(json.dumps({
            "github_clone_mirrors": ["https://mirror.test/{repo}.git"],
            "github_download_mirrors": ["https://mirror.test/asset?u={url}"],
        }), encoding="utf-8")

        # 构造一个真实的 zip 发布包（含中文目录名与入口文件）。
        payload = tmp_path / "release.zip"
        with zipfile.ZipFile(payload, "w") as archive:
            archive.writestr("助手/launcher.py", "print('ready')\n")
            archive.writestr("助手/readme.txt", "使用说明\n")

        direct_url = "https://github.com/demo/demo-helper/releases/download/v1/helper.zip"
        release_api = f"https://api.github.com/repos/demo/demo-helper/releases/latest"
        attempted: list[str] = []

        class FakeResponse:
            """最小 urlopen 响应替身（支持 with 协议）。"""

            def __init__(self, data: bytes, headers: dict | None = None):
                self._data = data
                self.headers = headers or {}

            def read(self, size: int | None = None) -> bytes:
                if size is None:
                    return self._data
                chunk, self._data = self._data[:size], self._data[size:]
                return chunk

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        def fake_urlopen(request, timeout=None):
            url = getattr(request, "full_url", str(request))
            attempted.append(url)
            if url == release_api:
                body = json.dumps({
                    "assets": [{
                        "name": "helper-win-x64.zip",
                        "browser_download_url": direct_url,
                        "digest": "",
                    }]
                }).encode("utf-8")
                return FakeResponse(body)
            if url == direct_url:
                raise OSError("github direct download blocked")
            if url.startswith("https://mirror.test/asset?u="):
                return FakeResponse(payload.read_bytes(), {"Content-Length": str(payload.stat().st_size)})
            raise OSError(f"unexpected url: {url}")

        monkeypatch.setattr(game_wizard, "AUTO_MOBILEGAME_DIR", auto_dir)
        monkeypatch.setattr(game_wizard.urllib.request, "urlopen", fake_urlopen)
        monkeypatch.setattr(
            game_wizard, "install_requirements", lambda *a, **k: (True, "skipped")
        )

        service = ois.OnlineImportService(base_dir)
        assert service.clone_urls_for("demo/demo-helper") == [
            "https://github.com/demo/demo-helper.git",
            "https://mirror.test/demo/demo-helper.git",
        ]
        assert service.release_mirror_templates() == ["https://mirror.test/asset?u={url}"]

        ok, message = service.import_repository(
            "演示助手",
            ois.RepositoryCandidate(
                "demo/demo-helper",
                source="github",
                defaults={
                    "id": "demo-helper",
                    "release_asset_keywords": ["win", "x64"],
                    "release_extensions": [".zip"],
                    "release_only": True,
                    "skip_dependency_install": True,
                    "launch_file": "launcher.py",
                },
            ),
        )
        assert ok, message
        assert attempted[0] == release_api
        assert direct_url in attempted, "应先尝试 GitHub 直连"
        assert any(url.startswith("https://mirror.test/asset?u=") for url in attempted), \
            "直连失败后必须回退到配置的镜像"

        # 发布包解压与内容校验：中文目录被拍平，入口文件留在仓库根目录。
        repo_root = auto_dir / "demo-helper"
        assert (repo_root / "launcher.py").is_file()
        assert (repo_root / "readme.txt").is_file()
        assert (repo_root / ".codex-release.json").is_file()

        # 注册进游戏库（且联动出兑换码/攻略图模块配置）。
        config = service.config.load_all()
        assert [game["id"] for game in config["games"]] == ["demo-helper"]
        assert config["games"][0]["path"] == str(repo_root)
        assert config["games"][0]["launch_file"] == "launcher.py"
        assert config["bili_codes"]["games"]["demo-helper"]["enabled"] is True
        assert config["bili_guides"]["games"]["demo-helper"]["enabled"] is True

    def test_unsafe_archive_member_is_rejected(self, tmp_path: Path):
        """发布包解压必须拦截路径穿越成员，防止写到目标目录之外。"""
        import game_wizard

        archive_path = tmp_path / "evil.zip"
        with zipfile.ZipFile(archive_path, "w") as archive:
            archive.writestr("../escaped.txt", "pwned")

        target = tmp_path / "extract"
        target.mkdir()
        with zipfile.ZipFile(archive_path) as archive:
            with pytest.raises(ValueError, match="Unsafe archive path"):
                game_wizard._extract_zip_safely(archive, target)
        assert not (tmp_path / "escaped.txt").exists()


# ---------------------------------------------------------------------------
# 链路 5：配置损坏自愈
# ---------------------------------------------------------------------------

class ConfigCorruptionRecoveryChainTests:
    """配置损坏自愈：坏 JSON → 隔离 → 默认值启动 → 其余分区无损 → 可重新落盘。"""

    def test_corrupted_section_is_quarantined_and_service_still_starts(self, tmp_path: Path):
        """单个分区损坏时：坏文件进 backups/invalid，其它分区保持原值，服务不崩。"""
        from config_service import ConfigService

        service = ConfigService(tmp_path)
        config = service.defaults()
        config["scheduler"]["timeout_minutes"] = 42
        config["state"]["close_behavior"] = "quit"
        assert service.save_all(config).is_healthy

        # 破坏其中一个分区
        broken = service.paths["games"]
        broken.write_text("{ this is not json", encoding="utf-8")

        rebuilt = ConfigService(tmp_path)
        loaded = rebuilt.load_all()

        # 坏文件被隔离，而不是被静默丢弃。
        assert not broken.exists()
        quarantined = list((rebuilt.backup_dir / "invalid").glob("games-*.json"))
        assert len(quarantined) == 1
        assert "not json" in quarantined[0].read_text(encoding="utf-8")

        # 以默认值启动：games 回到默认空列表，其它分区保持原值。
        assert loaded["games"] == []
        assert loaded["scheduler"]["timeout_minutes"] == 42
        assert loaded["state"]["close_behavior"] == "quit"

        # 服务仍可用，并能重新落盘恢复健康配置。
        loaded["games"] = [{"id": "recovered", "name": "恢复", "path": "x"}]
        assert rebuilt.save_all(loaded).is_healthy
        assert rebuilt.health_check().is_healthy
        assert json.loads(broken.read_text(encoding="utf-8"))[0]["id"] == "recovered"

    def test_atomic_write_leaves_no_partial_file_on_failure(self, tmp_path: Path, monkeypatch):
        """原子写入中途失败时必须清理临时文件，不能留下半截配置。"""
        import config_service

        service = config_service.ConfigService(tmp_path)
        target = service.paths["scheduler"]

        def exploding_dump(value, handle, **kwargs):
            handle.write('{"timeout_minutes": ')
            raise OSError("disk full")

        monkeypatch.setattr(config_service.json, "dump", exploding_dump)
        with pytest.raises(OSError):
            config_service.ConfigService._atomic_json_write(target, {"timeout_minutes": 5})

        monkeypatch.undo()
        assert not target.exists(), "失败时不能生成半截目标文件"
        leftovers = [item.name for item in target.parent.glob("*.tmp")]
        assert leftovers == [], f"残留临时文件：{leftovers}"

    def test_concurrent_section_writes_do_not_corrupt_each_other(self, tmp_path: Path):
        """并发保存不同分区时，每份文件都保持合法 JSON（原子替换不互相撕裂）。"""
        import threading

        from config_service import ConfigService

        service = ConfigService(tmp_path)
        assert service.save_all(service.defaults()).is_healthy

        errors: list[Exception] = []

        def writer(name: str, value):
            try:
                for _ in range(15):
                    report = service.save_section(name, value)
                    assert report.is_healthy
            except Exception as exc:  # pragma: no cover - 失败时才走到
                errors.append(exc)

        threads = [
            threading.Thread(target=writer, args=("scheduler", {"timeout_minutes": 7})),
            threading.Thread(target=writer, args=("state", {"close_behavior": "quit"})),
            threading.Thread(target=writer, args=("network", {"github_clone_mirrors": []})),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)

        assert errors == []
        for path in service.paths.values():
            if path.exists():
                # 每个文件都必须能被解析，且不残留临时文件。
                json.loads(path.read_text(encoding="utf-8"))
        assert list(service.config_dir.glob("*.tmp")) == []


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-v"]))
