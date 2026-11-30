"""IMA Sync 统一设计系统（参考 FlClash / prism_ui 的 Material You + iOS 极简规范）。

提供单一真源的设计令牌（DesignTokens）、基于强调色种子的深/浅/OLED纯黑主题生成器、
4x 超采样矢量图标绘制以及 ttk.Treeview 样式适配。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import math
import sys
from typing import TYPE_CHECKING, Dict, List, Tuple

if TYPE_CHECKING:
    from tkinter import ttk

from PIL import Image, ImageDraw


class DesignTokens:
    """全应用统一的间距（4px 网格）、圆角阶梯与字体层级令牌。"""

    # 布局与 4px 间距阶梯
    SIDEBAR_WIDTH = 172
    SIDEBAR_COLLAPSED_WIDTH = 64
    BREAKPOINT_COMPACT = 880
    PAD_PAGE_X = 24
    PAD_PAGE_Y = 20
    PAD_CARD_X = 18
    PAD_CARD_Y = 14
    GAP_SECTION = 14
    GAP_CARD = 10
    GAP_INLINE = 8

    # 4 级圆角阶梯（对齐 FlClash / prism_ui 的柔和连续圆角比例）
    R_HERO = 16
    R_CARD = 14
    R_CONTROL = 10
    R_PILL = 12
    R_TOOLBAR = 18

    # 字体层级（全应用严禁散落硬编码字号）
    FONT_BRAND = ("Microsoft YaHei UI", 16, "bold")
    FONT_PAGE_TITLE = ("Microsoft YaHei UI", 18, "bold")
    FONT_HERO_TITLE = ("Microsoft YaHei UI", 20, "bold")
    FONT_METRIC = ("Microsoft YaHei UI", 24, "bold")
    FONT_CARD_TITLE = ("Microsoft YaHei UI", 14, "bold")
    FONT_NAV = ("Microsoft YaHei UI", 13)
    FONT_NAV_ACTIVE = ("Microsoft YaHei UI", 13, "bold")
    FONT_BODY = ("Microsoft YaHei UI", 12)
    FONT_BODY_BOLD = ("Microsoft YaHei UI", 12, "bold")
    FONT_CAPTION = ("Microsoft YaHei UI", 11)
    FONT_BADGE = ("Microsoft YaHei UI", 10, "bold")
    FONT_MICRO = ("Microsoft YaHei UI", 10)
    FONT_MONO = ("Consolas", 11)


@dataclass(frozen=True)
class AccentSpec:
    """单个主题强调色种子在深色/浅色下的完整语义映射。"""

    key: str
    label: str
    swatch: str
    dark_accent: str
    dark_hover: str
    dark_fg: str
    dark_soft_bg: str
    dark_soft_border: str
    dark_soft_fg: str
    light_accent: str
    light_hover: str
    light_fg: str
    light_soft_bg: str
    light_soft_border: str
    light_soft_fg: str


ACCENT_PRESET_LIST: List[AccentSpec] = [
    AccentSpec(
        key="blue",
        label="晴空蓝",
        swatch="#3B82F6",
        dark_accent="#3B82F6",
        dark_hover="#60A5FA",
        dark_fg="#FFFFFF",
        dark_soft_bg="#17243A",
        dark_soft_border="#243B61",
        dark_soft_fg="#60A5FA",
        light_accent="#007AFF",
        light_hover="#0066D6",
        light_fg="#FFFFFF",
        light_soft_bg="#E8F2FF",
        light_soft_border="#BFDBFE",
        light_soft_fg="#0066D6",
    ),
    AccentSpec(
        key="emerald",
        label="翡翠绿",
        swatch="#10B981",
        dark_accent="#10B981",
        dark_hover="#34D399",
        dark_fg="#052E16",
        dark_soft_bg="#0F2920",
        dark_soft_border="#16503C",
        dark_soft_fg="#34D399",
        light_accent="#059669",
        light_hover="#047857",
        light_fg="#FFFFFF",
        light_soft_bg="#E6F7F0",
        light_soft_border="#A7F3D0",
        light_soft_fg="#047857",
    ),
    AccentSpec(
        key="violet",
        label="紫罗兰",
        swatch="#8B5CF6",
        dark_accent="#8B5CF6",
        dark_hover="#A78BFA",
        dark_fg="#FFFFFF",
        dark_soft_bg="#211838",
        dark_soft_border="#3B2A66",
        dark_soft_fg="#A78BFA",
        light_accent="#7C3AED",
        light_hover="#6D28D9",
        light_fg="#FFFFFF",
        light_soft_bg="#F1EBFE",
        light_soft_border="#DDD6FE",
        light_soft_fg="#6D28D9",
    ),
    AccentSpec(
        key="amber",
        label="暖琥珀",
        swatch="#F59E0B",
        dark_accent="#F59E0B",
        dark_hover="#FBBF24",
        dark_fg="#1C1917",
        dark_soft_bg="#2B210E",
        dark_soft_border="#5C4114",
        dark_soft_fg="#FBBF24",
        light_accent="#D97706",
        light_hover="#B45309",
        light_fg="#FFFFFF",
        light_soft_bg="#FEF3DC",
        light_soft_border="#FDE68A",
        light_soft_fg="#B45309",
    ),
    AccentSpec(
        key="mono",
        label="极简黑白",
        swatch="#A1A1AA",
        dark_accent="#FAFAFA",
        dark_hover="#E4E4E7",
        dark_fg="#09090B",
        dark_soft_bg="#242429",
        dark_soft_border="#3A3A42",
        dark_soft_fg="#FAFAFA",
        light_accent="#18181B",
        light_hover="#27272A",
        light_fg="#FAFAFA",
        light_soft_bg="#E4E4E7",
        light_soft_border="#D4D4D8",
        light_soft_fg="#18181B",
    ),
]

ACCENT_PRESETS: Dict[str, AccentSpec] = {spec.key: spec for spec in ACCENT_PRESET_LIST}


@dataclass(frozen=True)
class ThemePalette:
    mode: str
    accent_key: str
    pure_black: bool
    bg: str
    sidebar_bg: str
    card_bg: str
    card_border: str
    divider: str
    input_bg: str
    input_border: str
    nav_bg: str
    nav_selected: str
    nav_hover: str
    text_primary: str
    text_secondary: str
    text_muted: str
    accent: str
    accent_hover: str
    accent_fg: str
    accent_soft_bg: str
    accent_soft_border: str
    accent_soft_fg: str
    cta_bg: str
    cta_fg: str
    cta_hover: str
    btn_bg: str
    btn_fg: str
    btn_border: str
    btn_hover: str
    badge_bg: str
    badge_border: str
    accent_green: str
    accent_amber: str
    accent_red: str
    kpi_hover_bg: str
    pill_green_bg: str
    pill_green_border: str
    pill_green_hover: str
    pill_green_fg: str
    pill_amber_bg: str
    pill_amber_border: str
    pill_amber_hover: str
    pill_amber_fg: str
    pill_red_bg: str
    pill_red_border: str
    pill_red_hover: str
    pill_red_fg: str
    pill_muted_bg: str
    pill_muted_border: str
    pill_muted_hover: str
    pill_muted_fg: str
    toggle_on_bg: str
    toggle_on_border: str
    toggle_on_hover: str
    toggle_on_fg: str
    toggle_off_bg: str
    toggle_off_border: str
    toggle_off_hover: str
    toggle_off_fg: str
    tree_bg: str
    tree_fg: str
    tree_heading_bg: str
    tree_heading_fg: str
    tree_selected_bg: str
    tree_selected_fg: str


_BASE_DARK = ThemePalette(
    mode="dark",
    accent_key="blue",
    pure_black=False,
    bg="#09090B",
    sidebar_bg="#101013",
    card_bg="#141417",
    card_border="#24242A",
    divider="#202026",
    input_bg="#0F0F12",
    input_border="#27272E",
    nav_bg="#18181D",
    nav_selected="#17243A",
    nav_hover="#1D1D23",
    text_primary="#FAFAFA",
    text_secondary="#A1A1AA",
    text_muted="#71717A",
    accent="#3B82F6",
    accent_hover="#60A5FA",
    accent_fg="#FFFFFF",
    accent_soft_bg="#17243A",
    accent_soft_border="#243B61",
    accent_soft_fg="#60A5FA",
    cta_bg="#3B82F6",
    cta_fg="#FFFFFF",
    cta_hover="#60A5FA",
    btn_bg="#1A1A1F",
    btn_fg="#FAFAFA",
    btn_border="#2C2C33",
    btn_hover="#25252C",
    badge_bg="#18181D",
    badge_border="#2C2C33",
    accent_green="#22C55E",
    accent_amber="#F59E0B",
    accent_red="#EF4444",
    kpi_hover_bg="#1B1B21",
    pill_green_bg="#0E2417",
    pill_green_border="#166534",
    pill_green_hover="#143320",
    pill_green_fg="#4ADE80",
    pill_amber_bg="#271C0B",
    pill_amber_border="#92400E",
    pill_amber_hover="#36260F",
    pill_amber_fg="#FBBF24",
    pill_red_bg="#2A1215",
    pill_red_border="#991B1B",
    pill_red_hover="#3B181C",
    pill_red_fg="#F87171",
    pill_muted_bg="#18181D",
    pill_muted_border="#35353E",
    pill_muted_hover="#24242B",
    pill_muted_fg="#A1A1AA",
    toggle_on_bg="#3B82F6",
    toggle_on_border="#60A5FA",
    toggle_on_hover="#2563EB",
    toggle_on_fg="#FFFFFF",
    toggle_off_bg="#18181D",
    toggle_off_border="#35353E",
    toggle_off_hover="#24242B",
    toggle_off_fg="#A1A1AA",
    tree_bg="#141417",
    tree_fg="#E4E4E7",
    tree_heading_bg="#1A1A1F",
    tree_heading_fg="#A1A1AA",
    tree_selected_bg="#17243A",
    tree_selected_fg="#FAFAFA",
)

_BASE_LIGHT = ThemePalette(
    mode="light",
    accent_key="blue",
    pure_black=False,
    bg="#F4F4F5",
    sidebar_bg="#FAFAFC",
    card_bg="#FFFFFF",
    card_border="#E4E4E7",
    divider="#ECECF0",
    input_bg="#F8F8FA",
    input_border="#D4D4D8",
    nav_bg="#E8E8EC",
    nav_selected="#E8F2FF",
    nav_hover="#EFEFF3",
    text_primary="#09090B",
    text_secondary="#52525B",
    text_muted="#71717A",
    accent="#007AFF",
    accent_hover="#0066D6",
    accent_fg="#FFFFFF",
    accent_soft_bg="#E8F2FF",
    accent_soft_border="#BFDBFE",
    accent_soft_fg="#0066D6",
    cta_bg="#007AFF",
    cta_fg="#FFFFFF",
    cta_hover="#0066D6",
    btn_bg="#FFFFFF",
    btn_fg="#18181B",
    btn_border="#D8D8DE",
    btn_hover="#F4F4F6",
    badge_bg="#F4F4F5",
    badge_border="#D8D8DE",
    accent_green="#16A34A",
    accent_amber="#D97706",
    accent_red="#DC2626",
    kpi_hover_bg="#F7F7FA",
    pill_green_bg="#DCFCE7",
    pill_green_border="#86EFAC",
    pill_green_hover="#BBF7D0",
    pill_green_fg="#15803D",
    pill_amber_bg="#FEF3C7",
    pill_amber_border="#FCD34D",
    pill_amber_hover="#FDE68A",
    pill_amber_fg="#B45309",
    pill_red_bg="#FEE2E2",
    pill_red_border="#FCA5A5",
    pill_red_hover="#FECACA",
    pill_red_fg="#B91C1C",
    pill_muted_bg="#F4F4F5",
    pill_muted_border="#D8D8DE",
    pill_muted_hover="#E8E8EC",
    pill_muted_fg="#52525B",
    toggle_on_bg="#007AFF",
    toggle_on_border="#007AFF",
    toggle_on_hover="#0066D6",
    toggle_on_fg="#FFFFFF",
    toggle_off_bg="#FFFFFF",
    toggle_off_border="#D4D4D8",
    toggle_off_hover="#F4F4F5",
    toggle_off_fg="#71717A",
    tree_bg="#FFFFFF",
    tree_fg="#18181B",
    tree_heading_bg="#F4F4F5",
    tree_heading_fg="#52525B",
    tree_selected_bg="#E8F2FF",
    tree_selected_fg="#09090B",
)

DARK_PALETTE = _BASE_DARK
LIGHT_PALETTE = _BASE_LIGHT


def detect_system_theme_mode() -> str:
    """检测 Windows 系统当前的应用主题模式（返回 'light' 或 'dark'）。"""
    if sys.platform == "win32":
        try:
            import winreg

            key_path = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
                return "light" if int(value) == 1 else "dark"
        except Exception:
            pass
    return "dark"


def resolve_theme_mode(mode: str) -> str:
    """将配置中的主题模式（system / dark / light）解析为实际生效的 'dark' 或 'light'。"""
    normalized = str(mode or "dark").strip().lower()
    if normalized == "light":
        return "light"
    if normalized == "dark":
        return "dark"
    if normalized in ("system", "auto", "device"):
        return detect_system_theme_mode()
    return "dark"


def get_palette(
    mode: str,
    *,
    accent: str = "blue",
    pure_black: bool = False,
) -> ThemePalette:
    """根据主题模式、强调色种子与 OLED 纯黑开关生成统一色板。"""
    effective = resolve_theme_mode(mode)
    spec = ACCENT_PRESETS.get(str(accent or "blue").strip().lower(), ACCENT_PRESETS["blue"])

    if effective == "light":
        return replace(
            _BASE_LIGHT,
            accent_key=spec.key,
            pure_black=False,
            nav_selected=spec.light_soft_bg,
            accent=spec.light_accent,
            accent_hover=spec.light_hover,
            accent_fg=spec.light_fg,
            accent_soft_bg=spec.light_soft_bg,
            accent_soft_border=spec.light_soft_border,
            accent_soft_fg=spec.light_soft_fg,
            cta_bg=spec.light_accent,
            cta_hover=spec.light_hover,
            cta_fg=spec.light_fg,
            toggle_on_bg=spec.light_accent,
            toggle_on_border=spec.light_accent,
            toggle_on_hover=spec.light_hover,
            toggle_on_fg=spec.light_fg,
            tree_selected_bg=spec.light_soft_bg,
        )

    palette = replace(
        _BASE_DARK,
        accent_key=spec.key,
        pure_black=bool(pure_black),
        nav_selected=spec.dark_soft_bg,
        accent=spec.dark_accent,
        accent_hover=spec.dark_hover,
        accent_fg=spec.dark_fg,
        accent_soft_bg=spec.dark_soft_bg,
        accent_soft_border=spec.dark_soft_border,
        accent_soft_fg=spec.dark_soft_fg,
        cta_bg=spec.dark_accent,
        cta_hover=spec.dark_hover,
        cta_fg=spec.dark_fg,
        toggle_on_bg=spec.dark_accent,
        toggle_on_border=spec.dark_hover,
        toggle_on_hover=spec.dark_hover,
        toggle_on_fg=spec.dark_fg,
        tree_selected_bg=spec.dark_soft_bg,
    )
    if pure_black:
        palette = replace(
            palette,
            bg="#000000",
            sidebar_bg="#070709",
            card_bg="#0E0E11",
            card_border="#1E1E24",
            divider="#1A1A20",
            input_bg="#09090B",
            kpi_hover_bg="#16161B",
            tree_bg="#0E0E11",
        )
    return palette


def _hex_to_rgba(hex_color: str, alpha: int = 255) -> Tuple[int, int, int, int]:
    h = hex_color.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), alpha)


def _blend_hex(base_hex: str, target_hex: str, ratio: float) -> str:
    """按比例在两种 #RRGGBB 颜色间做线性插值，用于热力图 5 级主题联动色阶。"""
    br, bg, bb, _ = _hex_to_rgba(base_hex)
    tr, tg, tb, _ = _hex_to_rgba(target_hex)
    r = max(0, min(255, round(br + (tr - br) * ratio)))
    g = max(0, min(255, round(bg + (tg - bg) * ratio)))
    b = max(0, min(255, round(bb + (tb - bb) * ratio)))
    return f"#{r:02X}{g:02X}{b:02X}"


def get_heatmap_palette(palette: ThemePalette) -> List[str]:
    """根据当前主题与强调色生成 Matrix 风格 5 级活动热力图色阶（[0级空态, 1级, 2级, 3级, 4级最高]）。"""
    if palette.mode == "light":
        empty = "#EBEBF0"
        ratios = (0.26, 0.50, 0.74, 1.00)
    elif palette.pure_black:
        empty = "#15151A"
        ratios = (0.28, 0.52, 0.76, 1.00)
    else:
        empty = "#1E1E24"
        ratios = (0.28, 0.52, 0.76, 1.00)
    return [empty, *(_blend_hex(empty, palette.accent, r) for r in ratios)]


def render_hero_toggle_icon(
    *,
    kind: str,
    circle_hex: str,
    glyph_hex: str,
    halo_hex: str = "",
    halo_alpha: int = 44,
    output_px: int = 256,
) -> Image.Image:
    """用 Pillow 4x 超采样绘制高质感、零锯齿的圆形主控 Play/Pause 图标（带柔和光晕）。"""
    hi = output_px * 2
    img = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    cx = hi // 2
    cy = hi // 2

    if halo_hex:
        r_halo = int(hi * 0.48)
        draw.ellipse(
            [cx - r_halo, cy - r_halo, cx + r_halo, cy + r_halo],
            fill=_hex_to_rgba(halo_hex, halo_alpha),
        )

    r_main = int(hi * 0.39)
    draw.ellipse(
        [cx - r_main, cy - r_main, cx + r_main, cy + r_main],
        fill=_hex_to_rgba(circle_hex, 255),
    )

    glyph_rgba = _hex_to_rgba(glyph_hex, 255)
    if kind == "stop":
        # 居中圆角停止方块（与「运行中 / 未启动」二态语义严格一致）
        box_half = int(hi * 0.125)
        radius = int(hi * 0.042)
        draw.rounded_rectangle(
            [cx - box_half, cy - box_half, cx + box_half, cy + box_half],
            radius=radius,
            fill=glyph_rgba,
        )
    elif kind == "pause":
        bar_w = int(hi * 0.082)
        bar_h = int(hi * 0.275)
        gap = int(hi * 0.075)
        radius = bar_w // 2
        y0 = cy - bar_h // 2
        y1 = cy + bar_h // 2
        lx0 = cx - gap // 2 - bar_w
        rx0 = cx + gap // 2
        draw.rounded_rectangle([lx0, y0, lx0 + bar_w, y1], radius=radius, fill=glyph_rgba)
        draw.rounded_rectangle([rx0, y0, rx0 + bar_w, y1], radius=radius, fill=glyph_rgba)
    else:
        # 严格几何相切圆角播放三角（内缩三角形与圆盘的闵可夫斯基和，零凸点、光学居中）
        r = hi * 0.028
        ox = hi * 0.022
        half_h = hi * 0.135
        left_x = cx - hi * 0.088 + ox
        right_x = cx + hi * 0.140 + ox
        # 按顺时针排列顶点（屏幕坐标系 Y 向下）：左下 -> 左上 -> 右尖
        pts = [
            (left_x, cy + half_h),
            (left_x, cy - half_h),
            (right_x, cy),
        ]
        draw.polygon(pts, fill=glyph_rgba)
        for i in range(3):
            x1, y1 = pts[i]
            x2, y2 = pts[(i + 1) % 3]
            dx, dy = x2 - x1, y2 - y1
            length = math.hypot(dx, dy)
            if length > 0:
                # 屏幕坐标系（Y 向下）中，顺时针边 (dx, dy) 的外法线为 (dy, -dx)
                nx, ny = dy / length * r, -dx / length * r
                draw.polygon(
                    [(x1, y1), (x2, y2), (x2 + nx, y2 + ny), (x1 + nx, y1 + ny)],
                    fill=glyph_rgba,
                )
        for px, py in pts:
            draw.ellipse([px - r, py - r, px + r, py + r], fill=glyph_rgba)

    return img.resize((output_px, output_px), Image.Resampling.LANCZOS)


def render_toggle_switch_icon(
    *,
    enabled: bool,
    dark: bool,
    hovered: bool = False,
    accent_hex: str = "",
    accent_hover_hex: str = "",
    thumb_on_hex: str = "",
    width_px: int = 176,
    height_px: int = 104,
) -> Image.Image:
    """用 Pillow 4x 超采样绘制高质感圆角滑动开关（随当前主题强调色协调联动）。"""
    hi_w = width_px * 2
    hi_h = height_px * 2
    img = Image.new("RGBA", (hi_w, hi_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    if enabled:
        if accent_hex:
            track_hex = (accent_hover_hex or accent_hex) if hovered else accent_hex
            thumb_hex = thumb_on_hex or ("#09090B" if dark else "#FFFFFF")
        else:
            track_hex = "#34D399" if (dark and hovered) else ("#22C55E" if dark else ("#15803D" if hovered else "#16A34A"))
            thumb_hex = "#052E16" if dark else "#FFFFFF"
    else:
        track_hex = "#3F3F46" if (dark and hovered) else ("#27272A" if dark else ("#A1A1AA" if hovered else "#D4D4D8"))
        thumb_hex = "#A1A1AA" if dark else "#FFFFFF"

    radius = hi_h // 2
    draw.rounded_rectangle(
        [0, 0, hi_w - 1, hi_h - 1],
        radius=radius,
        fill=_hex_to_rgba(track_hex, 255),
    )

    pad = int(hi_h * 0.14)
    knob_d = hi_h - pad * 2
    knob_x = (hi_w - pad - knob_d) if enabled else pad
    draw.ellipse(
        [knob_x, pad, knob_x + knob_d, pad + knob_d],
        fill=_hex_to_rgba(thumb_hex, 255),
    )

    return img.resize((width_px, height_px), Image.Resampling.LANCZOS)


def render_swatch_icon(
    *,
    color_hex: str,
    selected: bool,
    ring_hex: str,
    size_px: int = 48,
) -> Image.Image:
    """用 Pillow 4x 超采样绘制设置页主题强调色圆形色块（选中态带外环）。"""
    hi = size_px * 4
    img = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    cx = hi // 2
    cy = hi // 2

    if selected:
        r_ring = int(hi * 0.45)
        draw.ellipse(
            [cx - r_ring, cy - r_ring, cx + r_ring, cy + r_ring],
            outline=_hex_to_rgba(ring_hex, 255),
            width=max(6, int(hi * 0.065)),
        )
        r_dot = int(hi * 0.32)
    else:
        r_dot = int(hi * 0.36)

    draw.ellipse(
        [cx - r_dot, cy - r_dot, cx + r_dot, cy + r_dot],
        fill=_hex_to_rgba(color_hex, 255),
    )
    return img.resize((size_px, size_px), Image.Resampling.LANCZOS)


def render_nav_icon(
    *,
    kind: str,
    color_hex: str,
    size_px: int = 36,
) -> Image.Image:
    """用 Pillow 4x 超采样绘制极简抗锯齿侧边栏导航图标（overview / kb / settings）。"""
    hi = size_px * 4
    img = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    fg = _hex_to_rgba(color_hex, 255)
    stroke = max(4, int(hi * 0.085))

    if kind == "overview":
        # 2x2 圆角 Bento 网格图标
        pad = int(hi * 0.14)
        gap = int(hi * 0.10)
        cell = (hi - pad * 2 - gap) // 2
        r = max(4, int(cell * 0.28))
        for ri in range(2):
            for ci in range(2):
                x0 = pad + ci * (cell + gap)
                y0 = pad + ri * (cell + gap)
                draw.rounded_rectangle(
                    [x0, y0, x0 + cell, y0 + cell],
                    radius=r,
                    outline=fg,
                    width=stroke,
                )
    elif kind == "kb":
        # 极简知识库/文件夹图标
        pad_x = int(hi * 0.12)
        top_y = int(hi * 0.18)
        bot_y = int(hi * 0.84)
        mid_y = int(hi * 0.34)
        tab_w = int(hi * 0.36)
        r = max(4, int(hi * 0.09))
        # 上半标签 + 完整圆角矩形主体
        draw.rounded_rectangle(
            [pad_x, top_y, pad_x + tab_w, mid_y + stroke],
            radius=max(3, int(r * 0.7)),
            outline=fg,
            width=stroke,
        )
        draw.rounded_rectangle(
            [pad_x, mid_y, hi - pad_x, bot_y],
            radius=r,
            fill=(0, 0, 0, 0),
            outline=fg,
            width=stroke,
        )
        # 内部横线表示文档条目
        line_y = int(hi * 0.59)
        draw.rounded_rectangle(
            [int(hi * 0.28), line_y - stroke // 2, int(hi * 0.72), line_y + stroke // 2],
            radius=stroke // 2,
            fill=fg,
        )
    elif kind == "sync":
        # 极简双圆弧同步图标（与工具栏刷新/同步语义一致）
        return render_toolbar_icon(kind="refresh", color_hex=color_hex, size_px=size_px)
    else:
        # 极简 6 齿齿轮图标
        cx = hi / 2.0
        cy = hi / 2.0
        r_outer = hi * 0.38
        r_ring = hi * 0.29
        r_inner = hi * 0.13
        tooth_r = hi * 0.068
        for i in range(6):
            ang = math.radians(i * 60 + 30)
            tx = cx + math.cos(ang) * r_outer
            ty = cy + math.sin(ang) * r_outer
            draw.ellipse(
                [tx - tooth_r, ty - tooth_r, tx + tooth_r, ty + tooth_r],
                fill=fg,
            )
        draw.ellipse(
            [cx - r_ring, cy - r_ring, cx + r_ring, cy + r_ring],
            outline=fg,
            width=stroke,
        )
        draw.ellipse(
            [cx - r_inner, cy - r_inner, cx + r_inner, cy + r_inner],
            outline=fg,
            width=max(3, int(stroke * 0.85)),
        )

    return img.resize((size_px, size_px), Image.Resampling.LANCZOS)


def render_toolbar_icon(
    *,
    kind: str,
    color_hex: str,
    size_px: int = 36,
) -> Image.Image:
    """用 Pillow 4x 超采样绘制 FlClash 风格极简工具栏图标（refresh / sort / add_circle / more_vert）。"""
    hi = size_px * 4
    img = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    fg = _hex_to_rgba(color_hex, 255)
    stroke = max(5, int(hi * 0.088))
    cap_r = stroke / 2.0

    def _cap(x: float, y: float) -> None:
        draw.ellipse([x - cap_r, y - cap_r, x + cap_r, y + cap_r], fill=fg)

    if kind == "refresh":
        cx = hi / 2.0
        cy = hi / 2.0
        r = hi * 0.31
        box = [cx - r, cy - r, cx + r, cy + r]
        # 上半圆弧（顶部向左箭头）与下半圆弧（底部向右箭头）
        draw.arc(box, start=210, end=352, fill=fg, width=stroke)
        draw.arc(box, start=30, end=172, fill=fg, width=stroke)
        for deg in (210, 352, 30, 172):
            rad = math.radians(deg)
            _cap(cx + math.cos(rad) * (r - stroke * 0.5), cy + math.sin(rad) * (r - stroke * 0.5))

        # 顶左箭头（沿 210° 处切线指向左下/左）与底右箭头（沿 30° 处指向右上/右）
        arm = hi * 0.145
        for deg, tangent_deg in ((210, 128), (30, 308)):
            rad = math.radians(deg)
            tip_x = cx + math.cos(rad) * (r - stroke * 0.45)
            tip_y = cy + math.sin(rad) * (r - stroke * 0.45)
            for offset in (-38, 42):
                a = math.radians(tangent_deg - 180 + offset)
                ex = tip_x + math.cos(a) * arm
                ey = tip_y + math.sin(a) * arm
                draw.line([(tip_x, tip_y), (ex, ey)], fill=fg, width=stroke)
                _cap(ex, ey)
            _cap(tip_x, tip_y)

    elif kind == "sort":
        # 左对齐三道递减圆角横杠（FlClash / Material Sort 风格）
        x0 = int(hi * 0.17)
        bar_h = max(6, int(hi * 0.092))
        radius = bar_h // 2
        ys = [int(hi * 0.28), int(hi * 0.50), int(hi * 0.72)]
        widths = [int(hi * 0.66), int(hi * 0.44), int(hi * 0.24)]
        for y_mid, w in zip(ys, widths):
            draw.rounded_rectangle(
                [x0, y_mid - bar_h // 2, x0 + w, y_mid + bar_h // 2],
                radius=radius,
                fill=fg,
            )

    elif kind == "more_vert":
        # 居中竖向三圆点（Material / FlClash 更多操作菜单图标）
        cx = hi / 2.0
        dot_r = hi * 0.068
        for cy_ratio in (0.26, 0.50, 0.74):
            cy = hi * cy_ratio
            draw.ellipse(
                [cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r],
                fill=fg,
            )

    else:
        # 圆形外框 + 居中圆角加号（add_circle）
        cx = hi / 2.0
        cy = hi / 2.0
        r = hi * 0.37
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], outline=fg, width=stroke)
        half = hi * 0.165
        t = stroke / 2.0
        draw.rounded_rectangle([cx - half, cy - t, cx + half, cy + t], radius=t, fill=fg)
        draw.rounded_rectangle([cx - t, cy - half, cx + t, cy + half], radius=t, fill=fg)

    return img.resize((size_px, size_px), Image.Resampling.LANCZOS)


def render_menu_icon(
    *,
    kind: str,
    color_hex: str,
    size_px: int = 36,
) -> Image.Image:
    """用 Pillow 4x 超采样绘制 FlClash 风格极简弹出菜单线性图标。"""
    if kind in ("refresh", "sort", "add_circle", "more_vert"):
        return render_toolbar_icon(kind=kind, color_hex=color_hex, size_px=size_px)

    hi = size_px * 4
    img = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    fg = _hex_to_rgba(color_hex, 255)
    stroke = max(4, int(hi * 0.075))
    cap_r = stroke / 2.0

    def _cap(x: float, y: float) -> None:
        draw.ellipse([x - cap_r, y - cap_r, x + cap_r, y + cap_r], fill=fg)

    def _seg(x1: float, y1: float, x2: float, y2: float, w: int = stroke) -> None:
        draw.line([(x1, y1), (x2, y2)], fill=fg, width=w)
        r = w / 2.0
        draw.ellipse([x1 - r, y1 - r, x1 + r, y1 + r], fill=fg)
        draw.ellipse([x2 - r, y2 - r, x2 + r, y2 + r], fill=fg)

    if kind == "folder_plus":
        # 极简文件夹外框 + 内部居中加号
        pad_x = int(hi * 0.12)
        top_y = int(hi * 0.18)
        mid_y = int(hi * 0.33)
        bot_y = int(hi * 0.82)
        tab_w = int(hi * 0.35)
        r = max(4, int(hi * 0.085))
        draw.rounded_rectangle(
            [pad_x, top_y, pad_x + tab_w, mid_y + stroke],
            radius=max(3, int(r * 0.7)),
            outline=fg,
            width=stroke,
        )
        draw.rounded_rectangle(
            [pad_x, mid_y, hi - pad_x, bot_y],
            radius=r,
            fill=(0, 0, 0, 0),
            outline=fg,
            width=stroke,
        )
        cx = hi * 0.50
        cy = hi * 0.58
        arm = hi * 0.115
        _seg(cx - arm, cy, cx + arm, cy)
        _seg(cx, cy - arm, cx, cy + arm)

    elif kind == "folder_open":
        # 极简文件夹图标
        pad_x = int(hi * 0.12)
        top_y = int(hi * 0.19)
        mid_y = int(hi * 0.34)
        bot_y = int(hi * 0.81)
        tab_w = int(hi * 0.35)
        r = max(4, int(hi * 0.085))
        draw.rounded_rectangle(
            [pad_x, top_y, pad_x + tab_w, mid_y + stroke],
            radius=max(3, int(r * 0.7)),
            outline=fg,
            width=stroke,
        )
        draw.rounded_rectangle(
            [pad_x, mid_y, hi - pad_x, bot_y],
            radius=r,
            fill=(0, 0, 0, 0),
            outline=fg,
            width=stroke,
        )

    elif kind == "align":
        # 对齐准星图标（参考 FlClash 顶部目标/对齐图标质感）
        cx = hi * 0.50
        cy = hi * 0.50
        r_out = hi * 0.25
        r_in = hi * 0.065
        draw.ellipse([cx - r_out, cy - r_out, cx + r_out, cy + r_out], outline=fg, width=stroke)
        draw.ellipse([cx - r_in, cy - r_in, cx + r_in, cy + r_in], fill=fg)
        tick_in = r_out
        tick_out = hi * 0.39
        _seg(cx, cy - tick_out, cx, cy - tick_in)
        _seg(cx, cy + tick_in, cx, cy + tick_out)
        _seg(cx - tick_out, cy, cx - tick_in, cy)
        _seg(cx + tick_in, cy, cx + tick_out, cy)

    elif kind == "trash":
        # 极简垃圾桶线性图标
        _seg(hi * 0.18, hi * 0.28, hi * 0.82, hi * 0.28)
        draw.rounded_rectangle(
            [int(hi * 0.37), int(hi * 0.15), int(hi * 0.63), int(hi * 0.28 + stroke * 0.4)],
            radius=max(3, int(hi * 0.045)),
            outline=fg,
            width=stroke,
        )
        draw.rounded_rectangle(
            [int(hi * 0.25), int(hi * 0.28), int(hi * 0.75), int(hi * 0.84)],
            radius=max(4, int(hi * 0.08)),
            outline=fg,
            width=stroke,
        )
        _seg(hi * 0.42, hi * 0.43, hi * 0.42, hi * 0.69)
        _seg(hi * 0.58, hi * 0.43, hi * 0.58, hi * 0.69)

    elif kind == "check":
        # 极简右对齐勾选图标（参考 FlClash 菜单 ✓）
        p1 = (hi * 0.20, hi * 0.52)
        p2 = (hi * 0.42, hi * 0.73)
        p3 = (hi * 0.80, hi * 0.28)
        _seg(p1[0], p1[1], p2[0], p2[1])
        _seg(p2[0], p2[1], p3[0], p3[1])

    elif kind == "info":
        # 圆形详情 i 图标
        cx, cy = hi * 0.50, hi * 0.50
        r = hi * 0.36
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], outline=fg, width=stroke)
        dot_r = stroke * 0.62
        draw.ellipse([cx - dot_r, hi * 0.30 - dot_r, cx + dot_r, hi * 0.30 + dot_r], fill=fg)
        _seg(cx, hi * 0.45, cx, hi * 0.68)

    elif kind == "file":
        # 极简文档图标
        draw.rounded_rectangle(
            [int(hi * 0.22), int(hi * 0.14), int(hi * 0.78), int(hi * 0.86)],
            radius=max(4, int(hi * 0.08)),
            outline=fg,
            width=stroke,
        )
        _seg(hi * 0.35, hi * 0.38, hi * 0.65, hi * 0.38)
        _seg(hi * 0.35, hi * 0.54, hi * 0.65, hi * 0.54)
        _seg(hi * 0.35, hi * 0.70, hi * 0.55, hi * 0.70)

    elif kind == "eye_off":
        # 忽略 / 隐藏斜杠眼图标（参考 FlClash 底部隐藏图标）
        cx, cy = hi * 0.50, hi * 0.50
        draw.arc([hi * 0.14, hi * 0.26, hi * 0.86, hi * 0.74], start=200, end=340, fill=fg, width=stroke)
        draw.arc([hi * 0.14, hi * 0.26, hi * 0.86, hi * 0.74], start=20, end=160, fill=fg, width=stroke)
        r_p = hi * 0.10
        draw.ellipse([cx - r_p, cy - r_p, cx + r_p, cy + r_p], outline=fg, width=stroke)
        _seg(hi * 0.20, hi * 0.20, hi * 0.80, hi * 0.80)

    elif kind == "sidebar_collapse":
        # 侧边栏收起图标（圆角窗口框 + 左侧分隔竖线 + 向左箭头）
        draw.rounded_rectangle(
            [int(hi * 0.14), int(hi * 0.18), int(hi * 0.86), int(hi * 0.82)],
            radius=max(4, int(hi * 0.09)),
            outline=fg,
            width=stroke,
        )
        _seg(hi * 0.38, hi * 0.21, hi * 0.38, hi * 0.79)
        _seg(hi * 0.68, hi * 0.38, hi * 0.54, hi * 0.50)
        _seg(hi * 0.54, hi * 0.50, hi * 0.68, hi * 0.62)

    elif kind == "sidebar_expand":
        # 侧边栏展开图标（圆角窗口框 + 左侧分隔竖线 + 向右箭头）
        draw.rounded_rectangle(
            [int(hi * 0.14), int(hi * 0.18), int(hi * 0.86), int(hi * 0.82)],
            radius=max(4, int(hi * 0.09)),
            outline=fg,
            width=stroke,
        )
        _seg(hi * 0.38, hi * 0.21, hi * 0.38, hi * 0.79)
        _seg(hi * 0.54, hi * 0.38, hi * 0.68, hi * 0.50)
        _seg(hi * 0.68, hi * 0.50, hi * 0.54, hi * 0.62)

    elif kind == "power":
        # 电源 / 退出图标
        cx, cy = hi * 0.50, hi * 0.54
        r = hi * 0.30
        draw.arc([cx - r, cy - r, cx + r, cy + r], start=310, end=230, fill=fg, width=stroke)
        for deg in (310, 230):
            rad = math.radians(deg)
            _cap(cx + math.cos(rad) * (r - stroke * 0.5), cy + math.sin(rad) * (r - stroke * 0.5))
        _seg(cx, hi * 0.16, cx, hi * 0.48)

    else:
        # 兜底：极简圆点
        cx, cy = hi * 0.50, hi * 0.50
        r = hi * 0.12
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=fg)

    return img.resize((size_px, size_px), Image.Resampling.LANCZOS)


def render_refresh_spin_frames(
    *,
    color_hex: str,
    size_px: int = 36,
    steps: int = 12,
) -> List[Image.Image]:
    """预渲染刷新图标的高清顺时针旋转动画帧（先高分旋转再 Lanczos 降采样，零锯齿）。"""
    hi_px = size_px * 4
    base_hi = render_toolbar_icon(kind="refresh", color_hex=color_hex, size_px=hi_px)
    frames: List[Image.Image] = []
    step_deg = 360.0 / max(1, steps)
    for i in range(steps):
        rotated = base_hi.rotate(-i * step_deg, resample=Image.Resampling.BICUBIC, expand=False)
        frames.append(rotated.resize((size_px, size_px), Image.Resampling.LANCZOS))
    return frames


def apply_treeview_style(
    style: ttk.Style,
    palette: ThemePalette,
    *,
    dpi_scale: float = 1.0,
) -> None:
    """让标准 ttk.Treeview 表格与 CustomTkinter 深色/浅色主题及高分屏 DPI 完全融合（零白边、清晰字号）。"""
    scale = max(1.0, float(dpi_scale))
    row_font_px = -max(13, round(13 * scale))
    heading_font_px = -max(13, round(13 * scale))
    row_h = max(34, round(38 * scale))
    pad_x = round(12 * scale)
    pad_y = round(9 * scale)

    style.theme_use("clam")
    # 去掉 clam 主题自带的浅色外框（Treeview.border），消除暗色模式下刺眼的白色矩形框线
    style.layout(
        "NormSync.Treeview",
        [("NormSync.Treeview.treearea", {"sticky": "nswe"})],
    )
    style.configure(
        "NormSync.Treeview",
        background=palette.tree_bg,
        foreground=palette.tree_fg,
        fieldbackground=palette.tree_bg,
        borderwidth=0,
        relief="flat",
        bordercolor=palette.tree_bg,
        lightcolor=palette.tree_bg,
        darkcolor=palette.tree_bg,
        rowheight=row_h,
        font=("Microsoft YaHei UI", row_font_px),
    )
    style.map(
        "NormSync.Treeview",
        background=[("selected", palette.tree_selected_bg)],
        foreground=[("selected", palette.tree_selected_fg)],
    )
    style.configure(
        "NormSync.Treeview.Heading",
        background=palette.tree_heading_bg,
        foreground=palette.tree_heading_fg,
        borderwidth=0,
        relief="flat",
        bordercolor=palette.tree_heading_bg,
        lightcolor=palette.tree_heading_bg,
        darkcolor=palette.tree_heading_bg,
        font=("Microsoft YaHei UI", heading_font_px, "bold"),
        padding=(pad_x, pad_y),
    )
    style.map(
        "NormSync.Treeview.Heading",
        background=[("active", palette.nav_hover)],
    )
