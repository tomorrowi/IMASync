"""PySide6 (Qt 6) 高质感自绘组件库（Hero 发光主控钮、动画滑动开关、分段胶囊、53×7 热力图、线程安全任务器）。"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QPoint,
    QPointF,
    QRectF,
    QSize,
    Qt,
    QThread,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
    QRadialGradient,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from normsync.ui.theme import ThemePalette, get_heatmap_palette


def repolish(widget: QWidget) -> None:
    """动态属性变化后立即刷新 QSS 样式。"""
    st = widget.style()
    if st is not None:
        st.unpolish(widget)
        st.polish(widget)
    widget.update()


class DividerLine(QFrame):
    """1px 极细分割线。"""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setProperty("role", "divider")
        self.setFixedHeight(1)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)


class SectionLabel(QLabel):
    """分组卡片外侧小节标题。"""

    def __init__(self, text: str, parent: Optional[QWidget] = None, *, top_margin: int = 12) -> None:
        super().__init__(text, parent)
        self.setProperty("role", "sectionLabel")
        self.setContentsMargins(4, top_margin, 0, 4)


class PillBadge(QLabel):
    """圆角语义状态胶囊（支持深浅色与强调色实时换肤）。"""

    def __init__(
        self,
        text: str = "",
        *,
        bg: str = "#18181D",
        border: str = "#35353E",
        fg: str = "#A1A1AA",
        radius: int = 10,
        font_px: int = 10,
        bold: bool = True,
        pad_x: int = 8,
        pad_y: int = 2,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(text, parent)
        self._radius = radius
        self._font_px = font_px
        self._bold = bold
        self._pad_x = pad_x
        self._pad_y = pad_y
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.set_colors(bg=bg, border=border, fg=fg)

    def set_colors(self, *, bg: str, border: str, fg: str) -> None:
        weight = "700" if self._bold else "500"
        bd = f"1px solid {border}" if border else "none"
        self.setStyleSheet(
            f"background-color: {bg}; color: {fg}; border: {bd}; "
            f"border-radius: {self._radius}px; font-size: {self._font_px}px; "
            f"font-weight: {weight}; padding: {self._pad_y}px {self._pad_x}px;"
        )


class ClickableCard(QFrame):
    """支持整卡点击、双击与右键菜单的圆角卡片容器（自动忽略子按钮/开关点击）。"""

    clicked = Signal()
    double_clicked = Signal()
    context_menu_requested = Signal(QPoint)

    def __init__(self, role: str = "clickableCard", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setProperty("role", role)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def _is_interactive_child(self, pos: QPoint) -> bool:
        child = self.childAt(pos)
        while child is not None and child is not self:
            if isinstance(child, QAbstractButton):
                return True
            child = child.parentWidget()
        return False

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position().toPoint()
            if self.rect().contains(pos) and not self._is_interactive_child(pos):
                self.clicked.emit()
                event.accept()
                return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position().toPoint()
            if not self._is_interactive_child(pos):
                self.double_clicked.emit()
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def contextMenuEvent(self, event) -> None:  # type: ignore[override]
        self.context_menu_requested.emit(event.globalPos())
        event.accept()


class HeroToggleButton(QWidget):
    """抗锯齿 78×78 圆形主控按钮：支持柔和外发光、悬停平滑过渡与 Play/Pause 矢量图标。"""

    clicked = Signal()

    def __init__(self, palette: ThemePalette, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._palette = palette
        self._running = False
        self._hover_progress = 0.0
        self.setFixedSize(78, 78)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

        self._anim = QVariantAnimation(self)
        self._anim.setDuration(150)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._anim.valueChanged.connect(self._on_anim_val)

    def _on_anim_val(self, val: object) -> None:
        self._hover_progress = float(val)  # type: ignore[arg-type]
        self.update()

    def set_palette(self, palette: ThemePalette) -> None:
        self._palette = palette
        self.update()

    def set_running(self, running: bool) -> None:
        if self._running != running:
            self._running = running
            self.update()

    def enterEvent(self, event) -> None:  # type: ignore[override]
        self._anim.stop()
        self._anim.setStartValue(self._hover_progress)
        self._anim.setEndValue(1.0)
        self._anim.start()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # type: ignore[override]
        self._anim.stop()
        self._anim.setStartValue(self._hover_progress)
        self._anim.setEndValue(0.0)
        self._anim.start()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    @staticmethod
    def _lerp_color(c1: QColor, c2: QColor, t: float) -> QColor:
        return QColor(
            round(c1.red() + (c2.red() - c1.red()) * t),
            round(c1.green() + (c2.green() - c1.green()) * t),
            round(c1.blue() + (c2.blue() - c1.blue()) * t),
            round(c1.alpha() + (c2.alpha() - c1.alpha()) * t),
        )

    def paintEvent(self, _event) -> None:  # type: ignore[override]
        p = self._palette
        t = self._hover_progress
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        cx, cy = self.width() / 2.0, self.height() / 2.0
        halo_r = 37.5
        circle_r = 28.0 + 1.0 * t

        if self._running:
            bg = self._lerp_color(QColor(p.accent), QColor(p.accent_hover), t)
            glyph = QColor(p.accent_fg)
            halo_alpha = round(42 + 28 * t)
        else:
            bg = self._lerp_color(QColor(p.accent_soft_bg), QColor(p.accent), t)
            glyph = self._lerp_color(QColor(p.accent_soft_fg), QColor(p.accent_fg), t)
            halo_alpha = round(24 + 34 * t)

        # 柔和径向光晕
        halo_col = QColor(p.accent)
        grad = QRadialGradient(QPointF(cx, cy), halo_r)
        halo_col.setAlpha(halo_alpha)
        grad.setColorAt(0.62, halo_col)
        halo_edge = QColor(p.accent)
        halo_edge.setAlpha(0)
        grad.setColorAt(1.0, halo_edge)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(grad)
        painter.drawEllipse(QPointF(cx, cy), halo_r, halo_r)

        # 中心圆按钮
        painter.setBrush(bg)
        painter.drawEllipse(QPointF(cx, cy), circle_r, circle_r)

        # 矢量 Play / Pause 图标
        painter.setBrush(glyph)
        if self._running:
            bar_w = 5.2
            bar_h = 18.0
            gap = 5.2
            painter.drawRoundedRect(QRectF(cx - gap / 2.0 - bar_w, cy - bar_h / 2.0, bar_w, bar_h), 2.2, 2.2)
            painter.drawRoundedRect(QRectF(cx + gap / 2.0, cy - bar_h / 2.0, bar_w, bar_h), 2.2, 2.2)
        else:
            # 圆角三角形 Play
            tri_r = 10.5
            ox = cx + 1.8
            pts = QPolygonF(
                [
                    QPointF(ox - tri_r * 0.62, cy - tri_r * 0.90),
                    QPointF(ox - tri_r * 0.62, cy + tri_r * 0.90),
                    QPointF(ox + tri_r * 0.95, cy),
                ]
            )
            pen = QPen(glyph, 2.2)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.drawPolygon(pts)

        painter.end()


class ToggleSwitch(QAbstractButton):
    """平滑动画圆角滑动开关（44×24，60fps 弹性滑动，随强调色自动联动）。"""

    def __init__(
        self,
        palette: ThemePalette,
        *,
        checked: bool = False,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._palette = palette
        self._hovered = False
        self.setCheckable(True)
        self.setChecked(checked)
        self._thumb_pos = 1.0 if checked else 0.0
        self.setFixedSize(44, 24)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        self._anim = QVariantAnimation(self)
        self._anim.setDuration(140)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._anim.valueChanged.connect(self._on_pos_changed)
        self.toggled.connect(self._animate_to_state)

    def _on_pos_changed(self, val: object) -> None:
        self._thumb_pos = float(val)  # type: ignore[arg-type]
        self.update()

    def _animate_to_state(self, checked: bool) -> None:
        self._anim.stop()
        self._anim.setStartValue(self._thumb_pos)
        self._anim.setEndValue(1.0 if checked else 0.0)
        self._anim.start()

    def setCheckedSilently(self, checked: bool) -> None:
        self.blockSignals(True)
        self.setChecked(checked)
        self._thumb_pos = 1.0 if checked else 0.0
        self.blockSignals(False)
        self.update()

    def set_palette(self, palette: ThemePalette) -> None:
        self._palette = palette
        self.update()

    def enterEvent(self, event) -> None:  # type: ignore[override]
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # type: ignore[override]
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def sizeHint(self) -> QSize:
        return QSize(44, 24)

    def paintEvent(self, _event) -> None:  # type: ignore[override]
        p = self._palette
        t = self._thumb_pos
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        w, h = float(self.width()), float(self.height())
        r = h / 2.0

        off_bg = QColor("#27272E" if p.mode == "dark" else "#D4D4D8")
        if self._hovered:
            off_bg = QColor("#32323B" if p.mode == "dark" else "#C4C4CC")
        on_bg = QColor(p.accent_hover if self._hovered else p.accent)

        track_col = HeroToggleButton._lerp_color(off_bg, on_bg, t)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(track_col)
        painter.drawRoundedRect(QRectF(0.5, 0.5, w - 1.0, h - 1.0), r - 0.5, r - 0.5)

        margin = 3.0
        knob_d = h - 2.0 * margin
        knob_x = margin + t * (w - 2.0 * margin - knob_d)
        knob_col = QColor(p.accent_fg) if t > 0.5 else QColor("#FAFAFA" if p.mode == "dark" else "#FFFFFF")
        painter.setBrush(knob_col)
        painter.drawEllipse(QRectF(knob_x, margin, knob_d, knob_d))
        painter.end()


class SegmentedPillControl(QFrame):
    """凹槽 + 柔色强调胶囊分段选择器。"""

    value_changed = Signal(str)

    def __init__(
        self,
        values: Sequence[str],
        initial: str,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setProperty("role", "segTrack")
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._values = list(values)
        self._current = initial if initial in self._values else (self._values[0] if self._values else "")
        self._buttons: Dict[str, QPushButton] = {}

        lay = QHBoxLayout(self)
        lay.setContentsMargins(3, 3, 3, 3)
        lay.setSpacing(2)

        for val in self._values:
            btn = QPushButton(val, self)
            btn.setProperty("role", "segBtn")
            btn.setFixedHeight(26)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _checked=False, v=val: self._on_click(v))
            lay.addWidget(btn)
            self._buttons[val] = btn

        self._apply_active_props()

    def _apply_active_props(self) -> None:
        for val, btn in self._buttons.items():
            btn.setProperty("active", "true" if val == self._current else "false")
            repolish(btn)

    def _on_click(self, value: str) -> None:
        if value == self._current:
            return
        self._current = value
        self._apply_active_props()
        self.value_changed.emit(value)

    def set_value(self, value: str) -> None:
        if value in self._buttons and value != self._current:
            self._current = value
            self._apply_active_props()

    def value(self) -> str:
        return self._current


class SettingListRow(QWidget):
    """标准左右两栏设置行（左：主标题+副说明；右：控件容器）。"""

    def __init__(
        self,
        title: str,
        subtitle: str = "",
        *,
        with_right: bool = True,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 2, 0, 2)
        lay.setSpacing(16)

        left = QWidget(self)
        left_lay = QVBoxLayout(left)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.setSpacing(2)

        self.title_lbl = QLabel(title, left)
        self.title_lbl.setProperty("role", "bodyBold")
        left_lay.addWidget(self.title_lbl)

        self.subtitle_lbl: Optional[QLabel] = None
        if subtitle:
            self.subtitle_lbl = QLabel(subtitle, left)
            self.subtitle_lbl.setProperty("role", "caption")
            self.subtitle_lbl.setWordWrap(True)
            left_lay.addWidget(self.subtitle_lbl)

        lay.addWidget(left, 1)

        self.right_box = QWidget(self)
        self.right_layout = QHBoxLayout(self.right_box)
        self.right_layout.setContentsMargins(0, 0, 0, 0)
        self.right_layout.setSpacing(6)
        self.right_layout.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        if with_right:
            lay.addWidget(self.right_box, 0, Qt.AlignmentFlag.AlignVCenter)
        else:
            self.right_box.hide()


class _HeatmapCanvas(QWidget):
    """53×7 圆角矩阵自绘画布（纯 C++ QPainter，毫秒级绘制与零卡顿悬停高亮）。"""

    hover_changed = Signal(str)

    WEEKS = 53
    DAYS = 7

    def __init__(self, palette: ThemePalette, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._palette = palette
        self._ramp = get_heatmap_palette(palette)
        self._grid_dates: List[List[Optional[date]]] = []
        self._grid_counts: List[List[int]] = []
        self._max_day_cnt = 0
        self._hover_cell: Optional[Tuple[int, int]] = None
        self._metrics: Tuple[float, float, float, float] = (0.0, 20.0, 12.0, 3.0)
        self.setMouseTracking(True)
        self.setMinimumHeight(124)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.set_data({}, palette)

    def set_data(self, daily_counts: Dict[str, int], palette: ThemePalette) -> Tuple[int, int]:
        self._palette = palette
        self._ramp = get_heatmap_palette(palette)
        today = date.today()
        this_monday = today - timedelta(days=today.weekday())
        start_monday = this_monday - timedelta(weeks=self.WEEKS - 1)

        self._grid_dates = []
        self._grid_counts = []
        total_synced = 0
        active_days = 0
        max_cnt = 0

        for w in range(self.WEEKS):
            col_d: List[Optional[date]] = []
            col_c: List[int] = []
            for d in range(self.DAYS):
                cur = start_monday + timedelta(days=w * 7 + d)
                if cur > today:
                    col_d.append(None)
                    col_c.append(0)
                else:
                    cnt = max(0, int(daily_counts.get(cur.strftime("%Y-%m-%d"), 0)))
                    col_d.append(cur)
                    col_c.append(cnt)
                    if cnt > 0:
                        total_synced += cnt
                        active_days += 1
                        if cnt > max_cnt:
                            max_cnt = cnt
            self._grid_dates.append(col_d)
            self._grid_counts.append(col_c)

        self._max_day_cnt = max_cnt
        self._hover_cell = None
        self.update()
        return total_synced, active_days

    def _level_for_count(self, cnt: int) -> int:
        if cnt <= 0:
            return 0
        if self._max_day_cnt <= 4:
            return min(4, cnt)
        ratio = cnt / float(self._max_day_cnt)
        if ratio <= 0.25:
            return 1
        if ratio <= 0.50:
            return 2
        if ratio <= 0.78:
            return 3
        return 4

    def _compute_metrics(self, width: float) -> Tuple[float, float, float, float]:
        left_pad = 24.0
        right_pad = 4.0
        top_pad = 20.0
        avail_w = max(260.0, width - left_pad - right_pad)
        gap = max(2.2, min(4.0, avail_w / 240.0))
        cell = max(7.0, min(15.0, (avail_w - gap * (self.WEEKS - 1)) / self.WEEKS))
        total_grid_w = self.WEEKS * cell + (self.WEEKS - 1) * gap
        origin_x = left_pad + max(0.0, (avail_w - total_grid_w) / 2.0)
        return origin_x, top_pad, cell, gap

    def resizeEvent(self, event) -> None:  # type: ignore[override]
        _, top_pad, cell, gap = self._compute_metrics(float(self.width()))
        needed_h = int(round(top_pad + self.DAYS * cell + (self.DAYS - 1) * gap + 6.0))
        if abs(self.minimumHeight() - needed_h) >= 2:
            self.setFixedHeight(max(108, needed_h))
        super().resizeEvent(event)

    def paintEvent(self, _event) -> None:  # type: ignore[override]
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        origin_x, origin_y, cell, gap = self._compute_metrics(float(self.width()))
        self._metrics = (origin_x, origin_y, cell, gap)
        step = cell + gap

        label_font = QFont("Microsoft YaHei UI", 8)
        painter.setFont(label_font)
        painter.setPen(QColor(self._palette.text_muted))

        # 左侧星期标签
        for row_idx, txt in ((0, "一"), (2, "三"), (4, "五")):
            y_mid = origin_y + row_idx * step + cell * 0.5
            painter.drawText(
                QRectF(0.0, y_mid - 8.0, origin_x - 6.0, 16.0),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                txt,
            )

        # 顶部月份标签
        last_month: Optional[int] = None
        last_label_x = -999.0
        for col in range(self.WEEKS):
            col_first = next((d for d in self._grid_dates[col] if d is not None), None)
            if col_first is None:
                continue
            m = col_first.month
            if m != last_month:
                lx = origin_x + col * step
                if lx - last_label_x >= 28.0:
                    painter.drawText(
                        QRectF(lx, 0.0, 32.0, origin_y - 3.0),
                        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                        f"{m}月",
                    )
                    last_label_x = lx
                last_month = m

        # 53×7 圆角热力方格
        rad = max(2.0, cell * 0.24)
        painter.setPen(Qt.PenStyle.NoPen)
        ramp_colors = [QColor(c) for c in self._ramp]
        for col in range(self.WEEKS):
            x0 = origin_x + col * step
            for row in range(self.DAYS):
                if self._grid_dates[col][row] is None:
                    continue
                y0 = origin_y + row * step
                lvl = self._level_for_count(self._grid_counts[col][row])
                painter.setBrush(ramp_colors[lvl])
                painter.drawRoundedRect(QRectF(x0, y0, cell, cell), rad, rad)

        # 悬停高亮外框
        if self._hover_cell is not None:
            hc, hr = self._hover_cell
            hx = origin_x + hc * step
            hy = origin_y + hr * step
            pen = QPen(QColor(self._palette.text_primary), 1.4)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(QRectF(hx - 0.5, hy - 0.5, cell + 1.0, cell + 1.0), rad, rad)

        painter.end()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        origin_x, origin_y, cell, gap = self._metrics
        step = cell + gap
        dx = event.position().x() - origin_x
        dy = event.position().y() - origin_y
        new_cell: Optional[Tuple[int, int]] = None
        if dx >= 0 and dy >= 0:
            col = int(dx // step)
            row = int(dy // step)
            if (
                0 <= col < self.WEEKS
                and 0 <= row < self.DAYS
                and (dx - col * step) <= cell
                and (dy - row * step) <= cell
                and self._grid_dates[col][row] is not None
            ):
                new_cell = (col, row)

        if new_cell != self._hover_cell:
            self._hover_cell = new_cell
            if new_cell is None:
                self.hover_changed.emit("")
            else:
                c, r = new_cell
                d_val = self._grid_dates[c][r]
                cnt = self._grid_counts[c][r]
                if d_val is not None:
                    date_str = d_val.strftime("%Y/%m/%d")
                    self.hover_changed.emit(
                        f"{date_str}  ·  同步 {cnt} 个文件" if cnt > 0 else f"{date_str}  ·  无同步活动"
                    )
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:  # type: ignore[override]
        if self._hover_cell is not None:
            self._hover_cell = None
            self.hover_changed.emit("")
            self.update()
        super().leaveEvent(event)


class SyncActivityHeatmapCard(QFrame):
    """Matrix / GitHub 风格 53 周同步活动热力图卡片。"""

    def __init__(self, palette: ThemePalette, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setProperty("role", "card")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 14, 18, 12)
        lay.setSpacing(6)

        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        hdr.setSpacing(6)
        title = QLabel("活动", self)
        title.setProperty("role", "cardTitle")
        hdr.addWidget(title)

        self._summary_lbl = QLabel("·  近一年暂无同步记录", self)
        self._summary_lbl.setProperty("role", "caption")
        hdr.addWidget(self._summary_lbl)
        hdr.addStretch(1)

        self._hover_lbl = QLabel("", self)
        self._hover_lbl.setProperty("role", "captionSecondary")
        hdr.addWidget(self._hover_lbl)
        lay.addLayout(hdr)

        self._canvas = _HeatmapCanvas(palette, self)
        self._canvas.hover_changed.connect(self._hover_lbl.setText)
        lay.addWidget(self._canvas)

        legend = QHBoxLayout()
        legend.setContentsMargins(0, 2, 0, 0)
        legend.setSpacing(4)
        legend.addStretch(1)
        lbl_less = QLabel("少", self)
        lbl_less.setProperty("role", "caption")
        legend.addWidget(lbl_less)

        self._legend_cells: List[QFrame] = []
        for _ in range(5):
            sq = QFrame(self)
            sq.setFixedSize(11, 11)
            legend.addWidget(sq)
            self._legend_cells.append(sq)

        lbl_more = QLabel("多", self)
        lbl_more.setProperty("role", "caption")
        legend.addWidget(lbl_more)
        lay.addLayout(legend)

        self.update_data({}, palette)

    def update_data(self, daily_counts: Dict[str, int], palette: ThemePalette) -> None:
        total, active_days = self._canvas.set_data(daily_counts, palette)
        summary = (
            f"·  近一年同步 {total} 个文件 · 活跃 {active_days} 天"
            if total > 0
            else "·  近一年暂无同步记录"
        )
        self._summary_lbl.setText(summary)
        ramp = get_heatmap_palette(palette)
        for sq, col in zip(self._legend_cells, ramp):
            sq.setStyleSheet(f"background-color: {col}; border: none; border-radius: 3px;")


def make_scroll_area(parent: Optional[QWidget] = None) -> Tuple[QScrollArea, QWidget, QVBoxLayout]:
    """创建透明背景、垂直流畅滚动且无多余边框的 QScrollArea 与内容容器。"""
    sa = QScrollArea(parent)
    sa.setWidgetResizable(True)
    sa.setFrameShape(QFrame.Shape.NoFrame)
    sa.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    sa.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

    body = QWidget(sa)
    lay = QVBoxLayout(body)
    lay.setContentsMargins(0, 0, 6, 4)
    lay.setSpacing(0)
    sa.setWidget(body)
    return sa, body, lay


def clear_layout(layout) -> None:
    """安全清空 Qt Layout 内所有子控件与子布局。"""
    while layout.count():
        item = layout.takeAt(0)
        if item is None:
            continue
        w = item.widget()
        if w is not None:
            w.setParent(None)
            w.deleteLater()
        else:
            sub = item.layout()
            if sub is not None:
                clear_layout(sub)


class FunctionWorker(QThread):
    """通用后台线程执行器，通过 Qt Signal 将结果或异常安全回调回主 UI 线程。"""

    succeeded = Signal(object)
    failed = Signal(str)

    def __init__(self, fn: Callable[[], object], parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._fn = fn

    def run(self) -> None:
        try:
            res = self._fn()
            self.succeeded.emit(res)
        except Exception as exc:
            self.failed.emit(str(exc))
