"""Application service for recording, saving, and scheduling per-game macros."""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

from config_service import ConfigService
from macro_engine.models import Macro, MacroMeta, WindowSignature, is_volatile_class_name
from macro_engine.recorder import MacroRecorder
from macro_engine.storage import save_macro
from macro_engine.window_guard import WindowGuard
from scheduler import TaskRequest


class MacroService:
    def __init__(self, base_dir: Path | str | None = None) -> None:
        self.base_dir = Path(base_dir or Path(__file__).resolve().parent)
        self.config = ConfigService(self.base_dir)
        self.recorder = MacroRecorder()
        self.guard = WindowGuard()
        self._target = None

    def begin_recording(self, target_handle: int | None = None) -> tuple[bool, str]:
        target = self.guard.describe(target_handle) if target_handle else self.guard.foreground()
        if target is None:
            return False, "请先将游戏窗口置于前台"
        self._target = target
        self.recorder.start()
        # 注入窗口客户区原点：必须在 start() 之后，否则 start() 内部会重置为 (0,0)
        self.recorder.window_origin = (target.window_left, target.window_top)
        # 钩子线程异步安装，短暂等待并检测是否安装失败，
        # 避免 start() 立即返回 True 但钩子实际未就绪导致界面死等 F7。
        import time as _t
        for _ in range(20):  # 最多等 1 秒
            _t.sleep(0.05)
            if self.recorder.hook_failed:
                return False, self.recorder.hook_error or "录制钩子安装失败"
            if self.recorder._keyboard_hook and self.recorder._mouse_hook:
                break
        return True, "录制已开始，按 F7 停止录制"

    def stop_recording(self) -> list:
        """主动停止录制并返回已录制的动作（不依赖 F7 全局钩子）。

        供界面“停止录制”按钮调用，避免钩子失效时只能干等 F7。
        """
        return self.recorder.stop()

    def pause_recording(self) -> None:
        """暂停录制：透传至 MacroRecorder.pause()。"""
        self.recorder.pause()

    def resume_recording(self, sync_actions: list | None = None) -> None:
        """继续录制：透传至 MacroRecorder.resume()。

        若界面在暂停期间编辑了动作列表，可经 *sync_actions* 同步回录制器。
        """
        self.recorder.resume(sync_actions)

    def finish_recording(self, game_id: str, name: str) -> Macro:
        if self._target is None:
            # 兜底：即使 _target 丢失也确保卸载钩子，避免残留钩子导致
            # 下次录制加倍链引发鼠标卡死
            self.recorder.stop()
            raise RuntimeError("没有录制目标窗口")
        actions = self.recorder.stop()
        target = self._target
        # 坐标模式由录制器开关推导：不勾选绝对坐标 → 窗口相对（原点已注入时）
        coordinate_mode = "window_relative" if not self.recorder.absolute_mode else "absolute"
        macro = Macro(MacroMeta(
            id=uuid.uuid4().hex,
            name=name.strip() or "未命名宏",
            game_id=game_id,
            # 类名可能是 WPF 的 HwndWrapper[name;;GUID]（GUID 每个进程实例都变），
            # 记进宏会让它下次启动必然失配，这类易失值一律留空（空值不参与类名校验）。
            target=WindowSignature(title_pattern=re.escape(target.title), process_name=target.process_name, class_name="" if is_volatile_class_name(target.class_name) else target.class_name),
            screen_width=target.screen_width,
            screen_height=target.screen_height,
            window_width=target.width,
            window_height=target.height,
            dpi=target.dpi,
            window_left=target.window_left,
            window_top=target.window_top,
            coordinate_mode=coordinate_mode,
        ), actions)
        return macro

    def save(self, macro: Macro, schedule_enabled: bool = False) -> Path:
        path = self.base_dir / "macros" / macro.meta.game_id / f"{macro.meta.id}.macro"
        save_macro(macro, path)
        all_config = self.config.load_all()
        index = all_config["macros"].setdefault("macros", [])
        index[:] = [item for item in index if item.get("id") != macro.meta.id]
        sequence_order = max(
            (int(item.get("sequence_order", 0)) for item in index if item.get("game_id") == macro.meta.game_id),
            default=0,
        ) + 1
        index.append({"id": macro.meta.id, "game_id": macro.meta.game_id, "name": macro.meta.name, "file": str(path.relative_to(self.base_dir)).replace("\\", "/"), "enabled": True, "schedule_enabled": schedule_enabled, "sequence_order": sequence_order})
        report = self.config.save_all(all_config)
        if not report.is_healthy:
            raise RuntimeError("保存宏索引失败")
        return path

    def delete_macro(self, macro_id: str) -> bool:
        """删除宏：从配置索引移除条目并删除 .macro 文件。

        返回 True 表示成功删除；False 表示找不到该宏。文件不存在时静默跳过
        （可能已被手动删除），仍会清理配置索引。
        """
        all_config = self.config.load_all()
        index = all_config["macros"].setdefault("macros", [])
        entry = next((item for item in index if item.get("id") == macro_id), None)
        if entry is None:
            return False
        index[:] = [item for item in index if item.get("id") != macro_id]
        report = self.config.save_all(all_config)
        if not report.is_healthy:
            raise RuntimeError("删除宏索引失败")
        # 删除 .macro 文件（若存在）
        file_field = entry.get("file", "")
        if file_field:
            path = self.base_dir / file_field
            path.unlink(missing_ok=True)
        return True

    def task_request(self, game: object, macro_id: str) -> TaskRequest:
        entry = next((item for item in self.config.load_all()["macros"]["macros"] if item.get("id") == macro_id), None)
        if entry is None:
            raise KeyError("找不到宏")
        return TaskRequest(game=game, task_name=entry["name"], kind="macro", macro_path=entry["file"], task_id=macro_id)

    def scheduled_task_requests(self, games_by_id: dict[str, object]) -> list[TaskRequest]:
        """Build foreground macro tasks in the explicit per-game sequence order."""
        entries = self.config.load_all()["macros"].get("macros", [])
        enabled = [
            item for item in entries
            if item.get("enabled") and item.get("schedule_enabled") and item.get("game_id") in games_by_id
        ]
        enabled.sort(key=lambda item: (
            str(item.get("game_id", "")),
            int(item.get("sequence_order", 0)),
            str(item.get("id", "")),
        ))
        return [
            TaskRequest(
                game=games_by_id[item["game_id"]],
                task_name=item.get("name", "macro"),
                kind="macro",
                macro_path=item.get("file", ""),
                task_id=item.get("id", ""),
            )
            for item in enabled
        ]

    def move_in_sequence(self, macro_id: str, direction: int) -> bool:
        """Move one macro within its game's sequence and normalize the stored order."""
        config = self.config.load_all()
        entries = config["macros"].get("macros", [])
        selected = next((item for item in entries if item.get("id") == macro_id), None)
        if selected is None:
            return False
        group = sorted(
            (item for item in entries if item.get("game_id") == selected.get("game_id")),
            key=lambda item: (int(item.get("sequence_order", 0)), str(item.get("id", ""))),
        )
        index = next((i for i, item in enumerate(group) if item.get("id") == macro_id), -1)
        target = index + direction
        if index < 0 or target < 0 or target >= len(group):
            return False
        group[index], group[target] = group[target], group[index]
        for order, item in enumerate(group, start=1):
            item["sequence_order"] = order
        report = self.config.save_all(config)
        if not report.is_healthy:
            raise RuntimeError("Failed to save macro sequence")
        return True
