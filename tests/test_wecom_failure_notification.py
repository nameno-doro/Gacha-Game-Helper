from unittest.mock import patch

import wecom_bot


def test_failure_notification_with_ai_sends_screenshots_and_diagnosis_only():
    """启用 AI 分析时只推截图和 AI 结论，不再把日志原文推给用户。"""
    with patch.object(wecom_bot, "_send_markdown", return_value=True) as send:
        assert wecom_bot.push_failure(
            succeeded_games=["A"],
            total=3,
            failed_tasks=[{
                "game_name": "B",
                "task_name": "daily",
                "failed": ["Awards"],
            }],
            timeout_tasks=[{
                "game_name": "C",
                "task_name": "weekly",
                "debug_screenshot": r"outputs\debug_screenshots\2026-08-07\C_timeout.png",
                "error_lines": ["Node.Combat.Failed", "目标未识别"],
            }],
            unfinished_tasks=[{"game_name": "D", "task_name": "monthly"}],
            diagnostic_tasks=[{
                "game_name": "E",
                "task_name": "daily",
                "diagnostics": ["ERROR: capture failed"],
            }],
            ai_diagnosis="重试 Awards",
        ) is True

    content = send.call_args.args[0]
    assert "1/3" in content
    assert "log anomaly" in content
    assert "B / daily" in content
    assert "C / weekly" in content
    assert "screenshot:" in content
    assert "D / monthly" in content
    assert "重试 Awards" in content
    # 日志原文不再出现在推送里
    assert "Node.Combat.Failed" not in content
    assert "目标未识别" not in content
    assert "capture failed" not in content
    assert send.call_args.kwargs["attachments"] == [
        r"outputs\debug_screenshots\2026-08-07\C_timeout.png"
    ]


def test_failure_notification_without_ai_keeps_log_lines():
    """没有 AI 结论时（未配置或调用失败）保留日志行，方便人工排查。"""
    with patch.object(wecom_bot, "_send_markdown", return_value=True) as send:
        assert wecom_bot.push_failure(
            succeeded_games=["A"],
            total=3,
            failed_tasks=[{
                "game_name": "B",
                "task_name": "daily",
                "failed": ["Awards"],
            }],
            timeout_tasks=[{
                "game_name": "C",
                "task_name": "weekly",
                "error_lines": ["Node.Combat.Failed", "目标未识别"],
            }],
            unfinished_tasks=[{"game_name": "D", "task_name": "monthly"}],
            ai_diagnosis="",
        ) is True

    content = send.call_args.args[0]
    assert "B / daily" in content
    assert "Awards" in content
    assert "Node.Combat.Failed" in content
    assert "not completed (not started)" in content


def test_ai_enabled_without_diagnosis_still_hides_raw_logs():
    """开了 AI 但这次调用失败/超时 → 仍然不发日志原文，避免用户被迫读日志。"""
    with patch.object(wecom_bot, "_send_markdown", return_value=True) as send:
        assert wecom_bot.push_failure(
            succeeded_games=["A"],
            total=2,
            timeout_tasks=[{
                "game_name": "C",
                "task_name": "weekly",
                "error_lines": ["Node.Combat.Failed", "目标未识别"],
            }],
            ai_diagnosis="",
            ai_enabled=True,
        ) is True

    content = send.call_args.args[0]
    assert "C / weekly: timeout" in content
    assert "Node.Combat.Failed" not in content
