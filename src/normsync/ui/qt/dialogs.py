"""PySide6 (Qt 6) 模态弹窗：关闭确认弹窗、文件详情弹窗、知识库初始化与多目录配置向导。"""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from normsync.db.models import FileRecord, SyncLogEntry, SyncStatus
from normsync.sync.initializer import InitialSyncPlan
from normsync.ui.controller import AppController
from normsync.ui.qt.helpers import format_file_size, format_local_time, format_mtime_ns
from normsync.ui.qt.styles import apply_windows_titlebar_theme, build_stylesheet, get_app_qicon
from normsync.ui.qt.widgets import FunctionWorker, PillBadge, make_scroll_area
from normsync.ui.theme import ThemePalette, get_palette


class CloseConfirmDialog(QDialog):
    """关闭主窗口时的确认弹窗：询问最小化到系统托盘或直接退出（可选记住选择）。"""

    def __init__(
        self,
        parent: Optional[QWidget],
        palette: ThemePalette,
    ) -> None:
        super().__init__(parent)
        self._palette = palette
        self.choice: Optional[str] = None
        self.remember: bool = False

        self.setWindowTitle("关闭 IMA Sync")
        self.setWindowIcon(get_app_qicon())
        self.setModal(True)
        self.setFixedWidth(452)
        self.setStyleSheet(build_stylesheet(palette))

        root = QVBoxLayout(self)
        root.setContentsMargins(22, 20, 22, 18)
        root.setSpacing(0)

        title = QLabel("关闭窗口时，是否最小化到系统托盘？", self)
        title.setProperty("role", "cardTitle")
        root.addWidget(title)

        sub = QLabel("后台将继续同步，之后可在「设置」中随时修改。", self)
        sub.setProperty("role", "secondary")
        sub.setWordWrap(True)
        sub.setContentsMargins(0, 6, 0, 18)
        root.addWidget(sub)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)

        self._remember_cb = QCheckBox("下次不再提示", self)
        btn_row.addWidget(self._remember_cb)
        btn_row.addStretch(1)

        btn_exit = QPushButton("否，直接退出", self)
        btn_exit.setProperty("role", "dangerBtn")
        btn_exit.setFixedHeight(34)
        btn_exit.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_exit.clicked.connect(lambda: self._pick("exit"))
        btn_row.addWidget(btn_exit)

        btn_tray = QPushButton("是，最小化到托盘", self)
        btn_tray.setProperty("role", "ctaBtn")
        btn_tray.setFixedHeight(34)
        btn_tray.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_tray.clicked.connect(lambda: self._pick("tray"))
        btn_tray.setDefault(True)
        btn_row.addWidget(btn_tray)

        root.addLayout(btn_row)
        self.adjustSize()

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        apply_windows_titlebar_theme(self, dark=(self._palette.mode == "dark"))

    def _pick(self, action: str) -> None:
        self.choice = action
        self.remember = self._remember_cb.isChecked()
        self.accept()


class FileDetailDialog(QDialog):
    """同步文件详情弹窗：展示完整路径、状态原因、元数据、近期同步记录与文件操作。"""

    def __init__(
        self,
        parent: Optional[QWidget],
        record: FileRecord,
        *,
        kb_name: str,
        status_spec: Tuple[str, str, str, str],
        logs: Sequence[SyncLogEntry],
        palette: ThemePalette,
        on_open_file: Callable[[FileRecord], None],
        on_open_folder: Callable[[FileRecord], None],
        on_ignore: Callable[[str], None],
        on_unignore: Callable[[str], None],
        on_cancel_delete: Callable[[str], None],
        on_execute_delete: Optional[Callable[[str], None]] = None,
        on_auto_resolve: Optional[Callable[[str], None]] = None,
        allow_state_actions: bool = True,
        show_logs_section: bool = True,
    ) -> None:
        super().__init__(parent)
        self._palette = palette
        self._record = record
        p = palette

        self.setWindowTitle("文件详情")
        self.setWindowIcon(get_app_qicon())
        self.setModal(True)
        self.setFixedWidth(600)
        self.setStyleSheet(build_stylesheet(p))

        root = QVBoxLayout(self)
        root.setContentsMargins(22, 20, 22, 18)
        root.setSpacing(12)

        # 顶部：文件名 + 状态与知识库胶囊
        file_name = record.file_name or Path(record.local_abs_path).name or record.rel_path
        title_lbl = QLabel(file_name, self)
        title_lbl.setWordWrap(True)
        title_lbl.setStyleSheet(f"font-size: 15px; font-weight: 700; color: {p.text_primary};")
        root.addWidget(title_lbl)

        badge_row = QHBoxLayout()
        badge_row.setContentsMargins(0, 0, 0, 0)
        badge_row.setSpacing(8)
        st_text, st_bg, st_bd, st_fg = status_spec
        badge_row.addWidget(PillBadge(st_text, bg=st_bg, border=st_bd, fg=st_fg, radius=10, font_px=10))
        if kb_name:
            badge_row.addWidget(
                PillBadge(
                    f"知识库：{kb_name}",
                    bg=p.input_bg,
                    border=p.input_border,
                    fg=p.text_secondary,
                    radius=10,
                    font_px=10,
                    bold=False,
                )
            )
        badge_row.addStretch(1)
        root.addLayout(badge_row)

        # 原因/待处理横幅
        reason_text = (record.pending_action or "").strip()
        if reason_text and record.sync_status != SyncStatus.SYNCED:
            is_err = record.sync_status == SyncStatus.FAILED
            banner = QFrame(self)
            banner.setStyleSheet(
                f"QFrame {{ background-color: {p.pill_red_bg if is_err else p.pill_amber_bg}; "
                f"border: 1px solid {p.pill_red_border if is_err else p.pill_amber_border}; "
                f"border-radius: 10px; }}"
            )
            b_lay = QVBoxLayout(banner)
            b_lay.setContentsMargins(12, 9, 12, 9)
            b_lbl = QLabel(reason_text, banner)
            b_lbl.setWordWrap(True)
            b_lbl.setStyleSheet(
                f"font-size: 11px; color: {p.pill_red_fg if is_err else p.pill_amber_fg};"
            )
            b_lay.addWidget(b_lbl)
            root.addWidget(banner)

        # 元数据信息卡片
        meta_card = QFrame(self)
        meta_card.setProperty("role", "card")
        meta_grid = QGridLayout(meta_card)
        meta_grid.setContentsMargins(16, 14, 16, 14)
        meta_grid.setHorizontalSpacing(14)
        meta_grid.setVerticalSpacing(10)
        meta_grid.setColumnStretch(1, 1)

        local_path = Path(record.local_abs_path) if record.local_abs_path else None
        local_exists = bool(local_path and local_path.is_file())
        size_text = f"{format_file_size(record.file_size)}  ·  {'本地文件存在' if local_exists else '本地文件已缺失/已移动'}"

        def _add_meta_row(row_idx: int, label_txt: str, value_txt: str, *, mono: bool = False, copyable: bool = False) -> None:
            k_lbl = QLabel(label_txt, meta_card)
            k_lbl.setProperty("role", "caption")
            k_lbl.setMinimumWidth(68)
            meta_grid.addWidget(k_lbl, row_idx, 0, Qt.AlignmentFlag.AlignTop)

            v_lbl = QLabel(value_txt or "-", meta_card)
            v_lbl.setWordWrap(True)
            v_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            v_lbl.setProperty("role", "monoPrimary" if mono else "body")
            meta_grid.addWidget(v_lbl, row_idx, 1, Qt.AlignmentFlag.AlignTop)

            if copyable and value_txt and value_txt != "-":
                c_btn = QPushButton("复制", meta_card)
                c_btn.setProperty("role", "rowBtn")
                c_btn.setFixedHeight(24)
                c_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                c_btn.clicked.connect(lambda _c=False, txt=value_txt, b=c_btn: self._copy_with_feedback(txt, b))
                meta_grid.addWidget(c_btn, row_idx, 2, Qt.AlignmentFlag.AlignTop)

        _add_meta_row(0, "本地路径", record.local_abs_path or "-", mono=True, copyable=True)
        _add_meta_row(1, "文件大小", size_text)
        _add_meta_row(2, "本地修改", format_mtime_ns(record.mtime_ns))
        _add_meta_row(3, "最近同步", format_local_time(record.last_sync_at))
        if record.ima_media_id:
            _add_meta_row(4, "IMA ID", record.ima_media_id, mono=True, copyable=True)
        root.addWidget(meta_card)

        # 最近同步记录卡片
        if show_logs_section:
            logs_card = QFrame(self)
            logs_card.setProperty("role", "card")
            lc_lay = QVBoxLayout(logs_card)
            lc_lay.setContentsMargins(16, 12, 16, 12)
            lc_lay.setSpacing(6)

            lc_title = QLabel("最近同步记录", logs_card)
            lc_title.setProperty("role", "bodyBold")
            lc_lay.addWidget(lc_title)

            sa, _body, list_lay = make_scroll_area(logs_card)
            sa.setMaximumHeight(160)
            if not logs:
                empty_lbl = QLabel("暂无针对此文件的同步历史记录。", logs_card)
                empty_lbl.setProperty("role", "caption")
                list_lay.addWidget(empty_lbl)
            else:
                for lg in list(logs)[:15]:
                    ts = format_local_time(lg.created_at, short=True)
                    detail = (lg.detail or "").strip()
                    line = f"{ts}  [{lg.action} / {lg.result}]"
                    if detail:
                        line += f"  {detail}"
                    lbl = QLabel(line, logs_card)
                    lbl.setWordWrap(True)
                    lbl.setProperty("role", "captionSecondary")
                    lbl.setContentsMargins(0, 2, 0, 4)
                    list_lay.addWidget(lbl)
            list_lay.addStretch(1)
            lc_lay.addWidget(sa)
            root.addWidget(logs_card)

        # 底部操作栏
        footer = QHBoxLayout()
        footer.setContentsMargins(0, 4, 0, 0)
        footer.setSpacing(8)

        def _run_and_close(fn: Callable[[], None]) -> None:
            self.accept()
            fn()

        if allow_state_actions:
            if record.sync_status in (SyncStatus.MANUAL_REQUIRED, SyncStatus.FAILED) and on_auto_resolve is not None:
                is_conflict = "同名" in (record.pending_action or "")
                res_lbl = "以本地覆盖云端" if is_conflict else "立即自动同步"
                btn_res = QPushButton(res_lbl, self)
                btn_res.setProperty("role", "ctaBtn")
                btn_res.setFixedHeight(32)
                btn_res.setCursor(Qt.CursorShape.PointingHandCursor)
                btn_res.clicked.connect(lambda: _run_and_close(lambda: on_auto_resolve(record.file_uid)))
                footer.addWidget(btn_res)

            if record.sync_status == SyncStatus.DELETE_CANDIDATE:
                if on_execute_delete is not None:
                    btn_del = QPushButton("删除云端", self)
                    btn_del.setProperty("role", "dangerBtn")
                    btn_del.setFixedHeight(32)
                    btn_del.setCursor(Qt.CursorShape.PointingHandCursor)
                    btn_del.clicked.connect(lambda: _run_and_close(lambda: on_execute_delete(record.file_uid)))
                    footer.addWidget(btn_del)
                btn_keep = QPushButton("保留云端", self)
                btn_keep.setProperty("role", "outlineBtn")
                btn_keep.setFixedHeight(32)
                btn_keep.setCursor(Qt.CursorShape.PointingHandCursor)
                btn_keep.clicked.connect(lambda: _run_and_close(lambda: on_cancel_delete(record.file_uid)))
                footer.addWidget(btn_keep)

            if record.sync_status == SyncStatus.IGNORED:
                btn_unign = QPushButton("恢复同步", self)
                btn_unign.setProperty("role", "outlineBtn")
                btn_unign.setFixedHeight(32)
                btn_unign.setCursor(Qt.CursorShape.PointingHandCursor)
                btn_unign.clicked.connect(lambda: _run_and_close(lambda: on_unignore(record.file_uid)))
                footer.addWidget(btn_unign)
            else:
                btn_ign = QPushButton("忽略此文件", self)
                btn_ign.setProperty("role", "outlineBtn")
                btn_ign.setFixedHeight(32)
                btn_ign.setCursor(Qt.CursorShape.PointingHandCursor)
                btn_ign.clicked.connect(lambda: _run_and_close(lambda: on_ignore(record.file_uid)))
                footer.addWidget(btn_ign)

        footer.addStretch(1)

        btn_dir = QPushButton("打开所在目录", self)
        btn_dir.setProperty("role", "outlineBtn")
        btn_dir.setFixedHeight(32)
        btn_dir.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_dir.clicked.connect(lambda: on_open_folder(record))
        footer.addWidget(btn_dir)

        if local_exists:
            btn_open = QPushButton("打开文件", self)
            btn_open.setProperty("role", "ctaBtn")
            btn_open.setFixedHeight(32)
            btn_open.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_open.clicked.connect(lambda: on_open_file(record))
            footer.addWidget(btn_open)

        root.addLayout(footer)
        self.adjustSize()

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        apply_windows_titlebar_theme(self, dark=(self._palette.mode == "dark"))

    def _copy_with_feedback(self, text: str, btn: QPushButton) -> None:
        cb = QGuiApplication.clipboard()
        if cb is not None:
            cb.setText(text)
            btn.setText("已复制")
            QTimer.singleShot(1500, lambda: btn.setText("复制"))


class InitWizardDialog(QDialog):
    """知识库同步初始化向导：选择目标知识库 + 添加多个本地目录 -> 差异预览 -> 确认建库。"""

    def __init__(
        self,
        parent: Optional[QWidget],
        controller: AppController,
        on_completed: Callable[[], None],
        *,
        preset_kb_id: str = "",
        preset_dirs: Optional[Sequence[str]] = None,
    ) -> None:
        super().__init__(parent)
        self._controller = controller
        self._on_completed = on_completed
        self._preset_kb_id = preset_kb_id
        self._palette = get_palette(
            controller.config.theme_mode,
            accent=controller.config.accent_color,
            pure_black=controller.config.pure_black,
        )
        self._kbs: List[Dict[str, str]] = []
        self._plan: Optional[InitialSyncPlan] = None
        self._selected_dirs: List[str] = [str(d).strip() for d in (preset_dirs or []) if str(d).strip()]
        self._workers: List[FunctionWorker] = []

        p = self._palette
        self.setWindowTitle("IMA Sync — 知识库初始化与多目录配置向导")
        self.setWindowIcon(get_app_qicon())
        self.setModal(True)
        self.resize(840, 680)
        self.setMinimumSize(740, 580)
        self.setStyleSheet(build_stylesheet(p))

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 18)
        root.setSpacing(12)

        # 步骤 1 卡片
        step1 = QFrame(self)
        step1.setProperty("role", "card")
        s1 = QVBoxLayout(step1)
        s1.setContentsMargins(16, 14, 16, 14)
        s1.setSpacing(10)

        s1_title = QLabel("步骤 1：选择目标 IMA 知识库，并添加一个或多个本地同步目录", step1)
        s1_title.setProperty("role", "cardTitle")
        s1.addWidget(s1_title)

        kb_row = QHBoxLayout()
        kb_row.setSpacing(8)
        kb_lbl = QLabel("目标知识库", step1)
        kb_lbl.setProperty("role", "secondary")
        kb_lbl.setFixedWidth(74)
        kb_row.addWidget(kb_lbl)

        self._kb_combo = QComboBox(step1)
        self._kb_combo.setFixedHeight(34)
        self._kb_combo.addItem("正在加载...")
        self._kb_combo.currentIndexChanged.connect(self._on_kb_selected)
        kb_row.addWidget(self._kb_combo, 1)

        btn_ref = QPushButton("刷新列表", step1)
        btn_ref.setProperty("role", "outlineBtn")
        btn_ref.setFixedHeight(34)
        btn_ref.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_ref.clicked.connect(self._load_kbs_async)
        kb_row.addWidget(btn_ref)
        s1.addLayout(kb_row)

        dir_hdr = QHBoxLayout()
        dir_hdr.setSpacing(8)
        dir_lbl = QLabel("已绑定的本地目录（可添加多个目录同步到同一个知识库）：", step1)
        dir_lbl.setProperty("role", "secondary")
        dir_hdr.addWidget(dir_lbl, 1)

        btn_rm = QPushButton("移除选中", step1)
        btn_rm.setProperty("role", "outlineBtn")
        btn_rm.setFixedHeight(30)
        btn_rm.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_rm.clicked.connect(self._remove_selected_dir)
        dir_hdr.addWidget(btn_rm)

        btn_add = QPushButton("+ 添加本地目录", step1)
        btn_add.setProperty("role", "outlineBtn")
        btn_add.setFixedHeight(30)
        btn_add.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_add.clicked.connect(self._add_dir)
        dir_hdr.addWidget(btn_add)
        s1.addLayout(dir_hdr)

        self._dir_list = QListWidget(step1)
        self._dir_list.setFixedHeight(104)
        s1.addWidget(self._dir_list)
        self._refresh_dir_list()

        scan_row = QHBoxLayout()
        scan_row.addStretch(1)
        self._scan_btn = QPushButton("扫描所选本地目录并生成初始化计划", step1)
        self._scan_btn.setProperty("role", "ctaBtn")
        self._scan_btn.setFixedHeight(34)
        self._scan_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._scan_btn.clicked.connect(self._build_plan_async)
        scan_row.addWidget(self._scan_btn)
        s1.addLayout(scan_row)

        root.addWidget(step1)

        # 步骤 2 卡片
        step2 = QFrame(self)
        step2.setProperty("role", "card")
        s2 = QVBoxLayout(step2)
        s2.setContentsMargins(16, 14, 16, 14)
        s2.setSpacing(8)

        s2_title = QLabel("步骤 2：双方差异预览（初始化期间严禁自动删除 IMA 现有文件）", step2)
        s2_title.setProperty("role", "cardTitle")
        s2.addWidget(s2_title)

        self._summary_lbl = QLabel(
            "请选择目标知识库并添加至少一个本地目录，然后点击「扫描所选本地目录并生成初始化计划」。",
            step2,
        )
        self._summary_lbl.setWordWrap(True)
        self._summary_lbl.setStyleSheet(f"font-size: 12px; color: {p.accent_green};")
        s2.addWidget(self._summary_lbl)

        self._preview_edit = QPlainTextEdit(step2)
        self._preview_edit.setReadOnly(True)
        s2.addWidget(self._preview_edit, 1)

        self._trust_cb = QCheckBox(
            "将同目录同名且唯一匹配的现有文件直接关联为「已同步」（取消则标记待人工核对）",
            step2,
        )
        self._trust_cb.setChecked(True)
        s2.addWidget(self._trust_cb)

        root.addWidget(step2, 1)

        # 底部操作按钮
        bottom = QHBoxLayout()
        bottom.setSpacing(10)
        bottom.addStretch(1)

        self._apply_btn = QPushButton("确认并建立初始对应关系", self)
        self._apply_btn.setProperty("role", "ctaBtn")
        self._apply_btn.setFixedHeight(36)
        self._apply_btn.setEnabled(False)
        self._apply_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._apply_btn.clicked.connect(self._apply_plan)
        bottom.addWidget(self._apply_btn)

        btn_cancel = QPushButton("取消", self)
        btn_cancel.setProperty("role", "outlineBtn")
        btn_cancel.setFixedHeight(36)
        btn_cancel.setFixedWidth(92)
        btn_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_cancel.clicked.connect(self.reject)
        bottom.addWidget(btn_cancel)

        root.addLayout(bottom)

        self._load_kbs_async()

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        apply_windows_titlebar_theme(self, dark=(self._palette.mode == "dark"))

    def _run_worker(self, fn: Callable[[], object], on_ok: Callable[[object], None], on_err: Callable[[str], None]) -> None:
        w = FunctionWorker(fn, self)
        self._workers.append(w)

        def _cleanup() -> None:
            if w in self._workers:
                self._workers.remove(w)
            w.deleteLater()

        w.succeeded.connect(on_ok)
        w.failed.connect(on_err)
        w.finished.connect(_cleanup)
        w.start()

    def _refresh_dir_list(self) -> None:
        self._dir_list.clear()
        for d in self._selected_dirs:
            self._dir_list.addItem(d)

    def _add_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "添加本地同步目录")
        if not chosen:
            return
        norm = str(Path(chosen).resolve())
        if all(d.lower() != norm.lower() for d in self._selected_dirs):
            self._selected_dirs.append(norm)
            self._refresh_dir_list()

    def _remove_selected_dir(self) -> None:
        row = self._dir_list.currentRow()
        if 0 <= row < len(self._selected_dirs):
            self._selected_dirs.pop(row)
            self._refresh_dir_list()

    def _selected_kb(self) -> Optional[Dict[str, str]]:
        idx = self._kb_combo.currentIndex()
        if 0 <= idx < len(self._kbs):
            return self._kbs[idx]
        return None

    def _on_kb_selected(self, _index: int) -> None:
        kb = self._selected_kb()
        if kb is None:
            return
        existing = self._controller.config.get_task(kb["id"])
        if existing and existing.local_dirs and not self._selected_dirs:
            self._selected_dirs = list(existing.local_dirs)
            self._refresh_dir_list()

    def _load_kbs_async(self) -> None:
        self._summary_lbl.setText("正在从 IMA OpenAPI 拉取知识库列表...")
        self._run_worker(
            self._controller.fetch_knowledge_bases,
            lambda data: self._on_kbs_loaded(list(data)),  # type: ignore[arg-type]
            lambda err: self._summary_lbl.setText(f"拉取知识库失败：{err}"),
        )

    def _on_kbs_loaded(self, kbs: List[Dict[str, str]]) -> None:
        self._kbs = kbs
        self._kb_combo.blockSignals(True)
        self._kb_combo.clear()
        if kbs:
            for kb in kbs:
                self._kb_combo.addItem(f"{kb['name']}  ({kb['id']})")
            if self._preset_kb_id:
                default_idx = next((i for i, kb in enumerate(kbs) if kb["id"] == self._preset_kb_id), 0)
            else:
                default_idx = next((i for i, kb in enumerate(kbs) if kb["name"] == "NormSync_Test"), 0)
            self._kb_combo.setCurrentIndex(default_idx)
        else:
            self._kb_combo.addItem("无可用知识库")
        self._kb_combo.blockSignals(False)
        self._on_kb_selected(self._kb_combo.currentIndex())
        self._summary_lbl.setText(f"已加载 {len(kbs)} 个可用知识库，请添加本地目录后点击扫描。")

    def _build_plan_async(self) -> None:
        kb = self._selected_kb()
        if kb is None:
            QMessageBox.warning(self, "提示", "请先选择目标 IMA 知识库。")
            return
        valid_dirs = [Path(d) for d in self._selected_dirs if Path(d).is_dir()]
        if not valid_dirs:
            QMessageBox.warning(self, "提示", "请先添加至少一个有效的本地目录。")
            return

        self._summary_lbl.setText(f"正在扫描 {len(valid_dirs)} 个本地目录并读取 IMA 知识库清单，请稍候...")
        self._apply_btn.setEnabled(False)
        self._scan_btn.setEnabled(False)

        def _done(plan_obj: object) -> None:
            self._scan_btn.setEnabled(True)
            self._on_plan_ready(plan_obj)  # type: ignore[arg-type]

        def _fail(err: str) -> None:
            self._scan_btn.setEnabled(True)
            self._summary_lbl.setText(f"扫描失败：{err}")

        self._run_worker(
            lambda: self._controller.build_initial_plan(
                local_dirs=valid_dirs,
                ima_kb_id=kb["id"],
                ima_kb_name=kb["name"],
            ),
            _done,
            _fail,
        )

    def _on_plan_ready(self, plan: InitialSyncPlan) -> None:
        self._plan = plan
        self._summary_lbl.setText(
            f"{len(plan.local_dirs)} 个本地目录共 {len(plan.local_files)} 个文件 | "
            f"IMA 现有 {len(plan.remote_files)} 个 | 已匹配 {len(plan.matched_pairs)} | "
            f"待上传 {len(plan.to_upload)} | 冲突 {len(plan.name_conflicts)} | IMA 独有（保留）{len(plan.remote_only)}"
        )

        lines: List[str] = [
            f"【目标知识库】{plan.ima_kb_name} ({plan.ima_kb_id})",
            "【绑定的本地目录】",
            *[f"  • {d}" for d in plan.local_dirs],
            f"\n【待上传新增文件 ({len(plan.to_upload)})】",
            *[f"  + {f.rel_path}" for f in plan.to_upload[:50]],
        ]
        if len(plan.to_upload) > 50:
            lines.append(f"  ... 其余 {len(plan.to_upload) - 50} 个文件")

        lines.append(f"\n【双方同名已匹配 ({len(plan.matched_pairs)})】")
        for lf, _rf in plan.matched_pairs[:30]:
            lines.append(f"  = {lf.rel_path}")

        lines.append(f"\n【同名冲突，需人工处理 ({len(plan.name_conflicts)})】")
        for lf, cands in plan.name_conflicts:
            lines.append(f"  ! {lf.rel_path}（IMA 中存在 {len(cands)} 个同名条目）")

        lines.append(f"\n【仅 IMA 中存在（本次绝不删除）({len(plan.remote_only)})】")
        for rf in plan.remote_only[:30]:
            lines.append(f"  ? {rf.get('remote_rel_dir', '')}/{rf.get('normalized_title', '')}".lstrip("/"))

        if plan.skipped_archives:
            lines.append(
                f"\n【提示：检测到 {len(plan.skipped_archives)} 个压缩文件已自动跳过（如需同步内部文档请先解压）】"
            )
            for arch in plan.skipped_archives[:10]:
                lines.append(f"  • {arch}")
            if len(plan.skipped_archives) > 10:
                lines.append(f"  ... 其余 {len(plan.skipped_archives) - 10} 个压缩文件")

        self._preview_edit.setPlainText("\n".join(lines))
        self._apply_btn.setEnabled(True)

    def _apply_plan(self) -> None:
        if self._plan is None:
            return
        res = self._controller.apply_initial_plan(
            self._plan,
            trust_matched_as_synced=self._trust_cb.isChecked(),
        )
        QMessageBox.information(
            self,
            "初始化完成",
            f"已为「{self._plan.ima_kb_name}」建立 {len(self._plan.local_dirs)} 个本地目录的同步关系：\n"
            f"- 已关联现有文件：{res['linked']}\n"
            f"- 加入待上传队列：{res['to_upload']}\n"
            f"- 标记冲突待处理：{res['conflicts']}\n"
            f"- IMA 独有文件保留：{res['remote_only_preserved']}（零删除）",
        )
        self._on_completed()
        self.accept()
