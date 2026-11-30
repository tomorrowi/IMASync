"""IMA Sync PySide6 (Qt 6) 主窗口与启动入口。

原生 C++ Qt 6 渲染引擎：
- 冷启动首屏 < 250ms、内存占用低、切页与主题热切换毫秒级无闪烁；
- 完整对齐概览 / 知识库 / 知识库详情 / 同步 / 设置（5 子页）/ 3 类模态弹窗 / 原生系统托盘 / 单实例唤醒。
"""

from __future__ import annotations

import ctypes
import logging
import os
from pathlib import Path
import sys
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from PySide6.QtCore import QEvent, QPoint, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent, QGuiApplication, QResizeEvent
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from normsync.config import SyncConfig
from normsync.db.models import FileRecord, SyncStatus
from normsync.logging_utils import setup_logging
from normsync.system.shell import reveal_path_in_explorer
from normsync.system.single_instance import SingleInstanceGuard
from normsync.ui.controller import (
    ALL_KBS_SCOPE,
    AppController,
    FILE_FILTER_ALL,
    FILE_FILTER_FAILED,
    FILE_FILTER_IGNORED,
    FILE_FILTER_MANUAL_DEL,
    FILE_FILTER_PENDING,
    FILE_FILTER_REMOTE_ONLY,
    FILE_FILTER_SYNCED,
    FILE_FILTER_UNSUPPORTED,
)
from normsync.ui.qt.dialogs import CloseConfirmDialog, FileDetailDialog, InitWizardDialog
from normsync.ui.qt.helpers import (
    MAX_INLINE_KB_PILLS,
    NAV_TABS,
    file_status_pill_spec,
    format_file_size,
    format_local_time,
    status_badge_spec,
    truncate_display_text,
)
from normsync.ui.qt.list_views import FileListPanel, LogListPanel, build_kb_card
from normsync.ui.qt.settings_page import SettingsPage
from normsync.ui.qt.styles import (
    apply_windows_titlebar_theme,
    build_stylesheet,
    get_app_qicon,
    render_brand_pixmap,
    render_vector_icon,
    set_windows_app_user_model_id,
)
from normsync.ui.qt.widgets import (
    ClickableCard,
    DividerLine,
    FunctionWorker,
    HeroToggleButton,
    PillBadge,
    SectionLabel,
    SettingListRow,
    SyncActivityHeatmapCard,
    ToggleSwitch,
    clear_layout,
    make_scroll_area,
    repolish,
)
from normsync.ui.theme import DesignTokens, ThemePalette, get_palette, resolve_theme_mode

logger = logging.getLogger("normsync.ui.qt.window")


class NormSyncQtWindow(QMainWindow):
    """IMA Sync 原生 Qt 6 主窗口。"""

    _wakeup_requested = Signal()
    _skipped_warmup_done = Signal()

    def __init__(
        self,
        controller: Optional[AppController] = None,
        *,
        start_minimized: bool = False,
        enable_tray: bool = True,
        instance_guard: Optional[SingleInstanceGuard] = None,
    ) -> None:
        super().__init__()
        self._controller = controller or AppController()
        self._start_minimized = start_minimized
        self._enable_tray = enable_tray
        self._instance_guard = instance_guard

        self._busy = False
        self._quitting = False
        self._active_tab = "概览"
        self._filter_kb_id: str = ALL_KBS_SCOPE
        self._detail_kb_id: str = ""
        self._kb_detail_return_tab: str = "概览"
        self._kb_detail_subtab: str = "overview"
        self._kb_sort_mode: str = "default"

        self._user_sidebar_collapsed: bool = bool(self._controller.config.sidebar_collapsed)
        self._compact_window_mode: bool = False
        self._sidebar_manual_override_wide: bool = False
        self._effective_sidebar_collapsed: bool = self._user_sidebar_collapsed
        self._bento_compact_state: Optional[bool] = None

        self._overview_channels_fp: Any = None
        self._kbs_page_fp: Any = None
        self._kb_detail_fp: Any = None
        self._files_kb_pills_fp: Any = None
        self._workers: List[FunctionWorker] = []

        # 主题色板
        cfg = self._controller.config
        effective_mode = resolve_theme_mode(cfg.theme_mode or "system")
        self._palette: ThemePalette = get_palette(
            effective_mode,
            accent=cfg.accent_color,
            pure_black=cfg.pure_black,
        )

        # 窗口基础设置
        self.setWindowTitle("IMA Sync")
        self.setWindowIcon(get_app_qicon())
        self.resize(1080, 780)
        self.setMinimumSize(720, 600)

        # 页面句柄（非首屏页按需懒加载）
        self._page_widgets: Dict[str, QWidget] = {}
        self._nav_buttons: Dict[str, QPushButton] = {}
        self._metric_dot_lbls: Dict[str, QLabel] = {}
        self._metric_val_lbls: Dict[str, QLabel] = {}
        self._kpi_tiles: List[ClickableCard] = []

        self._kbs_count_lbl: Optional[QLabel] = None
        self._kb_refresh_btn: Optional[QPushButton] = None
        self._kb_sort_btn: Optional[QPushButton] = None
        self._kb_add_btn: Optional[QPushButton] = None
        self._kb_manage_body: Optional[QWidget] = None
        self._kb_manage_lay: Optional[QVBoxLayout] = None

        self._kb_detail_root: Optional[QWidget] = None
        self._kb_detail_lay: Optional[QVBoxLayout] = None
        self._kb_detail_refresh_btn: Optional[QPushButton] = None
        self._kb_detail_more_btn: Optional[QPushButton] = None
        self._kb_detail_toggle_sw: Optional[ToggleSwitch] = None
        self._kb_detail_subtab_btns: Dict[str, QPushButton] = {}
        self._kb_detail_stack: Optional[QStackedWidget] = None
        self._kb_detail_files_panel: Optional[FileListPanel] = None
        self._kb_detail_logs_panel: Optional[LogListPanel] = None

        self._files_kb_pills_lay: Optional[QHBoxLayout] = None
        self._files_kb_pills_host: Optional[QWidget] = None
        self._files_refresh_btn: Optional[QPushButton] = None
        self._files_panel: Optional[FileListPanel] = None

        self._settings_page: Optional[SettingsPage] = None
        self._tray: Optional[QSystemTrayIcon] = None
        self._tray_menu: Optional[QMenu] = None

        # 旋转同步动画定时器
        self._spin_angle = 0
        self._spin_timer = QTimer(self)
        self._spin_timer.setInterval(55)
        self._spin_timer.timeout.connect(self._tick_spin_animation)

        # 状态条颜色复位定时器
        self._status_reset_timer = QTimer(self)
        self._status_reset_timer.setSingleShot(True)
        self._status_reset_timer.timeout.connect(self._reset_status_bar_color)

        # 跨线程唤醒信号
        self._wakeup_requested.connect(self._restore_from_tray)
        self._skipped_warmup_done.connect(self._refresh_all)

        # 构建极轻外壳 + 仅首屏「概览」页
        self._build_shell()
        self._apply_stylesheet_and_icons()
        self._switch_tab("概览")

        # 系统托盘
        if self._enable_tray and QSystemTrayIcon.isSystemTrayAvailable():
            self._setup_tray()

        # 单实例唤醒监听
        if self._instance_guard is not None:
            self._instance_guard.start_activation_listener(self._wakeup_requested.emit)

        # 定时刷新（仅窗口可见且空闲时执行）
        self._auto_refresh_timer = QTimer(self)
        self._auto_refresh_timer.setInterval(3000)
        self._auto_refresh_timer.timeout.connect(self._on_auto_refresh_tick)
        self._auto_refresh_timer.start()

        # 首屏显示后后台预热跳过文件统计
        QTimer.singleShot(120, self._warmup_skipped_counts_async)

        # 启动后自动同步
        if (
            self._controller.config.auto_start_sync_on_launch
            and self._controller.get_dashboard_snapshot(ALL_KBS_SCOPE).is_initialized
        ):
            QTimer.singleShot(700, self._on_start_all)

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        apply_windows_titlebar_theme(
            self,
            dark=(self._palette.mode == "dark"),
            hide_caption=True,
        )

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._apply_responsive_layout()

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if (
            event.type() == QEvent.Type.WindowStateChange
            and self.isMinimized()
            and self._enable_tray
            and self._tray is not None
            and self._controller.config.close_action == "tray"
        ):
            QTimer.singleShot(0, self._hide_to_tray)

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._quitting or not self._enable_tray or self._tray is None:
            self._finalize_quit()
            event.accept()
            return

        action = self._controller.config.close_action
        if action == "tray":
            event.ignore()
            self._hide_to_tray()
            return
        if action == "exit":
            self._finalize_quit()
            event.accept()
            return

        event.ignore()
        dlg = CloseConfirmDialog(self, self._palette)
        if dlg.exec() != CloseConfirmDialog.DialogCode.Accepted or not dlg.choice:
            return
        if dlg.remember:
            cfg = self._controller.config
            cfg.close_action = dlg.choice
            cfg.minimize_to_tray = dlg.choice == "tray"
            self._controller.save_config(cfg)
            if self._settings_page is not None:
                self._settings_page.sync_close_action_display(dlg.choice)
        if dlg.choice == "tray":
            self._hide_to_tray()
        else:
            self._quit_app()

    # ------------------------------------------------------------------
    # 主窗口骨架与侧边栏
    # ------------------------------------------------------------------
    def _build_shell(self) -> None:
        t = DesignTokens
        central = QWidget(self)
        self.setCentralWidget(central)
        shell_lay = QHBoxLayout(central)
        shell_lay.setContentsMargins(0, 0, 0, 0)
        shell_lay.setSpacing(0)

        # 左侧可折叠侧边栏
        self._sidebar = QFrame(central)
        self._sidebar.setObjectName("sidebar")
        sb_lay = QVBoxLayout(self._sidebar)
        sb_lay.setContentsMargins(10, 18, 10, 14)
        sb_lay.setSpacing(6)

        self._brand_row = QWidget(self._sidebar)
        br_lay = QHBoxLayout(self._brand_row)
        br_lay.setContentsMargins(6, 0, 6, 14)
        br_lay.setSpacing(9)
        self._brand_icon_lbl = QLabel(self._brand_row)
        self._brand_icon_lbl.setPixmap(render_brand_pixmap(22))
        self._brand_icon_lbl.setFixedSize(22, 22)
        br_lay.addWidget(self._brand_icon_lbl)
        self._brand_title_lbl = QLabel("IMA Sync", self._brand_row)
        self._brand_title_lbl.setObjectName("brandTitle")
        br_lay.addWidget(self._brand_title_lbl)
        br_lay.addStretch(1)
        self._brand_layout = br_lay
        sb_lay.addWidget(self._brand_row)

        for tab_name in NAV_TABS:
            btn = QPushButton(f"  {tab_name}", self._sidebar)
            btn.setProperty("role", "navBtn")
            btn.setFixedHeight(40)
            btn.setIconSize(QSize(18, 18))
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _c=False, tn=tab_name: self._switch_tab(tn))
            sb_lay.addWidget(btn)
            self._nav_buttons[tab_name] = btn

        sb_lay.addStretch(1)

        self._sidebar_toggle_btn = QPushButton("  收起侧栏", self._sidebar)
        self._sidebar_toggle_btn.setProperty("role", "sidebarToggle")
        self._sidebar_toggle_btn.setFixedHeight(36)
        self._sidebar_toggle_btn.setIconSize(QSize(18, 18))
        self._sidebar_toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._sidebar_toggle_btn.clicked.connect(self._on_toggle_sidebar_collapsed)
        sb_lay.addWidget(self._sidebar_toggle_btn)

        shell_lay.addWidget(self._sidebar)

        # 右侧主内容区 + 底部状态条
        right_host = QWidget(central)
        right_lay = QVBoxLayout(right_host)
        right_lay.setContentsMargins(t.PAD_PAGE_X, t.PAD_PAGE_Y, t.PAD_PAGE_X - 4, 12)
        right_lay.setSpacing(8)

        self._stack = QStackedWidget(right_host)
        right_lay.addWidget(self._stack, 1)

        self._status_bar_lbl = QLabel("就绪", right_host)
        self._status_bar_lbl.setProperty("role", "caption")
        right_lay.addWidget(self._status_bar_lbl)

        shell_lay.addWidget(right_host, 1)

        self._apply_sidebar_layout(force=True)

    def _compute_effective_sidebar_collapsed(self) -> bool:
        if self._compact_window_mode:
            return not self._sidebar_manual_override_wide
        return self._user_sidebar_collapsed

    def _on_toggle_sidebar_collapsed(self) -> None:
        if self._compact_window_mode:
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
        t = DesignTokens
        self._sidebar.setFixedWidth(t.SIDEBAR_COLLAPSED_WIDTH if collapsed else t.SIDEBAR_WIDTH)
        self._brand_title_lbl.setVisible(not collapsed)
        self._brand_layout.setContentsMargins(0 if collapsed else 6, 0, 0 if collapsed else 6, 14)
        self._brand_layout.setAlignment(
            Qt.AlignmentFlag.AlignCenter if collapsed else Qt.AlignmentFlag.AlignLeft
        )

        for tab_name, btn in self._nav_buttons.items():
            btn.setText("" if collapsed else f"  {tab_name}")
            btn.setToolTip(tab_name if collapsed else "")
            btn.setProperty("collapsed", "true" if collapsed else "false")
            repolish(btn)

        self._sidebar_toggle_btn.setText("" if collapsed else "  收起侧栏")
        self._sidebar_toggle_btn.setToolTip("展开侧栏" if collapsed else "收起侧栏")
        self._sidebar_toggle_btn.setProperty("collapsed", "true" if collapsed else "false")
        self._refresh_sidebar_icons()
        repolish(self._sidebar_toggle_btn)

    def _apply_responsive_layout(self) -> None:
        is_compact = self.width() < DesignTokens.BREAKPOINT_COMPACT
        if is_compact != self._compact_window_mode:
            self._compact_window_mode = is_compact
            self._sidebar_manual_override_wide = False
            self._apply_sidebar_layout()
        if "概览" in self._page_widgets:
            self._apply_overview_bento_layout(is_compact)

    # ------------------------------------------------------------------
    # 主题与矢量图标热切换（零销毁、毫秒级完成）
    # ------------------------------------------------------------------
    def _apply_stylesheet_and_icons(self) -> None:
        p = self._palette
        qss = build_stylesheet(p)
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(qss)
        else:
            self.setStyleSheet(qss)
        if self.isVisible():
            apply_windows_titlebar_theme(self, dark=(p.mode == "dark"), hide_caption=True)
        self._refresh_sidebar_icons()
        self._refresh_toolbar_icons()
        if "概览" in self._page_widgets:
            self._hero_toggle_btn.set_palette(p)
            self._heatmap_card.update_data(self._controller.get_daily_sync_activity(), p)
        if self._files_panel is not None:
            self._files_panel.set_palette(p)
        if self._kb_detail_files_panel is not None:
            self._kb_detail_files_panel.set_palette(p)
        if self._kb_detail_logs_panel is not None:
            self._kb_detail_logs_panel.set_palette(p)
        if self._kb_detail_toggle_sw is not None:
            self._kb_detail_toggle_sw.set_palette(p)
        if self._settings_page is not None:
            self._settings_page.apply_palette(p)
        if self._tray_menu is not None:
            self._tray_menu.setStyleSheet(qss)

    def _refresh_sidebar_icons(self) -> None:
        p = self._palette
        kind_map = {"概览": "overview", "知识库": "kb", "同步": "sync", "设置": "settings"}
        sidebar_active = "知识库" if self._active_tab == "知识库详情" else self._active_tab
        for tab_name, btn in self._nav_buttons.items():
            is_act = tab_name == sidebar_active
            btn.setProperty("active", "true" if is_act else "false")
            col = p.accent_soft_fg if is_act else p.text_muted
            btn.setIcon(render_vector_icon(kind_map[tab_name], col, 18))
            repolish(btn)
        toggle_kind = "sidebar_expand" if self._effective_sidebar_collapsed else "sidebar_collapse"
        self._sidebar_toggle_btn.setIcon(render_vector_icon(toggle_kind, p.text_muted, 18))

    def _refresh_toolbar_icons(self) -> None:
        p = self._palette
        if "概览" in self._page_widgets and not self._busy:
            self._hero_sync_btn.setIcon(render_vector_icon("refresh", p.text_muted, 15))
        if self._kb_refresh_btn is not None and not self._busy:
            self._kb_refresh_btn.setIcon(render_vector_icon("refresh", p.text_primary, 17))
        if self._kb_sort_btn is not None:
            self._kb_sort_btn.setIcon(render_vector_icon("sort", p.text_primary, 17))
        if self._kb_add_btn is not None:
            self._kb_add_btn.setIcon(render_vector_icon("add_circle", p.text_primary, 18))
        if self._files_refresh_btn is not None and not self._busy:
            self._files_refresh_btn.setIcon(render_vector_icon("refresh", p.text_primary, 17))
        if self._kb_detail_refresh_btn is not None and not self._busy:
            self._kb_detail_refresh_btn.setIcon(render_vector_icon("refresh", p.text_primary, 17))
        if self._kb_detail_more_btn is not None:
            self._kb_detail_more_btn.setIcon(render_vector_icon("more_vert", p.text_primary, 17))

    def _apply_effective_theme(self, effective_mode: str) -> None:
        cfg = self._controller.config
        self._palette = get_palette(
            effective_mode,
            accent=cfg.accent_color,
            pure_black=cfg.pure_black,
        )
        self._apply_stylesheet_and_icons()
        # 强制当前页重新应用语义色板
        self._overview_channels_fp = None
        self._kbs_page_fp = None
        self._kb_detail_fp = None
        self._files_kb_pills_fp = None
        self._refresh_all()

    def _on_theme_changed(self, value: str) -> None:
        new_mode = "light" if value == "浅色模式" else ("dark" if value == "深色模式" else "system")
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

    def _on_pure_black_changed(self, enabled: bool) -> None:
        cfg = self._controller.config
        if cfg.pure_black == enabled:
            return
        cfg.pure_black = enabled
        self._controller.save_config(cfg)
        if self._palette.mode == "dark":
            self._apply_effective_theme("dark")
        else:
            self._set_status_bar("已保存纯黑深色设置（切换至深色模式时生效）。")

    def _on_close_action_changed(self, label: str) -> None:
        rev = {"每次询问": "ask", "最小化到托盘": "tray", "直接退出": "exit"}
        action = rev.get(label, "ask")
        cfg = self._controller.config
        cfg.close_action = action
        cfg.minimize_to_tray = action == "tray"
        self._controller.save_config(cfg)
        self._set_status_bar(f"已设置点击关闭按钮行为：{label}。")

    # ------------------------------------------------------------------
    # 页面懒加载与切换
    # ------------------------------------------------------------------
    def _ensure_page_built(self, tab_name: str) -> QWidget:
        if tab_name in self._page_widgets:
            return self._page_widgets[tab_name]
        builders: Dict[str, Callable[[], QWidget]] = {
            "概览": self._build_overview_page,
            "知识库": self._build_kbs_page,
            "知识库详情": self._build_kb_detail_page,
            "同步": self._build_files_page,
            "设置": self._build_settings_page,
        }
        w = builders[tab_name]()
        self._page_widgets[tab_name] = w
        self._stack.addWidget(w)
        return w

    def _switch_tab(self, tab_name: str) -> None:
        if tab_name == "文件":
            tab_name = "同步"
        if tab_name not in ("概览", "知识库", "知识库详情", "同步", "设置"):
            tab_name = "概览"
        self._active_tab = tab_name
        w = self._ensure_page_built(tab_name)
        self._stack.setCurrentWidget(w)
        self._refresh_sidebar_icons()
        self._refresh_all()

    # ------------------------------------------------------------------
    # Tab 1: 概览
    # ------------------------------------------------------------------
    def _build_overview_page(self) -> QWidget:
        p = self._palette
        page = QWidget(self)
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)

        # 异常告警横幅
        self._alert_banner = QFrame(page)
        self._alert_banner.setProperty("role", "alertBanner")
        ab_lay = QHBoxLayout(self._alert_banner)
        ab_lay.setContentsMargins(14, 8, 14, 8)
        self._alert_lbl = QLabel("", self._alert_banner)
        self._alert_lbl.setWordWrap(True)
        self._alert_lbl.setStyleSheet(f"font-size: 12px; color: {p.pill_red_fg};")
        ab_lay.addWidget(self._alert_lbl)
        self._alert_banner.hide()
        lay.addWidget(self._alert_banner)

        # 顶部 Bento 网格：左 Hero + 右 2×2 KPI
        self._bento_widget = QWidget(page)
        self._bento_grid = QGridLayout(self._bento_widget)
        self._bento_grid.setContentsMargins(0, 0, 4, 0)
        self._bento_grid.setHorizontalSpacing(10)
        self._bento_grid.setVerticalSpacing(10)

        # Hero 卡
        self._hero_card = QFrame(self._bento_widget)
        self._hero_card.setProperty("role", "heroCard")
        hero_outer = QHBoxLayout(self._hero_card)
        hero_outer.setContentsMargins(22, 18, 22, 18)
        hero_outer.setSpacing(12)

        hero_left = QWidget(self._hero_card)
        hl = QVBoxLayout(hero_left)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(0)

        badge_row = QHBoxLayout()
        badge_row.setSpacing(8)
        st_lbl = QLabel("状态", hero_left)
        st_lbl.setStyleSheet("font-size: 13px; font-weight: 700;")
        badge_row.addWidget(st_lbl)
        self._hero_status_badge = PillBadge("● 未监控", bg=p.pill_muted_bg, border="", fg=p.pill_muted_fg, radius=12, font_px=11, pad_x=10, pad_y=3)
        badge_row.addWidget(self._hero_status_badge)
        badge_row.addStretch(1)
        hl.addLayout(badge_row)

        self._hero_headline_lbl = QLabel("尚未添加知识库", hero_left)
        self._hero_headline_lbl.setProperty("role", "heroTitle")
        self._hero_headline_lbl.setContentsMargins(0, 14, 0, 14)
        hl.addWidget(self._hero_headline_lbl)

        meta_row = QHBoxLayout()
        meta_row.setSpacing(28)

        # 最近同步 + 24x24 轻量纯圆刷新按钮
        m_sync = QVBoxLayout()
        m_sync.setSpacing(2)
        m_sync_hdr = QHBoxLayout()
        m_sync_hdr.setSpacing(5)
        l_sync_k = QLabel("最近同步", hero_left)
        l_sync_k.setProperty("role", "secondary")
        m_sync_hdr.addWidget(l_sync_k)
        self._hero_sync_btn = QPushButton(hero_left)
        self._hero_sync_btn.setProperty("role", "miniCircleBtn")
        self._hero_sync_btn.setFixedSize(24, 24)
        self._hero_sync_btn.setIconSize(QSize(15, 15))
        self._hero_sync_btn.setIcon(render_vector_icon("refresh", p.text_muted, 15))
        self._hero_sync_btn.setToolTip("立即同步全部知识库")
        self._hero_sync_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._hero_sync_btn.clicked.connect(self._on_sync_now_all)
        m_sync_hdr.addWidget(self._hero_sync_btn)
        m_sync_hdr.addStretch(1)
        m_sync.addLayout(m_sync_hdr)

        self._hero_last_sync_lbl = QLabel("尚未同步", hero_left)
        self._hero_last_sync_lbl.setProperty("role", "cardTitle")
        m_sync.addWidget(self._hero_last_sync_lbl)
        meta_row.addLayout(m_sync)

        # 同步方向
        m_mode = QVBoxLayout()
        m_mode.setSpacing(2)
        l_mode_k = QLabel("同步方向", hero_left)
        l_mode_k.setProperty("role", "secondary")
        l_mode_k.setFixedHeight(24)
        m_mode.addWidget(l_mode_k)
        self._hero_mode_lbl = QLabel("本地 → IMA", hero_left)
        self._hero_mode_lbl.setProperty("role", "cardTitle")
        m_mode.addWidget(self._hero_mode_lbl)
        meta_row.addLayout(m_mode)
        meta_row.addStretch(1)
        hl.addLayout(meta_row)

        hero_outer.addWidget(hero_left, 1)

        self._hero_toggle_btn = HeroToggleButton(p, self._hero_card)
        self._hero_toggle_btn.clicked.connect(self._on_primary_toggle)
        hero_outer.addWidget(self._hero_toggle_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        # 2×2 可点击 KPI 卡片
        kpi_specs = [
            ("synced", "已同步", FILE_FILTER_SYNCED),
            ("pending", "待同步", FILE_FILTER_PENDING),
            ("manual_del", "需手动", FILE_FILTER_MANUAL_DEL),
            ("failed", "失败", FILE_FILTER_FAILED),
        ]
        self._kpi_tiles = []
        for key, label, filter_key in kpi_specs:
            tile = ClickableCard("clickableCard", self._bento_widget)
            tile.clicked.connect(lambda fk=filter_key: self._jump_to_files(ALL_KBS_SCOPE, fk))
            tl = QVBoxLayout(tile)
            tl.setContentsMargins(16, 13, 16, 13)
            tl.setSpacing(3)

            hdr = QHBoxLayout()
            hdr.setSpacing(6)
            dot = QLabel("●", tile)
            dot.setStyleSheet(f"font-size: 9px; color: {p.text_muted};")
            hdr.addWidget(dot)
            self._metric_dot_lbls[key] = dot

            t_lbl = QLabel(label, tile)
            t_lbl.setProperty("role", "caption")
            hdr.addWidget(t_lbl)
            hdr.addStretch(1)
            tl.addLayout(hdr)

            v_lbl = QLabel("0", tile)
            v_lbl.setProperty("role", "metricValue")
            tl.addWidget(v_lbl)
            self._metric_val_lbls[key] = v_lbl
            self._kpi_tiles.append(tile)

        lay.addWidget(self._bento_widget)
        self._apply_overview_bento_layout(self._compact_window_mode, force=True)

        # 下半区：已启用知识库卡片 + 53×7 热力图
        sa, self._overview_scroll_body, self._overview_scroll_lay = make_scroll_area(page)
        self._overview_channels_box = QWidget(self._overview_scroll_body)
        self._overview_channels_lay = QVBoxLayout(self._overview_channels_box)
        self._overview_channels_lay.setContentsMargins(0, 0, 0, 0)
        self._overview_channels_lay.setSpacing(10)
        self._overview_scroll_lay.addWidget(self._overview_channels_box)

        self._heatmap_card = SyncActivityHeatmapCard(p, self._overview_scroll_body)
        self._overview_scroll_lay.addSpacing(8)
        self._overview_scroll_lay.addWidget(self._heatmap_card)
        self._overview_scroll_lay.addStretch(1)
        lay.addWidget(sa, 1)

        return page

    def _apply_overview_bento_layout(self, compact: bool, *, force: bool = False) -> None:
        if not force and self._bento_compact_state == compact:
            return
        self._bento_compact_state = compact
        grid = self._bento_grid
        grid.removeWidget(self._hero_card)
        for tile in self._kpi_tiles:
            grid.removeWidget(tile)

        for c in range(4):
            grid.setColumnStretch(c, 0)
        grid.setRowStretch(0, 0)
        grid.setRowStretch(1, 0)

        if compact:
            grid.addWidget(self._hero_card, 0, 0, 1, 4)
            for idx, tile in enumerate(self._kpi_tiles):
                grid.addWidget(tile, 1, idx)
                grid.setColumnStretch(idx, 1)
        else:
            grid.addWidget(self._hero_card, 0, 0, 2, 1)
            grid.addWidget(self._kpi_tiles[0], 0, 1)
            grid.addWidget(self._kpi_tiles[1], 0, 2)
            grid.addWidget(self._kpi_tiles[2], 1, 1)
            grid.addWidget(self._kpi_tiles[3], 1, 2)
            grid.setColumnStretch(0, 5)
            grid.setColumnStretch(1, 3)
            grid.setColumnStretch(2, 3)

    def _compute_channels_fp(self) -> Tuple[Any, ...]:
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
        daily = tuple(sorted(self._controller.get_daily_sync_activity().items()))
        return (self._palette.mode, self._palette.accent_key, self._palette.pure_black, tuple(items), daily)

    def _refresh_overview_page(self) -> None:
        if "概览" not in self._page_widgets:
            return
        p = self._palette
        cfg = self._controller.config
        snap = self._controller.get_dashboard_snapshot(ALL_KBS_SCOPE)
        tasks = self._controller.list_kb_tasks()
        enabled_cnt = sum(1 for t in tasks if t.enabled)
        manual_del_total = snap.stats.manual_required + snap.stats.delete_candidates
        is_running = snap.run_state.startswith("运行监控中")

        self._hero_toggle_btn.set_running(is_running)
        if is_running:
            self._hero_status_badge.setText("● 监控中")
            self._hero_status_badge.set_colors(bg=p.pill_green_bg, border="", fg=p.pill_green_fg)
        else:
            self._hero_status_badge.setText("● 未监控" if tasks else "● 未配置")
            self._hero_status_badge.set_colors(bg=p.pill_muted_bg, border="", fg=p.pill_muted_fg)

        self._hero_sync_btn.setVisible(bool(tasks))

        running_cnt = sum(1 for t in tasks if self._controller.get_kb_runtime_state(t.ima_kb_id)[0] == "运行监控中")
        if not tasks:
            self._hero_headline_lbl.setText("尚未添加知识库")
        elif running_cnt > 0:
            self._hero_headline_lbl.setText(f"{running_cnt} 个知识库保持同步")
        elif enabled_cnt > 0:
            self._hero_headline_lbl.setText(f"{enabled_cnt} 个知识库已就绪")
        else:
            self._hero_headline_lbl.setText("暂无已启用的知识库")

        self._hero_last_sync_lbl.setText(format_local_time(snap.last_sync_at, short=True))
        self._hero_mode_lbl.setText("本地 → NormSync_Test" if cfg.test_kb_only else "本地 → IMA")

        alerts = [
            seg.strip()
            for seg in (snap.pause_reason or "").split("；")
            if seg.strip() and not seg.strip().endswith("用户手动暂停")
        ]
        if alerts:
            self._alert_lbl.setText(f"⚠ {'；'.join(alerts)}")
            self._alert_lbl.setStyleSheet(f"font-size: 12px; color: {p.pill_red_fg};")
            self._alert_banner.show()
        else:
            self._alert_banner.hide()

        self._metric_val_lbls["synced"].setText(str(snap.stats.synced))
        self._metric_val_lbls["pending"].setText(str(snap.stats.pending))
        self._metric_val_lbls["manual_del"].setText(str(manual_del_total))
        self._metric_val_lbls["failed"].setText(str(snap.stats.failed))

        self._metric_dot_lbls["synced"].setStyleSheet(
            f"font-size: 9px; color: {p.accent_green if snap.stats.synced > 0 else p.text_muted};"
        )
        self._metric_dot_lbls["pending"].setStyleSheet(
            f"font-size: 9px; color: {p.toggle_on_bg if snap.stats.pending > 0 else p.text_muted};"
        )
        self._metric_dot_lbls["manual_del"].setStyleSheet(
            f"font-size: 9px; color: {p.accent_amber if manual_del_total > 0 else p.text_muted};"
        )
        self._metric_dot_lbls["failed"].setStyleSheet(
            f"font-size: 9px; color: {p.accent_red if snap.stats.failed > 0 else p.text_muted};"
        )
        self._metric_val_lbls["synced"].setStyleSheet(f"font-size: 24px; font-weight: 700; color: {p.text_primary};")
        self._metric_val_lbls["pending"].setStyleSheet(
            f"font-size: 24px; font-weight: 700; color: {p.toggle_on_bg if snap.stats.pending > 0 else p.text_primary};"
        )
        self._metric_val_lbls["manual_del"].setStyleSheet(
            f"font-size: 24px; font-weight: 700; color: {p.accent_amber if manual_del_total > 0 else p.text_primary};"
        )
        self._metric_val_lbls["failed"].setStyleSheet(
            f"font-size: 24px; font-weight: 700; color: {p.accent_red if snap.stats.failed > 0 else p.text_primary};"
        )

        fp = self._compute_channels_fp()
        if fp == self._overview_channels_fp:
            return
        self._overview_channels_fp = fp
        clear_layout(self._overview_channels_lay)

        enabled_tasks = [t for t in tasks if t.enabled]
        if not enabled_tasks:
            empty = QFrame(self._overview_channels_box)
            empty.setProperty("role", "card")
            el = QHBoxLayout(empty)
            el.setContentsMargins(20, 22, 20, 22)
            msg = (
                "暂无已启用的同步知识库，可前往「知识库」开启同步。"
                if tasks
                else "尚未添加知识库，可前往「知识库」绑定本地目录开始同步。"
            )
            lbl = QLabel(msg, empty)
            lbl.setProperty("role", "secondary")
            el.addWidget(lbl, 1)
            btn_go = QPushButton("前往知识库", empty)
            btn_go.setProperty("role", "outlineBtn")
            btn_go.setFixedHeight(30)
            btn_go.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_go.clicked.connect(lambda: self._switch_tab("知识库"))
            el.addWidget(btn_go)
            self._overview_channels_lay.addWidget(empty)
        else:
            for task in enabled_tasks:
                self._overview_channels_lay.addWidget(
                    build_kb_card(
                        self._controller,
                        task,
                        p,
                        overview_mode=True,
                        on_open_detail=self._open_kb_detail,
                        on_jump_files=self._jump_to_files,
                        on_toggle_enabled=self._on_toggle_kb_enabled,
                        parent=self._overview_channels_box,
                    )
                )

        self._heatmap_card.update_data(self._controller.get_daily_sync_activity(), p)

    # ------------------------------------------------------------------
    # Tab 2: 知识库
    # ------------------------------------------------------------------
    def _build_kbs_page(self) -> QWidget:
        p = self._palette
        page = QWidget(self)
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 4, 0)
        top.setSpacing(10)
        title = QLabel("知识库", page)
        title.setProperty("role", "pageTitle")
        top.addWidget(title)

        self._kbs_count_lbl = QLabel("", page)
        self._kbs_count_lbl.setProperty("role", "caption")
        top.addWidget(self._kbs_count_lbl)
        top.addStretch(1)

        # FlClash 风格工具组：[刷新 | 排序] + 独立圆形添加按钮
        pill_grp = QFrame(page)
        pill_grp.setProperty("role", "toolbarGroup")
        pg_lay = QHBoxLayout(pill_grp)
        pg_lay.setContentsMargins(8, 4, 8, 4)
        pg_lay.setSpacing(4)

        self._kb_refresh_btn = QPushButton(pill_grp)
        self._kb_refresh_btn.setProperty("role", "toolbarIconBtn")
        self._kb_refresh_btn.setFixedSize(30, 26)
        self._kb_refresh_btn.setIconSize(QSize(17, 17))
        self._kb_refresh_btn.setIcon(render_vector_icon("refresh", p.text_primary, 17))
        self._kb_refresh_btn.setToolTip("立即同步全部知识库")
        self._kb_refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._kb_refresh_btn.clicked.connect(self._on_sync_now_all)
        pg_lay.addWidget(self._kb_refresh_btn)

        self._kb_sort_btn = QPushButton(pill_grp)
        self._kb_sort_btn.setProperty("role", "toolbarIconBtn")
        self._kb_sort_btn.setFixedSize(30, 26)
        self._kb_sort_btn.setIconSize(QSize(17, 17))
        self._kb_sort_btn.setIcon(render_vector_icon("sort", p.text_primary, 17))
        self._kb_sort_btn.setToolTip("排序方式")
        self._kb_sort_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._kb_sort_btn.clicked.connect(self._on_open_kb_sort_menu)
        pg_lay.addWidget(self._kb_sort_btn)
        top.addWidget(pill_grp)

        self._kb_add_btn = QPushButton(page)
        self._kb_add_btn.setProperty("role", "iconCircleBtn")
        self._kb_add_btn.setFixedSize(36, 36)
        self._kb_add_btn.setIconSize(QSize(18, 18))
        self._kb_add_btn.setIcon(render_vector_icon("add_circle", p.text_primary, 18))
        self._kb_add_btn.setToolTip("添加知识库与本地目录")
        self._kb_add_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._kb_add_btn.clicked.connect(lambda: self._open_init_wizard())
        top.addWidget(self._kb_add_btn)
        lay.addLayout(top)

        sa, self._kb_manage_body, self._kb_manage_lay = make_scroll_area(page)
        self._kb_manage_lay.setSpacing(10)
        lay.addWidget(sa, 1)
        return page

    def _on_open_kb_sort_menu(self) -> None:
        if self._kb_sort_btn is None:
            return
        menu = QMenu(self)
        options = [
            ("default", "默认顺序"),
            ("name_asc", "按名称排序（A → Z）"),
            ("name_desc", "按名称倒序（Z → A）"),
            ("last_sync", "按最近同步时间"),
            ("enabled_first", "已启用优先"),
        ]
        for key, label in options:
            prefix = "✓ " if self._kb_sort_mode == key else "   "
            act = menu.addAction(f"{prefix}{label}")
            act.triggered.connect(lambda _c=False, k=key: self._set_kb_sort_mode(k))
        pos = self._kb_sort_btn.mapToGlobal(QPoint(0, self._kb_sort_btn.height() + 6))
        menu.exec(pos)

    def _set_kb_sort_mode(self, mode: str) -> None:
        if self._kb_sort_mode != mode:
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
        if self._kb_manage_lay is None or self._kb_manage_body is None:
            return
        tasks = self._controller.list_kb_tasks()
        enabled_cnt = sum(1 for t in tasks if t.enabled)
        if self._kbs_count_lbl is not None:
            self._kbs_count_lbl.setText(f"{enabled_cnt}/{len(tasks)} 已启用" if tasks else "")

        fp = (self._kb_sort_mode, self._compute_channels_fp())
        if not force and fp == self._kbs_page_fp:
            return
        self._kbs_page_fp = fp
        clear_layout(self._kb_manage_lay)

        sorted_tasks = self._sorted_kb_tasks(tasks)
        if not sorted_tasks:
            empty = QFrame(self._kb_manage_body)
            empty.setProperty("role", "card")
            el = QVBoxLayout(empty)
            el.setContentsMargins(18, 28, 18, 28)
            lbl = QLabel("暂无知识库，点击右上角「⊕」开始绑定目录。", empty)
            lbl.setProperty("role", "secondary")
            el.addWidget(lbl)
            self._kb_manage_lay.addWidget(empty)
        else:
            for task in sorted_tasks:
                self._kb_manage_lay.addWidget(
                    build_kb_card(
                        self._controller,
                        task,
                        self._palette,
                        overview_mode=False,
                        on_open_detail=self._open_kb_detail,
                        on_jump_files=self._jump_to_files,
                        on_toggle_enabled=self._on_toggle_kb_enabled,
                        parent=self._kb_manage_body,
                    )
                )
        self._kb_manage_lay.addStretch(1)

    # ------------------------------------------------------------------
    # Tab 3: 知识库详情页
    # ------------------------------------------------------------------
    def _build_kb_detail_page(self) -> QWidget:
        self._kb_detail_root = QWidget(self)
        self._kb_detail_lay = QVBoxLayout(self._kb_detail_root)
        self._kb_detail_lay.setContentsMargins(0, 0, 0, 0)
        self._kb_detail_lay.setSpacing(10)
        return self._kb_detail_root

    def _open_kb_detail(self, kb_id: str) -> None:
        if self._active_tab in ("概览", "知识库"):
            self._kb_detail_return_tab = self._active_tab
        self._detail_kb_id = kb_id
        self._kb_detail_subtab = "overview"
        self._kb_detail_fp = None
        self._switch_tab("知识库详情")

    def _on_kb_detail_back(self) -> None:
        target = self._kb_detail_return_tab if self._kb_detail_return_tab in ("概览", "知识库") else "知识库"
        self._switch_tab(target)

    def _rebuild_kb_detail(self, *, force: bool = False) -> None:
        if self._kb_detail_lay is None or self._kb_detail_root is None or not self._detail_kb_id:
            return
        task = self._controller.config.get_task(self._detail_kb_id)
        if task is None:
            if self._active_tab == "知识库详情":
                self._on_kb_detail_back()
            return

        p = self._palette
        state, reason = self._controller.get_kb_runtime_state(task.ima_kb_id)
        last_sync = self._controller.repo.get_kb_last_sync(task.ima_kb_id)
        is_init = self._controller.repo.is_kb_initialized(task.ima_kb_id)
        active_files = self._controller.repo.list_active_files(kb_id=task.ima_kb_id)
        total_size_bytes = sum(max(0, int(f.file_size)) for f in active_files)
        dirs = task.normalized_dirs()
        dirs_health = tuple((d, Path(d).is_dir()) for d in dirs)
        ret_tab = self._kb_detail_return_tab if self._kb_detail_return_tab in ("概览", "知识库") else "知识库"

        fp = (
            p.mode,
            p.accent_key,
            p.pure_black,
            ret_tab,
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
            if self._kb_detail_files_panel is not None and self._kb_detail_subtab == "files":
                self._kb_detail_files_panel.refresh()
            elif self._kb_detail_logs_panel is not None and self._kb_detail_subtab == "logs":
                self._kb_detail_logs_panel.refresh()
            return
        self._kb_detail_fp = fp
        self._kb_detail_refresh_btn = None
        self._kb_detail_more_btn = None
        self._kb_detail_toggle_sw = None
        self._kb_detail_subtab_btns = {}
        self._kb_detail_files_panel = None
        self._kb_detail_logs_panel = None
        clear_layout(self._kb_detail_lay)

        # 顶栏：可点击面包屑 + 状态徽章 + 滑动开关 + [刷新 | 更多]
        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 4, 0)
        top.setSpacing(8)

        crumb = QPushButton(ret_tab, self._kb_detail_root)
        crumb.setStyleSheet(
            f"QPushButton {{ background: transparent; border: none; font-size: 18px; color: {p.text_muted}; padding: 0; }}"
            f"QPushButton:hover {{ color: {p.text_primary}; }}"
        )
        crumb.setCursor(Qt.CursorShape.PointingHandCursor)
        crumb.clicked.connect(self._on_kb_detail_back)
        top.addWidget(crumb)

        sep = QLabel("/", self._kb_detail_root)
        sep.setStyleSheet(f"font-size: 16px; color: {p.text_muted};")
        top.addWidget(sep)

        name_lbl = QLabel(task.ima_kb_name, self._kb_detail_root)
        name_lbl.setProperty("role", "pageTitle")
        top.addWidget(name_lbl)

        b_txt, b_bg, b_bd, b_fg = status_badge_spec(p, state)
        top.addWidget(PillBadge(b_txt, bg=b_bg, border=b_bd, fg=b_fg, radius=10, font_px=10, pad_x=8))
        top.addStretch(1)

        sw = ToggleSwitch(p, checked=bool(task.enabled), parent=self._kb_detail_root)
        sw.toggled.connect(lambda checked, kid=task.ima_kb_id: self._on_toggle_kb_enabled(kid, bool(checked)))
        self._kb_detail_toggle_sw = sw
        top.addWidget(sw)

        pill_grp = QFrame(self._kb_detail_root)
        pill_grp.setProperty("role", "toolbarGroup")
        pg = QHBoxLayout(pill_grp)
        pg.setContentsMargins(8, 4, 8, 4)
        pg.setSpacing(4)

        self._kb_detail_refresh_btn = QPushButton(pill_grp)
        self._kb_detail_refresh_btn.setProperty("role", "toolbarIconBtn")
        self._kb_detail_refresh_btn.setFixedSize(30, 26)
        self._kb_detail_refresh_btn.setIconSize(QSize(17, 17))
        self._kb_detail_refresh_btn.setIcon(render_vector_icon("refresh", p.text_primary, 17))
        self._kb_detail_refresh_btn.setToolTip("立即同步此知识库")
        self._kb_detail_refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._kb_detail_refresh_btn.clicked.connect(lambda _c=False, kid=task.ima_kb_id: self._on_sync_now(kid))
        pg.addWidget(self._kb_detail_refresh_btn)

        self._kb_detail_more_btn = QPushButton(pill_grp)
        self._kb_detail_more_btn.setProperty("role", "toolbarIconBtn")
        self._kb_detail_more_btn.setFixedSize(30, 26)
        self._kb_detail_more_btn.setIconSize(QSize(17, 17))
        self._kb_detail_more_btn.setIcon(render_vector_icon("more_vert", p.text_primary, 17))
        self._kb_detail_more_btn.setToolTip("更多操作")
        self._kb_detail_more_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._kb_detail_more_btn.clicked.connect(
            lambda _c=False, kid=task.ima_kb_id, kn=task.ima_kb_name, ds=list(dirs): self._open_kb_detail_more_menu(
                kid, kn, ds
            )
        )
        pg.addWidget(self._kb_detail_more_btn)
        top.addWidget(pill_grp)
        self._kb_detail_lay.addLayout(top)

        # 子导航条：概览 / 文件 N / 动态
        sub_bar = QHBoxLayout()
        sub_bar.setContentsMargins(0, 0, 0, 2)
        sub_bar.setSpacing(6)
        for key, label in (("overview", "概览"), ("files", f"文件 {len(active_files)}"), ("logs", "动态")):
            btn = QPushButton(label, self._kb_detail_root)
            btn.setProperty("role", "subtabBtn")
            btn.setFixedHeight(30)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _c=False, k=key: self._switch_kb_detail_subtab(k))
            sub_bar.addWidget(btn)
            self._kb_detail_subtab_btns[key] = btn
        sub_bar.addStretch(1)
        self._kb_detail_lay.addLayout(sub_bar)

        # 子页栈
        self._kb_detail_stack = QStackedWidget(self._kb_detail_root)

        # ── 子页 1：概览
        sa, ov_body, ov_lay = make_scroll_area(self._kb_detail_stack)
        if reason and reason != "用户手动暂停":
            ab = QFrame(ov_body)
            ab.setProperty("role", "alertBanner")
            al = QHBoxLayout(ab)
            al.setContentsMargins(14, 9, 14, 9)
            rl = QLabel(f"⚠ {reason}", ab)
            rl.setWordWrap(True)
            rl.setStyleSheet(f"font-size: 12px; color: {p.pill_red_fg};")
            al.addWidget(rl)
            ov_lay.addWidget(ab)
            ov_lay.addSpacing(8)

        ov_lay.addWidget(SectionLabel("知识库信息", ov_body, top_margin=0))
        info_card = QFrame(ov_body)
        info_card.setProperty("role", "card")
        il = QVBoxLayout(info_card)
        il.setContentsMargins(18, 12, 18, 12)
        il.setSpacing(8)

        r_id = SettingListRow("知识库 ID", task.ima_kb_id, parent=info_card)
        b_cp = QPushButton("复制 ID", r_id)
        b_cp.setProperty("role", "rowBtn")
        b_cp.setFixedHeight(26)
        b_cp.setCursor(Qt.CursorShape.PointingHandCursor)
        b_cp.clicked.connect(lambda _c=False, kid=task.ima_kb_id, b=b_cp: self._copy_text_feedback(kid, b, "复制 ID"))
        r_id.right_layout.addWidget(b_cp)
        il.addWidget(r_id)
        il.addWidget(DividerLine(info_card))

        init_desc = "已完成初始化对齐" if is_init else "尚未初始化对齐（建议先执行初始化对齐）"
        r_st = SettingListRow("同步与初始化状态", f"{state}  ·  {init_desc}", parent=info_card)
        ls_lbl = QLabel(f"最近同步 {format_local_time(last_sync)}", r_st)
        ls_lbl.setProperty("role", "caption")
        r_st.right_layout.addWidget(ls_lbl)
        il.addWidget(r_st)
        il.addWidget(DividerLine(info_card))

        tracked_txt = f"共纳管 {len(active_files)} 个文档（总计 {format_file_size(total_size_bytes)}）"
        il.addWidget(
            SettingListRow(
                "同步方向与体量",
                f"本地目录 → 腾讯 IMA（单向镜像，绝不反向修改本地文件）  ·  {tracked_txt}",
                with_right=False,
                parent=info_card,
            )
        )
        ov_lay.addWidget(info_card)

        # 绑定本地目录卡片
        ov_lay.addWidget(SectionLabel(f"绑定本地目录 · {len(dirs)}", ov_body))
        dir_card = QFrame(ov_body)
        dir_card.setProperty("role", "card")
        dl = QVBoxLayout(dir_card)
        dl.setContentsMargins(16, 12, 16, 12)
        dl.setSpacing(8)

        if not dirs_health:
            empty_d = QLabel("尚未绑定本地目录，点击下方添加需要同步的文件夹。", dir_card)
            empty_d.setProperty("role", "caption")
            dl.addWidget(empty_d)
        else:
            for idx, (d_str, exists_ok) in enumerate(dirs_health):
                if idx > 0:
                    dl.addWidget(DividerLine(dir_card))
                d_row = QHBoxLayout()
                d_row.setSpacing(10)
                d_left = QVBoxLayout()
                d_left.setSpacing(2)
                p_lbl = QLabel(d_str, dir_card)
                p_lbl.setProperty("role", "monoPrimary")
                p_lbl.setWordWrap(True)
                d_left.addWidget(p_lbl)
                h_lbl = QLabel(
                    "● 本地目录在线可访问" if exists_ok else "⚠ 目录不存在或已离线，请检查磁盘/云盘挂载",
                    dir_card,
                )
                h_lbl.setStyleSheet(
                    f"font-size: 11px; color: {p.text_muted if exists_ok else p.accent_red};"
                )
                d_left.addWidget(h_lbl)
                d_row.addLayout(d_left, 1)

                b_op = QPushButton("打开", dir_card)
                b_op.setProperty("role", "rowBtn")
                b_op.setFixedHeight(26)
                b_op.setCursor(Qt.CursorShape.PointingHandCursor)
                b_op.clicked.connect(lambda _c=False, ps=d_str: self._open_path(Path(ps)))
                d_row.addWidget(b_op)

                b_rm = QPushButton("移除", dir_card)
                b_rm.setProperty("role", "dangerBtn")
                b_rm.setFixedHeight(26)
                b_rm.setCursor(Qt.CursorShape.PointingHandCursor)
                b_rm.clicked.connect(lambda _c=False, kid=task.ima_kb_id, ps=d_str: self._on_remove_dir_from_kb(kid, ps))
                d_row.addWidget(b_rm)
                dl.addLayout(d_row)

        dl.addWidget(DividerLine(dir_card))
        add_row = ClickableCard("addDirRow", dir_card)
        add_row.clicked.connect(lambda kid=task.ima_kb_id: self._on_add_dir_to_kb(kid))
        al = QHBoxLayout(add_row)
        al.setContentsMargins(6, 6, 6, 6)
        a_lbl = QLabel("+  添加本地目录", add_row)
        a_lbl.setStyleSheet(f"font-size: 12px; font-weight: 600; color: {p.accent_soft_fg};")
        al.addWidget(a_lbl)
        al.addStretch(1)
        dl.addWidget(add_row)
        ov_lay.addWidget(dir_card)

        # 管理卡片
        ov_lay.addWidget(SectionLabel("管理", ov_body))
        mg_card = QFrame(ov_body)
        mg_card.setProperty("role", "card")
        ml = QVBoxLayout(mg_card)
        ml.setContentsMargins(18, 12, 18, 12)
        ml.setSpacing(8)

        r_init = SettingListRow("重新初始化对齐", "重新比对本地目录与 IMA 云端文档，重建该知识库的同步基线", parent=mg_card)
        b_re = QPushButton("重新对齐", r_init)
        b_re.setProperty("role", "rowBtn")
        b_re.setFixedHeight(26)
        b_re.setCursor(Qt.CursorShape.PointingHandCursor)
        b_re.clicked.connect(
            lambda _c=False, kid=task.ima_kb_id, ds=list(dirs): self._open_init_wizard(preset_kb_id=kid, preset_dirs=ds)
        )
        r_init.right_layout.addWidget(b_re)
        ml.addWidget(r_init)
        ml.addWidget(DividerLine(mg_card))

        r_rm = SettingListRow("移除知识库", "仅停止监控并移除同步配置，绝不会删除本地文件或 IMA 云端文件", parent=mg_card)
        b_del_kb = QPushButton("移除", r_rm)
        b_del_kb.setProperty("role", "dangerBtn")
        b_del_kb.setFixedHeight(26)
        b_del_kb.setCursor(Qt.CursorShape.PointingHandCursor)
        b_del_kb.clicked.connect(lambda _c=False, kid=task.ima_kb_id, kn=task.ima_kb_name: self._on_remove_kb_task(kid, kn))
        r_rm.right_layout.addWidget(b_del_kb)
        ml.addWidget(r_rm)
        ov_lay.addWidget(mg_card)
        ov_lay.addStretch(1)

        # ── 子页 2：文件
        self._kb_detail_files_panel = self._make_file_list_panel(self._kb_detail_stack)
        self._kb_detail_files_panel.set_scope(task.ima_kb_id, force=True)

        # ── 子页 3：动态
        self._kb_detail_logs_panel = LogListPanel(self._controller, p, show_kb_selector=False, parent=self._kb_detail_stack)
        self._kb_detail_logs_panel.set_scope(task.ima_kb_id, force=True)

        self._kb_detail_stack.addWidget(sa)
        self._kb_detail_stack.addWidget(self._kb_detail_files_panel)
        self._kb_detail_stack.addWidget(self._kb_detail_logs_panel)
        self._kb_detail_lay.addWidget(self._kb_detail_stack, 1)

        self._switch_kb_detail_subtab(self._kb_detail_subtab)

    def _switch_kb_detail_subtab(self, subtab_key: str) -> None:
        idx_map = {"overview": 0, "files": 1, "logs": 2}
        if subtab_key not in idx_map:
            subtab_key = "overview"
        self._kb_detail_subtab = subtab_key
        if self._kb_detail_stack is not None:
            self._kb_detail_stack.setCurrentIndex(idx_map[subtab_key])
        for k, btn in self._kb_detail_subtab_btns.items():
            btn.setProperty("active", "true" if k == subtab_key else "false")
            repolish(btn)
        if subtab_key == "files" and self._kb_detail_files_panel is not None:
            self._kb_detail_files_panel.refresh()
        elif subtab_key == "logs" and self._kb_detail_logs_panel is not None:
            self._kb_detail_logs_panel.refresh()

    def _open_kb_detail_more_menu(self, kb_id: str, kb_name: str, dirs: List[str]) -> None:
        if self._kb_detail_more_btn is None:
            return
        p = self._palette
        menu = QMenu(self)
        a_sync = menu.addAction(render_vector_icon("refresh", p.text_secondary, 15), "立即同步此知识库")
        a_sync.triggered.connect(lambda: self._on_sync_now(kb_id))
        a_add = menu.addAction(render_vector_icon("plus", p.text_secondary, 15), "添加本地目录")
        a_add.triggered.connect(lambda: self._on_add_dir_to_kb(kb_id))
        a_re = menu.addAction(render_vector_icon("check", p.text_secondary, 15), "重新初始化对齐")
        a_re.triggered.connect(lambda: self._open_init_wizard(preset_kb_id=kb_id, preset_dirs=dirs))
        menu.addSeparator()
        a_rm = menu.addAction(render_vector_icon("trash", p.accent_red, 15), "移除此知识库")
        a_rm.triggered.connect(lambda: self._on_remove_kb_task(kb_id, kb_name))
        pos = self._kb_detail_more_btn.mapToGlobal(QPoint(0, self._kb_detail_more_btn.height() + 6))
        menu.exec(pos)

    # ------------------------------------------------------------------
    # Tab 4: 同步（全量文件明细与筛选）
    # ------------------------------------------------------------------
    def _build_files_page(self) -> QWidget:
        p = self._palette
        page = QWidget(self)
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 4, 0)
        top.setSpacing(10)
        title = QLabel("同步", page)
        title.setProperty("role", "pageTitle")
        top.addWidget(title)

        self._files_kb_pills_host = QWidget(page)
        self._files_kb_pills_lay = QHBoxLayout(self._files_kb_pills_host)
        self._files_kb_pills_lay.setContentsMargins(4, 0, 0, 0)
        self._files_kb_pills_lay.setSpacing(6)
        top.addWidget(self._files_kb_pills_host)
        top.addStretch(1)

        self._files_refresh_btn = QPushButton(page)
        self._files_refresh_btn.setProperty("role", "iconCircleBtn")
        self._files_refresh_btn.setFixedSize(36, 36)
        self._files_refresh_btn.setIconSize(QSize(17, 17))
        self._files_refresh_btn.setIcon(render_vector_icon("refresh", p.text_primary, 17))
        self._files_refresh_btn.setToolTip("立即核对并同步当前范围")
        self._files_refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._files_refresh_btn.clicked.connect(lambda: self._on_sync_now(self._filter_kb_id))
        top.addWidget(self._files_refresh_btn)
        lay.addLayout(top)

        self._files_panel = self._make_file_list_panel(page)
        lay.addWidget(self._files_panel, 1)
        return page

    def _make_file_list_panel(self, parent: QWidget) -> FileListPanel:
        return FileListPanel(
            self._controller,
            self._palette,
            on_open_detail=self._open_file_detail,
            on_open_unsupported_detail=self._open_unsupported_detail,
            on_open_file=self._open_local_file,
            on_open_folder=self._open_file_folder,
            on_open_local_path_folder=self._open_local_path_folder,
            on_auto_resolve=self._auto_resolve_uids,
            on_execute_delete=self._execute_delete_uids,
            on_cancel_delete=self._cancel_delete_uids,
            on_ignore=self._ignore_uids,
            on_unignore=self._unignore_uids,
            on_delete_remote_only=self._delete_remote_only_items,
            on_warmup_skipped=self._warmup_skipped_counts_async,
            parent=parent,
        )

    def _rebuild_files_kb_pills(self) -> None:
        if self._files_kb_pills_lay is None or self._files_kb_pills_host is None:
            return
        tasks = self._controller.list_kb_tasks()
        if self._filter_kb_id != ALL_KBS_SCOPE and self._controller.config.get_task(self._filter_kb_id) is None:
            self._filter_kb_id = ALL_KBS_SCOPE
        fp = (
            self._palette.mode,
            self._palette.accent_key,
            self._palette.pure_black,
            self._filter_kb_id,
            tuple((t.ima_kb_id, t.ima_kb_name) for t in tasks),
        )
        if fp == self._files_kb_pills_fp:
            return
        self._files_kb_pills_fp = fp
        clear_layout(self._files_kb_pills_lay)

        def _make_pill(text: str, active: bool, cb: Callable[[], None]) -> QPushButton:
            b = QPushButton(text, self._files_kb_pills_host)
            b.setProperty("role", "scopePill")
            b.setProperty("active", "true" if active else "false")
            b.setFixedHeight(30)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _c=False: cb())
            return b

        self._files_kb_pills_lay.addWidget(
            _make_pill("全部", self._filter_kb_id == ALL_KBS_SCOPE, lambda: self._on_select_filter_kb(ALL_KBS_SCOPE))
        )
        inline_tasks = tasks[:MAX_INLINE_KB_PILLS]
        overflow_tasks = tasks[MAX_INLINE_KB_PILLS:]
        for task in inline_tasks:
            self._files_kb_pills_lay.addWidget(
                _make_pill(
                    truncate_display_text(task.ima_kb_name, max_cols=18),
                    self._filter_kb_id == task.ima_kb_id,
                    lambda kid=task.ima_kb_id: self._on_select_filter_kb(kid),
                )
            )
        if overflow_tasks:
            sel_ov = next((t for t in overflow_tasks if t.ima_kb_id == self._filter_kb_id), None)
            more_lbl = (
                f"{truncate_display_text(sel_ov.ima_kb_name, max_cols=14)} ▾"
                if sel_ov is not None
                else f"更多 ({len(overflow_tasks)}) ▾"
            )
            more_btn = _make_pill(more_lbl, sel_ov is not None, lambda: None)
            more_btn.clicked.disconnect()
            more_btn.clicked.connect(lambda _c=False, b=more_btn, ov=list(overflow_tasks): self._open_kb_overflow_menu(b, ov))
            self._files_kb_pills_lay.addWidget(more_btn)

    def _open_kb_overflow_menu(self, anchor: QPushButton, overflow_tasks: Sequence[Any]) -> None:
        menu = QMenu(self)
        for task in overflow_tasks:
            prefix = "✓ " if self._filter_kb_id == task.ima_kb_id else "   "
            act = menu.addAction(f"{prefix}{task.ima_kb_name}")
            act.triggered.connect(lambda _c=False, kid=task.ima_kb_id: self._on_select_filter_kb(kid))
        menu.exec(anchor.mapToGlobal(QPoint(0, anchor.height() + 4)))

    def _on_select_filter_kb(self, kb_id: str) -> None:
        if self._filter_kb_id == kb_id:
            return
        self._filter_kb_id = kb_id
        self._refresh_all()

    def _jump_to_files(self, kb_id: str, status_filter: str = FILE_FILTER_ALL) -> None:
        self._filter_kb_id = kb_id
        self._ensure_page_built("同步")
        if self._files_panel is not None:
            self._files_panel.set_scope(kb_id, status_filter=status_filter, force=True)
        self._switch_tab("同步")

    # ------------------------------------------------------------------
    # Tab 5: 设置
    # ------------------------------------------------------------------
    def _build_settings_page(self) -> QWidget:
        self._settings_page = SettingsPage(
            self._controller,
            self._palette,
            on_theme_changed=self._on_theme_changed,
            on_accent_changed=self._on_accent_changed,
            on_pure_black_changed=self._on_pure_black_changed,
            on_close_action_changed=self._on_close_action_changed,
            on_status_message=self._set_status_bar,
            on_refresh_main=self._refresh_all,
            on_run_async=self._run_async,
            on_open_path=self._open_path,
            parent=self,
        )
        return self._settings_page

    # ------------------------------------------------------------------
    # 全局刷新与定时轮询
    # ------------------------------------------------------------------
    def _refresh_all(self) -> None:
        active = self._active_tab
        if active == "概览":
            self._refresh_overview_page()
        elif active == "知识库":
            self._rebuild_kbs_page()
        elif active == "知识库详情":
            self._rebuild_kb_detail()
        elif active == "同步":
            self._rebuild_files_kb_pills()
            if self._files_panel is not None:
                self._files_panel.set_scope(self._filter_kb_id)
        elif active == "设置" and self._settings_page is not None:
            self._settings_page.refresh_active_subtab()

    def _on_auto_refresh_tick(self) -> None:
        if self._quitting or self._busy or not self.isVisible() or self.isMinimized():
            return
        if (self._controller.config.theme_mode or "system").lower() == "system":
            resolved = resolve_theme_mode("system")
            if resolved != self._palette.mode:
                self._apply_effective_theme(resolved)
                return
        self._refresh_all()

    def _warmup_skipped_counts_async(self, kb_ids: Optional[Sequence[str]] = None) -> None:
        if self._quitting:
            return
        self._controller.trigger_async_skipped_scan(
            kb_ids,
            on_done=lambda: (not self._quitting) and self._skipped_warmup_done.emit(),
        )

    # ------------------------------------------------------------------
    # 状态条与旋转动画、后台异步任务器
    # ------------------------------------------------------------------
    def _set_status_bar(self, text: str, *, color: Optional[str] = None, reset_color_ms: int = 0) -> None:
        self._status_reset_timer.stop()
        self._status_bar_lbl.setText(text)
        col = color or self._palette.text_muted
        self._status_bar_lbl.setStyleSheet(f"font-size: 11px; color: {col};")
        if reset_color_ms > 0:
            self._status_reset_timer.start(reset_color_ms)

    def _reset_status_bar_color(self) -> None:
        if not self._busy:
            self._status_bar_lbl.setStyleSheet(f"font-size: 11px; color: {self._palette.text_muted};")

    def _start_spin(self) -> None:
        for btn in (self._hero_sync_btn if "概览" in self._page_widgets else None, self._kb_refresh_btn, self._files_refresh_btn, self._kb_detail_refresh_btn):
            if btn is not None:
                btn.setProperty("busy", "true")
                repolish(btn)
        if not self._spin_timer.isActive():
            self._spin_timer.start()

    def _tick_spin_animation(self) -> None:
        if not self._busy or self._quitting:
            self._spin_timer.stop()
            return
        self._spin_angle = (self._spin_angle + 30) % 360
        col = self._palette.accent
        if "概览" in self._page_widgets:
            self._hero_sync_btn.setIcon(render_vector_icon("refresh", col, 15, angle_deg=self._spin_angle))
        for btn in (self._kb_refresh_btn, self._files_refresh_btn, self._kb_detail_refresh_btn):
            if btn is not None:
                btn.setIcon(render_vector_icon("refresh", col, 17, angle_deg=self._spin_angle))

    def _stop_spin(self) -> None:
        self._spin_timer.stop()
        for btn in (self._hero_sync_btn if "概览" in self._page_widgets else None, self._kb_refresh_btn, self._files_refresh_btn, self._kb_detail_refresh_btn):
            if btn is not None:
                btn.setProperty("busy", "false")
                repolish(btn)
        self._refresh_toolbar_icons()

    def _run_async(self, label: str, task: Callable[[], str]) -> None:
        if self._busy:
            self._set_status_bar("当前有任务正在执行，请稍候...", color=self._palette.accent_amber, reset_color_ms=2500)
            return
        self._busy = True
        self._set_status_bar(f"正在{label}...", color=self._palette.accent_soft_fg)
        self._start_spin()

        worker = FunctionWorker(task, self)
        self._workers.append(worker)

        def _ok(msg_obj: object) -> None:
            self._busy = False
            self._stop_spin()
            self._set_status_bar(str(msg_obj), color=self._palette.accent_green, reset_color_ms=4000)
            self._refresh_all()

        def _err(err_msg: str) -> None:
            self._busy = False
            self._stop_spin()
            self._set_status_bar(f"失败：{err_msg}", color=self._palette.accent_red)
            self._refresh_all()
            QMessageBox.critical(self, "执行失败", err_msg)

        def _done() -> None:
            if worker in self._workers:
                self._workers.remove(worker)
            worker.deleteLater()

        worker.succeeded.connect(_ok)
        worker.failed.connect(_err)
        worker.finished.connect(_done)
        worker.start()

    # ------------------------------------------------------------------
    # 核心业务动作（文件操作、同步操作、知识库操作）
    # ------------------------------------------------------------------
    def _open_local_file(self, rec: FileRecord) -> None:
        target = Path(rec.local_abs_path)
        try:
            if target.is_file():
                os.startfile(os.path.normpath(os.path.abspath(str(target))))
                return
        except Exception as exc:
            logger.warning("打开本地文件失败: %s", exc)
        QMessageBox.information(self, "提示", f"本地文件不存在或无法打开：\n{target}")

    def _open_local_path_folder(self, target: str) -> None:
        raw = str(target or "").strip()
        try:
            if raw and reveal_path_in_explorer(raw):
                return
        except Exception as exc:
            logger.warning("打开文件所在目录失败: %s", exc)
        QMessageBox.information(self, "提示", f"本地路径不存在或已移动：\n{raw or '(空路径)'}")

    def _open_file_folder(self, rec: FileRecord) -> None:
        raw = str(getattr(rec, "local_abs_path", "") or "").strip()
        if not raw:
            QMessageBox.information(self, "提示", "该记录缺少有效的本地路径。")
            return
        self._open_local_path_folder(raw)

    def _open_file_detail(self, rec: FileRecord) -> None:
        latest = self._controller.repo.get_file(rec.file_uid) or rec
        logs = self._controller.list_file_logs(latest.file_uid, limit=20)
        dlg = FileDetailDialog(
            self,
            latest,
            kb_name=self._controller.get_kb_name(latest.ima_kb_id),
            status_spec=file_status_pill_spec(self._palette, latest.sync_status),
            logs=logs,
            palette=self._palette,
            on_open_file=self._open_local_file,
            on_open_folder=self._open_file_folder,
            on_ignore=lambda uid: self._ignore_uids([uid]),
            on_unignore=lambda uid: self._unignore_uids([uid]),
            on_cancel_delete=lambda uid: self._cancel_delete_uids([uid]),
            on_execute_delete=lambda uid: self._execute_delete_uids([uid]),
            on_auto_resolve=lambda uid: self._auto_resolve_uids([uid]),
        )
        dlg.exec()

    def _open_unsupported_detail(self, item: Dict[str, Any]) -> None:
        p = self._palette
        abs_raw = str(item.get("abs_path") or "").strip()
        abs_p = Path(abs_raw) if abs_raw else None
        rel_path = str(item.get("rel_path") or "")
        file_name = str(item.get("file_name") or (abs_p.name if abs_p else "") or rel_path)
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
        if abs_p is not None:
            try:
                st = abs_p.stat()
                mtime_ns = st.st_mtime_ns
                fsize = st.st_size
            except OSError:
                pass
        pseudo = FileRecord(
            file_uid=f"unsupported:{abs_raw}",
            local_abs_path=abs_raw,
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
        dlg = FileDetailDialog(
            self,
            pseudo,
            kb_name=str(item.get("_kb_name") or self._controller.get_kb_name(pseudo.ima_kb_id)),
            status_spec=("压缩包" if is_archive else "不支持", p.pill_muted_bg, p.pill_muted_border, p.pill_muted_fg),
            logs=[],
            palette=p,
            on_open_file=self._open_local_file,
            on_open_folder=self._open_file_folder,
            on_ignore=lambda _u: None,
            on_unignore=lambda _u: None,
            on_cancel_delete=lambda _u: None,
            allow_state_actions=False,
            show_logs_section=False,
        )
        dlg.exec()

    def _format_sync_status_summary(
        self,
        prefix: str,
        scope: str = ALL_KBS_SCOPE,
        *,
        uploaded: int = 0,
        resolved: int = 0,
        summary: Any = None,
    ) -> str:
        st = self._controller.get_dashboard_snapshot(scope).stats
        manual_del = st.manual_required + st.delete_candidates
        parts: List[str] = []
        if uploaded > 0:
            parts.append(f"上传 {uploaded}")
        if summary is not None:
            for attr, label in (
                ("folders_created", "新建目录"),
                ("folders_renamed", "整目录改名"),
                ("folders_deleted", "清理空目录"),
                ("auto_renamed", "自动改名"),
                ("auto_moved", "自动移动"),
                ("auto_updated", "覆盖更新"),
                ("auto_deleted", "自动删除"),
                ("manual_healed", "自动修复"),
            ):
                val = getattr(summary, attr, 0)
                if val > 0:
                    parts.append(f"{label} {val}")
        if resolved > 0:
            parts.append(f"云端消项 {resolved}")
        parts.append(f"已同步 {st.synced}，待同步 {st.pending}，待处理 {manual_del}，失败 {st.failed}")
        return f"{prefix}：{'；'.join(parts)}"

    def _on_primary_toggle(self) -> None:
        snap = self._controller.get_dashboard_snapshot(ALL_KBS_SCOPE)
        if snap.run_state.startswith("运行监控中"):
            self._controller.stop_sync(kb_id=ALL_KBS_SCOPE)
            self._set_status_bar("已停止同步监控。")
            self._refresh_all()
        else:
            self._on_start_all()

    def _on_start_all(self) -> None:
        def job() -> str:
            res = self._controller.start_sync(kb_id=ALL_KBS_SCOPE)
            return self._format_sync_status_summary("已开始监控", ALL_KBS_SCOPE, uploaded=res.uploaded, summary=res)

        self._run_async("启动全部知识库同步", job)

    def _on_sync_now(self, scope: str = ALL_KBS_SCOPE) -> None:
        label = "立即同步全部知识库" if scope == ALL_KBS_SCOPE else f"立即同步 {self._controller.get_kb_name(scope)}"

        def job() -> str:
            rec = self._controller.reconcile_remote(kb_id=scope)
            res = self._controller.scan_now(kb_id=scope)
            resolved_total = rec["resolved_manual"] + rec["confirmed_deleted"]
            prefix = "立即同步完成" if scope == ALL_KBS_SCOPE else f"[{self._controller.get_kb_name(scope)}] 同步完成"
            return self._format_sync_status_summary(
                prefix, scope, uploaded=res.uploaded, resolved=resolved_total, summary=res
            )

        self._run_async(label, job)

    def _on_sync_now_all(self) -> None:
        self._on_sync_now(ALL_KBS_SCOPE)

    def _on_toggle_kb_enabled(self, kb_id: str, enabled: bool) -> None:
        was_running = self._controller.is_global_sync_running()
        self._controller.set_kb_enabled(kb_id, enabled)
        kb_name = self._controller.get_kb_name(kb_id)
        if not enabled:
            self._set_status_bar(f"已取消启用「{kb_name}」，点击顶部启动时将不再同步该知识库。")
            self._refresh_all()
            return
        task = self._controller.config.get_task(kb_id)
        if was_running and task and task.normalized_dirs():
            def job() -> str:
                res = self._controller.start_sync(kb_id=kb_id)
                return self._format_sync_status_summary(f"已启用「{kb_name}」并加入监控", kb_id, uploaded=res.uploaded)

            self._run_async(f"启用并同步 {kb_name}", job)
        else:
            self._set_status_bar(f"已启用「{kb_name}」，点击启动监控即可参与同步。")
            self._refresh_all()

    def _on_add_dir_to_kb(self, kb_id: str) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "添加本地同步目录")
        if not chosen:
            return
        self._controller.add_dir_to_kb(kb_id, str(Path(chosen).resolve()))
        self._set_status_bar("已添加本地同步目录。")
        self._kb_detail_fp = None
        self._refresh_all()

    def _on_remove_dir_from_kb(self, kb_id: str, directory: str) -> None:
        if QMessageBox.question(
            self,
            "确认移除目录",
            f"确定从该知识库的同步配置中移除本地目录吗？\n\n{directory}\n\n（仅解除同步绑定，不会删除任何本地或 IMA 云端文件）",
        ) != QMessageBox.StandardButton.Yes:
            return
        self._controller.remove_dir_from_kb(kb_id, directory)
        self._set_status_bar("已移除目录绑定。")
        self._kb_detail_fp = None
        self._refresh_all()

    def _on_remove_kb_task(self, kb_id: str, kb_name: str) -> None:
        if QMessageBox.question(
            self,
            "确认移除同步任务",
            f"确定移除知识库「{kb_name}」的同步任务吗？\n\n（仅停止监控并移除任务配置，绝不会删除本地文件或 IMA 知识库中的文件）",
        ) != QMessageBox.StandardButton.Yes:
            return
        self._controller.remove_kb_task(kb_id)
        if self._detail_kb_id == kb_id:
            self._detail_kb_id = ""
            if self._active_tab == "知识库详情":
                self._on_kb_detail_back()
        if self._filter_kb_id == kb_id:
            self._filter_kb_id = ALL_KBS_SCOPE
        self._set_status_bar(f"已移除知识库「{kb_name}」的同步任务。")
        self._refresh_all()

    def _clear_panels_selection(self, uids: Sequence[str]) -> None:
        if self._files_panel is not None:
            self._files_panel.clear_selection_uids(uids)
        if self._kb_detail_files_panel is not None:
            self._kb_detail_files_panel.clear_selection_uids(uids)

    def _cancel_delete_uids(self, uids: Sequence[str]) -> None:
        if not uids:
            return
        canceled = sum(1 for uid in uids if self._controller.cancel_delete_candidate(uid))
        if canceled > 0:
            self._clear_panels_selection(uids)
            self._set_status_bar(f"已取消 {canceled} 个文件的删除提醒，保留云端文件。")
            self._refresh_all()

    def _execute_delete_uids(self, uids: Sequence[str]) -> None:
        if not uids:
            return
        if QMessageBox.question(
            self,
            "确认删除云端文件",
            f"确定通过后台静默 API 从 IMA 知识库永久删除所选的 {len(uids)} 个云端文件吗？\n（本地文件不受影响，云端删除后不可恢复）",
        ) != QMessageBox.StandardButton.Yes:
            return

        def job() -> str:
            res = self._controller.execute_delete_candidates(uids)
            deleted = int(res.get("deleted") or 0)
            errors = list(res.get("errors") or [])
            self._clear_panels_selection(uids)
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
            self._clear_panels_selection(uids)
            if errors:
                raise RuntimeError(f"已自动同步 {resolved} 个，但有 {len(errors)} 个失败：{errors[0]}")
            return f"已自动同步对齐 {resolved} 个文件。"

        self._run_async("自动同步对齐选中文件", job)

    def _delete_remote_only_items(self, items: Sequence[Dict[str, Any]]) -> None:
        if not items:
            return
        sample = str(items[0].get("normalized_title") or items[0].get("title") or "")
        desc = f"「{sample}」" if len(items) == 1 else f"所选的 {len(items)} 个仅云端文件"
        if QMessageBox.question(
            self,
            "确认清理仅云端文件",
            f"确定从 IMA 知识库永久删除 {desc} 吗？\n（仅删除 IMA 云端多余文件，删除后不可恢复）",
        ) != QMessageBox.StandardButton.Yes:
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
            self._clear_panels_selection(uids)
            self._set_status_bar(f"已忽略 {count} 个文件，后续不再提醒或上传（可在上方「已忽略」筛选中恢复）。")
            self._refresh_all()

    def _unignore_uids(self, uids: Sequence[str]) -> None:
        if not uids:
            return
        count = self._controller.unignore_files(uids)
        if count > 0:
            self._clear_panels_selection(uids)
            self._set_status_bar(f"已恢复 {count} 个文件参与同步。")
            self._refresh_all()

    def _open_init_wizard(
        self,
        *,
        preset_kb_id: str = "",
        preset_dirs: Optional[List[str]] = None,
    ) -> None:
        def _after() -> None:
            self._overview_channels_fp = None
            self._kbs_page_fp = None
            self._kb_detail_fp = None
            self._files_kb_pills_fp = None
            self._refresh_all()

        dlg = InitWizardDialog(
            self,
            self._controller,
            on_completed=_after,
            preset_kb_id=preset_kb_id,
            preset_dirs=preset_dirs,
        )
        dlg.exec()

    def _copy_text_feedback(self, text: str, btn: QPushButton, orig_label: str) -> None:
        cb = QGuiApplication.clipboard()
        if cb is not None:
            cb.setText(text)
            self._set_status_bar(f"已复制：{text}")
            btn.setText("已复制")
            QTimer.singleShot(1500, lambda: btn.setText(orig_label))

    @staticmethod
    def _open_path(target: Path) -> None:
        target.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(os.path.normpath(os.path.abspath(str(target))))
        except Exception as exc:
            logger.warning("打开目录失败: %s", exc)

    # ------------------------------------------------------------------
    # 原生系统托盘与退出
    # ------------------------------------------------------------------
    def _setup_tray(self) -> None:
        tray = QSystemTrayIcon(get_app_qicon(), self)
        tray.setToolTip("IMA Sync — 腾讯 IMA 知识库同步")

        menu = QMenu()
        menu.setStyleSheet(build_stylesheet(self._palette))
        a_show = menu.addAction("显示主窗口")
        a_show.triggered.connect(self._restore_from_tray)
        a_sync = menu.addAction("立即同步全部")
        a_sync.triggered.connect(self._on_sync_now_all)
        a_toggle = menu.addAction("启动 / 暂停监控")
        a_toggle.triggered.connect(self._on_primary_toggle)
        menu.addSeparator()
        a_quit = menu.addAction("退出 IMA Sync")
        a_quit.triggered.connect(self._quit_app)

        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        self._tray = tray
        self._tray_menu = menu

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self._restore_from_tray()

    def _hide_to_tray(self) -> None:
        self.hide()

    def _restore_from_tray(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()
        self._refresh_all()

    def _finalize_quit(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        self._auto_refresh_timer.stop()
        self._spin_timer.stop()
        if self._tray is not None:
            self._tray.hide()
            self._tray = None
        if self._instance_guard is not None:
            self._instance_guard.release()
        self._controller.shutdown()

    def _quit_app(self) -> None:
        self._finalize_quit()
        app = QApplication.instance()
        if app is not None:
            app.quit()


def launch_qt_app(*, start_minimized: bool = False) -> None:
    """启动原生 PySide6 (Qt 6) IMA Sync 桌面应用。"""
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

    set_windows_app_user_model_id()
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("IMA Sync")
    app.setQuitOnLastWindowClosed(False)

    win = NormSyncQtWindow(start_minimized=start_minimized, enable_tray=True, instance_guard=guard)
    if not start_minimized:
        win.show()
    try:
        app.exec()
    finally:
        win._finalize_quit()
