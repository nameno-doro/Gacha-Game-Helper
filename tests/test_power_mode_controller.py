from __future__ import annotations

import subprocess
from types import SimpleNamespace

import power_mode_controller as controller


def test_wmi_packet_uses_current_gui_system_per_mode_fields():
    script = controller._build_wmi_script(controller.MECHREVO_MODE_GAME)

    assert "data[0] = mode;" not in script
    assert "data[1] = 251;" in script
    assert f"data[3] = {controller._SYSTEM_PER_MODE_METHOD};" in script
    assert f"data[{controller._SYSTEM_PER_MODE_VALUE_OFFSET}] = mode;" in script
    assert 'stage = "GetMethodParameters(MiInterface)";' in script
    assert 'parameters["InData"] = data;' in script
    assert "YueMechrevoStronglyTypedWmi" in script
    assert "data[1] = 250;" in script
    assert "byte currentMode = outData[4];" in script
    assert "VERIFIED|mode=$actualMode|source=WMI OutData[4]" in script
    assert "VERIFIED|mode=$initialMode|source=WMI OutData[4] pre-read" in script
    assert script.index("GetSystemPerformanceMode()") < script.index(
        "SetSystemPerformanceMode([byte]0)"
    )
    assert "hresult=" in script
    assert "user=$($identity.Name); admin=$isAdmin; bits=$bitness" in script


def test_unknown_mode_is_rejected_without_touching_host(monkeypatch):
    called = []
    monkeypatch.setattr(controller, "_is_mechrevo_host", lambda: False)
    monkeypatch.setattr(controller, "_invoke_wmi_mode", lambda mode: called.append(mode) or True)

    assert controller.set_mode(99) is False
    assert controller.set_mode(controller.MECHREVO_MODE_GAME) is False
    assert called == []


def test_mechrevo_cycle_counts(monkeypatch):
    calls = []
    monkeypatch.setattr(controller, "_is_mechrevo_host", lambda: True)
    monkeypatch.setattr(controller, "_invoke_wmi_mode", lambda mode: calls.append(mode) or True)
    monkeypatch.setattr(controller, "_log_snapshot", lambda: {})
    monkeypatch.setattr(controller, "_wait_for_mode_event", lambda mode, before, timeout=0: True)

    assert controller.set_mode(controller.MECHREVO_MODE_GAME) is True
    assert calls == [controller.MECHREVO_MODE_GAME]
    assert controller.set_mode(controller.MECHREVO_MODE_OFFICE) is True
    assert calls == [controller.MECHREVO_MODE_GAME, controller.MECHREVO_MODE_OFFICE]


def test_powershell_exit_zero_without_readback_marker_is_not_success(monkeypatch):
    monkeypatch.setattr(
        controller,
        "_run_hidden",
        lambda command, timeout, encoding=None: subprocess.CompletedProcess(
            command, 0, "OK|stage=InvokeMethod(MiInterface)", ""
        ),
    )

    assert controller._invoke_wmi_mode(controller.MECHREVO_MODE_GAME) is False
    assert "without readback marker" in controller.last_error()


def test_verified_direct_wmi_does_not_require_vendor_log_event(monkeypatch):
    monkeypatch.setattr(controller, "_is_mechrevo_host", lambda: True)
    monkeypatch.setattr(controller, "_log_snapshot", lambda: {})
    monkeypatch.setattr(controller, "_invoke_wmi_mode", lambda mode: True)
    monkeypatch.setattr(
        controller,
        "_wait_for_mode_event",
        lambda mode, before, timeout=0: (_ for _ in ()).throw(
            AssertionError("verified readback must not depend on log events")
        ),
    )

    assert controller.set_mode(controller.MECHREVO_MODE_OFFICE) is True


def test_f10_unchanged_guess_is_not_reported_as_success(monkeypatch):
    monkeypatch.setattr(controller, "_LAST_REQUESTED_MODE", controller.MECHREVO_MODE_OFFICE)

    assert controller._invoke_hotkey_fallback(controller.MECHREVO_MODE_OFFICE) is False
    assert "cannot verify" in controller.last_error()


def test_system_fallback_deletes_task_and_temp_files(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setenv("ProgramData", str(tmp_path))
    monkeypatch.setattr(controller, "_is_process_elevated", lambda: True)

    def fake_run(command, timeout, encoding=None):
        calls.append(command)
        action = command[1].lower()
        if action == "/run":
            script_path = next((tmp_path / "YueMechrevoPowerMode").glob("*/switch.ps1"))
            script_path.with_name("result.txt").write_text(
                "VERIFIED|mode=0|source=WMI OutData[4]|user=SYSTEM; admin=True; bits=64; pid=1",
                encoding="utf-8-sig",
            )
        return subprocess.CompletedProcess(command, 1 if action == "/query" else 0, "", "")

    monkeypatch.setattr(controller, "_run_hidden", fake_run)

    assert controller._invoke_system_wmi_mode(controller.MECHREVO_MODE_GAME) is True
    assert any(command[1].lower() == "/delete" for command in calls)
    assert any(command[1].lower() == "/query" for command in calls)
    assert not (tmp_path / "YueMechrevoPowerMode").exists()


def test_system_fallback_never_claims_success_when_task_remains(monkeypatch, tmp_path):
    monkeypatch.setenv("ProgramData", str(tmp_path))
    monkeypatch.setattr(controller, "_is_process_elevated", lambda: True)

    def fake_run(command, timeout, encoding=None):
        action = command[1].lower()
        if action == "/run":
            script_path = next((tmp_path / "YueMechrevoPowerMode").glob("*/switch.ps1"))
            script_path.with_name("result.txt").write_text(
                "VERIFIED|mode=0|source=WMI OutData[4]|pid=1", encoding="utf-8-sig"
            )
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(controller, "_run_hidden", fake_run)

    assert controller._invoke_system_wmi_mode(controller.MECHREVO_MODE_GAME) is False
    assert "cleanup failed" in controller.last_error()


def test_scheduler_switches_power_mode_before_starting_thread():
    from app_ui.main_window import MainWindow

    order = []
    fake = SimpleNamespace(
        _power_mode_restore_pending=False,
        # 前台宏试运行守卫：未在播放时不应拦截调度提交。
        _manual_macro_playback_busy=lambda: False,
        _activate_scheduler_power_mode=lambda: order.append("game-mode"),
        _restore_scheduler_power_mode=lambda: order.append("office-mode"),
        scheduler=SimpleNamespace(
            begin_run=lambda tasks: order.append("begin-run") or True,
        ),
    )

    assert MainWindow._begin_run_with_power_mode(fake, ["task"]) is True
    assert order == ["game-mode", "begin-run"]


def test_failed_game_switch_still_restores_office_after_run(monkeypatch):
    from app_ui.main_window import MainWindow

    modes = []
    logs = []
    fake = SimpleNamespace(
        _power_mode_restore_pending=False,
        service=SimpleNamespace(
            load_all=lambda: {"scheduler": {"mechrevo_power_mode_enabled": True}}
        ),
        log_view=SimpleNamespace(appendPlainText=logs.append),
    )

    def set_mode(mode):
        modes.append(mode)
        return mode == controller.MECHREVO_MODE_OFFICE

    monkeypatch.setattr(controller, "set_mode", set_mode)
    monkeypatch.setattr(controller, "describe_capability", lambda: "test failure")

    MainWindow._activate_scheduler_power_mode(fake)
    assert fake._power_mode_restore_pending is True
    MainWindow._restore_scheduler_power_mode(fake)

    assert modes == [controller.MECHREVO_MODE_GAME, controller.MECHREVO_MODE_OFFICE]
    assert fake._power_mode_restore_pending is False
    assert any("继续调度" in line for line in logs)
    assert any("已确认恢复办公模式" in line for line in logs)
