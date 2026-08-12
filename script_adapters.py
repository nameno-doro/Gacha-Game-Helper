"""Project/package adapters used by online import and process launching.

The control center historically treated every project as either a Python file
or an executable.  Community automation projects are more varied: Maa Agent
projects need a host GUI, ok-script projects expose different CLI contracts,
and portable releases often ship their own runtime.  This module keeps the
compatibility fields used by the old configuration while providing a small,
side-effect-free inspection and launch contract.
"""
from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable


SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".codex-venv",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "__pycache__",
}

HOST_NAMES = {
    "mfaavalonia.exe",
    "mfaa.exe",
    "mfw.exe",
    "mfw-cfa.exe",
    "mxu.exe",
    "mwu.exe",
}
HOST_CANDIDATES = ["MFAAvalonia.exe", "MFAA.exe", "MFW.exe", "MFW-CFA.exe", "MXU.exe", "MWU.exe"]

ENTRY_NAMES = {
    "main.py",
    "run.py",
    "start.py",
    "launcher.py",
    "app.py",
    "baas.py",
}


@dataclass
class RuntimeSpec:
    kind: str = "system"
    executable: str = ""
    minimum_version: str = ""
    framework: str = ""
    source: str = ""
    required: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class LaunchSpec:
    program: str = ""
    arguments: list[str] = field(default_factory=list)
    working_directory: str = ""
    environment: dict[str, str] = field(default_factory=dict)
    wait_mode: str = "task_process"
    adapter_id: str = "unknown"
    error: str = ""

    @property
    def ready(self) -> bool:
        return bool(self.program) and not self.error


@dataclass
class PreflightReport:
    ok: bool = True
    status: str = "可运行"
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def messages(self) -> list[str]:
        return [*self.errors, *self.warnings]


@dataclass
class ProbeResult:
    adapter_id: str = "unknown"
    legacy_game_type: str = "unknown"
    package_kind: str = "directory"
    confidence: str = "low"
    entrypoint: str = ""
    host_entrypoint: str = ""
    host_entrypoint_candidates: list[str] = field(default_factory=list)
    interface_path: str = ""
    task_profiles: dict[str, str] = field(default_factory=dict)
    default_task: str = ""
    task_mode: str = "unknown"
    runtime: RuntimeSpec = field(default_factory=RuntimeSpec)
    dependency_policy: str = "auto"
    game_process_names: list[str] = field(default_factory=list)
    managed_app_state: str = ""
    managed_app_path: str = ""
    warnings: list[str] = field(default_factory=list)
    signals: list[str] = field(default_factory=list)

    def to_config(self) -> dict[str, Any]:
        return {
            "adapter_id": self.adapter_id,
            "package_kind": self.package_kind,
            "confidence": self.confidence,
            "launch_file": self.entrypoint,
            "host_entrypoint": self.host_entrypoint,
            "host_entrypoint_candidates": list(self.host_entrypoint_candidates),
            "interface_path": self.interface_path,
            "task_profiles": dict(self.task_profiles),
            "default_task": self.default_task,
            "task_mode": self.task_mode,
            "runtime_spec": self.runtime.to_dict(),
            "dependency_policy": self.dependency_policy,
            "game_process_names": list(self.game_process_names),
            "managed_app_state": self.managed_app_state,
            "managed_app_path": self.managed_app_path,
            "adapter_warnings": list(self.warnings),
        }


def _relative(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return str(path)


def _iter_files(root: Path) -> Iterable[Path]:
    if not root.is_dir():
        return []
    files: list[Path] = []
    for current, dirs, names in os.walk(root):
        dirs[:] = [name for name in dirs if name.casefold() not in SKIP_DIRS]
        current_path = Path(current)
        files.extend(current_path / name for name in names)
    return files


def _read_text(path: Path, limit: int = 300_000) -> str:
    try:
        with path.open("r", encoding="utf-8-sig", errors="replace") as handle:
            return handle.read(limit)
    except OSError:
        return ""


def _load_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(_read_text(path))
    except (OSError, json.JSONDecodeError):
        # A few ecosystem projects use JSON-with-comments in interface files.
        text = _read_text(path)
        text = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
        text = re.sub(r"(^|\s)//.*$", r"\1", text, flags=re.MULTILINE)
        try:
            value = json.loads(text)
        except (TypeError, json.JSONDecodeError):
            return None
    return value if isinstance(value, dict) else None


def _package_kind(root: Path, files: list[Path]) -> str:
    if (root / ".codex-release.json").exists():
        return "release-archive"
    if (root / ".git").exists():
        return "source"
    if any(path.suffix.casefold() == ".py" for path in files):
        return "source"
    return "portable-directory"


def _find_by_name(files: list[Path], names: set[str]) -> list[Path]:
    wanted = {name.casefold() for name in names}
    return sorted((path for path in files if path.name.casefold() in wanted), key=lambda p: (len(p.parts), str(p).casefold()))


def _find_python_runtime(root: Path) -> RuntimeSpec:
    candidates = [
        root / "python" / "python.exe",
        root / "python" / "pythonw.exe",
        root / ".venv" / "Scripts" / "python.exe",
        root / "venv" / "Scripts" / "python.exe",
        root / "env" / "Scripts" / "python.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            kind = "bundled-python" if candidate.parent.name.casefold() == "python" else "project-venv"
            return RuntimeSpec(kind=kind, executable=str(candidate), source=_relative(candidate, root), required=True)
    return RuntimeSpec(kind="system-python", executable=sys.executable, required=True)


def _parse_interface_tasks(data: dict[str, Any]) -> dict[str, str]:
    result: dict[str, str] = {}

    def add(value: Any) -> None:
        if isinstance(value, dict):
            name = value.get("name") or value.get("entry") or value.get("label")
            if name:
                result[str(name)] = ""
        elif isinstance(value, list):
            for item in value:
                add(item)

    add(data.get("task", []))
    add(data.get("tasks", []))
    for preset in data.get("preset", []) if isinstance(data.get("preset", []), list) else []:
        if isinstance(preset, dict):
            add(preset.get("task", []))
    return result


def _parse_task_dict(text: str) -> dict[str, str]:
    patterns = (
        r"(?:TASK_NAMES|TASK_ARGS|task_profiles|TASK_MAP)\s*=\s*(\{[^}]+\})",
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.DOTALL)
        if not match:
            continue
        try:
            value = ast.literal_eval(match.group(1))
        except (SyntaxError, ValueError):
            continue
        if isinstance(value, dict):
            return {str(key): str(item) for key, item in value.items()}
    return {}


def _parse_cli_options(paths: Iterable[Path]) -> tuple[set[str], set[str]]:
    options: set[str] = set()
    task_values: set[str] = set()
    for path in paths:
        text = _read_text(path)
        for match in re.finditer(r"(?:add_argument|option)\s*\(([^\n]{0,400})", text):
            options.update(re.findall(r"['\"](-{1,2}[A-Za-z0-9_-]+)['\"]", match.group(1)))
        options.update(re.findall(r"['\"](-{1,2}(?:task|workflow|enable|execute|e|t)[A-Za-z0-9_-]*)['\"]", text, flags=re.IGNORECASE))
        task_values.update(re.findall(r"(?:task|workflow)[^\n]{0,80}['\"]([A-Za-z][A-Za-z0-9_-]{1,32})['\"]", text, flags=re.IGNORECASE))
    return options, task_values


def _guess_process_names(root: Path) -> list[str]:
    name = root.name.casefold()
    mapping = {
        "gf2": ["GF2_Exilium.exe"],
        "wuthering": ["Client-Win64-Shipping.exe"],
        "endfield": ["Endfield.exe"],
        "nte": ["NTEGame.exe"],
        "genshin": ["GenshinImpact.exe", "YuanShen.exe"],
        "starrail": ["StarRail.exe"],
        "march7th": ["StarRail.exe"],
        "zzz": ["ZenlessZoneZero.exe"],
        "azur": ["AzurLane.exe"],
        "onmyoji": ["Onmyoji.exe"],
        "snowbreak": ["SeasunGame.exe"],
        "stellasora": ["StellaSora.exe"],
        "maafbd2": [],
    }
    for key, values in mapping.items():
        if key in name:
            return values
    return []


def _dotnet_runtime(root: Path, executable: Path) -> RuntimeSpec | None:
    candidates = list(executable.parent.glob("*.runtimeconfig.json"))
    candidates.extend(root.rglob("*.runtimeconfig.json"))
    for config in candidates:
        data = _load_json(config)
        if not data:
            continue
        options = data.get("runtimeOptions", {})
        framework = options.get("framework")
        if isinstance(framework, dict):
            return RuntimeSpec(
                kind="dotnet",
                executable=str(executable),
                framework=str(framework.get("name", "")),
                minimum_version=str(framework.get("version", "")),
                source=_relative(config, root),
                required=True,
            )
        frameworks = options.get("frameworks")
        if isinstance(frameworks, list) and frameworks:
            first = frameworks[0] if isinstance(frameworks[0], dict) else {}
            return RuntimeSpec(
                kind="dotnet",
                executable=str(executable),
                framework=str(first.get("name", "")),
                minimum_version=str(first.get("version", "")),
                source=_relative(config, root),
                required=True,
            )
    return None


def _version_tuple(value: str) -> tuple[int, ...]:
    numbers = re.findall(r"\d+", str(value))
    return tuple(int(item) for item in numbers[:4]) or (0,)


def _dotnet_runtime_satisfies(output: str, framework: str, minimum_version: str) -> bool:
    """Match both the framework family and the minimum major/minor version."""
    framework = framework.casefold().strip()
    required = _version_tuple(minimum_version)
    for line in output.splitlines():
        match = re.match(r"\s*([^\s]+)\s+([0-9][^\s]*)\s+", line)
        if not match:
            continue
        installed_framework, installed_version = match.groups()
        if installed_framework.casefold() != framework:
            continue
        if _version_tuple(installed_version) >= required:
            return True
    return False


def _find_managed_app_state(root: Path) -> tuple[str, str]:
    """Detect PyAppify-style launchers whose real app is installed later."""
    candidates = sorted((root / "data" / "apps").glob("*/app.json"))
    for candidate in candidates:
        data = _load_json(candidate)
        if not data or "installed" not in data or not isinstance(data.get("profiles"), list):
            continue
        state = "installed" if data.get("installed") else "not-installed"
        return state, _relative(candidate, root)
    return "", ""


def _select_executable(root: Path, files: list[Path], defaults: dict[str, Any]) -> Path | None:
    preferred: list[str] = []
    explicit = str(defaults.get("launch_file", "")).strip()
    if explicit:
        preferred.append(explicit)
    candidates = defaults.get("launch_file_candidates", [])
    if isinstance(candidates, list):
        preferred.extend(str(item).strip() for item in candidates if str(item).strip())
    preferred.extend(["SRA.exe", "Alas.exe", "BetterGI.exe", "OneDragon-RuntimeLauncher.exe", "OneDragon-Launcher.exe"])

    for wanted in preferred:
        wanted_path = root / wanted
        if wanted_path.is_file():
            return wanted_path
        matches = _find_by_name(files, {Path(wanted).name})
        if matches:
            return matches[0]

    excluded = {"uninstall.exe", "unins000.exe", "vc_redist.x64.exe", "dotnet.exe"}
    candidates = [
        path for path in files
        if path.suffix.casefold() == ".exe"
        and path.name.casefold() not in excluded
        and "crash" not in path.name.casefold()
        and "updater" not in path.name.casefold()
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda path: (path.parent == root, path.stat().st_size if path.exists() else 0), reverse=True)
    return candidates[0]


def probe_project(root: Path | str, defaults: dict[str, Any] | None = None) -> ProbeResult:
    """Inspect a project without installing, launching, or changing it."""
    root = Path(root).resolve()
    defaults = defaults or {}
    files = list(_iter_files(root))
    names = {path.name.casefold() for path in files}
    result = ProbeResult(package_kind=_package_kind(root, files), game_process_names=_guess_process_names(root))
    result.signals.append(f"扫描文件 {len(files)} 个")

    interface_files = _find_by_name(files, {"interface.json"})
    host_names = set(HOST_NAMES)
    configured_hosts = defaults.get("host_entrypoint_candidates", [])
    if isinstance(configured_hosts, list):
        host_names.update(str(item).casefold() for item in configured_hosts if str(item).strip())
    host_files = _find_by_name(files, host_names)
    agent_files = [
        path for path in files
        if path.name.casefold() == "main.py" and "agent" in {part.casefold() for part in path.relative_to(root).parts}
    ]

    if interface_files or host_files or agent_files:
        result.adapter_id = "maa"
        result.legacy_game_type = "MaaFramework"
        result.confidence = "high" if interface_files or host_files else "medium"
        configured_candidates = configured_hosts if isinstance(configured_hosts, list) else []
        result.host_entrypoint_candidates = list(dict.fromkeys(
            [*HOST_CANDIDATES, *(str(item) for item in configured_candidates if str(item).strip())]
        ))
        if interface_files:
            interface = interface_files[0]
            result.interface_path = _relative(interface, root)
            data = _load_json(interface)
            if data:
                result.task_profiles = _parse_interface_tasks(data)
                result.signals.append(f"Maa interface: {result.interface_path}")
            else:
                result.warnings.append(f"interface.json 无法解析: {result.interface_path}")
        host = host_files[0] if host_files else None
        explicit_host = str(defaults.get("host_entrypoint", "")).strip()
        if explicit_host:
            requested = root / explicit_host
            if requested.is_file():
                host = requested
            else:
                matches = _find_by_name(files, {Path(explicit_host).name})
                if matches:
                    host = matches[0]
        if host:
            result.host_entrypoint = _relative(host, root)
            result.entrypoint = result.host_entrypoint
            result.task_mode = "gui"
            result.dependency_policy = "skip"
            result.signals.append(f"Maa 宿主: {result.host_entrypoint}")
        elif agent_files:
            result.task_mode = "unavailable"
            result.dependency_policy = "project-venv"
            result.warnings.extend([
                f"发现 Maa Agent: {_relative(agent_files[0], root)}，不能直接作为独立脚本启动",
                "缺少 MFAAvalonia/MFAA 宿主，请先导入发布包或选择外部 Maa GUI",
            ])
            result.signals.append(f"Maa Agent: {_relative(agent_files[0], root)}")
        else:
            result.task_mode = "unavailable"
            result.dependency_policy = "skip"
            result.warnings.append("发现 Maa 资源但未找到可启动的 Maa GUI 宿主")
        result.runtime = _find_python_runtime(root)
        if result.runtime.kind == "system-python" and result.dependency_policy == "skip":
            result.runtime = RuntimeSpec(kind="none", required=False)
        return result

    python_files = [path for path in files if path.suffix.casefold() == ".py"]
    main_files = [path for path in files if path.name.casefold() in ENTRY_NAMES]
    config_files = [path for path in files if path.name.casefold() in {"config.py", "settings.py", "setting.py"}]
    if main_files:
        main_files.sort(key=lambda path: (path.name.casefold() != "main.py", len(path.parts), str(path).casefold()))
        entry = main_files[0]
        nearby_configs = [path for path in config_files if path.parent == entry.parent] or config_files[:3]
        text = "\n".join(_read_text(path) for path in [entry, *nearby_configs])
        profiles = _parse_task_dict(text)
        options, task_values = _parse_cli_options([entry, *nearby_configs])
        is_ok = bool(config_files) or any(token in text.casefold() for token in ("ok-script", "ok_oldking", "ok-wuthering", "-t", "--task"))
        result.adapter_id = "ok-script" if is_ok else "python"
        result.legacy_game_type = "ok-script" if is_ok else "python-script"
        result.confidence = "high" if is_ok and config_files else "medium"
        result.entrypoint = _relative(entry, root)
        result.task_profiles = profiles
        if not profiles and task_values and ("--task" in options or "--workflow" in options):
            result.warnings.append("发现任务参数，但未能安全解析任务名称；未自动生成参数")
        result.default_task = next(iter(profiles), "")
        result.task_mode = "cli"
        result.runtime = _find_python_runtime(root)
        result.dependency_policy = "project-venv"
        result.signals.append(f"Python 入口: {result.entrypoint}")
        return result
    if python_files:
        entry = sorted(python_files, key=lambda path: (len(path.parts), str(path).casefold()))[0]
        result.adapter_id = "python"
        result.legacy_game_type = "python-script"
        result.confidence = "low"
        result.entrypoint = _relative(entry, root)
        result.task_mode = "cli"
        result.runtime = _find_python_runtime(root)
        result.dependency_policy = "project-venv"
        result.warnings.append("仅发现 Python 文件，未确认项目启动协议")
        return result

    executable = _select_executable(root, files, defaults)
    if executable:
        result.entrypoint = _relative(executable, root)
        runtime = _dotnet_runtime(root, executable)
        has_embedded = any(
            path.name.casefold() in {"python.exe", "pythonw.exe"}
            and path.parent.name.casefold() in {"python", "scripts"}
            for path in files
        ) or any(part.casefold() == "runtimes" for path in files for part in path.relative_to(root).parts)
        if has_embedded:
            result.adapter_id = "embedded-runtime"
            result.legacy_game_type = "gui-app"
            result.signals.append("发现项目内置运行时")
        else:
            result.adapter_id = "standalone-exe"
            result.legacy_game_type = "gui-app"
        result.confidence = "high" if executable.parent == root else "medium"
        result.task_mode = "gui"
        result.dependency_policy = "skip"
        managed_state, managed_path = _find_managed_app_state(root)
        result.managed_app_state = managed_state
        result.managed_app_path = managed_path
        if managed_state == "not-installed":
            result.warnings.append(
                f"检测到启动器内部应用尚未安装: {managed_path}，请先在启动器内完成安装"
            )
        if runtime is not None:
            result.runtime = runtime
        elif has_embedded:
            result.runtime = _find_python_runtime(root)
        else:
            result.runtime = RuntimeSpec(kind="none", required=False)
        result.signals.append(f"EXE 入口: {result.entrypoint}")
        return result

    for suffix, adapter, legacy in ((".bat", "batch", "batch"), (".cmd", "batch", "batch"), (".sh", "shell", "shell-script"), (".lua", "lua", "lua-script")):
        candidates = sorted((path for path in files if path.suffix.casefold() == suffix), key=lambda path: (len(path.parts), str(path).casefold()))
        if candidates:
            result.adapter_id = adapter
            result.legacy_game_type = legacy
            result.confidence = "low"
            result.entrypoint = _relative(candidates[0], root)
            result.task_mode = "cli"
            result.dependency_policy = "none"
            return result
    return result


def build_launch_spec(game: Any, task_name: str | None = None) -> LaunchSpec:
    """Build a safe process command from a game entry and its adapter metadata."""
    root = Path(str(getattr(game, "path", ""))).resolve()
    if not root.is_dir():
        return LaunchSpec(error=f"游戏文件夹不存在: {root}")
    defaults = {
        "launch_file": getattr(game, "launch_file", ""),
        "launch_file_candidates": getattr(game, "launch_file_candidates", []),
        "host_entrypoint": getattr(game, "host_entrypoint", ""),
        "host_entrypoint_candidates": getattr(game, "host_entrypoint_candidates", []),
    }
    probe = probe_project(root, defaults)
    configured_adapter = str(getattr(game, "adapter_id", "")).strip()
    adapter_id = configured_adapter or probe.adapter_id
    entrypoint = str(getattr(game, "launch_file", "")).strip()
    if adapter_id == "maa":
        # The user-facing launch_file is also the Maa host entrypoint.  Keep
        # the old host_entrypoint field as a compatibility fallback so an
        # existing config remains runnable after the UI stops exposing it.
        entrypoint = (
            str(getattr(game, "launch_file", "")).strip()
            or str(getattr(game, "host_entrypoint", "")).strip()
            or probe.host_entrypoint
        )
        if not entrypoint:
            return LaunchSpec(adapter_id="maa", error="不能直接启动 Maa Agent：缺少 MFAAvalonia/MFAA 宿主")
        wait_mode = "detached_gui"
    else:
        if entrypoint and Path(entrypoint).name.casefold() == "main.py" and "agent" in {part.casefold() for part in Path(entrypoint).parts} and probe.adapter_id == "maa":
            return LaunchSpec(adapter_id="maa", error="不能直接启动 Maa Agent：请配置 MFAAvalonia/MFAA 宿主")
        entrypoint = entrypoint or probe.entrypoint
        wait_mode = "detached_gui" if probe.task_mode == "gui" else "task_process"
    target = root / entrypoint
    if not target.is_file():
        matches = _find_by_name(list(_iter_files(root)), {Path(entrypoint).name}) if entrypoint else []
        target = matches[0] if matches else target
    if not target.is_file():
        return LaunchSpec(adapter_id=adapter_id, error=f"启动文件不存在: {entrypoint or '未识别'}")

    raw_args = ""
    task_profiles = getattr(game, "task_profiles", {}) or {}
    if task_name and task_name in task_profiles and adapter_id != "maa":
        raw_args = str(task_profiles.get(task_name, ""))
    if not raw_args and adapter_id != "maa":
        raw_args = str(getattr(game, "launch_args", "") or "")
    try:
        import shlex
        arguments = shlex.split(raw_args, posix=False) if raw_args else []
    except ValueError:
        arguments = raw_args.split() if raw_args else []

    suffix = target.suffix.casefold()
    if suffix == ".py":
        runtime = getattr(game, "runtime_spec", {}) or {}
        executable = runtime.get("executable", "") if isinstance(runtime, dict) else ""
        interpreter = Path(executable) if executable else None
        if interpreter is None or not interpreter.is_file():
            interpreter = Path(probe.runtime.executable) if probe.runtime.executable else Path(sys.executable)
        command = [str(interpreter), str(target), *arguments]
    else:
        command = [str(target), *arguments]
    return LaunchSpec(
        program=command[0],
        arguments=command[1:],
        working_directory=str(root),
        wait_mode=wait_mode,
        adapter_id=adapter_id,
    )


def preflight_project(root: Path | str, probe: ProbeResult | None = None) -> PreflightReport:
    root = Path(root).resolve()
    probe = probe or probe_project(root)
    report = PreflightReport()
    if not root.is_dir():
        report.ok = False
        report.status = "路径不存在"
        report.errors.append(str(root))
        return report
    if probe.adapter_id == "maa" and not probe.host_entrypoint:
        report.ok = False
        report.status = "缺少 Maa 宿主"
        report.errors.extend(probe.warnings or ["请配置 MFAAvalonia/MFAA 宿主"])
        return report
    if probe.managed_app_state == "not-installed":
        report.ok = False
        report.status = "需要安装内置应用"
        report.errors.append(
            f"发布包是启动器，内部应用尚未安装: {probe.managed_app_path or 'data/apps/*/app.json'}"
        )
        report.warnings.extend(probe.warnings)
        return report
    if probe.runtime.kind == "dotnet":
        if not shutil.which("dotnet"):
            report.ok = False
            report.status = f"缺少 .NET Runtime {probe.runtime.minimum_version or ''}".strip()
            report.errors.append("未找到 dotnet，请安装项目要求的 Desktop Runtime")
        else:
            try:
                result = subprocess.run(["dotnet", "--list-runtimes"], capture_output=True, text=True, timeout=10, check=False)
                if result.returncode != 0:
                    report.warnings.append("dotnet 已安装，但无法读取运行时列表")
                elif probe.runtime.framework and not _dotnet_runtime_satisfies(
                    result.stdout,
                    probe.runtime.framework,
                    probe.runtime.minimum_version,
                ):
                    report.ok = False
                    report.status = f"缺少 .NET Runtime {probe.runtime.minimum_version or probe.runtime.framework}".strip()
                    report.errors.append(f"需要 {probe.runtime.framework} {probe.runtime.minimum_version}".strip())
            except (OSError, subprocess.TimeoutExpired):
                report.warnings.append("检查 dotnet 运行时超时")
    if probe.adapter_id in {"maa", "ok-script", "python"} and probe.runtime.kind == "system-python" and not shutil.which("python"):
        report.warnings.append("未找到系统 Python；若项目没有内置运行时，源码模式可能无法启动")
    if probe.warnings:
        report.warnings.extend(item for item in probe.warnings if item not in report.warnings)
    if report.ok and report.warnings:
        report.status = "可运行（有提示）"
    return report


def adapter_config(root: Path | str, defaults: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return scanner output in the legacy game-wizard shape."""
    result = probe_project(root, defaults)
    config = result.to_config()
    config["start_type"] = "gui" if result.task_mode == "gui" or result.adapter_id == "maa" else "auto"
    config["launch_args"] = ""
    config["close_game_after"] = False
    return config


def project_integration_advice(
    root: Path | str,
    probe: ProbeResult | None = None,
) -> list[str]:
    """Return import-time advice for the scheduler/script boundary.

    Third-party projects do not share a stable configuration schema, so the
    importer must not rewrite their files based on a few similarly named
    options.  This helper performs a read-only probe and produces a short
    checklist that is stored with the game entry and shown after import.
    """
    root = Path(root).resolve()
    probe = probe or probe_project(root)
    if (
        probe.adapter_id == "unknown"
        and probe.task_mode == "unknown"
        and not probe.game_process_names
    ):
        return []
    advice: list[str] = []

    # These two adapters need an explicit lifecycle reminder.  Keep this
    # branch before the legacy wording below so imported projects get the
    # corrected semantics: auto-run is enabled, not disabled.
    if probe.adapter_id in {"ok-script", "maa"}:
        if probe.adapter_id == "ok-script":
            if probe.task_profiles:
                advice.append(
                    "已识别到可通过启动参数注入任务；请开启脚本的“启动时自动运行任务”，或确认外部命令注入会触发该任务。"
                )
            else:
                advice.append(
                    "未识别到可注入任务参数；请在脚本设置中开启“启动时自动运行任务”，并设置正确的默认任务。"
                )
            advice.append("请将脚本设置为单次任务完成后自动退出，不要保持常驻或循环运行。")
        else:
            advice.append(
                "Maa 项目已识别任务列表；当前控制台不会向 MFAAvalonia/MFAA 注入任务启动参数，请在宿主或项目内开启任务自动运行，或使用项目自己的外部命令。"
            )
            advice.append("请在 Maa 宿主/项目设置中启用任务完成后停止或退出，避免调度器一直等待。")
        if probe.game_process_names:
            advice.append(
                "已识别游戏进程：%s；如需调度结束后关游戏，请在游戏详情启用“完成后关闭游戏”。"
                % ", ".join(probe.game_process_names)
            )
        else:
            advice.append(
                "未识别到游戏进程名；如需调度结束后关游戏，请在游戏详情补充进程名并启用“完成后关闭游戏”。"
            )
        return list(dict.fromkeys(item for item in advice if item.strip()))

    if probe.adapter_id == "ok-script":
        if probe.task_profiles:
            advice.append(
                "已识别到可通过启动参数注入任务；请关闭脚本的“启动时自动运行/自动执行全部任务”，由控制台按任务参数启动。"
            )
        else:
            advice.append(
                "未识别到可注入任务参数；请在脚本设置中配置单次任务入口，或明确设置默认任务，避免启动后只打开界面。"
            )
        advice.append("请将脚本设置为单次任务完成后自动退出，不要保持常驻或循环运行。")
    elif probe.adapter_id == "maa":
        advice.append(
            "Maa 项目已识别任务列表；请在宿主中确认启动后不会自动重复执行任务，任务选择以宿主或项目支持的外部命令为准。"
        )
        advice.append("请在 Maa 宿主/项目设置中启用任务完成后停止或退出，避免调度器一直等待。")
    elif probe.task_mode == "cli":
        advice.append("请确认脚本启动后只执行一个任务，并在任务完成后退出，不要保持常驻。")
    elif probe.task_mode == "gui":
        advice.append("请确认启动器/宿主的任务完成后会停止；控制台的“完成后关闭游戏”仅作为进程清理兜底。")

    if probe.game_process_names:
        advice.append(
            "已识别游戏进程：%s；如需调度结束后关游戏，请在游戏详情启用“完成后关闭游戏”。"
            % ", ".join(probe.game_process_names)
        )
    else:
        advice.append(
            "未识别到游戏进程名；如需调度结束后关游戏，请在游戏详情补充进程名并启用“完成后关闭游戏”。"
        )

    return list(dict.fromkeys(item for item in advice if item.strip()))


# Public adapter-contract aliases.  Keeping these small functions separate
# makes the contract discoverable to callers without forcing them to know the
# recursive scanner's internal name.
def scan_tasks(root: Path | str, defaults: dict[str, Any] | None = None) -> dict[str, str]:
    return probe_project(root, defaults).task_profiles


def resolve_runtime(root: Path | str, defaults: dict[str, Any] | None = None) -> RuntimeSpec:
    return probe_project(root, defaults).runtime


def preflight(root: Path | str, probe: ProbeResult | None = None) -> PreflightReport:
    return preflight_project(root, probe)
