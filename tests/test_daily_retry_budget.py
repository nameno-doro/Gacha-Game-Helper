"""每日自动调度的重试预算：首轮失败后只允许再重试一次。

回归背景（2026-11-19）：`retry_failed_on_next_auto_start` 的语义是
“每日首轮调度结束后，再运行上一轮失败/超时的游戏脚本一次”。
原实现把重试轮也标记成 `_active_daily_auto_run = True`，于是重试轮
结束后又读取自己写入的 `last_failed_tasks` 继续重试，形成
首轮 → 重试 → 再重试 的链式循环（当天实际跑了 3 轮：08:05 /
09:06 / 09:58）。
"""
from app_ui.main_window import should_schedule_daily_retry


def test_first_daily_run_with_failures_schedules_one_retry():
    """首轮有失败任务且预算未消费时应触发重试。"""
    assert (
        should_schedule_daily_retry(
            is_daily_auto_run=True,
            retry_enabled=True,
            retry_used=False,
            retry_task_count=3,
        )
        is True
    )


def test_retry_run_does_not_schedule_a_third_run():
    """重试轮本身再次失败时，不得再生成新一轮重试。"""
    assert (
        should_schedule_daily_retry(
            is_daily_auto_run=True,
            retry_enabled=True,
            retry_used=True,
            retry_task_count=2,
        )
        is False
    )


def test_manual_run_never_retries():
    """手动启动的调度不进入每日重试逻辑。"""
    assert (
        should_schedule_daily_retry(
            is_daily_auto_run=False,
            retry_enabled=True,
            retry_used=False,
            retry_task_count=2,
        )
        is False
    )


def test_switch_off_never_retries():
    """关闭“失败/超时后自动重试”开关后不再重试。"""
    assert (
        should_schedule_daily_retry(
            is_daily_auto_run=True,
            retry_enabled=False,
            retry_used=False,
            retry_task_count=2,
        )
        is False
    )


def test_no_failed_tasks_never_retries():
    """本轮没有失败/超时任务时无需重试。"""
    assert (
        should_schedule_daily_retry(
            is_daily_auto_run=True,
            retry_enabled=True,
            retry_used=False,
            retry_task_count=0,
        )
        is False
    )
