from unittest.mock import patch

from scheduler import Scheduler, TaskRequest, classify_task_result, effective_timeout_minutes


def _game(name="game"):
    return type("Game", (), {
        "id": name,
        "name": name,
        "daily_order": 0,
        "concurrent_group": "client",
    })()


def test_begin_run_rejects_duplicate_submission():
    scheduler = Scheduler(__import__("queue").Queue())
    task = TaskRequest(game=_game(), task_name="daily")

    class FakeThread:
        def start(self):
            return None

        def is_alive(self):
            return True

    with patch("scheduler.threading.Thread", return_value=FakeThread()):
        assert scheduler.begin_run([task]) is True
        assert scheduler.begin_run([TaskRequest(game=_game(), task_name="daily")]) is False
        assert scheduler._total_tasks == 1
        assert scheduler._run_id == 1


def test_submit_tasks_does_not_accumulate_previous_run_total():
    scheduler = Scheduler(__import__("queue").Queue())
    first = TaskRequest(game=_game("first"), task_name="daily")
    second = TaskRequest(game=_game("second"), task_name="daily")

    assert scheduler.submit_tasks([first]) is True
    scheduler._pending.clear()
    assert scheduler.submit_tasks([second]) is True
    assert scheduler._total_tasks == 1


def test_stop_records_pending_tasks_as_unfinished():
    scheduler = Scheduler(__import__("queue").Queue())
    first = TaskRequest(game=_game("first"), task_name="daily")
    second = TaskRequest(game=_game("second"), task_name="weekly")

    assert scheduler.submit_tasks([first, second]) is True
    scheduler.stop()

    unfinished = list(scheduler._outcomes.values())
    assert len(unfinished) == 2
    assert {item["status"] for item in unfinished} == {"unfinished"}
    assert all("未启动" in item["error_lines"][0] for item in unfinished)


def test_outcome_recording_is_safe_while_scheduler_lock_is_held():
    scheduler = Scheduler(__import__("queue").Queue())
    task = TaskRequest(game=_game("failed"), task_name="daily")
    outcome = scheduler._make_outcome(task, "failed", error_lines=["launch failed"])

    with scheduler._lock:
        assert scheduler._record_outcome(task.request_key, outcome) is True


def test_game_timeout_override_takes_precedence_over_global_timeout():
    game = _game("override")
    game.timeout_minutes = 3
    assert effective_timeout_minutes(game, {"timeout_minutes": 10}) == 3


def test_missing_or_empty_game_timeout_follows_global_timeout():
    game = _game("global")
    assert effective_timeout_minutes(game, {"timeout_minutes": 7}) == 7
    game.timeout_minutes = None
    assert effective_timeout_minutes(game, {"timeout_minutes": 7}) == 7


def test_ok_script_failed_summary_overrides_zero_exit():
    assert classify_task_result(
        0,
        None,
        {"family": "ok-script", "has_task_result": True, "failed": ["刷体力"]},
    ) == "failed"


def test_ok_script_without_summary_is_unfinished():
    assert classify_task_result(
        0,
        None,
        {"family": "ok-script", "has_task_result": False},
    ) == "unfinished"


def test_maa_without_explicit_result_is_not_forced_to_fail():
    assert classify_task_result(
        0,
        None,
        {"family": "maa", "has_task_result": False},
    ) == "success"
