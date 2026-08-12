"""Best-effort Mechrevo power-mode integration.

The OEM hotkey is hardware/ACPI driven and is not available on most PCs.
This module is deliberately isolated from scheduling: all failures are
reported as a false result and must never raise into the scheduler.
"""
from __future__ import annotations

import base64
import ctypes
import logging
import os
import platform
import shutil
import time
import subprocess
import uuid
from datetime import datetime, timedelta
from pathlib import Path

LOGGER = logging.getLogger(__name__)

MECHREVO_MODE_GAME = 0
MECHREVO_MODE_RAGE = 1
MECHREVO_MODE_OFFICE = 2
_OEM_DIR = Path(r"C:\Program Files (x86)\蛟龙游戏控制中心")
_OEM_SERVICE = "BLDHotKeyService"
_LAST_ERROR = ""
_LAST_REQUESTED_MODE: int | None = None
_OEM_LOG_DIR = _OEM_DIR / "ErrorLog"
_SYSTEM_PER_MODE_METHOD = 8
_SYSTEM_PER_MODE_VALUE_OFFSET = 4
_MODE_EVENT_TIMEOUT = 3.5
_SYSTEM_TASK_TIMEOUT = 10.0


def _is_mechrevo_host() -> bool:
    if platform.system() != "Windows":
        return False
    # Do not require WMI/admin access. The installed OEM control stack is a
    # sufficient and much cheaper capability check.
    return (_OEM_DIR / "BLDHotKeyService.exe").exists() and (
        (_OEM_DIR / "BLDFnHotkeyUtility.exe").exists()
        or (_OEM_DIR / "蛟龙游戏控制中心.exe").exists()
    )


def _is_process_elevated() -> bool:
    """Return whether the current process has an elevated Windows token."""
    if platform.system() != "Windows":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _powershell_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _build_wmi_script(mode: int, result_path: Path | None = None) -> str:
    """Build the vendor-compatible request with stage/identity diagnostics."""
    result_literal = _powershell_literal(str(result_path)) if result_path else "$null"
    return f'''$ErrorActionPreference = "Stop"
$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$resultPath = {result_literal}
$stage = "identity"
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
$isAdmin = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
$bitness = [IntPtr]::Size * 8
$context = "user=$($identity.Name); admin=$isAdmin; bits=$bitness; pid=$PID"
try {{
    $stage = "compile strongly typed WMI helper"
    # PowerShell's ManagementBaseObject adapter wraps byte[] in PSObject on
    # indexed assignment and can fail with PSObject -> System.Array. Keep the
    # current GUI assembly's exact .NET call shape in C# so InData remains a
    # real byte[]. The GUI and hotkey utility use different value offsets;
    # the GUI's SetValue(SystemPerMode, object) writes the mode at byte 4.
    $source = @'
using System;
using System.Management;

public static class YueMechrevoStronglyTypedWmi
{{
    public static string SetSystemPerformanceMode(byte mode)
    {{
        string stage = "construct ManagementObject";
        try
        {{
            using (ManagementObject obj = new ManagementObject(
                @"root\\WMI",
                @"MICommonInterface.InstanceName='ACPI\\PNP0C14\\MIFS_0'",
                new ObjectGetOptions()))
            {{
                stage = "GetMethodParameters(MiInterface)";
                ManagementBaseObject parameters = obj.GetMethodParameters("MiInterface");
                byte[] data = new byte[32];
                data[1] = 251;
                data[3] = {_SYSTEM_PER_MODE_METHOD};
                data[{_SYSTEM_PER_MODE_VALUE_OFFSET}] = mode;
                stage = "assign InData byte[]";
                parameters["InData"] = data;
                stage = "InvokeMethod(MiInterface)";
                ManagementBaseObject result = obj.InvokeMethod("MiInterface", parameters, null);
                if (result == null)
                    throw new InvalidOperationException("InvokeMethod returned null");
                result.Dispose();
                parameters.Dispose();
                return stage;
            }}
        }}
        catch (Exception ex)
        {{
            throw new InvalidOperationException("vendorStage=" + stage + "; " + ex.Message, ex);
        }}
    }}

    public static byte GetSystemPerformanceMode()
    {{
        string stage = "construct ManagementObject for readback";
        try
        {{
            using (ManagementObject obj = new ManagementObject(
                @"root\\WMI",
                @"MICommonInterface.InstanceName='ACPI\\PNP0C14\\MIFS_0'",
                new ObjectGetOptions()))
            {{
                stage = "GetMethodParameters(MiInterface) for readback";
                ManagementBaseObject parameters = obj.GetMethodParameters("MiInterface");
                byte[] data = new byte[32];
                data[1] = 250;
                data[3] = {_SYSTEM_PER_MODE_METHOD};
                stage = "assign Get InData byte[]";
                parameters["InData"] = data;
                stage = "InvokeMethod(MiInterface) for readback";
                ManagementBaseObject result = obj.InvokeMethod("MiInterface", parameters, null);
                if (result == null)
                    throw new InvalidOperationException("readback InvokeMethod returned null");
                byte[] outData = result["OutData"] as byte[];
                if (outData == null || outData.Length <= 4)
                    throw new InvalidOperationException("readback OutData is missing or too short");
                byte currentMode = outData[4];
                result.Dispose();
                parameters.Dispose();
                return currentMode;
            }}
        }}
        catch (Exception ex)
        {{
            throw new InvalidOperationException("vendorStage=" + stage + "; " + ex.Message, ex);
        }}
    }}
}}
'@
    Add-Type -TypeDefinition $source -Language CSharp -ReferencedAssemblies "System.Management"
    $stage = "read current SystemPerMode before SetValue"
    $preReadNote = "not attempted"
    $initialMode = [byte]255
    try {{
        $initialMode = [YueMechrevoStronglyTypedWmi]::GetSystemPerformanceMode()
        $preReadNote = "mode=$initialMode"
    }} catch {{
        $preReadNote = (($_ | Out-String).Trim() -replace "[\\r\\n]+", " ")
    }}
    if ($initialMode -eq [byte]{int(mode)}) {{
        $message = "VERIFIED|mode=$initialMode|source=WMI OutData[4] pre-read|stage=$stage|$context"
        Write-Output $message
        if ($null -ne $resultPath) {{ Set-Content -LiteralPath $resultPath -Value $message -Encoding UTF8 }}
        exit 0
    }}
    $stage = "strongly typed SetValue(SystemPerMode, Byte)"
    $vendorStage = [YueMechrevoStronglyTypedWmi]::SetSystemPerformanceMode([byte]{int(mode)})
    $stage = "read back SystemPerMode from OutData[4]"
    $actualMode = [byte]255
    for ($attempt = 0; $attempt -lt 20; $attempt++) {{
        Start-Sleep -Milliseconds 100
        $actualMode = [YueMechrevoStronglyTypedWmi]::GetSystemPerformanceMode()
        if ($actualMode -eq [byte]{int(mode)}) {{ break }}
    }}
    if ($actualMode -ne [byte]{int(mode)}) {{
        throw "mode readback mismatch: expected={int(mode)}, actual=$actualMode"
    }}
    $message = "VERIFIED|mode=$actualMode|source=WMI OutData[4] post-set|stage=$vendorStage|preRead=$preReadNote|$context"
    Write-Output $message
    if ($null -ne $resultPath) {{ Set-Content -LiteralPath $resultPath -Value $message -Encoding UTF8 }}
    exit 0
}} catch {{
    $rootException = $_.Exception
    while ($null -ne $rootException.InnerException) {{ $rootException = $rootException.InnerException }}
    $hresult = "0x{{0:X8}}" -f ($rootException.HResult -band 0xFFFFFFFFL)
    $raw = ($_ | Out-String).Trim() -replace "[\\r\\n]+", " "
    $message = "ERROR|stage=$stage|$context|preRead=$preReadNote|hresult=$hresult|type=$($rootException.GetType().FullName)|raw=$raw"
    [Console]::Error.WriteLine($message)
    if ($null -ne $resultPath) {{ Set-Content -LiteralPath $resultPath -Value $message -Encoding UTF8 }}
    exit 1
}}
'''


def _compact_output(value: str, limit: int = 1200) -> str:
    compact = value.replace("\r", " ").replace("\n", " ").strip()
    if "ERROR|" in compact:
        compact = compact[compact.find("ERROR|"):]
        if "<Objs" in compact:
            compact = compact[:compact.find("<Objs")]
        return compact[:limit].strip()
    return compact[-limit:]


def _run_hidden(
    command: list[str],
    timeout: float,
    encoding: str | None = None,
) -> subprocess.CompletedProcess[str]:
    kwargs = {
        "capture_output": True,
        "text": True,
        "errors": "replace",
        "timeout": timeout,
        "check": False,
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
    }
    if encoding:
        kwargs["encoding"] = encoding
    return subprocess.run(command, **kwargs)


def _invoke_wmi_mode(mode: int) -> bool:
    """Invoke the Mechrevo ACPI WMI mode method.

    Reverse-engineered from the installed Gaming Control Center GUI assembly:
    MICommonInterface.MiInterface receives a 32-byte InData buffer where
    byte 4 is the mode value, byte 1 is 251, and byte 3 is SystemPerMode.
    BLDFnHotkeyUtility.exe has a different byte-0 helper protocol, but the
    GUI's byte-4 protocol is the one used by its power-mode buttons.
    The vendor GUI requires elevation, so this may fail for a non-elevated
    control-center process; that failure is intentionally non-fatal.
    """
    global _LAST_ERROR
    _LAST_ERROR = ""
    try:
        script = _build_wmi_script(mode)
        encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
        completed = _run_hidden(
            ["powershell.exe", "-STA", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            timeout=8.0,
            encoding="utf-8",
        )
        if completed.returncode != 0:
            error = completed.stderr.strip() or completed.stdout.strip() or f"PowerShell exit code {completed.returncode}"
            _LAST_ERROR = _compact_output(error)
            LOGGER.debug("Mechrevo WMI mode switch failed: %s", _LAST_ERROR)
            return False
        output = _compact_output(completed.stdout)
        marker = f"VERIFIED|mode={mode}|"
        if marker not in output:
            _LAST_ERROR = f"PowerShell exited successfully without readback marker {marker}: {output}"
            return False
        _LAST_ERROR = output
        return True
    except Exception as exc:  # pragma: no cover - Windows-only fallback
        _LAST_ERROR = str(exc)
        LOGGER.debug("Mechrevo WMI mode unavailable: %s", exc)
        return False


def _invoke_system_wmi_mode(mode: int) -> bool:
    """Run one vendor-compatible WMI request as SYSTEM via a transient task."""
    global _LAST_ERROR
    if not _is_process_elevated():
        _LAST_ERROR = "SYSTEM fallback skipped: current process is not elevated"
        return False

    token = uuid.uuid4().hex
    task_name = f"Yue-Mechrevo-PowerMode-{token}"
    root = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "YueMechrevoPowerMode" / token
    script_path = root / "switch.ps1"
    result_path = root / "result.txt"
    task_created = False
    try:
        root.mkdir(parents=True, exist_ok=False)
        script_path.write_text(_build_wmi_script(mode, result_path), encoding="utf-8-sig")
        powershell = (
            Path(os.environ.get("SystemRoot", r"C:\Windows"))
            / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        )
        task_command = (
            f'"{powershell}" -NoProfile -NonInteractive -ExecutionPolicy Bypass '
            f'-File "{script_path}"'
        )
        start_time = (datetime.now() + timedelta(minutes=2)).strftime("%H:%M")
        created = _run_hidden(
            [
                "schtasks.exe", "/Create", "/TN", task_name, "/SC", "ONCE", "/ST", start_time,
                "/RU", "SYSTEM", "/RL", "HIGHEST", "/TR", task_command, "/F",
            ],
            timeout=8.0,
        )
        if created.returncode != 0:
            _LAST_ERROR = "SYSTEM task create failed: " + _compact_output(
                created.stderr or created.stdout or f"exit code {created.returncode}"
            )
            return False
        task_created = True
        started = _run_hidden(["schtasks.exe", "/Run", "/TN", task_name], timeout=5.0)
        if started.returncode != 0:
            _LAST_ERROR = "SYSTEM task start failed: " + _compact_output(
                started.stderr or started.stdout or f"exit code {started.returncode}"
            )
            return False
        deadline = time.monotonic() + _SYSTEM_TASK_TIMEOUT
        while time.monotonic() < deadline:
            if result_path.exists():
                result = result_path.read_text(encoding="utf-8-sig", errors="replace").strip()
                _LAST_ERROR = _compact_output(result)
                return result.startswith(f"VERIFIED|mode={mode}|")
            time.sleep(0.1)
        _LAST_ERROR = f"SYSTEM task timed out after {_SYSTEM_TASK_TIMEOUT:.0f}s without a result"
        return False
    except Exception as exc:
        _LAST_ERROR = f"SYSTEM fallback exception: {exc}"
        return False
    finally:
        cleanup_failed = False
        if task_created:
            try:
                _run_hidden(["schtasks.exe", "/End", "/TN", task_name], timeout=4.0)
            except Exception:
                pass
            try:
                _run_hidden(["schtasks.exe", "/Delete", "/TN", task_name, "/F"], timeout=4.0)
            except Exception:
                cleanup_failed = True
            try:
                remains = _run_hidden(["schtasks.exe", "/Query", "/TN", task_name], timeout=4.0)
                cleanup_failed = cleanup_failed or remains.returncode == 0
            except Exception:
                cleanup_failed = True
        for _ in range(5):
            try:
                if root.exists():
                    shutil.rmtree(root)
                break
            except OSError:
                time.sleep(0.1)
        try:
            root.parent.rmdir()
        except OSError:
            pass
        if root.exists():
            cleanup_failed = True
        if cleanup_failed:
            _LAST_ERROR = f"SYSTEM fallback cleanup failed for task {task_name}"
            return False


def _send_f10_scancode() -> bool:
    """Send one F10 hardware scancode to the OEM hotkey service."""
    if platform.system() != "Windows":
        return False

    class _MouseInput(ctypes.Structure):
        _fields_ = [
            ("dx", ctypes.c_long),
            ("dy", ctypes.c_long),
            ("mouseData", ctypes.c_ulong),
            ("dwFlags", ctypes.c_ulong),
            ("time", ctypes.c_ulong),
            ("dwExtraInfo", ctypes.c_ulonglong),
        ]

    class _KeyboardInput(ctypes.Structure):
        _fields_ = [
            ("wVk", ctypes.c_ushort),
            ("wScan", ctypes.c_ushort),
            ("dwFlags", ctypes.c_ulong),
            ("time", ctypes.c_ulong),
            ("dwExtraInfo", ctypes.c_ulonglong),
        ]

    class _InputUnion(ctypes.Union):
        # INPUT is 40 bytes on x64 because the union also contains
        # MOUSEINPUT (32 bytes). Omitting it makes SendInput return ERROR_INVALID_PARAMETER.
        _fields_ = [("mi", _MouseInput), ("ki", _KeyboardInput)]

    class _Input(ctypes.Structure):
        _fields_ = [("type", ctypes.c_ulong), ("data", _InputUnion)]

    KEYBOARD_INPUT = 1
    KEYEVENTF_SCANCODE = 0x0008
    KEYEVENTF_KEYUP = 0x0002
    F10_SCANCODE = 0x44
    inputs = (_Input * 2)()
    inputs[0].type = KEYBOARD_INPUT
    inputs[0].data.ki = _KeyboardInput(0, F10_SCANCODE, KEYEVENTF_SCANCODE, 0, 0)
    inputs[1].type = KEYBOARD_INPUT
    inputs[1].data.ki = _KeyboardInput(
        0, F10_SCANCODE, KEYEVENTF_SCANCODE | KEYEVENTF_KEYUP, 0, 0
    )
    try:
        send_input = ctypes.windll.user32.SendInput
        send_input.argtypes = [ctypes.c_uint, ctypes.POINTER(_Input), ctypes.c_int]
        send_input.restype = ctypes.c_uint
        sent = send_input(2, ctypes.cast(inputs, ctypes.POINTER(_Input)), ctypes.sizeof(_Input))
        time.sleep(0.08)
        if sent != 2:
            LOGGER.debug("Mechrevo F10 fallback SendInput failed: %s", ctypes.get_last_error())
        return sent == 2
    except Exception as exc:
        LOGGER.debug("Mechrevo F10 fallback unavailable: %s", exc)
        return False


def _log_snapshot() -> dict[Path, tuple[int, int]]:
    try:
        return {
            path: (path.stat().st_size, path.stat().st_mtime_ns)
            for path in _OEM_LOG_DIR.glob("*.log")
        }
    except Exception:
        return {}


def _has_mode_event(mode: int, before: dict[Path, tuple[int, int]]) -> bool:
    marker = f"SystemPerMode eVENTvalue: {mode}"
    try:
        for path in _OEM_LOG_DIR.glob("*.log"):
            stat = path.stat()
            old_size, old_mtime = before.get(path, (0, 0))
            if stat.st_size <= old_size and stat.st_mtime_ns <= old_mtime:
                continue
            with path.open("rb") as stream:
                stream.seek(old_size if path in before else 0)
                text = stream.read().decode("utf-8", errors="ignore")
            if marker in text:
                return True
    except Exception:
        return False
    return False


def _wait_for_mode_event(
    mode: int,
    before: dict[Path, tuple[int, int]],
    timeout: float = _MODE_EVENT_TIMEOUT,
) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _has_mode_event(mode, before):
            return True
        time.sleep(0.1)
    return _has_mode_event(mode, before)


def _invoke_hotkey_fallback(mode: int) -> bool:
    """Use the OEM F10 cycle when direct WMI is unavailable.

    The control center cycles Balance/Game -> Performance/Rage -> Quiet/Office.
    The scheduler starts from the configured quiet/office baseline, so the
    first request defaults to office mode when no previous request is known.
    Every fallback result is verified against the OEM event log.
    """
    global _LAST_REQUESTED_MODE, _LAST_ERROR
    current = _LAST_REQUESTED_MODE
    if current is None:
        current = MECHREVO_MODE_OFFICE
    cycles = (mode - current) % 3
    if cycles == 0:
        _LAST_ERROR = f"F10 fallback cannot verify an unchanged target mode ({mode})"
        return False
    before = _log_snapshot()
    for _ in range(cycles):
        if not _send_f10_scancode():
            _LAST_ERROR = "F10 硬件热键发送失败"
            return False
        time.sleep(0.35)
    if _wait_for_mode_event(mode, before, timeout=2.5):
        _LAST_REQUESTED_MODE = mode
        _LAST_ERROR = ""
        return True
    _LAST_ERROR = f"蛟龙中心未记录目标模式事件（{mode}）"
    return False


def set_mode(mode: int) -> bool:
    """Attempt to set a Mechrevo mode, returning success without raising.

    The OEM control center exposes the mode switch through its ACPI WMI
    interface. Unsupported machines, unavailable permissions, or a failed
    WMI invocation simply return False so scheduling can continue normally.
    """
    if mode not in {MECHREVO_MODE_GAME, MECHREVO_MODE_RAGE, MECHREVO_MODE_OFFICE}:
        return False
    if not _is_mechrevo_host():
        return False
    global _LAST_REQUESTED_MODE, _LAST_ERROR
    try:
        failures: list[str] = []

        before = _log_snapshot()
        direct_invoked = _invoke_wmi_mode(mode)
        direct_diagnostic = _LAST_ERROR
        if direct_invoked:
            _LAST_REQUESTED_MODE = mode
            _LAST_ERROR = ""
            return True
        if _wait_for_mode_event(mode, before, timeout=0.8):
            _LAST_REQUESTED_MODE = mode
            _LAST_ERROR = ""
            return True
        failures.append(f"direct WMI/readback failed: {direct_diagnostic}")

        before = _log_snapshot()
        system_invoked = _invoke_system_wmi_mode(mode)
        system_diagnostic = _LAST_ERROR
        if system_invoked:
            _LAST_REQUESTED_MODE = mode
            _LAST_ERROR = ""
            return True
        if _wait_for_mode_event(mode, before, timeout=0.8):
            _LAST_REQUESTED_MODE = mode
            _LAST_ERROR = ""
            return True
        failures.append(f"SYSTEM WMI/readback failed: {system_diagnostic}")

        # SendInput F10 is deliberately not used here. It is a foreground-app
        # keystroke, not the firmware Fn+F10 event consumed by the OEM stack,
        # and can therefore affect an unrelated app without changing power mode.
        _LAST_ERROR = "; ".join(item for item in failures if item)
        return False
    except Exception as exc:
        _LAST_ERROR = f"unexpected power-mode exception: {exc}"
        LOGGER.debug("Mechrevo mode switch ignored: %s", exc)
        return False


def describe_capability() -> str:
    if not _is_mechrevo_host():
        return "非机械革命或未安装控制中心"
    if not _is_process_elevated():
        return "机械革命控制中心可用，但当前总控台不是管理员权限"
    if _LAST_ERROR:
        return f"机械革命控制中心可用，但功率模式切换失败：{_LAST_ERROR}"
    return "机械革命控制中心可用（管理员权限）"


def last_error() -> str:
    """Return the latest low-level switch error for UI diagnostics."""
    return _LAST_ERROR
