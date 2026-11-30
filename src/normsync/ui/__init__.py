"""IMA Sync Windows 图形界面子模块（默认采用原生 PySide6 / Qt 6 界面）。"""

from __future__ import annotations


def launch_app(*, start_minimized: bool = False) -> None:
    """延迟加载并启动原生 Qt 6 桌面主程序，避免导入 ui 子模块时急切拉起 GUI 框架。"""
    from normsync.ui.qt.window import launch_qt_app

    launch_qt_app(start_minimized=start_minimized)


__all__ = ["launch_app"]
