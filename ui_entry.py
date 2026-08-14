"""Qt application bootstrap kept separate from legacy backend modules."""
from __future__ import annotations

import sys
import ctypes
from pathlib import Path


def run(base_dir: Path, game_factory: type) -> int:
    try:
        from PySide6.QtGui import QIcon
        from PySide6.QtWidgets import QApplication
        from qfluentwidgets import setTheme, Theme
    except ImportError as exc:
        raise RuntimeError("缺少 Fluent UI 依赖。请按 requirements.txt 安装 PySide6 和 PySide6-Fluent-Widgets。") from exc
    from app_ui.main_window import MainWindow
    resource_root = Path(getattr(sys, "_MEIPASS", base_dir))
    icon_path = resource_root / "assets" / "gacha-game-helper.ico"
    if sys.platform == "win32":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "gacha-game-helper.desktop"
            )
        except (AttributeError, OSError):
            pass
    app = QApplication(sys.argv)
    app.setWindowIcon(QIcon(str(icon_path)))
    # Closing the main window should terminate the controller unless the user
    # explicitly selects "minimize to tray" in the settings.
    app.setQuitOnLastWindowClosed(True)
    setTheme(Theme.AUTO)
    window = MainWindow(base_dir, game_factory)
    window.show()
    return app.exec()
