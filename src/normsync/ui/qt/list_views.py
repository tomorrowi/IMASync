"""PySide6 可复用业务视图组件：知识库卡片、文件列表面板（含筛选/多选/右键菜单/分页）、结构化日志面板。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from PySide6.QtCore import QPoint, Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from normsync.db.models import FileRecord, SyncStatus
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
from normsync.ui.qt.helpers import (
    FILE_FILTER_TABS,
    FILES_PAGE_SIZE,
    LOG_LEVEL_ALL,
    LOG_LEVEL_ERROR,
    LOG_LEVEL_INFO,
    LOG_LEVEL_TABS,
    LOG_LEVEL_WARN,
    OPTIONAL_FILE_FILTERS,
    SETTINGS_LOGS_PAGE_SIZE,
    classify_log_level,
    file_status_pill_spec,
    format_dirs_summary,
    format_file_size,
    format_local_time,
    log_level_pill_spec,
    status_badge_spec,
    truncate_display_text,
)
from normsync.ui.qt.styles import render_vector_icon
from normsync.ui.qt.widgets import (
    ClickableCard,
    DividerLine,
    PillBadge,
    ToggleSwitch,
    clear_layout,
    make_scroll_area,
    repolish,
)
from normsync.ui.theme import ThemePalette


def build_kb_card(
    controller: AppController,
    task: Any,
    palette: ThemePalette,
    *,
    overview_mode: bool,
    on_open_detail: Callable[[str], None],
    on_jump_files: Callable[[str, str], None],
    on_toggle_enabled: Callable[[str, bool], None],
    parent: Optional[QWidget] = None,
) -> ClickableCard:
    """构建单张知识库卡片（概览页与知识库管理页共用）。"""
    p = palette
    state, reason = controller.get_kb_runtime_state(task.ima_kb_id)
    last_sync = format_local_time(controller.repo.get_kb_last_sync(task.ima_kb_id), short=True)
    dirs = task.normalized_dirs()
    badge_txt, badge_bg, badge_bd, badge_fg = status_badge_spec(p, state)

    card = ClickableCard("clickableCard", parent)
    card.clicked.connect(lambda kid=task.ima_kb_id: on_open_detail(kid))

    lay = QVBoxLayout(card)
    lay.setContentsMargins(18, 14, 18, 14)
    lay.setSpacing(6)

    # 第 1 行：名称 + 状态徽章/时间 + 右侧徽章或滑动开关
    r1 = QHBoxLayout()
    r1.setContentsMargins(0, 0, 0, 0)
    r1.setSpacing(8)

    name_lbl = QLabel(task.ima_kb_name, card)
    name_lbl.setProperty("role", "cardTitle")
    if not task.enabled:
        name_lbl.setStyleSheet(f"font-size: 14px; font-weight: 700; color: {p.text_secondary};")
    r1.addWidget(name_lbl)

    if overview_mode:
        t_lbl = QLabel(f"·  {last_sync}", card)
        t_lbl.setProperty("role", "caption")
        r1.addWidget(t_lbl)
        r1.addStretch(1)
        r1.addWidget(PillBadge(badge_txt, bg=badge_bg, border=badge_bd, fg=badge_fg, radius=11, font_px=11, pad_x=10))
    else:
        r1.addWidget(PillBadge(badge_txt, bg=badge_bg, border=badge_bd, fg=badge_fg, radius=10, font_px=10, pad_x=8))
        t_lbl = QLabel(f"·  {last_sync}", card)
        t_lbl.setProperty("role", "caption")
        r1.addWidget(t_lbl)
        r1.addStretch(1)
        sw = ToggleSwitch(p, checked=bool(task.enabled), parent=card)
        sw.toggled.connect(lambda checked, kid=task.ima_kb_id: on_toggle_enabled(kid, bool(checked)))
        r1.addWidget(sw)

    lay.addLayout(r1)

    # 第 2 行：本地目录摘要
    dirs_lbl = QLabel(format_dirs_summary(dirs), card)
    dirs_lbl.setProperty("role", "mono")
    dirs_lbl.setWordWrap(True)
    lay.addWidget(dirs_lbl)

    # 第 3 行：可点击统计胶囊
    counts = controller.get_file_filter_counts(task.ima_kb_id, allow_sync_scan=False)
    chips_row = QHBoxLayout()
    chips_row.setContentsMargins(0, 2, 0, 0)
    chips_row.setSpacing(6)
    chip_specs: List[Tuple[str, str, int, str, bool]] = [
        (FILE_FILTER_SYNCED, "已同步", counts.get(FILE_FILTER_SYNCED, 0), "muted", True),
        (FILE_FILTER_PENDING, "待同步", counts.get(FILE_FILTER_PENDING, 0), "green", False),
        (FILE_FILTER_MANUAL_DEL, "需手动", counts.get(FILE_FILTER_MANUAL_DEL, 0), "amber", False),
        (FILE_FILTER_FAILED, "失败", counts.get(FILE_FILTER_FAILED, 0), "red", False),
        (FILE_FILTER_IGNORED, "已忽略", counts.get(FILE_FILTER_IGNORED, 0), "muted", False),
        (FILE_FILTER_UNSUPPORTED, "不支持", counts.get(FILE_FILTER_UNSUPPORTED, 0), "muted", False),
        (FILE_FILTER_REMOTE_ONLY, "仅云端", counts.get(FILE_FILTER_REMOTE_ONLY, 0), "muted", False),
    ]
    for fkey, lbl, cnt, tone, always in chip_specs:
        if not always and cnt <= 0:
            continue
        chip = QPushButton(f"{lbl} {cnt}", card)
        chip.setProperty("role", "statChip")
        if tone != "muted":
            chip.setProperty("tone", tone)
        chip.setFixedHeight(24)
        chip.setCursor(Qt.CursorShape.PointingHandCursor)
        chip.clicked.connect(lambda _c=False, kid=task.ima_kb_id, fk=fkey: on_jump_files(kid, fk))
        chips_row.addWidget(chip)
    chips_row.addStretch(1)
    lay.addLayout(chips_row)

    if reason and reason != "用户手动暂停":
        err_lbl = QLabel(f"⚠ {reason}", card)
        err_lbl.setWordWrap(True)
        err_lbl.setStyleSheet(f"font-size: 11px; color: {p.accent_red};")
        lay.addWidget(err_lbl)

    return card


class FileListPanel(QFrame):
    """可复用文件同步明细面板（同步页与知识库详情→文件页共用）。"""

    def __init__(
        self,
        controller: AppController,
        palette: ThemePalette,
        *,
        on_open_detail: Callable[[FileRecord], None],
        on_open_unsupported_detail: Callable[[Dict[str, Any]], None],
        on_open_file: Callable[[FileRecord], None],
        on_open_folder: Callable[[FileRecord], None],
        on_open_local_path_folder: Callable[[str], None],
        on_auto_resolve: Callable[[Sequence[str]], None],
        on_execute_delete: Callable[[Sequence[str]], None],
        on_cancel_delete: Callable[[Sequence[str]], None],
        on_ignore: Callable[[Sequence[str]], None],
        on_unignore: Callable[[Sequence[str]], None],
        on_delete_remote_only: Callable[[Sequence[Dict[str, Any]]], None],
        on_warmup_skipped: Callable[[Optional[Sequence[str]]], None],
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setProperty("role", "card")
        self._controller = controller
        self._palette = palette
        self._on_open_detail = on_open_detail
        self._on_open_unsupported_detail = on_open_unsupported_detail
        self._on_open_file = on_open_file
        self._on_open_folder = on_open_folder
        self._on_open_local_path_folder = on_open_local_path_folder
        self._on_auto_resolve = on_auto_resolve
        self._on_execute_delete = on_execute_delete
        self._on_cancel_delete = on_cancel_delete
        self._on_ignore = on_ignore
        self._on_unignore = on_unignore
        self._on_delete_remote_only = on_delete_remote_only
        self._on_warmup_skipped = on_warmup_skipped

        self._scope_kb_id: str = ALL_KBS_SCOPE
        self._status_filter: str = FILE_FILTER_ALL
        self._visible_limit: int = FILES_PAGE_SIZE
        self._selected_uids: set[str] = set()
        self._visible_uids: List[str] = []
        self._row_widgets: Dict[str, ClickableCard] = {}
        self._list_fp: Any = None

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 10, 14)
        root.setSpacing(8)

        # 状态筛选胶囊条
        pills_row = QHBoxLayout()
        pills_row.setContentsMargins(0, 0, 6, 2)
        pills_row.setSpacing(6)
        self._filter_btns: Dict[str, QPushButton] = {}
        for fkey, label in FILE_FILTER_TABS:
            btn = QPushButton(f"{label} 0", self)
            btn.setProperty("role", "filterPill")
            btn.setFixedHeight(28)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _c=False, fk=fkey: self.set_filter(fk))
            pills_row.addWidget(btn)
            self._filter_btns[fkey] = btn
        pills_row.addStretch(1)
        root.addLayout(pills_row)

        root.addWidget(DividerLine(self))

        # 滚动文件列表区
        self._scroll, self._list_body, self._list_lay = make_scroll_area(self)
        root.addWidget(self._scroll, 1)

        # 底部轻量多选批处理栏
        self._bulk_bar = QFrame(self)
        self._bulk_bar.setProperty("role", "bulkBar")
        self._bulk_lay = QHBoxLayout(self._bulk_bar)
        self._bulk_lay.setContentsMargins(12, 8, 12, 8)
        self._bulk_lay.setSpacing(6)
        self._bulk_bar.hide()
        root.addWidget(self._bulk_bar)

    def set_palette(self, palette: ThemePalette) -> None:
        self._palette = palette
        self.refresh(force=True)

    def set_scope(self, kb_id: str, *, status_filter: Optional[str] = None, force: bool = False) -> None:
        changed = kb_id != self._scope_kb_id
        self._scope_kb_id = kb_id
        if status_filter is not None and status_filter != self._status_filter:
            self._status_filter = status_filter
            changed = True
        if changed:
            self._visible_limit = FILES_PAGE_SIZE
            self._selected_uids.clear()
        self.refresh(force=force or changed)

    def set_filter(self, status_filter: str) -> None:
        if self._status_filter == status_filter:
            return
        self._status_filter = status_filter
        self._visible_limit = FILES_PAGE_SIZE
        self._selected_uids.clear()
        self.refresh(force=True)

    def clear_selection_uids(self, uids: Sequence[str]) -> None:
        self._selected_uids.difference_update(uids)

    def _sync_filter_pills(self, counts: Dict[str, int]) -> None:
        for fkey, label in FILE_FILTER_TABS:
            btn = self._filter_btns[fkey]
            cnt = counts.get(fkey, 0)
            is_active = fkey == self._status_filter
            visible = (fkey not in OPTIONAL_FILE_FILTERS) or cnt > 0 or is_active
            btn.setVisible(visible)
            if not visible:
                continue
            btn.setText(f"{label} {cnt}")
            if is_active:
                tone = "active"
            elif fkey == FILE_FILTER_FAILED and cnt > 0:
                tone = "red"
            elif fkey == FILE_FILTER_MANUAL_DEL and cnt > 0:
                tone = "amber"
            elif fkey == FILE_FILTER_PENDING and cnt > 0:
                tone = "green"
            else:
                tone = "normal"
            if btn.property("tone") != tone:
                btn.setProperty("tone", tone)
                repolish(btn)

    def refresh(self, *, force: bool = False) -> None:
        p = self._palette
        counts = self._controller.get_file_filter_counts(self._scope_kb_id, allow_sync_scan=False)
        self._on_warmup_skipped(None if self._scope_kb_id == ALL_KBS_SCOPE else [self._scope_kb_id])
        self._sync_filter_pills(counts)

        show_kb_tag = self._scope_kb_id == ALL_KBS_SCOPE

        if self._status_filter == FILE_FILTER_UNSUPPORTED:
            items = self._controller.list_unsupported_items(self._scope_kb_id, allow_sync_scan=False)
            total_cnt = len(items)
            visible_items = items[: self._visible_limit]
            fp = (
                "unsupported",
                p.mode,
                p.accent_key,
                p.pure_black,
                self._scope_kb_id,
                self._visible_limit,
                total_cnt,
                tuple((it["abs_path"], it["rel_path"], it["kind"], it["file_size"], it["_kb_name"]) for it in visible_items),
            )
            if not force and fp == self._list_fp:
                return
            self._list_fp = fp
            self._selected_uids.clear()
            self._visible_uids = []
            self._row_widgets = {}
            clear_layout(self._list_lay)
            if not visible_items:
                self._add_empty_label("当前筛选条件下暂无不支持格式或压缩包文件。")
            else:
                for idx, it in enumerate(visible_items):
                    self._add_unsupported_row(it, show_kb_tag=show_kb_tag, show_divider=(idx < len(visible_items) - 1))
                self._add_pagination_if_needed(len(visible_items), total_cnt)
            self._list_lay.addStretch(1)
            self._update_bulk_bar()
            return

        if self._status_filter == FILE_FILTER_REMOTE_ONLY:
            items = self._controller.list_remote_only_items(self._scope_kb_id)
            total_cnt = len(items)
            visible_items = items[: self._visible_limit]
            fp = (
                "remote_only",
                p.mode,
                p.accent_key,
                p.pure_black,
                self._scope_kb_id,
                self._visible_limit,
                total_cnt,
                tuple((it.get("media_id"), it.get("normalized_title"), it.get("remote_rel_dir"), it.get("_kb_name")) for it in visible_items),
            )
            if not force and fp == self._list_fp:
                return
            self._list_fp = fp
            self._selected_uids.clear()
            self._visible_uids = []
            self._row_widgets = {}
            clear_layout(self._list_lay)
            if not visible_items:
                self._add_empty_label("当前筛选条件下暂无仅云端文件。")
            else:
                for idx, it in enumerate(visible_items):
                    self._add_remote_only_row(it, show_kb_tag=show_kb_tag, show_divider=(idx < len(visible_items) - 1))
                self._add_pagination_if_needed(len(visible_items), total_cnt)
            self._list_lay.addStretch(1)
            self._update_bulk_bar()
            return

        records = self._controller.list_files_by_filter(self._status_filter, self._scope_kb_id)
        total_cnt = len(records)
        visible_recs = records[: self._visible_limit]
        fp = (
            "tracked",
            p.mode,
            p.accent_key,
            p.pure_black,
            self._scope_kb_id,
            self._status_filter,
            self._visible_limit,
            total_cnt,
            tuple(
                (r.file_uid, r.sync_status.value, r.rel_path, r.file_size, r.pending_action, r.last_sync_at, r.ima_kb_id)
                for r in visible_recs
            ),
        )
        if not force and fp == self._list_fp:
            return
        self._list_fp = fp
        self._visible_uids = [r.file_uid for r in visible_recs]
        self._selected_uids.intersection_update(self._visible_uids)
        self._row_widgets = {}
        clear_layout(self._list_lay)

        if not visible_recs:
            self._add_empty_label("当前筛选条件下暂无同步文件记录。")
        else:
            for idx, rec in enumerate(visible_recs):
                self._add_tracked_row(rec, show_kb_tag=show_kb_tag, show_divider=(idx < len(visible_recs) - 1))
            self._add_pagination_if_needed(len(visible_recs), total_cnt)
        self._list_lay.addStretch(1)
        self._update_bulk_bar()

    def _add_empty_label(self, text: str) -> None:
        lbl = QLabel(text, self._list_body)
        lbl.setProperty("role", "caption")
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl.setContentsMargins(0, 36, 0, 36)
        self._list_lay.addWidget(lbl)

    def _add_pagination_if_needed(self, shown: int, total: int) -> None:
        if total <= shown:
            return
        row = QWidget(self._list_body)
        lay = QHBoxLayout(row)
        lay.setContentsMargins(8, 10, 8, 4)
        lay.setSpacing(8)
        info = QLabel(f"已显示 {shown} / {total} 项", row)
        info.setProperty("role", "caption")
        lay.addWidget(info)
        lay.addStretch(1)

        btn_more = QPushButton(f"加载更多 (+{min(FILES_PAGE_SIZE, total - shown)})", row)
        btn_more.setProperty("role", "outlineBtn")
        btn_more.setFixedHeight(30)
        btn_more.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_more.clicked.connect(self._load_more)
        lay.addWidget(btn_more)

        if total <= 200:
            btn_all = QPushButton("显示全部", row)
            btn_all.setProperty("role", "outlineBtn")
            btn_all.setFixedHeight(30)
            btn_all.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_all.clicked.connect(lambda: self._load_more(show_all=True))
            lay.addWidget(btn_all)

        self._list_lay.addWidget(row)

    def _load_more(self, *, show_all: bool = False) -> None:
        self._visible_limit = 100000 if show_all else (self._visible_limit + FILES_PAGE_SIZE)
        self.refresh(force=True)

    def _add_tracked_row(self, rec: FileRecord, *, show_kb_tag: bool, show_divider: bool) -> None:
        p = self._palette
        row = ClickableCard("fileRow", self._list_body)
        is_sel = rec.file_uid in self._selected_uids
        row.setProperty("selected", "true" if is_sel else "false")
        self._row_widgets[rec.file_uid] = row

        row.clicked.connect(lambda uid=rec.file_uid: self._toggle_select(uid))
        row.double_clicked.connect(lambda r=rec: self._on_open_folder(r))
        row.context_menu_requested.connect(lambda gpos, r=rec: self._open_row_context_menu(gpos, r))

        outer = QHBoxLayout(row)
        outer.setContentsMargins(12, 10, 12, 10)
        outer.setSpacing(12)

        left = QWidget(row)
        left_lay = QVBoxLayout(left)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.setSpacing(4)

        # 第 1 行：文件名 + 状态胶囊 + 知识库标签
        line1 = QHBoxLayout()
        line1.setContentsMargins(0, 0, 0, 0)
        line1.setSpacing(7)

        rel_norm = (rec.rel_path or "").replace("\\", "/").strip("/")
        if "/" in rel_norm:
            parent_dir, file_name = rel_norm.rsplit("/", 1)
        else:
            parent_dir, file_name = "", rel_norm or Path(rec.local_abs_path).name

        name_lbl = QLabel(truncate_display_text(file_name, max_cols=54), left)
        name_lbl.setProperty("role", "bodyBold")
        if rec.sync_status == SyncStatus.IGNORED:
            name_lbl.setStyleSheet(f"font-size: 12px; font-weight: 700; color: {p.text_muted};")
        line1.addWidget(name_lbl)

        st_txt, st_bg, st_bd, st_fg = file_status_pill_spec(p, rec.sync_status)
        line1.addWidget(PillBadge(st_txt, bg=st_bg, border=st_bd, fg=st_fg, radius=9, font_px=10, pad_x=7))

        if show_kb_tag and rec.ima_kb_id:
            kb_name = truncate_display_text(self._controller.get_kb_name(rec.ima_kb_id), max_cols=16)
            line1.addWidget(
                PillBadge(kb_name, bg=p.input_bg, border=p.input_border, fg=p.text_muted, radius=9, font_px=10, bold=False, pad_x=7)
            )
        line1.addStretch(1)
        left_lay.addLayout(line1)

        # 第 2 行：目录 + 体积 + 同步时间 / 异常原因
        meta_parts: List[str] = []
        if parent_dir:
            meta_parts.append(f"[{parent_dir}]")
        if rec.file_size > 0:
            meta_parts.append(format_file_size(rec.file_size))
        if rec.sync_status == SyncStatus.SYNCED:
            if rec.last_sync_at:
                meta_parts.append(f"同步于 {format_local_time(rec.last_sync_at, short=True)}")
        else:
            reason = (rec.pending_action or "").strip()
            if reason:
                meta_parts.append(reason)

        sub_lbl = QLabel("  ·  ".join(meta_parts) if meta_parts else rec.local_abs_path, left)
        sub_lbl.setWordWrap(True)
        if rec.sync_status == SyncStatus.FAILED:
            sub_lbl.setStyleSheet(f"font-size: 11px; color: {p.accent_red};")
        elif rec.sync_status in (SyncStatus.MANUAL_REQUIRED, SyncStatus.DELETE_CANDIDATE):
            sub_lbl.setStyleSheet(f"font-size: 11px; color: {p.accent_amber};")
        else:
            sub_lbl.setProperty("role", "caption")
        left_lay.addWidget(sub_lbl)

        outer.addWidget(left, 1)

        # 右侧直达操作按钮组
        acts = QHBoxLayout()
        acts.setContentsMargins(0, 0, 0, 0)
        acts.setSpacing(6)

        def _make_btn(text: str, role: str, cb: Callable[[], None]) -> QPushButton:
            b = QPushButton(text, row)
            b.setProperty("role", role)
            b.setFixedHeight(26)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _c=False: cb())
            return b

        if rec.sync_status in (SyncStatus.MANUAL_REQUIRED, SyncStatus.FAILED):
            is_conflict = "同名" in (rec.pending_action or "")
            acts.addWidget(
                _make_btn(
                    "覆盖云端" if is_conflict else "自动同步",
                    "ctaBtn",
                    lambda uid=rec.file_uid: self._on_auto_resolve([uid]),
                )
            )
            acts.addWidget(_make_btn("详情", "rowBtn", lambda r=rec: self._on_open_detail(r)))
        elif rec.sync_status == SyncStatus.DELETE_CANDIDATE:
            acts.addWidget(_make_btn("删除云端", "dangerBtn", lambda uid=rec.file_uid: self._on_execute_delete([uid])))
            acts.addWidget(_make_btn("保留云端", "rowBtn", lambda uid=rec.file_uid: self._on_cancel_delete([uid])))
            acts.addWidget(_make_btn("详情", "rowBtn", lambda r=rec: self._on_open_detail(r)))
        elif rec.sync_status == SyncStatus.IGNORED:
            acts.addWidget(_make_btn("恢复同步", "rowBtn", lambda uid=rec.file_uid: self._on_unignore([uid])))
            acts.addWidget(_make_btn("详情", "rowBtn", lambda r=rec: self._on_open_detail(r)))
        else:
            acts.addWidget(_make_btn("详情", "rowBtn", lambda r=rec: self._on_open_detail(r)))
            acts.addWidget(_make_btn("打开目录", "rowBtn", lambda r=rec: self._on_open_folder(r)))

        outer.addLayout(acts)
        self._list_lay.addWidget(row)
        if show_divider:
            self._list_lay.addWidget(DividerLine(self._list_body))

    def _add_unsupported_row(self, item: Dict[str, Any], *, show_kb_tag: bool, show_divider: bool) -> None:
        p = self._palette
        abs_path_raw = str(item.get("abs_path") or "").strip()
        row = ClickableCard("fileRow", self._list_body)
        row.double_clicked.connect(lambda t=abs_path_raw: self._on_open_local_path_folder(t))
        row.context_menu_requested.connect(
            lambda gpos, it=dict(item), t=abs_path_raw: self._open_unsupported_context_menu(gpos, it, t)
        )

        outer = QHBoxLayout(row)
        outer.setContentsMargins(12, 10, 12, 10)
        outer.setSpacing(12)

        left = QWidget(row)
        left_lay = QVBoxLayout(left)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.setSpacing(4)

        line1 = QHBoxLayout()
        line1.setContentsMargins(0, 0, 0, 0)
        line1.setSpacing(7)

        rel_norm = str(item.get("rel_path") or "").replace("\\", "/").strip("/")
        if "/" in rel_norm:
            parent_dir, file_name = rel_norm.rsplit("/", 1)
        else:
            parent_dir, file_name = "", str(item.get("file_name") or rel_norm or "-")

        name_lbl = QLabel(truncate_display_text(file_name, max_cols=54), left)
        name_lbl.setProperty("role", "bodyBold")
        line1.addWidget(name_lbl)

        is_archive = item.get("kind") == "archive"
        line1.addWidget(
            PillBadge(
                "压缩包" if is_archive else "不支持",
                bg=p.pill_muted_bg,
                border=p.pill_muted_border,
                fg=p.pill_muted_fg,
                radius=9,
                font_px=10,
                pad_x=7,
            )
        )
        if show_kb_tag and item.get("_kb_name"):
            line1.addWidget(
                PillBadge(
                    truncate_display_text(str(item["_kb_name"]), max_cols=16),
                    bg=p.input_bg,
                    border=p.input_border,
                    fg=p.text_muted,
                    radius=9,
                    font_px=10,
                    bold=False,
                    pad_x=7,
                )
            )
        line1.addStretch(1)
        left_lay.addLayout(line1)

        ext = str(item.get("extension") or "").lower()
        if is_archive:
            reason_txt = "压缩文件无法直接同步，如需入库请先解压"
        elif ext:
            reason_txt = f"IMA 暂不支持 {ext} 格式，已自动跳过"
        else:
            reason_txt = "IMA 暂不支持无扩展名文件，已自动跳过"
        meta = [reason_txt]
        if parent_dir:
            meta.append(parent_dir)
        fsize = int(item.get("file_size") or 0)
        if fsize > 0:
            meta.append(format_file_size(fsize))
        sub_lbl = QLabel("  ·  ".join(meta), left)
        sub_lbl.setProperty("role", "caption")
        sub_lbl.setWordWrap(True)
        left_lay.addWidget(sub_lbl)

        outer.addWidget(left, 1)

        btn_det = QPushButton("详情", row)
        btn_det.setProperty("role", "rowBtn")
        btn_det.setFixedHeight(26)
        btn_det.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_det.clicked.connect(lambda _c=False, it=dict(item): self._on_open_unsupported_detail(it))
        outer.addWidget(btn_det)

        btn_dir = QPushButton("打开目录", row)
        btn_dir.setProperty("role", "rowBtn")
        btn_dir.setFixedHeight(26)
        btn_dir.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_dir.clicked.connect(lambda _c=False, t=abs_path_raw: self._on_open_local_path_folder(t))
        outer.addWidget(btn_dir)

        self._list_lay.addWidget(row)
        if show_divider:
            self._list_lay.addWidget(DividerLine(self._list_body))

    def _add_remote_only_row(self, item: Dict[str, Any], *, show_kb_tag: bool, show_divider: bool) -> None:
        p = self._palette
        row = QFrame(self._list_body)
        row.setProperty("role", "fileRow")
        outer = QHBoxLayout(row)
        outer.setContentsMargins(12, 10, 12, 10)
        outer.setSpacing(12)

        left = QWidget(row)
        left_lay = QVBoxLayout(left)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.setSpacing(4)

        line1 = QHBoxLayout()
        line1.setContentsMargins(0, 0, 0, 0)
        line1.setSpacing(7)

        title = str(item.get("normalized_title") or "-")
        name_lbl = QLabel(truncate_display_text(title, max_cols=58), left)
        name_lbl.setProperty("role", "bodyBold")
        line1.addWidget(name_lbl)
        line1.addWidget(
            PillBadge("仅云端", bg=p.pill_muted_bg, border=p.pill_muted_border, fg=p.pill_muted_fg, radius=9, font_px=10, pad_x=7)
        )
        if show_kb_tag and item.get("_kb_name"):
            line1.addWidget(
                PillBadge(
                    truncate_display_text(str(item["_kb_name"]), max_cols=16),
                    bg=p.input_bg,
                    border=p.input_border,
                    fg=p.text_muted,
                    radius=9,
                    font_px=10,
                    bold=False,
                    pad_x=7,
                )
            )
        line1.addStretch(1)
        left_lay.addLayout(line1)

        remote_dir = str(item.get("remote_rel_dir") or "").strip("/")
        media_id = str(item.get("media_id") or "")
        meta: List[str] = []
        if remote_dir:
            meta.append(f"云端目录：{remote_dir}")
        if media_id:
            meta.append(f"ID: {media_id}")
        meta.append("仅存在于 IMA 云端（不会自动删除，可点击右侧手动清理）")
        sub_lbl = QLabel("  ·  ".join(meta), left)
        sub_lbl.setProperty("role", "caption")
        sub_lbl.setWordWrap(True)
        left_lay.addWidget(sub_lbl)
        outer.addWidget(left, 1)

        if media_id and item.get("_kb_id"):
            btn_del = QPushButton("删除云端", row)
            btn_del.setProperty("role", "dangerBtn")
            btn_del.setFixedHeight(26)
            btn_del.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_del.clicked.connect(lambda _c=False, cur=dict(item): self._on_delete_remote_only([cur]))
            outer.addWidget(btn_del)

        self._list_lay.addWidget(row)
        if show_divider:
            self._list_lay.addWidget(DividerLine(self._list_body))

    def _toggle_select(self, uid: str) -> None:
        if uid in self._selected_uids:
            self._selected_uids.discard(uid)
        else:
            self._selected_uids.add(uid)
        row = self._row_widgets.get(uid)
        if row is not None:
            row.setProperty("selected", "true" if uid in self._selected_uids else "false")
            repolish(row)
        self._update_bulk_bar()

    def _select_all(self) -> None:
        self._selected_uids.update(self._visible_uids)
        for uid, row in self._row_widgets.items():
            row.setProperty("selected", "true" if uid in self._selected_uids else "false")
            repolish(row)
        self._update_bulk_bar()

    def _clear_selection(self) -> None:
        self._selected_uids.clear()
        for row in self._row_widgets.values():
            row.setProperty("selected", "false")
            repolish(row)
        self._update_bulk_bar()

    def _selected_records(self) -> List[FileRecord]:
        if self._status_filter in (FILE_FILTER_REMOTE_ONLY, FILE_FILTER_UNSUPPORTED):
            return []
        out: List[FileRecord] = []
        for uid in self._visible_uids:
            if uid in self._selected_uids:
                rec = self._controller.repo.get_file(uid)
                if rec is not None:
                    out.append(rec)
        return out

    def _update_bulk_bar(self) -> None:
        records = self._selected_records()
        clear_layout(self._bulk_lay)
        if not records:
            self._bulk_bar.hide()
            return

        lbl = QLabel(f"已选 {len(records)} 项", self._bulk_bar)
        lbl.setProperty("role", "bodyBold")
        self._bulk_lay.addWidget(lbl)

        uids = [r.file_uid for r in records]
        del_uids = [r.file_uid for r in records if r.sync_status == SyncStatus.DELETE_CANDIDATE]
        res_uids = [r.file_uid for r in records if r.sync_status in (SyncStatus.MANUAL_REQUIRED, SyncStatus.FAILED)]
        has_ignorable = any(r.sync_status != SyncStatus.IGNORED for r in records)
        has_ignored = any(r.sync_status == SyncStatus.IGNORED for r in records)

        def _add_btn(text: str, role: str, cb: Callable[[], None]) -> None:
            b = QPushButton(text, self._bulk_bar)
            b.setProperty("role", role)
            b.setFixedHeight(26)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _c=False: cb())
            self._bulk_lay.addWidget(b)

        if res_uids:
            _add_btn(
                "立即自动同步" if len(res_uids) == 1 else f"批量自动同步 ({len(res_uids)})",
                "ctaBtn",
                lambda us=list(res_uids): self._on_auto_resolve(us),
            )
        if del_uids:
            _add_btn(
                "删除云端" if len(del_uids) == 1 else f"批量删除云端 ({len(del_uids)})",
                "dangerBtn",
                lambda us=list(del_uids): self._on_execute_delete(us),
            )
            _add_btn("保留云端", "rowBtn", lambda us=list(del_uids): self._on_cancel_delete(us))
        if has_ignorable:
            _add_btn(
                "忽略" if len(records) == 1 else f"批量忽略 ({len(records)})",
                "rowBtn",
                lambda us=list(uids): self._on_ignore(us),
            )
        if has_ignored:
            _add_btn(
                "恢复同步" if len(records) == 1 else f"批量恢复 ({len(records)})",
                "rowBtn",
                lambda us=list(uids): self._on_unignore(us),
            )
        if len(records) == 1:
            _add_btn("详情", "rowBtn", lambda r=records[0]: self._on_open_detail(r))
            _add_btn("打开目录", "rowBtn", lambda r=records[0]: self._on_open_folder(r))

        self._bulk_lay.addStretch(1)
        if len(self._visible_uids) > 1 and len(records) < len(self._visible_uids):
            _add_btn(f"全选当前 ({len(self._visible_uids)})", "ghostAccentBtn", self._select_all)
        _add_btn("取消选择", "ghostBtn", self._clear_selection)
        self._bulk_bar.show()

    def _open_row_context_menu(self, global_pos: QPoint, rec: FileRecord) -> None:
        if rec.file_uid in self._selected_uids and len(self._selected_uids) > 1:
            records = self._selected_records()
        else:
            records = [rec]
        if not records:
            return
        p = self._palette
        menu = QMenu(self)
        uids = [r.file_uid for r in records]
        del_uids = [r.file_uid for r in records if r.sync_status == SyncStatus.DELETE_CANDIDATE]
        res_uids = [r.file_uid for r in records if r.sync_status in (SyncStatus.MANUAL_REQUIRED, SyncStatus.FAILED)]

        if len(records) == 1:
            r0 = records[0]
            act_det = menu.addAction(render_vector_icon("info", p.text_secondary, 15), "查看文件详情")
            act_det.triggered.connect(lambda: self._on_open_detail(r0))
            if Path(r0.local_abs_path).is_file():
                act_open = menu.addAction(render_vector_icon("file", p.text_secondary, 15), "打开文件")
                act_open.triggered.connect(lambda: self._on_open_file(r0))
            act_dir = menu.addAction(render_vector_icon("folder_open", p.text_secondary, 15), "打开所在文件夹")
            act_dir.triggered.connect(lambda: self._on_open_folder(r0))
            menu.addSeparator()

        if res_uids:
            lbl = "立即自动同步" if len(res_uids) == 1 else f"批量自动同步 ({len(res_uids)})"
            act = menu.addAction(render_vector_icon("refresh", p.accent_soft_fg, 15), lbl)
            act.triggered.connect(lambda: self._on_auto_resolve(res_uids))
        if del_uids:
            lbl = "删除云端文件" if len(del_uids) == 1 else f"批量删除云端 ({len(del_uids)})"
            act_del = menu.addAction(render_vector_icon("trash", p.accent_red, 15), lbl)
            act_del.triggered.connect(lambda: self._on_execute_delete(del_uids))
            act_keep = menu.addAction(render_vector_icon("check", p.text_secondary, 15), "保留云端")
            act_keep.triggered.connect(lambda: self._on_cancel_delete(del_uids))
        if any(r.sync_status != SyncStatus.IGNORED for r in records):
            lbl = "忽略此文件" if len(records) == 1 else f"批量忽略 ({len(records)})"
            act_ign = menu.addAction(lbl)
            act_ign.triggered.connect(lambda: self._on_ignore(uids))
        if any(r.sync_status == SyncStatus.IGNORED for r in records):
            lbl = "恢复同步" if len(records) == 1 else f"批量恢复 ({len(records)})"
            act_un = menu.addAction(lbl)
            act_un.triggered.connect(lambda: self._on_unignore(uids))

        menu.exec(global_pos)

    def _open_unsupported_context_menu(self, global_pos: QPoint, item: Dict[str, Any], abs_path: str) -> None:
        p = self._palette
        menu = QMenu(self)
        act_det = menu.addAction(render_vector_icon("info", p.text_secondary, 15), "查看文件详情")
        act_det.triggered.connect(lambda: self._on_open_unsupported_detail(item))
        act_dir = menu.addAction(render_vector_icon("folder_open", p.text_secondary, 15), "打开所在文件夹")
        act_dir.triggered.connect(lambda: self._on_open_local_path_folder(abs_path))
        menu.exec(global_pos)


class LogListPanel(QFrame):
    """可复用结构化运行日志面板（知识库详情→动态页与设置→运行日志页共用）。"""

    def __init__(
        self,
        controller: AppController,
        palette: ThemePalette,
        *,
        show_kb_selector: bool = False,
        on_open_log_dir: Optional[Callable[[], None]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setProperty("role", "card")
        self._controller = controller
        self._palette = palette
        self._show_kb_selector = show_kb_selector
        self._scope_kb_id: str = ALL_KBS_SCOPE
        self._level: str = LOG_LEVEL_ALL
        self._limit: int = SETTINGS_LOGS_PAGE_SIZE
        self._fp: Any = None

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 10, 14)
        root.setSpacing(8)

        bar = QHBoxLayout()
        bar.setContentsMargins(0, 0, 6, 2)
        bar.setSpacing(6)

        self._kb_btn: Optional[QPushButton] = None
        if show_kb_selector:
            self._kb_btn = QPushButton("全部知识库 ▾", self)
            self._kb_btn.setProperty("role", "scopePill")
            self._kb_btn.setFixedHeight(28)
            self._kb_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._kb_btn.clicked.connect(self._open_kb_menu)
            bar.addWidget(self._kb_btn)

        self._level_btns: Dict[str, QPushButton] = {}
        for lk, lbl in LOG_LEVEL_TABS:
            btn = QPushButton(f"{lbl} 0", self)
            btn.setProperty("role", "filterPill")
            btn.setFixedHeight(28)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _c=False, k=lk: self.set_level(k))
            bar.addWidget(btn)
            self._level_btns[lk] = btn

        bar.addStretch(1)

        if on_open_log_dir is not None:
            btn_dir = QPushButton("打开日志目录", self)
            btn_dir.setProperty("role", "rowBtn")
            btn_dir.setFixedHeight(28)
            btn_dir.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_dir.clicked.connect(lambda _c=False: on_open_log_dir())
            bar.addWidget(btn_dir)

        if show_kb_selector:
            self._refresh_btn = QPushButton(self)
            self._refresh_btn.setProperty("role", "iconCircleBtn")
            self._refresh_btn.setFixedSize(30, 30)
            self._refresh_btn.setStyleSheet("border-radius: 15px;")
            self._refresh_btn.setIcon(render_vector_icon("refresh", palette.text_primary, 15))
            self._refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._refresh_btn.clicked.connect(lambda: self.refresh(force=True))
            bar.addWidget(self._refresh_btn)
        else:
            self._refresh_btn = None

        root.addLayout(bar)
        root.addWidget(DividerLine(self))

        self._scroll, self._list_body, self._list_lay = make_scroll_area(self)
        root.addWidget(self._scroll, 1)

    def set_palette(self, palette: ThemePalette) -> None:
        self._palette = palette
        if self._refresh_btn is not None:
            self._refresh_btn.setIcon(render_vector_icon("refresh", palette.text_primary, 15))
        self.refresh(force=True)

    def set_scope(self, kb_id: str, *, force: bool = False) -> None:
        if kb_id != self._scope_kb_id:
            self._scope_kb_id = kb_id
            self._limit = SETTINGS_LOGS_PAGE_SIZE
            force = True
        self.refresh(force=force)

    def set_level(self, level: str) -> None:
        if self._level == level:
            return
        self._level = level
        self._limit = SETTINGS_LOGS_PAGE_SIZE
        self.refresh(force=True)

    def _open_kb_menu(self) -> None:
        if self._kb_btn is None:
            return
        menu = QMenu(self)
        act_all = menu.addAction("全部知识库")
        act_all.triggered.connect(lambda: self.set_scope(ALL_KBS_SCOPE, force=True))
        tasks = self._controller.list_kb_tasks()
        if tasks:
            menu.addSeparator()
            for t in tasks:
                act = menu.addAction(t.ima_kb_name)
                act.triggered.connect(lambda _c=False, kid=t.ima_kb_id: self.set_scope(kid, force=True))
        pos = self._kb_btn.mapToGlobal(QPoint(0, self._kb_btn.height() + 4))
        menu.exec(pos)

    def refresh(self, *, force: bool = False) -> None:
        p = self._palette
        if self._scope_kb_id != ALL_KBS_SCOPE and self._controller.config.get_task(self._scope_kb_id) is None:
            self._scope_kb_id = ALL_KBS_SCOPE

        if self._kb_btn is not None:
            is_filt = self._scope_kb_id != ALL_KBS_SCOPE
            lbl = truncate_display_text(self._controller.get_kb_name(self._scope_kb_id), max_cols=16) if is_filt else "全部知识库"
            self._kb_btn.setText(f"{lbl} ▾")
            self._kb_btn.setProperty("active", "true" if is_filt else "false")
            repolish(self._kb_btn)

        all_logs = self._controller.list_logs(limit=200, kb_id=self._scope_kb_id)
        counts = {LOG_LEVEL_ALL: len(all_logs), LOG_LEVEL_INFO: 0, LOG_LEVEL_WARN: 0, LOG_LEVEL_ERROR: 0}
        for lg in all_logs:
            counts[classify_log_level(lg.result)] += 1

        for lk, lbl in LOG_LEVEL_TABS:
            btn = self._level_btns[lk]
            cnt = counts.get(lk, 0)
            btn.setText(f"{lbl} {cnt}")
            if lk == self._level:
                tone = "active"
            elif lk == LOG_LEVEL_ERROR and cnt > 0:
                tone = "red"
            elif lk == LOG_LEVEL_WARN and cnt > 0:
                tone = "amber"
            else:
                tone = "normal"
            if btn.property("tone") != tone:
                btn.setProperty("tone", tone)
                repolish(btn)

        filtered = all_logs if self._level == LOG_LEVEL_ALL else [
            lg for lg in all_logs if classify_log_level(lg.result) == self._level
        ]
        total_cnt = len(filtered)
        visible = filtered[: self._limit]
        show_kb_tag = self._scope_kb_id == ALL_KBS_SCOPE

        fp = (
            p.mode,
            p.accent_key,
            p.pure_black,
            self._scope_kb_id,
            self._level,
            self._limit,
            total_cnt,
            tuple((lg.id, lg.created_at, lg.kb_id, lg.action, lg.result, lg.file_name, lg.detail) for lg in visible),
        )
        if not force and fp == self._fp:
            return
        self._fp = fp
        clear_layout(self._list_lay)

        if not visible:
            empty = QLabel("当前筛选条件下暂无同步运行日志。", self._list_body)
            empty.setProperty("role", "caption")
            empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty.setContentsMargins(0, 32, 0, 32)
            self._list_lay.addWidget(empty)
        else:
            for idx, lg in enumerate(visible):
                self._add_log_row(lg, show_kb_tag=show_kb_tag, show_divider=(idx < len(visible) - 1))
            if total_cnt > len(visible):
                more_w = QWidget(self._list_body)
                ml = QHBoxLayout(more_w)
                ml.setContentsMargins(4, 10, 4, 4)
                ml.addStretch(1)
                btn_more = QPushButton(f"加载更多日志 ({len(visible)}/{total_cnt})", more_w)
                btn_more.setProperty("role", "outlineBtn")
                btn_more.setFixedHeight(30)
                btn_more.setCursor(Qt.CursorShape.PointingHandCursor)
                btn_more.clicked.connect(self._load_more)
                ml.addWidget(btn_more)
                ml.addStretch(1)
                self._list_lay.addWidget(more_w)
        self._list_lay.addStretch(1)

    def _load_more(self) -> None:
        self._limit += SETTINGS_LOGS_PAGE_SIZE
        self.refresh(force=True)

    def _add_log_row(self, lg: Any, *, show_kb_tag: bool, show_divider: bool) -> None:
        p = self._palette
        lvl = classify_log_level(lg.result)
        lvl_txt, lvl_bg, lvl_bd, lvl_fg = log_level_pill_spec(p, lvl)

        row = QWidget(self._list_body)
        lay = QVBoxLayout(row)
        lay.setContentsMargins(6, 8, 6, 8)
        lay.setSpacing(4)

        l1 = QHBoxLayout()
        l1.setContentsMargins(0, 0, 0, 0)
        l1.setSpacing(6)
        l1.addWidget(PillBadge(lvl_txt, bg=lvl_bg, border=lvl_bd, fg=lvl_fg, radius=9, font_px=10, pad_x=7))
        l1.addWidget(PillBadge(lg.action, bg=p.input_bg, border=p.input_border, fg=p.text_secondary, radius=9, font_px=10, bold=False, pad_x=7))
        if show_kb_tag and lg.kb_id:
            kb_name = truncate_display_text(self._controller.get_kb_name(lg.kb_id), max_cols=16)
            l1.addWidget(PillBadge(kb_name, bg=p.pill_muted_bg, border=p.pill_muted_border, fg=p.text_muted, radius=9, font_px=10, bold=False, pad_x=7))
        if lg.file_name:
            fn = QLabel(truncate_display_text(lg.file_name, max_cols=48), row)
            fn.setProperty("role", "bodyBold")
            l1.addWidget(fn)
        l1.addStretch(1)
        ts = QLabel(format_local_time(lg.created_at, short=True), row)
        ts.setProperty("role", "caption")
        l1.addWidget(ts)
        lay.addLayout(l1)

        detail_txt = (lg.detail or "").strip() or str(lg.result or "")
        if detail_txt:
            sub = QLabel(detail_txt, row)
            sub.setWordWrap(True)
            if lvl == LOG_LEVEL_ERROR:
                sub.setStyleSheet(f"font-size: 11px; color: {p.accent_red};")
            else:
                sub.setProperty("role", "captionSecondary")
            lay.addWidget(sub)

        self._list_lay.addWidget(row)
        if show_divider:
            self._list_lay.addWidget(DividerLine(self._list_body))
