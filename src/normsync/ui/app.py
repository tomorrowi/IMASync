"""IMA Sync — MuseLink 风格现代 Windows 桌面应用（多知识库总览驾驶舱）。

支持：
1. 全局多知识库总览驾驶舱 + 各知识库同步通道实时一览。
2. 多知识库并行同步管理，每个知识库可独立绑定一个或多个本地目录。
3. 本地目录单向镜像至腾讯 IMA 知识库，绝不反向修改本地文件。
4. 深色/浅色双主题热切换、Windows 系统托盘驻留与免管理员权限开机自启动。
"""

from __future__ import annotations

import ctypes
from datetime import date, datetime, timedelta, timezone
import logging
import os
from pathlib import Path
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import webbrowser

import customtkinter as ctk
from PIL import ImageTk

from normsync import __version__
from normsync.config import IMA_AGENT_INTERFACE_URL, SyncConfig, default_db_file, default_log_file
from normsync.credentials import parse_credentials_text
from normsync.db.models import FileRecord, SyncStatus
from normsync.logging_utils import setup_logging
from normsync.system.autostart import is_autostart_enabled, set_autostart_enabled
from normsync.system.shell import reveal_path_in_explorer
from normsync.system.single_instance import SingleInstanceGuard
from normsync.ui.controller import (
    ALL_KBS_SCOPE,
    AppController,
    FILE_FILTER_ACTIONABLE,
    FILE_FILTER_ALL,
    FILE_FILTER_FAILED,
    FILE_FILTER_IGNORED,
    FILE_FILTER_MANUAL_DEL,
    FILE_FILTER_PENDING,
    FILE_FILTER_REMOTE_ONLY,
    FILE_FILTER_SYNCED,
    FILE_FILTER_UNSUPPORTED,
)
from normsync.ui.dialogs import CloseConfirmDialog, FileDetailDialog, InitWizardDialog
from normsync.ui.theme import (
    ACCENT_PRESET_LIST,
    DesignTokens,
    ThemePalette,
    apply_treeview_style,
    get_heatmap_palette,
    get_palette,
    render_hero_toggle_icon,
    render_menu_icon,
    render_nav_icon,
    render_refresh_spin_frames,
    render_swatch_icon,
    render_toggle_switch_icon,
    render_toolbar_icon,
    resolve_theme_mode,
)
from normsync.ui.tray import SystemTrayManager, create_tray_icon_image, get_app_icon_path

logger = logging.getLogger("normsync.ui.app")

STATUS_LABELS: Dict[SyncStatus, str] = {
    SyncStatus.NEW_PENDING: "等待上传",
    SyncStatus.CONTENT_CHANGED: "内容已改（待覆盖更新）",
    SyncStatus.RENAMED: "已改名（待同步）",
    SyncStatus.MOVED: "已移动（待同步）",
    SyncStatus.DELETE_CANDIDATE: "待确认删除",
    SyncStatus.SYNCING: "同步中",
    SyncStatus.SYNCED: "已同步",
    SyncStatus.FAILED: "同步失败",
    SyncStatus.MANUAL_REQUIRED: "待处理",
    SyncStatus.IGNORED: "已忽略",
    SyncStatus.DELETED: "已删除",
}

NAV_TABS = ["概览", "知识库", "同步", "设置"]

SETTINGS_SUBTABS: List[Tuple[str, str]] = [
    ("general", "通用与外观"),
    ("sync", "同步与安全"),
    ("credentials", "IMA 凭证"),
    ("logs", "运行日志"),
    ("about", "关于"),
]

# Windows 鼠标滚轮单格（delta=120）滚动的逻辑像素步长，对齐系统原生 3~4 行流畅手感
SCROLL_LOGICAL_PX_PER_NOTCH = 90

FILE_FILTER_TABS: List[Tuple[str, str]] = [
    (FILE_FILTER_ALL, "全部"),
    (FILE_FILTER_SYNCED, "已同步"),
    (FILE_FILTER_PENDING, "待同步"),
    (FILE_FILTER_MANUAL_DEL, "需手动"),
    (FILE_FILTER_FAILED, "失败"),
    (FILE_FILTER_IGNORED, "已忽略"),
    (FILE_FILTER_UNSUPPORTED, "不支持"),
    (FILE_FILTER_REMOTE_ONLY, "仅云端"),
]

# 仅在数量 > 0 或当前选中时才展示的状态筛选，保留「全部 / 已同步」常驻，避免满屏「0」胶囊稀释注意力
OPTIONAL_FILE_FILTERS = {
    FILE_FILTER_PENDING,
    FILE_FILTER_MANUAL_DEL,
    FILE_FILTER_FAILED,
    FILE_FILTER_IGNORED,
    FILE_FILTER_UNSUPPORTED,
    FILE_FILTER_REMOTE_ONLY,
}

# 同步页顶部平铺展示的知识库胶囊数量上限，超出部分自动收进「更多 ▾」菜单
MAX_INLINE_KB_PILLS = 4

# 同步页与知识库详情页文件列表单次渲染上限，超出时提供分页加载，保证大目录流畅度
FILES_PAGE_SIZE = 40
# 设置页结构化日志默认每页条数
SETTINGS_LOGS_PAGE_SIZE = 12
# 页面右侧为自动隐藏滚动条预留的独立槽宽（逻辑像素），避免浮层滚动条遮挡圆角卡片边框与按钮
SCROLLBAR_GUTTER = 16

LOG_LEVEL_ALL = "all"
LOG_LEVEL_INFO = "info"
LOG_LEVEL_WARN = "warn"
LOG_LEVEL_ERROR = "error"

LOG_LEVEL_TABS: List[Tuple[str, str]] = [
    (LOG_LEVEL_ALL, "全部"),
    (LOG_LEVEL_INFO, "Info"),
    (LOG_LEVEL_WARN, "Warn"),
    (LOG_LEVEL_ERROR, "Error"),
]


def _classify_log_level(result: str) -> str:
    """将数据库同步日志的 result 字段映射为标准日志级别（info / warn / error）。"""
    upper = str(result or "").strip().upper()
    if upper in ("FAILED", "ERROR"):
        return LOG_LEVEL_ERROR
    if upper in ("SKIPPED", "MANUAL_REQUIRED", "PENDING_CONFIRM", "MANUAL"):
        return LOG_LEVEL_WARN
    return LOG_LEVEL_INFO

ACTIONABLE_FILTERS = {
    FILE_FILTER_PENDING,
    FILE_FILTER_MANUAL_DEL,
    FILE_FILTER_FAILED,
}


def _format_file_size(size_bytes: int) -> str:
    """将字节数格式化为易读的文件大小。"""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    if size_bytes < 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f} MB"
    return f"{size_bytes / (1024 * 1024 * 1024):.2f} GB"


def _format_local_time(iso_str: Optional[str], *, short: bool = False) -> str:
    """将数据库 UTC ISO 时间戳转换为本地时间（如 2026/11/27 18:39:55）。"""
    if not iso_str or iso_str in ("-", "尚未同步"):
        return iso_str or "-"
    try:
        dt = datetime.strptime(iso_str, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        local_dt = dt.astimezone()
        return local_dt.strftime("%m/%d %H:%M:%S" if short else "%Y/%m/%d %H:%M:%S")
    except ValueError:
        return iso_str


def _set_windows_app_user_model_id() -> None:
    """为进程设置独立 AppUserModelID，防止 Windows 11 任务栏将其归类并显示为 Python 图标。"""
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("IMASync.Desktop.App")
    except Exception:
        pass


def _hex_to_colorref(hex_color: str) -> int:
    """将 #RRGGBB 转换为 Windows GDI/DWM 使用的 0x00BBGGRR COLORREF。"""
    h = hex_color.lstrip("#")
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return (b << 16) | (g << 8) | r


def _apply_windows_popup_rounded(win: tk.Toplevel, border_hex: str) -> bool:
    """为无边框弹出菜单启用 Windows 11 原生 DWM 圆角、阴影与细边框。"""
    try:
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id()) or win.winfo_id()
        pref = ctypes.c_int(2)  # DWMWCP_ROUND
        hr = ctypes.windll.dwmapi.DwmSetWindowAttribute(
            hwnd, 33, ctypes.byref(pref), ctypes.sizeof(pref)
        )
        border_ref = ctypes.c_uint32(_hex_to_colorref(border_hex))
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            hwnd, 34, ctypes.byref(border_ref), ctypes.sizeof(border_ref)
        )
        return hr == 0
    except Exception:
        return False


def _apply_windows_titlebar_theme(window: tk.Tk, dark: bool) -> None:
    """设置 Windows 11 原生深色/浅色标题栏，并隐藏顶部小标题栏左侧重复的图标与标题文字（保留任务栏/Alt+Tab 名称与图标）。"""
    try:
        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id()) or window.winfo_id()
        value = ctypes.c_int(1 if dark else 0)
        for attr in (20, 19):
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, attr, ctypes.byref(value), ctypes.sizeof(value)
            )
        # WTA_NONCLIENT = 1; WTNCA_NODRAWCAPTION (0x1) | WTNCA_NODRAWICON (0x2)
        wta_flags = 0x00000001 | 0x00000002
        opts = (ctypes.c_uint32 * 2)(wta_flags, wta_flags)
        ctypes.windll.uxtheme.SetWindowThemeAttribute(
            hwnd, 1, ctypes.byref(opts), ctypes.sizeof(opts)
        )
        # SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_FRAMECHANGED
        ctypes.windll.user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0002 | 0x0001 | 0x0004 | 0x0020)
    except Exception:
        pass


def _display_width(text: str) -> int:
    """估算等宽字体下的显示宽度（中文/全角字符按 2 列计，ASCII 按 1 列计）。"""
    return sum(2 if ord(ch) > 127 else 1 for ch in text)


def _truncate_display_text(text: str, max_cols: int = 18) -> str:
    """按显示列宽安全截断超长名称，防止胶囊按钮挤占工具栏宽度。"""
    if _display_width(text) <= max_cols:
        return text
    out: List[str] = []
    cols = 0
    limit = max(4, max_cols - 2)
    for ch in text:
        w = 2 if ord(ch) > 127 else 1
        if cols + w > limit:
            break
        out.append(ch)
        cols += w
    return "".join(out) + "…"


def _format_dirs_summary(dirs: Sequence[str], max_line_cols: int = 76) -> str:
    """格式化知识库绑定目录摘要：路径较短时同行展示，超长时自动分成两行避免截断。"""
    if not dirs:
        return "未绑定目录（点击进入添加）"
    if len(dirs) == 1:
        return dirs[0]
    if len(dirs) == 2:
        single = f"{dirs[0]}   |   {dirs[1]}"
        if _display_width(single) <= max_line_cols:
            return single
        return f"{dirs[0]}\n{dirs[1]}"
    single = f"{dirs[0]}   |   {dirs[1]}   等 {len(dirs)} 个目录"
    if _display_width(single) <= max_line_cols:
        return single
    return f"{dirs[0]}\n{dirs[1]}   （共 {len(dirs)} 个目录）"


class _AutoHideScrollableFrame(ctk.CTkScrollableFrame):
    """内容未溢出时隐藏滚动条；溢出时仅在滚动或悬停滚动条时在右侧专属槽位浮层显示，停止滚动后自动隐藏。"""

    def __init__(self, master: Any, *, gutter_right: int = SCROLLBAR_GUTTER, scrollbar_width: int = 11, **kwargs: Any) -> None:
        kwargs.setdefault("corner_radius", 0)
        super().__init__(master, **kwargs)
        self._hide_after_id: Optional[str] = None
        self._scrollbar_hovered: bool = False
        self._scrollbar_visible: bool = False

        # 在画布右侧固定预留独立槽位：滚动条显示时绝不遮挡卡片边框/按钮，显隐也不会引起卡片宽度抖动
        self._scrollbar.grid_forget()
        gutter_px = max(0, int(round(self._apply_widget_scaling(gutter_right))))
        self._parent_canvas.grid_configure(padx=(0, gutter_px), pady=0)
        self._scrollbar.configure(width=scrollbar_width, command=self._on_scrollbar_move)
        self._parent_canvas.configure(yscrollcommand=self._on_canvas_yscroll)

        self._scrollbar.bind("<Enter>", self._on_scrollbar_enter)
        self._scrollbar.bind("<Leave>", self._on_scrollbar_leave)
        self.bind("<Configure>", self._on_content_configure, add=True)
        self._parent_canvas.bind("<Configure>", self._on_canvas_configure, add=True)

    def _is_overflowing(self) -> bool:
        try:
            canvas_h = self._parent_canvas.winfo_height()
            if canvas_h <= 1:
                return False
            bbox = self._parent_canvas.bbox("all")
            if not bbox:
                return False
            return (bbox[3] - bbox[1]) > canvas_h + 2
        except Exception:
            return False

    def _cancel_hide_timer(self) -> None:
        if self._hide_after_id is not None:
            try:
                self.after_cancel(self._hide_after_id)
            except Exception:
                pass
            self._hide_after_id = None

    def _hide_scrollbar_now(self) -> None:
        self._cancel_hide_timer()
        if self._scrollbar_visible:
            try:
                self._scrollbar.place_forget()
            except Exception:
                pass
            self._scrollbar_visible = False

    def _hide_scrollbar_if_idle(self) -> None:
        self._hide_after_id = None
        if not self._scrollbar_hovered or not self._is_overflowing():
            self._hide_scrollbar_now()

    def _show_scrollbar_temporarily(self) -> None:
        if not self._is_overflowing():
            self._hide_scrollbar_now()
            return
        if not self._scrollbar_visible:
            try:
                self._scrollbar.place(relx=1.0, rely=0.0, relheight=1.0, anchor="ne")
                self._scrollbar.lift()
                self._scrollbar_visible = True
            except Exception:
                return
        self._cancel_hide_timer()
        if not self._scrollbar_hovered:
            self._hide_after_id = self.after(900, self._hide_scrollbar_if_idle)

    def refresh_scrollbar_state(self) -> None:
        try:
            self._parent_canvas.configure(scrollregion=self._parent_canvas.bbox("all"))
        except Exception:
            return
        if not self._is_overflowing():
            self._hide_scrollbar_now()
            try:
                self._parent_canvas.yview_moveto(0.0)
            except Exception:
                pass

    def _on_content_configure(self, _event: tk.Event) -> None:
        if not self._is_overflowing():
            self._hide_scrollbar_now()
            try:
                self._parent_canvas.yview_moveto(0.0)
            except Exception:
                pass

    def _on_canvas_configure(self, _event: tk.Event) -> None:
        if not self._is_overflowing():
            self._hide_scrollbar_now()
            try:
                self._parent_canvas.yview_moveto(0.0)
            except Exception:
                pass

    def _on_canvas_yscroll(self, first: str, last: str) -> None:
        self._scrollbar.set(first, last)
        try:
            if float(first) <= 0.001 and float(last) >= 0.999:
                self._hide_scrollbar_now()
        except Exception:
            pass

    def _on_scrollbar_move(self, *args: Any) -> None:
        self._parent_canvas.yview(*args)
        self._show_scrollbar_temporarily()

    def _on_scrollbar_enter(self, _event: tk.Event) -> None:
        self._scrollbar_hovered = True
        self._cancel_hide_timer()

    def _on_scrollbar_leave(self, _event: tk.Event) -> None:
        self._scrollbar_hovered = False
        if self._scrollbar_visible:
            self._cancel_hide_timer()
            self._hide_after_id = self.after(900, self._hide_scrollbar_if_idle)

    def _mouse_wheel_all(self, event: tk.Event) -> None:
        if not self._check_if_valid_scroll(event.widget):
            return
        if not self._is_overflowing():
            self._hide_scrollbar_now()
            return
        if sys.platform.startswith("win"):
            scale = max(1.0, float(self._get_widget_scaling()))
            raw_px = -float(event.delta) * (SCROLL_LOGICAL_PX_PER_NOTCH / 120.0) * scale
            if raw_px > 0:
                units = max(1, int(round(raw_px)))
            elif raw_px < 0:
                units = min(-1, int(round(raw_px)))
            else:
                return
            if self._shift_pressed:
                if self._parent_canvas.xview() != (0.0, 1.0):
                    self._parent_canvas.xview("scroll", units, "units")
            else:
                if self._parent_canvas.yview() != (0.0, 1.0):
                    self._parent_canvas.yview("scroll", units, "units")
        else:
            super()._mouse_wheel_all(event)
        self._show_scrollbar_temporarily()

    def destroy(self) -> None:
        self._cancel_hide_timer()
        super().destroy()


class _SegmentedPillControl(ctk.CTkFrame):
    """凹槽 + 柔色强调胶囊分段选择器（对齐侧边栏与详情子导航，替代原生 CTkSegmentedButton）。"""

    def __init__(
        self,
        master: tk.Misc,
        *,
        values: Sequence[str],
        initial: str,
        palette: ThemePalette,
        command: Callable[[str], None],
    ) -> None:
        super().__init__(
            master,
            fg_color=palette.input_bg,
            border_width=1,
            border_color=palette.input_border,
            corner_radius=10,
        )
        self._palette = palette
        self._command = command
        self._values = list(values)
        self._current = initial if initial in self._values else (self._values[0] if self._values else "")
        self._buttons: Dict[str, ctk.CTkButton] = {}

        for idx, val in enumerate(self._values):
            btn = ctk.CTkButton(
                self,
                text=f"  {val}  ",
                width=24,
                height=26,
                corner_radius=7,
                fg_color="transparent",
                hover_color=palette.nav_hover,
                text_color=palette.text_muted,
                border_width=0,
                font=DesignTokens.FONT_BODY,
                cursor="hand2",
                command=lambda v=val: self._on_click(v),
            )
            pad_l = 3 if idx == 0 else 2
            pad_r = 3 if idx == len(self._values) - 1 else 0
            btn.pack(side=tk.LEFT, padx=(pad_l, pad_r), pady=3)
            self._buttons[val] = btn

        self._apply_styles()

    def _apply_styles(self) -> None:
        p = self._palette
        t = DesignTokens
        for val, btn in self._buttons.items():
            is_sel = val == self._current
            btn.configure(
                fg_color=p.accent_soft_bg if is_sel else "transparent",
                hover_color=p.accent_soft_bg if is_sel else p.nav_hover,
                text_color=p.accent_soft_fg if is_sel else p.text_muted,
                border_width=1 if is_sel else 0,
                border_color=p.accent_soft_border if is_sel else p.input_bg,
                font=t.FONT_BODY_BOLD if is_sel else t.FONT_BODY,
            )

    def _on_click(self, value: str) -> None:
        if value == self._current:
            return
        self._current = value
        self._apply_styles()
        self._command(value)

    def set(self, value: str) -> None:
        if value in self._buttons:
            self._current = value
            self._apply_styles()

    def get(self) -> str:
        return self._current


class _SyncActivityHeatmapCard(ctk.CTkFrame):
    """Matrix / GitHub 风格 53 周同步活动热力图卡片（色阶随主题强调色自动联动，悬停实时读数）。"""

    WEEKS = 53
    DAYS = 7

    def __init__(
        self,
        master: tk.Misc,
        *,
        daily_counts: Dict[str, int],
        palette: ThemePalette,
        dpi_scale: float = 1.0,
    ) -> None:
        super().__init__(
            master,
            fg_color=palette.card_bg,
            corner_radius=DesignTokens.R_CARD,
            border_width=1,
            border_color=palette.card_border,
        )
        self._palette = palette
        self._dpi_scale = max(1.0, float(dpi_scale))
        self._ramp = get_heatmap_palette(palette)
        self._today = date.today()

        # 构建覆盖过去 53 周（以周一为第 0 行、周日为第 6 行）的日历网格
        this_monday = self._today - timedelta(days=self._today.weekday())
        start_monday = this_monday - timedelta(weeks=self.WEEKS - 1)
        self._grid_dates: List[List[Optional[date]]] = []
        self._grid_counts: List[List[int]] = []
        total_synced = 0
        active_days = 0
        max_day_cnt = 0

        for w in range(self.WEEKS):
            col_dates: List[Optional[date]] = []
            col_counts: List[int] = []
            for d in range(self.DAYS):
                cur = start_monday + timedelta(days=w * 7 + d)
                if cur > self._today:
                    col_dates.append(None)
                    col_counts.append(0)
                else:
                    cnt = max(0, int(daily_counts.get(cur.strftime("%Y-%m-%d"), 0)))
                    col_dates.append(cur)
                    col_counts.append(cnt)
                    if cnt > 0:
                        total_synced += cnt
                        active_days += 1
                        if cnt > max_day_cnt:
                            max_day_cnt = cnt
            self._grid_dates.append(col_dates)
            self._grid_counts.append(col_counts)

        self._max_day_cnt = max_day_cnt
        self._hover_cell: Optional[Tuple[int, int]] = None
        self._hover_outline_id: Optional[int] = None
        self._layout_metrics: Tuple[float, float, float, float] = (0.0, 0.0, 12.0, 3.0)
        self._last_canvas_w: int = 0

        p = palette
        t = DesignTokens

        # 顶栏：左「同步活动」+ 年度汇总，右实时悬停日期/数量读数
        hdr = ctk.CTkFrame(self, fg_color="transparent")
        hdr.pack(fill=tk.X, padx=18, pady=(14, 6))

        ctk.CTkLabel(
            hdr,
            text="活动",
            font=t.FONT_CARD_TITLE,
            text_color=p.text_primary,
        ).pack(side=tk.LEFT)

        summary_txt = (
            f"近一年同步 {total_synced} 个文件 · 活跃 {active_days} 天"
            if total_synced > 0
            else "近一年暂无同步记录"
        )
        ctk.CTkLabel(
            hdr,
            text=f"  ·  {summary_txt}",
            font=t.FONT_CAPTION,
            text_color=p.text_muted,
        ).pack(side=tk.LEFT, pady=(1, 0))

        self._hover_lbl = ctk.CTkLabel(
            hdr,
            text="",
            font=t.FONT_CAPTION,
            text_color=p.text_secondary,
        )
        self._hover_lbl.pack(side=tk.RIGHT)

        # 中部：响应式 53×7 圆角矩阵画布
        init_h = round(142 * self._dpi_scale)
        self._canvas = tk.Canvas(
            self,
            height=init_h,
            bg=p.card_bg,
            highlightthickness=0,
            bd=0,
        )
        self._canvas.pack(fill=tk.X, padx=18, pady=(2, 4))
        self._canvas.bind("<Configure>", self._on_canvas_resize)
        self._canvas.bind("<Motion>", self._on_mouse_move)
        self._canvas.bind("<Leave>", self._on_mouse_leave)

        # 底栏右对齐图例：少 ■■■■■ 多
        legend = ctk.CTkFrame(self, fg_color="transparent")
        legend.pack(fill=tk.X, padx=18, pady=(0, 12))
        leg_right = ctk.CTkFrame(legend, fg_color="transparent")
        leg_right.pack(side=tk.RIGHT)

        ctk.CTkLabel(
            leg_right,
            text="少",
            font=t.FONT_CAPTION,
            text_color=p.text_muted,
        ).pack(side=tk.LEFT, padx=(0, 6))

        for color_hex in self._ramp:
            ctk.CTkFrame(
                leg_right,
                width=11,
                height=11,
                corner_radius=3,
                fg_color=color_hex,
                border_width=0,
            ).pack(side=tk.LEFT, padx=2)

        ctk.CTkLabel(
            leg_right,
            text="多",
            font=t.FONT_CAPTION,
            text_color=p.text_muted,
        ).pack(side=tk.LEFT, padx=(6, 0))

    def _level_for_count(self, count: int) -> int:
        if count <= 0:
            return 0
        if self._max_day_cnt <= 4:
            return min(4, count)
        ratio = count / float(self._max_day_cnt)
        if ratio <= 0.25:
            return 1
        if ratio <= 0.50:
            return 2
        if ratio <= 0.78:
            return 3
        return 4

    def _draw_rounded_cell(
        self,
        x0: float,
        y0: float,
        x1: float,
        y1: float,
        r: float,
        *,
        fill: str,
        outline: str = "",
        width: float = 0.0,
    ) -> int:
        r = max(1.0, min(r, (x1 - x0) / 2.2, (y1 - y0) / 2.2))
        pts = [
            x0 + r, y0,
            x1 - r, y0,
            x1, y0,
            x1, y0 + r,
            x1, y1 - r,
            x1, y1,
            x1 - r, y1,
            x0 + r, y1,
            x0, y1,
            x0, y1 - r,
            x0, y0 + r,
            x0, y0,
        ]
        return self._canvas.create_polygon(pts, smooth=True, fill=fill, outline=outline, width=width)

    def _on_canvas_resize(self, event: tk.Event) -> None:
        w = int(event.width)
        if w < 120 or abs(w - self._last_canvas_w) < 3:
            return
        self._last_canvas_w = w
        self._redraw(w)

    def _redraw(self, canvas_w: int) -> None:
        self._canvas.delete("all")
        self._hover_outline_id = None
        self._hover_cell = None

        s = self._dpi_scale
        left_pad = round(36 * s)
        top_pad = round(24 * s)
        right_pad = round(2 * s)
        bottom_pad = round(6 * s)

        avail_w = max(180, canvas_w - left_pad - right_pad)
        # 53 列格子 + 52 个间隙，按可用宽度自适应方格尺寸，保证满宽铺展、无裁切
        gap = max(2.0, round(3.0 * s))
        cell = (avail_w - gap * (self.WEEKS - 1)) / float(self.WEEKS)
        if cell < 5.0:
            gap = 1.5
            cell = max(3.5, (avail_w - gap * (self.WEEKS - 1)) / float(self.WEEKS))
        elif cell > 16.0 * s:
            cell = 16.0 * s

        step = cell + gap
        grid_w = self.WEEKS * cell + (self.WEEKS - 1) * gap
        origin_x = left_pad + max(0.0, (avail_w - grid_w) / 2.0)
        origin_y = float(top_pad)
        self._layout_metrics = (origin_x, origin_y, cell, gap)

        req_h = int(round(origin_y + self.DAYS * cell + (self.DAYS - 1) * gap + bottom_pad))
        if abs(self._canvas.winfo_reqheight() - req_h) > 2:
            self._canvas.configure(height=req_h)

        font_px = -max(10, round(10.5 * s))
        label_font = ("Microsoft YaHei UI", font_px)
        p = self._palette

        # 左侧周几标签（周一 / 周三 / 周五）
        for row_idx, day_txt in ((0, "周一"), (2, "周三"), (4, "周五")):
            cy = origin_y + row_idx * step + cell / 2.0
            self._canvas.create_text(
                origin_x - round(8 * s),
                cy,
                text=day_txt,
                fill=p.text_muted,
                font=label_font,
                anchor=tk.E,
            )

        # 顶部月份标签（仅在每月首次出现的周列上方标注，避免相邻月份重叠）
        last_month: Optional[int] = None
        last_label_x = -999.0
        min_month_spacing = round(28 * s)
        for col in range(self.WEEKS):
            col_first = next((d for d in self._grid_dates[col] if d is not None), None)
            if col_first is None:
                continue
            m = col_first.month
            if m != last_month:
                lx = origin_x + col * step
                if lx - last_label_x >= min_month_spacing:
                    self._canvas.create_text(
                        lx,
                        origin_y - round(11 * s),
                        text=f"{m}月",
                        fill=p.text_muted,
                        font=label_font,
                        anchor=tk.W,
                    )
                    last_label_x = lx
                last_month = m

        # 53 × 7 圆角热力方格
        rad = max(1.8, cell * 0.24)
        for col in range(self.WEEKS):
            x0 = origin_x + col * step
            x1 = x0 + cell
            for row in range(self.DAYS):
                d_val = self._grid_dates[col][row]
                if d_val is None:
                    continue
                y0 = origin_y + row * step
                y1 = y0 + cell
                lvl = self._level_for_count(self._grid_counts[col][row])
                self._draw_rounded_cell(x0, y0, x1, y1, rad, fill=self._ramp[lvl])

    def _on_mouse_move(self, event: tk.Event) -> None:
        origin_x, origin_y, cell, gap = self._layout_metrics
        step = cell + gap
        dx = event.x - origin_x
        dy = event.y - origin_y
        if dx < 0 or dy < 0:
            self._clear_hover()
            return
        col = int(dx // step)
        row = int(dy // step)
        if not (0 <= col < self.WEEKS and 0 <= row < self.DAYS):
            self._clear_hover()
            return
        if (dx - col * step) > cell or (dy - row * step) > cell:
            self._clear_hover()
            return
        d_val = self._grid_dates[col][row]
        if d_val is None:
            self._clear_hover()
            return
        if self._hover_cell == (col, row):
            return
        self._hover_cell = (col, row)
        if self._hover_outline_id is not None:
            self._canvas.delete(self._hover_outline_id)
        x0 = origin_x + col * step
        y0 = origin_y + row * step
        rad = max(1.8, cell * 0.24)
        self._hover_outline_id = self._draw_rounded_cell(
            x0 - 0.5,
            y0 - 0.5,
            x0 + cell + 0.5,
            y0 + cell + 0.5,
            rad,
            fill="",
            outline=self._palette.text_primary,
            width=1.4,
        )
        cnt = self._grid_counts[col][row]
        date_str = d_val.strftime("%Y/%m/%d")
        self._hover_lbl.configure(
            text=f"{date_str}  ·  同步 {cnt} 个文件" if cnt > 0 else f"{date_str}  ·  无同步活动"
        )

    def _clear_hover(self) -> None:
        if self._hover_outline_id is not None:
            self._canvas.delete(self._hover_outline_id)
            self._hover_outline_id = None
        if self._hover_cell is not None:
            self._hover_cell = None
            self._hover_lbl.configure(text="")

    def _on_mouse_leave(self, _event: tk.Event) -> None:
        self._clear_hover()


class NormSyncApp:
    """IMA Sync 主窗口（MuseLink 极简圆角卡片 + 多知识库全局总览驾驶舱）。"""

    def __init__(
        self,
        controller: Optional[AppController] = None,
        *,
        start_minimized: bool = False,
        enable_tray: bool = True,
        instance_guard: Optional[SingleInstanceGuard] = None,
    ) -> None:
        self._controller = controller or AppController()
        self._start_minimized = start_minimized
        self._enable_tray = enable_tray
        self._instance_guard = instance_guard
        self._busy = False
        self._quitting = False
        self._active_tab = "概览"
        # 文件/日志页的知识库筛选范围（概览页始终展示全局多库态势）
        self._filter_kb_id: str = ALL_KBS_SCOPE
        self._file_status_filter: str = FILE_FILTER_ALL
        self._detail_kb_id: str = ""
        self._kb_detail_return_tab: str = "概览"
        self._files_return_tab: str = "概览"
        self._kb_sort_mode: str = "default"
        self._filter_label_to_id: Dict[str, str] = {}
        self._overview_channels_fp: Any = None
        self._kbs_page_fp: Any = None
        self._kb_detail_fp: Any = None
        self._files_kb_pills_fp: Any = None
        self._files_list_fp: Any = None
        self._visible_filter_order: Tuple[str, ...] = ()
        self._selected_file_uids: set[str] = set()
        self._files_visible_uids: List[str] = []
        self._files_visible_limit: int = FILES_PAGE_SIZE
        self._files_row_widgets: Dict[str, ctk.CTkFrame] = {}
        self._kb_detail_subtab: str = "overview"
        self._kb_detail_file_filter: str = FILE_FILTER_ALL
        self._kb_detail_files_limit: int = FILES_PAGE_SIZE
        self._kb_detail_selected_uids: set[str] = set()
        self._kb_detail_visible_uids: List[str] = []
        self._kb_detail_row_widgets: Dict[str, ctk.CTkFrame] = {}
        self._kb_detail_filter_btns: Dict[str, ctk.CTkButton] = {}
        self._kb_detail_visible_filter_order: Tuple[str, ...] = ()
        self._kb_detail_files_fp: Any = None
        self._kb_detail_log_level: str = LOG_LEVEL_ALL
        self._kb_detail_logs_fp: Any = None
        self._settings_subtab: str = "general"
        self._settings_log_kb_id: str = ALL_KBS_SCOPE
        self._settings_log_level: str = LOG_LEVEL_ALL
        self._settings_logs_limit: int = SETTINGS_LOGS_PAGE_SIZE
        self._settings_logs_fp: Any = None
        self._user_sidebar_collapsed: bool = bool(self._controller.config.sidebar_collapsed)
        self._compact_window_mode: bool = False
        self._sidebar_manual_override_wide: bool = False
        self._effective_sidebar_collapsed: bool = self._user_sidebar_collapsed
        self._resize_debounce_id: Optional[str] = None
        self._overview_bento_compact: Optional[bool] = None

        theme_mode = self._controller.config.theme_mode or "system"
        effective_mode = resolve_theme_mode(theme_mode)
        ctk.set_appearance_mode("Light" if effective_mode == "light" else "Dark")
        self._palette: ThemePalette = get_palette(
            effective_mode,
            accent=self._controller.config.accent_color,
            pure_black=self._controller.config.pure_black,
        )

        # 必须在创建主窗口前注册独立 AppUserModelID，确保任务栏显示 IMA Sync 自身图标而非 Python 图标
        _set_windows_app_user_model_id()

        self._root = ctk.CTk()
        # 先隐藏窗口，待首屏（侧栏 + 当前激活页）完成构建后再一次性呈现，避免出现空白/卡顿窗口
        self._root.withdraw()
        self._root.title("IMA Sync")
        self._root.geometry("1080x780")
        self._root.minsize(720, 600)
        self._root.configure(fg_color=self._palette.bg)
        self._root.protocol("WM_DELETE_WINDOW", self._on_window_close_clicked)
        self._root.bind("<Unmap>", self._on_window_unmap)
        self._root.bind("<Configure>", self._on_root_configure, add=True)
        self._apply_app_icons()

        self._ttk_style = ttk.Style(self._root)
        apply_treeview_style(self._ttk_style, self._palette, dpi_scale=self._get_dpi_scale())

        # 全局概览状态变量
        self._status_bar_var = tk.StringVar(value="就绪")
        self._hero_status_var = tk.StringVar(value="● 未监控")
        self._hero_headline_var = tk.StringVar(value="尚未添加知识库")
        self._hero_last_sync_var = tk.StringVar(value="尚未同步")
        self._hero_mode_var = tk.StringVar(value="本地 → IMA")
        self._alert_var = tk.StringVar(value="")
        self._kbs_count_var = tk.StringVar(value="")
        self._filter_var = tk.StringVar(value="全部知识库")

        self._metric_vars: Dict[str, tk.StringVar] = {
            "synced": tk.StringVar(value="0"),
            "pending": tk.StringVar(value="0"),
            "manual_del": tk.StringVar(value="0"),
            "failed": tk.StringVar(value="0"),
        }

        self._shell: Optional[ctk.CTkFrame] = None
        self._sidebar_frame: Optional[ctk.CTkFrame] = None
        self._sidebar_brand_row: Optional[ctk.CTkFrame] = None
        self._sidebar_brand_icon_lbl: Optional[ctk.CTkLabel] = None
        self._sidebar_brand_text_lbl: Optional[ctk.CTkLabel] = None
        self._sidebar_toggle_btn: Optional[ctk.CTkButton] = None
        self._sidebar_toggle_icons: Dict[str, ctk.CTkImage] = {}
        self._sidebar_tooltip_win: Optional[tk.Toplevel] = None
        self._tab_frames: Dict[str, ctk.CTkFrame] = {}
        self._tab_builders: Dict[str, Callable[[tk.Misc], ctk.CTkFrame]] = {}
        self._nav_buttons: Dict[str, ctk.CTkButton] = {}
        self._overview_kpi_tiles: List[ctk.CTkFrame] = []
        self._hero_card: Optional[ctk.CTkFrame] = None
        self._hero_status_badge: Optional[ctk.CTkFrame] = None
        self._hero_status_lbl: Optional[ctk.CTkLabel] = None
        self._primary_btn: Optional[ctk.CTkLabel] = None
        self._overview_hero_visual_fp: Any = None
        self._settings_subtab_host: Optional[ctk.CTkFrame] = None
        self._nav_icons: Dict[str, Tuple[ctk.CTkImage, ctk.CTkImage]] = {}
        self._toolbar_icons: Dict[str, ctk.CTkImage] = {}
        self._refresh_spin_frames_18: List[ctk.CTkImage] = []
        self._refresh_spin_frames_15: List[ctk.CTkImage] = []
        self._spin_frame_idx: int = 0
        self._spin_after_id: Optional[str] = None
        self._status_color_after_id: Optional[str] = None
        self._swatch_icons: Dict[str, ctk.CTkImage] = {}
        self._hero_refresh_icon: Optional[ctk.CTkImage] = None
        self._hero_refresh_icon_hover: Optional[ctk.CTkImage] = None
        self._kb_refresh_btn: Optional[ctk.CTkButton] = None
        self._kb_detail_refresh_btn: Optional[ctk.CTkButton] = None
        self._kb_detail_more_btn: Optional[ctk.CTkButton] = None
        self._files_refresh_btn: Optional[ctk.CTkButton] = None
        self._status_bar_lbl: Optional[ctk.CTkLabel] = None
        self._tab_container: Optional[ctk.CTkFrame] = None
        self._kb_sort_btn: Optional[ctk.CTkButton] = None
        self._brand_icon_img: Optional[ctk.CTkImage] = None
        self._alert_banner: Optional[ctk.CTkFrame] = None
        self._overview_bento: Optional[ctk.CTkFrame] = None
        self._metric_value_labels: Dict[str, ctk.CTkLabel] = {}
        self._metric_dot_labels: Dict[str, ctk.CTkLabel] = {}
        self._status_filter_btns: Dict[str, ctk.CTkButton] = {}
        self._overview_channels_host: Optional[_AutoHideScrollableFrame] = None
        self._kb_manage_host: Optional[_AutoHideScrollableFrame] = None
        self._kb_detail_host: Optional[ctk.CTkFrame] = None
        self._kb_detail_subtab_btns: Dict[str, ctk.CTkButton] = {}
        self._kb_detail_subtab_frames: Dict[str, ctk.CTkFrame] = {}
        self._kb_detail_overview_scroll: Optional[_AutoHideScrollableFrame] = None
        self._kb_detail_files_wrap: Optional[ctk.CTkFrame] = None
        self._kb_detail_files_list_host: Optional[_AutoHideScrollableFrame] = None
        self._kb_detail_bulk_bar: Optional[ctk.CTkFrame] = None
        self._kb_detail_logs_host: Optional[_AutoHideScrollableFrame] = None
        self._kb_detail_log_level_btns: Dict[str, ctk.CTkButton] = {}
        self._settings_scroll: Optional[_AutoHideScrollableFrame] = None
        self._settings_subtab_btns: Dict[str, ctk.CTkButton] = {}
        self._settings_subtab_frames: Dict[str, ctk.CTkFrame] = {}
        self._settings_subtab_scrolls: Dict[str, _AutoHideScrollableFrame] = {}
        self._settings_log_kb_btn: Optional[ctk.CTkButton] = None
        self._settings_log_level_btns: Dict[str, ctk.CTkButton] = {}
        self._settings_logs_host: Optional[ctk.CTkFrame] = None
        self._cred_status_badge: Optional[ctk.CTkFrame] = None
        self._cred_status_lbl: Optional[ctk.CTkLabel] = None
        self._cred_summary_lbl: Optional[ctk.CTkLabel] = None
        self._cred_verify_lbl: Optional[ctk.CTkLabel] = None
        self._cred_local_hint_lbl: Optional[ctk.CTkLabel] = None
        self._cred_local_import_btn: Optional[ctk.CTkButton] = None
        self._cred_cid_entry: Optional[ctk.CTkEntry] = None
        self._cred_key_entry: Optional[ctk.CTkEntry] = None
        self._cred_cid_eye_btn: Optional[ctk.CTkButton] = None
        self._cred_key_eye_btn: Optional[ctk.CTkButton] = None
        self._cred_cid_visible: bool = False
        self._cred_key_visible: bool = False
        self._hero_icons: Dict[str, Tuple[ctk.CTkImage, ctk.CTkImage]] = {}
        self._toggle_switch_icons: Dict[bool, Tuple[ctk.CTkImage, ctk.CTkImage]] = {}
        self._hero_state_key: str = "idle"
        self._hero_btn_hovered: bool = False
        self._hero_sync_now_btn: Optional[ctk.CTkFrame] = None
        self._hero_sync_now_icon_lbl: Optional[ctk.CTkLabel] = None
        self._filter_menus: List[ctk.CTkOptionMenu] = []
        self._tray: Optional[SystemTrayManager] = None
        self._popup_menu_win: Optional[tk.Toplevel] = None
        self._popup_menu_icons: Dict[Tuple[str, str], ctk.CTkImage] = {}
        self._close_dialog: Optional[CloseConfirmDialog] = None
        self._file_detail_dialog: Optional[FileDetailDialog] = None
        self._close_action_seg: Optional[_SegmentedPillControl] = None
        self._files_kb_pills_host: Optional[ctk.CTkFrame] = None
        self._files_list_wrap: Optional[ctk.CTkFrame] = None
        self._files_list_host: Optional[_AutoHideScrollableFrame] = None
        self._files_bulk_bar: Optional[ctk.CTkFrame] = None

        self._build_shell()

        if self._start_minimized and self._enable_tray:
            # 启动即最小化到托盘时保持隐藏，避免主窗口闪烁
            pass
        else:
            _apply_windows_titlebar_theme(self._root, dark=(self._palette.mode == "dark"))
            self._root.deiconify()

        # 首屏呈现后在后台线程异步预热各目录的不支持/压缩包统计，避免启动时同步扫盘卡顿
        self._root.after(150, self._warmup_skipped_counts_async)

        if self._enable_tray:
            self._tray = SystemTrayManager(
                on_show=lambda: self._root.after(0, self._restore_from_tray),
                on_scan_now=lambda: self._root.after(0, self._on_sync_now_all),
                on_toggle_pause=lambda: self._root.after(0, self._on_primary_toggle),
                on_quit=lambda: self._root.after(0, self._quit_app),
                on_right_click=lambda x, y: self._root.after(0, lambda px=x, py=y: self._show_tray_menu(px, py)),
            )
            self._tray.start()

        if self._instance_guard is not None:
            self._instance_guard.start_activation_listener(
                lambda: self._root.after(0, self._restore_from_tray)
            )

        # 启动后自动同步（如配置开启且至少有一个已初始化知识库）
        if (
            self._controller.config.auto_start_sync_on_launch
            and self._controller.get_dashboard_snapshot(ALL_KBS_SCOPE).is_initialized
        ):
            self._root.after(800, self._on_start_all)

        self._schedule_auto_refresh()

    def _apply_app_icons(self) -> None:
        """统一设置主窗口标题栏、Windows 任务栏、Alt+Tab 与子弹窗的 IMA Sync 图标。"""
        try:
            ico_path = get_app_icon_path()
            if ico_path is not None:
                self._root.iconbitmap(default=str(ico_path))
            self._window_icon_photos = [
                ImageTk.PhotoImage(create_tray_icon_image(64)),
                ImageTk.PhotoImage(create_tray_icon_image(32)),
                ImageTk.PhotoImage(create_tray_icon_image(16)),
            ]
            self._root.wm_iconphoto(True, *self._window_icon_photos)
        except Exception as exc:
            logger.debug("设置窗口与任务栏图标时忽略异常: %s", exc)

    # ------------------------------------------------------------------
    # 整体布局与主题热重建
    # ------------------------------------------------------------------
    def _build_shell(self) -> None:
        self._cancel_sync_anim_timers()
        if self._shell is not None:
            self._shell.destroy()
        self._filter_menus = []
        self._nav_buttons = {}
        self._kb_refresh_btn = None
        self._kb_detail_refresh_btn = None
        self._kb_detail_more_btn = None
        self._files_refresh_btn = None
        self._status_bar_lbl = None
        self._tab_container = None
        self._metric_value_labels = {}
        self._metric_dot_labels = {}
        self._status_filter_btns = {}
        self._overview_channels_fp = None
        self._kbs_page_fp = None
        self._kb_detail_fp = None
        self._files_kb_pills_fp = None
        self._files_list_fp = None
        self._visible_filter_order = ()
        self._files_row_widgets = {}
        self._files_kb_pills_host = None
        self._files_list_wrap = None
        self._files_list_host = None
        self._files_bulk_bar = None
        self._kb_detail_subtab_btns = {}
        self._kb_detail_subtab_frames = {}
        self._kb_detail_overview_scroll = None
        self._kb_detail_files_wrap = None
        self._kb_detail_files_list_host = None
        self._kb_detail_bulk_bar = None
        self._kb_detail_logs_host = None
        self._kb_detail_log_level_btns = {}
        self._kb_detail_logs_fp = None
        self._settings_scroll = None
        self._settings_subtab_host = None
        self._settings_subtab_btns = {}
        self._settings_subtab_frames = {}
        self._settings_subtab_scrolls = {}
        self._close_action_seg = None
        self._theme_seg = None
        self._hero_card = None
        self._hero_status_badge = None
        self._hero_status_lbl = None
        self._primary_btn = None
        self._overview_channels_host = None
        self._overview_bento = None
        self._alert_banner = None
        self._overview_hero_visual_fp = None
        self._kb_manage_host = None
        self._kb_detail_host = None
        self._settings_log_kb_btn = None
        self._settings_log_level_btns = {}
        self._settings_logs_host = None
        self._settings_logs_fp = None
        self._cred_status_badge = None
        self._cred_status_lbl = None
        self._cred_summary_lbl = None
        self._cred_verify_lbl = None
        self._cred_local_hint_lbl = None
        self._cred_local_import_btn = None
        self._cred_cid_entry = None
        self._cred_key_entry = None
        self._cred_cid_eye_btn = None
        self._cred_key_eye_btn = None
        self._cred_cid_visible = False
        self._cred_key_visible = False
        self._kb_detail_filter_btns = {}
        self._kb_detail_visible_filter_order = ()
        self._kb_detail_row_widgets = {}
        self._kb_detail_files_fp = None
        self._hero_btn_hovered = False
        self._hero_sync_now_btn = None
        self._hero_sync_now_icon_lbl = None
        self._hero_icons = self._build_hero_icons()
        self._toggle_switch_icons = self._build_toggle_switch_icons()
        self._nav_icons = self._build_nav_icons()
        self._toolbar_icons = self._build_toolbar_icons()
        # 主题强调色色块与旋转动画帧改为按需生成，降低首屏初始化耗时
        self._swatch_icons = {}
        self._popup_menu_icons = {}
        self._refresh_spin_frames_18 = []
        self._refresh_spin_frames_15 = []
        hero_ref_pil = render_toolbar_icon(kind="refresh", color_hex=self._palette.text_muted, size_px=32)
        hero_ref_hov_pil = render_toolbar_icon(kind="refresh", color_hex=self._palette.text_primary, size_px=32)
        self._hero_refresh_icon = ctk.CTkImage(light_image=hero_ref_pil, dark_image=hero_ref_pil, size=(15, 15))
        self._hero_refresh_icon_hover = ctk.CTkImage(
            light_image=hero_ref_hov_pil, dark_image=hero_ref_hov_pil, size=(15, 15)
        )
        brand_pil = create_tray_icon_image(64)
        self._brand_icon_img = ctk.CTkImage(light_image=brand_pil, dark_image=brand_pil, size=(22, 22))
        col_pil = render_menu_icon(kind="sidebar_collapse", color_hex=self._palette.text_muted, size_px=36)
        exp_pil = render_menu_icon(kind="sidebar_expand", color_hex=self._palette.text_muted, size_px=36)
        self._sidebar_toggle_icons = {
            "collapse": ctk.CTkImage(light_image=col_pil, dark_image=col_pil, size=(18, 18)),
            "expand": ctk.CTkImage(light_image=exp_pil, dark_image=exp_pil, size=(18, 18)),
        }
        self._overview_kpi_tiles = []
        self._overview_bento_compact = None
        self._hide_sidebar_tooltip()

        p = self._palette
        t = DesignTokens
        self._root.configure(fg_color=p.bg)
        apply_treeview_style(self._ttk_style, p, dpi_scale=self._get_dpi_scale())
        if self._root.winfo_viewable():
            _apply_windows_titlebar_theme(self._root, dark=(p.mode == "dark"))

        self._shell = ctk.CTkFrame(self._root, fg_color=p.bg)
        self._shell.pack(fill=tk.BOTH, expand=True)

        # 左侧 FlClash / prism_ui 风格可折叠极简导航侧边栏（172px 完整态 ↔ 64px 纯图标栏）
        self._effective_sidebar_collapsed = self._compute_effective_sidebar_collapsed()
        init_sb_w = t.SIDEBAR_COLLAPSED_WIDTH if self._effective_sidebar_collapsed else t.SIDEBAR_WIDTH
        sidebar = ctk.CTkFrame(self._shell, width=init_sb_w, corner_radius=0, fg_color=p.sidebar_bg)
        sidebar.pack(side=tk.LEFT, fill=tk.Y)
        sidebar.pack_propagate(False)
        self._sidebar_frame = sidebar

        brand_row = ctk.CTkFrame(sidebar, fg_color="transparent")
        brand_row.pack(fill=tk.X, padx=16, pady=(20, 22))
        self._sidebar_brand_row = brand_row
        self._sidebar_brand_icon_lbl = ctk.CTkLabel(
            brand_row,
            text="",
            image=self._brand_icon_img,
        )
        self._sidebar_brand_icon_lbl.pack(side=tk.LEFT, padx=(0, 9))
        self._sidebar_brand_text_lbl = ctk.CTkLabel(
            brand_row,
            text="IMA Sync",
            font=t.FONT_BRAND,
            text_color=p.text_primary,
        )
        self._sidebar_brand_text_lbl.pack(side=tk.LEFT)

        nav_list = ctk.CTkFrame(sidebar, fg_color="transparent")
        nav_list.pack(fill=tk.X, padx=10)
        for tab_name in NAV_TABS:
            btn = ctk.CTkButton(
                nav_list,
                text=f"  {tab_name}",
                image=self._nav_icons[tab_name][1],
                compound=tk.LEFT,
                anchor=tk.W,
                width=44,
                height=40,
                corner_radius=t.R_CONTROL,
                fg_color="transparent",
                hover_color=p.nav_hover,
                text_color=p.text_secondary,
                font=t.FONT_NAV,
                cursor="hand2",
                command=lambda tab=tab_name: self._switch_tab(tab),
            )
            btn.pack(fill=tk.X, pady=(0, 6))
            btn.bind("<Enter>", lambda _e, b=btn, lbl=tab_name: self._on_sidebar_btn_enter(b, lbl), add=True)
            btn.bind("<Leave>", lambda _e: self._hide_sidebar_tooltip(), add=True)
            self._nav_buttons[tab_name] = btn

        # 底部侧边栏折叠/展开切换按钮（与导航项同款圆角悬停质感）
        sb_footer = ctk.CTkFrame(sidebar, fg_color="transparent")
        sb_footer.pack(side=tk.BOTTOM, fill=tk.X, padx=10, pady=(0, 14))
        self._sidebar_toggle_btn = ctk.CTkButton(
            sb_footer,
            text="  收起侧栏",
            image=self._sidebar_toggle_icons["collapse"],
            compound=tk.LEFT,
            anchor=tk.W,
            width=44,
            height=36,
            corner_radius=t.R_CONTROL,
            fg_color="transparent",
            hover_color=p.nav_hover,
            text_color=p.text_muted,
            font=t.FONT_BODY,
            cursor="hand2",
            command=self._on_toggle_sidebar_collapsed,
        )
        self._sidebar_toggle_btn.pack(fill=tk.X)
        self._sidebar_toggle_btn.bind(
            "<Enter>",
            lambda _e: self._on_sidebar_btn_enter(self._sidebar_toggle_btn, "展开侧栏"),
            add=True,
        )
        self._sidebar_toggle_btn.bind("<Leave>", lambda _e: self._hide_sidebar_tooltip(), add=True)
        self._apply_sidebar_layout(force=True)

        # 1px 侧边栏分割线
        ctk.CTkFrame(self._shell, width=1, corner_radius=0, fg_color=p.card_border).pack(side=tk.LEFT, fill=tk.Y)

        # 右侧主内容区（左侧 24px；右侧 8px + 16px 滚动条槽位 = 24px 对称留白，浮层滚动条绝不遮挡卡片）
        self._content_host = ctk.CTkFrame(self._shell, fg_color="transparent")
        self._content_host.pack(
            side=tk.LEFT,
            fill=tk.BOTH,
            expand=True,
            padx=(t.PAD_PAGE_X, max(4, t.PAD_PAGE_X - SCROLLBAR_GUTTER)),
            pady=(t.PAD_PAGE_Y, 16),
        )

        # 全局底部轻量状态条（先用 side=BOTTOM 固定，各页面统一展示同步与操作状态，列表滚动时底栏常驻）
        footer = ctk.CTkFrame(self._content_host, fg_color="transparent")
        footer.pack(side=tk.BOTTOM, fill=tk.X, padx=(0, SCROLLBAR_GUTTER), pady=(8, 0))
        self._status_bar_lbl = ctk.CTkLabel(
            footer,
            textvariable=self._status_bar_var,
            font=t.FONT_CAPTION,
            text_color=p.accent_soft_fg if self._busy else p.text_muted,
            anchor=tk.W,
        )
        self._status_bar_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)

        self._tab_container = ctk.CTkFrame(self._content_host, fg_color="transparent")
        self._tab_container.pack(fill=tk.BOTH, expand=True)

        # 按需懒加载各页面：启动与主题切换时仅构建当前激活页，彻底避免首屏一次性创建上千个隐藏控件
        self._tab_frames = {}
        self._tab_builders = {
            "概览": self._build_overview_tab,
            "知识库": self._build_kbs_tab,
            "知识库详情": self._build_kb_detail_tab,
            "同步": self._build_files_tab,
            "设置": self._build_settings_tab,
        }
        self._switch_tab(self._active_tab)

    def _build_nav_icons(self) -> Dict[str, Tuple[ctk.CTkImage, ctk.CTkImage]]:
        """生成深/浅主题下侧边栏导航图标的激活态（跟随强调色）与常态 CTkImage。"""
        p = self._palette
        kind_map = {
            "概览": "overview",
            "知识库": "kb",
            "同步": "sync",
            "设置": "settings",
        }
        result: Dict[str, Tuple[ctk.CTkImage, ctk.CTkImage]] = {}
        for tab_name, kind in kind_map.items():
            active_pil = render_nav_icon(kind=kind, color_hex=p.accent_soft_fg, size_px=36)
            normal_pil = render_nav_icon(kind=kind, color_hex=p.text_muted, size_px=36)
            result[tab_name] = (
                ctk.CTkImage(light_image=active_pil, dark_image=active_pil, size=(18, 18)),
                ctk.CTkImage(light_image=normal_pil, dark_image=normal_pil, size=(18, 18)),
            )
        return result

    def _build_toolbar_icons(self) -> Dict[str, ctk.CTkImage]:
        """生成深/浅主题下知识库页与详情页右上角 FlClash 风格工具按钮图标。"""
        p = self._palette
        result: Dict[str, ctk.CTkImage] = {}
        for kind in ("refresh", "sort", "add_circle", "more_vert"):
            pil_img = render_toolbar_icon(kind=kind, color_hex=p.text_primary, size_px=36)
            result[kind] = ctk.CTkImage(light_image=pil_img, dark_image=pil_img, size=(18, 18))
        return result

    def _build_swatch_icons(self) -> Dict[str, ctk.CTkImage]:
        """生成设置页 FlClash 风格圆形主题强调色色块图标。"""
        p = self._palette
        active_key = p.accent_key
        result: Dict[str, ctk.CTkImage] = {}
        for spec in ACCENT_PRESET_LIST:
            dot_hex = spec.dark_accent if p.mode == "dark" else spec.light_accent
            pil_img = render_swatch_icon(
                color_hex=dot_hex,
                selected=(spec.key == active_key),
                ring_hex=p.text_primary,
                size_px=48,
            )
            result[spec.key] = ctk.CTkImage(light_image=pil_img, dark_image=pil_img, size=(24, 24))
        return result

    def _card(self, parent: tk.Misc) -> ctk.CTkFrame:
        p = self._palette
        return ctk.CTkFrame(
            parent,
            fg_color=p.card_bg,
            corner_radius=DesignTokens.R_CARD,
            border_width=1,
            border_color=p.card_border,
        )

    def _divider(self, parent: tk.Misc, *, pady: Tuple[int, int] = (10, 10)) -> ctk.CTkFrame:
        """创建 prism_ui 分组列表行之间的 1px 极细分割线。"""
        line = ctk.CTkFrame(parent, height=1, corner_radius=0, fg_color=self._palette.divider)
        line.pack(fill=tk.X, pady=pady)
        return line

    def _outline_btn(
        self,
        parent: tk.Misc,
        text: str,
        command: Callable[[], None],
        width: int = 112,
        height: int = 34,
    ) -> ctk.CTkButton:
        p = self._palette
        return ctk.CTkButton(
            parent,
            text=text,
            width=width,
            height=height,
            corner_radius=DesignTokens.R_CONTROL,
            fg_color=p.btn_bg,
            hover_color=p.btn_hover,
            text_color=p.btn_fg,
            border_width=1,
            border_color=p.btn_border,
            font=DesignTokens.FONT_BODY,
            cursor="hand2",
            command=command,
        )

    def _create_filter_menu(self, parent: tk.Misc) -> ctk.CTkOptionMenu:
        p = self._palette
        menu = ctk.CTkOptionMenu(
            parent,
            variable=self._filter_var,
            values=["全部知识库"],
            width=190,
            height=32,
            corner_radius=9,
            fg_color=p.input_bg,
            button_color=p.nav_selected,
            button_hover_color=p.btn_hover,
            text_color=p.text_primary,
            font=("Microsoft YaHei UI", 12),
            command=self._on_filter_changed,
        )
        self._filter_menus.append(menu)
        return menu

    def _resolve_sidebar_tab(self, tab_name: str) -> str:
        if tab_name == "文件":
            tab_name = "同步"
        if tab_name in NAV_TABS:
            return tab_name
        if tab_name == "知识库详情":
            return self._kb_detail_return_tab if self._kb_detail_return_tab in NAV_TABS else "知识库"
        return "概览"

    def _update_sidebar_styles(self) -> None:
        if not self._nav_buttons:
            return
        p = self._palette
        t = DesignTokens
        highlighted = self._resolve_sidebar_tab(self._active_tab)
        for name, btn in self._nav_buttons.items():
            is_active = name == highlighted
            icon_pair = self._nav_icons.get(name)
            btn.configure(
                fg_color=p.accent_soft_bg if is_active else "transparent",
                hover_color=p.accent_soft_bg if is_active else p.nav_hover,
                text_color=p.accent_soft_fg if is_active else p.text_secondary,
                font=t.FONT_NAV_ACTIVE if is_active else t.FONT_NAV,
                image=(icon_pair[0] if is_active else icon_pair[1]) if icon_pair else None,
            )

    def _ensure_tab_built(self, tab_name: str) -> Optional[ctk.CTkFrame]:
        """按需构建指定顶层标签页，已构建则直接复用。"""
        if tab_name in self._tab_frames:
            return self._tab_frames[tab_name]
        builder = self._tab_builders.get(tab_name)
        if builder is None or self._tab_container is None:
            return None
        frame = builder(self._tab_container)
        self._tab_frames[tab_name] = frame
        return frame

    def _switch_tab(self, tab_name: str) -> None:
        self._hide_sidebar_tooltip()
        if tab_name == "文件":
            tab_name = "同步"
        if tab_name not in self._tab_builders:
            tab_name = "概览"
        self._ensure_tab_built(tab_name)
        self._active_tab = tab_name
        for name, frame in self._tab_frames.items():
            if name == tab_name:
                frame.pack(fill=tk.BOTH, expand=True)
            else:
                frame.pack_forget()
        self._update_sidebar_styles()
        if tab_name == "概览":
            self._refresh_overview_tab()
        elif tab_name == "知识库":
            tasks = self._controller.list_kb_tasks()
            enabled_cnt = sum(1 for t in tasks if t.enabled)
            self._kbs_count_var.set(f"{enabled_cnt}/{len(tasks)} 已启用" if tasks else "")
            self._rebuild_kbs_page()
        elif tab_name == "知识库详情":
            self._rebuild_kb_detail()
        elif tab_name == "同步":
            self._sync_filter_menus()
            self._refresh_files_view()
        elif tab_name == "设置":
            self._switch_settings_subtab(self._settings_subtab)

    # ------------------------------------------------------------------
    # 可折叠侧边栏（172px ↔ 64px）与桌面半屏 2 档轻量自适应布局
    # ------------------------------------------------------------------
    def _compute_effective_sidebar_collapsed(self) -> bool:
        if self._compact_window_mode:
            return not self._sidebar_manual_override_wide
        return self._user_sidebar_collapsed

    def _on_toggle_sidebar_collapsed(self) -> None:
        self._hide_sidebar_tooltip()
        if self._compact_window_mode:
            # 窄窗下点击按钮即时切换覆盖态，同时同步用户偏好，避免点击无响应
            self._sidebar_manual_override_wide = not self._sidebar_manual_override_wide
            self._user_sidebar_collapsed = not self._sidebar_manual_override_wide
        else:
            self._user_sidebar_collapsed = not self._user_sidebar_collapsed
        cfg = self._controller.config
        if cfg.sidebar_collapsed != self._user_sidebar_collapsed:
            cfg.sidebar_collapsed = self._user_sidebar_collapsed
            self._controller.save_config(cfg)
        self._apply_sidebar_layout(force=True)

    def _apply_sidebar_layout(self, *, force: bool = False) -> None:
        collapsed = self._compute_effective_sidebar_collapsed()
        if not force and collapsed == self._effective_sidebar_collapsed:
            return
        self._effective_sidebar_collapsed = collapsed
        self._hide_sidebar_tooltip()
        if self._sidebar_frame is None:
            return
        t = DesignTokens
        self._sidebar_frame.configure(width=t.SIDEBAR_COLLAPSED_WIDTH if collapsed else t.SIDEBAR_WIDTH)

        if self._sidebar_brand_row is not None and self._sidebar_brand_icon_lbl is not None and self._sidebar_brand_text_lbl is not None:
            self._sidebar_brand_icon_lbl.pack_forget()
            self._sidebar_brand_text_lbl.pack_forget()
            if collapsed:
                self._sidebar_brand_row.pack_configure(padx=0, pady=(20, 22))
                self._sidebar_brand_icon_lbl.pack(anchor=tk.CENTER)
            else:
                self._sidebar_brand_row.pack_configure(padx=16, pady=(20, 22))
                self._sidebar_brand_icon_lbl.pack(side=tk.LEFT, padx=(0, 9))
                self._sidebar_brand_text_lbl.pack(side=tk.LEFT)

        for tab_name, btn in self._nav_buttons.items():
            if collapsed:
                btn.configure(text="", anchor=tk.CENTER, compound=tk.TOP)
            else:
                btn.configure(text=f"  {tab_name}", anchor=tk.W, compound=tk.LEFT)

        if self._sidebar_toggle_btn is not None:
            if collapsed:
                self._sidebar_toggle_btn.configure(
                    text="",
                    image=self._sidebar_toggle_icons.get("expand"),
                    anchor=tk.CENTER,
                    compound=tk.TOP,
                )
            else:
                self._sidebar_toggle_btn.configure(
                    text="  收起侧栏",
                    image=self._sidebar_toggle_icons.get("collapse"),
                    anchor=tk.W,
                    compound=tk.LEFT,
                )

    def _on_sidebar_btn_enter(self, widget: Optional[tk.Misc], text: str) -> None:
        if not self._effective_sidebar_collapsed or widget is None:
            return
        self._show_sidebar_tooltip(widget, text)

    def _show_sidebar_tooltip(self, anchor_widget: tk.Misc, text: str) -> None:
        self._hide_sidebar_tooltip()
        p = self._palette
        scale = self._get_dpi_scale()
        tip_bg = p.nav_bg if p.mode == "dark" else p.card_bg

        win = tk.Toplevel(self._root)
        win.block_update_dimensions_event = lambda: None  # type: ignore[attr-defined]
        win.unblock_update_dimensions_event = lambda: None  # type: ignore[attr-defined]
        self._sidebar_tooltip_win = win
        win.withdraw()
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        dwm_ok = _apply_windows_popup_rounded(win, p.card_border)
        win.configure(bg=tip_bg if dwm_ok else p.card_border)

        body = ctk.CTkFrame(win, fg_color=tip_bg, corner_radius=0)
        body.pack(fill=tk.BOTH, expand=True, padx=0 if dwm_ok else 1, pady=0 if dwm_ok else 1)
        ctk.CTkLabel(
            body,
            text=text,
            font=DesignTokens.FONT_BODY,
            text_color=p.text_primary,
        ).pack(padx=12, pady=6)

        win.update_idletasks()
        tip_w = win.winfo_reqwidth()
        tip_h = win.winfo_reqheight()
        x = anchor_widget.winfo_rootx() + anchor_widget.winfo_width() + round(10 * scale)
        y = anchor_widget.winfo_rooty() + max(0, (anchor_widget.winfo_height() - tip_h) // 2)
        win.geometry(f"{tip_w}x{tip_h}+{x}+{y}")
        win.deiconify()
        win.lift()

    def _hide_sidebar_tooltip(self) -> None:
        win = self._sidebar_tooltip_win
        self._sidebar_tooltip_win = None
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass

    def _on_root_configure(self, event: tk.Event) -> None:
        if event.widget is not self._root or self._quitting:
            return
        if self._resize_debounce_id is not None:
            try:
                self._root.after_cancel(self._resize_debounce_id)
            except Exception:
                pass
        self._resize_debounce_id = self._root.after(45, self._apply_responsive_layout)

    def _apply_responsive_layout(self) -> None:
        self._resize_debounce_id = None
        if self._quitting:
            return
        try:
            phys_w = self._root.winfo_width()
        except Exception:
            return
        if phys_w <= 1:
            return
        logical_w = phys_w / self._get_dpi_scale()
        is_compact = logical_w < DesignTokens.BREAKPOINT_COMPACT
        if is_compact != self._compact_window_mode:
            self._compact_window_mode = is_compact
            # 跨断点切回宽窗或进入窄窗时重置临时手动覆盖，自然跟随断点与用户偏好
            self._sidebar_manual_override_wide = False
            self._apply_sidebar_layout()
        self._apply_overview_bento_layout(is_compact)

    def _apply_overview_bento_layout(self, compact: bool, *, force: bool = False) -> None:
        bento = self._overview_bento
        if bento is None or not hasattr(self, "_hero_card") or not self._overview_kpi_tiles:
            return
        if not force and self._overview_bento_compact == compact:
            return
        self._overview_bento_compact = compact

        self._hero_card.grid_forget()
        for tile in self._overview_kpi_tiles:
            tile.grid_forget()

        if compact:
            # 窄窗/半屏：上 Hero 满宽 + 下 4 列 KPI 一字排开，不挤断文字也不拉高首屏
            for c in range(4):
                bento.columnconfigure(c, weight=1, uniform="compact_kpi")
            bento.rowconfigure(0, weight=0, uniform="")
            bento.rowconfigure(1, weight=0, uniform="")
            self._hero_card.grid(row=0, column=0, rowspan=1, columnspan=4, sticky="nsew", padx=0, pady=(0, 10))
            for idx, tile in enumerate(self._overview_kpi_tiles):
                tile.grid(
                    row=1,
                    column=idx,
                    sticky="nsew",
                    padx=(0 if idx == 0 else 10, 0),
                    pady=0,
                )
        else:
            # 常规宽窗：左 Hero（rowspan=2）+ 右 2×2 KPI Bento
            bento.columnconfigure(0, weight=5, uniform="top_bento")
            bento.columnconfigure(1, weight=3, uniform="top_bento")
            bento.columnconfigure(2, weight=3, uniform="top_bento")
            bento.columnconfigure(3, weight=0, uniform="")
            bento.rowconfigure(0, weight=1, uniform="top_row")
            bento.rowconfigure(1, weight=1, uniform="top_row")
            self._hero_card.grid(row=0, column=0, rowspan=2, columnspan=1, sticky="nsew", padx=(0, 12), pady=0)
            positions = [(0, 1), (0, 2), (1, 1), (1, 2)]
            for (row_i, col_i), tile in zip(positions, self._overview_kpi_tiles):
                tile.grid(
                    row=row_i,
                    column=col_i,
                    sticky="nsew",
                    padx=(0, 10 if col_i == 1 else 0),
                    pady=(0, 10 if row_i == 0 else 0),
                )

    def _build_hero_icons(self) -> Dict[str, Tuple[ctk.CTkImage, ctk.CTkImage]]:
        """生成深/浅主题下跟随当前主题强调色的抗锯齿圆形主控按钮（监控中 / 未启动）。"""
        p = self._palette
        specs = {
            "running": (
                "pause",
                p.accent,
                p.accent_fg,
                42,
                p.accent_hover,
                p.accent_fg,
                66,
                p.accent,
            ),
            "idle": (
                "play",
                p.accent_soft_bg,
                p.accent_soft_fg,
                22,
                p.accent,
                p.accent_fg,
                52,
                p.accent,
            ),
        }
        result: Dict[str, Tuple[ctk.CTkImage, ctk.CTkImage]] = {}
        for key, (kind, norm_bg, norm_glyph, norm_alpha, hov_bg, hov_glyph, hov_alpha, halo) in specs.items():
            img_norm = render_hero_toggle_icon(
                kind=kind,
                circle_hex=norm_bg,
                glyph_hex=norm_glyph,
                halo_hex=halo,
                halo_alpha=norm_alpha,
            )
            img_hov = render_hero_toggle_icon(
                kind=kind,
                circle_hex=hov_bg,
                glyph_hex=hov_glyph,
                halo_hex=halo,
                halo_alpha=hov_alpha,
            )
            result[key] = (
                ctk.CTkImage(light_image=img_norm, dark_image=img_norm, size=(78, 78)),
                ctk.CTkImage(light_image=img_hov, dark_image=img_hov, size=(78, 78)),
            )
        return result

    def _build_toggle_switch_icons(self) -> Dict[bool, Tuple[ctk.CTkImage, ctk.CTkImage]]:
        """生成深/浅主题下与当前强调色联动的圆角滑动开关图标。"""
        p = self._palette
        is_dark = p.mode == "dark"
        result: Dict[bool, Tuple[ctk.CTkImage, ctk.CTkImage]] = {}
        for state in (True, False):
            img_norm = render_toggle_switch_icon(
                enabled=state,
                dark=is_dark,
                hovered=False,
                accent_hex=p.accent,
                accent_hover_hex=p.accent_hover,
                thumb_on_hex=p.accent_fg,
            )
            img_hov = render_toggle_switch_icon(
                enabled=state,
                dark=is_dark,
                hovered=True,
                accent_hex=p.accent,
                accent_hover_hex=p.accent_hover,
                thumb_on_hex=p.accent_fg,
            )
            result[state] = (
                ctk.CTkImage(light_image=img_norm, dark_image=img_norm, size=(44, 26)),
                ctk.CTkImage(light_image=img_hov, dark_image=img_hov, size=(44, 26)),
            )
        return result

    def _create_toggle_switch(
        self,
        parent: tk.Misc,
        enabled: bool,
        on_toggle: Callable[[], None],
    ) -> ctk.CTkLabel:
        """创建抗锯齿滑动开关控件（点击仅切换启用状态，不触发外层卡片跳转）。"""
        norm_img, hov_img = self._toggle_switch_icons[bool(enabled)]
        sw = ctk.CTkLabel(parent, text="", image=norm_img, cursor="hand2")
        sw.bind("<Enter>", lambda _e: sw.configure(image=hov_img))
        sw.bind("<Leave>", lambda _e: sw.configure(image=norm_img))
        sw.bind("<Button-1>", lambda _e: (on_toggle(), "break")[1])
        return sw

    def _create_bound_toggle_switch(
        self,
        parent: tk.Misc,
        var: tk.BooleanVar,
        command: Optional[Callable[[], None]] = None,
    ) -> ctk.CTkLabel:
        """创建绑定 BooleanVar 的抗锯齿滑动开关（用于设置页，自动与变量双向同步）。"""
        hovered = [False]
        sw = ctk.CTkLabel(parent, text="", image=self._toggle_switch_icons[bool(var.get())][0], cursor="hand2")

        def _sync_img(*_args: Any) -> None:
            try:
                if sw.winfo_exists():
                    pair = self._toggle_switch_icons[bool(var.get())]
                    sw.configure(image=pair[1] if hovered[0] else pair[0])
            except Exception:
                pass

        def _on_enter(_e: tk.Event) -> None:
            hovered[0] = True
            _sync_img()

        def _on_leave(_e: tk.Event) -> None:
            hovered[0] = False
            _sync_img()

        def _on_click(_e: tk.Event) -> str:
            var.set(not bool(var.get()))
            _sync_img()
            if command is not None:
                command()
            return "break"

        var.trace_add("write", _sync_img)
        sw.bind("<Enter>", _on_enter)
        sw.bind("<Leave>", _on_leave)
        sw.bind("<Button-1>", _on_click)
        return sw

    def _section_label(self, parent: tk.Misc, text: str, *, top_pad: int = 14) -> ctk.CTkLabel:
        """创建 macOS Settings / Linear 风格的分组卡片外部小节标题。"""
        lbl = ctk.CTkLabel(
            parent,
            text=text,
            font=("Microsoft YaHei UI", 12, "bold"),
            text_color=self._palette.text_muted,
            anchor=tk.W,
        )
        lbl.pack(fill=tk.X, padx=4, pady=(top_pad, 6))
        return lbl

    def _setting_list_row(
        self,
        parent: tk.Misc,
        title: str,
        subtitle: str = "",
        *,
        with_right: bool = True,
    ) -> Tuple[ctk.CTkFrame, ctk.CTkFrame]:
        """创建标准的左右两栏 Grouped ListRow（左：主标题+副说明；右：控件容器）。"""
        p = self._palette
        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.pack(fill=tk.X, pady=2)

        right = ctk.CTkFrame(row, width=0, height=0, fg_color="transparent")
        if with_right:
            right.pack(side=tk.RIGHT, anchor=tk.CENTER, padx=(16, 0))

        left = ctk.CTkFrame(row, fg_color="transparent")
        left.pack(side=tk.LEFT, fill=tk.X, expand=True)

        ctk.CTkLabel(
            left,
            text=title,
            font=DesignTokens.FONT_BODY_BOLD,
            text_color=p.text_primary,
            anchor=tk.W,
        ).pack(anchor=tk.W)
        if subtitle:
            ctk.CTkLabel(
                left,
                text=subtitle,
                font=DesignTokens.FONT_CAPTION,
                text_color=p.text_muted,
                anchor=tk.W,
                justify=tk.LEFT,
                wraplength=540 if with_right else 740,
            ).pack(anchor=tk.W, pady=(2, 0))
        return row, right

    def _update_hero_button_visual(self) -> None:
        if not hasattr(self, "_primary_btn") or self._primary_btn is None:
            return
        pair = self._hero_icons.get(self._hero_state_key)
        if pair is None:
            return
        self._primary_btn.configure(image=pair[1] if self._hero_btn_hovered else pair[0])

    # ------------------------------------------------------------------
    # Tab 1: 概览（FlClash 风格主控 Hero 大卡 + 2×2 文件态势 Bento 网格 + 已启用知识库卡片）
    # ------------------------------------------------------------------
    def _build_overview_tab(self, parent: tk.Misc) -> ctk.CTkFrame:
        p = self._palette
        tab = ctk.CTkFrame(parent, fg_color="transparent")

        # 异常告警横幅（仅在存在非手动暂停的异常时显示，常态隐藏不占空间）
        self._alert_banner = ctk.CTkFrame(
            tab,
            fg_color=p.pill_red_bg,
            corner_radius=10,
            border_width=1,
            border_color=p.pill_red_border,
        )
        ctk.CTkLabel(
            self._alert_banner,
            textvariable=self._alert_var,
            font=("Microsoft YaHei UI", 12),
            text_color=p.pill_red_fg,
            anchor=tk.W,
        ).pack(fill=tk.X, padx=14, pady=8)

        # 顶部非对称 Bento 区：左侧主控 Hero 大卡（rowspan=2） + 右侧 2×2 可点击文件指标卡
        bento = ctk.CTkFrame(tab, fg_color="transparent")
        bento.pack(fill=tk.X, padx=(0, SCROLLBAR_GUTTER), pady=(0, 14))
        self._overview_bento = bento
        bento.columnconfigure(0, weight=5, uniform="top_bento")
        bento.columnconfigure(1, weight=3, uniform="top_bento")
        bento.columnconfigure(2, weight=3, uniform="top_bento")
        bento.rowconfigure(0, weight=1, uniform="top_row")
        bento.rowconfigure(1, weight=1, uniform="top_row")

        # 左侧主控 Hero 卡（状态胶囊 + 主标题 + 元数据两列 + 抗锯齿圆形主控图标按钮）
        self._hero_card = ctk.CTkFrame(
            bento,
            fg_color=p.card_bg,
            corner_radius=16,
            border_width=1,
            border_color=p.card_border,
        )
        self._hero_card.grid(row=0, column=0, rowspan=2, sticky="nsew", padx=(0, 12))

        hero_in = ctk.CTkFrame(self._hero_card, fg_color="transparent")
        hero_in.pack(fill=tk.BOTH, expand=True, padx=22, pady=18)

        # Hero 右侧：抗锯齿 Pillow 圆形主控图标按钮（无生硬锯齿、无多余底字）
        self._primary_btn = ctk.CTkLabel(
            hero_in,
            text="",
            image=self._hero_icons["idle"][0],
            cursor="hand2",
        )
        self._primary_btn.pack(side=tk.RIGHT, anchor=tk.CENTER, padx=(12, 0))

        def _hero_enter(_event: tk.Event) -> None:
            self._hero_btn_hovered = True
            self._update_hero_button_visual()

        def _hero_leave(_event: tk.Event) -> None:
            self._hero_btn_hovered = False
            self._update_hero_button_visual()

        self._primary_btn.bind("<Enter>", _hero_enter)
        self._primary_btn.bind("<Leave>", _hero_leave)
        self._primary_btn.bind("<Button-1>", lambda _e: self._on_primary_toggle())

        # Hero 左侧（参考 FlClash 状态卡三段式结构：状态+胶囊+立即同步 -> 主标题 -> 高对比度底部元数据）
        hero_left = ctk.CTkFrame(hero_in, fg_color="transparent")
        hero_left.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        badge_row = ctk.CTkFrame(hero_left, fg_color="transparent")
        badge_row.pack(anchor=tk.W)
        ctk.CTkLabel(
            badge_row,
            text="状态",
            font=("Microsoft YaHei UI", 13, "bold"),
            text_color=p.text_primary,
        ).pack(side=tk.LEFT, padx=(0, 8))
        self._hero_status_badge = ctk.CTkFrame(
            badge_row,
            fg_color=p.pill_muted_bg,
            border_width=0,
            corner_radius=12,
        )
        self._hero_status_badge.pack(side=tk.LEFT)
        self._hero_status_lbl = ctk.CTkLabel(
            self._hero_status_badge,
            textvariable=self._hero_status_var,
            height=18,
            font=("Microsoft YaHei UI", 11, "bold"),
            text_color=p.pill_muted_fg,
        )
        self._hero_status_lbl.pack(padx=10, pady=3)

        ctk.CTkLabel(
            hero_left,
            textvariable=self._hero_headline_var,
            font=DesignTokens.FONT_HERO_TITLE,
            text_color=p.text_primary,
            anchor=tk.W,
        ).pack(anchor=tk.W, pady=(16, 16))

        meta_row = ctk.CTkFrame(hero_left, fg_color="transparent")
        meta_row.pack(fill=tk.X, anchor=tk.W)

        meta_sync = ctk.CTkFrame(meta_row, fg_color="transparent")
        meta_sync.pack(side=tk.LEFT, padx=(0, 28))
        sync_hdr = ctk.CTkFrame(meta_sync, fg_color="transparent")
        sync_hdr.pack(anchor=tk.W)
        ctk.CTkLabel(
            sync_hdr,
            text="最近同步",
            height=24,
            font=DesignTokens.FONT_BODY,
            text_color=p.text_secondary,
        ).pack(side=tk.LEFT)

        # 紧贴「最近同步」右侧的 24×24 轻量纯圆图标按钮（平时无框克制，悬停浮浅圆底，同步中原地旋转）
        self._hero_sync_now_btn = ctk.CTkFrame(
            sync_hdr,
            width=24,
            height=24,
            corner_radius=12,
            fg_color="transparent",
            cursor="hand2",
        )
        self._hero_sync_now_btn.pack_propagate(False)
        self._hero_sync_now_btn.pack(side=tk.LEFT, padx=(5, 0))
        self._hero_sync_now_icon_lbl = ctk.CTkLabel(
            self._hero_sync_now_btn,
            text="",
            image=self._hero_refresh_icon,
            width=16,
            height=16,
            cursor="hand2",
        )
        self._hero_sync_now_icon_lbl.place(relx=0.5, rely=0.5, anchor=tk.CENTER)

        def _sync_btn_enter(_event: tk.Event) -> None:
            if not self._busy and self._hero_sync_now_btn is not None and self._hero_sync_now_icon_lbl is not None:
                self._hero_sync_now_btn.configure(fg_color=p.btn_hover)
                self._hero_sync_now_icon_lbl.configure(image=self._hero_refresh_icon_hover)

        def _sync_btn_leave(_event: tk.Event) -> None:
            if self._hero_sync_now_btn is None or self._hero_sync_now_icon_lbl is None:
                return
            try:
                px, py = self._hero_sync_now_btn.winfo_pointerxy()
                rx, ry = self._hero_sync_now_btn.winfo_rootx(), self._hero_sync_now_btn.winfo_rooty()
                if (
                    rx <= px < rx + self._hero_sync_now_btn.winfo_width()
                    and ry <= py < ry + self._hero_sync_now_btn.winfo_height()
                ):
                    return
            except Exception:
                pass
            if not self._busy:
                self._hero_sync_now_btn.configure(fg_color="transparent")
                self._hero_sync_now_icon_lbl.configure(image=self._hero_refresh_icon)

        for w in (self._hero_sync_now_btn, self._hero_sync_now_icon_lbl):
            w.bind("<Enter>", _sync_btn_enter)
            w.bind("<Leave>", _sync_btn_leave)
            w.bind("<Button-1>", lambda _e: self._on_sync_now_all())

        ctk.CTkLabel(
            meta_sync,
            textvariable=self._hero_last_sync_var,
            font=("Microsoft YaHei UI", 14, "bold"),
            text_color=p.text_primary,
        ).pack(anchor=tk.W, pady=(2, 0))

        meta_mode = ctk.CTkFrame(meta_row, fg_color="transparent")
        meta_mode.pack(side=tk.LEFT)
        ctk.CTkLabel(
            meta_mode,
            text="同步方向",
            height=24,
            font=DesignTokens.FONT_BODY,
            text_color=p.text_secondary,
        ).pack(anchor=tk.W)
        ctk.CTkLabel(
            meta_mode,
            textvariable=self._hero_mode_var,
            font=("Microsoft YaHei UI", 14, "bold"),
            text_color=p.text_primary,
        ).pack(anchor=tk.W, pady=(2, 0))

        # 右侧 2×2 独立可点击文件态势 Bento 卡（点击直达文件详情对应筛选）
        file_kpi_grid: List[Tuple[int, int, str, str, Callable[[], None]]] = [
            (0, 1, "synced", "已同步", lambda: self._jump_to_files(ALL_KBS_SCOPE, FILE_FILTER_SYNCED)),
            (0, 2, "pending", "待同步", lambda: self._jump_to_files(ALL_KBS_SCOPE, FILE_FILTER_PENDING)),
            (1, 1, "manual_del", "需手动", lambda: self._jump_to_files(ALL_KBS_SCOPE, FILE_FILTER_MANUAL_DEL)),
            (1, 2, "failed", "失败", lambda: self._jump_to_files(ALL_KBS_SCOPE, FILE_FILTER_FAILED)),
        ]
        for row_i, col_i, key, title, on_click in file_kpi_grid:
            tile = ctk.CTkFrame(
                bento,
                fg_color=p.card_bg,
                corner_radius=14,
                border_width=1,
                border_color=p.card_border,
                cursor="hand2",
            )
            tile.grid(
                row=row_i,
                column=col_i,
                sticky="nsew",
                padx=(0, 10 if col_i == 1 else 0),
                pady=(0, 10 if row_i == 0 else 0),
            )

            hdr_line = ctk.CTkFrame(tile, fg_color="transparent", cursor="hand2")
            hdr_line.pack(anchor=tk.W, padx=16, pady=(13, 0))

            lbl_dot = ctk.CTkLabel(
                hdr_line,
                text="●",
                font=("Microsoft YaHei UI", 9),
                text_color=p.text_muted,
                cursor="hand2",
            )
            lbl_dot.pack(side=tk.LEFT, padx=(0, 6))
            self._metric_dot_labels[key] = lbl_dot

            lbl_title = ctk.CTkLabel(
                hdr_line,
                text=title,
                font=("Microsoft YaHei UI", 12),
                text_color=p.text_muted,
                cursor="hand2",
            )
            lbl_title.pack(side=tk.LEFT)

            lbl_val = ctk.CTkLabel(
                tile,
                textvariable=self._metric_vars[key],
                font=("Microsoft YaHei UI", 24, "bold"),
                text_color=p.text_primary,
                cursor="hand2",
            )
            lbl_val.pack(anchor=tk.W, padx=16, pady=(2, 13))
            self._metric_value_labels[key] = lbl_val

            self._bind_clickable_tile(tile, [hdr_line, lbl_dot, lbl_title, lbl_val], on_click)
            self._overview_kpi_tiles.append(tile)

        self._apply_overview_bento_layout(self._compact_window_mode, force=True)

        # 概览页下半区：直接展示已启用同步的知识库卡片（无多余标题、添加按钮与常驻滚动条）
        self._overview_channels_host = _AutoHideScrollableFrame(tab, fg_color="transparent")
        self._overview_channels_host.pack(fill=tk.BOTH, expand=True)

        return tab

    def _bind_clickable_tile(
        self,
        tile: ctk.CTkFrame,
        children: List[tk.Misc],
        on_click: Callable[[], None],
    ) -> None:
        """为 KPI 卡片及其子控件统一绑定点击与无闪烁悬停高亮。"""
        p = self._palette

        def _on_enter(_event: tk.Event) -> None:
            tile.configure(fg_color=p.kpi_hover_bg, border_color=p.btn_border)

        def _on_leave(_event: tk.Event) -> None:
            try:
                px, py = tile.winfo_pointerxy()
                rx, ry = tile.winfo_rootx(), tile.winfo_rooty()
                if rx <= px < rx + tile.winfo_width() and ry <= py < ry + tile.winfo_height():
                    return
            except Exception:
                pass
            tile.configure(fg_color=p.card_bg, border_color=p.card_border)

        def _on_press(_event: tk.Event) -> None:
            on_click()

        for widget in [tile, *children]:
            widget.bind("<Enter>", _on_enter)
            widget.bind("<Leave>", _on_leave)
            widget.bind("<Button-1>", _on_press)

    def _status_badge_spec(self, state: str) -> Tuple[str, str, str, str]:
        """根据知识库运行状态返回标题右侧状态徽章的 (文案, 背景, 边框, 文字色)。"""
        p = self._palette
        if state == "运行监控中":
            return ("● 监控中", p.pill_green_bg, p.pill_green_border, p.pill_green_fg)
        if state == "已暂停":
            return ("● 已暂停", p.pill_amber_bg, p.pill_amber_border, p.pill_amber_fg)
        if state == "已停用":
            return ("● 已停用", p.pill_muted_bg, p.pill_muted_border, p.pill_muted_fg)
        return ("● 未监控", p.pill_muted_bg, p.pill_muted_border, p.pill_muted_fg)

    def _enable_toggle_spec(self, enabled: bool) -> Tuple[str, str, str, str, str]:
        """根据知识库是否启用返回右侧胶囊开关按钮的 (文案, 背景, 边框, 悬停背景, 文字色)。"""
        p = self._palette
        if enabled:
            return ("● 已启用", p.toggle_on_bg, p.toggle_on_border, p.toggle_on_hover, p.toggle_on_fg)
        return ("○ 未启用", p.toggle_off_bg, p.toggle_off_border, p.toggle_off_hover, p.toggle_off_fg)

    def _create_stat_chip(
        self,
        parent: tk.Misc,
        text: str,
        command: Callable[[], None],
        *,
        tone: str = "muted",
    ) -> ctk.CTkButton:
        """创建概览页通道底部的可点击统计数字胶囊。"""
        p = self._palette
        if tone == "amber":
            fg, border, hover, txt = p.pill_amber_bg, p.pill_amber_border, p.pill_amber_hover, p.pill_amber_fg
        elif tone == "red":
            fg, border, hover, txt = p.pill_red_bg, p.pill_red_border, p.pill_red_hover, p.pill_red_fg
        elif tone == "green":
            fg, border, hover, txt = p.pill_green_bg, p.pill_green_border, p.pill_green_hover, p.pill_green_fg
        else:
            fg, border, hover, txt = p.card_bg, p.card_border, p.btn_hover, p.text_secondary

        return ctk.CTkButton(
            parent,
            text=f" {text} ",
            width=24,
            height=24,
            corner_radius=12,
            fg_color=fg,
            hover_color=hover,
            text_color=txt,
            border_width=1,
            border_color=border,
            font=("Microsoft YaHei UI", 11),
            cursor="hand2",
            command=command,
        )

    def _bind_kb_card_click(
        self,
        card: ctk.CTkFrame,
        children: List[tk.Misc],
        on_click: Callable[[], None],
    ) -> None:
        """为知识库卡片绑定点击进入详情页及柔和悬停高亮。"""
        p = self._palette

        def _on_enter(_event: tk.Event) -> None:
            card.configure(fg_color=p.kpi_hover_bg, border_color=p.btn_border)

        def _on_leave(_event: tk.Event) -> None:
            try:
                px, py = card.winfo_pointerxy()
                rx, ry = card.winfo_rootx(), card.winfo_rooty()
                if rx <= px < rx + card.winfo_width() and ry <= py < ry + card.winfo_height():
                    return
            except Exception:
                pass
            card.configure(fg_color=p.card_bg, border_color=p.card_border)

        def _on_press(_event: tk.Event) -> None:
            on_click()

        for widget in [card, *children]:
            widget.bind("<Enter>", _on_enter)
            widget.bind("<Leave>", _on_leave)
            widget.bind("<Button-1>", _on_press)

    def _open_kb_detail(self, kb_id: str) -> None:
        if self._active_tab in ("概览", "知识库"):
            self._kb_detail_return_tab = self._active_tab
        self._detail_kb_id = kb_id
        self._kb_detail_subtab = "overview"
        self._kb_detail_file_filter = FILE_FILTER_ALL
        self._kb_detail_files_limit = FILES_PAGE_SIZE
        self._kb_detail_selected_uids.clear()
        self._kb_detail_files_fp = None
        self._kb_detail_log_level = LOG_LEVEL_ALL
        self._kb_detail_logs_fp = None
        self._ensure_tab_built("知识库详情")
        self._rebuild_kb_detail(force=True)
        self._switch_tab("知识库详情")

    def _on_kb_detail_back(self) -> None:
        target = self._kb_detail_return_tab if self._kb_detail_return_tab in ("概览", "知识库") else "知识库"
        self._switch_tab(target)

    def _warmup_skipped_counts_async(self, kb_ids: Optional[Sequence[str]] = None) -> None:
        if self._quitting:
            return

        def _notify() -> None:
            if not self._quitting:
                try:
                    self._root.after(0, self._refresh_all)
                except Exception:
                    pass

        self._controller.trigger_async_skipped_scan(kb_ids, on_done=_notify)

    def _compute_overview_channels_fingerprint(self) -> Tuple[Any, ...]:
        items = []
        for task in self._controller.list_kb_tasks():
            state, reason = self._controller.get_kb_runtime_state(task.ima_kb_id)
            counts = self._controller.get_file_filter_counts(task.ima_kb_id, allow_sync_scan=False)
            last_sync = self._controller.repo.get_kb_last_sync(task.ima_kb_id)
            items.append(
                (
                    task.ima_kb_id,
                    task.ima_kb_name,
                    tuple(task.normalized_dirs()),
                    task.enabled,
                    state,
                    reason,
                    counts.get(FILE_FILTER_SYNCED, 0),
                    counts.get(FILE_FILTER_PENDING, 0),
                    counts.get(FILE_FILTER_MANUAL_DEL, 0),
                    counts.get(FILE_FILTER_FAILED, 0),
                    counts.get(FILE_FILTER_IGNORED, 0),
                    counts.get(FILE_FILTER_UNSUPPORTED, 0),
                    counts.get(FILE_FILTER_REMOTE_ONLY, 0),
                    last_sync,
                )
            )
        daily_activity = tuple(sorted(self._controller.get_daily_sync_activity().items()))
        return (self._palette.mode, self._palette.accent_key, self._palette.pure_black, tuple(items), daily_activity)

    def _render_kb_card(
        self,
        host: tk.Misc,
        task: Any,
        *,
        overview_mode: bool = False,
        show_kb_id: bool = False,
    ) -> None:
        """渲染单个知识库卡片（overview_mode=True 时用于概览页：右侧展示同步状态徽章而非启用开关）。"""
        p = self._palette
        state, reason = self._controller.get_kb_runtime_state(task.ima_kb_id)
        last_sync = _format_local_time(self._controller.repo.get_kb_last_sync(task.ima_kb_id), short=True)
        dirs = task.normalized_dirs()

        badge_text, badge_bg, badge_border, badge_fg = self._status_badge_spec(state)

        row_card = ctk.CTkFrame(
            host,
            fg_color=p.card_bg,
            corner_radius=14,
            border_width=1,
            border_color=p.card_border,
            cursor="hand2",
        )
        row_card.pack(fill=tk.X, pady=(0, 10))
        inner = ctk.CTkFrame(row_card, fg_color="transparent", cursor="hand2")
        inner.pack(fill=tk.X, padx=18, pady=14)

        click_targets: List[tk.Misc] = [inner]

        # 第 1 行：概览页右侧展示同步状态徽章（因概览页均已启用）；知识库页右侧保留启用开关
        r1 = ctk.CTkFrame(inner, fg_color="transparent", cursor="hand2")
        r1.pack(fill=tk.X, pady=(0, 6))
        click_targets.append(r1)

        r1_left = ctk.CTkFrame(r1, fg_color="transparent", cursor="hand2")
        r1_left.pack(side=tk.LEFT)
        click_targets.append(r1_left)

        name_lbl = ctk.CTkLabel(
            r1_left,
            text=task.ima_kb_name,
            font=("Microsoft YaHei UI", 14, "bold"),
            text_color=p.text_primary if task.enabled else p.text_secondary,
            cursor="hand2",
        )
        name_lbl.pack(side=tk.LEFT)
        click_targets.append(name_lbl)

        if overview_mode:
            time_lbl = ctk.CTkLabel(
                r1_left,
                text=f"  ·  {last_sync}",
                font=("Microsoft YaHei UI", 11),
                text_color=p.text_muted,
                cursor="hand2",
            )
            time_lbl.pack(side=tk.LEFT, pady=(1, 0))
            click_targets.append(time_lbl)

            status_badge = ctk.CTkFrame(
                r1,
                fg_color=badge_bg,
                border_width=1,
                border_color=badge_border,
                corner_radius=11,
                cursor="hand2",
            )
            status_badge.pack(side=tk.RIGHT, anchor=tk.CENTER)
            status_badge_lbl = ctk.CTkLabel(
                status_badge,
                text=badge_text,
                height=18,
                font=("Microsoft YaHei UI", 11, "bold"),
                text_color=badge_fg,
                cursor="hand2",
            )
            status_badge_lbl.pack(padx=10, pady=2)
            click_targets.extend([status_badge, status_badge_lbl])
        else:
            status_badge = ctk.CTkFrame(
                r1_left,
                fg_color=badge_bg,
                border_width=1,
                border_color=badge_border,
                corner_radius=10,
                cursor="hand2",
            )
            status_badge.pack(side=tk.LEFT, padx=(8, 0))
            status_badge_lbl = ctk.CTkLabel(
                status_badge,
                text=badge_text,
                height=18,
                font=("Microsoft YaHei UI", 10, "bold"),
                text_color=badge_fg,
                cursor="hand2",
            )
            status_badge_lbl.pack(padx=8, pady=2)
            click_targets.extend([status_badge, status_badge_lbl])

            if show_kb_id:
                id_lbl = ctk.CTkLabel(
                    r1_left,
                    text=f"  {task.ima_kb_id}",
                    font=("Consolas", 11),
                    text_color=p.text_muted,
                    cursor="hand2",
                )
                id_lbl.pack(side=tk.LEFT, pady=(1, 0))
                click_targets.append(id_lbl)

            time_lbl = ctk.CTkLabel(
                r1_left,
                text=f"  ·  {last_sync}",
                font=("Microsoft YaHei UI", 11),
                text_color=p.text_muted,
                cursor="hand2",
            )
            time_lbl.pack(side=tk.LEFT, pady=(1, 0))
            click_targets.append(time_lbl)

            self._create_toggle_switch(
                r1,
                task.enabled,
                lambda kid=task.ima_kb_id, target=(not task.enabled): self._on_toggle_kb_enabled(kid, target),
            ).pack(side=tk.RIGHT, anchor=tk.CENTER)

        # 第 2 行：本地目录摘要（短路径同行展示，路径较长或窗口较窄时自动换为两行并动态折行）
        dirs_text = _format_dirs_summary(dirs)
        dirs_lbl = ctk.CTkLabel(
            inner,
            text=dirs_text,
            font=("Consolas", 11),
            text_color=p.text_secondary,
            anchor=tk.W,
            justify=tk.LEFT,
            wraplength=760,
            cursor="hand2",
        )
        dirs_lbl.pack(fill=tk.X, pady=(0, 8))
        click_targets.append(dirs_lbl)

        # 第 3 行：可点击统计胶囊（与同步页统一口径：保留「已同步」常驻，其余状态仅在数量 > 0 时按需展示）
        counts = self._controller.get_file_filter_counts(task.ima_kb_id, allow_sync_scan=False)
        chips_row = ctk.CTkFrame(inner, fg_color="transparent", cursor="hand2")
        chips_row.pack(fill=tk.X)
        click_targets.append(chips_row)

        chip_specs: List[Tuple[str, str, int, str, bool]] = [
            (FILE_FILTER_SYNCED, "已同步", counts.get(FILE_FILTER_SYNCED, 0), "muted", True),
            (FILE_FILTER_PENDING, "待同步", counts.get(FILE_FILTER_PENDING, 0), "green", False),
            (FILE_FILTER_MANUAL_DEL, "需手动", counts.get(FILE_FILTER_MANUAL_DEL, 0), "amber", False),
            (FILE_FILTER_FAILED, "失败", counts.get(FILE_FILTER_FAILED, 0), "red", False),
            (FILE_FILTER_IGNORED, "已忽略", counts.get(FILE_FILTER_IGNORED, 0), "muted", False),
            (FILE_FILTER_UNSUPPORTED, "不支持", counts.get(FILE_FILTER_UNSUPPORTED, 0), "muted", False),
            (FILE_FILTER_REMOTE_ONLY, "仅云端", counts.get(FILE_FILTER_REMOTE_ONLY, 0), "muted", False),
        ]
        visible_chips = [spec for spec in chip_specs if spec[4] or spec[2] > 0]
        for idx, (fkey, label, cnt, tone, _always) in enumerate(visible_chips):
            self._create_stat_chip(
                chips_row,
                f"{label} {cnt}",
                lambda kid=task.ima_kb_id, fk=fkey: self._jump_to_files(kid, fk),
                tone=tone,
            ).pack(side=tk.LEFT, padx=(0, 6 if idx < len(visible_chips) - 1 else 0))

        if reason and reason != "用户手动暂停":
            reason_lbl = ctk.CTkLabel(
                inner,
                text=f"⚠ {reason}",
                font=("Microsoft YaHei UI", 11),
                text_color=p.accent_red,
                anchor=tk.W,
                cursor="hand2",
            )
            reason_lbl.pack(fill=tk.X, pady=(6, 0))
            click_targets.append(reason_lbl)

        last_wrap_w = [0]

        def _on_card_inner_resize(event: tk.Event) -> None:
            scale = self._get_dpi_scale()
            logical_w = max(260, int(event.width / scale) - 8)
            if abs(logical_w - last_wrap_w[0]) < 12:
                return
            last_wrap_w[0] = logical_w
            max_cols = max(44, int(logical_w / 8.2))
            formatted = _format_dirs_summary(dirs, max_line_cols=max_cols)
            if dirs_lbl.cget("text") != formatted:
                dirs_lbl.configure(text=formatted)
            dirs_lbl.configure(wraplength=logical_w)

        inner.bind("<Configure>", _on_card_inner_resize, add=True)

        self._bind_kb_card_click(
            row_card,
            click_targets,
            lambda kid=task.ima_kb_id: self._open_kb_detail(kid),
        )

    def _rebuild_overview_channels(self, *, force: bool = False) -> None:
        if self._overview_channels_host is None:
            return
        fp = self._compute_overview_channels_fingerprint()
        if not force and fp == self._overview_channels_fp:
            return
        self._overview_channels_fp = fp

        for child in self._overview_channels_host.winfo_children():
            child.destroy()

        p = self._palette
        all_tasks = self._controller.list_kb_tasks()
        enabled_tasks = [t for t in all_tasks if t.enabled]
        daily_counts = self._controller.get_daily_sync_activity()
        if not enabled_tasks:
            empty = self._card(self._overview_channels_host)
            empty.pack(fill=tk.X, pady=(2, 10))
            empty_in = ctk.CTkFrame(empty, fg_color="transparent")
            empty_in.pack(fill=tk.X, padx=20, pady=22)
            msg = (
                "暂无已启用的同步知识库，可前往「知识库」开启同步。"
                if all_tasks
                else "尚未添加知识库，可前往「知识库」绑定本地目录开始同步。"
            )
            ctk.CTkLabel(
                empty_in,
                text=msg,
                font=("Microsoft YaHei UI", 12),
                text_color=p.text_secondary,
                anchor=tk.W,
            ).pack(side=tk.LEFT)
            self._outline_btn(
                empty_in,
                "前往知识库",
                lambda: self._switch_tab("知识库"),
                width=96,
                height=30,
            ).pack(side=tk.RIGHT)
        else:
            for task in enabled_tasks:
                self._render_kb_card(self._overview_channels_host, task, overview_mode=True, show_kb_id=False)

        # 知识库卡片下方：Matrix 风格同步活动热力图（近 53 周每日同步文件数，随主题色联动）
        heatmap = _SyncActivityHeatmapCard(
            self._overview_channels_host,
            daily_counts=daily_counts,
            palette=p,
            dpi_scale=self._get_dpi_scale(),
        )
        heatmap.pack(fill=tk.X, pady=(4, 6))
        self._overview_channels_host.after(30, self._overview_channels_host.refresh_scrollbar_state)

    # ------------------------------------------------------------------
    # Tab 2: 知识库（全部知识库管理、添加新知识库、启停切换、点击进入详情）
    # ------------------------------------------------------------------
    def _build_kbs_tab(self, parent: tk.Misc) -> ctk.CTkFrame:
        p = self._palette
        tab = ctk.CTkFrame(parent, fg_color="transparent")

        top_bar = ctk.CTkFrame(tab, fg_color="transparent")
        top_bar.pack(fill=tk.X, padx=(0, SCROLLBAR_GUTTER), pady=(0, 14))
        ctk.CTkLabel(
            top_bar,
            text="知识库",
            font=("Microsoft YaHei UI", 18, "bold"),
            text_color=p.text_primary,
        ).pack(side=tk.LEFT)
        ctk.CTkLabel(
            top_bar,
            textvariable=self._kbs_count_var,
            font=("Microsoft YaHei UI", 12),
            text_color=p.text_muted,
        ).pack(side=tk.LEFT, padx=(10, 0), pady=(3, 0))
        # 右侧 FlClash 风格工具按钮组：[刷新 | 排序] 胶囊组 + 独立圆形添加按钮
        tools_row = ctk.CTkFrame(top_bar, fg_color="transparent")
        tools_row.pack(side=tk.RIGHT)

        pill_group = ctk.CTkFrame(
            tools_row,
            fg_color=p.btn_bg,
            border_width=1,
            border_color=p.btn_border,
            corner_radius=18,
        )
        pill_group.pack(side=tk.LEFT, padx=(0, 8))

        self._kb_refresh_btn = ctk.CTkButton(
            pill_group,
            text="",
            image=self._toolbar_icons["refresh"],
            width=30,
            height=26,
            corner_radius=13,
            fg_color="transparent",
            hover_color=p.btn_hover,
            cursor="hand2",
            command=self._on_sync_now_all,
        )
        self._kb_refresh_btn.pack(side=tk.LEFT, padx=(9, 2), pady=5)

        self._kb_sort_btn = ctk.CTkButton(
            pill_group,
            text="",
            image=self._toolbar_icons["sort"],
            width=30,
            height=26,
            corner_radius=13,
            fg_color="transparent",
            hover_color=p.btn_hover,
            cursor="hand2",
            command=self._on_open_kb_sort_menu,
        )
        self._kb_sort_btn.pack(side=tk.LEFT, padx=(2, 9), pady=5)

        ctk.CTkButton(
            tools_row,
            text="",
            image=self._toolbar_icons["add_circle"],
            width=36,
            height=36,
            corner_radius=18,
            fg_color=p.btn_bg,
            hover_color=p.btn_hover,
            border_width=1,
            border_color=p.btn_border,
            cursor="hand2",
            command=self._open_init_wizard,
        ).pack(side=tk.LEFT)

        self._kb_manage_host = _AutoHideScrollableFrame(tab, fg_color="transparent")
        self._kb_manage_host.pack(fill=tk.BOTH, expand=True)
        return tab

    def _on_open_kb_sort_menu(self) -> None:
        if self._kb_sort_btn is None:
            return
        pill = self._kb_sort_btn.master
        x = pill.winfo_rootx() + pill.winfo_width()
        y = pill.winfo_rooty() + pill.winfo_height() + 6
        options = [
            ("default", "默认顺序"),
            ("name_asc", "按名称排序（A → Z）"),
            ("name_desc", "按名称倒序（Z → A）"),
            ("last_sync", "按最近同步时间"),
            ("enabled_first", "已启用优先"),
        ]
        items: List[Optional[Tuple[Any, ...]]] = [
            (
                label,
                lambda k=key: self._set_kb_sort_mode(k),
                self._kb_sort_mode == key,
                False,
                "",
                self._kb_sort_mode == key,
            )
            for key, label in options
        ]
        self._show_popup_menu(x, y, items, align_above=False, align_right=True)

    def _set_kb_sort_mode(self, mode: str) -> None:
        if self._kb_sort_mode == mode:
            return
        self._kb_sort_mode = mode
        self._rebuild_kbs_page(force=True)

    def _sorted_kb_tasks(self, tasks: List[Any]) -> List[Any]:
        if self._kb_sort_mode == "name_asc":
            return sorted(tasks, key=lambda t: t.ima_kb_name.lower())
        if self._kb_sort_mode == "name_desc":
            return sorted(tasks, key=lambda t: t.ima_kb_name.lower(), reverse=True)
        if self._kb_sort_mode == "last_sync":
            return sorted(
                tasks,
                key=lambda t: (self._controller.repo.get_kb_last_sync(t.ima_kb_id) or ""),
                reverse=True,
            )
        if self._kb_sort_mode == "enabled_first":
            return sorted(tasks, key=lambda t: (not t.enabled, t.ima_kb_name.lower()))
        return list(tasks)

    def _rebuild_kbs_page(self, *, force: bool = False) -> None:
        if self._kb_manage_host is None:
            return
        fp = (self._kb_sort_mode, self._compute_overview_channels_fingerprint())
        if not force and fp == self._kbs_page_fp:
            return
        self._kbs_page_fp = fp

        for child in self._kb_manage_host.winfo_children():
            child.destroy()

        p = self._palette
        tasks = self._sorted_kb_tasks(self._controller.list_kb_tasks())
        if not tasks:
            empty = self._card(self._kb_manage_host)
            empty.pack(fill=tk.X, pady=4)
            ctk.CTkLabel(
                empty,
                text="暂无知识库，点击右上角「⊕」开始绑定目录。",
                font=("Microsoft YaHei UI", 12),
                text_color=p.text_secondary,
            ).pack(padx=18, pady=28)
            self._kb_manage_host.after(30, self._kb_manage_host.refresh_scrollbar_state)
            return

        for task in tasks:
            self._render_kb_card(self._kb_manage_host, task, overview_mode=False, show_kb_id=False)
        self._kb_manage_host.after(30, self._kb_manage_host.refresh_scrollbar_state)

    # ------------------------------------------------------------------
    # 子视图：知识库详情页（点击总览知识库卡片进入：管理目录、扫描、对齐与移除）
    # ------------------------------------------------------------------
    def _build_kb_detail_tab(self, parent: tk.Misc) -> ctk.CTkFrame:
        tab = ctk.CTkFrame(parent, fg_color="transparent")
        self._kb_detail_host = ctk.CTkFrame(tab, fg_color="transparent")
        self._kb_detail_host.pack(fill=tk.BOTH, expand=True)
        return tab

    def _rebuild_kb_detail(self, *, force: bool = False) -> None:
        if self._kb_detail_host is None or not self._detail_kb_id:
            return
        task = self._controller.config.get_task(self._detail_kb_id)
        if task is None:
            if self._active_tab == "知识库详情":
                self._on_kb_detail_back()
            return

        state, reason = self._controller.get_kb_runtime_state(task.ima_kb_id)
        last_sync = self._controller.repo.get_kb_last_sync(task.ima_kb_id)
        is_init = self._controller.repo.is_kb_initialized(task.ima_kb_id)
        active_files = self._controller.repo.list_active_files(kb_id=task.ima_kb_id)
        total_size_bytes = sum(max(0, int(f.file_size)) for f in active_files)
        dirs = task.normalized_dirs()
        dirs_health = tuple((d, Path(d).is_dir()) for d in dirs)
        return_tab = self._kb_detail_return_tab if self._kb_detail_return_tab in ("概览", "知识库") else "知识库"
        fp = (
            self._palette.mode,
            self._palette.accent_key,
            self._palette.pure_black,
            return_tab,
            task.ima_kb_id,
            task.ima_kb_name,
            dirs_health,
            task.enabled,
            state,
            reason,
            is_init,
            len(active_files),
            total_size_bytes,
            last_sync,
        )
        if not force and fp == self._kb_detail_fp:
            self._refresh_kb_detail_files_view()
            self._refresh_kb_detail_logs_view()
            return
        self._kb_detail_fp = fp
        self._kb_detail_refresh_btn = None
        self._kb_detail_more_btn = None
        self._kb_detail_subtab_btns = {}
        self._kb_detail_subtab_frames = {}
        self._kb_detail_overview_scroll = None
        self._kb_detail_files_wrap = None
        self._kb_detail_files_list_host = None
        self._kb_detail_bulk_bar = None
        self._kb_detail_logs_host = None
        self._kb_detail_log_level_btns = {}
        self._kb_detail_logs_fp = None
        self._kb_detail_filter_btns = {}
        self._kb_detail_visible_filter_order = ()
        self._kb_detail_row_widgets = {}
        self._kb_detail_files_fp = None

        for child in self._kb_detail_host.winfo_children():
            child.destroy()

        p = self._palette
        t = DesignTokens
        badge_text, badge_bg, badge_border, badge_fg = self._status_badge_spec(state)

        # 固定顶部标题栏：轻量可点击面包屑（知识库 / 名称）+ 状态胶囊 + 右侧纯图标工具组
        top_bar = ctk.CTkFrame(self._kb_detail_host, fg_color="transparent")
        top_bar.pack(fill=tk.X, padx=(0, SCROLLBAR_GUTTER), pady=(0, 10))

        crumb_lbl = ctk.CTkLabel(
            top_bar,
            text=return_tab,
            font=("Microsoft YaHei UI", 18),
            text_color=p.text_muted,
            cursor="hand2",
        )
        crumb_lbl.pack(side=tk.LEFT)
        crumb_lbl.bind("<Enter>", lambda _e: crumb_lbl.configure(text_color=p.text_primary))
        crumb_lbl.bind("<Leave>", lambda _e: crumb_lbl.configure(text_color=p.text_muted))
        crumb_lbl.bind("<Button-1>", lambda _e: self._on_kb_detail_back())

        ctk.CTkLabel(
            top_bar,
            text="/",
            font=("Microsoft YaHei UI", 16),
            text_color=p.text_muted,
        ).pack(side=tk.LEFT, padx=8, pady=(1, 0))

        ctk.CTkLabel(
            top_bar,
            text=task.ima_kb_name,
            font=t.FONT_PAGE_TITLE,
            text_color=p.text_primary,
        ).pack(side=tk.LEFT)

        status_badge = ctk.CTkFrame(
            top_bar,
            fg_color=badge_bg,
            border_width=1,
            border_color=badge_border,
            corner_radius=10,
        )
        status_badge.pack(side=tk.LEFT, padx=(10, 0))
        ctk.CTkLabel(
            status_badge,
            text=badge_text,
            height=18,
            font=t.FONT_BADGE,
            text_color=badge_fg,
        ).pack(padx=8, pady=2)

        # 右侧动作区：滑动开关 + FlClash 胶囊工具组 [刷新 | 更多(⋮)]（纯图标零文字，与知识库页视觉统一）
        right_acts = ctk.CTkFrame(top_bar, fg_color="transparent")
        right_acts.pack(side=tk.RIGHT)

        self._create_toggle_switch(
            right_acts,
            task.enabled,
            lambda kid=task.ima_kb_id, target=(not task.enabled): self._on_toggle_kb_enabled(kid, target),
        ).pack(side=tk.LEFT, padx=(0, 10))

        detail_pill_group = ctk.CTkFrame(
            right_acts,
            fg_color=p.btn_bg,
            border_width=1,
            border_color=p.btn_border,
            corner_radius=18,
        )
        detail_pill_group.pack(side=tk.LEFT)

        self._kb_detail_refresh_btn = ctk.CTkButton(
            detail_pill_group,
            text="",
            image=self._toolbar_icons["refresh"],
            width=30,
            height=26,
            corner_radius=13,
            fg_color=p.accent_soft_bg if self._busy else "transparent",
            hover_color=p.btn_hover,
            cursor="hand2",
            command=lambda kid=task.ima_kb_id: self._on_sync_now(kid),
        )
        self._kb_detail_refresh_btn.pack(side=tk.LEFT, padx=(9, 2), pady=5)

        self._kb_detail_more_btn = ctk.CTkButton(
            detail_pill_group,
            text="",
            image=self._toolbar_icons["more_vert"],
            width=30,
            height=26,
            corner_radius=13,
            fg_color="transparent",
            hover_color=p.btn_hover,
            cursor="hand2",
            command=lambda kid=task.ima_kb_id, kname=task.ima_kb_name, ds=list(dirs): self._on_open_kb_detail_more_menu(
                kid, kname, ds
            ),
        )
        self._kb_detail_more_btn.pack(side=tk.LEFT, padx=(2, 9), pady=5)

        # 详情页内部分段子导航（GitHub / Vercel / Linear 风格：概览 / 文件 / 动态，各子页独占全高单滚动）
        subtab_bar = ctk.CTkFrame(self._kb_detail_host, fg_color="transparent")
        subtab_bar.pack(fill=tk.X, padx=(0, SCROLLBAR_GUTTER), pady=(0, 12))
        subtab_specs: List[Tuple[str, str]] = [
            ("overview", "概览"),
            ("files", f"文件 {len(active_files)}"),
            ("logs", "动态"),
        ]
        for key, label in subtab_specs:
            btn = ctk.CTkButton(
                subtab_bar,
                text=f"  {label}  ",
                width=24,
                height=30,
                corner_radius=t.R_CONTROL,
                fg_color="transparent",
                hover_color=p.nav_hover,
                text_color=p.text_secondary,
                border_width=0,
                font=t.FONT_BODY,
                cursor="hand2",
                command=lambda k=key: self._switch_kb_detail_subtab(k),
            )
            btn.pack(side=tk.LEFT, padx=(0, 6))
            self._kb_detail_subtab_btns[key] = btn

        subtab_host = ctk.CTkFrame(self._kb_detail_host, fg_color="transparent")
        subtab_host.pack(fill=tk.BOTH, expand=True)

        # ── 子页 1：概览（知识库信息 + 绑定本地目录 + 管理）────────────────────
        overview_tab = ctk.CTkFrame(subtab_host, fg_color="transparent")
        self._kb_detail_subtab_frames["overview"] = overview_tab

        scroll = _AutoHideScrollableFrame(overview_tab, fg_color="transparent")
        scroll.pack(fill=tk.BOTH, expand=True)
        self._kb_detail_overview_scroll = scroll

        if reason and reason != "用户手动暂停":
            alert = ctk.CTkFrame(
                scroll,
                fg_color=p.pill_red_bg,
                corner_radius=t.R_CONTROL,
                border_width=1,
                border_color=p.pill_red_border,
            )
            alert.pack(fill=tk.X, pady=(0, 12))
            ctk.CTkLabel(
                alert,
                text=f"⚠ {reason}",
                font=t.FONT_BODY,
                text_color=p.pill_red_fg,
                anchor=tk.W,
                justify=tk.LEFT,
                wraplength=780,
            ).pack(fill=tk.X, padx=14, pady=9)

        # 区块 1：知识库基本信息（ID 复制、初始化态、已纳管体量、最近同步与单向策略）
        self._section_label(scroll, "知识库信息", top_pad=0)
        info_card = self._card(scroll)
        info_card.pack(fill=tk.X, pady=(0, 4))
        info_in = ctk.CTkFrame(info_card, fg_color="transparent")
        info_in.pack(fill=tk.X, padx=18, pady=12)

        def _copy_kb_id(btn: ctk.CTkButton) -> None:
            try:
                self._root.clipboard_clear()
                self._root.clipboard_append(task.ima_kb_id)
                self._set_status_bar(f"已复制知识库 ID：{task.ima_kb_id}")
                btn.configure(text="已复制")
                self._root.after(1500, lambda: btn.winfo_exists() and btn.configure(text="复制 ID"))
            except Exception:
                pass

        _, r_id = self._setting_list_row(info_in, "知识库 ID", task.ima_kb_id)
        copy_id_btn = self._row_action_btn(r_id, "复制 ID", lambda: None)
        copy_id_btn.configure(command=lambda b=copy_id_btn: _copy_kb_id(b))
        copy_id_btn.pack(side=tk.LEFT)

        self._divider(info_in, pady=(8, 8))

        init_desc = "已完成初始化对齐" if is_init else "尚未初始化对齐（建议先执行初始化对齐）"
        runtime_desc = f"{state}  ·  {init_desc}"
        _, r_state = self._setting_list_row(info_in, "同步与初始化状态", runtime_desc)
        ctk.CTkLabel(
            r_state,
            text=f"最近同步 {_format_local_time(last_sync)}",
            font=t.FONT_CAPTION,
            text_color=p.text_muted,
        ).pack(side=tk.LEFT)

        self._divider(info_in, pady=(8, 8))

        tracked_summary = f"共纳管 {len(active_files)} 个文档（总计 {_format_file_size(total_size_bytes)}）"
        self._setting_list_row(
            info_in,
            "同步方向与体量",
            f"本地目录 → 腾讯 IMA（单向镜像，绝不反向修改本地文件）  ·  {tracked_summary}",
            with_right=False,
        )

        # 区块 2：绑定本地目录卡片（对标 macOS Settings / Linear 分组列表：安静标题 + 卡片底部内置添加行）
        self._section_label(scroll, f"绑定本地目录 · {len(dirs)}")
        dir_card = self._card(scroll)
        dir_card.pack(fill=tk.X, pady=(0, 4))
        d_in = ctk.CTkFrame(dir_card, fg_color="transparent")
        d_in.pack(fill=tk.X, padx=12, pady=12)

        if not dirs:
            ctk.CTkLabel(
                d_in,
                text="尚未绑定本地目录，点击下方添加需要同步的文件夹。",
                font=t.FONT_CAPTION,
                text_color=p.text_muted,
                anchor=tk.W,
            ).pack(fill=tk.X, padx=6, pady=(2, 4))
        else:
            for idx, (d, exists_ok) in enumerate(dirs_health):
                d_row = ctk.CTkFrame(d_in, fg_color="transparent")
                d_row.pack(fill=tk.X, padx=6, pady=2)

                d_acts = ctk.CTkFrame(d_row, fg_color="transparent")
                d_acts.pack(side=tk.RIGHT, anchor=tk.CENTER, padx=(12, 0))
                self._row_action_btn(
                    d_acts,
                    "打开",
                    lambda path_str=d: self._open_path(Path(path_str)),
                ).pack(side=tk.LEFT, padx=(0, 6))
                ctk.CTkButton(
                    d_acts,
                    text="  移除  ",
                    width=24,
                    height=26,
                    corner_radius=8,
                    fg_color=p.btn_bg,
                    hover_color=p.btn_hover,
                    text_color=p.accent_red,
                    border_width=1,
                    border_color=p.btn_border,
                    font=t.FONT_CAPTION,
                    cursor="hand2",
                    command=lambda kid=task.ima_kb_id, path_str=d: self._on_remove_dir_from_kb(kid, path_str),
                ).pack(side=tk.LEFT)

                d_left = ctk.CTkFrame(d_row, fg_color="transparent")
                d_left.pack(side=tk.LEFT, fill=tk.X, expand=True)
                ctk.CTkLabel(
                    d_left,
                    text=d,
                    font=t.FONT_MONO,
                    text_color=p.text_primary,
                    anchor=tk.W,
                ).pack(anchor=tk.W)
                ctk.CTkLabel(
                    d_left,
                    text="● 本地目录在线可访问" if exists_ok else "⚠ 目录不存在或已离线，请检查磁盘/云盘挂载",
                    font=t.FONT_CAPTION,
                    text_color=p.text_muted if exists_ok else p.accent_red,
                    anchor=tk.W,
                ).pack(anchor=tk.W, pady=(2, 0))

                if idx < len(dirs_health) - 1:
                    ctk.CTkFrame(d_in, height=1, corner_radius=0, fg_color=p.divider).pack(fill=tk.X, padx=6, pady=(8, 8))

        ctk.CTkFrame(d_in, height=1, corner_radius=0, fg_color=p.divider).pack(fill=tk.X, padx=6, pady=(8, 6))
        add_dir_row = ctk.CTkFrame(d_in, fg_color="transparent", corner_radius=8, cursor="hand2")
        add_dir_row.pack(fill=tk.X)
        add_dir_lbl = ctk.CTkLabel(
            add_dir_row,
            text="+  添加本地目录",
            font=t.FONT_BODY,
            text_color=p.accent_soft_fg,
            anchor=tk.W,
            cursor="hand2",
        )
        add_dir_lbl.pack(fill=tk.X, padx=6, pady=6)

        def _add_dir_enter(_e: tk.Event) -> None:
            add_dir_row.configure(fg_color=p.kpi_hover_bg)

        def _add_dir_leave(_e: tk.Event) -> None:
            try:
                px, py = add_dir_row.winfo_pointerxy()
                rx, ry = add_dir_row.winfo_rootx(), add_dir_row.winfo_rooty()
                if rx <= px < rx + add_dir_row.winfo_width() and ry <= py < ry + add_dir_row.winfo_height():
                    return
            except Exception:
                pass
            add_dir_row.configure(fg_color="transparent")

        for w in (add_dir_row, add_dir_lbl):
            w.bind("<Enter>", _add_dir_enter)
            w.bind("<Leave>", _add_dir_leave)
            w.bind("<Button-1>", lambda _e, kid=task.ima_kb_id: self._on_add_dir_to_kb(kid))

        # 区块 3：管理（低频维护与移除操作沉底，配完整说明防止误触）
        self._section_label(scroll, "管理")
        manage_card = self._card(scroll)
        manage_card.pack(fill=tk.X, pady=(0, 8))
        m_in = ctk.CTkFrame(manage_card, fg_color="transparent")
        m_in.pack(fill=tk.X, padx=18, pady=12)

        _, r_init = self._setting_list_row(
            m_in,
            "重新初始化对齐",
            "重新比对本地目录与 IMA 云端文档，重建该知识库的同步基线",
        )
        self._row_action_btn(
            r_init,
            "重新对齐",
            lambda kid=task.ima_kb_id, ds=list(dirs): self._open_init_wizard(preset_kb_id=kid, preset_dirs=ds),
        ).pack(side=tk.LEFT)

        self._divider(m_in, pady=(8, 8))

        _, r_rm = self._setting_list_row(
            m_in,
            "移除知识库",
            "仅停止监控并移除同步配置，绝不会删除本地文件或 IMA 云端文件",
        )
        ctk.CTkButton(
            r_rm,
            text="  移除  ",
            width=24,
            height=26,
            corner_radius=8,
            fg_color=p.btn_bg,
            hover_color=p.btn_hover,
            text_color=p.accent_red,
            border_width=1,
            border_color=p.btn_border,
            font=t.FONT_CAPTION,
            cursor="hand2",
            command=lambda kid=task.ima_kb_id, kname=task.ima_kb_name: self._on_remove_kb_task(kid, kname),
        ).pack(side=tk.LEFT)

        # ── 子页 2：文件（独占全屏高度的单滚动列表，与「同步」页一致，彻底避免嵌套滚动）────
        files_tab = ctk.CTkFrame(subtab_host, fg_color="transparent")
        self._kb_detail_subtab_frames["files"] = files_tab

        files_card = self._card(files_tab)
        files_card.pack(fill=tk.BOTH, expand=True, padx=(0, SCROLLBAR_GUTTER))
        f_in = ctk.CTkFrame(files_card, fg_color="transparent")
        f_in.pack(fill=tk.BOTH, expand=True, padx=(16, 4), pady=14)

        detail_pills_bar = ctk.CTkFrame(f_in, fg_color="transparent")
        detail_pills_bar.pack(fill=tk.X, padx=(0, 12), pady=(0, 10))
        for filter_key, label in FILE_FILTER_TABS:
            btn = ctk.CTkButton(
                detail_pills_bar,
                text=f" {label} 0 ",
                width=24,
                height=28,
                corner_radius=14,
                fg_color=p.btn_bg,
                hover_color=p.btn_hover,
                text_color=p.text_secondary,
                border_width=1,
                border_color=p.btn_border,
                font=t.FONT_CAPTION,
                cursor="hand2",
                command=lambda fk=filter_key: self._on_kb_detail_file_filter_changed(fk),
            )
            self._kb_detail_filter_btns[filter_key] = btn

        ctk.CTkFrame(f_in, height=1, corner_radius=0, fg_color=p.divider).pack(fill=tk.X, padx=(0, 12), pady=(0, 6))

        self._kb_detail_bulk_bar = ctk.CTkFrame(
            f_in,
            height=0,
            fg_color=p.input_bg,
            corner_radius=t.R_CONTROL,
            border_width=1,
            border_color=p.accent_soft_border,
        )

        self._kb_detail_files_wrap = ctk.CTkFrame(f_in, fg_color="transparent")
        self._kb_detail_files_wrap.pack(fill=tk.BOTH, expand=True)
        self._kb_detail_files_list_host = _AutoHideScrollableFrame(
            self._kb_detail_files_wrap,
            gutter_right=14,
            scrollbar_width=10,
            fg_color="transparent",
        )
        self._kb_detail_files_list_host.pack(fill=tk.BOTH, expand=True)

        # ── 子页 3：动态（独占全屏高度的同步历史记录 + Info/Warn/Error 级别筛选）──────
        logs_tab = ctk.CTkFrame(subtab_host, fg_color="transparent")
        self._kb_detail_subtab_frames["logs"] = logs_tab

        log_card = self._card(logs_tab)
        log_card.pack(fill=tk.BOTH, expand=True, padx=(0, SCROLLBAR_GUTTER))
        lg_in = ctk.CTkFrame(log_card, fg_color="transparent")
        lg_in.pack(fill=tk.BOTH, expand=True, padx=(16, 4), pady=14)

        log_pills_bar = ctk.CTkFrame(lg_in, fg_color="transparent")
        log_pills_bar.pack(fill=tk.X, padx=(0, 12), pady=(0, 10))
        for lvl_key, lvl_label in LOG_LEVEL_TABS:
            btn = ctk.CTkButton(
                log_pills_bar,
                text=f" {lvl_label} 0 ",
                width=24,
                height=28,
                corner_radius=14,
                fg_color=p.btn_bg,
                hover_color=p.btn_hover,
                text_color=p.text_secondary,
                border_width=1,
                border_color=p.btn_border,
                font=t.FONT_CAPTION,
                cursor="hand2",
                command=lambda lk=lvl_key: self._on_kb_detail_log_level_changed(lk),
            )
            btn.pack(side=tk.LEFT, padx=(0, 6))
            self._kb_detail_log_level_btns[lvl_key] = btn

        ctk.CTkFrame(lg_in, height=1, corner_radius=0, fg_color=p.divider).pack(fill=tk.X, padx=(0, 12), pady=(0, 6))

        self._kb_detail_logs_host = _AutoHideScrollableFrame(
            lg_in,
            gutter_right=14,
            scrollbar_width=10,
            fg_color="transparent",
        )
        self._kb_detail_logs_host.pack(fill=tk.BOTH, expand=True)

        self._refresh_kb_detail_files_view(force=True)
        self._refresh_kb_detail_logs_view(force=True)
        self._switch_kb_detail_subtab(self._kb_detail_subtab)

    def _on_kb_detail_log_level_changed(self, level: str) -> None:
        if self._kb_detail_log_level == level:
            return
        self._kb_detail_log_level = level
        self._refresh_kb_detail_logs_view(force=True)

    def _refresh_kb_detail_logs_view(self, *, force: bool = False) -> None:
        if not self._detail_kb_id or self._kb_detail_logs_host is None:
            return
        try:
            if not self._kb_detail_logs_host.winfo_exists():
                return
        except Exception:
            return

        kb_id = self._detail_kb_id
        all_logs = self._controller.list_logs(limit=100, kb_id=kb_id)
        counts = self._count_log_levels(all_logs)
        self._sync_log_level_pill_bar(self._kb_detail_log_level_btns, self._kb_detail_log_level, counts)

        if self._kb_detail_log_level == LOG_LEVEL_ALL:
            visible_logs = all_logs
        else:
            visible_logs = [lg for lg in all_logs if _classify_log_level(lg.result) == self._kb_detail_log_level]

        p = self._palette
        fp = (
            p.mode,
            p.accent_key,
            p.pure_black,
            kb_id,
            self._kb_detail_log_level,
            tuple((lg.id, lg.created_at, lg.action, lg.result, lg.file_name, lg.detail) for lg in visible_logs),
        )
        if not force and fp == self._kb_detail_logs_fp:
            return
        self._kb_detail_logs_fp = fp

        host = self._kb_detail_logs_host
        for child in host.winfo_children():
            child.destroy()

        if not visible_logs:
            ctk.CTkLabel(
                host,
                text="当前筛选条件下暂无同步记录。",
                font=DesignTokens.FONT_BODY,
                text_color=p.text_muted,
            ).pack(pady=36)
        else:
            for idx, lg in enumerate(visible_logs):
                self._render_log_row(
                    host,
                    lg,
                    show_kb_tag=False,
                    show_divider=(idx < len(visible_logs) - 1),
                )
        host.after(30, host.refresh_scrollbar_state)

    def _switch_kb_detail_subtab(self, subtab_key: str) -> None:
        if subtab_key not in self._kb_detail_subtab_frames:
            subtab_key = "overview"
        self._kb_detail_subtab = subtab_key
        p = self._palette
        t = DesignTokens
        for key, frame in self._kb_detail_subtab_frames.items():
            if key == subtab_key:
                frame.pack(fill=tk.BOTH, expand=True)
            else:
                frame.pack_forget()
        for key, btn in self._kb_detail_subtab_btns.items():
            is_active = key == subtab_key
            btn.configure(
                fg_color=p.accent_soft_bg if is_active else "transparent",
                hover_color=p.accent_soft_bg if is_active else p.nav_hover,
                text_color=p.accent_soft_fg if is_active else p.text_secondary,
                border_width=1 if is_active else 0,
                border_color=p.accent_soft_border if is_active else p.bg,
                font=t.FONT_BODY_BOLD if is_active else t.FONT_BODY,
            )
        target_scroll = (
            self._kb_detail_overview_scroll
            if subtab_key == "overview"
            else (self._kb_detail_files_list_host if subtab_key == "files" else self._kb_detail_logs_host)
        )
        if target_scroll is not None:
            target_scroll.after(30, target_scroll.refresh_scrollbar_state)

    def _on_open_kb_detail_more_menu(self, kb_id: str, kb_name: str, dirs: List[str]) -> None:
        if self._kb_detail_more_btn is None:
            return
        pill = self._kb_detail_more_btn.master
        x = pill.winfo_rootx() + pill.winfo_width()
        y = pill.winfo_rooty() + pill.winfo_height() + 6
        items: List[Optional[Tuple[Any, ...]]] = [
            ("添加本地目录", lambda kid=kb_id: self._on_add_dir_to_kb(kid), False, False, "folder_plus", False),
            (
                "重新初始化对齐",
                lambda kid=kb_id, ds=list(dirs): self._open_init_wizard(preset_kb_id=kid, preset_dirs=ds),
                False,
                False,
                "align",
                False,
            ),
            None,
            ("移除知识库", lambda kid=kb_id, kname=kb_name: self._on_remove_kb_task(kid, kname), False, True, "trash", False),
        ]
        self._show_popup_menu(x, y, items, align_above=False, align_right=True)

    def _on_kb_detail_file_filter_changed(self, status_filter: str) -> None:
        if self._kb_detail_file_filter == status_filter:
            return
        self._kb_detail_file_filter = status_filter
        self._kb_detail_files_limit = FILES_PAGE_SIZE
        self._kb_detail_selected_uids.clear()
        self._refresh_kb_detail_files_view(force=True)

    def _on_load_more_kb_detail_files(self, *, show_all: bool = False) -> None:
        if show_all:
            self._kb_detail_files_limit = 100000
        else:
            self._kb_detail_files_limit += FILES_PAGE_SIZE
        self._refresh_kb_detail_files_view(force=True)

    def _kb_detail_selected_records(self) -> List[Any]:
        if self._kb_detail_file_filter in (FILE_FILTER_REMOTE_ONLY, FILE_FILTER_UNSUPPORTED):
            return []
        records = []
        for uid in self._kb_detail_visible_uids:
            if uid in self._kb_detail_selected_uids:
                rec = self._controller.repo.get_file(uid)
                if rec is not None:
                    records.append(rec)
        return records

    def _apply_kb_detail_row_selection_style(self, file_uid: str) -> None:
        self._apply_row_selection_style_in(file_uid, self._kb_detail_row_widgets, self._kb_detail_selected_uids)

    def _toggle_kb_detail_file_selection(self, file_uid: str) -> None:
        if file_uid in self._kb_detail_selected_uids:
            self._kb_detail_selected_uids.discard(file_uid)
        else:
            self._kb_detail_selected_uids.add(file_uid)
        self._apply_kb_detail_row_selection_style(file_uid)
        self._update_kb_detail_bulk_bar()

    def _select_all_kb_detail_files(self) -> None:
        self._kb_detail_selected_uids.update(self._kb_detail_visible_uids)
        for uid in self._kb_detail_visible_uids:
            self._apply_kb_detail_row_selection_style(uid)
        self._update_kb_detail_bulk_bar()

    def _clear_kb_detail_selection(self) -> None:
        prev = list(self._kb_detail_selected_uids)
        self._kb_detail_selected_uids.clear()
        for uid in prev:
            self._apply_kb_detail_row_selection_style(uid)
        self._update_kb_detail_bulk_bar()

    def _update_kb_detail_bulk_bar(self) -> None:
        if self._kb_detail_bulk_bar is None or self._kb_detail_files_list_host is None:
            return
        records = self._kb_detail_selected_records()
        if not records or self._kb_detail_file_filter in (FILE_FILTER_REMOTE_ONLY, FILE_FILTER_UNSUPPORTED):
            self._kb_detail_bulk_bar.pack_forget()
            return
        self._render_bulk_bar_contents(
            self._kb_detail_bulk_bar,
            records,
            visible_count=len(self._kb_detail_visible_uids),
            on_select_all=self._select_all_kb_detail_files,
            on_clear=self._clear_kb_detail_selection,
        )
        if not self._kb_detail_bulk_bar.winfo_manager():
            pack_kw: Dict[str, Any] = {"side": tk.BOTTOM, "fill": tk.X, "padx": (0, 12), "pady": (8, 0)}
            if self._kb_detail_files_wrap is not None and self._kb_detail_files_wrap.winfo_manager():
                pack_kw["before"] = self._kb_detail_files_wrap
            self._kb_detail_bulk_bar.pack(**pack_kw)

    def _refresh_kb_detail_files_view(self, *, force: bool = False) -> None:
        if not self._detail_kb_id or self._kb_detail_files_list_host is None:
            return
        try:
            if not self._kb_detail_files_list_host.winfo_exists():
                return
        except Exception:
            return

        kb_id = self._detail_kb_id
        counts = self._controller.get_file_filter_counts(kb_id, allow_sync_scan=False)
        self._warmup_skipped_counts_async([kb_id])
        self._kb_detail_visible_filter_order = self._sync_filter_pill_bar(
            self._kb_detail_filter_btns,
            self._kb_detail_visible_filter_order,
            self._kb_detail_file_filter,
            counts,
        )
        files_tab_btn = self._kb_detail_subtab_btns.get("files")
        if files_tab_btn is not None:
            try:
                if files_tab_btn.winfo_exists():
                    files_tab_btn.configure(text=f"  文件 {counts.get(FILE_FILTER_ALL, 0)}  ")
            except Exception:
                pass

        host = self._kb_detail_files_list_host
        p = self._palette

        if self._kb_detail_file_filter == FILE_FILTER_UNSUPPORTED:
            items = self._controller.list_unsupported_items(kb_id, allow_sync_scan=False)
            total_cnt = len(items)
            visible_items = items[: self._kb_detail_files_limit]
            fp = (
                "unsupported",
                p.mode,
                p.accent_key,
                p.pure_black,
                kb_id,
                self._kb_detail_files_limit,
                tuple(
                    (it["abs_path"], it["rel_path"], it["kind"], it["file_size"])
                    for it in visible_items
                ),
                total_cnt,
            )
            if not force and fp == self._kb_detail_files_fp:
                return
            self._kb_detail_files_fp = fp
            self._kb_detail_selected_uids.clear()
            self._kb_detail_visible_uids = []
            self._kb_detail_row_widgets = {}
            for child in host.winfo_children():
                child.destroy()

            if not visible_items:
                ctk.CTkLabel(
                    host,
                    text="当前目录下暂无不支持格式或压缩包文件。",
                    font=DesignTokens.FONT_BODY,
                    text_color=p.text_muted,
                ).pack(pady=36)
            else:
                for idx, it in enumerate(visible_items):
                    self._render_unsupported_row(
                        host,
                        it,
                        show_kb_tag=False,
                        show_divider=(idx < len(visible_items) - 1),
                    )
                if total_cnt > len(visible_items):
                    more_row = ctk.CTkFrame(host, fg_color="transparent")
                    more_row.pack(fill=tk.X, pady=(10, 6))
                    self._outline_btn(
                        more_row,
                        f"加载更多（已显示 {len(visible_items)} / 共 {total_cnt} 项）",
                        lambda: self._on_load_more_kb_detail_files(show_all=False),
                        width=230,
                        height=30,
                    ).pack(side=tk.LEFT)
            self._update_kb_detail_bulk_bar()
            host.after(30, host.refresh_scrollbar_state)
            return

        if self._kb_detail_file_filter == FILE_FILTER_REMOTE_ONLY:
            items = self._controller.list_remote_only_items(kb_id)
            total_cnt = len(items)
            visible_items = items[: self._kb_detail_files_limit]
            fp = (
                "remote",
                p.mode,
                p.accent_key,
                p.pure_black,
                kb_id,
                self._kb_detail_files_limit,
                tuple(
                    (it.get("remote_rel_dir", ""), it.get("normalized_title", ""), it.get("media_id", ""))
                    for it in visible_items
                ),
                total_cnt,
            )
            if not force and fp == self._kb_detail_files_fp:
                return
            self._kb_detail_files_fp = fp
            self._kb_detail_selected_uids.clear()
            self._kb_detail_visible_uids = []
            self._kb_detail_row_widgets = {}
            for child in host.winfo_children():
                child.destroy()

            if not visible_items:
                ctk.CTkLabel(
                    host,
                    text="当前筛选条件下暂无仅云端文件。",
                    font=DesignTokens.FONT_BODY,
                    text_color=p.text_muted,
                ).pack(pady=36)
            else:
                for idx, it in enumerate(visible_items):
                    self._render_remote_only_row(
                        host,
                        it,
                        show_kb_tag=False,
                        show_divider=(idx < len(visible_items) - 1),
                    )
                if total_cnt > len(visible_items):
                    more_row = ctk.CTkFrame(host, fg_color="transparent")
                    more_row.pack(fill=tk.X, pady=(10, 6))
                    self._outline_btn(
                        more_row,
                        f"加载更多（已显示 {len(visible_items)} / 共 {total_cnt} 项）",
                        lambda: self._on_load_more_kb_detail_files(show_all=False),
                        width=230,
                        height=30,
                    ).pack(side=tk.LEFT)
            self._update_kb_detail_bulk_bar()
            host.after(30, host.refresh_scrollbar_state)
            return

        all_records = self._controller.list_files_by_filter(self._kb_detail_file_filter, kb_id)
        total_cnt = len(all_records)
        visible_records = all_records[: self._kb_detail_files_limit]
        fp = (
            "local",
            p.mode,
            p.accent_key,
            p.pure_black,
            kb_id,
            self._kb_detail_file_filter,
            self._kb_detail_files_limit,
            total_cnt,
            tuple(
                (
                    r.file_uid,
                    r.sync_status.value,
                    r.rel_path,
                    r.pending_action,
                    r.last_error,
                    r.file_size,
                    r.ima_media_id,
                    r.last_sync_at,
                )
                for r in visible_records
            ),
        )
        if not force and fp == self._kb_detail_files_fp:
            return
        self._kb_detail_files_fp = fp

        self._kb_detail_visible_uids = [r.file_uid for r in visible_records]
        self._kb_detail_selected_uids.intersection_update(set(self._kb_detail_visible_uids))
        self._kb_detail_row_widgets = {}

        for child in host.winfo_children():
            child.destroy()

        if not visible_records:
            ctk.CTkLabel(
                host,
                text="当前筛选条件下暂无文件。",
                font=DesignTokens.FONT_BODY,
                text_color=p.text_muted,
            ).pack(pady=36)
        else:
            for idx, rec in enumerate(visible_records):
                self._render_file_row(
                    host,
                    rec,
                    show_kb_tag=False,
                    show_divider=(idx < len(visible_records) - 1),
                    selected_uids=self._kb_detail_selected_uids,
                    row_widgets=self._kb_detail_row_widgets,
                    on_toggle_select=self._toggle_kb_detail_file_selection,
                    on_right_click=lambda e, r=rec: self._on_file_row_right_click(
                        e,
                        r,
                        selected_uids=self._kb_detail_selected_uids,
                        selected_records_fn=self._kb_detail_selected_records,
                    ),
                )
            if total_cnt > len(visible_records):
                more_row = ctk.CTkFrame(host, fg_color="transparent")
                more_row.pack(fill=tk.X, pady=(10, 6))
                self._outline_btn(
                    more_row,
                    f"加载更多（已显示 {len(visible_records)} / 共 {total_cnt} 项）",
                    lambda: self._on_load_more_kb_detail_files(show_all=False),
                    width=230,
                    height=30,
                ).pack(side=tk.LEFT, padx=(0, 8))
                if total_cnt <= 200:
                    self._outline_btn(
                        more_row,
                        "显示全部",
                        lambda: self._on_load_more_kb_detail_files(show_all=True),
                        width=88,
                        height=30,
                    ).pack(side=tk.LEFT)

        self._update_kb_detail_bulk_bar()
        host.after(30, host.refresh_scrollbar_state)

    def _jump_to_files(self, kb_id: str, status_filter: str = FILE_FILTER_ALL) -> None:
        if self._active_tab in ("概览", "知识库", "知识库详情"):
            self._files_return_tab = self._active_tab
        self._filter_kb_id = kb_id
        self._file_status_filter = status_filter
        self._files_visible_limit = FILES_PAGE_SIZE
        self._selected_file_uids.clear()
        self._switch_tab("同步")
        self._refresh_all()

    def _on_files_back(self) -> None:
        if (
            self._files_return_tab == "知识库详情"
            and self._detail_kb_id
            and self._controller.config.get_task(self._detail_kb_id) is not None
        ):
            self._ensure_tab_built("知识库详情")
            self._rebuild_kb_detail(force=True)
            self._switch_tab("知识库详情")
        elif self._files_return_tab == "知识库":
            self._switch_tab("知识库")
        else:
            self._switch_tab("概览")

    # ------------------------------------------------------------------
    # Tab 3: 同步详情（各知识库文件同步明细、筛选与手动核对）
    # ------------------------------------------------------------------
    def _build_files_tab(self, parent: tk.Misc) -> ctk.CTkFrame:
        p = self._palette
        tab = ctk.CTkFrame(parent, fg_color="transparent")

        # 顶部标题、知识库范围胶囊与 FlClash 风格圆形刷新按钮（左侧边栏直切，无需返回按钮）
        top_bar = ctk.CTkFrame(tab, fg_color="transparent")
        top_bar.pack(fill=tk.X, padx=(0, SCROLLBAR_GUTTER), pady=(0, 14))
        ctk.CTkLabel(
            top_bar,
            text="同步",
            font=DesignTokens.FONT_PAGE_TITLE,
            text_color=p.text_primary,
        ).pack(side=tk.LEFT)
        self._files_kb_pills_host = ctk.CTkFrame(top_bar, fg_color="transparent")
        self._files_kb_pills_host.pack(side=tk.LEFT, padx=(14, 0))
        self._files_refresh_btn = ctk.CTkButton(
            top_bar,
            text="",
            image=self._toolbar_icons["refresh"],
            width=36,
            height=36,
            corner_radius=DesignTokens.R_TOOLBAR,
            fg_color=p.btn_bg,
            hover_color=p.btn_hover,
            border_width=1,
            border_color=p.btn_border,
            cursor="hand2",
            command=self._on_reconcile_filtered,
        )
        self._files_refresh_btn.pack(side=tk.RIGHT)

        card = self._card(tab)
        card.pack(fill=tk.BOTH, expand=True, padx=(0, SCROLLBAR_GUTTER))
        inner = ctk.CTkFrame(card, fg_color="transparent")
        inner.pack(fill=tk.BOTH, expand=True, padx=(16, 4), pady=14)

        # 第 2 行：带数量的状态筛选胶囊条（「全部 / 已同步」常驻，其余按需展示）
        pills_bar = ctk.CTkFrame(inner, fg_color="transparent")
        pills_bar.pack(fill=tk.X, padx=(0, 12), pady=(0, 10))
        for filter_key, label in FILE_FILTER_TABS:
            btn = ctk.CTkButton(
                pills_bar,
                text=f" {label} 0 ",
                width=24,
                height=28,
                corner_radius=14,
                fg_color=p.btn_bg,
                hover_color=p.btn_hover,
                text_color=p.text_secondary,
                border_width=1,
                border_color=p.btn_border,
                font=DesignTokens.FONT_CAPTION,
                cursor="hand2",
                command=lambda fk=filter_key: self._on_file_status_filter_changed(fk),
            )
            self._status_filter_btns[filter_key] = btn

        # 1px 极细分割线分隔状态筛选栏与文件列表区
        ctk.CTkFrame(inner, height=1, corner_radius=0, fg_color=p.divider).pack(fill=tk.X, padx=(0, 12), pady=(0, 6))

        # 底部轻量批处理栏（仅选中文件时在列表底部浮现，绝不顶动上方文件行）
        self._files_bulk_bar = ctk.CTkFrame(
            inner,
            height=0,
            fg_color=p.input_bg,
            corner_radius=DesignTokens.R_CONTROL,
            border_width=1,
            border_color=p.accent_soft_border,
        )

        # 主文件列表容器：两行结构化列表 + 行内右侧直达操作按钮（替代传统单行表格）
        self._files_list_wrap = ctk.CTkFrame(inner, fg_color="transparent")
        self._files_list_wrap.pack(fill=tk.BOTH, expand=True)
        self._files_list_host = _AutoHideScrollableFrame(
            self._files_list_wrap,
            gutter_right=14,
            scrollbar_width=10,
            fg_color="transparent",
        )
        self._files_list_host.pack(fill=tk.BOTH, expand=True)

        return tab

    def _file_status_pill_spec(self, status: SyncStatus) -> Tuple[str, str, str, str]:
        """返回同步列表行内状态胶囊的 (文案, 背景, 边框, 文字色)。"""
        p = self._palette
        if status == SyncStatus.SYNCED:
            return ("已同步", p.pill_green_bg, p.pill_green_border, p.pill_green_fg)
        if status in (SyncStatus.NEW_PENDING, SyncStatus.SYNCING):
            lbl = "上传中" if status == SyncStatus.SYNCING else "待上传"
            return (lbl, p.accent_soft_bg, p.accent_soft_border, p.accent_soft_fg)
        if status in (SyncStatus.CONTENT_CHANGED, SyncStatus.RENAMED, SyncStatus.MOVED):
            lbl = STATUS_LABELS.get(status, status.value).split("（")[0]
            return (lbl, p.pill_amber_bg, p.pill_amber_border, p.pill_amber_fg)
        if status == SyncStatus.DELETE_CANDIDATE:
            return ("本地已删", p.pill_amber_bg, p.pill_amber_border, p.pill_amber_fg)
        if status == SyncStatus.MANUAL_REQUIRED:
            return ("需手动", p.pill_amber_bg, p.pill_amber_border, p.pill_amber_fg)
        if status == SyncStatus.FAILED:
            return ("失败", p.pill_red_bg, p.pill_red_border, p.pill_red_fg)
        if status == SyncStatus.IGNORED:
            return ("已忽略", p.pill_muted_bg, p.pill_muted_border, p.pill_muted_fg)
        return (STATUS_LABELS.get(status, status.value), p.pill_muted_bg, p.pill_muted_border, p.pill_muted_fg)

    def _row_action_btn(
        self,
        parent: tk.Misc,
        text: str,
        command: Callable[[], None],
    ) -> ctk.CTkButton:
        """创建同步列表行内右侧紧凑操作按钮。"""
        p = self._palette
        return ctk.CTkButton(
            parent,
            text=f"  {text}  ",
            width=24,
            height=26,
            corner_radius=8,
            fg_color=p.btn_bg,
            hover_color=p.btn_hover,
            text_color=p.text_secondary,
            border_width=1,
            border_color=p.btn_border,
            font=DesignTokens.FONT_CAPTION,
            cursor="hand2",
            command=command,
        )

    def _selected_file_records(self) -> List[Any]:
        if self._file_status_filter in (FILE_FILTER_REMOTE_ONLY, FILE_FILTER_UNSUPPORTED):
            return []
        records = []
        for uid in self._files_visible_uids:
            if uid in self._selected_file_uids:
                rec = self._controller.repo.get_file(uid)
                if rec is not None:
                    records.append(rec)
        return records

    def _apply_row_selection_style_in(
        self,
        file_uid: str,
        row_widgets: Dict[str, ctk.CTkFrame],
        selected_uids: set[str],
    ) -> None:
        row = row_widgets.get(file_uid)
        if row is None:
            return
        try:
            if not row.winfo_exists():
                return
        except Exception:
            return
        p = self._palette
        if file_uid in selected_uids:
            row.configure(fg_color=p.accent_soft_bg, border_color=p.accent_soft_border)
        else:
            row.configure(fg_color="transparent", border_color=p.card_bg)

    def _apply_row_selection_style(self, file_uid: str) -> None:
        self._apply_row_selection_style_in(file_uid, self._files_row_widgets, self._selected_file_uids)

    def _toggle_file_selection(self, file_uid: str) -> None:
        if file_uid in self._selected_file_uids:
            self._selected_file_uids.discard(file_uid)
        else:
            self._selected_file_uids.add(file_uid)
        self._apply_row_selection_style(file_uid)
        self._update_files_bulk_bar()

    def _select_all_visible_files(self) -> None:
        self._selected_file_uids.update(self._files_visible_uids)
        for uid in self._files_visible_uids:
            self._apply_row_selection_style(uid)
        self._update_files_bulk_bar()

    def _clear_files_selection(self) -> None:
        prev = list(self._selected_file_uids)
        self._selected_file_uids.clear()
        for uid in prev:
            self._apply_row_selection_style(uid)
        self._update_files_bulk_bar()

    def _render_bulk_bar_contents(
        self,
        bar: ctk.CTkFrame,
        records: List[Any],
        *,
        visible_count: int,
        on_select_all: Callable[[], None],
        on_clear: Callable[[], None],
    ) -> None:
        """渲染多选批处理栏的内部按钮组（同步页与知识库详情页共用）。"""
        for child in bar.winfo_children():
            child.destroy()

        p = self._palette
        bar_in = ctk.CTkFrame(bar, fg_color="transparent")
        bar_in.pack(fill=tk.X, padx=12, pady=8)

        ctk.CTkLabel(
            bar_in,
            text=f"已选 {len(records)} 项",
            font=DesignTokens.FONT_BODY_BOLD,
            text_color=p.text_primary,
        ).pack(side=tk.LEFT, padx=(0, 12))

        uids = [r.file_uid for r in records]
        del_uids = [r.file_uid for r in records if r.sync_status == SyncStatus.DELETE_CANDIDATE]
        resolvable_uids = [
            r.file_uid for r in records if r.sync_status in (SyncStatus.MANUAL_REQUIRED, SyncStatus.FAILED)
        ]
        has_delete_cand = bool(del_uids)
        has_ignorable = any(r.sync_status != SyncStatus.IGNORED for r in records)
        has_ignored = any(r.sync_status == SyncStatus.IGNORED for r in records)

        if resolvable_uids:
            lbl = "立即自动同步" if len(resolvable_uids) == 1 else f"批量自动同步 ({len(resolvable_uids)})"
            ctk.CTkButton(
                bar_in,
                text=lbl,
                width=98 if len(resolvable_uids) == 1 else 124,
                height=26,
                corner_radius=7,
                fg_color=p.cta_bg,
                hover_color=p.cta_hover,
                text_color=p.cta_fg,
                font=DesignTokens.FONT_CAPTION,
                cursor="hand2",
                command=lambda us=list(resolvable_uids): self._auto_resolve_uids(us),
            ).pack(side=tk.LEFT, padx=(0, 6))
        if has_delete_cand:
            del_lbl = "删除云端" if len(del_uids) == 1 else f"批量删除云端 ({len(del_uids)})"
            ctk.CTkButton(
                bar_in,
                text=del_lbl,
                width=74 if len(del_uids) == 1 else 116,
                height=26,
                corner_radius=7,
                fg_color=p.btn_bg,
                hover_color=p.btn_hover,
                text_color=p.accent_red,
                border_width=1,
                border_color=p.btn_border,
                font=DesignTokens.FONT_CAPTION,
                cursor="hand2",
                command=lambda us=list(del_uids): self._execute_delete_uids(us),
            ).pack(side=tk.LEFT, padx=(0, 6))
            self._row_action_btn(
                bar_in,
                "保留云端",
                lambda us=list(del_uids): self._cancel_delete_uids(us),
            ).pack(side=tk.LEFT, padx=(0, 6))
        if has_ignorable:
            lbl = "忽略" if len(records) == 1 else f"批量忽略 ({len(records)})"
            self._row_action_btn(
                bar_in,
                lbl,
                lambda us=list(uids): self._ignore_uids(us),
            ).pack(side=tk.LEFT, padx=(0, 6))
        if has_ignored:
            lbl = "恢复同步" if len(records) == 1 else f"批量恢复 ({len(records)})"
            self._row_action_btn(
                bar_in,
                lbl,
                lambda us=list(uids): self._unignore_uids(us),
            ).pack(side=tk.LEFT, padx=(0, 6))
        if len(records) == 1:
            self._row_action_btn(
                bar_in,
                "详情",
                lambda r=records[0]: self._open_file_detail(r),
            ).pack(side=tk.LEFT, padx=(0, 6))
            self._row_action_btn(
                bar_in,
                "打开目录",
                lambda r=records[0]: self._open_file_folder(r),
            ).pack(side=tk.LEFT, padx=(0, 6))

        ctk.CTkButton(
            bar_in,
            text="取消选择",
            width=66,
            height=26,
            corner_radius=7,
            fg_color="transparent",
            hover_color=p.btn_hover,
            text_color=p.text_muted,
            font=DesignTokens.FONT_CAPTION,
            cursor="hand2",
            command=on_clear,
        ).pack(side=tk.RIGHT)

        if visible_count > 1 and len(records) < visible_count:
            ctk.CTkButton(
                bar_in,
                text=f"全选当前 ({visible_count})",
                width=82,
                height=26,
                corner_radius=7,
                fg_color="transparent",
                hover_color=p.btn_hover,
                text_color=p.accent_soft_fg,
                font=DesignTokens.FONT_CAPTION,
                cursor="hand2",
                command=on_select_all,
            ).pack(side=tk.RIGHT, padx=(0, 6))

    def _update_files_bulk_bar(self) -> None:
        """按当前选中集合更新底部批处理栏（无选中时自动隐藏，绝不顶动列表位置）。"""
        if self._files_bulk_bar is None or self._files_list_host is None:
            return

        records = self._selected_file_records()
        if not records or self._file_status_filter in (FILE_FILTER_REMOTE_ONLY, FILE_FILTER_UNSUPPORTED):
            self._files_bulk_bar.pack_forget()
            return

        self._render_bulk_bar_contents(
            self._files_bulk_bar,
            records,
            visible_count=len(self._files_visible_uids),
            on_select_all=self._select_all_visible_files,
            on_clear=self._clear_files_selection,
        )

        if not self._files_bulk_bar.winfo_manager():
            pack_kw: Dict[str, Any] = {"side": tk.BOTTOM, "fill": tk.X, "padx": (0, 12), "pady": (8, 0)}
            if self._files_list_wrap is not None and self._files_list_wrap.winfo_manager():
                pack_kw["before"] = self._files_list_wrap
            self._files_bulk_bar.pack(**pack_kw)

    def _on_file_row_right_click(
        self,
        event: tk.Event,
        rec: Any,
        *,
        selected_uids: Optional[set[str]] = None,
        selected_records_fn: Optional[Callable[[], List[Any]]] = None,
    ) -> None:
        sel_set = self._selected_file_uids if selected_uids is None else selected_uids
        get_sel = self._selected_file_records if selected_records_fn is None else selected_records_fn
        if rec.file_uid in sel_set and len(sel_set) > 1:
            records = get_sel()
        else:
            records = [rec]
        if not records:
            return

        uids = [r.file_uid for r in records]
        del_uids = [r.file_uid for r in records if r.sync_status == SyncStatus.DELETE_CANDIDATE]
        resolvable_uids = [
            r.file_uid for r in records if r.sync_status in (SyncStatus.MANUAL_REQUIRED, SyncStatus.FAILED)
        ]
        count = len(records)
        has_delete_cand = bool(del_uids)
        has_ignorable = any(r.sync_status != SyncStatus.IGNORED for r in records)
        has_ignored = any(r.sync_status == SyncStatus.IGNORED for r in records)

        items: List[Optional[Tuple[Any, ...]]] = []
        if count == 1:
            items.append(("查看文件详情", lambda r=records[0]: self._open_file_detail(r), False, False, "info", False))
            items.append(("打开文件", lambda r=records[0]: self._open_local_file(r), False, False, "file", False))
            items.append(("打开所在文件夹", lambda r=records[0]: self._open_file_folder(r), False, False, "folder_open", False))
            items.append(None)
        if resolvable_uids:
            r_lbl = "立即自动同步（含冲突覆盖）" if len(resolvable_uids) == 1 else f"批量自动同步 ({len(resolvable_uids)} 个)"
            items.append((r_lbl, lambda us=list(resolvable_uids): self._auto_resolve_uids(us), False, False, "refresh", False))
        if has_delete_cand:
            d_lbl = "立即删除 IMA 云端文件" if len(del_uids) == 1 else f"批量删除 IMA 云端文件 ({len(del_uids)} 个)"
            items.append((d_lbl, lambda us=list(del_uids): self._execute_delete_uids(us), True, False, "trash", False))
            items.append(("取消删除提醒（保留云端）", lambda us=list(del_uids): self._cancel_delete_uids(us), False, False, "align", False))
        if has_ignorable:
            lbl = "忽略此文件（不再同步）" if count == 1 else f"忽略选中的 {count} 个文件"
            items.append((lbl, lambda us=uids: self._ignore_uids(us), False, False, "eye_off", False))
        if has_ignored:
            lbl = "取消忽略（恢复同步）" if count == 1 else f"取消忽略选中的 {count} 个文件"
            items.append((lbl, lambda us=uids: self._unignore_uids(us), False, False, "refresh", False))
        if count > 1:
            items.append(None)
            items.append(("打开所在文件夹", lambda r=records[0]: self._open_file_folder(r), False, False, "folder_open", False))

        self._show_popup_menu(event.x_root, event.y_root, items, align_above=False)

    def _open_local_file(self, rec: Any) -> None:
        target = Path(rec.local_abs_path)
        try:
            if target.is_file():
                os.startfile(str(target))
                return
        except Exception as exc:
            logger.warning("打开本地文件失败: %s", exc)
        messagebox.showinfo("提示", f"本地文件不存在或无法打开：\n{target}", parent=self._root)

    def _open_file_detail(self, rec: Any) -> None:
        latest = self._controller.repo.get_file(rec.file_uid) or rec
        if self._file_detail_dialog is not None:
            try:
                if self._file_detail_dialog.winfo_exists():
                    self._file_detail_dialog.destroy()
            except Exception:
                pass
            self._file_detail_dialog = None

        cfg = self._controller.config
        self._file_detail_dialog = FileDetailDialog(
            self._root,
            latest,
            kb_name=self._controller.get_kb_name(latest.ima_kb_id),
            status_spec=self._file_status_pill_spec(latest.sync_status),
            logs=self._controller.list_file_logs(latest.file_uid, limit=10),
            theme_mode=cfg.theme_mode,
            accent_color=cfg.accent_color,
            pure_black=cfg.pure_black,
            on_open_file=self._open_local_file,
            on_open_folder=self._open_file_folder,
            on_ignore=lambda uid: self._ignore_uids([uid]),
            on_unignore=lambda uid: self._unignore_uids([uid]),
            on_cancel_delete=lambda uid: self._cancel_delete_uids([uid]),
            on_execute_delete=lambda uid: self._execute_delete_uids([uid]),
            on_auto_resolve=lambda uid: self._auto_resolve_uids([uid]),
            on_close=self._on_file_detail_closed,
        )

    def _on_file_detail_closed(self) -> None:
        self._file_detail_dialog = None

    def _open_unsupported_detail(self, item: Dict[str, Any]) -> None:
        if self._file_detail_dialog is not None:
            try:
                if self._file_detail_dialog.winfo_exists():
                    self._file_detail_dialog.destroy()
            except Exception:
                pass
            self._file_detail_dialog = None

        p = self._palette
        abs_path_raw = str(item.get("abs_path") or "").strip()
        abs_path = Path(abs_path_raw) if abs_path_raw else None
        rel_path = str(item.get("rel_path") or "")
        file_name = str(item.get("file_name") or (abs_path.name if abs_path else "") or rel_path)
        is_archive = item.get("kind") == "archive"
        ext = str(item.get("extension") or "").lower()
        if is_archive:
            reason_txt = "压缩文件无法直接同步，如需入库请先解压后再放入同步目录。"
        elif ext:
            reason_txt = f"腾讯 IMA 知识库暂不支持 {ext} 格式，程序已自动跳过，不会影响其他文档同步。"
        else:
            reason_txt = "腾讯 IMA 知识库暂不支持无扩展名文件，程序已自动跳过。"

        mtime_ns = 0
        fsize = int(item.get("file_size") or 0)
        if abs_path is not None:
            try:
                st = abs_path.stat()
                mtime_ns = st.st_mtime_ns
                fsize = st.st_size
            except OSError:
                pass

        pseudo_rec = FileRecord(
            file_uid=f"unsupported:{abs_path_raw}",
            local_abs_path=abs_path_raw,
            rel_path=rel_path,
            rel_dir="",
            file_name=file_name,
            file_size=fsize,
            mtime_ns=mtime_ns,
            ntfs_file_index=0,
            sha256="",
            ima_kb_id=str(item.get("_kb_id") or ""),
            sync_status=SyncStatus.IGNORED,
            pending_action=reason_txt,
        )
        cfg = self._controller.config
        self._file_detail_dialog = FileDetailDialog(
            self._root,
            pseudo_rec,
            kb_name=str(item.get("_kb_name") or self._controller.get_kb_name(pseudo_rec.ima_kb_id)),
            status_spec=("压缩包" if is_archive else "不支持", p.pill_muted_bg, p.pill_muted_border, p.pill_muted_fg),
            logs=[],
            theme_mode=cfg.theme_mode,
            accent_color=cfg.accent_color,
            pure_black=cfg.pure_black,
            on_open_file=self._open_local_file,
            on_open_folder=self._open_file_folder,
            on_ignore=lambda _uid: None,
            on_unignore=lambda _uid: None,
            on_cancel_delete=lambda _uid: None,
            allow_state_actions=False,
            show_logs_section=False,
            on_close=self._on_file_detail_closed,
        )

    def _open_local_path_folder(self, target: Path | str) -> None:
        raw = str(target).strip() if target is not None else ""
        try:
            if raw and reveal_path_in_explorer(raw):
                return
        except Exception as exc:
            logger.warning("打开文件所在目录失败: %s", exc)
        messagebox.showinfo("提示", f"本地路径不存在或已移动：\n{target}", parent=self._root)

    def _open_file_folder(self, rec: Any) -> None:
        raw_path = str(getattr(rec, "local_abs_path", "") or "").strip()
        if not raw_path:
            messagebox.showinfo("提示", "该记录缺少有效的本地路径。", parent=self._root)
            return
        self._open_local_path_folder(Path(raw_path))

    def _render_file_row(
        self,
        host: tk.Misc,
        rec: Any,
        *,
        show_kb_tag: bool,
        show_divider: bool,
        selected_uids: Optional[set[str]] = None,
        row_widgets: Optional[Dict[str, ctk.CTkFrame]] = None,
        on_toggle_select: Optional[Callable[[str], None]] = None,
        on_right_click: Optional[Callable[[tk.Event, Any], None]] = None,
    ) -> None:
        """渲染两行结构化文件列表项（左：文件名+状态胶囊+完整原因/元数据；右：直达操作按钮）。"""
        p = self._palette
        sel_set = self._selected_file_uids if selected_uids is None else selected_uids
        rows_map = self._files_row_widgets if row_widgets is None else row_widgets
        toggle_fn = self._toggle_file_selection if on_toggle_select is None else on_toggle_select
        rclick_fn = self._on_file_row_right_click if on_right_click is None else on_right_click
        is_sel = rec.file_uid in sel_set

        row = ctk.CTkFrame(
            host,
            fg_color=p.accent_soft_bg if is_sel else "transparent",
            corner_radius=10,
            border_width=1,
            border_color=p.accent_soft_border if is_sel else p.card_bg,
            cursor="hand2",
        )
        row.pack(fill=tk.X, pady=2)
        rows_map[rec.file_uid] = row

        body = ctk.CTkFrame(row, fg_color="transparent", cursor="hand2")
        body.pack(fill=tk.X, padx=12, pady=10)

        # 右侧直达操作区（先 pack side=RIGHT，确保绝不被左侧长文本挤出视野）
        actions = ctk.CTkFrame(body, fg_color="transparent")
        actions.pack(side=tk.RIGHT, anchor=tk.CENTER, padx=(14, 0))

        if rec.sync_status == SyncStatus.IGNORED:
            self._row_action_btn(
                actions,
                "恢复同步",
                lambda uid=rec.file_uid: self._unignore_uids([uid]),
            ).pack(side=tk.LEFT, padx=(0, 6))
            self._row_action_btn(
                actions,
                "详情",
                lambda r=rec: self._open_file_detail(r),
            ).pack(side=tk.LEFT)
        else:
            self._row_action_btn(
                actions,
                "详情",
                lambda r=rec: self._open_file_detail(r),
            ).pack(side=tk.LEFT, padx=(0, 6))
            self._row_action_btn(
                actions,
                "打开目录",
                lambda r=rec: self._open_file_folder(r),
            ).pack(side=tk.LEFT)

        # 左侧两行信息区
        left_col = ctk.CTkFrame(body, fg_color="transparent", cursor="hand2")
        left_col.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        line1 = ctk.CTkFrame(left_col, fg_color="transparent", cursor="hand2")
        line1.pack(fill=tk.X)

        rel_norm = (rec.rel_path or "").replace("\\", "/").strip("/")
        if "/" in rel_norm:
            parent_dir, file_name = rel_norm.rsplit("/", 1)
        else:
            parent_dir, file_name = "", rel_norm or Path(rec.local_abs_path).name

        name_display = _truncate_display_text(file_name, max_cols=52)
        name_lbl = ctk.CTkLabel(
            line1,
            text=name_display,
            font=DesignTokens.FONT_BODY_BOLD,
            text_color=p.text_muted if rec.sync_status == SyncStatus.IGNORED else p.text_primary,
            anchor=tk.W,
            cursor="hand2",
        )
        name_lbl.pack(side=tk.LEFT)

        st_text, st_bg, st_border, st_fg = self._file_status_pill_spec(rec.sync_status)
        st_pill = ctk.CTkFrame(
            line1,
            fg_color=st_bg,
            border_width=1,
            border_color=st_border,
            corner_radius=10,
            cursor="hand2",
        )
        st_pill.pack(side=tk.LEFT, padx=(8, 0))
        st_lbl = ctk.CTkLabel(
            st_pill,
            text=st_text,
            height=18,
            font=DesignTokens.FONT_BADGE,
            text_color=st_fg,
            cursor="hand2",
        )
        st_lbl.pack(padx=8, pady=2)

        click_targets: List[tk.Misc] = [row, body, left_col, line1, name_lbl, st_pill, st_lbl]

        if show_kb_tag:
            kb_name = _truncate_display_text(self._controller.get_kb_name(rec.ima_kb_id), max_cols=16)
            kb_pill = ctk.CTkFrame(
                line1,
                fg_color=p.input_bg,
                border_width=1,
                border_color=p.input_border,
                corner_radius=10,
                cursor="hand2",
            )
            kb_pill.pack(side=tk.LEFT, padx=(6, 0))
            kb_lbl = ctk.CTkLabel(
                kb_pill,
                text=kb_name,
                height=18,
                font=DesignTokens.FONT_MICRO,
                text_color=p.text_muted,
                cursor="hand2",
            )
            kb_lbl.pack(padx=8, pady=2)
            click_targets.extend([kb_pill, kb_lbl])

        # 第 2 行：完整原因说明或路径/大小/时间元数据（自适应换行，不截断）
        is_actionable_rec = rec.sync_status not in (SyncStatus.SYNCED, SyncStatus.IGNORED)
        meta_parts: List[str] = []
        if is_actionable_rec:
            reason_txt = rec.pending_action or rec.last_error or "等待下一轮同步执行"
            meta_parts.append(reason_txt)
            if parent_dir:
                meta_parts.append(parent_dir)
            meta_parts.append(_format_file_size(rec.file_size))
            sub_color = p.accent_red if rec.sync_status == SyncStatus.FAILED else p.text_secondary
        else:
            if parent_dir:
                meta_parts.append(parent_dir)
            meta_parts.append(_format_file_size(rec.file_size))
            if rec.sync_status == SyncStatus.IGNORED:
                meta_parts.append("已手动忽略，不再同步")
            else:
                meta_parts.append(f"同步于 {_format_local_time(rec.last_sync_at, short=True)}")
                if rec.ima_media_id:
                    mid = rec.ima_media_id
                    meta_parts.append(f"ID: {mid[:16]}{'…' if len(mid) > 16 else ''}")
            sub_color = p.text_muted

        sub_lbl = ctk.CTkLabel(
            left_col,
            text="  ·  ".join(meta_parts),
            font=DesignTokens.FONT_CAPTION,
            text_color=sub_color,
            anchor=tk.W,
            justify=tk.LEFT,
            wraplength=560,
            cursor="hand2",
        )
        sub_lbl.pack(fill=tk.X, pady=(4, 0))
        click_targets.append(sub_lbl)

        # 跟随容器实际宽度动态折行，避免任何高分屏/窄窗下的裁切
        last_wrap_w = [0]

        def _on_left_resize(event: tk.Event) -> None:
            scale = self._get_dpi_scale()
            logical_w = max(240, int(event.width / scale) - 6)
            if abs(logical_w - last_wrap_w[0]) < 12:
                return
            last_wrap_w[0] = logical_w
            sub_lbl.configure(wraplength=logical_w)

        left_col.bind("<Configure>", _on_left_resize, add=True)

        # 悬停高亮、单击多选切换、双击定位文件夹、右键菜单
        def _on_enter(_event: tk.Event) -> None:
            if rec.file_uid not in sel_set:
                row.configure(fg_color=p.kpi_hover_bg, border_color=p.divider)

        def _on_leave(_event: tk.Event) -> None:
            try:
                px, py = row.winfo_pointerxy()
                rx, ry = row.winfo_rootx(), row.winfo_rooty()
                if rx <= px < rx + row.winfo_width() and ry <= py < ry + row.winfo_height():
                    return
            except Exception:
                pass
            if rec.file_uid not in sel_set:
                row.configure(fg_color="transparent", border_color=p.card_bg)

        for w in click_targets:
            w.bind("<Enter>", _on_enter)
            w.bind("<Leave>", _on_leave)
            w.bind("<Button-1>", lambda _e, uid=rec.file_uid: toggle_fn(uid))
            w.bind("<Double-1>", lambda _e, r=rec: self._open_file_folder(r))
            w.bind("<Button-3>", lambda e, r=rec: rclick_fn(e, r))

        if show_divider:
            ctk.CTkFrame(host, height=1, corner_radius=0, fg_color=p.divider).pack(fill=tk.X, padx=8)

    def _render_unsupported_row(
        self,
        host: tk.Misc,
        item: Dict[str, Any],
        *,
        show_kb_tag: bool,
        show_divider: bool,
    ) -> None:
        """以统一的两行结构化样式渲染被自动跳过的「不支持 / 压缩包」本地文件条目。"""
        p = self._palette
        row = ctk.CTkFrame(
            host,
            fg_color="transparent",
            corner_radius=10,
            border_width=1,
            border_color=p.card_bg,
            cursor="hand2",
        )
        row.pack(fill=tk.X, pady=2)

        body = ctk.CTkFrame(row, fg_color="transparent", cursor="hand2")
        body.pack(fill=tk.X, padx=12, pady=10)

        abs_path_raw = str(item.get("abs_path") or "").strip()
        abs_path: Path | str = Path(abs_path_raw) if abs_path_raw else ""
        actions = ctk.CTkFrame(body, fg_color="transparent")
        actions.pack(side=tk.RIGHT, anchor=tk.CENTER, padx=(14, 0))
        self._row_action_btn(
            actions,
            "详情",
            lambda it=item: self._open_unsupported_detail(it),
        ).pack(side=tk.LEFT, padx=(0, 6))
        self._row_action_btn(
            actions,
            "打开目录",
            lambda target=abs_path: self._open_local_path_folder(target),
        ).pack(side=tk.LEFT)

        left_col = ctk.CTkFrame(body, fg_color="transparent", cursor="hand2")
        left_col.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        line1 = ctk.CTkFrame(left_col, fg_color="transparent", cursor="hand2")
        line1.pack(fill=tk.X)

        rel_norm = str(item.get("rel_path") or "").replace("\\", "/").strip("/")
        if "/" in rel_norm:
            parent_dir, file_name = rel_norm.rsplit("/", 1)
        else:
            parent_dir, file_name = "", str(item.get("file_name") or rel_norm or "-")

        name_lbl = ctk.CTkLabel(
            line1,
            text=_truncate_display_text(file_name, max_cols=52),
            font=DesignTokens.FONT_BODY_BOLD,
            text_color=p.text_primary,
            anchor=tk.W,
            cursor="hand2",
        )
        name_lbl.pack(side=tk.LEFT)

        is_archive = item.get("kind") == "archive"
        st_pill = ctk.CTkFrame(
            line1,
            fg_color=p.pill_muted_bg,
            border_width=1,
            border_color=p.pill_muted_border,
            corner_radius=10,
            cursor="hand2",
        )
        st_pill.pack(side=tk.LEFT, padx=(8, 0))
        st_lbl = ctk.CTkLabel(
            st_pill,
            text="压缩包" if is_archive else "不支持",
            height=18,
            font=DesignTokens.FONT_BADGE,
            text_color=p.pill_muted_fg,
            cursor="hand2",
        )
        st_lbl.pack(padx=8, pady=2)

        click_targets: List[tk.Misc] = [row, body, left_col, line1, name_lbl, st_pill, st_lbl]

        if show_kb_tag and item.get("_kb_name"):
            kb_pill = ctk.CTkFrame(
                line1,
                fg_color=p.input_bg,
                border_width=1,
                border_color=p.input_border,
                corner_radius=10,
                cursor="hand2",
            )
            kb_pill.pack(side=tk.LEFT, padx=(6, 0))
            kb_lbl = ctk.CTkLabel(
                kb_pill,
                text=_truncate_display_text(str(item.get("_kb_name", "")), max_cols=16),
                height=18,
                font=DesignTokens.FONT_MICRO,
                text_color=p.text_muted,
                cursor="hand2",
            )
            kb_lbl.pack(padx=8, pady=2)
            click_targets.extend([kb_pill, kb_lbl])

        ext = str(item.get("extension") or "").lower()
        if is_archive:
            reason_txt = "压缩文件无法直接同步，如需入库请先解压"
        elif ext:
            reason_txt = f"IMA 暂不支持 {ext} 格式，已自动跳过"
        else:
            reason_txt = "IMA 暂不支持无扩展名文件，已自动跳过"

        meta_parts: List[str] = [reason_txt]
        if parent_dir:
            meta_parts.append(parent_dir)
        fsize = int(item.get("file_size") or 0)
        if fsize > 0:
            meta_parts.append(_format_file_size(fsize))

        sub_lbl = ctk.CTkLabel(
            left_col,
            text="  ·  ".join(meta_parts),
            font=DesignTokens.FONT_CAPTION,
            text_color=p.text_muted,
            anchor=tk.W,
            justify=tk.LEFT,
            wraplength=560,
            cursor="hand2",
        )
        sub_lbl.pack(fill=tk.X, pady=(4, 0))
        click_targets.append(sub_lbl)

        last_wrap_w = [0]

        def _on_left_resize(event: tk.Event) -> None:
            scale = self._get_dpi_scale()
            logical_w = max(240, int(event.width / scale) - 6)
            if abs(logical_w - last_wrap_w[0]) < 12:
                return
            last_wrap_w[0] = logical_w
            sub_lbl.configure(wraplength=logical_w)

        left_col.bind("<Configure>", _on_left_resize, add=True)

        def _on_enter(_event: tk.Event) -> None:
            row.configure(fg_color=p.kpi_hover_bg, border_color=p.divider)

        def _on_leave(_event: tk.Event) -> None:
            try:
                px, py = row.winfo_pointerxy()
                rx, ry = row.winfo_rootx(), row.winfo_rooty()
                if rx <= px < rx + row.winfo_width() and ry <= py < ry + row.winfo_height():
                    return
            except Exception:
                pass
            row.configure(fg_color="transparent", border_color=p.card_bg)

        for w in click_targets:
            w.bind("<Enter>", _on_enter)
            w.bind("<Leave>", _on_leave)
            w.bind("<Double-1>", lambda _e, target=abs_path: self._open_local_path_folder(target))
            w.bind(
                "<Button-3>",
                lambda e, it=item, target=abs_path: self._show_popup_menu(
                    e.x_root,
                    e.y_root,
                    [
                        ("查看文件详情", lambda cur=it: self._open_unsupported_detail(cur), False, False, "info", False),
                        ("打开所在文件夹", lambda t=target: self._open_local_path_folder(t), False, False, "folder_open", False),
                    ],
                    align_above=False,
                ),
            )

        if show_divider:
            ctk.CTkFrame(host, height=1, corner_radius=0, fg_color=p.divider).pack(fill=tk.X, padx=8)

    def _render_remote_only_row(
        self,
        host: tk.Misc,
        item: Dict[str, Any],
        *,
        show_kb_tag: bool,
        show_divider: bool,
    ) -> None:
        """以统一的两行结构化样式渲染「仅云端」文件条目。"""
        p = self._palette
        row = ctk.CTkFrame(host, fg_color="transparent", corner_radius=10)
        row.pack(fill=tk.X, pady=2)

        body = ctk.CTkFrame(row, fg_color="transparent")
        body.pack(fill=tk.X, padx=12, pady=10)

        line1 = ctk.CTkFrame(body, fg_color="transparent")
        line1.pack(fill=tk.X)

        title = str(item.get("normalized_title") or "-")
        ctk.CTkLabel(
            line1,
            text=_truncate_display_text(title, max_cols=58),
            font=DesignTokens.FONT_BODY_BOLD,
            text_color=p.text_primary,
            anchor=tk.W,
        ).pack(side=tk.LEFT)

        st_pill = ctk.CTkFrame(
            line1,
            fg_color=p.pill_muted_bg,
            border_width=1,
            border_color=p.pill_muted_border,
            corner_radius=10,
        )
        st_pill.pack(side=tk.LEFT, padx=(8, 0))
        ctk.CTkLabel(
            st_pill,
            text="仅云端",
            height=18,
            font=DesignTokens.FONT_BADGE,
            text_color=p.pill_muted_fg,
        ).pack(padx=8, pady=2)

        if show_kb_tag and item.get("_kb_name"):
            kb_pill = ctk.CTkFrame(
                line1,
                fg_color=p.input_bg,
                border_width=1,
                border_color=p.input_border,
                corner_radius=10,
            )
            kb_pill.pack(side=tk.LEFT, padx=(6, 0))
            ctk.CTkLabel(
                kb_pill,
                text=_truncate_display_text(str(item.get("_kb_name", "")), max_cols=16),
                height=18,
                font=DesignTokens.FONT_MICRO,
                text_color=p.text_muted,
            ).pack(padx=8, pady=2)

        remote_dir = str(item.get("remote_rel_dir") or "").strip("/")
        media_id = str(item.get("media_id") or "")

        if media_id and item.get("_kb_id"):
            ctk.CTkButton(
                line1,
                text="删除云端",
                width=72,
                height=24,
                corner_radius=7,
                fg_color=p.btn_bg,
                hover_color=p.btn_hover,
                text_color=p.accent_red,
                border_width=1,
                border_color=p.btn_border,
                font=DesignTokens.FONT_CAPTION,
                cursor="hand2",
                command=lambda cur=dict(item): self._delete_remote_only_items([cur]),
            ).pack(side=tk.RIGHT)

        meta: List[str] = []
        if remote_dir:
            meta.append(f"云端目录：{remote_dir}")
        if media_id:
            meta.append(f"ID: {media_id}")
        meta.append("仅存在于 IMA 云端（不会自动删除，可点击右侧手动清理）")

        ctk.CTkLabel(
            body,
            text="  ·  ".join(meta),
            font=DesignTokens.FONT_CAPTION,
            text_color=p.text_muted,
            anchor=tk.W,
            justify=tk.LEFT,
            wraplength=760,
        ).pack(fill=tk.X, pady=(4, 0))

        if show_divider:
            ctk.CTkFrame(host, height=1, corner_radius=0, fg_color=p.divider).pack(fill=tk.X, padx=8)

    def _on_load_more_files(self, *, show_all: bool = False) -> None:
        if show_all:
            self._files_visible_limit = 100000
        else:
            self._files_visible_limit += FILES_PAGE_SIZE
        self._refresh_files_view(force=True)

    def _on_file_status_filter_changed(self, status_filter: str) -> None:
        if self._file_status_filter == status_filter:
            return
        self._file_status_filter = status_filter
        self._files_visible_limit = FILES_PAGE_SIZE
        self._selected_file_uids.clear()
        self._refresh_files_view(force=True)

    def _sync_filter_pill_bar(
        self,
        btns: Dict[str, ctk.CTkButton],
        prev_order: Tuple[str, ...],
        active_filter: str,
        counts: Dict[str, int],
    ) -> Tuple[str, ...]:
        """按「全部 / 已同步常驻，其余非零或选中才展示」规则同步状态筛选胶囊条。"""
        p = self._palette
        visible_keys: List[str] = []
        for filter_key, _label in FILE_FILTER_TABS:
            if filter_key not in btns:
                continue
            cnt = counts.get(filter_key, 0)
            is_active = filter_key == active_filter
            if (filter_key not in OPTIONAL_FILE_FILTERS) or cnt > 0 or is_active:
                visible_keys.append(filter_key)

        visible_tuple = tuple(visible_keys)
        if visible_tuple != prev_order:
            for btn in btns.values():
                if btn.winfo_manager():
                    btn.pack_forget()
            for fk in visible_keys:
                btns[fk].pack(side=tk.LEFT, padx=(0, 6))

        for filter_key, label in FILE_FILTER_TABS:
            if filter_key not in visible_tuple:
                continue
            btn = btns[filter_key]
            cnt = counts.get(filter_key, 0)
            is_active = filter_key == active_filter
            btn.configure(text=f" {label} {cnt} ")
            if is_active:
                btn.configure(
                    fg_color=p.cta_bg,
                    hover_color=p.cta_hover,
                    text_color=p.cta_fg,
                    border_color=p.cta_bg,
                    font=("Microsoft YaHei UI", 11, "bold"),
                )
            elif filter_key == FILE_FILTER_FAILED and cnt > 0:
                btn.configure(
                    fg_color=p.pill_red_bg,
                    hover_color=p.pill_red_hover,
                    text_color=p.pill_red_fg,
                    border_color=p.pill_red_border,
                    font=DesignTokens.FONT_CAPTION,
                )
            elif filter_key == FILE_FILTER_MANUAL_DEL and cnt > 0:
                btn.configure(
                    fg_color=p.pill_amber_bg,
                    hover_color=p.pill_amber_hover,
                    text_color=p.pill_amber_fg,
                    border_color=p.pill_amber_border,
                    font=DesignTokens.FONT_CAPTION,
                )
            elif filter_key == FILE_FILTER_PENDING and cnt > 0:
                btn.configure(
                    fg_color=p.pill_green_bg,
                    hover_color=p.pill_green_hover,
                    text_color=p.pill_green_fg,
                    border_color=p.pill_green_border,
                    font=DesignTokens.FONT_CAPTION,
                )
            else:
                btn.configure(
                    fg_color=p.btn_bg,
                    hover_color=p.btn_hover,
                    text_color=p.text_secondary,
                    border_color=p.btn_border,
                    font=DesignTokens.FONT_CAPTION,
                )
        return visible_tuple

    def _update_filter_pill_styles(self, counts: Dict[str, int]) -> None:
        self._visible_filter_order = self._sync_filter_pill_bar(
            self._status_filter_btns,
            self._visible_filter_order,
            self._file_status_filter,
            counts,
        )

    @staticmethod
    def _count_log_levels(logs: Sequence[Any]) -> Dict[str, int]:
        counts = {
            LOG_LEVEL_ALL: len(logs),
            LOG_LEVEL_INFO: 0,
            LOG_LEVEL_WARN: 0,
            LOG_LEVEL_ERROR: 0,
        }
        for lg in logs:
            lvl = _classify_log_level(lg.result)
            counts[lvl] = counts.get(lvl, 0) + 1
        return counts

    def _log_level_pill_spec(self, level: str) -> Tuple[str, str, str, str]:
        p = self._palette
        if level == LOG_LEVEL_ERROR:
            return ("ERROR", p.pill_red_bg, p.pill_red_border, p.pill_red_fg)
        if level == LOG_LEVEL_WARN:
            return ("WARN", p.pill_amber_bg, p.pill_amber_border, p.pill_amber_fg)
        return ("INFO", p.pill_green_bg, p.pill_green_border, p.pill_green_fg)

    def _sync_log_level_pill_bar(
        self,
        btns: Dict[str, ctk.CTkButton],
        active_level: str,
        counts: Dict[str, int],
    ) -> None:
        """同步日志级别筛选胶囊（全部 / Info / Warn / Error）的文案与语义配色。"""
        p = self._palette
        for lvl_key, label in LOG_LEVEL_TABS:
            btn = btns.get(lvl_key)
            if btn is None:
                continue
            try:
                if not btn.winfo_exists():
                    continue
            except Exception:
                continue
            cnt = counts.get(lvl_key, 0)
            is_active = lvl_key == active_level
            btn.configure(text=f" {label} {cnt} ")
            if is_active:
                btn.configure(
                    fg_color=p.cta_bg,
                    hover_color=p.cta_hover,
                    text_color=p.cta_fg,
                    border_color=p.cta_bg,
                    font=("Microsoft YaHei UI", 11, "bold"),
                )
            elif lvl_key == LOG_LEVEL_ERROR and cnt > 0:
                btn.configure(
                    fg_color=p.pill_red_bg,
                    hover_color=p.pill_red_hover,
                    text_color=p.pill_red_fg,
                    border_color=p.pill_red_border,
                    font=DesignTokens.FONT_CAPTION,
                )
            elif lvl_key == LOG_LEVEL_WARN and cnt > 0:
                btn.configure(
                    fg_color=p.pill_amber_bg,
                    hover_color=p.pill_amber_hover,
                    text_color=p.pill_amber_fg,
                    border_color=p.pill_amber_border,
                    font=DesignTokens.FONT_CAPTION,
                )
            else:
                btn.configure(
                    fg_color=p.btn_bg,
                    hover_color=p.btn_hover,
                    text_color=p.text_secondary,
                    border_color=p.btn_border,
                    font=DesignTokens.FONT_CAPTION,
                )

    def _render_log_row(
        self,
        host: tk.Misc,
        lg: Any,
        *,
        show_kb_tag: bool,
        show_divider: bool,
    ) -> None:
        """渲染两行结构化日志条目（级别胶囊 + 操作/文件名/时间 + 完整自适应换行详情，绝不截断）。"""
        p = self._palette
        t = DesignTokens
        lvl = _classify_log_level(lg.result)
        lvl_txt, lvl_bg, lvl_bd, lvl_fg = self._log_level_pill_spec(lvl)

        row = ctk.CTkFrame(host, fg_color="transparent")
        row.pack(fill=tk.X, pady=3)

        line1 = ctk.CTkFrame(row, fg_color="transparent")
        line1.pack(fill=tk.X)

        ctk.CTkLabel(
            line1,
            text=_format_local_time(lg.created_at, short=True),
            font=t.FONT_CAPTION,
            text_color=p.text_muted,
        ).pack(side=tk.RIGHT, padx=(12, 0))

        lvl_pill = ctk.CTkFrame(
            line1,
            fg_color=lvl_bg,
            border_width=1,
            border_color=lvl_bd,
            corner_radius=9,
        )
        lvl_pill.pack(side=tk.LEFT, padx=(0, 6))
        ctk.CTkLabel(
            lvl_pill,
            text=lvl_txt,
            height=18,
            font=t.FONT_BADGE,
            text_color=lvl_fg,
        ).pack(padx=7, pady=1)

        act_pill = ctk.CTkFrame(
            line1,
            fg_color=p.input_bg,
            border_width=1,
            border_color=p.input_border,
            corner_radius=9,
        )
        act_pill.pack(side=tk.LEFT, padx=(0, 8))
        ctk.CTkLabel(
            act_pill,
            text=lg.action,
            height=18,
            font=t.FONT_MICRO,
            text_color=p.text_secondary,
        ).pack(padx=7, pady=1)

        if show_kb_tag and lg.kb_id:
            kb_name = _truncate_display_text(self._controller.get_kb_name(lg.kb_id), max_cols=16)
            kb_pill = ctk.CTkFrame(
                line1,
                fg_color=p.pill_muted_bg,
                border_width=1,
                border_color=p.pill_muted_border,
                corner_radius=9,
            )
            kb_pill.pack(side=tk.LEFT, padx=(0, 8))
            ctk.CTkLabel(
                kb_pill,
                text=kb_name,
                height=18,
                font=t.FONT_MICRO,
                text_color=p.text_muted,
            ).pack(padx=7, pady=1)

        if lg.file_name:
            ctk.CTkLabel(
                line1,
                text=_truncate_display_text(lg.file_name, max_cols=48),
                font=t.FONT_BODY_BOLD,
                text_color=p.text_primary,
                anchor=tk.W,
            ).pack(side=tk.LEFT, fill=tk.X, expand=True)

        detail_txt = (lg.detail or "").strip() or str(lg.result or "")
        if detail_txt:
            sub_lbl = ctk.CTkLabel(
                row,
                text=detail_txt,
                font=t.FONT_CAPTION,
                text_color=p.accent_red if lvl == LOG_LEVEL_ERROR else p.text_secondary,
                anchor=tk.W,
                justify=tk.LEFT,
                wraplength=680,
            )
            sub_lbl.pack(fill=tk.X, pady=(4, 0))

            last_w = [0]

            def _on_row_resize(event: tk.Event) -> None:
                scale = self._get_dpi_scale()
                logical_w = max(260, int(event.width / scale) - 8)
                if abs(logical_w - last_w[0]) < 12:
                    return
                last_w[0] = logical_w
                sub_lbl.configure(wraplength=logical_w)

            row.bind("<Configure>", _on_row_resize, add=True)

        if show_divider:
            ctk.CTkFrame(host, height=1, corner_radius=0, fg_color=p.divider).pack(fill=tk.X, pady=(6, 4))

    # ------------------------------------------------------------------
    # Tab 5: 设置（国际一流分层子导航：通用与外观 / 同步与安全 / IMA 凭证 / 运行日志 / 关于）
    # ------------------------------------------------------------------
    def _build_settings_tab(self, parent: tk.Misc) -> ctk.CTkFrame:
        p = self._palette
        t = DesignTokens
        cfg = self._controller.config
        outer = ctk.CTkFrame(parent, fg_color="transparent")

        # 固定顶部标题栏
        top_bar = ctk.CTkFrame(outer, fg_color="transparent")
        top_bar.pack(fill=tk.X, padx=(0, SCROLLBAR_GUTTER), pady=(0, 10))
        ctk.CTkLabel(
            top_bar,
            text="设置",
            font=t.FONT_PAGE_TITLE,
            text_color=p.text_primary,
        ).pack(side=tk.LEFT)

        # 固定二级分类导航胶囊（与知识库详情页视觉完全统一，消除超长单页滚动）
        subtab_bar = ctk.CTkFrame(outer, fg_color="transparent")
        subtab_bar.pack(fill=tk.X, padx=(0, SCROLLBAR_GUTTER), pady=(0, 12))
        self._settings_subtab_btns = {}
        self._settings_subtab_frames = {}
        self._settings_subtab_scrolls = {}

        for key, label in SETTINGS_SUBTABS:
            btn = ctk.CTkButton(
                subtab_bar,
                text=f"  {label}  ",
                width=24,
                height=30,
                corner_radius=t.R_CONTROL,
                fg_color="transparent",
                hover_color=p.nav_hover,
                text_color=p.text_secondary,
                border_width=0,
                font=t.FONT_BODY,
                cursor="hand2",
                command=lambda k=key: self._switch_settings_subtab(k),
            )
            btn.pack(side=tk.LEFT, padx=(0, 6))
            self._settings_subtab_btns[key] = btn

        subtab_host = ctk.CTkFrame(outer, fg_color="transparent")
        subtab_host.pack(fill=tk.BOTH, expand=True)
        self._settings_subtab_host = subtab_host
        return outer

    def _ensure_settings_subtab_built(self, subtab_key: str) -> Optional[ctk.CTkFrame]:
        """按需构建设置页指定子页，避免打开设置页时一次性创建全部 5 个子页的数百个控件。"""
        if subtab_key in self._settings_subtab_frames:
            return self._settings_subtab_frames[subtab_key]
        host = self._settings_subtab_host
        if host is None:
            return None
        builders: Dict[str, Callable[[tk.Misc], ctk.CTkFrame]] = {
            "general": self._build_settings_general_subtab,
            "sync": self._build_settings_sync_subtab,
            "credentials": self._build_settings_credentials_subtab,
            "logs": self._build_settings_logs_subtab,
            "about": self._build_settings_about_subtab,
        }
        builder = builders.get(subtab_key)
        if builder is None:
            return None
        frame = builder(host)
        self._settings_subtab_frames[subtab_key] = frame
        return frame

    def _build_settings_general_subtab(self, subtab_host: tk.Misc) -> ctk.CTkFrame:
        p = self._palette
        cfg = self._controller.config
        if not self._swatch_icons:
            self._swatch_icons = self._build_swatch_icons()

        # ── 子页 1：通用与外观 ────────────────────────────────────────
        tab_general = ctk.CTkFrame(subtab_host, fg_color="transparent")
        sc_general = _AutoHideScrollableFrame(tab_general, fg_color="transparent")
        sc_general.pack(fill=tk.BOTH, expand=True)
        self._settings_subtab_scrolls["general"] = sc_general
        self._settings_scroll = sc_general

        self._section_label(sc_general, "外观与主题", top_pad=0)
        c_theme = self._card(sc_general)
        c_theme.pack(fill=tk.X)
        t_in = ctk.CTkFrame(c_theme, fg_color="transparent")
        t_in.pack(fill=tk.X, padx=18, pady=14)

        _, r_theme = self._setting_list_row(
            t_in,
            "界面主题模式",
            "跟随 Windows 系统外观，或手动锁定深色 / 浅色模式",
        )
        theme_label = (
            "浅色模式"
            if cfg.theme_mode == "light"
            else ("深色模式" if cfg.theme_mode == "dark" else "跟随设备")
        )
        self._theme_seg = _SegmentedPillControl(
            r_theme,
            values=["跟随设备", "深色模式", "浅色模式"],
            initial=theme_label,
            palette=p,
            command=self._on_theme_changed,
        )
        self._theme_seg.pack(side=tk.RIGHT)

        self._divider(t_in)

        _, r_accent = self._setting_list_row(
            t_in,
            "主题强调色",
            "全局导航激活态、主要操作按钮与滑动开关的视觉主色",
        )
        for spec in ACCENT_PRESET_LIST:
            dot = ctk.CTkLabel(
                r_accent,
                text="",
                image=self._swatch_icons[spec.key],
                width=28,
                height=28,
                cursor="hand2",
            )
            dot.pack(side=tk.LEFT, padx=(8, 0))
            dot.bind("<Button-1>", lambda _e, k=spec.key: self._on_accent_changed(k))

        self._divider(t_in)

        self._pure_black_var = tk.BooleanVar(value=cfg.pure_black)
        _, r_oled = self._setting_list_row(
            t_in,
            "纯黑深色背景（OLED）",
            "深色模式下启用纯黑画布，进一步降低夜间炫光",
        )
        self._create_bound_toggle_switch(r_oled, self._pure_black_var, self._on_toggle_pure_black).pack(side=tk.RIGHT)

        self._section_label(sc_general, "系统与启动")
        c_sys = self._card(sc_general)
        c_sys.pack(fill=tk.X, pady=(0, 8))
        s_in = ctk.CTkFrame(c_sys, fg_color="transparent")
        s_in.pack(fill=tk.X, padx=18, pady=14)

        _, r_close = self._setting_list_row(
            s_in,
            "关闭主窗口时",
            "选择点击窗口右上角关闭按钮后的默认行为",
        )
        close_label = (
            "最小化到托盘"
            if cfg.close_action == "tray"
            else ("直接退出" if cfg.close_action == "exit" else "每次询问")
        )
        self._close_action_seg = _SegmentedPillControl(
            r_close,
            values=["每次询问", "最小化到托盘", "直接退出"],
            initial=close_label,
            palette=p,
            command=self._on_close_action_changed,
        )
        self._close_action_seg.pack(side=tk.RIGHT)

        self._divider(s_in)

        self._autostart_var = tk.BooleanVar(value=is_autostart_enabled() or cfg.auto_start_windows)
        _, r_auto = self._setting_list_row(
            s_in,
            "开机自启动",
            "Windows 登录后静默驻留系统托盘，无需管理员权限",
        )
        self._create_bound_toggle_switch(r_auto, self._autostart_var, self._on_toggle_autostart).pack(side=tk.RIGHT)

        self._divider(s_in)

        self._auto_sync_launch_var = tk.BooleanVar(value=cfg.auto_start_sync_on_launch)
        _, r_launch = self._setting_list_row(
            s_in,
            "启动后自动开启监控",
            "程序打开后自动开始监听所有已启用且已初始化的知识库",
        )
        self._create_bound_toggle_switch(
            r_launch,
            self._auto_sync_launch_var,
            self._on_toggle_auto_sync_launch,
        ).pack(side=tk.RIGHT)
        return tab_general

    def _build_settings_sync_subtab(self, subtab_host: tk.Misc) -> ctk.CTkFrame:
        p = self._palette
        t = DesignTokens
        cfg = self._controller.config

        # ── 子页 2：同步与安全 ────────────────────────────────────────
        tab_sync = ctk.CTkFrame(subtab_host, fg_color="transparent")
        sc_sync = _AutoHideScrollableFrame(tab_sync, fg_color="transparent")
        sc_sync.pack(fill=tk.BOTH, expand=True)
        self._settings_subtab_scrolls["sync"] = sc_sync

        self._section_label(sc_sync, "同步策略与安全保护", top_pad=0)
        c_sync = self._card(sc_sync)
        c_sync.pack(fill=tk.X)
        y_in = ctk.CTkFrame(c_sync, fg_color="transparent")
        y_in.pack(fill=tk.X, padx=18, pady=14)

        self._set_test_only_var = tk.BooleanVar(value=cfg.test_kb_only)
        self._set_stab_var = tk.StringVar(value=str(cfg.stability_seconds))
        self._set_interval_var = tk.StringVar(value=str(cfg.full_scan_interval_seconds))
        self._set_del_max_var = tk.StringVar(value=str(cfg.delete_max_batch_count))
        self._set_del_grace_var = tk.StringVar(value=str(cfg.delete_grace_hours))

        _, r_test = self._setting_list_row(
            y_in,
            "测试保护模式",
            "开启时仅允许向 NormSync_Test 写入；同步正式知识库前请关闭",
        )
        self._create_bound_toggle_switch(r_test, self._set_test_only_var, self._on_toggle_test_only).pack(side=tk.RIGHT)

        param_rows: List[Tuple[str, str, tk.StringVar, str]] = [
            ("文件稳定等待", "检测到新增文件后等待写入稳定的缓冲时间", self._set_stab_var, "秒"),
            ("定时全量扫描间隔", "后台周期性全量扫描绑定目录的时间间隔", self._set_interval_var, "秒"),
            ("批量删除熔断阈值", "单次本地缺失超过该数量时自动暂停同步，防止误删", self._set_del_max_var, "个"),
            ("延迟删除宽限期", "本地删除后在待确认清单中保留的缓冲时长", self._set_del_grace_var, "小时"),
        ]
        for title_txt, sub_txt, str_var, unit_txt in param_rows:
            self._divider(y_in)
            _, r_ctrl = self._setting_list_row(y_in, title_txt, sub_txt)
            ctk.CTkLabel(
                r_ctrl,
                text=unit_txt,
                width=28,
                anchor=tk.W,
                font=t.FONT_CAPTION,
                text_color=p.text_muted,
            ).pack(side=tk.RIGHT, padx=(6, 0))
            ctk.CTkEntry(
                r_ctrl,
                textvariable=str_var,
                width=82,
                height=30,
                corner_radius=8,
                justify=tk.RIGHT,
                fg_color=p.input_bg,
                border_color=p.input_border,
                text_color=p.text_primary,
                font=t.FONT_BODY,
            ).pack(side=tk.RIGHT)

        self._divider(y_in, pady=(12, 12))
        save_row = ctk.CTkFrame(y_in, fg_color="transparent")
        save_row.pack(fill=tk.X)
        ctk.CTkLabel(
            save_row,
            text="修改数值后点击右侧按钮立即生效",
            font=t.FONT_CAPTION,
            text_color=p.text_muted,
        ).pack(side=tk.LEFT)
        ctk.CTkButton(
            save_row,
            text="保存参数",
            width=96,
            height=32,
            corner_radius=9,
            fg_color=p.cta_bg,
            hover_color=p.cta_hover,
            text_color=p.cta_fg,
            font=t.FONT_BODY_BOLD,
            cursor="hand2",
            command=self._save_settings,
        ).pack(side=tk.RIGHT)

        # ── 独立静默后台 API 全自动同步卡片（彻底脱离 ima.copilot.exe 客户端窗口）──
        self._section_label(sc_sync, "IMA 后台静默 API 全自动同步")
        c_desk = self._card(sc_sync)
        c_desk.pack(fill=tk.X)
        d_in = ctk.CTkFrame(c_desk, fg_color="transparent")
        d_in.pack(fill=tk.X, padx=18, pady=14)

        self._set_desktop_auto_var = tk.BooleanVar(value=cfg.desktop_automation_enabled)
        self._set_auto_folders_var = tk.BooleanVar(value=cfg.auto_create_folders)
        self._set_sync_empty_folders_var = tk.BooleanVar(value=cfg.sync_empty_folders)
        self._set_auto_rename_move_var = tk.BooleanVar(value=cfg.auto_rename_move)
        self._set_auto_update_var = tk.BooleanVar(value=cfg.auto_update_content)
        self._set_delete_policy_var = tk.StringVar(value=cfg.delete_policy)

        desk_status = self._controller.get_desktop_operator_status()
        ds_top = ctk.CTkFrame(d_in, fg_color="transparent")
        ds_top.pack(fill=tk.X, pady=(0, 8))
        ds_bg = p.pill_green_bg if desk_status.available else p.pill_amber_bg
        ds_bd = p.pill_green_border if desk_status.available else p.pill_amber_border
        ds_fg = p.pill_green_fg if desk_status.available else p.pill_amber_fg
        self._desk_status_badge = ctk.CTkFrame(
            ds_top, fg_color=ds_bg, border_width=1, border_color=ds_bd, corner_radius=10
        )
        self._desk_status_badge.pack(side=tk.LEFT)
        self._desk_status_lbl = ctk.CTkLabel(
            self._desk_status_badge,
            text="● 已授权就绪" if desk_status.available else "● 待扫码授权",
            height=20,
            font=t.FONT_BADGE,
            text_color=ds_fg,
        )
        self._desk_status_lbl.pack(padx=9, pady=2)
        self._desk_summary_lbl = ctk.CTkLabel(
            ds_top,
            text=desk_status.message,
            font=t.FONT_CAPTION,
            text_color=p.text_secondary,
            anchor=tk.W,
        )
        self._desk_summary_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(10, 12))
        ctk.CTkButton(
            ds_top,
            text="清除",
            width=58,
            height=30,
            corner_radius=9,
            fg_color=p.btn_bg,
            hover_color=p.btn_hover,
            text_color=p.accent_red,
            border_width=1,
            border_color=p.btn_border,
            font=t.FONT_CAPTION,
            cursor="hand2",
            command=self._on_clear_backend_session,
        ).pack(side=tk.RIGHT)
        self._outline_btn(
            ds_top,
            "测试后台连接",
            self._on_test_desktop_connection,
            width=108,
            height=30,
        ).pack(side=tk.RIGHT, padx=(0, 8))

        ds_auth_bar = ctk.CTkFrame(d_in, fg_color="transparent")
        ds_auth_bar.pack(fill=tk.X, pady=(2, 4))
        ctk.CTkButton(
            ds_auth_bar,
            text="扫码登录授权",
            width=132,
            height=32,
            corner_radius=9,
            fg_color=p.cta_bg,
            hover_color=p.cta_hover,
            text_color=p.cta_fg,
            font=t.FONT_BODY_BOLD,
            cursor="hand2",
            command=self._on_qr_login_backend,
        ).pack(side=tk.LEFT, padx=(0, 8))
        self._outline_btn(
            ds_auth_bar,
            "从剪贴板导入会话",
            self._on_paste_backend_session,
            width=142,
            height=32,
        ).pack(side=tk.LEFT, padx=(0, 10))
        ctk.CTkLabel(
            ds_auth_bar,
            text="仅需独立扫码一次，凭证加密存于 Windows 凭据管理器并自动续期，全程后台静默运行。",
            font=t.FONT_MICRO,
            text_color=p.text_muted,
            anchor=tk.W,
        ).pack(side=tk.LEFT, fill=tk.X, expand=True)

        self._divider(d_in)
        desk_toggles: List[Tuple[str, str, tk.BooleanVar]] = [
            (
                "启用 IMA 后台静默 API 全自动同步",
                "纯后台直连 IMA 接口补齐新建目录/改名/移动/删除能力（零窗口闪烁，彻底无需运行 IMA 客户端）",
                self._set_desktop_auto_var,
            ),
            (
                "自动新建多级文件夹",
                "本地新建子目录时自动在 IMA 知识库中同步建立对应目录并上传文件",
                self._set_auto_folders_var,
            ),
            (
                "同步空文件夹与自动清理空壳目录",
                "同步创建本地空目录；本地目录删除且云端已清空时自动清理空壳文件夹",
                self._set_sync_empty_folders_var,
            ),
            (
                "自动同步改名与移动目录（含整目录改名优化）",
                "本地文件或整个文件夹改名/移动时，自动在 IMA 中同步改名与移动",
                self._set_auto_rename_move_var,
            ),
            (
                "文件内容修改时自动覆盖更新",
                "先通过 OpenAPI 上传新版并确认入库，再自动移除 IMA 旧版（零数据丢失）",
                self._set_auto_update_var,
            ),
        ]
        for idx, (title_txt, sub_txt, bvar) in enumerate(desk_toggles):
            if idx > 0:
                self._divider(d_in)
            _, r_d = self._setting_list_row(d_in, title_txt, sub_txt)
            self._create_bound_toggle_switch(r_d, bvar, self._on_toggle_desktop_auto).pack(side=tk.RIGHT)

        self._divider(d_in)
        _, r_dp = self._setting_list_row(
            d_in,
            "本地删除同步策略",
            "保留空盘与批量超阈值熔断红线；推荐「确认后一键删」（软件内点删除云端即自动同步删）",
        )
        policy_label_map = {
            "confirm": "确认后一键删",
            "auto": "自动同步删除",
            "keep_remote": "仅增不删",
        }
        cur_policy_lbl = policy_label_map.get(cfg.delete_policy, "确认后一键删")
        self._delete_policy_seg = _SegmentedPillControl(
            r_dp,
            values=["确认后一键删", "自动同步删除", "仅增不删"],
            initial=cur_policy_lbl,
            palette=p,
            command=self._on_delete_policy_changed,
        )
        self._delete_policy_seg.pack(side=tk.RIGHT)

        self._section_label(sc_sync, "配置跨机迁移")
        c_mig = self._card(sc_sync)
        c_mig.pack(fill=tk.X, pady=(0, 8))
        mig_in = ctk.CTkFrame(c_mig, fg_color="transparent")
        mig_in.pack(fill=tk.X, padx=18, pady=14)
        _, r_mig = self._setting_list_row(
            mig_in,
            "导出 / 导入同步配置",
            "导出为 JSON 文件（不含 API Key 密钥），便于换机快速恢复多知识库与目录映射",
        )
        self._outline_btn(r_mig, "导入配置", self._import_config, width=88, height=32).pack(side=tk.RIGHT)
        self._outline_btn(r_mig, "导出配置", self._export_config, width=88, height=32).pack(side=tk.RIGHT, padx=(0, 8))
        return tab_sync

    def _build_settings_credentials_subtab(self, subtab_host: tk.Misc) -> ctk.CTkFrame:
        p = self._palette
        t = DesignTokens

        # ── 子页 3：IMA OpenAPI 凭证（状态检测 + 官网引导 + 一键快捷设置）────────
        tab_cred = ctk.CTkFrame(subtab_host, fg_color="transparent")
        sc_cred = _AutoHideScrollableFrame(tab_cred, fg_color="transparent")
        sc_cred.pack(fill=tk.BOTH, expand=True)
        self._settings_subtab_scrolls["credentials"] = sc_cred

        # 卡片 1：本机凭证状态与连通性
        self._section_label(sc_cred, "凭证状态", top_pad=0)
        c_cred_stat = self._card(sc_cred)
        c_cred_stat.pack(fill=tk.X)
        cs_in = ctk.CTkFrame(c_cred_stat, fg_color="transparent")
        cs_in.pack(fill=tk.X, padx=18, pady=14)

        cs_top = ctk.CTkFrame(cs_in, fg_color="transparent")
        cs_top.pack(fill=tk.X)

        self._cred_status_badge = ctk.CTkFrame(
            cs_top,
            fg_color=p.pill_muted_bg,
            border_width=1,
            border_color=p.pill_muted_border,
            corner_radius=10,
        )
        self._cred_status_badge.pack(side=tk.LEFT)
        self._cred_status_lbl = ctk.CTkLabel(
            self._cred_status_badge,
            text="● 检测中",
            height=20,
            font=t.FONT_BADGE,
            text_color=p.pill_muted_fg,
        )
        self._cred_status_lbl.pack(padx=9, pady=2)

        self._cred_summary_lbl = ctk.CTkLabel(
            cs_top,
            text="",
            font=t.FONT_CAPTION,
            text_color=p.text_secondary,
            anchor=tk.W,
        )
        self._cred_summary_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(10, 12))

        ctk.CTkButton(
            cs_top,
            text="清除",
            width=58,
            height=30,
            corner_radius=9,
            fg_color=p.btn_bg,
            hover_color=p.btn_hover,
            text_color=p.accent_red,
            border_width=1,
            border_color=p.btn_border,
            font=t.FONT_CAPTION,
            cursor="hand2",
            command=self._on_clear_credentials,
        ).pack(side=tk.RIGHT)
        self._outline_btn(
            cs_top,
            "测试连通性",
            self._on_test_credentials,
            width=96,
            height=30,
        ).pack(side=tk.RIGHT, padx=(0, 8))

        self._cred_verify_lbl = ctk.CTkLabel(
            cs_in,
            text="凭证一次保存后永久加密存于 Windows 凭据管理器，下次启动自动生效，无需重复填写。",
            font=t.FONT_CAPTION,
            text_color=p.text_muted,
            anchor=tk.W,
            justify=tk.LEFT,
            wraplength=760,
        )
        self._cred_verify_lbl.pack(fill=tk.X, pady=(8, 0))

        # 卡片 2：官方获取引导 + 一键快捷设置
        self._section_label(sc_cred, "官网获取引导与一键填入")
        c_guide = self._card(sc_cred)
        c_guide.pack(fill=tk.X)
        gd_in = ctk.CTkFrame(c_guide, fg_color="transparent")
        gd_in.pack(fill=tk.X, padx=18, pady=14)

        guide_steps = [
            ("1", "打开 IMA 官网「Agent 接口」页面（或在 IMA 客户端点击头像 → Claw配置），扫码登录后点击「获取 API Key」。"),
            ("2", "复制页面展示的 Client ID 与 API Key（注意：API Key 仅明文展示一次，如遗失需在官网删除后重新生成）。"),
            ("3", "回到此处点击「从剪贴板智能填入」自动识别填充；若本机已配置过 IMA 技能/环境变量，可直接「一键导入本机配置」。"),
        ]
        for idx, (num_txt, step_desc) in enumerate(guide_steps):
            s_row = ctk.CTkFrame(gd_in, fg_color="transparent")
            s_row.pack(fill=tk.X, pady=(0 if idx == 0 else 6, 0))
            num_badge = ctk.CTkFrame(
                s_row,
                width=22,
                height=22,
                corner_radius=11,
                fg_color=p.accent_soft_bg,
                border_width=1,
                border_color=p.accent_soft_border,
            )
            num_badge.pack(side=tk.LEFT, anchor=tk.N, pady=(1, 0), padx=(0, 10))
            num_badge.pack_propagate(False)
            ctk.CTkLabel(
                num_badge,
                text=num_txt,
                font=t.FONT_BADGE,
                text_color=p.accent_soft_fg,
            ).pack(expand=True)
            ctk.CTkLabel(
                s_row,
                text=step_desc,
                font=t.FONT_CAPTION,
                text_color=p.text_secondary,
                anchor=tk.W,
                justify=tk.LEFT,
                wraplength=720,
            ).pack(side=tk.LEFT, fill=tk.X, expand=True)

        self._divider(gd_in, pady=(12, 12))

        guide_acts = ctk.CTkFrame(gd_in, fg_color="transparent")
        guide_acts.pack(fill=tk.X)
        ctk.CTkButton(
            guide_acts,
            text="前往 IMA 官网获取凭证 ↗",
            width=182,
            height=34,
            corner_radius=9,
            fg_color=p.cta_bg,
            hover_color=p.cta_hover,
            text_color=p.cta_fg,
            font=t.FONT_BODY_BOLD,
            cursor="hand2",
            command=self._on_open_ima_portal,
        ).pack(side=tk.LEFT, padx=(0, 8))
        self._outline_btn(
            guide_acts,
            "从剪贴板智能填入",
            self._on_smart_paste_credentials,
            width=136,
            height=34,
        ).pack(side=tk.LEFT, padx=(0, 8))
        self._cred_local_import_btn = self._outline_btn(
            guide_acts,
            "一键导入本机配置",
            self._on_import_local_ima_credentials,
            width=136,
            height=34,
        )
        self._cred_local_import_btn.pack(side=tk.LEFT)

        self._cred_local_hint_lbl = ctk.CTkLabel(
            gd_in,
            text="",
            font=t.FONT_MICRO,
            text_color=p.text_muted,
            anchor=tk.W,
            justify=tk.LEFT,
            wraplength=760,
        )
        self._cred_local_hint_lbl.pack(fill=tk.X, pady=(8, 0))

        # 卡片 3：手动填写 / 更新 IMA OpenAPI 凭证
        self._section_label(sc_cred, "填写或更新 IMA OpenAPI 凭证")
        c_cred = self._card(sc_cred)
        c_cred.pack(fill=tk.X, pady=(0, 8))
        cr_in = ctk.CTkFrame(c_cred, fg_color="transparent")
        cr_in.pack(fill=tk.X, padx=18, pady=14)

        self._cred_cid_var = tk.StringVar()
        self._cred_key_var = tk.StringVar()

        _, r_cid = self._setting_list_row(cr_in, "Client ID", "对应官网页面展示的 Client ID")
        self._cred_cid_eye_btn = self._row_action_btn(r_cid, "显示", lambda: self._toggle_cred_visibility("cid"))
        self._cred_cid_eye_btn.pack(side=tk.RIGHT, padx=(6, 0))
        self._row_action_btn(r_cid, "粘贴", lambda: self._paste_single_cred_field("cid")).pack(side=tk.RIGHT, padx=(6, 0))
        self._cred_cid_entry = ctk.CTkEntry(
            r_cid,
            textvariable=self._cred_cid_var,
            show="*",
            placeholder_text="粘贴或输入 Client ID",
            width=260,
            height=32,
            corner_radius=8,
            fg_color=p.input_bg,
            border_color=p.input_border,
            text_color=p.text_primary,
            font=t.FONT_BODY,
        )
        self._cred_cid_entry.pack(side=tk.RIGHT)

        self._divider(cr_in)

        _, r_key = self._setting_list_row(cr_in, "API Key", "对应官网页面生成的 API Key（仅加密保存）")
        self._cred_key_eye_btn = self._row_action_btn(r_key, "显示", lambda: self._toggle_cred_visibility("key"))
        self._cred_key_eye_btn.pack(side=tk.RIGHT, padx=(6, 0))
        self._row_action_btn(r_key, "粘贴", lambda: self._paste_single_cred_field("key")).pack(side=tk.RIGHT, padx=(6, 0))
        self._cred_key_entry = ctk.CTkEntry(
            r_key,
            textvariable=self._cred_key_var,
            show="*",
            placeholder_text="粘贴或输入 API Key",
            width=260,
            height=32,
            corner_radius=8,
            fg_color=p.input_bg,
            border_color=p.input_border,
            text_color=p.text_primary,
            font=t.FONT_BODY,
        )
        self._cred_key_entry.pack(side=tk.RIGHT)

        self._divider(cr_in, pady=(12, 12))
        cred_foot = ctk.CTkFrame(cr_in, fg_color="transparent")
        cred_foot.pack(fill=tk.X)
        ctk.CTkLabel(
            cred_foot,
            text=f"官方接口地址：{IMA_AGENT_INTERFACE_URL}",
            font=t.FONT_MONO,
            text_color=p.text_muted,
        ).pack(side=tk.LEFT)
        ctk.CTkButton(
            cred_foot,
            text="保存并验证",
            width=108,
            height=32,
            corner_radius=9,
            fg_color=p.cta_bg,
            hover_color=p.cta_hover,
            text_color=p.cta_fg,
            font=t.FONT_BODY_BOLD,
            cursor="hand2",
            command=self._save_credentials,
        ).pack(side=tk.RIGHT)
        return tab_cred

    def _build_settings_logs_subtab(self, subtab_host: tk.Misc) -> ctk.CTkFrame:
        p = self._palette
        t = DesignTokens

        # ── 子页 4：运行日志（顶部筛选栏固定，下方独立全高滚动）────────────
        tab_logs = ctk.CTkFrame(subtab_host, fg_color="transparent")

        c_log = self._card(tab_logs)
        c_log.pack(fill=tk.BOTH, expand=True, padx=(0, SCROLLBAR_GUTTER))
        lg_in = ctk.CTkFrame(c_log, fg_color="transparent")
        lg_in.pack(fill=tk.BOTH, expand=True, padx=(18, 6), pady=14)

        lg_bar = ctk.CTkFrame(lg_in, fg_color="transparent")
        lg_bar.pack(fill=tk.X, padx=(0, 12), pady=(0, 10))

        self._settings_log_kb_btn = ctk.CTkButton(
            lg_bar,
            text="  全部知识库 ▾  ",
            width=24,
            height=28,
            corner_radius=14,
            fg_color=p.accent_soft_bg if self._settings_log_kb_id != ALL_KBS_SCOPE else p.btn_bg,
            hover_color=p.btn_hover,
            text_color=p.accent_soft_fg if self._settings_log_kb_id != ALL_KBS_SCOPE else p.text_primary,
            border_width=1,
            border_color=p.accent_soft_border if self._settings_log_kb_id != ALL_KBS_SCOPE else p.btn_border,
            font=t.FONT_CAPTION,
            cursor="hand2",
            command=self._on_open_settings_log_kb_menu,
        )
        self._settings_log_kb_btn.pack(side=tk.LEFT, padx=(0, 10))

        for lvl_key, lvl_label in LOG_LEVEL_TABS:
            btn = ctk.CTkButton(
                lg_bar,
                text=f" {lvl_label} 0 ",
                width=24,
                height=28,
                corner_radius=14,
                fg_color=p.btn_bg,
                hover_color=p.btn_hover,
                text_color=p.text_secondary,
                border_width=1,
                border_color=p.btn_border,
                font=t.FONT_CAPTION,
                cursor="hand2",
                command=lambda lk=lvl_key: self._on_settings_log_level_changed(lk),
            )
            btn.pack(side=tk.LEFT, padx=(0, 6))
            self._settings_log_level_btns[lvl_key] = btn

        ctk.CTkButton(
            lg_bar,
            text="",
            image=self._toolbar_icons["refresh"],
            width=30,
            height=30,
            corner_radius=15,
            fg_color=p.btn_bg,
            hover_color=p.btn_hover,
            border_width=1,
            border_color=p.btn_border,
            cursor="hand2",
            command=lambda: self._refresh_logs(force=True),
        ).pack(side=tk.RIGHT)
        self._row_action_btn(
            lg_bar,
            "打开日志目录",
            lambda: self._open_path(default_log_file().parent),
        ).pack(side=tk.RIGHT, padx=(0, 8))

        ctk.CTkFrame(lg_in, height=1, corner_radius=0, fg_color=p.divider).pack(
            fill=tk.X, padx=(0, 12), pady=(0, 6)
        )

        sc_logs = _AutoHideScrollableFrame(lg_in, fg_color="transparent", gutter_right=12)
        sc_logs.pack(fill=tk.BOTH, expand=True)
        self._settings_subtab_scrolls["logs"] = sc_logs
        self._settings_logs_host = sc_logs
        return tab_logs

    def _build_settings_about_subtab(self, subtab_host: tk.Misc) -> ctk.CTkFrame:
        p = self._palette
        t = DesignTokens

        # ── 子页 5：关于 IMA Sync ────────────────────────────────────
        tab_about = ctk.CTkFrame(subtab_host, fg_color="transparent")
        sc_about = _AutoHideScrollableFrame(tab_about, fg_color="transparent")
        sc_about.pack(fill=tk.BOTH, expand=True)
        self._settings_subtab_scrolls["about"] = sc_about

        self._section_label(sc_about, "关于 IMA Sync", top_pad=0)
        c_about = self._card(sc_about)
        c_about.pack(fill=tk.X)
        ab_in = ctk.CTkFrame(c_about, fg_color="transparent")
        ab_in.pack(fill=tk.X, padx=18, pady=16)

        ab_top = ctk.CTkFrame(ab_in, fg_color="transparent")
        ab_top.pack(fill=tk.X)
        ctk.CTkLabel(ab_top, text="", image=self._brand_icon_img).pack(side=tk.LEFT, padx=(0, 8))
        ctk.CTkLabel(ab_top, text="IMA Sync", font=t.FONT_CARD_TITLE, text_color=p.text_primary).pack(side=tk.LEFT)
        ver_pill = ctk.CTkFrame(
            ab_top,
            fg_color=p.pill_muted_bg,
            border_width=1,
            border_color=p.pill_muted_border,
            corner_radius=10,
        )
        ver_pill.pack(side=tk.LEFT, padx=(8, 0))
        ctk.CTkLabel(
            ver_pill,
            text=f"v{__version__}",
            height=18,
            font=t.FONT_MICRO,
            text_color=p.pill_muted_fg,
        ).pack(padx=8, pady=2)

        ctk.CTkLabel(
            ab_in,
            text="本地目录到腾讯 IMA 知识库的单向镜像同步工具：支持多知识库并行与单库多目录绑定，绝不反向修改本地文件。",
            font=t.FONT_BODY,
            text_color=p.text_secondary,
            wraplength=760,
            justify=tk.LEFT,
            anchor=tk.W,
        ).pack(fill=tk.X, pady=(10, 0))

        self._section_label(sc_about, "本机数据与文件位置")
        c_paths = self._card(sc_about)
        c_paths.pack(fill=tk.X, pady=(0, 8))
        pa_in = ctk.CTkFrame(c_paths, fg_color="transparent")
        pa_in.pack(fill=tk.X, padx=18, pady=14)

        def _copy_path_feedback(path_text: str, btn: ctk.CTkButton) -> None:
            try:
                self._root.clipboard_clear()
                self._root.clipboard_append(path_text)
                btn.configure(text="已复制")
                self._root.after(1500, lambda: btn.winfo_exists() and btn.configure(text="复制路径"))
            except Exception:
                pass

        db_path = default_db_file()
        log_path = default_log_file()

        _, r_db = self._setting_list_row(pa_in, "状态数据库（SQLite）", str(db_path))
        self._row_action_btn(r_db, "打开目录", lambda: self._open_path(db_path.parent)).pack(side=tk.RIGHT)
        db_cp_btn = self._row_action_btn(r_db, "复制路径", lambda: None)
        db_cp_btn.configure(command=lambda b=db_cp_btn, txt=str(db_path): _copy_path_feedback(txt, b))
        db_cp_btn.pack(side=tk.RIGHT, padx=(0, 6))

        self._divider(pa_in)

        _, r_lg = self._setting_list_row(pa_in, "脱敏运行日志", str(log_path))
        self._row_action_btn(r_lg, "打开目录", lambda: self._open_path(log_path.parent)).pack(side=tk.RIGHT)
        lg_cp_btn = self._row_action_btn(r_lg, "复制路径", lambda: None)
        lg_cp_btn.configure(command=lambda b=lg_cp_btn, txt=str(log_path): _copy_path_feedback(txt, b))
        lg_cp_btn.pack(side=tk.RIGHT, padx=(0, 6))
        return tab_about

    def _switch_settings_subtab(self, subtab_key: str) -> None:
        valid_keys = {k for k, _ in SETTINGS_SUBTABS}
        if subtab_key not in valid_keys:
            subtab_key = "general"
        self._ensure_settings_subtab_built(subtab_key)
        self._settings_subtab = subtab_key
        p = self._palette
        t = DesignTokens
        for key, frame in self._settings_subtab_frames.items():
            if key == subtab_key:
                frame.pack(fill=tk.BOTH, expand=True)
            else:
                frame.pack_forget()
        for key, btn in self._settings_subtab_btns.items():
            is_sel = key == subtab_key
            btn.configure(
                fg_color=p.accent_soft_bg if is_sel else "transparent",
                hover_color=p.accent_soft_bg if is_sel else p.nav_hover,
                text_color=p.accent_soft_fg if is_sel else p.text_secondary,
                border_width=1 if is_sel else 0,
                border_color=p.accent_soft_border if is_sel else p.bg,
                font=t.FONT_BODY_BOLD if is_sel else t.FONT_BODY,
            )
        if subtab_key == "credentials":
            self._refresh_credentials_card()
        elif subtab_key == "logs":
            self._refresh_logs(force=True)
        sc = self._settings_subtab_scrolls.get(subtab_key)
        if sc is not None:
            sc.after(30, sc.refresh_scrollbar_state)

    def _refresh_credentials_card(self) -> None:
        """刷新设置页 IMA OpenAPI 凭证状态徽章、本地探测提示与子导航提醒。"""
        p = self._palette
        status = self._controller.get_credential_status()

        if self._cred_status_badge is not None and self._cred_status_lbl is not None:
            try:
                if self._cred_status_badge.winfo_exists():
                    if status.configured:
                        self._cred_status_badge.configure(fg_color=p.pill_green_bg, border_color=p.pill_green_border)
                        self._cred_status_lbl.configure(text="● 已配置", text_color=p.pill_green_fg)
                    else:
                        self._cred_status_badge.configure(fg_color=p.pill_amber_bg, border_color=p.pill_amber_border)
                        self._cred_status_lbl.configure(text="● 未配置", text_color=p.pill_amber_fg)
            except Exception:
                pass

        if self._cred_summary_lbl is not None:
            try:
                if self._cred_summary_lbl.winfo_exists():
                    if status.configured:
                        self._cred_summary_lbl.configure(
                            text=f"Client ID: {status.client_id_masked}  ·  API Key: {status.api_key_masked}  ·  Windows 凭据管理器",
                            text_color=p.text_secondary,
                        )
                    else:
                        self._cred_summary_lbl.configure(
                            text="尚未保存 IMA OpenAPI 凭证，请前往官网获取后粘贴保存或一键导入",
                            text_color=p.accent_amber,
                        )
            except Exception:
                pass

        cred_tab_btn = self._settings_subtab_btns.get("credentials")
        if cred_tab_btn is not None:
            try:
                if cred_tab_btn.winfo_exists():
                    cred_tab_btn.configure(text="  IMA 凭证  " if status.configured else "  IMA 凭证 ●  ")
            except Exception:
                pass

        local_cand = self._controller.discover_local_credentials()
        if self._cred_local_hint_lbl is not None:
            try:
                if self._cred_local_hint_lbl.winfo_exists():
                    if local_cand is not None:
                        self._cred_local_hint_lbl.configure(
                            text=f"✓ 已检测到本机 IMA 配置（{local_cand.source_label}），点击「一键导入本机配置」即可直接同步。",
                            text_color=p.accent_green,
                        )
                    else:
                        self._cred_local_hint_lbl.configure(
                            text="说明：若本机曾通过 ima-skills / Claw 配置过 ~/.config/ima 或 IMA_OPENAPI_* 环境变量，支持一键导入。",
                            text_color=p.text_muted,
                        )
            except Exception:
                pass

    def _set_cred_verify_feedback(self, text: str, *, color: Optional[str] = None) -> None:
        if self._cred_verify_lbl is None:
            return
        try:
            if self._cred_verify_lbl.winfo_exists():
                self._cred_verify_lbl.configure(text=text, text_color=color or self._palette.text_muted)
        except Exception:
            pass

    def _toggle_cred_visibility(self, field: str) -> None:
        if field == "cid":
            self._cred_cid_visible = not self._cred_cid_visible
            if self._cred_cid_entry is not None:
                self._cred_cid_entry.configure(show="" if self._cred_cid_visible else "*")
            if self._cred_cid_eye_btn is not None:
                self._cred_cid_eye_btn.configure(text="隐藏" if self._cred_cid_visible else "显示")
        else:
            self._cred_key_visible = not self._cred_key_visible
            if self._cred_key_entry is not None:
                self._cred_key_entry.configure(show="" if self._cred_key_visible else "*")
            if self._cred_key_eye_btn is not None:
                self._cred_key_eye_btn.configure(text="隐藏" if self._cred_key_visible else "显示")

    def _read_clipboard_text(self) -> str:
        try:
            return str(self._root.clipboard_get() or "")
        except Exception:
            return ""

    def _paste_single_cred_field(self, field: str) -> None:
        raw = self._read_clipboard_text().strip()
        if not raw:
            self._set_status_bar("剪贴板为空，请先复制内容。", color=self._palette.accent_amber, reset_color_ms=3000)
            return
        # 若剪贴板里恰好同时包含 Client ID 和 API Key，则自动一并填入两栏
        parsed_cid, parsed_key = parse_credentials_text(raw)
        if parsed_cid and parsed_key:
            self._cred_cid_var.set(parsed_cid)
            self._cred_key_var.set(parsed_key)
            self._set_cred_verify_feedback(
                "已从剪贴板自动识别并填入 Client ID 与 API Key，请点击「保存并验证」。",
                color=self._palette.accent_soft_fg,
            )
            return
        if field == "cid":
            self._cred_cid_var.set(parsed_cid or raw.splitlines()[0].strip())
        else:
            self._cred_key_var.set(parsed_key or raw.splitlines()[0].strip())
        self._set_status_bar("已粘贴到输入框。", reset_color_ms=2500)

    def _on_open_ima_portal(self) -> None:
        try:
            webbrowser.open(IMA_AGENT_INTERFACE_URL)
            self._set_status_bar(f"已在浏览器打开 IMA 官方凭证页面：{IMA_AGENT_INTERFACE_URL}")
        except Exception as exc:
            messagebox.showerror("打开失败", f"无法打开浏览器，请手动访问：\n{IMA_AGENT_INTERFACE_URL}\n\n{exc}", parent=self._root)

    def _on_smart_paste_credentials(self) -> None:
        raw = self._read_clipboard_text()
        if not raw.strip():
            messagebox.showinfo(
                "剪贴板为空",
                "请先前往 IMA 官网复制 Client ID 和 API Key，再点击「从剪贴板智能填入」。",
                parent=self._root,
            )
            return
        cid, key = parse_credentials_text(raw)
        if cid:
            self._cred_cid_var.set(cid)
        if key:
            self._cred_key_var.set(key)
        if cid and key:
            self._set_cred_verify_feedback(
                "✓ 已自动识别并填入 Client ID 与 API Key，请点击下方「保存并验证」。",
                color=self._palette.accent_green,
            )
            self._set_status_bar("已从剪贴板自动识别 Client ID 与 API Key。")
        elif cid or key:
            found_name = "Client ID" if cid else "API Key"
            missing_name = "API Key" if cid else "Client ID"
            self._set_cred_verify_feedback(
                f"已识别并填入 {found_name}，请继续复制 {missing_name} 后点击对应输入框旁的「粘贴」。",
                color=self._palette.accent_amber,
            )
        else:
            messagebox.showwarning(
                "未能自动识别",
                "剪贴板中未识别到标准的 Client ID / API Key 格式。\n\n"
                "您可以：\n"
                "1. 在 IMA 官网分别复制 Client ID 和 API Key，点击输入框旁的「粘贴」按钮；\n"
                "2. 或将两项按两行一起复制后再试。",
                parent=self._root,
            )

    def _on_import_local_ima_credentials(self) -> None:
        try:
            found = self._controller.import_local_credentials()
        except Exception as exc:
            messagebox.showinfo(
                "未检测到本机 IMA 配置",
                f"{exc}\n\n您可以点击「前往 IMA 官网获取凭证 ↗」创建并复制后使用「从剪贴板智能填入」。",
                parent=self._root,
            )
            self._refresh_credentials_card()
            return

        self._refresh_credentials_card()
        self._set_cred_verify_feedback(
            f"已从 {found.source_label} 导入凭证至 Windows 凭据管理器，正在验证 IMA 连通性...",
            color=self._palette.accent_soft_fg,
        )
        self._verify_credentials_async(source_prefix=f"已从 {found.source_label} 一键导入")

    def _on_test_credentials(self) -> None:
        status = self._controller.get_credential_status()
        if not status.configured:
            messagebox.showwarning("尚未配置凭证", "本机尚未保存 IMA OpenAPI 凭证，请先填写保存或一键导入。", parent=self._root)
            return
        self._set_cred_verify_feedback("正在连接 IMA OpenAPI 验证凭证有效性...", color=self._palette.accent_soft_fg)
        self._verify_credentials_async(source_prefix="连通性验证")

    def _on_clear_credentials(self) -> None:
        status = self._controller.get_credential_status()
        if not status.configured:
            self._set_status_bar("当前尚未保存任何 IMA 凭证。")
            return
        if not messagebox.askyesno(
            "确认清除凭证",
            "确定清除本机 Windows 凭据管理器中保存的 IMA OpenAPI 凭证吗？\n\n清除后同步功能将暂停，需重新填写或导入凭证。",
            parent=self._root,
        ):
            return
        try:
            self._controller.clear_api_credentials()
            self._cred_cid_var.set("")
            self._cred_key_var.set("")
            self._refresh_credentials_card()
            self._set_cred_verify_feedback("已清除本机保存的 IMA 凭证。", color=self._palette.text_muted)
            self._set_status_bar("已清除 IMA OpenAPI 凭证。")
        except Exception as exc:
            messagebox.showerror("清除失败", str(exc), parent=self._root)

    def _verify_credentials_async(self, *, source_prefix: str = "凭证验证") -> None:
        def worker() -> None:
            try:
                kbs = self._controller.verify_credentials()
                msg = f"✓ {source_prefix}成功：IMA OpenAPI 鉴权通过，当前可访问 {len(kbs)} 个知识库。"
                self._root.after(
                    0,
                    lambda m=msg: (
                        self._refresh_credentials_card(),
                        self._set_cred_verify_feedback(m, color=self._palette.accent_green),
                        self._set_status_bar(m, color=self._palette.accent_green, reset_color_ms=4000),
                    ),
                )
            except Exception as exc:
                err = f"✕ {source_prefix}未通过：{exc}"
                self._root.after(
                    0,
                    lambda m=err: (
                        self._refresh_credentials_card(),
                        self._set_cred_verify_feedback(m, color=self._palette.accent_red),
                        self._set_status_bar(m, color=self._palette.accent_red),
                    ),
                )

        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------------
    # 多知识库管理卡片事件
    # ------------------------------------------------------------------
    def _on_filter_changed(self, label: str) -> None:
        self._filter_kb_id = self._filter_label_to_id.get(label, ALL_KBS_SCOPE)
        self._files_visible_limit = FILES_PAGE_SIZE
        self._selected_file_uids.clear()
        self._refresh_all()

    def _on_select_filter_kb(self, kb_id: str) -> None:
        if self._filter_kb_id == kb_id:
            return
        self._filter_kb_id = kb_id
        self._files_visible_limit = FILES_PAGE_SIZE
        self._selected_file_uids.clear()
        self._refresh_all()

    def _on_open_kb_filter_overflow(self, anchor_btn: ctk.CTkButton, overflow_tasks: Sequence[Any]) -> None:
        x = anchor_btn.winfo_rootx()
        y = anchor_btn.winfo_rooty() + anchor_btn.winfo_height() + 6
        items: List[Optional[Tuple[Any, ...]]] = [
            (
                task.ima_kb_name,
                lambda kid=task.ima_kb_id: self._on_select_filter_kb(kid),
                self._filter_kb_id == task.ima_kb_id,
                False,
                "",
                self._filter_kb_id == task.ima_kb_id,
            )
            for task in overflow_tasks
        ]
        self._show_popup_menu(x, y, items, align_above=False)

    def _rebuild_files_kb_pills(self, tasks: Sequence[Any]) -> None:
        """渲染同步页顶部知识库范围胶囊（12px 柔色强调态，超出上限自动折叠至「更多 ▾」菜单）。"""
        host = self._files_kb_pills_host
        if host is None:
            return
        p = self._palette
        fp = (
            p.mode,
            p.accent_key,
            p.pure_black,
            self._filter_kb_id,
            tuple((t.ima_kb_id, t.ima_kb_name) for t in tasks),
        )
        if fp == self._files_kb_pills_fp:
            return
        self._files_kb_pills_fp = fp

        for child in host.winfo_children():
            child.destroy()

        def _make_scope_pill(text: str, active: bool, command: Callable[[], None]) -> ctk.CTkButton:
            return ctk.CTkButton(
                host,
                text=f"  {text}  ",
                width=24,
                height=30,
                corner_radius=15,
                fg_color=p.accent_soft_bg if active else p.btn_bg,
                hover_color=p.accent_soft_bg if active else p.btn_hover,
                text_color=p.accent_soft_fg if active else p.text_secondary,
                border_width=1,
                border_color=p.accent_soft_border if active else p.btn_border,
                font=DesignTokens.FONT_BODY_BOLD if active else DesignTokens.FONT_BODY,
                cursor="hand2",
                command=command,
            )

        _make_scope_pill(
            "全部",
            self._filter_kb_id == ALL_KBS_SCOPE,
            lambda: self._on_select_filter_kb(ALL_KBS_SCOPE),
        ).pack(side=tk.LEFT, padx=(0, 6))

        inline_tasks = list(tasks[:MAX_INLINE_KB_PILLS])
        overflow_tasks = list(tasks[MAX_INLINE_KB_PILLS:])
        for task in inline_tasks:
            _make_scope_pill(
                _truncate_display_text(task.ima_kb_name, max_cols=18),
                self._filter_kb_id == task.ima_kb_id,
                lambda kid=task.ima_kb_id: self._on_select_filter_kb(kid),
            ).pack(side=tk.LEFT, padx=(0, 6))

        if overflow_tasks:
            selected_overflow = next((t for t in overflow_tasks if t.ima_kb_id == self._filter_kb_id), None)
            more_label = (
                f"{_truncate_display_text(selected_overflow.ima_kb_name, max_cols=14)} ▾"
                if selected_overflow is not None
                else f"更多 ({len(overflow_tasks)}) ▾"
            )
            more_btn_ref: List[ctk.CTkButton] = []
            more_btn = _make_scope_pill(
                more_label,
                selected_overflow is not None,
                lambda: self._on_open_kb_filter_overflow(more_btn_ref[0], overflow_tasks),
            )
            more_btn_ref.append(more_btn)
            more_btn.pack(side=tk.LEFT)

    def _on_add_dir_to_kb(self, kb_id: str) -> None:
        chosen = filedialog.askdirectory(title="添加本地同步目录", parent=self._root)
        if not chosen:
            return
        self._controller.add_dir_to_kb(kb_id, str(Path(chosen).resolve()))
        self._set_status_bar("已添加本地同步目录。")
        self._refresh_all()

    def _on_remove_dir_from_kb(self, kb_id: str, directory: str) -> None:
        if not messagebox.askyesno(
            "确认移除目录",
            f"确定从该知识库的同步配置中移除本地目录吗？\n\n{directory}\n\n（仅解除同步绑定，不会删除任何本地或 IMA 云端文件）",
            parent=self._root,
        ):
            return
        self._controller.remove_dir_from_kb(kb_id, directory)
        self._set_status_bar("已移除目录绑定。")
        self._refresh_all()

    def _on_toggle_kb_enabled(self, kb_id: str, enabled: bool) -> None:
        was_global_running = self._controller.is_global_sync_running()
        self._controller.set_kb_enabled(kb_id, enabled)
        kb_name = self._controller.get_kb_name(kb_id)
        if not enabled:
            self._set_status_bar(f"已取消启用「{kb_name}」，点击顶部启动时将不再同步该知识库。")
            self._refresh_all()
            return

        task = self._controller.config.get_task(kb_id)
        if was_global_running and task and task.normalized_dirs():
            def job() -> str:
                res = self._controller.start_sync(kb_id=kb_id)
                return self._format_sync_status_summary(
                    f"已启用「{kb_name}」并加入监控",
                    kb_id,
                    uploaded=res.uploaded,
                )

            self._run_async(f"启用并同步 {kb_name}", job)
        else:
            self._set_status_bar(f"已启用「{kb_name}」，点击启动监控即可参与同步。")
            self._refresh_all()

    def _on_toggle_single_kb(self, kb_id: str) -> None:
        state, _ = self._controller.get_kb_runtime_state(kb_id)
        if state == "运行监控中":
            self._controller.stop_sync(kb_id=kb_id)
            self._refresh_all()
        else:
            def job() -> str:
                res = self._controller.start_sync(kb_id=kb_id)
                return self._format_sync_status_summary(
                    f"[{self._controller.get_kb_name(kb_id)}] 已开始监控",
                    kb_id,
                    uploaded=res.uploaded,
                )

            self._run_async("启动知识库同步", job)

    def _on_scan_single_kb(self, kb_id: str) -> None:
        self._on_sync_now(kb_id)

    def _on_remove_kb_task(self, kb_id: str, kb_name: str) -> None:
        if not messagebox.askyesno(
            "确认移除同步任务",
            f"确定移除知识库「{kb_name}」的同步任务吗？\n\n（仅停止监控并移除任务配置，绝不会删除本地文件或 IMA 知识库中的文件）",
            parent=self._root,
        ):
            return
        self._controller.remove_kb_task(kb_id)
        if self._detail_kb_id == kb_id:
            self._detail_kb_id = ""
            if self._active_tab == "知识库详情":
                self._on_kb_detail_back()
        if self._filter_kb_id == kb_id:
            self._filter_kb_id = ALL_KBS_SCOPE
        if self._settings_log_kb_id == kb_id:
            self._settings_log_kb_id = ALL_KBS_SCOPE
        self._set_status_bar(f"已移除知识库「{kb_name}」的同步任务。")
        self._refresh_all()

    # ------------------------------------------------------------------
    # 系统托盘 & 窗口关闭/恢复控制
    # ------------------------------------------------------------------
    def _hide_to_tray(self) -> None:
        self._root.withdraw()

    def _restore_from_tray(self) -> None:
        self._root.deiconify()
        self._root.state("normal")
        self._root.lift()
        self._root.focus_force()
        self._refresh_all()

    def _on_window_unmap(self, event: tk.Event) -> None:
        if (
            event.widget is self._root
            and self._enable_tray
            and self._controller.config.close_action == "tray"
        ):
            try:
                if self._root.state() == "iconic":
                    self._hide_to_tray()
            except Exception:
                pass

    def _on_window_close_clicked(self) -> None:
        if not self._enable_tray:
            self._quit_app()
            return
        action = self._controller.config.close_action
        if action == "tray":
            self._hide_to_tray()
            return
        if action == "exit":
            self._quit_app()
            return
        if self._close_dialog is not None and self._close_dialog.winfo_exists():
            self._close_dialog.lift()
            self._close_dialog.focus_force()
            return
        cfg = self._controller.config
        self._close_dialog = CloseConfirmDialog(
            self._root,
            cfg.theme_mode,
            on_choice=self._on_close_dialog_choice,
            on_cancel=self._on_close_dialog_cancel,
            accent_color=cfg.accent_color,
            pure_black=cfg.pure_black,
        )

    def _on_close_dialog_cancel(self) -> None:
        self._close_dialog = None

    def _on_close_dialog_choice(self, choice: str, remember: bool) -> None:
        self._close_dialog = None
        if remember:
            cfg = self._controller.config
            cfg.close_action = choice
            cfg.minimize_to_tray = choice == "tray"
            self._controller.save_config(cfg)
            if self._close_action_seg is not None:
                self._close_action_seg.set("最小化到托盘" if choice == "tray" else "直接退出")
        if choice == "tray":
            self._hide_to_tray()
        else:
            self._quit_app()

    def _on_close_action_changed(self, value: str) -> None:
        if value == "最小化到托盘":
            new_action = "tray"
        elif value == "直接退出":
            new_action = "exit"
        else:
            new_action = "ask"
        cfg = self._controller.config
        if cfg.close_action == new_action:
            return
        cfg.close_action = new_action
        cfg.minimize_to_tray = new_action != "exit"
        self._controller.save_config(cfg)
        self._set_status_bar(f"关闭按钮行为已设为「{value}」。")

    def _get_dpi_scale(self) -> float:
        """获取当前窗口对应的 CustomTkinter DPI 缩放倍率，确保原生弹出菜单文字清晰不偏小。"""
        try:
            scale = float(ctk.ScalingTracker.get_window_dpi_scaling(self._root))
            return max(1.0, scale)
        except Exception:
            return 1.0

    def _close_popup_menu(self) -> None:
        win = self._popup_menu_win
        self._popup_menu_win = None
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass

    def _get_popup_menu_icon(self, kind: str, color_hex: str, size: int = 17) -> ctk.CTkImage:
        key = (f"{kind}:{size}", color_hex)
        cached = self._popup_menu_icons.get(key)
        if cached is not None:
            return cached
        pil_img = render_menu_icon(kind=kind, color_hex=color_hex, size_px=max(32, size * 2))
        img = ctk.CTkImage(light_image=pil_img, dark_image=pil_img, size=(size, size))
        self._popup_menu_icons[key] = img
        return img

    def _show_popup_menu(
        self,
        cursor_x: int,
        cursor_y: int,
        items: Sequence[Optional[Tuple[Any, ...]]],
        *,
        align_above: bool = True,
        align_right: bool = False,
    ) -> None:
        """弹出 FlClash 风格无边框圆角上下文菜单（Windows 11 原生 DWM 圆角阴影 + 线性图标 + 圆角悬停胶囊 + 右侧勾选）。"""
        self._close_popup_menu()
        p = self._palette
        scale = self._get_dpi_scale()

        # 深色模式下菜单表面略抬升一级（nav_bg），浅色模式使用纯白浮层 + DWM 投影，与 FlClash 质感一致
        menu_bg = p.nav_bg if p.mode == "dark" else p.card_bg
        hover_bg = p.btn_hover

        normalized: List[Optional[Tuple[str, Callable[[], None], bool, bool, str, bool]]] = []
        has_any_icon = False
        has_any_check = False
        for entry in items:
            if entry is None:
                normalized.append(None)
                continue
            label = str(entry[0])
            action = entry[1]
            bold = bool(entry[2]) if len(entry) > 2 else False
            danger = bool(entry[3]) if len(entry) > 3 else False
            icon_kind = str(entry[4]) if len(entry) > 4 else ""
            checked = bool(entry[5]) if len(entry) > 5 else False
            if icon_kind:
                has_any_icon = True
            if checked:
                has_any_check = True
            normalized.append((label, action, bold, danger, icon_kind, checked))

        win = tk.Toplevel(self._root)
        # 兼容 CustomTkinter ScalingTracker 对内置 CTk 控件所在顶层窗口的周期回调，避免无害 AttributeError
        win.block_update_dimensions_event = lambda: None  # type: ignore[attr-defined]
        win.unblock_update_dimensions_event = lambda: None  # type: ignore[attr-defined]
        self._popup_menu_win = win
        win.withdraw()
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        dwm_ok = _apply_windows_popup_rounded(win, p.card_border)
        win.configure(bg=menu_bg if dwm_ok else p.card_border)

        outer = ctk.CTkFrame(win, fg_color=menu_bg, corner_radius=0)
        outer.pack(fill=tk.BOTH, expand=True, padx=0 if dwm_ok else 1, pady=0 if dwm_ok else 1)

        body = ctk.CTkFrame(outer, fg_color="transparent")
        body.pack(fill=tk.BOTH, expand=True, padx=7, pady=7)

        def _invoke(action: Callable[[], None]) -> None:
            self._close_popup_menu()
            action()

        check_img = self._get_popup_menu_icon("check", p.accent_soft_fg, size=15) if has_any_check else None

        for entry in normalized:
            if entry is None:
                ctk.CTkFrame(body, height=1, corner_radius=0, fg_color=p.divider).pack(fill=tk.X, padx=10, pady=6)
                continue

            label, action, bold, danger, icon_kind, checked = entry
            fg_color = p.accent_red if danger else (p.accent_soft_fg if checked else p.text_primary)
            icon_color = p.accent_red if danger else (p.accent_soft_fg if checked else p.text_secondary)

            row = ctk.CTkFrame(body, fg_color="transparent", corner_radius=10, cursor="hand2")
            row.pack(fill=tk.X, pady=1)

            row_in = ctk.CTkFrame(row, fg_color="transparent", cursor="hand2")
            row_in.pack(fill=tk.X, padx=12, pady=8)

            click_targets: List[tk.Misc] = [row, row_in]

            if has_any_icon:
                if icon_kind:
                    ico_lbl = ctk.CTkLabel(
                        row_in,
                        text="",
                        image=self._get_popup_menu_icon(icon_kind, icon_color, size=17),
                        width=20,
                        height=18,
                        cursor="hand2",
                    )
                else:
                    ico_lbl = ctk.CTkLabel(row_in, text="", width=20, height=18, cursor="hand2")
                ico_lbl.pack(side=tk.LEFT, padx=(0, 10))
                click_targets.append(ico_lbl)

            text_lbl = ctk.CTkLabel(
                row_in,
                text=label,
                font=("Microsoft YaHei UI", 13, "bold" if bold else "normal"),
                text_color=fg_color,
                anchor=tk.W,
                cursor="hand2",
            )
            text_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)
            click_targets.append(text_lbl)

            if has_any_check:
                chk_lbl = ctk.CTkLabel(
                    row_in,
                    text="",
                    image=check_img if checked else None,
                    width=18,
                    height=16,
                    cursor="hand2",
                )
                chk_lbl.pack(side=tk.RIGHT, padx=(14, 0))
                click_targets.append(chk_lbl)

            def _on_enter(_e: tk.Event, r: ctk.CTkFrame = row) -> None:
                r.configure(fg_color=hover_bg)

            def _on_leave(_e: tk.Event, r: ctk.CTkFrame = row) -> None:
                try:
                    px, py = r.winfo_pointerxy()
                    rx, ry = r.winfo_rootx(), r.winfo_rooty()
                    if rx <= px < rx + r.winfo_width() and ry <= py < ry + r.winfo_height():
                        return
                except Exception:
                    pass
                r.configure(fg_color="transparent")

            for w in click_targets:
                w.bind("<Enter>", _on_enter)
                w.bind("<Leave>", _on_leave)
                w.bind("<ButtonRelease-1>", lambda _e, fn=action: _invoke(fn))

        win.update_idletasks()
        min_w = round(200 * scale)
        menu_w = max(min_w, win.winfo_reqwidth())
        menu_h = win.winfo_reqheight()
        screen_w = win.winfo_screenwidth()
        screen_h = win.winfo_screenheight()
        margin = round(8 * scale)

        if align_above:
            pos_x = min(max(margin, cursor_x - menu_w + margin), max(margin, screen_w - menu_w - margin))
            pos_y = cursor_y - menu_h - round(6 * scale)
            if pos_y < margin:
                pos_y = min(cursor_y + round(6 * scale), max(margin, screen_h - menu_h - margin))
        else:
            if align_right:
                pos_x = max(margin, cursor_x - menu_w)
            else:
                pos_x = cursor_x + round(2 * scale)
            if pos_x + menu_w + margin > screen_w:
                pos_x = max(margin, cursor_x - menu_w - round(2 * scale))
            pos_y = cursor_y + round(2 * scale)
            if pos_y + menu_h + margin > screen_h:
                pos_y = max(margin, cursor_y - menu_h - round(2 * scale))

        win.geometry(f"{menu_w}x{menu_h}+{pos_x}+{pos_y}")
        win.deiconify()
        win.lift()
        win.focus_force()

        win.bind("<Escape>", lambda _e: self._close_popup_menu())

        def _on_focus_out(_event: tk.Event) -> None:
            if self._popup_menu_win is win:
                win.after(80, self._check_close_popup_menu)

        win.bind("<FocusOut>", _on_focus_out)

    def _check_close_popup_menu(self) -> None:
        win = self._popup_menu_win
        if win is None:
            return
        try:
            focused = win.focus_get()
            if focused is None or focused.winfo_toplevel() is not win:
                self._close_popup_menu()
        except Exception:
            self._close_popup_menu()

    def _show_tray_menu(self, cursor_x: int, cursor_y: int) -> None:
        """弹出与当前深色/浅色主题完全统一的系统托盘右键菜单。"""
        snap = self._controller.get_dashboard_snapshot(ALL_KBS_SCOPE)
        toggle_text = "停止同步" if snap.run_state.startswith("运行监控中") else "启动同步"

        items: List[Optional[Tuple[Any, ...]]] = [
            ("显示主窗口", self._restore_from_tray, True, False, "info", False),
            ("立即同步", self._on_sync_now_all, False, False, "refresh", False),
            (toggle_text, self._on_primary_toggle, False, False, "align", False),
            None,
            ("退出 IMA Sync", self._quit_app, False, True, "power", False),
        ]
        self._show_popup_menu(cursor_x, cursor_y, items, align_above=True)

    def _quit_app(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        self._cancel_sync_anim_timers()
        self._close_popup_menu()
        self._hide_sidebar_tooltip()
        if self._tray is not None:
            self._tray.stop()
        if self._instance_guard is not None:
            self._instance_guard.release()
        self._controller.shutdown()
        self._root.destroy()

    # ------------------------------------------------------------------
    # 主题切换 & 设置保存
    # ------------------------------------------------------------------
    def _apply_effective_theme(self, effective_mode: str) -> None:
        cfg = self._controller.config
        self._close_popup_menu()
        # 先销毁旧壳再切换 CTk 外观模式，避免 AppearanceModeTracker 对即将销毁的旧控件白做一次全量 Canvas 重绘
        self._cancel_sync_anim_timers()
        if self._shell is not None:
            self._shell.destroy()
            self._shell = None
        ctk.set_appearance_mode("Light" if effective_mode == "light" else "Dark")
        self._palette = get_palette(
            effective_mode,
            accent=cfg.accent_color,
            pure_black=cfg.pure_black,
        )
        self._build_shell()

    def _on_theme_changed(self, value: str) -> None:
        if value == "浅色模式":
            new_mode = "light"
        elif value == "深色模式":
            new_mode = "dark"
        else:
            new_mode = "system"
        cfg = self._controller.config
        if cfg.theme_mode == new_mode:
            return
        cfg.theme_mode = new_mode
        self._controller.save_config(cfg)
        effective = resolve_theme_mode(new_mode)
        if effective != self._palette.mode:
            self._apply_effective_theme(effective)
        else:
            self._set_status_bar(f"界面主题已设为「{value}」。")

    def _on_accent_changed(self, accent_key: str) -> None:
        cfg = self._controller.config
        if cfg.accent_color == accent_key:
            return
        cfg.accent_color = accent_key
        self._controller.save_config(cfg)
        self._apply_effective_theme(self._palette.mode)

    def _on_toggle_pure_black(self) -> None:
        enabled = bool(self._pure_black_var.get())
        cfg = self._controller.config
        if cfg.pure_black == enabled:
            return
        cfg.pure_black = enabled
        self._controller.save_config(cfg)
        if self._palette.mode == "dark":
            self._apply_effective_theme("dark")
        else:
            self._set_status_bar("已保存纯黑深色设置（切换至深色模式时生效）。")

    def _on_toggle_auto_sync_launch(self) -> None:
        cfg = self._controller.config
        cfg.auto_start_sync_on_launch = bool(self._auto_sync_launch_var.get())
        self._controller.save_config(cfg)
        self._set_status_bar(
            "已开启启动后自动同步监控。" if cfg.auto_start_sync_on_launch else "已关闭启动后自动同步监控。"
        )

    def _on_toggle_test_only(self) -> None:
        cfg = self._controller.config
        cfg.test_kb_only = bool(self._set_test_only_var.get())
        self._controller.save_config(cfg)
        self._set_status_bar(
            "已开启测试保护模式（仅允许向 NormSync_Test 写入）。"
            if cfg.test_kb_only
            else "已关闭测试保护模式，可同步全部正式知识库。"
        )
        self._refresh_all()

    def _refresh_backend_operator_card(self) -> None:
        p = self._palette
        st = self._controller.get_desktop_operator_status()
        if hasattr(self, "_desk_status_badge") and self._desk_status_badge.winfo_exists():
            self._desk_status_badge.configure(
                fg_color=p.pill_green_bg if st.available else p.pill_amber_bg,
                border_color=p.pill_green_border if st.available else p.pill_amber_border,
            )
            self._desk_status_lbl.configure(
                text="● 已授权就绪" if st.available else "● 待扫码授权",
                text_color=p.pill_green_fg if st.available else p.pill_amber_fg,
            )
            self._desk_summary_lbl.configure(text=st.message)

    def _on_toggle_desktop_auto(self) -> None:
        cfg = self._controller.config
        cfg.desktop_automation_enabled = bool(self._set_desktop_auto_var.get())
        cfg.auto_create_folders = bool(self._set_auto_folders_var.get())
        cfg.sync_empty_folders = bool(self._set_sync_empty_folders_var.get())
        cfg.auto_rename_move = bool(self._set_auto_rename_move_var.get())
        cfg.auto_update_content = bool(self._set_auto_update_var.get())
        self._controller.save_config(cfg)
        self._set_status_bar(
            "已更新 IMA 后台静默 API 全自动同步开关并即时生效。"
            if cfg.desktop_automation_enabled
            else "已关闭后台扩展管理接口，切换回纯官方 OpenAPI 只增模式。"
        )
        self._refresh_all()

    def _on_delete_policy_changed(self, label: str) -> None:
        reverse_map = {
            "确认后一键删": "confirm",
            "自动同步删除": "auto",
            "仅增不删": "keep_remote",
        }
        policy = reverse_map.get(label, "confirm")
        self._set_delete_policy_var.set(policy)
        cfg = self._controller.config
        cfg.delete_policy = policy
        cfg.auto_delete_remote = (policy == "auto")
        self._controller.save_config(cfg)
        self._set_status_bar(f"已切换本地删除同步策略为「{label}」。")
        self._refresh_all()

    def _on_qr_login_backend(self) -> None:
        def job() -> str:
            _sess, msg = self._controller.authorize_web_session_via_qr()
            self._root.after(0, self._refresh_backend_operator_card)
            return msg

        self._run_async("微信扫码授权 IMA 后台静默 API", job)

    def _on_paste_backend_session(self) -> None:
        try:
            raw = self._root.clipboard_get()
        except tk.TclError:
            messagebox.showwarning("剪贴板为空", "剪贴板中未读取到文本内容。", parent=self._root)
            return

        def job() -> str:
            _sess, msg = self._controller.save_web_session_from_text(raw)
            self._root.after(0, self._refresh_backend_operator_card)
            return msg

        self._run_async("从剪贴板导入并验证 IMA 后台会话", job)

    def _on_clear_backend_session(self) -> None:
        st = self._controller.get_web_session_status()
        if not st.configured:
            self._set_status_bar("当前尚未保存后台授权会话。")
            return
        if not messagebox.askyesno(
            "确认清除后台授权",
            "确定从 Windows 凭据管理器中清除 IMA 后台静默 API 会话吗？\n（不影响 OpenAPI 密钥与已同步文件）",
            parent=self._root,
        ):
            return
        self._controller.clear_web_session()
        self._refresh_backend_operator_card()
        self._set_status_bar("已清除 IMA 后台静默 API 授权会话。")

    def _on_test_desktop_connection(self) -> None:
        def job() -> str:
            ok, msg = self._controller.test_desktop_operator_connection()

            def _apply() -> None:
                p = self._palette
                if hasattr(self, "_desk_status_badge") and self._desk_status_badge.winfo_exists():
                    self._desk_status_badge.configure(
                        fg_color=p.pill_green_bg if ok else p.pill_red_bg,
                        border_color=p.pill_green_border if ok else p.pill_red_border,
                    )
                    self._desk_status_lbl.configure(
                        text="● 已连通" if ok else "● 验证未通过",
                        text_color=p.pill_green_fg if ok else p.pill_red_fg,
                    )
                    self._desk_summary_lbl.configure(text=msg)

            self._root.after(0, _apply)
            if not ok:
                raise RuntimeError(msg)
            return msg

        self._run_async("测试 IMA 后台静默 API 连接", job)

    def _on_toggle_autostart(self) -> None:
        enabled = self._autostart_var.get()
        try:
            set_autostart_enabled(enabled, start_minimized=True)
            cfg = self._controller.config
            cfg.auto_start_windows = enabled
            self._controller.save_config(cfg)
            self._set_status_bar("已开启 Windows 开机自启动" if enabled else "已关闭 Windows 开机自启动")
            self._refresh_all()
        except Exception as exc:
            self._autostart_var.set(not enabled)
            messagebox.showerror("开机自启动设置失败", str(exc), parent=self._root)

    def _save_settings(self) -> None:
        try:
            stability_seconds = float(self._set_stab_var.get().strip())
            full_scan_interval = int(self._set_interval_var.get().strip())
            delete_max_batch = int(self._set_del_max_var.get().strip())
            delete_grace_hours = float(self._set_del_grace_var.get().strip())
        except ValueError:
            messagebox.showerror("参数错误", "稳定性、扫描间隔与删除保护参数必须为有效数字。", parent=self._root)
            return

        if stability_seconds < 0:
            messagebox.showerror("参数范围错误", "「文件稳定等待」不能小于 0 秒。", parent=self._root)
            return
        if full_scan_interval < 10:
            messagebox.showerror("参数范围错误", "「定时全量扫描间隔」不能小于 10 秒。", parent=self._root)
            return
        if delete_max_batch < 1:
            messagebox.showerror("参数范围错误", "「批量删除熔断阈值」必须至少为 1 个。", parent=self._root)
            return
        if delete_grace_hours < 0:
            messagebox.showerror("参数范围错误", "「延迟删除宽限期」不能小于 0 小时。", parent=self._root)
            return

        old = self._controller.config
        new_cfg = SyncConfig(
            wps_root_dir=old.wps_root_dir,
            ima_kb_id=old.ima_kb_id,
            ima_kb_name=old.ima_kb_name,
            kb_tasks=list(old.kb_tasks),
            active_kb_id=old.active_kb_id,
            stability_seconds=stability_seconds,
            full_scan_interval_seconds=full_scan_interval,
            delete_max_batch_count=delete_max_batch,
            delete_grace_hours=delete_grace_hours,
            test_kb_only=self._set_test_only_var.get(),
            desktop_automation_enabled=self._set_desktop_auto_var.get(),
            auto_create_folders=self._set_auto_folders_var.get(),
            sync_empty_folders=self._set_sync_empty_folders_var.get(),
            auto_rename_move=self._set_auto_rename_move_var.get(),
            auto_update_content=self._set_auto_update_var.get(),
            delete_policy=self._set_delete_policy_var.get(),
            auto_delete_remote=(self._set_delete_policy_var.get() == "auto"),
            ima_exe_path=old.ima_exe_path,
            theme_mode=old.theme_mode,
            accent_color=old.accent_color,
            pure_black=old.pure_black,
            sidebar_collapsed=old.sidebar_collapsed,
            auto_start_windows=self._autostart_var.get(),
            minimize_to_tray=old.minimize_to_tray,
            close_action=old.close_action,
            auto_start_sync_on_launch=self._auto_sync_launch_var.get(),
        )

        self._controller.save_config(new_cfg)
        self._set_status_bar("设置已保存。")
        self._refresh_all()
        messagebox.showinfo("已保存", "同步设置已保存生效。", parent=self._root)

    def _save_credentials(self) -> None:
        cid = self._cred_cid_var.get().strip()
        key = self._cred_key_var.get().strip()
        if not cid or not key:
            messagebox.showwarning("提示", "请输入完整的 Client ID 和 API Key。", parent=self._root)
            return
        try:
            self._controller.save_api_credentials(cid, key)
            self._cred_cid_var.set("")
            self._cred_key_var.set("")
            self._refresh_credentials_card()
            self._set_cred_verify_feedback(
                "凭证已加密写入 Windows 凭据管理器，正在验证 IMA OpenAPI 连通性...",
                color=self._palette.accent_soft_fg,
            )
            self._verify_credentials_async(source_prefix="凭证保存与验证")
        except Exception as exc:
            messagebox.showerror("保存失败", str(exc), parent=self._root)

    def _export_config(self) -> None:
        target = filedialog.asksaveasfilename(
            title="导出 IMA Sync 配置",
            defaultextension=".json",
            filetypes=[("JSON 配置文件", "*.json")],
            parent=self._root,
        )
        if target:
            self._controller.export_config(Path(target))
            messagebox.showinfo("导出成功", f"配置已导出至：\n{target}\n（不含 API Key）", parent=self._root)

    def _import_config(self) -> None:
        source = filedialog.askopenfilename(
            title="导入 IMA Sync 配置",
            filetypes=[("JSON 配置文件", "*.json")],
            parent=self._root,
        )
        if source:
            try:
                cfg = self._controller.import_config(Path(source))
                effective = resolve_theme_mode(cfg.theme_mode)
                self._apply_effective_theme(effective)
                messagebox.showinfo("导入成功", "已导入配置文件，请在「知识库」页核对本地目录路径与凭证。", parent=self._root)
            except Exception as exc:
                messagebox.showerror("导入失败", str(exc), parent=self._root)

    # ------------------------------------------------------------------
    # 异步任务、刷新旋转动画与界面刷新
    # ------------------------------------------------------------------
    def _cancel_sync_anim_timers(self) -> None:
        if self._spin_after_id is not None:
            try:
                self._root.after_cancel(self._spin_after_id)
            except Exception:
                pass
            self._spin_after_id = None
        if self._status_color_after_id is not None:
            try:
                self._root.after_cancel(self._status_color_after_id)
            except Exception:
                pass
            self._status_color_after_id = None
        if self._resize_debounce_id is not None:
            try:
                self._root.after_cancel(self._resize_debounce_id)
            except Exception:
                pass
            self._resize_debounce_id = None

    def _set_status_bar(self, text: str, *, color: Optional[str] = None, reset_color_ms: int = 0) -> None:
        if self._status_color_after_id is not None:
            try:
                self._root.after_cancel(self._status_color_after_id)
            except Exception:
                pass
            self._status_color_after_id = None
        self._status_bar_var.set(text)
        fg = color or self._palette.text_muted
        if self._status_bar_lbl is not None:
            try:
                if self._status_bar_lbl.winfo_exists():
                    self._status_bar_lbl.configure(text_color=fg)
            except Exception:
                pass
        if reset_color_ms > 0 and not self._quitting:
            self._status_color_after_id = self._root.after(reset_color_ms, self._reset_status_bar_color)

    def _reset_status_bar_color(self) -> None:
        self._status_color_after_id = None
        if not self._busy and self._status_bar_lbl is not None:
            try:
                if self._status_bar_lbl.winfo_exists():
                    self._status_bar_lbl.configure(text_color=self._palette.text_muted)
            except Exception:
                pass

    def _start_sync_spin(self) -> None:
        self._spin_frame_idx = 0
        p = self._palette
        if self._hero_sync_now_btn is not None:
            try:
                if self._hero_sync_now_btn.winfo_exists():
                    self._hero_sync_now_btn.configure(fg_color=p.accent_soft_bg)
            except Exception:
                pass
        if self._files_refresh_btn is not None:
            try:
                if self._files_refresh_btn.winfo_exists():
                    self._files_refresh_btn.configure(
                        fg_color=p.accent_soft_bg,
                        border_color=p.accent_soft_border,
                    )
            except Exception:
                pass
        if self._kb_refresh_btn is not None:
            try:
                if self._kb_refresh_btn.winfo_exists():
                    self._kb_refresh_btn.configure(fg_color=p.accent_soft_bg)
            except Exception:
                pass
        if self._kb_detail_refresh_btn is not None:
            try:
                if self._kb_detail_refresh_btn.winfo_exists():
                    self._kb_detail_refresh_btn.configure(fg_color=p.accent_soft_bg)
            except Exception:
                pass
        self._sync_spin_tick()

    def _ensure_spin_frames(self) -> None:
        if self._refresh_spin_frames_18:
            return
        spin_pils = render_refresh_spin_frames(color_hex=self._palette.accent, size_px=36, steps=12)
        self._refresh_spin_frames_18 = [
            ctk.CTkImage(light_image=im, dark_image=im, size=(18, 18)) for im in spin_pils
        ]
        self._refresh_spin_frames_15 = [
            ctk.CTkImage(light_image=im, dark_image=im, size=(15, 15)) for im in spin_pils
        ]

    def _sync_spin_tick(self) -> None:
        self._spin_after_id = None
        if self._quitting or not self._busy:
            return
        self._ensure_spin_frames()
        if not self._refresh_spin_frames_18:
            return
        idx = self._spin_frame_idx % len(self._refresh_spin_frames_18)
        frame18 = self._refresh_spin_frames_18[idx]
        frame15 = self._refresh_spin_frames_15[idx]
        for btn, frame in (
            (self._files_refresh_btn, frame18),
            (self._kb_refresh_btn, frame18),
            (self._kb_detail_refresh_btn, frame18),
            (self._hero_sync_now_icon_lbl, frame15),
        ):
            if btn is not None:
                try:
                    if btn.winfo_exists():
                        btn.configure(image=frame)
                except Exception:
                    pass
        self._spin_frame_idx = (idx + 1) % len(self._refresh_spin_frames_18)
        self._spin_after_id = self._root.after(60, self._sync_spin_tick)

    def _stop_sync_spin(self) -> None:
        if self._spin_after_id is not None:
            try:
                self._root.after_cancel(self._spin_after_id)
            except Exception:
                pass
            self._spin_after_id = None
        p = self._palette
        static18 = self._toolbar_icons.get("refresh")
        if self._hero_sync_now_btn is not None:
            try:
                if self._hero_sync_now_btn.winfo_exists():
                    self._hero_sync_now_btn.configure(fg_color="transparent")
            except Exception:
                pass
        if self._hero_sync_now_icon_lbl is not None:
            try:
                if self._hero_sync_now_icon_lbl.winfo_exists():
                    self._hero_sync_now_icon_lbl.configure(image=self._hero_refresh_icon)
            except Exception:
                pass
        if self._files_refresh_btn is not None:
            try:
                if self._files_refresh_btn.winfo_exists():
                    self._files_refresh_btn.configure(
                        image=static18,
                        fg_color=p.btn_bg,
                        border_color=p.btn_border,
                    )
            except Exception:
                pass
        if self._kb_refresh_btn is not None:
            try:
                if self._kb_refresh_btn.winfo_exists():
                    self._kb_refresh_btn.configure(
                        image=static18,
                        fg_color="transparent",
                    )
            except Exception:
                pass
        if self._kb_detail_refresh_btn is not None:
            try:
                if self._kb_detail_refresh_btn.winfo_exists():
                    self._kb_detail_refresh_btn.configure(
                        image=static18,
                        fg_color="transparent",
                    )
            except Exception:
                pass

    def _run_async(self, label: str, task: Callable[[], str]) -> None:
        if self._busy:
            messagebox.showinfo("提示", "当前有同步/核对任务正在执行，请稍候。", parent=self._root)
            return
        self._busy = True
        self._set_status_bar(f"正在执行：{label}...", color=self._palette.accent_soft_fg)
        self._start_sync_spin()

        def worker() -> None:
            try:
                msg = task()
                self._root.after(0, lambda m=msg: self._on_async_done(m, is_error=False))
            except Exception as exc:
                logger.exception("%s 失败: %s", label, exc)
                err_msg = f"{label}失败：{exc}"
                self._root.after(0, lambda m=err_msg: self._on_async_done(m, is_error=True))

        threading.Thread(target=worker, daemon=True).start()

    def _on_async_done(self, message: str, *, is_error: bool) -> None:
        self._busy = False
        self._stop_sync_spin()
        if is_error:
            self._set_status_bar(message, color=self._palette.accent_red)
        else:
            self._set_status_bar(message, color=self._palette.accent_green, reset_color_ms=3000)
        self._refresh_all()
        if is_error:
            messagebox.showerror("执行失败", message, parent=self._root)

    def _sync_filter_menus(self) -> None:
        tasks = self._controller.list_kb_tasks()
        options: List[str] = ["全部知识库"]
        mapping: Dict[str, str] = {"全部知识库": ALL_KBS_SCOPE}
        for t in tasks:
            label = f"{t.ima_kb_name} ({len(t.normalized_dirs())} 目录)"
            options.append(label)
            mapping[label] = t.ima_kb_id
        self._filter_label_to_id = mapping

        for menu in self._filter_menus:
            menu.configure(values=options)

        current_label = next(
            (lbl for lbl, kid in mapping.items() if kid == self._filter_kb_id),
            options[0],
        )
        if current_label == options[0]:
            self._filter_kb_id = ALL_KBS_SCOPE
        self._filter_var.set(current_label)
        self._rebuild_files_kb_pills(tasks)

    def _refresh_overview_tab(self) -> None:
        """仅刷新概览页 Hero 卡、2×2 KPI 态势及知识库通道列表（零多余重绘）。"""
        if "概览" not in self._tab_frames or self._hero_card is None:
            return
        global_snap = self._controller.get_dashboard_snapshot(ALL_KBS_SCOPE)
        cfg = self._controller.config
        p = self._palette
        tasks = self._controller.list_kb_tasks()
        enabled_cnt = sum(1 for t in tasks if t.enabled)
        manual_del_total = global_snap.stats.manual_required + global_snap.stats.delete_candidates

        is_running = global_snap.run_state.startswith("运行监控中")
        new_hero_state = "running" if is_running else "idle"
        self._hero_state_key = new_hero_state
        self._hero_status_var.set("● 监控中" if is_running else ("● 未监控" if tasks else "● 未配置"))

        if self._hero_sync_now_btn is not None:
            if tasks:
                if not self._hero_sync_now_btn.winfo_manager():
                    self._hero_sync_now_btn.pack(side=tk.LEFT, padx=(4, 0))
            else:
                self._hero_sync_now_btn.pack_forget()

        running_cnt = sum(
            1 for t in tasks if self._controller.get_kb_runtime_state(t.ima_kb_id)[0] == "运行监控中"
        )
        if not tasks:
            self._hero_headline_var.set("尚未添加知识库")
        elif running_cnt > 0:
            self._hero_headline_var.set(f"{running_cnt} 个知识库保持同步")
        elif enabled_cnt > 0:
            self._hero_headline_var.set(f"{enabled_cnt} 个知识库已就绪")
        else:
            self._hero_headline_var.set("暂无已启用的知识库")

        self._hero_last_sync_var.set(_format_local_time(global_snap.last_sync_at, short=True))
        self._hero_mode_var.set("本地 → NormSync_Test" if cfg.test_kb_only else "本地 → IMA")
        self._kbs_count_var.set(f"{enabled_cnt}/{len(tasks)} 已启用" if tasks else "")

        abnormal_alerts = [
            seg.strip()
            for seg in (global_snap.pause_reason or "").split("；")
            if seg.strip() and not seg.strip().endswith("用户手动暂停")
        ]
        alert_text = f"⚠ {'；'.join(abnormal_alerts)}" if abnormal_alerts else ""
        self._alert_var.set(alert_text)
        if self._alert_banner is not None:
            if alert_text:
                if not self._alert_banner.winfo_manager():
                    pack_kw: Dict[str, Any] = {"fill": tk.X, "padx": (0, SCROLLBAR_GUTTER), "pady": (0, 12)}
                    if self._overview_bento is not None:
                        pack_kw["before"] = self._overview_bento
                    self._alert_banner.pack(**pack_kw)
            else:
                self._alert_banner.pack_forget()

        # 右侧 2×2 文件态势数字
        self._metric_vars["synced"].set(str(global_snap.stats.synced))
        self._metric_vars["pending"].set(str(global_snap.stats.pending))
        self._metric_vars["manual_del"].set(str(manual_del_total))
        self._metric_vars["failed"].set(str(global_snap.stats.failed))

        # 仅当语义状态或主题发生变化时才调用 CTk configure，避免定时刷新触发无意义的 Canvas 重绘
        visual_fp = (
            p.mode,
            p.accent_key,
            p.pure_black,
            new_hero_state,
            global_snap.stats.synced > 0,
            global_snap.stats.pending > 0,
            manual_del_total > 0,
            global_snap.stats.failed > 0,
        )
        if visual_fp != self._overview_hero_visual_fp:
            self._overview_hero_visual_fp = visual_fp
            if is_running:
                if self._hero_status_badge is not None:
                    self._hero_status_badge.configure(fg_color=p.pill_green_bg)
                if self._hero_status_lbl is not None:
                    self._hero_status_lbl.configure(text_color=p.pill_green_fg)
            else:
                if self._hero_status_badge is not None:
                    self._hero_status_badge.configure(fg_color=p.pill_muted_bg)
                if self._hero_status_lbl is not None:
                    self._hero_status_lbl.configure(text_color=p.pill_muted_fg)
            self._hero_card.configure(border_color=p.card_border)
            self._update_hero_button_visual()

            if "synced" in self._metric_dot_labels:
                self._metric_dot_labels["synced"].configure(
                    text_color=p.accent_green if global_snap.stats.synced > 0 else p.text_muted
                )
            if "pending" in self._metric_dot_labels:
                self._metric_dot_labels["pending"].configure(
                    text_color=p.toggle_on_bg if global_snap.stats.pending > 0 else p.text_muted
                )
            if "manual_del" in self._metric_dot_labels:
                self._metric_dot_labels["manual_del"].configure(
                    text_color=p.accent_amber if manual_del_total > 0 else p.text_muted
                )
            if "failed" in self._metric_dot_labels:
                self._metric_dot_labels["failed"].configure(
                    text_color=p.accent_red if global_snap.stats.failed > 0 else p.text_muted
                )
            if "pending" in self._metric_value_labels:
                self._metric_value_labels["pending"].configure(
                    text_color=p.toggle_on_bg if global_snap.stats.pending > 0 else p.text_primary
                )
            if "manual_del" in self._metric_value_labels:
                self._metric_value_labels["manual_del"].configure(
                    text_color=p.accent_amber if manual_del_total > 0 else p.text_primary
                )
            if "failed" in self._metric_value_labels:
                self._metric_value_labels["failed"].configure(
                    text_color=p.accent_red if global_snap.stats.failed > 0 else p.text_primary
                )

        self._rebuild_overview_channels()

    def _refresh_all(self) -> None:
        """仅刷新当前可见页面数据，未打开的隐藏页面在切换进入时再即时刷新。"""
        active = self._active_tab
        if active == "概览":
            self._refresh_overview_tab()
        elif active == "知识库":
            tasks = self._controller.list_kb_tasks()
            enabled_cnt = sum(1 for t in tasks if t.enabled)
            self._kbs_count_var.set(f"{enabled_cnt}/{len(tasks)} 已启用" if tasks else "")
            self._rebuild_kbs_page()
        elif active == "知识库详情":
            self._rebuild_kb_detail()
        elif active == "同步":
            self._sync_filter_menus()
            self._refresh_files_view()
        elif active == "设置":
            if self._settings_subtab == "logs":
                self._refresh_logs()
            elif self._settings_subtab == "credentials":
                self._refresh_credentials_card()

    def _refresh_files_view(self, *, force: bool = False) -> None:
        counts = self._controller.get_file_filter_counts(self._filter_kb_id, allow_sync_scan=False)
        self._warmup_skipped_counts_async(
            None if self._filter_kb_id == ALL_KBS_SCOPE else [self._filter_kb_id]
        )
        self._update_filter_pill_styles(counts)

        host = self._files_list_host
        if host is None:
            return

        p = self._palette
        show_kb_tag = self._filter_kb_id == ALL_KBS_SCOPE

        if self._file_status_filter == FILE_FILTER_UNSUPPORTED:
            items = self._controller.list_unsupported_items(self._filter_kb_id, allow_sync_scan=False)
            total_cnt = len(items)
            visible_items = items[: self._files_visible_limit]
            fp = (
                "unsupported",
                p.mode,
                p.accent_key,
                p.pure_black,
                self._filter_kb_id,
                self._files_visible_limit,
                tuple(
                    (it["abs_path"], it["rel_path"], it["kind"], it["file_size"], it["_kb_name"])
                    for it in visible_items
                ),
                total_cnt,
            )
            if not force and fp == self._files_list_fp:
                return
            self._files_list_fp = fp
            self._selected_file_uids.clear()
            self._files_visible_uids = []
            self._files_row_widgets = {}
            for child in host.winfo_children():
                child.destroy()

            if not visible_items:
                ctk.CTkLabel(
                    host,
                    text="当前目录下暂无不支持格式或压缩包文件。",
                    font=DesignTokens.FONT_BODY,
                    text_color=p.text_muted,
                ).pack(pady=36)
            else:
                for idx, it in enumerate(visible_items):
                    self._render_unsupported_row(
                        host,
                        it,
                        show_kb_tag=show_kb_tag,
                        show_divider=(idx < len(visible_items) - 1),
                    )
                if total_cnt > len(visible_items):
                    more_row = ctk.CTkFrame(host, fg_color="transparent")
                    more_row.pack(fill=tk.X, pady=(10, 6))
                    self._outline_btn(
                        more_row,
                        f"加载更多（已显示 {len(visible_items)} / 共 {total_cnt} 项）",
                        lambda: self._on_load_more_files(show_all=False),
                        width=230,
                        height=30,
                    ).pack(side=tk.LEFT)
            self._update_files_bulk_bar()
            host.after(30, host.refresh_scrollbar_state)
            return

        if self._file_status_filter == FILE_FILTER_REMOTE_ONLY:
            items = self._controller.list_remote_only_items(self._filter_kb_id)
            total_cnt = len(items)
            visible_items = items[: self._files_visible_limit]
            fp = (
                "remote",
                p.mode,
                p.accent_key,
                p.pure_black,
                self._filter_kb_id,
                self._files_visible_limit,
                tuple(
                    (it.get("_kb_name", ""), it.get("remote_rel_dir", ""), it.get("normalized_title", ""), it.get("media_id", ""))
                    for it in visible_items
                ),
                total_cnt,
            )
            if not force and fp == self._files_list_fp:
                return
            self._files_list_fp = fp
            self._selected_file_uids.clear()
            self._files_visible_uids = []
            self._files_row_widgets = {}
            for child in host.winfo_children():
                child.destroy()

            if not visible_items:
                ctk.CTkLabel(
                    host,
                    text="当前筛选条件下暂无仅云端文件。",
                    font=DesignTokens.FONT_BODY,
                    text_color=p.text_muted,
                ).pack(pady=36)
            else:
                for idx, it in enumerate(visible_items):
                    self._render_remote_only_row(
                        host,
                        it,
                        show_kb_tag=show_kb_tag,
                        show_divider=(idx < len(visible_items) - 1),
                    )
                if total_cnt > len(visible_items):
                    more_row = ctk.CTkFrame(host, fg_color="transparent")
                    more_row.pack(fill=tk.X, pady=(10, 6))
                    self._outline_btn(
                        more_row,
                        f"加载更多（已显示 {len(visible_items)} / 共 {total_cnt} 项）",
                        lambda: self._on_load_more_files(show_all=False),
                        width=230,
                        height=30,
                    ).pack(side=tk.LEFT)
            self._update_files_bulk_bar()
            host.after(30, host.refresh_scrollbar_state)
            return

        all_records = self._controller.list_files_by_filter(self._file_status_filter, self._filter_kb_id)
        total_cnt = len(all_records)
        visible_records = all_records[: self._files_visible_limit]
        fp = (
            "local",
            p.mode,
            p.accent_key,
            p.pure_black,
            self._filter_kb_id,
            self._file_status_filter,
            self._files_visible_limit,
            total_cnt,
            tuple(
                (
                    r.file_uid,
                    r.ima_kb_id,
                    self._controller.get_kb_name(r.ima_kb_id),
                    r.sync_status.value,
                    r.rel_path,
                    r.pending_action,
                    r.last_error,
                    r.file_size,
                    r.ima_media_id,
                    r.last_sync_at,
                )
                for r in visible_records
            ),
        )
        if not force and fp == self._files_list_fp:
            return
        self._files_list_fp = fp

        self._files_visible_uids = [r.file_uid for r in visible_records]
        visible_set = set(self._files_visible_uids)
        self._selected_file_uids.intersection_update(visible_set)
        self._files_row_widgets = {}

        for child in host.winfo_children():
            child.destroy()

        if not visible_records:
            ctk.CTkLabel(
                host,
                text="当前筛选条件下暂无文件。",
                font=DesignTokens.FONT_BODY,
                text_color=p.text_muted,
            ).pack(pady=36)
        else:
            for idx, rec in enumerate(visible_records):
                self._render_file_row(
                    host,
                    rec,
                    show_kb_tag=show_kb_tag,
                    show_divider=(idx < len(visible_records) - 1),
                )
            if total_cnt > len(visible_records):
                more_row = ctk.CTkFrame(host, fg_color="transparent")
                more_row.pack(fill=tk.X, pady=(10, 6))
                self._outline_btn(
                    more_row,
                    f"加载更多（已显示 {len(visible_records)} / 共 {total_cnt} 项）",
                    lambda: self._on_load_more_files(show_all=False),
                    width=230,
                    height=30,
                ).pack(side=tk.LEFT, padx=(0, 8))
                if total_cnt <= 200:
                    self._outline_btn(
                        more_row,
                        "显示全部",
                        lambda: self._on_load_more_files(show_all=True),
                        width=88,
                        height=30,
                    ).pack(side=tk.LEFT)

        self._update_files_bulk_bar()
        host.after(30, host.refresh_scrollbar_state)

    def _on_open_settings_log_kb_menu(self) -> None:
        if self._settings_log_kb_btn is None:
            return
        tasks = self._controller.list_kb_tasks()
        x = self._settings_log_kb_btn.winfo_rootx()
        y = self._settings_log_kb_btn.winfo_rooty() + self._settings_log_kb_btn.winfo_height() + 6
        items: List[Optional[Tuple[Any, ...]]] = [
            (
                "全部知识库",
                lambda: self._on_select_settings_log_kb(ALL_KBS_SCOPE),
                self._settings_log_kb_id == ALL_KBS_SCOPE,
                False,
                "",
                self._settings_log_kb_id == ALL_KBS_SCOPE,
            )
        ]
        if tasks:
            items.append(None)
            for task in tasks:
                is_sel = self._settings_log_kb_id == task.ima_kb_id
                items.append(
                    (
                        task.ima_kb_name,
                        lambda kid=task.ima_kb_id: self._on_select_settings_log_kb(kid),
                        is_sel,
                        False,
                        "",
                        is_sel,
                    )
                )
        self._show_popup_menu(x, y, items, align_above=False)

    def _on_select_settings_log_kb(self, kb_id: str) -> None:
        if self._settings_log_kb_id == kb_id:
            return
        self._settings_log_kb_id = kb_id
        self._settings_logs_limit = SETTINGS_LOGS_PAGE_SIZE
        self._refresh_logs(force=True)

    def _on_settings_log_level_changed(self, level: str) -> None:
        if self._settings_log_level == level:
            return
        self._settings_log_level = level
        self._settings_logs_limit = SETTINGS_LOGS_PAGE_SIZE
        self._refresh_logs(force=True)

    def _on_load_more_settings_logs(self) -> None:
        self._settings_logs_limit += SETTINGS_LOGS_PAGE_SIZE
        self._refresh_logs(force=True)

    def _refresh_logs(self, *, force: bool = False) -> None:
        host = self._settings_logs_host
        if host is None:
            return
        try:
            if not host.winfo_exists():
                return
        except Exception:
            return

        p = self._palette
        # 若先前选中的知识库已被移除，自动回退至全部知识库
        if self._settings_log_kb_id != ALL_KBS_SCOPE and self._controller.config.get_task(self._settings_log_kb_id) is None:
            self._settings_log_kb_id = ALL_KBS_SCOPE

        if self._settings_log_kb_btn is not None:
            try:
                if self._settings_log_kb_btn.winfo_exists():
                    is_filtered = self._settings_log_kb_id != ALL_KBS_SCOPE
                    kb_label = (
                        _truncate_display_text(self._controller.get_kb_name(self._settings_log_kb_id), max_cols=16)
                        if is_filtered
                        else "全部知识库"
                    )
                    self._settings_log_kb_btn.configure(
                        text=f"  {kb_label} ▾  ",
                        fg_color=p.accent_soft_bg if is_filtered else p.btn_bg,
                        text_color=p.accent_soft_fg if is_filtered else p.text_primary,
                        border_color=p.accent_soft_border if is_filtered else p.btn_border,
                    )
            except Exception:
                pass

        all_logs = self._controller.list_logs(limit=200, kb_id=self._settings_log_kb_id)
        counts = self._count_log_levels(all_logs)
        self._sync_log_level_pill_bar(self._settings_log_level_btns, self._settings_log_level, counts)

        if self._settings_log_level == LOG_LEVEL_ALL:
            filtered_logs = all_logs
        else:
            filtered_logs = [lg for lg in all_logs if _classify_log_level(lg.result) == self._settings_log_level]

        total_cnt = len(filtered_logs)
        visible_logs = filtered_logs[: self._settings_logs_limit]
        show_kb_tag = self._settings_log_kb_id == ALL_KBS_SCOPE
        fp = (
            p.mode,
            p.accent_key,
            p.pure_black,
            self._settings_log_kb_id,
            self._settings_log_level,
            self._settings_logs_limit,
            total_cnt,
            tuple((lg.id, lg.created_at, lg.kb_id, lg.action, lg.result, lg.file_name, lg.detail) for lg in visible_logs),
        )
        if not force and fp == self._settings_logs_fp:
            return
        self._settings_logs_fp = fp

        for child in host.winfo_children():
            child.destroy()

        if not visible_logs:
            ctk.CTkLabel(
                host,
                text="当前筛选条件下暂无同步运行日志。",
                font=DesignTokens.FONT_BODY,
                text_color=p.text_muted,
            ).pack(pady=24)
        else:
            for idx, lg in enumerate(visible_logs):
                self._render_log_row(
                    host,
                    lg,
                    show_kb_tag=show_kb_tag,
                    show_divider=(idx < len(visible_logs) - 1),
                )
            if total_cnt > len(visible_logs):
                more_row = ctk.CTkFrame(host, fg_color="transparent")
                more_row.pack(fill=tk.X, pady=(10, 2))
                self._outline_btn(
                    more_row,
                    f"加载更多（已显示 {len(visible_logs)} / 共 {total_cnt} 条）",
                    self._on_load_more_settings_logs,
                    width=230,
                    height=30,
                ).pack(side=tk.LEFT)

        logs_scroll = self._settings_subtab_scrolls.get("logs") or self._settings_scroll
        if logs_scroll is not None:
            logs_scroll.after(30, logs_scroll.refresh_scrollbar_state)

    def _schedule_auto_refresh(self) -> None:
        if not self._quitting:
            self._root.after(3000, self._auto_refresh_tick)

    def _auto_refresh_tick(self) -> None:
        if not self._quitting and not self._busy:
            # 窗口隐藏在托盘时跳过界面轮询重绘，恢复显示时再即时刷新
            try:
                is_visible = bool(self._root.winfo_viewable())
            except Exception:
                is_visible = False
            if is_visible:
                # 当设为“跟随设备”时，定时检测系统深浅主题变化并自动热切换
                if (self._controller.config.theme_mode or "system").lower() == "system":
                    resolved = resolve_theme_mode("system")
                    if resolved != self._palette.mode:
                        self._apply_effective_theme(resolved)
                    else:
                        self._refresh_all()
                else:
                    self._refresh_all()
        self._schedule_auto_refresh()

    # ------------------------------------------------------------------
    # 核心动作
    # ------------------------------------------------------------------
    def _on_primary_toggle(self) -> None:
        snap = self._controller.get_dashboard_snapshot(ALL_KBS_SCOPE)
        if snap.run_state.startswith("运行监控中"):
            self._controller.stop_sync(kb_id=ALL_KBS_SCOPE)
            self._set_status_bar("已停止同步监控。")
            self._refresh_all()
        else:
            self._on_start_all()

    def _format_sync_status_summary(
        self,
        prefix: str,
        scope: str = ALL_KBS_SCOPE,
        *,
        uploaded: int = 0,
        resolved: int = 0,
        summary: Any = None,
    ) -> str:
        """按全局/指定范围的实时统计口径生成底部状态条文案，完整展示各类自动镜像同步成果。"""
        st = self._controller.get_dashboard_snapshot(scope).stats
        manual_del = st.manual_required + st.delete_candidates
        parts: List[str] = []
        if uploaded > 0:
            parts.append(f"上传 {uploaded}")
        if summary is not None:
            if getattr(summary, "folders_created", 0) > 0:
                parts.append(f"新建目录 {summary.folders_created}")
            if getattr(summary, "folders_renamed", 0) > 0:
                parts.append(f"整目录改名 {summary.folders_renamed}")
            if getattr(summary, "folders_deleted", 0) > 0:
                parts.append(f"清理空目录 {summary.folders_deleted}")
            if getattr(summary, "auto_renamed", 0) > 0:
                parts.append(f"自动改名 {summary.auto_renamed}")
            if getattr(summary, "auto_moved", 0) > 0:
                parts.append(f"自动移动 {summary.auto_moved}")
            if getattr(summary, "auto_updated", 0) > 0:
                parts.append(f"覆盖更新 {summary.auto_updated}")
            if getattr(summary, "auto_deleted", 0) > 0:
                parts.append(f"自动删除 {summary.auto_deleted}")
            if getattr(summary, "manual_healed", 0) > 0:
                parts.append(f"自动修复 {summary.manual_healed}")
        if resolved > 0:
            parts.append(f"云端消项 {resolved}")
        parts.append(f"已同步 {st.synced}，待同步 {st.pending}，待处理 {manual_del}，失败 {st.failed}")
        return f"{prefix}：{'；'.join(parts)}"

    def _on_start_all(self) -> None:
        def job() -> str:
            res = self._controller.start_sync(kb_id=ALL_KBS_SCOPE)
            return self._format_sync_status_summary(
                "已开始监控",
                ALL_KBS_SCOPE,
                uploaded=res.uploaded,
                summary=res,
            )

        self._run_async("启动全部知识库同步", job)

    def _on_sync_now(self, scope: str = ALL_KBS_SCOPE) -> None:
        """统一同步动作：先与 IMA 云端核对消项，再扫描本地并执行全自动镜像同步。"""
        label = (
            "立即同步全部知识库"
            if scope == ALL_KBS_SCOPE
            else f"立即同步 {self._controller.get_kb_name(scope)}"
        )

        def job() -> str:
            rec = self._controller.reconcile_remote(kb_id=scope)
            res = self._controller.scan_now(kb_id=scope)
            resolved_total = rec["resolved_manual"] + rec["confirmed_deleted"]
            prefix = (
                "立即同步完成"
                if scope == ALL_KBS_SCOPE
                else f"[{self._controller.get_kb_name(scope)}] 同步完成"
            )
            return self._format_sync_status_summary(
                prefix,
                scope,
                uploaded=res.uploaded,
                resolved=resolved_total,
                summary=res,
            )

        self._run_async(label, job)

    def _on_sync_now_all(self) -> None:
        self._on_sync_now(ALL_KBS_SCOPE)

    def _on_reconcile_filtered(self) -> None:
        self._on_sync_now(self._filter_kb_id)

    def _cancel_delete_uids(self, uids: Sequence[str]) -> None:
        if not uids:
            return
        canceled = sum(1 for uid in uids if self._controller.cancel_delete_candidate(uid))
        if canceled > 0:
            self._selected_file_uids.difference_update(uids)
            self._kb_detail_selected_uids.difference_update(uids)
            self._set_status_bar(f"已取消 {canceled} 个文件的删除提醒，保留云端文件。")
            self._refresh_all()

    def _execute_delete_uids(self, uids: Sequence[str]) -> None:
        if not uids:
            return
        if not messagebox.askyesno(
            "确认删除云端文件",
            f"确定通过后台静默 API 从 IMA 知识库永久删除所选的 {len(uids)} 个云端文件吗？\n"
            "（本地文件不受影响，云端删除后不可恢复）",
            parent=self._root,
        ):
            return

        def job() -> str:
            res = self._controller.execute_delete_candidates(uids)
            deleted = int(res.get("deleted") or 0)
            errors = list(res.get("errors") or [])
            self._selected_file_uids.difference_update(uids)
            self._kb_detail_selected_uids.difference_update(uids)
            if errors:
                raise RuntimeError(f"已删除 {deleted} 个，但有 {len(errors)} 个失败：{errors[0]}")
            return f"已通过后台静默 API 删除 {deleted} 个云端文件。"

        self._run_async("删除 IMA 云端文件", job)

    def _auto_resolve_uids(self, uids: Sequence[str]) -> None:
        if not uids:
            return

        def job() -> str:
            res = self._controller.auto_resolve_manual_files(uids, allow_overwrite_conflict=True)
            resolved = int(res.get("resolved") or 0)
            errors = list(res.get("errors") or [])
            self._selected_file_uids.difference_update(uids)
            self._kb_detail_selected_uids.difference_update(uids)
            if errors:
                raise RuntimeError(f"已自动同步 {resolved} 个，但有 {len(errors)} 个失败：{errors[0]}")
            return f"已自动同步对齐 {resolved} 个文件。"

        self._run_async("自动同步对齐选中文件", job)

    def _delete_remote_only_items(self, items: Sequence[Dict[str, Any]]) -> None:
        if not items:
            return
        sample = str(items[0].get("normalized_title") or items[0].get("title") or "")
        desc = f"「{sample}」" if len(items) == 1 else f"所选的 {len(items)} 个仅云端文件"
        if not messagebox.askyesno(
            "确认清理仅云端文件",
            f"确定从 IMA 知识库永久删除 {desc} 吗？\n（仅删除 IMA 云端多余文件，删除后不可恢复）",
            parent=self._root,
        ):
            return

        def job() -> str:
            res = self._controller.delete_remote_only_items(items)
            deleted = int(res.get("deleted") or 0)
            errors = list(res.get("errors") or [])
            if errors:
                raise RuntimeError(f"已删除 {deleted} 个，但有 {len(errors)} 个失败：{errors[0]}")
            return f"已从 IMA 知识库清理 {deleted} 个仅云端文件。"

        self._run_async("清理 IMA 仅云端文件", job)

    def _ignore_uids(self, uids: Sequence[str]) -> None:
        if not uids:
            return
        count = self._controller.ignore_files(uids)
        if count > 0:
            self._selected_file_uids.difference_update(uids)
            self._kb_detail_selected_uids.difference_update(uids)
            self._set_status_bar(f"已忽略 {count} 个文件，后续不再提醒或上传（可在上方「已忽略」筛选中恢复）。")
            self._refresh_all()

    def _unignore_uids(self, uids: Sequence[str]) -> None:
        if not uids:
            return
        count = self._controller.unignore_files(uids)
        if count > 0:
            self._selected_file_uids.difference_update(uids)
            self._kb_detail_selected_uids.difference_update(uids)
            self._set_status_bar(f"已恢复 {count} 个文件参与同步。")
            self._refresh_all()

    def _open_init_wizard(
        self,
        *,
        preset_kb_id: str = "",
        preset_dirs: Optional[List[str]] = None,
    ) -> None:
        def _after_init() -> None:
            self._rebuild_overview_channels(force=True)
            self._rebuild_kbs_page(force=True)
            self._rebuild_kb_detail(force=True)
            self._refresh_all()

        InitWizardDialog(
            self._root,
            self._controller,
            on_completed=_after_init,
            preset_kb_id=preset_kb_id,
            preset_dirs=preset_dirs,
        )

    @staticmethod
    def _open_path(target: Path) -> None:
        target.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(target))
        except Exception as exc:
            logger.warning("打开目录失败: %s", exc)

    def run(self) -> None:
        self._root.mainloop()


def launch_app(*, start_minimized: bool = False) -> None:
    setup_logging()
    guard = SingleInstanceGuard()
    if not guard.acquire():
        logger.info("检测到 IMA Sync 已在运行中，阻止重复启动。")
        if not start_minimized:
            woke = guard.notify_existing()
            msg = (
                "IMA Sync 已在运行中，请勿重复打开。\n\n已为您切换到当前运行中的窗口。"
                if woke
                else "IMA Sync 已在运行中，请勿重复打开。\n\n请在任务栏或右下角系统托盘中查看。"
            )
            try:
                ctypes.windll.user32.MessageBoxW(0, msg, "IMA Sync", 0x40040)
            except Exception:
                pass
        return

    try:
        app = NormSyncApp(start_minimized=start_minimized, instance_guard=guard)
        app.run()
    finally:
        guard.release()
