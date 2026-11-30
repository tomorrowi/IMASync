"""支持通过 `python -m normsync [--minimized]` 或打包后的 `IMA Sync.exe [--minimized]` 启动图形界面。"""

from __future__ import annotations

import argparse
import ctypes
import os
from pathlib import Path
import sys
import traceback
from typing import List, Optional

from normsync.config import default_log_file
from normsync.ui.qt.window import launch_qt_app as launch_app


def _ensure_project_cwd() -> None:
    """开机自启动时工作目录可能为 System32，自动切换至可执行目录或项目根目录。"""
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        try:
            os.chdir(exe_dir)
        except OSError:
            pass
        return
    project_root = Path(__file__).resolve().parents[2]
    if (project_root / "pyproject.toml").is_file() or (project_root / "src").is_dir():
        os.chdir(project_root)


def _show_fatal_error(exc: BaseException) -> None:
    tb = traceback.format_exc()
    err_log = default_log_file().parent / "startup_error.log"
    try:
        err_log.parent.mkdir(parents=True, exist_ok=True)
        err_log.write_text(tb, encoding="utf-8")
    except OSError:
        pass
    try:
        ctypes.windll.user32.MessageBoxW(
            0,
            f"IMA Sync 启动失败：\n\n{exc}\n\n详细日志已保存至：\n{err_log}",
            "IMA Sync 启动错误",
            0x10,
        )
    except Exception:
        print(tb)


def _ensure_stdio_for_windowed_exe() -> None:
    """Windows 无控制台打包模式（console=False）下 stdout/stderr 为 None，重定向至 devnull 防止写入报错。"""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def main(argv: Optional[List[str]] = None) -> int:
    _ensure_stdio_for_windowed_exe()
    _ensure_project_cwd()
    parser = argparse.ArgumentParser(prog="normsync", description="IMA Sync")
    parser.add_argument(
        "--minimized",
        action="store_true",
        help="启动后直接隐藏到 Windows 系统托盘（用于开机自启动）",
    )
    args = parser.parse_args(argv)
    try:
        launch_app(start_minimized=args.minimized)
        return 0
    except Exception as exc:
        _show_fatal_error(exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
