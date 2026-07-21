from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict
from pathlib import Path

from .models import Macro, MacroAction, MacroMeta, WindowSignature


class MacroFormatError(ValueError):
    pass


def macro_to_dict(macro: Macro) -> dict:
    return {"version": 2, "meta": asdict(macro.meta), "actions": [asdict(action) for action in macro.actions]}


def macro_from_dict(raw: dict) -> Macro:
    try:
        if raw.get("version") not in (1, 2):
            raise MacroFormatError("不支持的宏格式版本")
        if raw.get("version") == 1 and "meta" not in raw:
            raw = {"version": 2, "meta": {"id": "imported", "name": raw.get("name", "导入宏"), "game_id": "", "target": {"title_pattern": raw.get("target_window_title", "")}}, "actions": raw.get("actions", [])}
        meta_raw = raw["meta"]
        target = WindowSignature(**meta_raw.get("target", {}))
        meta_values = {key: value for key, value in meta_raw.items() if key != "target"}
        macro = Macro(MacroMeta(target=target, **meta_values), [MacroAction(**item) for item in raw["actions"]])
    except (KeyError, TypeError) as exc:
        raise MacroFormatError(f"宏格式无效: {exc}") from exc
    errors = macro.validate()
    if errors:
        raise MacroFormatError("；".join(errors))
    return macro


def save_macro(macro: Macro, path: Path | str) -> None:
    errors = macro.validate()
    if errors:
        raise MacroFormatError("；".join(errors))
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.stem + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(macro_to_dict(macro), handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        Path(temporary).unlink(missing_ok=True)
        raise


def load_macro(path: Path | str) -> Macro:
    try:
        return macro_from_dict(json.loads(Path(path).read_text(encoding="utf-8")))
    except json.JSONDecodeError as exc:
        raise MacroFormatError(f"宏 JSON 损坏: {exc}") from exc
