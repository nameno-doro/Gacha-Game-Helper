from unittest.mock import patch

import wecom_bot


def test_failure_notification_is_aggregate_and_contains_ai_diagnosis():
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
    assert "Node.Combat.Failed" in content
    assert "screenshot:" in content
    assert "D / monthly" in content
    assert "not completed (not started)" in content
    assert "重试 Awards" in content
    assert send.call_args.kwargs["attachments"] == [
        r"outputs\debug_screenshots\2026-08-07\C_timeout.png"
    ]
