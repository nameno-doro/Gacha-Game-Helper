"""Optional Windows system-tray integration for the Fluent application."""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Callable


class TrayService:
    def __init__(self, title: str, on_show: Callable[[], None], on_quit: Callable[[], None], icon_path: Path | None = None) -> None:
        self.title = title
        self.on_show = on_show
        self.on_quit = on_quit
        self.icon_path = icon_path
        self.icon = None
        self.error = ""

    def start(self) -> bool:
        try:
            import pystray
            from PIL import Image, ImageDraw
        except ImportError as exc:
            self.error = f"托盘依赖不可用：{exc.name}"
            return False
        if self.icon_path and self.icon_path.exists():
            image = Image.open(self.icon_path).convert("RGBA")
        else:
            image = Image.new("RGB", (32, 32), (38, 145, 198))
            ImageDraw.Draw(image).text((10, 7), "G", fill="white")
        self.icon = pystray.Icon(
            "MobileGameLauncher", image, self.title,
            pystray.Menu(
                pystray.MenuItem("显示窗口", lambda *_: self.on_show()),
                pystray.MenuItem("退出", lambda *_: self.on_quit()),
            ),
        )
        threading.Thread(target=self.icon.run, daemon=True, name="system-tray").start()
        return True

    def stop(self) -> None:
        if self.icon:
            self.icon.stop()
            self.icon = None


def set_boot_start(base_dir: Path, enabled: bool) -> None:
    """Register the double-click launcher for the current Windows user."""
    import winreg

    key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
    value_name = "MobileGameLauncher"
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            launcher = base_dir / "启动总控台.bat"
            winreg.SetValueEx(key, value_name, 0, winreg.REG_SZ, f'cmd /c "{launcher}"')
        else:
            try:
                winreg.DeleteValue(key, value_name)
            except FileNotFoundError:
                pass
