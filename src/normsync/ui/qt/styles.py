"""PySide6 (Qt 6) MuseLink 主题样式表、Windows 11 原生 DWM 标题栏与高分屏矢量图标绘制。"""

from __future__ import annotations

import ctypes
import math
from pathlib import Path
import sys
from typing import Dict, Optional, Tuple

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QBrush,
    QColor,
    QIcon,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
)
from PySide6.QtWidgets import QWidget

from normsync.ui.theme import DesignTokens, ThemePalette

_PIXMAP_CACHE: Dict[Tuple[str, str, int, int, str], QPixmap] = {}


def set_windows_app_user_model_id() -> None:
    """为进程设置独立 AppUserModelID，确保 Windows 任务栏显示 IMA Sync 自身图标。"""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("IMASync.Desktop.App")
    except Exception:
        pass


def apply_windows_titlebar_theme(
    widget: QWidget,
    *,
    dark: bool,
    hide_caption: bool = False,
) -> None:
    """设置 Windows 11 原生深/浅色标题栏，可选隐藏主窗左上角重复图标与标题文字。"""
    if sys.platform != "win32":
        return
    try:
        hwnd = int(widget.winId())
        if not hwnd:
            return
        value = ctypes.c_int(1 if dark else 0)
        for attr in (20, 19):
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, attr, ctypes.byref(value), ctypes.sizeof(value)
            )
        if hide_caption:
            # WTA_NONCLIENT = 1; WTNCA_NODRAWCAPTION (0x1) | WTNCA_NODRAWICON (0x2)
            wta_flags = 0x00000001 | 0x00000002
            opts = (ctypes.c_uint32 * 2)(wta_flags, wta_flags)
            ctypes.windll.uxtheme.SetWindowThemeAttribute(
                hwnd, 1, ctypes.byref(opts), ctypes.sizeof(opts)
            )
            ctypes.windll.user32.SetWindowPos(
                hwnd, 0, 0, 0, 0, 0, 0x0002 | 0x0001 | 0x0004 | 0x0020
            )
    except Exception:
        pass


def _find_app_ico() -> Optional[Path]:
    candidates = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "assets" / "app.ico")
        candidates.append(Path(sys.executable).resolve().parent / "assets" / "app.ico")
    root = Path(__file__).resolve().parents[4]
    candidates.append(root / "assets" / "app.ico")
    for p in candidates:
        if p.is_file():
            return p
    return None


def render_brand_pixmap(size: int = 24) -> QPixmap:
    """绘制高分屏抗锯齿 IMA Sync 品牌图标（无外部文件依赖时的兜底及侧栏矢量渲染）。"""
    key = ("brand", "", size, 0, "")
    cached = _PIXMAP_CACHE.get(key)
    if cached is not None:
        return cached

    ico = _find_app_ico()
    if ico is not None:
        qicon = QIcon(str(ico))
        pm = qicon.pixmap(size, size)
        if not pm.isNull():
            _PIXMAP_CACHE[key] = pm
            return pm

    dpr = 2.0
    px = int(round(size * dpr))
    pm = QPixmap(px, px)
    pm.setDevicePixelRatio(dpr)
    pm.fill(Qt.GlobalColor.transparent)

    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    s = float(size)
    bg_rect = QRectF(0.5, 0.5, s - 1.0, s - 1.0)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor("#2563EB"))
    painter.drawRoundedRect(bg_rect, s * 0.25, s * 0.25)

    pen = QPen(QColor("#FFFFFF"), max(1.6, s * 0.09))
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)

    arc_r = s * 0.28
    arc_rect = QRectF(s * 0.5 - arc_r, s * 0.5 - arc_r, arc_r * 2, arc_r * 2)
    painter.drawArc(arc_rect, 35 * 16, 130 * 16)
    painter.drawArc(arc_rect, 215 * 16, 130 * 16)

    painter.end()
    _PIXMAP_CACHE[key] = pm
    return pm


def get_app_qicon() -> QIcon:
    """返回主窗口与系统托盘统一使用的 QIcon。"""
    ico = _find_app_ico()
    if ico is not None:
        icon = QIcon(str(ico))
        if not icon.isNull():
            return icon
    icon = QIcon()
    for sz in (16, 24, 32, 48, 64):
        icon.addPixmap(render_brand_pixmap(sz))
    return icon


def render_vector_pixmap(
    kind: str,
    color_hex: str,
    size: int = 18,
    *,
    angle_deg: float = 0.0,
    extra: str = "",
) -> QPixmap:
    """使用 Qt QPainter 在 2x DPR 下绘制极清抗锯齿线性图标。"""
    angle_key = int(round(angle_deg)) % 360
    cache_key = (kind, color_hex.lower(), size, angle_key, extra)
    cached = _PIXMAP_CACHE.get(cache_key)
    if cached is not None:
        return cached

    dpr = 2.0
    px = int(round(size * dpr))
    pm = QPixmap(px, px)
    pm.setDevicePixelRatio(dpr)
    pm.fill(Qt.GlobalColor.transparent)

    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

    s = float(size)
    if angle_key != 0:
        painter.translate(s / 2.0, s / 2.0)
        painter.rotate(float(angle_key))
        painter.translate(-s / 2.0, -s / 2.0)

    col = QColor(color_hex)
    stroke = max(1.5, s * 0.095)
    pen = QPen(col, stroke)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)

    if kind == "overview":
        # 2x2 圆角小方块网格
        pad = s * 0.14
        gap = s * 0.12
        cell = (s - 2 * pad - gap) / 2.0
        rad = max(1.5, cell * 0.28)
        for r in range(2):
            for c in range(2):
                x = pad + c * (cell + gap)
                y = pad + r * (cell + gap)
                painter.drawRoundedRect(QRectF(x, y, cell, cell), rad, rad)

    elif kind == "kb":
        # 文件夹轮廓
        path = QPainterPath()
        x0, y0 = s * 0.12, s * 0.22
        x1, y1 = s * 0.88, s * 0.80
        tab_x = s * 0.44
        tab_y = s * 0.34
        path.moveTo(x0, y0 + s * 0.08)
        path.quadTo(x0, y0, x0 + s * 0.08, y0)
        path.lineTo(tab_x - s * 0.04, y0)
        path.lineTo(tab_x + s * 0.05, tab_y)
        path.lineTo(x1 - s * 0.08, tab_y)
        path.quadTo(x1, tab_y, x1, tab_y + s * 0.08)
        path.lineTo(x1, y1 - s * 0.08)
        path.quadTo(x1, y1, x1 - s * 0.08, y1)
        path.lineTo(x0 + s * 0.08, y1)
        path.quadTo(x0, y1, x0, y1 - s * 0.08)
        path.closeSubpath()
        painter.drawPath(path)

    elif kind in ("sync", "refresh"):
        # 双弧双向循环箭头
        r = s * 0.33
        cx, cy = s * 0.5, s * 0.5
        rect = QRectF(cx - r, cy - r, r * 2, r * 2)
        painter.drawArc(rect, 35 * 16, 130 * 16)
        painter.drawArc(rect, 215 * 16, 130 * 16)
        # 上方箭头尖（在 35 度处）
        ah = s * 0.13
        for deg in (35.0, 215.0):
            rad = math.radians(deg)
            tx = cx + r * math.cos(rad)
            ty = cy - r * math.sin(rad)
            # 顺时针切线方向
            t_rad = rad - math.pi / 2.0
            p1 = QPointF(tx - ah * math.cos(t_rad - 0.65), ty + ah * math.sin(t_rad - 0.65))
            p2 = QPointF(tx - ah * math.cos(t_rad + 0.65), ty + ah * math.sin(t_rad + 0.65))
            painter.drawLine(QPointF(tx, ty), p1)
            painter.drawLine(QPointF(tx, ty), p2)

    elif kind == "settings":
        # 现代极简齿轮
        cx, cy = s * 0.5, s * 0.5
        inner_r = s * 0.14
        outer_r = s * 0.29
        tooth_r = s * 0.38
        painter.drawEllipse(QPointF(cx, cy), inner_r, inner_r)
        painter.drawEllipse(QPointF(cx, cy), outer_r, outer_r)
        for i in range(6):
            ang = math.radians(i * 60.0)
            p1 = QPointF(cx + outer_r * math.cos(ang), cy + outer_r * math.sin(ang))
            p2 = QPointF(cx + tooth_r * math.cos(ang), cy + tooth_r * math.sin(ang))
            painter.drawLine(p1, p2)

    elif kind in ("sidebar_collapse", "sidebar_expand"):
        # 圆角矩形 + 左侧竖线 + 向左/向右小箭头
        rect = QRectF(s * 0.12, s * 0.16, s * 0.76, s * 0.68)
        painter.drawRoundedRect(rect, s * 0.12, s * 0.12)
        div_x = s * 0.38
        painter.drawLine(QPointF(div_x, s * 0.16), QPointF(div_x, s * 0.84))
        my = s * 0.50
        if kind == "sidebar_collapse":
            painter.drawLine(QPointF(s * 0.68, my - s * 0.12), QPointF(s * 0.54, my))
            painter.drawLine(QPointF(s * 0.54, my), QPointF(s * 0.68, my + s * 0.12))
        else:
            painter.drawLine(QPointF(s * 0.56, my - s * 0.12), QPointF(s * 0.70, my))
            painter.drawLine(QPointF(s * 0.70, my), QPointF(s * 0.56, my + s * 0.12))

    elif kind == "sort":
        # 三条递减水平排序线
        for y_ratio, w_ratio in ((0.28, 0.72), (0.50, 0.52), (0.72, 0.32)):
            x0 = s * 0.14
            y = s * y_ratio
            painter.drawLine(QPointF(x0, y), QPointF(x0 + s * w_ratio, y))

    elif kind == "add_circle":
        cx, cy = s * 0.5, s * 0.5
        r = s * 0.37
        painter.drawEllipse(QPointF(cx, cy), r, r)
        arm = s * 0.17
        painter.drawLine(QPointF(cx - arm, cy), QPointF(cx + arm, cy))
        painter.drawLine(QPointF(cx, cy - arm), QPointF(cx, cy + arm))

    elif kind == "more_vert":
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(col)
        dot_r = max(1.3, s * 0.075)
        cx = s * 0.5
        for yr in (0.24, 0.50, 0.76):
            painter.drawEllipse(QPointF(cx, s * yr), dot_r, dot_r)

    elif kind == "info":
        cx, cy = s * 0.5, s * 0.5
        r = s * 0.37
        painter.drawEllipse(QPointF(cx, cy), r, r)
        painter.drawLine(QPointF(cx, cy - s * 0.02), QPointF(cx, cy + s * 0.18))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(col)
        painter.drawEllipse(QPointF(cx, cy - s * 0.15), max(1.1, s * 0.06), max(1.1, s * 0.06))

    elif kind == "file":
        path = QPainterPath()
        x0, y0, x1, y1 = s * 0.22, s * 0.14, s * 0.78, s * 0.86
        fold = s * 0.20
        path.moveTo(x0, y0)
        path.lineTo(x1 - fold, y0)
        path.lineTo(x1, y0 + fold)
        path.lineTo(x1, y1)
        path.lineTo(x0, y1)
        path.closeSubpath()
        painter.drawPath(path)
        painter.drawLine(QPointF(x1 - fold, y0), QPointF(x1 - fold, y0 + fold))
        painter.drawLine(QPointF(x1 - fold, y0 + fold), QPointF(x1, y0 + fold))

    elif kind == "folder_open":
        painter.drawRoundedRect(QRectF(s * 0.12, s * 0.28, s * 0.76, s * 0.52), s * 0.10, s * 0.10)
        painter.drawLine(QPointF(s * 0.16, s * 0.28), QPointF(s * 0.44, s * 0.20))

    elif kind == "check":
        painter.drawLine(QPointF(s * 0.20, s * 0.52), QPointF(s * 0.42, s * 0.74))
        painter.drawLine(QPointF(s * 0.42, s * 0.74), QPointF(s * 0.80, s * 0.28))

    elif kind == "trash":
        painter.drawLine(QPointF(s * 0.18, s * 0.28), QPointF(s * 0.82, s * 0.28))
        painter.drawLine(QPointF(s * 0.36, s * 0.18), QPointF(s * 0.64, s * 0.18))
        painter.drawRoundedRect(QRectF(s * 0.26, s * 0.28, s * 0.48, s * 0.54), s * 0.08, s * 0.08)

    elif kind == "plus":
        cx, cy = s * 0.5, s * 0.5
        arm = s * 0.28
        painter.drawLine(QPointF(cx - arm, cy), QPointF(cx + arm, cy))
        painter.drawLine(QPointF(cx, cy - arm), QPointF(cx, cy + arm))

    elif kind == "swatch":
        # 圆形强调色色块；extra 为外环颜色时表示选中态
        cx, cy = s * 0.5, s * 0.5
        if extra:
            ring_pen = QPen(QColor(extra), max(1.8, s * 0.08))
            painter.setPen(ring_pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(QPointF(cx, cy), s * 0.43, s * 0.43)
            dot_r = s * 0.28
        else:
            dot_r = s * 0.36
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(col)
        painter.drawEllipse(QPointF(cx, cy), dot_r, dot_r)

    painter.end()
    _PIXMAP_CACHE[cache_key] = pm
    return pm


def render_vector_icon(
    kind: str,
    color_hex: str,
    size: int = 18,
    *,
    angle_deg: float = 0.0,
    extra: str = "",
) -> QIcon:
    return QIcon(render_vector_pixmap(kind, color_hex, size, angle_deg=angle_deg, extra=extra))


def build_stylesheet(p: ThemePalette) -> str:
    """根据 ThemePalette 生成整套 MuseLink 极简深/浅/纯黑 Qt 样式表（支持毫秒级热切换）。"""
    t = DesignTokens
    thumb_col = "rgba(161, 161, 170, 0.28)" if p.mode == "dark" else "rgba(82, 82, 91, 0.24)"
    thumb_hover = "rgba(161, 161, 170, 0.48)" if p.mode == "dark" else "rgba(82, 82, 91, 0.44)"

    return f"""
    QMainWindow, QDialog {{
        background-color: {p.bg};
        color: {p.text_primary};
        font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
        font-size: 12px;
    }}
    QWidget {{
        color: {p.text_primary};
        font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    }}
    QLabel {{
        background: transparent;
        border: none;
    }}

    /* ── 侧边栏 ── */
    QFrame#sidebar {{
        background-color: {p.sidebar_bg};
        border: none;
        border-right: 1px solid {p.card_border};
    }}
    QLabel#brandTitle {{
        font-size: 16px;
        font-weight: 700;
        color: {p.text_primary};
    }}
    QPushButton[role="navBtn"] {{
        background-color: transparent;
        color: {p.text_secondary};
        border: 1px solid transparent;
        border-radius: {t.R_CONTROL}px;
        font-size: 13px;
        font-weight: 500;
        padding: 0 12px;
        text-align: left;
    }}
    QPushButton[role="navBtn"]:hover {{
        background-color: {p.nav_hover};
        color: {p.text_primary};
    }}
    QPushButton[role="navBtn"][active="true"] {{
        background-color: {p.accent_soft_bg};
        color: {p.accent_soft_fg};
        border: 1px solid {p.accent_soft_border};
        font-weight: 700;
    }}
    QPushButton[role="navBtn"][collapsed="true"] {{
        padding: 0px;
        text-align: center;
    }}
    QPushButton[role="sidebarToggle"] {{
        background-color: transparent;
        color: {p.text_muted};
        border: none;
        border-radius: {t.R_CONTROL}px;
        font-size: 12px;
        padding: 0 12px;
        text-align: left;
    }}
    QPushButton[role="sidebarToggle"]:hover {{
        background-color: {p.nav_hover};
        color: {p.text_primary};
    }}
    QPushButton[role="sidebarToggle"][collapsed="true"] {{
        padding: 0px;
        text-align: center;
    }}

    /* ── 卡片与容器 ── */
    QFrame[role="card"] {{
        background-color: {p.card_bg};
        border: 1px solid {p.card_border};
        border-radius: {t.R_CARD}px;
    }}
    QFrame[role="heroCard"] {{
        background-color: {p.card_bg};
        border: 1px solid {p.card_border};
        border-radius: {t.R_HERO}px;
    }}
    QFrame[role="clickableCard"] {{
        background-color: {p.card_bg};
        border: 1px solid {p.card_border};
        border-radius: {t.R_CARD}px;
    }}
    QFrame[role="clickableCard"]:hover {{
        background-color: {p.kpi_hover_bg};
        border: 1px solid {p.btn_border};
    }}
    QFrame[role="alertBanner"] {{
        background-color: {p.pill_red_bg};
        border: 1px solid {p.pill_red_border};
        border-radius: {t.R_CONTROL}px;
    }}
    QFrame[role="bulkBar"] {{
        background-color: {p.input_bg};
        border: 1px solid {p.accent_soft_border};
        border-radius: {t.R_CONTROL}px;
    }}
    QFrame[role="fileRow"] {{
        background-color: transparent;
        border: 1px solid transparent;
        border-radius: 10px;
    }}
    QFrame[role="fileRow"]:hover {{
        background-color: {p.kpi_hover_bg};
        border: 1px solid {p.divider};
    }}
    QFrame[role="fileRow"][selected="true"] {{
        background-color: {p.accent_soft_bg};
        border: 1px solid {p.accent_soft_border};
    }}
    QFrame[role="addDirRow"] {{
        background-color: transparent;
        border-radius: 8px;
    }}
    QFrame[role="addDirRow"]:hover {{
        background-color: {p.kpi_hover_bg};
    }}
    QFrame[role="divider"] {{
        background-color: {p.divider};
        border: none;
    }}

    /* ── 文字层级 ── */
    QLabel[role="pageTitle"] {{
        font-size: 18px;
        font-weight: 700;
        color: {p.text_primary};
    }}
    QLabel[role="heroTitle"] {{
        font-size: 20px;
        font-weight: 700;
        color: {p.text_primary};
    }}
    QLabel[role="metricValue"] {{
        font-size: 24px;
        font-weight: 700;
        color: {p.text_primary};
    }}
    QLabel[role="cardTitle"] {{
        font-size: 14px;
        font-weight: 700;
        color: {p.text_primary};
    }}
    QLabel[role="sectionLabel"] {{
        font-size: 12px;
        font-weight: 700;
        color: {p.text_muted};
    }}
    QLabel[role="bodyBold"] {{
        font-size: 12px;
        font-weight: 700;
        color: {p.text_primary};
    }}
    QLabel[role="body"] {{
        font-size: 12px;
        color: {p.text_primary};
    }}
    QLabel[role="secondary"] {{
        font-size: 12px;
        color: {p.text_secondary};
    }}
    QLabel[role="caption"] {{
        font-size: 11px;
        color: {p.text_muted};
    }}
    QLabel[role="captionSecondary"] {{
        font-size: 11px;
        color: {p.text_secondary};
    }}
    QLabel[role="micro"] {{
        font-size: 10px;
        color: {p.text_muted};
    }}
    QLabel[role="mono"] {{
        font-family: "Consolas", "Cascadia Mono", monospace;
        font-size: 11px;
        color: {p.text_secondary};
    }}
    QLabel[role="monoPrimary"] {{
        font-family: "Consolas", "Cascadia Mono", monospace;
        font-size: 11px;
        color: {p.text_primary};
    }}
    QLabel[role="crumbLink"] {{
        font-size: 18px;
        color: {p.text_muted};
    }}
    QLabel[role="crumbLink"]:hover {{
        color: {p.text_primary};
    }}

    /* ── 按钮体系 ── */
    QPushButton[role="ctaBtn"] {{
        background-color: {p.cta_bg};
        color: {p.cta_fg};
        border: none;
        border-radius: 9px;
        font-size: 12px;
        font-weight: 700;
        padding: 0 14px;
    }}
    QPushButton[role="ctaBtn"]:hover {{
        background-color: {p.cta_hover};
    }}
    QPushButton[role="ctaBtn"]:disabled {{
        background-color: {p.pill_muted_bg};
        color: {p.text_muted};
    }}
    QPushButton[role="outlineBtn"] {{
        background-color: {p.btn_bg};
        color: {p.btn_fg};
        border: 1px solid {p.btn_border};
        border-radius: 9px;
        font-size: 12px;
        padding: 0 12px;
    }}
    QPushButton[role="outlineBtn"]:hover {{
        background-color: {p.btn_hover};
    }}
    QPushButton[role="rowBtn"] {{
        background-color: {p.btn_bg};
        color: {p.text_secondary};
        border: 1px solid {p.btn_border};
        border-radius: 8px;
        font-size: 11px;
        padding: 0 10px;
    }}
    QPushButton[role="rowBtn"]:hover {{
        background-color: {p.btn_hover};
        color: {p.text_primary};
    }}
    QPushButton[role="dangerBtn"] {{
        background-color: {p.btn_bg};
        color: {p.accent_red};
        border: 1px solid {p.btn_border};
        border-radius: 8px;
        font-size: 11px;
        font-weight: 600;
        padding: 0 10px;
    }}
    QPushButton[role="dangerBtn"]:hover {{
        background-color: {p.pill_red_bg};
        border-color: {p.pill_red_border};
    }}
    QPushButton[role="ghostBtn"] {{
        background-color: transparent;
        color: {p.text_muted};
        border: none;
        border-radius: 7px;
        font-size: 11px;
        padding: 0 8px;
    }}
    QPushButton[role="ghostBtn"]:hover {{
        background-color: {p.btn_hover};
        color: {p.text_primary};
    }}
    QPushButton[role="ghostAccentBtn"] {{
        background-color: transparent;
        color: {p.accent_soft_fg};
        border: none;
        border-radius: 7px;
        font-size: 11px;
        font-weight: 600;
        padding: 0 8px;
    }}
    QPushButton[role="ghostAccentBtn"]:hover {{
        background-color: {p.btn_hover};
    }}

    /* ── 顶部胶囊工具组与纯圆图标按钮 ── */
    QFrame[role="toolbarGroup"] {{
        background-color: {p.btn_bg};
        border: 1px solid {p.btn_border};
        border-radius: 18px;
    }}
    QPushButton[role="toolbarIconBtn"] {{
        background-color: transparent;
        border: none;
        border-radius: 13px;
        padding: 0px;
    }}
    QPushButton[role="toolbarIconBtn"]:hover {{
        background-color: {p.btn_hover};
    }}
    QPushButton[role="toolbarIconBtn"][busy="true"] {{
        background-color: {p.accent_soft_bg};
    }}
    QPushButton[role="iconCircleBtn"] {{
        background-color: {p.btn_bg};
        border: 1px solid {p.btn_border};
        border-radius: 18px;
        padding: 0px;
    }}
    QPushButton[role="iconCircleBtn"]:hover {{
        background-color: {p.btn_hover};
    }}
    QPushButton[role="iconCircleBtn"][busy="true"] {{
        background-color: {p.accent_soft_bg};
        border-color: {p.accent_soft_border};
    }}
    QPushButton[role="miniCircleBtn"] {{
        background-color: transparent;
        border: none;
        border-radius: 12px;
        padding: 0px;
    }}
    QPushButton[role="miniCircleBtn"]:hover {{
        background-color: {p.btn_hover};
    }}
    QPushButton[role="miniCircleBtn"][busy="true"] {{
        background-color: {p.accent_soft_bg};
    }}

    /* ── 二级导航与筛选胶囊 ── */
    QPushButton[role="subtabBtn"] {{
        background-color: transparent;
        color: {p.text_secondary};
        border: 1px solid transparent;
        border-radius: {t.R_CONTROL}px;
        font-size: 12px;
        padding: 0 12px;
    }}
    QPushButton[role="subtabBtn"]:hover {{
        background-color: {p.nav_hover};
        color: {p.text_primary};
    }}
    QPushButton[role="subtabBtn"][active="true"] {{
        background-color: {p.accent_soft_bg};
        color: {p.accent_soft_fg};
        border: 1px solid {p.accent_soft_border};
        font-weight: 700;
    }}

    QPushButton[role="scopePill"] {{
        background-color: {p.btn_bg};
        color: {p.text_secondary};
        border: 1px solid {p.btn_border};
        border-radius: 15px;
        font-size: 12px;
        padding: 0 12px;
    }}
    QPushButton[role="scopePill"]:hover {{
        background-color: {p.btn_hover};
        color: {p.text_primary};
    }}
    QPushButton[role="scopePill"][active="true"] {{
        background-color: {p.accent_soft_bg};
        color: {p.accent_soft_fg};
        border: 1px solid {p.accent_soft_border};
        font-weight: 700;
    }}

    QPushButton[role="filterPill"] {{
        background-color: {p.btn_bg};
        color: {p.text_secondary};
        border: 1px solid {p.btn_border};
        border-radius: 14px;
        font-size: 11px;
        padding: 0 11px;
    }}
    QPushButton[role="filterPill"]:hover {{
        background-color: {p.btn_hover};
    }}
    QPushButton[role="filterPill"][tone="active"] {{
        background-color: {p.cta_bg};
        color: {p.cta_fg};
        border: 1px solid {p.cta_bg};
        font-weight: 700;
    }}
    QPushButton[role="filterPill"][tone="active"]:hover {{
        background-color: {p.cta_hover};
    }}
    QPushButton[role="filterPill"][tone="red"] {{
        background-color: {p.pill_red_bg};
        color: {p.pill_red_fg};
        border: 1px solid {p.pill_red_border};
    }}
    QPushButton[role="filterPill"][tone="red"]:hover {{
        background-color: {p.pill_red_hover};
    }}
    QPushButton[role="filterPill"][tone="amber"] {{
        background-color: {p.pill_amber_bg};
        color: {p.pill_amber_fg};
        border: 1px solid {p.pill_amber_border};
    }}
    QPushButton[role="filterPill"][tone="amber"]:hover {{
        background-color: {p.pill_amber_hover};
    }}
    QPushButton[role="filterPill"][tone="green"] {{
        background-color: {p.pill_green_bg};
        color: {p.pill_green_fg};
        border: 1px solid {p.pill_green_border};
    }}
    QPushButton[role="filterPill"][tone="green"]:hover {{
        background-color: {p.pill_green_hover};
    }}

    QPushButton[role="statChip"] {{
        background-color: {p.card_bg};
        color: {p.text_secondary};
        border: 1px solid {p.card_border};
        border-radius: 12px;
        font-size: 11px;
        padding: 0 9px;
    }}
    QPushButton[role="statChip"]:hover {{
        background-color: {p.btn_hover};
    }}
    QPushButton[role="statChip"][tone="green"] {{
        background-color: {p.pill_green_bg};
        color: {p.pill_green_fg};
        border: 1px solid {p.pill_green_border};
    }}
    QPushButton[role="statChip"][tone="amber"] {{
        background-color: {p.pill_amber_bg};
        color: {p.pill_amber_fg};
        border: 1px solid {p.pill_amber_border};
    }}
    QPushButton[role="statChip"][tone="red"] {{
        background-color: {p.pill_red_bg};
        color: {p.pill_red_fg};
        border: 1px solid {p.pill_red_border};
    }}

    /* ── 分段选择器 ── */
    QFrame[role="segTrack"] {{
        background-color: {p.input_bg};
        border: 1px solid {p.input_border};
        border-radius: 10px;
    }}
    QPushButton[role="segBtn"] {{
        background-color: transparent;
        color: {p.text_muted};
        border: 1px solid transparent;
        border-radius: 7px;
        font-size: 12px;
        padding: 0 10px;
    }}
    QPushButton[role="segBtn"]:hover {{
        background-color: {p.nav_hover};
        color: {p.text_primary};
    }}
    QPushButton[role="segBtn"][active="true"] {{
        background-color: {p.accent_soft_bg};
        color: {p.accent_soft_fg};
        border: 1px solid {p.accent_soft_border};
        font-weight: 700;
    }}

    /* ── 输入框、下拉框、列表、复选框 ── */
    QLineEdit {{
        background-color: {p.input_bg};
        color: {p.text_primary};
        border: 1px solid {p.input_border};
        border-radius: 8px;
        padding: 4px 10px;
        font-size: 12px;
        selection-background-color: {p.accent};
        selection-color: {p.accent_fg};
    }}
    QLineEdit:focus {{
        border: 1px solid {p.accent};
    }}
    QPlainTextEdit {{
        background-color: {p.input_bg};
        color: {p.text_primary};
        border: 1px solid {p.input_border};
        border-radius: 10px;
        padding: 8px 10px;
        font-family: "Microsoft YaHei UI", "Consolas", sans-serif;
        font-size: 12px;
    }}
    QListWidget {{
        background-color: {p.input_bg};
        color: {p.text_primary};
        border: 1px solid {p.input_border};
        border-radius: 10px;
        padding: 4px;
        outline: none;
        font-family: "Consolas", monospace;
        font-size: 11px;
    }}
    QListWidget::item {{
        padding: 5px 8px;
        border-radius: 6px;
    }}
    QListWidget::item:selected {{
        background-color: {p.accent_soft_bg};
        color: {p.accent_soft_fg};
    }}
    QComboBox {{
        background-color: {p.input_bg};
        color: {p.text_primary};
        border: 1px solid {p.input_border};
        border-radius: 8px;
        padding: 4px 12px;
        font-size: 12px;
    }}
    QComboBox:hover {{
        border-color: {p.btn_border};
    }}
    QComboBox::drop-down {{
        border: none;
        width: 24px;
    }}
    QComboBox QAbstractItemView {{
        background-color: {p.card_bg};
        color: {p.text_primary};
        border: 1px solid {p.card_border};
        border-radius: 8px;
        selection-background-color: {p.accent_soft_bg};
        selection-color: {p.accent_soft_fg};
        outline: none;
        padding: 4px;
    }}
    QCheckBox {{
        color: {p.text_secondary};
        font-size: 12px;
        spacing: 8px;
    }}
    QCheckBox::indicator {{
        width: 16px;
        height: 16px;
        border-radius: 4px;
        border: 1px solid {p.btn_border};
        background-color: {p.input_bg};
    }}
    QCheckBox::indicator:checked {{
        background-color: {p.cta_bg};
        border-color: {p.cta_bg};
    }}

    /* ── 现代圆角弹出菜单 & Tooltip ── */
    QMenu {{
        background-color: {p.nav_bg if p.mode == 'dark' else p.card_bg};
        color: {p.text_primary};
        border: 1px solid {p.card_border};
        border-radius: 10px;
        padding: 5px;
    }}
    QMenu::item {{
        padding: 6px 14px 6px 10px;
        border-radius: 7px;
        font-size: 12px;
        background-color: transparent;
    }}
    QMenu::item:selected {{
        background-color: {p.nav_hover};
        color: {p.text_primary};
    }}
    QMenu::separator {{
        height: 1px;
        background-color: {p.divider};
        margin: 4px 8px;
    }}
    QToolTip {{
        background-color: {p.nav_bg if p.mode == 'dark' else p.card_bg};
        color: {p.text_primary};
        border: 1px solid {p.card_border};
        border-radius: 7px;
        padding: 5px 10px;
        font-size: 12px;
    }}

    /* ── 滚动区与超细现代滚动条 ── */
    QScrollArea {{
        background: transparent;
        border: none;
    }}
    QScrollArea > QWidget > QWidget {{
        background: transparent;
    }}
    QScrollBar:vertical {{
        background: transparent;
        width: 8px;
        margin: 2px 1px 2px 1px;
    }}
    QScrollBar::handle:vertical {{
        background: {thumb_col};
        border-radius: 3px;
        min-height: 28px;
    }}
    QScrollBar::handle:vertical:hover {{
        background: {thumb_hover};
    }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
        background: transparent;
        height: 0px;
    }}
    QScrollBar:horizontal {{
        background: transparent;
        height: 8px;
        margin: 1px 2px 1px 2px;
    }}
    QScrollBar::handle:horizontal {{
        background: {thumb_col};
        border-radius: 3px;
        min-width: 28px;
    }}
    QScrollBar::handle:horizontal:hover {{
        background: {thumb_hover};
    }}
    QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal,
    QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
        background: transparent;
        width: 0px;
    }}
    """
