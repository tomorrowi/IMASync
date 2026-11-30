"""PySide6 设置页（5 大懒加载子页：通用与外观 / 同步与安全 / IMA 凭证 / 运行日志 / 关于）。"""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Dict, List, Optional
import webbrowser

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from normsync import __version__
from normsync.config import IMA_AGENT_INTERFACE_URL, default_db_file, default_log_file
from normsync.credentials import parse_credentials_text
from normsync.system.autostart import is_autostart_enabled, set_autostart_enabled
from normsync.ui.controller import AppController
from normsync.ui.qt.helpers import SETTINGS_SUBTABS
from normsync.ui.qt.list_views import LogListPanel
from normsync.ui.qt.styles import render_brand_pixmap, render_vector_icon
from normsync.ui.qt.widgets import (
    DividerLine,
    FunctionWorker,
    PillBadge,
    SectionLabel,
    SegmentedPillControl,
    SettingListRow,
    ToggleSwitch,
    make_scroll_area,
    repolish,
)
from normsync.ui.theme import ACCENT_PRESET_LIST, ThemePalette


class SettingsPage(QWidget):
    """完整对齐 5 大子页的设置视图（按需懒加载 + 毫秒级主题热切换）。"""

    def __init__(
        self,
        controller: AppController,
        palette: ThemePalette,
        *,
        on_theme_changed: Callable[[str], None],
        on_accent_changed: Callable[[str], None],
        on_pure_black_changed: Callable[[bool], None],
        on_close_action_changed: Callable[[str], None],
        on_status_message: Callable[..., None],
        on_refresh_main: Callable[[], None],
        on_run_async: Callable[[str, Callable[[], str]], None],
        on_open_path: Callable[[Path], None],
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._controller = controller
        self._palette = palette
        self._on_theme_changed = on_theme_changed
        self._on_accent_changed = on_accent_changed
        self._on_pure_black_changed = on_pure_black_changed
        self._on_close_action_changed = on_close_action_changed
        self._on_status_message = on_status_message
        self._on_refresh_main = on_refresh_main
        self._on_run_async = on_run_async
        self._on_open_path = on_open_path

        self._active_subtab: str = "general"
        self._subtab_widgets: Dict[str, QWidget] = {}
        self._subtab_btns: Dict[str, QPushButton] = {}
        self._switches: List[ToggleSwitch] = []
        self._swatch_btns: Dict[str, QPushButton] = {}
        self._workers: List[FunctionWorker] = []

        # 子页关键控件引用
        self._close_action_seg: Optional[SegmentedPillControl] = None
        self._desk_badge: Optional[PillBadge] = None
        self._desk_summary_lbl: Optional[QLabel] = None
        self._cred_badge: Optional[PillBadge] = None
        self._cred_summary_lbl: Optional[QLabel] = None
        self._cred_verify_lbl: Optional[QLabel] = None
        self._cred_local_hint_lbl: Optional[QLabel] = None
        self._cred_cid_edit: Optional[QLineEdit] = None
        self._cred_key_edit: Optional[QLineEdit] = None
        self._cred_cid_eye: Optional[QPushButton] = None
        self._cred_key_eye: Optional[QPushButton] = None
        self._logs_panel: Optional[LogListPanel] = None

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(10)

        title = QLabel("设置", self)
        title.setProperty("role", "pageTitle")
        root.addWidget(title)

        bar = QHBoxLayout()
        bar.setContentsMargins(0, 0, 0, 2)
        bar.setSpacing(6)
        for key, label in SETTINGS_SUBTABS:
            btn = QPushButton(label, self)
            btn.setProperty("role", "subtabBtn")
            btn.setFixedHeight(30)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _c=False, k=key: self.switch_subtab(k))
            bar.addWidget(btn)
            self._subtab_btns[key] = btn
        bar.addStretch(1)
        root.addLayout(bar)

        self._stack = QStackedWidget(self)
        root.addWidget(self._stack, 1)

        self.switch_subtab("general")

    @property
    def active_subtab(self) -> str:
        return self._active_subtab

    def apply_palette(self, palette: ThemePalette) -> None:
        """零重建热更新所有已构建设置子页的配色与矢量图标。"""
        self._palette = palette
        for sw in self._switches:
            sw.set_palette(palette)
        self._refresh_swatch_icons()
        if "credentials" in self._subtab_widgets:
            self.refresh_credentials_card()
        if "sync" in self._subtab_widgets:
            self.refresh_backend_operator_card()
        if self._logs_panel is not None:
            self._logs_panel.set_palette(palette)

    def sync_close_action_display(self, action: str) -> None:
        if self._close_action_seg is None:
            return
        mapping = {"tray": "最小化到托盘", "exit": "直接退出", "ask": "每次询问"}
        self._close_action_seg.set_value(mapping.get(action, "每次询问"))

    def switch_subtab(self, key: str) -> None:
        valid = {k for k, _ in SETTINGS_SUBTABS}
        if key not in valid:
            key = "general"
        self._active_subtab = key

        if key not in self._subtab_widgets:
            builders = {
                "general": self._build_general_subtab,
                "sync": self._build_sync_subtab,
                "credentials": self._build_credentials_subtab,
                "logs": self._build_logs_subtab,
                "about": self._build_about_subtab,
            }
            widget = builders[key]()
            self._subtab_widgets[key] = widget
            self._stack.addWidget(widget)

        self._stack.setCurrentWidget(self._subtab_widgets[key])
        for k, btn in self._subtab_btns.items():
            btn.setProperty("active", "true" if k == key else "false")
            repolish(btn)

        if key == "credentials":
            self.refresh_credentials_card()
        elif key == "sync":
            self.refresh_backend_operator_card()
        elif key == "logs" and self._logs_panel is not None:
            self._logs_panel.refresh(force=True)

    def refresh_active_subtab(self) -> None:
        if self._active_subtab == "logs" and self._logs_panel is not None:
            self._logs_panel.refresh()
        elif self._active_subtab == "credentials":
            self.refresh_credentials_card()

    def _new_switch(self, checked: bool, on_toggled: Callable[[bool], None], parent: QWidget) -> ToggleSwitch:
        sw = ToggleSwitch(self._palette, checked=checked, parent=parent)
        sw.toggled.connect(lambda val: on_toggled(bool(val)))
        self._switches.append(sw)
        return sw

    def _refresh_swatch_icons(self) -> None:
        p = self._palette
        for spec in ACCENT_PRESET_LIST:
            btn = self._swatch_btns.get(spec.key)
            if btn is None:
                continue
            dot_hex = spec.dark_accent if p.mode == "dark" else spec.light_accent
            ring = p.text_primary if spec.key == p.accent_key else ""
            btn.setIcon(render_vector_icon("swatch", dot_hex, 24, extra=ring))

    # ------------------------------------------------------------------
    # 子页 1：通用与外观
    # ------------------------------------------------------------------
    def _build_general_subtab(self) -> QWidget:
        cfg = self._controller.config
        sa, body, lay = make_scroll_area(self)

        lay.addWidget(SectionLabel("外观与主题", body, top_margin=0))
        c_theme = QFrame(body)
        c_theme.setProperty("role", "card")
        tl = QVBoxLayout(c_theme)
        tl.setContentsMargins(18, 12, 18, 12)
        tl.setSpacing(10)

        row_theme = SettingListRow("界面主题模式", "跟随 Windows 系统外观，或手动锁定深色 / 浅色模式", parent=c_theme)
        init_theme = "浅色模式" if cfg.theme_mode == "light" else ("深色模式" if cfg.theme_mode == "dark" else "跟随设备")
        seg_theme = SegmentedPillControl(["跟随设备", "深色模式", "浅色模式"], init_theme, row_theme)
        seg_theme.value_changed.connect(self._on_theme_changed)
        row_theme.right_layout.addWidget(seg_theme)
        tl.addWidget(row_theme)

        tl.addWidget(DividerLine(c_theme))

        row_accent = SettingListRow("主题强调色", "全局导航激活态、主要操作按钮与滑动开关的视觉主色", parent=c_theme)
        for spec in ACCENT_PRESET_LIST:
            sb = QPushButton(row_accent)
            sb.setFixedSize(28, 28)
            sb.setStyleSheet("background: transparent; border: none; padding: 0;")
            sb.setToolTip(spec.label)
            sb.setCursor(Qt.CursorShape.PointingHandCursor)
            sb.clicked.connect(lambda _c=False, k=spec.key: self._on_accent_changed(k))
            row_accent.right_layout.addWidget(sb)
            self._swatch_btns[spec.key] = sb
        self._refresh_swatch_icons()
        tl.addWidget(row_accent)

        tl.addWidget(DividerLine(c_theme))

        row_black = SettingListRow("纯黑深色模式（OLED）", "深色模式下采用纯黑底色，呈现更高对比度与更低功耗", parent=c_theme)
        row_black.right_layout.addWidget(self._new_switch(cfg.pure_black, self._on_pure_black_changed, row_black))
        tl.addWidget(row_black)
        lay.addWidget(c_theme)

        lay.addWidget(SectionLabel("系统与启动", body))
        c_sys = QFrame(body)
        c_sys.setProperty("role", "card")
        sl = QVBoxLayout(c_sys)
        sl.setContentsMargins(18, 12, 18, 12)
        sl.setSpacing(10)

        row_close = SettingListRow("点击关闭按钮时", "选择主窗口点击右上角关闭按钮后的默认行为", parent=c_sys)
        init_close = (
            "最小化到托盘"
            if cfg.close_action == "tray"
            else ("直接退出" if cfg.close_action == "exit" else "每次询问")
        )
        self._close_action_seg = SegmentedPillControl(["每次询问", "最小化到托盘", "直接退出"], init_close, row_close)
        self._close_action_seg.value_changed.connect(self._on_close_action_changed)
        row_close.right_layout.addWidget(self._close_action_seg)
        sl.addWidget(row_close)

        sl.addWidget(DividerLine(c_sys))

        row_auto = SettingListRow("开机自启动", "Windows 登录后静默驻留系统托盘，无需管理员权限", parent=c_sys)
        sw_auto = self._new_switch(is_autostart_enabled() or cfg.auto_start_windows, self._toggle_autostart, row_auto)
        self._autostart_sw = sw_auto
        row_auto.right_layout.addWidget(sw_auto)
        sl.addWidget(row_auto)

        sl.addWidget(DividerLine(c_sys))

        row_launch = SettingListRow("启动后自动开启监控", "程序打开后自动开始监听所有已启用且已初始化的知识库", parent=c_sys)
        row_launch.right_layout.addWidget(
            self._new_switch(cfg.auto_start_sync_on_launch, self._toggle_auto_sync_launch, row_launch)
        )
        sl.addWidget(row_launch)
        lay.addWidget(c_sys)

        lay.addStretch(1)
        return sa

    def _toggle_autostart(self, enabled: bool) -> None:
        ok, msg = set_autostart_enabled(enabled)
        if ok:
            cfg = self._controller.config
            cfg.auto_start_windows = enabled
            self._controller.save_config(cfg)
            self._on_status_message(msg)
        else:
            self._autostart_sw.setCheckedSilently(not enabled)
            QMessageBox.warning(self, "开机自启动设置失败", msg)

    def _toggle_auto_sync_launch(self, enabled: bool) -> None:
        cfg = self._controller.config
        cfg.auto_start_sync_on_launch = enabled
        self._controller.save_config(cfg)
        self._on_status_message("已开启启动后自动同步监控。" if enabled else "已关闭启动后自动同步监控。")

    # ------------------------------------------------------------------
    # 子页 2：同步与安全
    # ------------------------------------------------------------------
    def _build_sync_subtab(self) -> QWidget:
        p = self._palette
        cfg = self._controller.config
        sa, body, lay = make_scroll_area(self)

        lay.addWidget(SectionLabel("同步策略与安全保护", body, top_margin=0))
        c_sync = QFrame(body)
        c_sync.setProperty("role", "card")
        yl = QVBoxLayout(c_sync)
        yl.setContentsMargins(18, 12, 18, 12)
        yl.setSpacing(10)

        row_test = SettingListRow("测试保护模式", "开启时仅允许向 NormSync_Test 写入；同步正式知识库前请关闭", parent=c_sync)
        row_test.right_layout.addWidget(self._new_switch(cfg.test_kb_only, self._toggle_test_only, row_test))
        yl.addWidget(row_test)

        self._ed_stab = self._add_param_row(yl, c_sync, "文件稳定等待", "检测到新增文件后等待写入稳定的缓冲时间", str(cfg.stability_seconds), "秒")
        self._ed_interval = self._add_param_row(yl, c_sync, "定时全量扫描间隔", "后台周期性全量扫描绑定目录的时间间隔", str(cfg.full_scan_interval_seconds), "秒")
        self._ed_del_max = self._add_param_row(yl, c_sync, "批量删除熔断阈值", "单次本地缺失超过该数量时自动暂停同步，防止误删", str(cfg.delete_max_batch_count), "个")
        self._ed_del_grace = self._add_param_row(yl, c_sync, "延迟删除宽限期", "本地删除后在待确认清单中保留的缓冲时长", str(cfg.delete_grace_hours), "小时")

        yl.addWidget(DividerLine(c_sync))
        save_row = QHBoxLayout()
        hint = QLabel("修改数值后点击右侧按钮立即生效", c_sync)
        hint.setProperty("role", "caption")
        save_row.addWidget(hint)
        save_row.addStretch(1)
        btn_save = QPushButton("保存参数", c_sync)
        btn_save.setProperty("role", "ctaBtn")
        btn_save.setFixedHeight(32)
        btn_save.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_save.clicked.connect(self._save_sync_params)
        save_row.addWidget(btn_save)
        yl.addLayout(save_row)
        lay.addWidget(c_sync)

        # IMA 后台静默 API 全自动同步卡片
        lay.addWidget(SectionLabel("IMA 后台静默 API 全自动同步", body))
        c_desk = QFrame(body)
        c_desk.setProperty("role", "card")
        dl = QVBoxLayout(c_desk)
        dl.setContentsMargins(18, 12, 18, 12)
        dl.setSpacing(10)

        ds_top = QHBoxLayout()
        ds_top.setSpacing(8)
        self._desk_badge = PillBadge("● 检测中", bg=p.pill_muted_bg, border=p.pill_muted_border, fg=p.pill_muted_fg, radius=10, font_px=10, pad_x=9)
        ds_top.addWidget(self._desk_badge)
        self._desk_summary_lbl = QLabel("", c_desk)
        self._desk_summary_lbl.setProperty("role", "captionSecondary")
        self._desk_summary_lbl.setWordWrap(True)
        ds_top.addWidget(self._desk_summary_lbl, 1)

        btn_test = QPushButton("测试后台连接", c_desk)
        btn_test.setProperty("role", "outlineBtn")
        btn_test.setFixedHeight(30)
        btn_test.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_test.clicked.connect(self._test_backend_connection)
        ds_top.addWidget(btn_test)

        btn_clear = QPushButton("清除", c_desk)
        btn_clear.setProperty("role", "dangerBtn")
        btn_clear.setFixedHeight(30)
        btn_clear.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_clear.clicked.connect(self._clear_backend_session)
        ds_top.addWidget(btn_clear)
        dl.addLayout(ds_top)

        ds_auth = QHBoxLayout()
        ds_auth.setSpacing(8)
        btn_qr = QPushButton("扫码登录授权", c_desk)
        btn_qr.setProperty("role", "ctaBtn")
        btn_qr.setFixedHeight(32)
        btn_qr.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_qr.clicked.connect(self._qr_login_backend)
        ds_auth.addWidget(btn_qr)

        btn_paste = QPushButton("从剪贴板导入会话", c_desk)
        btn_paste.setProperty("role", "outlineBtn")
        btn_paste.setFixedHeight(32)
        btn_paste.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_paste.clicked.connect(self._paste_backend_session)
        ds_auth.addWidget(btn_paste)

        auth_tip = QLabel("仅需独立扫码一次，凭证加密存于 Windows 凭据管理器并自动续期，全程后台静默运行。", c_desk)
        auth_tip.setProperty("role", "micro")
        auth_tip.setWordWrap(True)
        ds_auth.addWidget(auth_tip, 1)
        dl.addLayout(ds_auth)

        dl.addWidget(DividerLine(c_desk))

        self._sw_desk_auto = self._add_desk_toggle(dl, c_desk, "启用 IMA 后台静默 API 全自动同步", "纯后台直连 IMA 接口补齐新建目录/改名/移动/删除能力（零窗口闪烁，彻底无需运行 IMA 客户端）", cfg.desktop_automation_enabled, first=True)
        self._sw_auto_folders = self._add_desk_toggle(dl, c_desk, "自动新建多级文件夹", "本地新建子目录时自动在 IMA 知识库中同步建立对应目录并上传文件", cfg.auto_create_folders)
        self._sw_empty_folders = self._add_desk_toggle(dl, c_desk, "同步空文件夹与自动清理空壳目录", "同步创建本地空目录；本地目录删除且云端已清空时自动清理空壳文件夹", cfg.sync_empty_folders)
        self._sw_rename_move = self._add_desk_toggle(dl, c_desk, "自动同步改名与移动目录（含整目录改名优化）", "本地文件或整个文件夹改名/移动时，自动在 IMA 中同步改名与移动", cfg.auto_rename_move)
        self._sw_auto_update = self._add_desk_toggle(dl, c_desk, "文件内容修改时自动覆盖更新", "先通过 OpenAPI 上传新版并确认入库，再自动移除 IMA 旧版（零数据丢失）", cfg.auto_update_content)

        dl.addWidget(DividerLine(c_desk))
        row_dp = SettingListRow("本地删除同步策略", "保留空盘与批量超阈值熔断红线；推荐「确认后一键删」（软件内点删除云端即自动同步删）", parent=c_desk)
        policy_map = {"confirm": "确认后一键删", "auto": "自动同步删除", "keep_remote": "仅增不删"}
        seg_dp = SegmentedPillControl(["确认后一键删", "自动同步删除", "仅增不删"], policy_map.get(cfg.delete_policy, "确认后一键删"), row_dp)
        seg_dp.value_changed.connect(self._on_delete_policy_changed)
        row_dp.right_layout.addWidget(seg_dp)
        dl.addWidget(row_dp)
        lay.addWidget(c_desk)

        # 配置跨机迁移卡片
        lay.addWidget(SectionLabel("配置跨机迁移", body))
        c_mig = QFrame(body)
        c_mig.setProperty("role", "card")
        ml = QVBoxLayout(c_mig)
        ml.setContentsMargins(18, 12, 18, 12)
        row_mig = SettingListRow("导出 / 导入同步配置", "导出为 JSON 文件（不含 API Key 密钥），便于换机快速恢复多知识库与目录映射", parent=c_mig)
        btn_exp = QPushButton("导出配置", row_mig)
        btn_exp.setProperty("role", "outlineBtn")
        btn_exp.setFixedHeight(32)
        btn_exp.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_exp.clicked.connect(self._export_config)
        row_mig.right_layout.addWidget(btn_exp)

        btn_imp = QPushButton("导入配置", row_mig)
        btn_imp.setProperty("role", "outlineBtn")
        btn_imp.setFixedHeight(32)
        btn_imp.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_imp.clicked.connect(self._import_config)
        row_mig.right_layout.addWidget(btn_imp)
        ml.addWidget(row_mig)
        lay.addWidget(c_mig)

        lay.addStretch(1)
        self.refresh_backend_operator_card()
        return sa

    def _add_param_row(self, parent_lay: QVBoxLayout, card: QWidget, title: str, sub: str, val: str, unit: str) -> QLineEdit:
        parent_lay.addWidget(DividerLine(card))
        row = SettingListRow(title, sub, parent=card)
        edit = QLineEdit(val, row)
        edit.setFixedSize(84, 30)
        edit.setAlignment(Qt.AlignmentFlag.AlignRight)
        row.right_layout.addWidget(edit)
        u_lbl = QLabel(unit, row)
        u_lbl.setProperty("role", "caption")
        u_lbl.setFixedWidth(28)
        row.right_layout.addWidget(u_lbl)
        parent_lay.addWidget(row)
        return edit

    def _add_desk_toggle(
        self,
        parent_lay: QVBoxLayout,
        card: QWidget,
        title: str,
        sub: str,
        checked: bool,
        *,
        first: bool = False,
    ) -> ToggleSwitch:
        if not first:
            parent_lay.addWidget(DividerLine(card))
        row = SettingListRow(title, sub, parent=card)
        sw = self._new_switch(checked, lambda _v: self._save_desk_toggles(), row)
        row.right_layout.addWidget(sw)
        parent_lay.addWidget(row)
        return sw

    def _toggle_test_only(self, enabled: bool) -> None:
        cfg = self._controller.config
        cfg.test_kb_only = enabled
        self._controller.save_config(cfg)
        self._on_status_message(
            "已开启测试保护模式（仅允许向 NormSync_Test 写入）。" if enabled else "已关闭测试保护模式，可同步全部正式知识库。"
        )
        self._on_refresh_main()

    def _save_sync_params(self) -> None:
        try:
            stab = max(1, int(self._ed_stab.text().strip()))
            interval = max(10, int(self._ed_interval.text().strip()))
            del_max = max(1, int(self._ed_del_max.text().strip()))
            del_grace = max(0, int(self._ed_del_grace.text().strip()))
        except ValueError:
            QMessageBox.warning(self, "参数格式错误", "同步参数必须为有效整数。")
            return
        cfg = self._controller.config
        cfg.stability_seconds = stab
        cfg.full_scan_interval_seconds = interval
        cfg.delete_max_batch_count = del_max
        cfg.delete_grace_hours = del_grace
        self._controller.save_config(cfg)
        self._on_status_message("同步安全参数已保存并生效。")
        self._on_refresh_main()

    def _save_desk_toggles(self) -> None:
        cfg = self._controller.config
        cfg.desktop_automation_enabled = self._sw_desk_auto.isChecked()
        cfg.auto_create_folders = self._sw_auto_folders.isChecked()
        cfg.sync_empty_folders = self._sw_empty_folders.isChecked()
        cfg.auto_rename_move = self._sw_rename_move.isChecked()
        cfg.auto_update_content = self._sw_auto_update.isChecked()
        self._controller.save_config(cfg)
        self._on_status_message(
            "已更新 IMA 后台静默 API 全自动同步开关并即时生效。"
            if cfg.desktop_automation_enabled
            else "已关闭后台扩展管理接口，切换回纯官方 OpenAPI 只增模式。"
        )
        self._on_refresh_main()

    def _on_delete_policy_changed(self, label: str) -> None:
        rev = {"确认后一键删": "confirm", "自动同步删除": "auto", "仅增不删": "keep_remote"}
        policy = rev.get(label, "confirm")
        cfg = self._controller.config
        cfg.delete_policy = policy
        cfg.auto_delete_remote = policy == "auto"
        self._controller.save_config(cfg)
        self._on_status_message(f"已切换本地删除同步策略为「{label}」。")
        self._on_refresh_main()

    def refresh_backend_operator_card(self) -> None:
        if self._desk_badge is None or self._desk_summary_lbl is None:
            return
        p = self._palette
        st = self._controller.get_desktop_operator_status()
        if st.available:
            self._desk_badge.setText("● 已授权就绪")
            self._desk_badge.set_colors(bg=p.pill_green_bg, border=p.pill_green_border, fg=p.pill_green_fg)
        else:
            self._desk_badge.setText("● 待扫码授权")
            self._desk_badge.set_colors(bg=p.pill_amber_bg, border=p.pill_amber_border, fg=p.pill_amber_fg)
        self._desk_summary_lbl.setText(st.message)

    def _qr_login_backend(self) -> None:
        def job() -> str:
            _sess, msg = self._controller.authorize_web_session_via_qr()
            QTimer.singleShot(0, self.refresh_backend_operator_card)
            return msg

        self._on_run_async("微信扫码授权 IMA 后台静默 API", job)

    def _paste_backend_session(self) -> None:
        cb = QGuiApplication.clipboard()
        raw = cb.text() if cb is not None else ""
        if not raw.strip():
            QMessageBox.warning(self, "剪贴板为空", "剪贴板中未读取到文本内容。")
            return

        def job() -> str:
            _sess, msg = self._controller.save_web_session_from_text(raw)
            QTimer.singleShot(0, self.refresh_backend_operator_card)
            return msg

        self._on_run_async("从剪贴板导入并验证 IMA 后台会话", job)

    def _clear_backend_session(self) -> None:
        st = self._controller.get_web_session_status()
        if not st.configured:
            self._on_status_message("当前尚未保存后台授权会话。")
            return
        if QMessageBox.question(
            self,
            "确认清除后台授权",
            "确定清除本机 Windows 凭据管理器中保存的 IMA 后台管理会话吗？\n\n清除后自动新建目录/改名/移动/删除将暂停，需重新扫码授权。",
        ) != QMessageBox.StandardButton.Yes:
            return
        self._controller.clear_web_session()
        self.refresh_backend_operator_card()
        self._on_status_message("已清除 IMA 后台管理授权会话。")

    def _test_backend_connection(self) -> None:
        def job() -> str:
            st = self._controller.verify_backend_session()
            QTimer.singleShot(0, self.refresh_backend_operator_card)
            return st.message

        self._on_run_async("检测 IMA 后台静默 API 连通性", job)

    def _export_config(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "导出同步配置（不含密钥）", "ima_sync_config.json", "JSON (*.json)")
        if not path:
            return
        self._controller.export_config(Path(path))
        self._on_status_message(f"配置已导出至：{path}")

    def _import_config(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "导入同步配置", "", "JSON (*.json)")
        if not path:
            return
        try:
            self._controller.import_config(Path(path))
            self._on_status_message(f"已从 {path} 导入配置。")
            self._on_refresh_main()
        except Exception as exc:
            QMessageBox.critical(self, "导入失败", str(exc))

    # ------------------------------------------------------------------
    # 子页 3：IMA OpenAPI 凭证
    # ------------------------------------------------------------------
    def _build_credentials_subtab(self) -> QWidget:
        p = self._palette
        sa, body, lay = make_scroll_area(self)

        lay.addWidget(SectionLabel("凭证状态", body, top_margin=0))
        c_stat = QFrame(body)
        c_stat.setProperty("role", "card")
        sl = QVBoxLayout(c_stat)
        sl.setContentsMargins(18, 14, 18, 14)
        sl.setSpacing(8)

        top = QHBoxLayout()
        top.setSpacing(8)
        self._cred_badge = PillBadge("● 检测中", bg=p.pill_muted_bg, border=p.pill_muted_border, fg=p.pill_muted_fg, radius=10, font_px=10, pad_x=9)
        top.addWidget(self._cred_badge)
        self._cred_summary_lbl = QLabel("", c_stat)
        self._cred_summary_lbl.setProperty("role", "captionSecondary")
        self._cred_summary_lbl.setWordWrap(True)
        top.addWidget(self._cred_summary_lbl, 1)

        btn_test = QPushButton("测试连通性", c_stat)
        btn_test.setProperty("role", "outlineBtn")
        btn_test.setFixedHeight(30)
        btn_test.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_test.clicked.connect(self._on_test_credentials)
        top.addWidget(btn_test)

        btn_clr = QPushButton("清除", c_stat)
        btn_clr.setProperty("role", "dangerBtn")
        btn_clr.setFixedHeight(30)
        btn_clr.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_clr.clicked.connect(self._on_clear_credentials)
        top.addWidget(btn_clr)
        sl.addLayout(top)

        self._cred_verify_lbl = QLabel("凭证一次保存后永久加密存于 Windows 凭据管理器，下次启动自动生效，无需重复填写。", c_stat)
        self._cred_verify_lbl.setProperty("role", "caption")
        self._cred_verify_lbl.setWordWrap(True)
        sl.addWidget(self._cred_verify_lbl)
        lay.addWidget(c_stat)

        # 官方获取引导
        lay.addWidget(SectionLabel("官网获取引导与一键填入", body))
        c_guide = QFrame(body)
        c_guide.setProperty("role", "card")
        gl = QVBoxLayout(c_guide)
        gl.setContentsMargins(18, 14, 18, 14)
        gl.setSpacing(8)

        steps = [
            ("1", "打开 IMA 官网「Agent 接口」页面（或在 IMA 客户端点击头像 → Claw配置），扫码登录后点击「获取 API Key」。"),
            ("2", "复制页面展示的 Client ID 与 API Key（注意：API Key 仅明文展示一次，如遗失需在官网删除后重新生成）。"),
            ("3", "回到此处点击「从剪贴板智能填入」自动识别填充；若本机已配置过 IMA 技能/环境变量，可直接「一键导入本机配置」。"),
        ]
        for num, desc in steps:
            sr = QHBoxLayout()
            sr.setSpacing(10)
            sr.addWidget(PillBadge(num, bg=p.accent_soft_bg, border=p.accent_soft_border, fg=p.accent_soft_fg, radius=11, font_px=10, pad_x=6, pad_y=2), 0, Qt.AlignmentFlag.AlignTop)
            dlbl = QLabel(desc, c_guide)
            dlbl.setProperty("role", "captionSecondary")
            dlbl.setWordWrap(True)
            sr.addWidget(dlbl, 1)
            gl.addLayout(sr)

        gl.addWidget(DividerLine(c_guide))

        acts = QHBoxLayout()
        acts.setSpacing(8)
        btn_portal = QPushButton("前往 IMA 官网获取凭证 ↗", c_guide)
        btn_portal.setProperty("role", "ctaBtn")
        btn_portal.setFixedHeight(34)
        btn_portal.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_portal.clicked.connect(self._open_ima_portal)
        acts.addWidget(btn_portal)

        btn_smart = QPushButton("从剪贴板智能填入", c_guide)
        btn_smart.setProperty("role", "outlineBtn")
        btn_smart.setFixedHeight(34)
        btn_smart.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_smart.clicked.connect(self._smart_paste_credentials)
        acts.addWidget(btn_smart)

        btn_imp_loc = QPushButton("一键导入本机配置", c_guide)
        btn_imp_loc.setProperty("role", "outlineBtn")
        btn_imp_loc.setFixedHeight(34)
        btn_imp_loc.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_imp_loc.clicked.connect(self._import_local_credentials)
        acts.addWidget(btn_imp_loc)
        acts.addStretch(1)
        gl.addLayout(acts)

        self._cred_local_hint_lbl = QLabel("", c_guide)
        self._cred_local_hint_lbl.setProperty("role", "micro")
        self._cred_local_hint_lbl.setWordWrap(True)
        gl.addWidget(self._cred_local_hint_lbl)
        lay.addWidget(c_guide)

        # 手动填写卡片
        lay.addWidget(SectionLabel("填写或更新 IMA OpenAPI 凭证", body))
        c_form = QFrame(body)
        c_form.setProperty("role", "card")
        fl = QVBoxLayout(c_form)
        fl.setContentsMargins(18, 14, 18, 14)
        fl.setSpacing(10)

        r_cid = SettingListRow("Client ID", "对应官网页面展示的 Client ID", parent=c_form)
        self._cred_cid_edit = QLineEdit(r_cid)
        self._cred_cid_edit.setPlaceholderText("粘贴或输入 Client ID")
        self._cred_cid_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._cred_cid_edit.setFixedSize(260, 32)
        r_cid.right_layout.addWidget(self._cred_cid_edit)
        b_cid_p = QPushButton("粘贴", r_cid)
        b_cid_p.setProperty("role", "rowBtn")
        b_cid_p.setFixedHeight(28)
        b_cid_p.setCursor(Qt.CursorShape.PointingHandCursor)
        b_cid_p.clicked.connect(lambda: self._paste_single_cred("cid"))
        r_cid.right_layout.addWidget(b_cid_p)
        self._cred_cid_eye = QPushButton("显示", r_cid)
        self._cred_cid_eye.setProperty("role", "rowBtn")
        self._cred_cid_eye.setFixedHeight(28)
        self._cred_cid_eye.setCursor(Qt.CursorShape.PointingHandCursor)
        self._cred_cid_eye.clicked.connect(lambda: self._toggle_cred_eye("cid"))
        r_cid.right_layout.addWidget(self._cred_cid_eye)
        fl.addWidget(r_cid)

        fl.addWidget(DividerLine(c_form))

        r_key = SettingListRow("API Key", "对应官网页面生成的 API Key（仅加密保存）", parent=c_form)
        self._cred_key_edit = QLineEdit(r_key)
        self._cred_key_edit.setPlaceholderText("粘贴或输入 API Key")
        self._cred_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._cred_key_edit.setFixedSize(260, 32)
        r_key.right_layout.addWidget(self._cred_key_edit)
        b_key_p = QPushButton("粘贴", r_key)
        b_key_p.setProperty("role", "rowBtn")
        b_key_p.setFixedHeight(28)
        b_key_p.setCursor(Qt.CursorShape.PointingHandCursor)
        b_key_p.clicked.connect(lambda: self._paste_single_cred("key"))
        r_key.right_layout.addWidget(b_key_p)
        self._cred_key_eye = QPushButton("显示", r_key)
        self._cred_key_eye.setProperty("role", "rowBtn")
        self._cred_key_eye.setFixedHeight(28)
        self._cred_key_eye.setCursor(Qt.CursorShape.PointingHandCursor)
        self._cred_key_eye.clicked.connect(lambda: self._toggle_cred_eye("key"))
        r_key.right_layout.addWidget(self._cred_key_eye)
        fl.addWidget(r_key)

        fl.addWidget(DividerLine(c_form))

        foot = QHBoxLayout()
        url_lbl = QLabel(f"官方接口地址：{IMA_AGENT_INTERFACE_URL}", c_form)
        url_lbl.setProperty("role", "caption")
        foot.addWidget(url_lbl)
        foot.addStretch(1)
        btn_save_cred = QPushButton("保存并验证", c_form)
        btn_save_cred.setProperty("role", "ctaBtn")
        btn_save_cred.setFixedHeight(32)
        btn_save_cred.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_save_cred.clicked.connect(self._save_credentials)
        foot.addWidget(btn_save_cred)
        fl.addLayout(foot)
        lay.addWidget(c_form)

        lay.addStretch(1)
        self.refresh_credentials_card()
        return sa

    def refresh_credentials_card(self) -> None:
        p = self._palette
        status = self._controller.get_credential_status()
        if self._cred_badge is not None:
            if status.configured:
                self._cred_badge.setText("● 已配置")
                self._cred_badge.set_colors(bg=p.pill_green_bg, border=p.pill_green_border, fg=p.pill_green_fg)
            else:
                self._cred_badge.setText("● 未配置")
                self._cred_badge.set_colors(bg=p.pill_amber_bg, border=p.pill_amber_border, fg=p.pill_amber_fg)
        if self._cred_summary_lbl is not None:
            if status.configured:
                self._cred_summary_lbl.setText(
                    f"Client ID: {status.client_id_masked}  ·  API Key: {status.api_key_masked}  ·  Windows 凭据管理器"
                )
                self._cred_summary_lbl.setStyleSheet(f"font-size: 11px; color: {p.text_secondary};")
            else:
                self._cred_summary_lbl.setText("尚未保存 IMA OpenAPI 凭证，请前往官网获取后粘贴保存或一键导入")
                self._cred_summary_lbl.setStyleSheet(f"font-size: 11px; color: {p.accent_amber};")

        cred_btn = self._subtab_btns.get("credentials")
        if cred_btn is not None:
            cred_btn.setText("IMA 凭证" if status.configured else "IMA 凭证 ●")

        local_cand = self._controller.discover_local_credentials()
        if self._cred_local_hint_lbl is not None:
            if local_cand is not None:
                self._cred_local_hint_lbl.setText(
                    f"✓ 已检测到本机 IMA 配置（{local_cand.source_label}），点击「一键导入本机配置」即可直接同步。"
                )
                self._cred_local_hint_lbl.setStyleSheet(f"font-size: 10px; color: {p.accent_green};")
            else:
                self._cred_local_hint_lbl.setText(
                    "说明：若本机曾通过 ima-skills / Claw 配置过 ~/.config/ima 或 IMA_OPENAPI_* 环境变量，支持一键导入。"
                )
                self._cred_local_hint_lbl.setStyleSheet(f"font-size: 10px; color: {p.text_muted};")

    def _set_cred_feedback(self, text: str, color: Optional[str] = None) -> None:
        if self._cred_verify_lbl is not None:
            self._cred_verify_lbl.setText(text)
            self._cred_verify_lbl.setStyleSheet(f"font-size: 11px; color: {color or self._palette.text_muted};")

    def _toggle_cred_eye(self, field: str) -> None:
        edit = self._cred_cid_edit if field == "cid" else self._cred_key_edit
        btn = self._cred_cid_eye if field == "cid" else self._cred_key_eye
        if edit is None or btn is None:
            return
        if edit.echoMode() == QLineEdit.EchoMode.Password:
            edit.setEchoMode(QLineEdit.EchoMode.Normal)
            btn.setText("隐藏")
        else:
            edit.setEchoMode(QLineEdit.EchoMode.Password)
            btn.setText("显示")

    def _paste_single_cred(self, field: str) -> None:
        cb = QGuiApplication.clipboard()
        raw = (cb.text() if cb is not None else "").strip()
        if not raw:
            self._on_status_message("剪贴板为空，请先复制内容。", color=self._palette.accent_amber, reset_color_ms=3000)
            return
        cid, key = parse_credentials_text(raw)
        if cid and key and self._cred_cid_edit is not None and self._cred_key_edit is not None:
            self._cred_cid_edit.setText(cid)
            self._cred_key_edit.setText(key)
            self._set_cred_feedback("已从剪贴板自动识别并填入 Client ID 与 API Key，请点击「保存并验证」。", self._palette.accent_soft_fg)
            return
        if field == "cid" and self._cred_cid_edit is not None:
            self._cred_cid_edit.setText(cid or raw.splitlines()[0].strip())
        elif self._cred_key_edit is not None:
            self._cred_key_edit.setText(key or raw.splitlines()[0].strip())
        self._on_status_message("已粘贴到输入框。", reset_color_ms=2500)

    def _open_ima_portal(self) -> None:
        try:
            webbrowser.open(IMA_AGENT_INTERFACE_URL)
            self._on_status_message(f"已在浏览器打开 IMA 官方凭证页面：{IMA_AGENT_INTERFACE_URL}")
        except Exception as exc:
            QMessageBox.critical(self, "打开失败", f"无法打开浏览器，请手动访问：\n{IMA_AGENT_INTERFACE_URL}\n\n{exc}")

    def _smart_paste_credentials(self) -> None:
        cb = QGuiApplication.clipboard()
        raw = cb.text() if cb is not None else ""
        if not raw.strip():
            QMessageBox.information(self, "剪贴板为空", "请先前往 IMA 官网复制 Client ID 和 API Key，再点击「从剪贴板智能填入」。")
            return
        cid, key = parse_credentials_text(raw)
        if cid and self._cred_cid_edit is not None:
            self._cred_cid_edit.setText(cid)
        if key and self._cred_key_edit is not None:
            self._cred_key_edit.setText(key)
        if cid and key:
            self._set_cred_feedback("✓ 已自动识别并填入 Client ID 与 API Key，请点击下方「保存并验证」。", self._palette.accent_green)
            self._on_status_message("已从剪贴板自动识别 Client ID 与 API Key。")
        elif cid or key:
            found = "Client ID" if cid else "API Key"
            missing = "API Key" if cid else "Client ID"
            self._set_cred_feedback(f"已识别并填入 {found}，请继续复制 {missing} 后点击对应输入框旁的「粘贴」。", self._palette.accent_amber)
        else:
            QMessageBox.warning(self, "未能自动识别", "剪贴板中未识别到标准的 Client ID / API Key 格式。")

    def _import_local_credentials(self) -> None:
        try:
            found = self._controller.import_local_credentials()
        except Exception as exc:
            QMessageBox.information(self, "未检测到本机 IMA 配置", str(exc))
            self.refresh_credentials_card()
            return
        self.refresh_credentials_card()
        self._set_cred_feedback(f"已从 {found.source_label} 导入凭证，正在验证 IMA 连通性...", self._palette.accent_soft_fg)
        self._verify_credentials_async(f"已从 {found.source_label} 一键导入")

    def _on_test_credentials(self) -> None:
        if not self._controller.get_credential_status().configured:
            QMessageBox.warning(self, "尚未配置凭证", "本机尚未保存 IMA OpenAPI 凭证，请先填写保存或一键导入。")
            return
        self._set_cred_feedback("正在连接 IMA OpenAPI 验证凭证有效性...", self._palette.accent_soft_fg)
        self._verify_credentials_async("连通性验证")

    def _on_clear_credentials(self) -> None:
        if not self._controller.get_credential_status().configured:
            self._on_status_message("当前尚未保存任何 IMA 凭证。")
            return
        if QMessageBox.question(
            self,
            "确认清除凭证",
            "确定清除本机 Windows 凭据管理器中保存的 IMA OpenAPI 凭证吗？\n\n清除后同步功能将暂停，需重新填写或导入凭证。",
        ) != QMessageBox.StandardButton.Yes:
            return
        self._controller.clear_api_credentials()
        if self._cred_cid_edit is not None:
            self._cred_cid_edit.clear()
        if self._cred_key_edit is not None:
            self._cred_key_edit.clear()
        self.refresh_credentials_card()
        self._set_cred_feedback("已清除本机保存的 IMA 凭证。", self._palette.text_muted)
        self._on_status_message("已清除 IMA OpenAPI 凭证。")

    def _save_credentials(self) -> None:
        cid = self._cred_cid_edit.text().strip() if self._cred_cid_edit is not None else ""
        key = self._cred_key_edit.text().strip() if self._cred_key_edit is not None else ""
        try:
            self._controller.save_api_credentials(cid, key)
        except Exception as exc:
            QMessageBox.critical(self, "保存失败", str(exc))
            return
        if self._cred_cid_edit is not None:
            self._cred_cid_edit.clear()
        if self._cred_key_edit is not None:
            self._cred_key_edit.clear()
        self.refresh_credentials_card()
        self._set_cred_feedback("凭证已加密写入 Windows 凭据管理器，正在验证连通性...", self._palette.accent_soft_fg)
        self._verify_credentials_async("凭证保存与验证")

    def _verify_credentials_async(self, prefix: str) -> None:
        w = FunctionWorker(self._controller.verify_credentials, self)
        self._workers.append(w)

        def _ok(kbs: object) -> None:
            msg = f"✓ {prefix}成功：IMA OpenAPI 鉴权通过，当前可访问 {len(kbs)} 个知识库。"  # type: ignore[arg-type]
            self.refresh_credentials_card()
            self._set_cred_feedback(msg, self._palette.accent_green)
            self._on_status_message(msg, color=self._palette.accent_green, reset_color_ms=4000)

        def _err(err: str) -> None:
            msg = f"✕ {prefix}未通过：{err}"
            self.refresh_credentials_card()
            self._set_cred_feedback(msg, self._palette.accent_red)
            self._on_status_message(msg, color=self._palette.accent_red)

        def _done() -> None:
            if w in self._workers:
                self._workers.remove(w)
            w.deleteLater()

        w.succeeded.connect(_ok)
        w.failed.connect(_err)
        w.finished.connect(_done)
        w.start()

    # ------------------------------------------------------------------
    # 子页 4：运行日志
    # ------------------------------------------------------------------
    def _build_logs_subtab(self) -> QWidget:
        self._logs_panel = LogListPanel(
            self._controller,
            self._palette,
            show_kb_selector=True,
            on_open_log_dir=lambda: self._on_open_path(default_log_file().parent),
            parent=self,
        )
        return self._logs_panel

    # ------------------------------------------------------------------
    # 子页 5：关于 IMA Sync
    # ------------------------------------------------------------------
    def _build_about_subtab(self) -> QWidget:
        p = self._palette
        sa, body, lay = make_scroll_area(self)

        lay.addWidget(SectionLabel("关于 IMA Sync", body, top_margin=0))
        c_about = QFrame(body)
        c_about.setProperty("role", "card")
        al = QVBoxLayout(c_about)
        al.setContentsMargins(18, 16, 18, 16)
        al.setSpacing(10)

        top = QHBoxLayout()
        top.setSpacing(8)
        icon_lbl = QLabel(c_about)
        icon_lbl.setPixmap(render_brand_pixmap(22))
        top.addWidget(icon_lbl)
        name = QLabel("IMA Sync", c_about)
        name.setProperty("role", "cardTitle")
        top.addWidget(name)
        top.addWidget(PillBadge(f"v{__version__}", bg=p.pill_muted_bg, border=p.pill_muted_border, fg=p.pill_muted_fg, radius=10, font_px=10, bold=False))
        top.addStretch(1)
        al.addLayout(top)

        desc = QLabel(
            "本地目录到腾讯 IMA 知识库的单向镜像同步工具：支持多知识库并行与单库多目录绑定，绝不反向修改本地文件。",
            c_about,
        )
        desc.setProperty("role", "secondary")
        desc.setWordWrap(True)
        al.addWidget(desc)
        lay.addWidget(c_about)

        lay.addWidget(SectionLabel("本机数据与文件位置", body))
        c_paths = QFrame(body)
        c_paths.setProperty("role", "card")
        pl = QVBoxLayout(c_paths)
        pl.setContentsMargins(18, 12, 18, 12)
        pl.setSpacing(10)

        def _copy_path(txt: str, btn: QPushButton) -> None:
            cb = QGuiApplication.clipboard()
            if cb is not None:
                cb.setText(txt)
                btn.setText("已复制")
                QTimer.singleShot(1500, lambda: btn.setText("复制路径"))

        db_path = default_db_file()
        log_path = default_log_file()

        for idx, (label, path_obj) in enumerate((("状态数据库（SQLite）", db_path), ("脱敏运行日志", log_path))):
            if idx > 0:
                pl.addWidget(DividerLine(c_paths))
            row = SettingListRow(label, str(path_obj), parent=c_paths)
            cp = QPushButton("复制路径", row)
            cp.setProperty("role", "rowBtn")
            cp.setFixedHeight(26)
            cp.setCursor(Qt.CursorShape.PointingHandCursor)
            cp.clicked.connect(lambda _c=False, t=str(path_obj), b=cp: _copy_path(t, b))
            row.right_layout.addWidget(cp)

            op = QPushButton("打开目录", row)
            op.setProperty("role", "rowBtn")
            op.setFixedHeight(26)
            op.setCursor(Qt.CursorShape.PointingHandCursor)
            op.clicked.connect(lambda _c=False, target=path_obj.parent: self._on_open_path(target))
            row.right_layout.addWidget(op)
            pl.addWidget(row)

        lay.addWidget(c_paths)
        lay.addStretch(1)
        return sa
