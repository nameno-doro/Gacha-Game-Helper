"""无响应检测与 AI 诊断上下文：日志停滞判定、日志上下文提取、截图入参。"""
import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import log_scanner
import scheduler


def _game(tmp_path: Path, name: str = "game"):
    return SimpleNamespace(
        id=name,
        name=name,
        path=str(tmp_path),
        folder_path=lambda: tmp_path,
    )


def _write_log(tmp_path: Path, text: str, *, age_seconds: float = 0.0) -> Path:
    log_path = tmp_path / "logs" / "ok-script.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(text, encoding="utf-8")
    if age_seconds:
        past = time.time() - age_seconds
        os.utime(log_path, (past, past))
    return log_path


# ---------------------------------------------------------------------------
# 无响应检测
# ---------------------------------------------------------------------------

def test_log_stalled_seconds_counts_time_since_last_log_write(tmp_path):
    """日志 10 分钟没更新 → 停滞约 600 秒。"""
    game = _game(tmp_path)
    _write_log(tmp_path, "some line\n", age_seconds=600)
    since = time.time() - 1800
    stalled = log_scanner.log_stalled_seconds(game, since=since)
    assert 590 <= stalled <= 640, stalled


def test_log_stalled_seconds_is_zero_just_after_a_write(tmp_path):
    """刚写过日志 → 不算停滞。"""
    game = _game(tmp_path)
    _write_log(tmp_path, "some line\n")
    assert log_scanner.log_stalled_seconds(game, since=time.time() - 1800) < 5


def test_log_stalled_seconds_counts_from_start_when_log_is_older(tmp_path):
    """日志比本次任务启动还旧（本次还没写过）→ 从启动时间算停滞。"""
    game = _game(tmp_path)
    _write_log(tmp_path, "old line\n", age_seconds=3600)
    since = time.time() - 300
    stalled = log_scanner.log_stalled_seconds(game, since=since)
    assert 290 <= stalled <= 330, stalled


def test_missing_log_counts_from_start_so_a_never_writing_script_stalls(tmp_path):
    """日志文件还没生成 → 从启动时间算，避免永远不判无响应。"""
    game = _game(tmp_path)
    stalled = log_scanner.log_stalled_seconds(game, since=time.time() - 400)
    assert 390 <= stalled <= 420, stalled


def test_stall_minutes_default_and_override():
    assert scheduler.effective_stall_minutes({}) == log_scanner.DEFAULT_STALL_MINUTES
    assert scheduler.effective_stall_minutes({"stall_timeout_minutes": 3}) == 3
    # 0 = 关闭该检测
    assert scheduler.effective_stall_minutes({"stall_timeout_minutes": 0}) == 0
    # 非法值回退默认
    assert scheduler.effective_stall_minutes({"stall_timeout_minutes": "abc"}) == 5


# ---------------------------------------------------------------------------
# AI 上下文提取
# ---------------------------------------------------------------------------

def test_ai_context_includes_lines_around_the_error(tmp_path):
    """上下文要包含错误行前后的原始日志，而不是只有 ERROR 行本身。"""
    game = _game(tmp_path)
    lines = ["filler %d\n" % i for i in range(5)]
    lines += ["2026-12-29 08:14:55 ERROR TaskExecutor WaitFailedException\n"]
    lines += ["2026-12-29 08:14:55 TacetTask:wait_click_feature team_start_challenge\n"]
    lines += ["filler %d\n" % i for i in range(5)]
    _write_log(tmp_path, "".join(lines))

    context = log_scanner.scan_ai_context(game, {str(tmp_path / "logs" / "ok-script.log"): 0})

    assert any("WaitFailedException" in line for line in context)
    assert any("team_start_challenge" in line for line in context)
    assert any("filler" in line for line in context)


def test_ai_context_is_empty_when_no_log_exists(tmp_path):
    game = _game(tmp_path)
    assert log_scanner.scan_ai_context(game, None) == []


def test_trim_noise_drops_translation_and_updater_noise(tmp_path):
    """启动期噪声（翻译安装、更新检查）不占用 AI 上下文。"""
    lines = [
        "2026-12-29 08:33:24 INFO MainThread TaskExecutor:install ocr translations error for en_US",
        "2026-12-29 08:34:03 ERROR UpdateCard:pyappify.get_version_list failed",
        "2026-12-29 08:45:33 DailyBattleTask:等待进入协议空间超时",
        "2026-12-29 08:45:34 DailyBattleTask:未检测到刷体力正常结束",
    ]
    kept = log_scanner.trim_noise(lines)
    assert kept == [
        "2026-12-29 08:45:33 DailyBattleTask:等待进入协议空间超时",
        "2026-12-29 08:45:34 DailyBattleTask:未检测到刷体力正常结束",
    ]


# ---------------------------------------------------------------------------
# AI 诊断：截图必须进请求体
# ---------------------------------------------------------------------------

def _tiny_png(tmp_path: Path) -> str:
    """写一个最小合法 PNG，供 _encode_image 读取。"""
    data = bytes.fromhex(
        "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
        "890000000a49444154789c63000100000500010d0a2db40000000049454e44ae"
        "426082"
    )
    path = tmp_path / "shot.png"
    path.write_bytes(data)
    return str(path)


def test_analyze_timeout_sends_screenshot_and_log_context(tmp_path):
    import ai_analyzer

    shot = _tiny_png(tmp_path)
    captured = {}

    def fake_call(messages, max_tokens=800):
        captured["messages"] = messages
        return "AI 诊断结果"

    with patch.object(ai_analyzer, "_get_api_key", return_value="k"), \
            patch.object(ai_analyzer, "_call_llm", side_effect=fake_call):
        result = ai_analyzer.analyze_timeout(
            "鸣潮", ["ERROR WaitFailedException"], "daily",
            context_lines=["08:14:55 TacetTask:wait_click_feature"],
            screenshot_paths=[shot],
        )

    assert result == "AI 诊断结果"
    user_content = captured["messages"][1]["content"]
    assert isinstance(user_content, list), "有截图时 user content 必须是多段列表"
    assert any(part.get("type") == "image_url" for part in user_content)
    text_parts = " ".join(part.get("text", "") for part in user_content)
    assert "wait_click_feature" in text_parts


def test_analyze_timeout_without_screenshot_keeps_plain_text(tmp_path):
    import ai_analyzer

    captured = {}

    def fake_call(messages, max_tokens=800):
        captured["messages"] = messages
        return "ok"

    with patch.object(ai_analyzer, "_get_api_key", return_value="k"), \
            patch.object(ai_analyzer, "_call_llm", side_effect=fake_call):
        ai_analyzer.analyze_timeout("鸣潮", ["ERROR x"], "daily")

    assert isinstance(captured["messages"][1]["content"], str)


def test_analyze_failure_report_passes_screenshots_and_context(tmp_path):
    import ai_analyzer

    shot = _tiny_png(tmp_path)
    captured = {}

    def fake_call(messages, max_tokens=800):
        captured["messages"] = messages
        return "汇总"

    with patch.object(ai_analyzer, "_get_api_key", return_value="k"), \
            patch.object(ai_analyzer, "_call_llm", side_effect=fake_call):
        ai_analyzer.analyze_failure_report([{
            "game_name": "终末地",
            "task_name": "daily",
            "status": "timeout",
            "failed": ["⭐刷体力"],
            "completed": [],
            "log_context": ["08:45:33 等待进入协议空间超时"],
            "debug_screenshot": shot,
        }])

    user_content = captured["messages"][1]["content"]
    assert isinstance(user_content, list)
    assert any(part.get("type") == "image_url" for part in user_content)
    text_parts = " ".join(part.get("text", "") for part in user_content)
    assert "等待进入协议空间超时" in text_parts


# ---------------------------------------------------------------------------
# 超时/无响应后也要清理游戏与启动器进程
# ---------------------------------------------------------------------------

def test_handle_stuck_task_cleans_game_and_launcher_processes():
    """超时/无响应结束后要按 close_game_after 清理进程，避免残留占着下一个任务。"""
    import queue
    import scheduler as scheduler_module

    game = SimpleNamespace(
        id="game",
        name="游戏",
        path=".",
        close_game_after=True,
        game_process_names=["Game.exe", "Launcher.exe", "launcher_main.exe"],
        stop_macro="",
        stop_pre_launch="",
        keep_pre_launch_after=False,
        concurrent_group="客户端（独立）",
    )
    rt = SimpleNamespace(
        game=game,
        task_name="daily",
        kind="script",
        request_key="k",
        handle=None,
        start_time=0.0,
        started_epoch=time.time(),
    )
    sched = scheduler_module.Scheduler(queue.Queue())
    sched._log_baselines = {}

    with patch.object(scheduler_module.process_manager, "kill_game_processes",
                      return_value=["Game.exe"]) as kill, \
            patch.object(scheduler_module.Scheduler, "_capture_debug_screenshot",
                         return_value=""), \
            patch.object(scheduler_module.ai_analyzer, "analyze_timeout", return_value=""), \
            patch.object(scheduler_module.log_scanner, "scan_increment", return_value=[]), \
            patch.object(scheduler_module.log_scanner, "scan_ai_context", return_value=[]), \
            patch.object(scheduler_module.log_scanner, "find_error_screenshots", return_value=[]):
        sched._handle_stuck_task(rt, "timeout", "运行超过 20 分钟")

    kill.assert_called_once()
    passed_names = kill.call_args.args[0]
    assert "Game.exe" in passed_names
    assert "Launcher.exe" in passed_names
    assert "launcher_main.exe" in passed_names


def test_startup_and_game_launchers_are_in_games_config():
    """总控台配置里这四个游戏的清理列表必须包含各自的启动器进程。

    config/games.json 是本机配置（被 .gitignore 忽略），CI 上没有这个文件，
    因此缺文件时跳过：这条断言用于本地防止配置回退。
    """
    import json
    from pathlib import Path

    config_path = Path("config") / "games.json"
    if not config_path.exists():
        import pytest
        pytest.skip("本地配置 config/games.json 不存在（CI 环境）")
    data = json.loads(config_path.read_text(encoding="utf-8"))
    by_id = {game["id"]: game for game in data}
    expected = {
        "nte": ["HTGame.exe", "NTELauncher.exe", "NTEGame.exe", "NTEBrowser.exe", "NTEWebBooster.exe"],
        "wuthering-waves": ["Client-Win64-Shipping.exe", "launcher_main.exe"],
        "endfield": ["Endfield.exe", "Launcher.exe"],
        "baiyincity": ["SilverPalaceClient-Win64-Shipping.exe", "SilverPalaceLauncherCN.exe",
                       "SilverPalaceMonitorCN.exe"],
    }
    for gid, names in expected.items():
        current = {n.lower() for n in by_id[gid].get("game_process_names", [])}
        for name in names:
            assert name.lower() in current, (gid, name, sorted(current))
