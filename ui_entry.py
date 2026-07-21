"""Qt application bootstrap kept separate from legacy backend modules."""
from __future__ import annotations

import sys
from pathlib import Path


def run(base_dir: Path, game_factory: type) -> int:
    try:
        from PySide6.QtWidgets import QApplication
        from qfluentwidgets import setTheme, Theme
    except ImportError as exc:
        raise RuntimeError("缺少 Fluent UI 依赖。请按 requirements.txt 安装 PySide6 和 PySide6-Fluent-Widgets。") from exc
    from app_ui.main_window import MainWindow
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    setTheme(Theme.AUTO)
    window = MainWindow(base_dir, game_factory)
    window.show()
    return app.exec()
