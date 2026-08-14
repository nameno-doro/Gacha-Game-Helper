from pathlib import Path
from types import SimpleNamespace

import log_scanner


def _game(tmp_path: Path):
    return SimpleNamespace(
        id="maa-test",
        name="Maa test",
        path=str(tmp_path),
        folder_path=lambda: tmp_path,
    )


def _ok_game(tmp_path: Path):
    return SimpleNamespace(
        id="ok-test",
        name="ok test",
        path=str(tmp_path),
        folder_path=lambda: tmp_path,
    )


def test_ok_script_failed_task_list_is_a_business_failure(tmp_path):
    game = _ok_game(tmp_path)
    log_path = tmp_path / "logs" / "ok-script.log"
    log_path.parent.mkdir()
    log_path.write_text(
        "2026-08-04 INFO DailyTask:info_set 已失败的任务列表 ['造装备', '刷体力']\n"
        "2026-08-04 INFO DailyTask:info_set 已完成的任务列表 ['收邮件']\n",
        encoding="utf-8",
    )

    summary = log_scanner.scan_task_summary(game, {str(log_path): 0})

    assert summary["family"] == "ok-script"
    assert summary["has_task_result"] is True
    assert summary["failed"] == ["造装备", "刷体力"]


def test_ok_script_process_without_business_result_is_not_success(tmp_path):
    game = _ok_game(tmp_path)
    log_path = tmp_path / "logs" / "ok-script.log"
    log_path.parent.mkdir()
    log_path.write_text(
        "2026-08-04 INFO DailyTask:游戏更新成功, 游戏即将重启\n",
        encoding="utf-8",
    )

    summary = log_scanner.scan_task_summary(game, {str(log_path): 0})

    assert summary["family"] == "ok-script"
    assert summary["has_task_result"] is False


def test_rotated_log_is_scanned_from_the_new_start(tmp_path):
    game = _ok_game(tmp_path)
    log_path = tmp_path / "logs" / "ok-script.log"
    log_path.parent.mkdir()
    log_path.write_text(
        "2026-08-04 INFO DailyTask:info_set 已失败的任务列表 ['刷体力']\n",
        encoding="utf-8",
    )

    summary = log_scanner.scan_task_summary(game, {str(log_path): log_path.stat().st_size + 100})

    assert summary["failed"] == ["刷体力"]


def test_maa_low_level_errors_are_diagnostics_only(tmp_path):
    game = _game(tmp_path)
    log_path = tmp_path / "debug" / "maa.log"
    log_path.parent.mkdir()
    log_path.write_text(
        '[time][Tasker.cpp] task end: [cb_detail={"entry":"Daily"}] [ret=true]\n'
        '[time][ERR] Node.Image.Recognition.Failed, retrying\n',
        encoding="utf-8",
    )

    summary = log_scanner.scan_task_summary(game, {str(log_path): 0})

    assert summary["has_task_result"] is True
    assert summary["completed"] == ["Daily"]
    assert summary["failed"] == []
    assert summary["diagnostics"]


def test_maa_explicit_ret_false_is_a_task_failure(tmp_path):
    game = _game(tmp_path)
    log_path = tmp_path / "debug" / "maa.log"
    log_path.parent.mkdir()
    log_path.write_text(
        '[time][Tasker.cpp] task end: [cb_detail={"entry":"Awards"}] [ret=false]\n',
        encoding="utf-8",
    )

    summary = log_scanner.scan_task_summary(game, {str(log_path): 0})

    assert summary["has_task_result"] is True
    assert summary["failed"] == ["Awards"]


def test_maa_failed_attempt_recovered_by_later_retry_is_not_game_failure(tmp_path):
    game = _game(tmp_path)
    log_path = tmp_path / "debug" / "maa.log"
    log_path.parent.mkdir()
    log_path.write_text(
        '[time][Tasker.cpp] task end: [cb_detail={"entry":"Awards"}] [ret=false]\n'
        '[time][Tasker.cpp] task end: [cb_detail={"entry":"Awards"}] [ret=true]\n',
        encoding="utf-8",
    )

    summary = log_scanner.scan_task_summary(game, {str(log_path): 0})

    assert summary["completed"] == ["Awards"]
    assert summary["failed"] == []
    assert any("recovered" in item for item in summary["diagnostics"])


def test_maa_multiline_task_event_uses_entry_from_detail(tmp_path):
    game = _game(tmp_path)
    log_path = tmp_path / "debug" / "maafw.log"
    log_path.parent.mkdir()
    log_path.write_text(
        '[time][msg=Tasker.Task.Succeeded]\n'
        '{"entry": "DailyTask", "uuid": "1"}\n',
        encoding="utf-8",
    )

    summary = log_scanner.scan_task_summary(game, {str(log_path): 0})

    assert summary["completed"] == ["DailyTask"]
    assert summary["failed"] == []
