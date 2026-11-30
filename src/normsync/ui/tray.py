"""Windows 系统托盘（System Tray）管理模块。

使用 Pillow 动态绘制极简 NormSync 托盘图标，结合 pystray 在后台托盘驻留，
支持双击/点击恢复主窗口、立即扫描、暂停/恢复同步与安全退出。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import logging
from pathlib import Path
import sys
import threading
from typing import Any, Callable, Optional

from PIL import Image, ImageDraw

try:
    import pystray as _pystray
except ImportError:  # pragma: no cover - Qt 6 版本已内置 QSystemTrayIcon，不再强制依赖 pystray
    _pystray = None

logger = logging.getLogger("normsync.ui.tray")

_WM_LBUTTONUP = 0x0202
_WM_RBUTTONUP = 0x0205

_TrayBase: Any = _pystray.Icon if _pystray is not None else object


class _ThemedTrayIcon(_TrayBase):
    """扩展 pystray.Icon：在 Windows 上接管托盘右键事件，弹出与软件主题一致的深色/浅色菜单。"""

    def __init__(
        self,
        *args,
        on_left_click: Optional[Callable[[], None]] = None,
        on_right_click: Optional[Callable[[int, int], None]] = None,
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._custom_left_click = on_left_click
        self._custom_right_click = on_right_click

    def _on_notify(self, wparam, lparam):  # type: ignore[override]
        if lparam == _WM_LBUTTONUP and self._custom_left_click is not None:
            self._custom_left_click()
            return
        if lparam == _WM_RBUTTONUP and self._custom_right_click is not None:
            point = wintypes.POINT()
            try:
                ctypes.windll.user32.GetCursorPos(ctypes.byref(point))
                self._custom_right_click(int(point.x), int(point.y))
                return
            except Exception as exc:
                logger.debug("获取托盘菜单光标位置失败，回退原生菜单: %s", exc)
        return super()._on_notify(wparam, lparam)


def get_app_icon_path() -> Optional[Path]:
    """返回 IMA Sync 统一使用的 Windows .ico 图标路径（优先内置专属图标，自动适配 PyInstaller 打包态）。"""
    candidates = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "assets" / "app.ico")
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).resolve().parent / "assets" / "app.ico")
    candidates.append(Path(__file__).resolve().parents[3] / "assets" / "app.ico")
    try:
        import customtkinter as _ctk

        candidates.append(
            Path(_ctk.__file__).resolve().parent
            / "assets"
            / "icons"
            / "CustomTkinter_icon_Windows.ico"
        )
    except Exception:
        pass

    for path in candidates:
        try:
            if path.is_file():
                return path
        except OSError:
            continue
    return None


def create_tray_icon_image(size: int = 64) -> Image.Image:
    """加载与软件左上角完全一致的蓝色窗口图标，裁去多余透明边距后满幅渲染到系统托盘。"""
    try:
        ico_path = get_app_icon_path()
        if ico_path is not None:
            with Image.open(ico_path) as raw:
                rgba = raw.convert("RGBA")
                bbox = rgba.getbbox()
                if bbox:
                    rgba = rgba.crop(bbox)
                return rgba.resize((size, size), Image.Resampling.LANCZOS)
    except Exception as exc:
        logger.debug("加载左上角内置图标失败，回退至矢量绘制图标: %s", exc)

    # 兜底：满画幅蓝色圆角图标
    scale = 4
    hi = size * scale
    img = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle(
        [0, 0, hi - 1, hi - 1],
        radius=int(hi * 0.22),
        fill=(31, 106, 165, 255),
    )
    inset = int(hi * 0.20)
    draw.ellipse([inset, inset, hi - inset, hi - inset], outline=(255, 255, 255, 255), width=int(hi * 0.12))
    return img.resize((size, size), Image.Resampling.LANCZOS)


class SystemTrayManager:
    """线程安全的 Windows 系统托盘控制器。"""

    def __init__(
        self,
        *,
        on_show: Callable[[], None],
        on_scan_now: Callable[[], None],
        on_toggle_pause: Callable[[], None],
        on_quit: Callable[[], None],
        on_right_click: Optional[Callable[[int, int], None]] = None,
        tooltip: str = "IMA Sync — 本地目录 → IMA 单向同步",
    ) -> None:
        self._on_show = on_show
        self._on_scan_now = on_scan_now
        self._on_toggle_pause = on_toggle_pause
        self._on_quit = on_quit
        self._on_right_click = on_right_click
        self._tooltip = tooltip
        self._icon: Optional[Any] = None
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()

    def start(self) -> None:
        """在后台守护线程启动系统托盘图标。"""
        if _pystray is None:
            logger.debug("pystray 未安装，跳过旧版托盘启动。")
            return
        with self._lock:
            if self._icon is not None:
                return
            menu = _pystray.Menu(
                _pystray.MenuItem("显示主窗口", lambda _icon, _item: self._on_show(), default=True),
                _pystray.MenuItem("立即全量扫描", lambda _icon, _item: self._on_scan_now()),
                _pystray.MenuItem("启动 / 停止同步", lambda _icon, _item: self._on_toggle_pause()),
                _pystray.Menu.SEPARATOR,
                _pystray.MenuItem("退出 IMA Sync", lambda _icon, _item: self._on_quit()),
            )
            if sys.platform == "win32" and self._on_right_click is not None:
                self._icon = _ThemedTrayIcon(
                    name="IMA Sync",
                    icon=create_tray_icon_image(),
                    title=self._tooltip,
                    menu=menu,
                    on_left_click=self._on_show,
                    on_right_click=self._on_right_click,
                )
            else:
                self._icon = _pystray.Icon(
                    name="IMA Sync",
                    icon=create_tray_icon_image(),
                    title=self._tooltip,
                    menu=menu,
                )
            self._thread = threading.Thread(
                target=self._run_icon,
                name="NormSync-SystemTray",
                daemon=True,
            )
            self._thread.start()

    def _run_icon(self) -> None:
        try:
            if self._icon is not None:
                self._icon.run()
        except Exception as exc:
            logger.warning("系统托盘线程异常退出: %s", exc)

    def stop(self) -> None:
        """安全停止并移除系统托盘图标。"""
        with self._lock:
            icon = self._icon
            self._icon = None
        if icon is not None:
            try:
                icon.stop()
            except Exception as exc:
                logger.debug("停止系统托盘图标时忽略异常: %s", exc)
