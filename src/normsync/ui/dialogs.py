"""知识库同步初始化向导弹窗（支持为一个知识库绑定多个本地目录，MuseLink 深浅双主题）。"""

from __future__ import annotations

import ctypes
from datetime import datetime, timezone
from pathlib import Path
import threading
import tkinter as tk
from tkinter import filedialog, messagebox
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import customtkinter as ctk

from normsync.db.models import FileRecord, SyncLogEntry, SyncStatus
from normsync.sync.initializer import InitialSyncPlan
from normsync.ui.controller import AppController
from normsync.ui.theme import DesignTokens, get_palette


def _apply_dialog_titlebar_theme(window: tk.Misc, dark: bool) -> None:
    try:
        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
        value = ctypes.c_int(1 if dark else 0)
        for attr in (20, 19):
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, attr, ctypes.byref(value), ctypes.sizeof(value)
            )
    except Exception:
        pass


class CloseConfirmDialog(ctk.CTkToplevel):
    """关闭主窗口时的确认弹窗：询问最小化到系统托盘或直接退出（可选记住选择）。"""

    def __init__(
        self,
        parent: tk.Misc,
        theme_mode: str,
        on_choice: Callable[[str, bool], None],
        on_cancel: Optional[Callable[[], None]] = None,
        *,
        accent_color: str = "blue",
        pure_black: bool = False,
    ) -> None:
        super().__init__(parent)
        self._palette = get_palette(theme_mode, accent=accent_color, pure_black=pure_black)
        self._on_choice = on_choice
        self._on_cancel = on_cancel
        self._handled = False
        self._remember_var = tk.BooleanVar(value=False)

        p = self._palette
        self.title("关闭 IMA Sync")
        self.resizable(False, False)
        self.configure(fg_color=p.bg)
        self.transient(parent)
        self.grab_set()
        self.protocol("WM_DELETE_WINDOW", self._cancel)
        self.bind("<Escape>", lambda _e: self._cancel())

        body = ctk.CTkFrame(self, fg_color=p.bg)
        body.pack(fill=tk.BOTH, expand=True, padx=22, pady=(20, 18))

        ctk.CTkLabel(
            body,
            text="关闭窗口时，是否最小化到系统托盘？",
            font=("Microsoft YaHei UI", 14, "bold"),
            text_color=p.text_primary,
            anchor=tk.W,
        ).pack(fill=tk.X, pady=(0, 6))

        ctk.CTkLabel(
            body,
            text="后台将继续同步，之后可在「设置」中随时修改。",
            font=("Microsoft YaHei UI", 12),
            text_color=p.text_secondary,
            anchor=tk.W,
            justify=tk.LEFT,
            wraplength=420,
        ).pack(fill=tk.X, pady=(0, 18))

        btns = ctk.CTkFrame(body, fg_color="transparent")
        btns.pack(fill=tk.X)

        ctk.CTkCheckBox(
            btns,
            text="下次不再提示",
            variable=self._remember_var,
            font=("Microsoft YaHei UI", 12),
            text_color=p.text_secondary,
            checkbox_width=17,
            checkbox_height=17,
            corner_radius=5,
            border_width=1,
            border_color=p.btn_border,
            fg_color=p.cta_bg,
            hover_color=p.cta_hover,
            checkmark_color=p.cta_fg,
        ).pack(side=tk.LEFT, anchor=tk.CENTER)

        ctk.CTkButton(
            btns,
            text="是，最小化到托盘",
            width=136,
            height=34,
            corner_radius=9,
            fg_color=p.cta_bg,
            hover_color=p.cta_hover,
            text_color=p.cta_fg,
            font=("Microsoft YaHei UI", 12, "bold"),
            cursor="hand2",
            command=lambda: self._choose("tray"),
        ).pack(side=tk.RIGHT)

        ctk.CTkButton(
            btns,
            text="否，直接退出",
            width=106,
            height=34,
            corner_radius=9,
            fg_color=p.btn_bg,
            hover_color=p.btn_hover,
            text_color=p.accent_red,
            border_width=1,
            border_color=p.btn_border,
            font=("Microsoft YaHei UI", 12),
            cursor="hand2",
            command=lambda: self._choose("exit"),
        ).pack(side=tk.RIGHT, padx=(0, 10))

        # 直接使用 Tk 原生物理像素几何，避免 CTkToplevel.geometry 对 reqwidth/reqheight 二次 DPI 放大导致底部大块留白
        self.update_idletasks()
        scale = max(1.0, float(self._get_window_scaling()))
        phys_w = max(round(448 * scale), self.winfo_reqwidth())
        phys_h = self.winfo_reqheight()
        try:
            px = parent.winfo_rootx()
            py = parent.winfo_rooty()
            pw = parent.winfo_width()
            ph = parent.winfo_height()
            pos_x = max(20, px + (pw - phys_w) // 2)
            pos_y = max(20, py + (ph - phys_h) // 2)
            tk.Toplevel.geometry(self, f"{phys_w}x{phys_h}+{pos_x}+{pos_y}")
        except Exception:
            tk.Toplevel.geometry(self, f"{phys_w}x{phys_h}")

        _apply_dialog_titlebar_theme(self, dark=(p.mode == "dark"))
        self.after(20, self.lift)
        self.after(30, self.focus_force)

    def _choose(self, action: str) -> None:
        if self._handled:
            return
        self._handled = True
        remember = bool(self._remember_var.get())
        self.destroy()
        self._on_choice(action, remember)

    def _cancel(self) -> None:
        if self._handled:
            return
        self._handled = True
        self.destroy()
        if self._on_cancel is not None:
            self._on_cancel()


class FileDetailDialog(ctk.CTkToplevel):
    """同步文件详情弹窗：展示完整路径、状态原因、元数据、近期同步记录与文件操作。"""

    def __init__(
        self,
        parent: tk.Misc,
        record: FileRecord,
        *,
        kb_name: str,
        status_spec: Tuple[str, str, str, str],
        logs: Sequence[SyncLogEntry],
        theme_mode: str,
        accent_color: str = "blue",
        pure_black: bool = False,
        on_open_file: Callable[[FileRecord], None],
        on_open_folder: Callable[[FileRecord], None],
        on_ignore: Callable[[str], None],
        on_unignore: Callable[[str], None],
        on_cancel_delete: Callable[[str], None],
        on_execute_delete: Optional[Callable[[str], None]] = None,
        on_auto_resolve: Optional[Callable[[str], None]] = None,
        allow_state_actions: bool = True,
        show_logs_section: bool = True,
        on_close: Optional[Callable[[], None]] = None,
    ) -> None:
        super().__init__(parent)
        self._palette = get_palette(theme_mode, accent=accent_color, pure_black=pure_black)
        self._record = record
        self._on_open_file = on_open_file
        self._on_open_folder = on_open_folder
        self._on_ignore = on_ignore
        self._on_unignore = on_unignore
        self._on_cancel_delete = on_cancel_delete
        self._on_execute_delete = on_execute_delete
        self._on_auto_resolve = on_auto_resolve
        self._on_close = on_close
        self._closed = False

        p = self._palette
        t = DesignTokens
        self.title("文件详情")
        self.resizable(False, False)
        self.configure(fg_color=p.bg)
        self.transient(parent)
        self.grab_set()
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.bind("<Escape>", lambda _e: self._close())

        body = ctk.CTkFrame(self, fg_color=p.bg)
        body.pack(fill=tk.BOTH, expand=True, padx=22, pady=(20, 18))

        # 顶部：完整文件名 + 状态胶囊 + 所属知识库胶囊
        file_name = record.file_name or Path(record.local_abs_path).name or record.rel_path
        ctk.CTkLabel(
            body,
            text=file_name,
            font=("Microsoft YaHei UI", 15, "bold"),
            text_color=p.text_primary,
            anchor=tk.W,
            justify=tk.LEFT,
            wraplength=540,
        ).pack(fill=tk.X)

        badges = ctk.CTkFrame(body, fg_color="transparent")
        badges.pack(fill=tk.X, pady=(8, 12))

        st_text, st_bg, st_border, st_fg = status_spec
        st_pill = ctk.CTkFrame(
            badges,
            fg_color=st_bg,
            border_width=1,
            border_color=st_border,
            corner_radius=10,
        )
        st_pill.pack(side=tk.LEFT)
        ctk.CTkLabel(
            st_pill,
            text=st_text,
            height=18,
            font=t.FONT_BADGE,
            text_color=st_fg,
        ).pack(padx=8, pady=2)

        kb_pill = ctk.CTkFrame(
            badges,
            fg_color=p.input_bg,
            border_width=1,
            border_color=p.input_border,
            corner_radius=10,
        )
        kb_pill.pack(side=tk.LEFT, padx=(8, 0))
        ctk.CTkLabel(
            kb_pill,
            text=f"知识库：{kb_name}",
            height=18,
            font=t.FONT_MICRO,
            text_color=p.text_secondary,
        ).pack(padx=8, pady=2)

        # 异常 / 需手动 / 忽略 / 不支持原因说明横幅（非 SYNCED 且存在说明时展示）
        reason_txt = (record.pending_action or record.last_error or "").strip()
        if record.sync_status != SyncStatus.SYNCED and reason_txt:
            if not allow_state_actions or record.sync_status == SyncStatus.IGNORED:
                b_bg, b_border, b_fg = p.pill_muted_bg, p.pill_muted_border, p.pill_muted_fg
            elif record.sync_status == SyncStatus.FAILED:
                b_bg, b_border, b_fg = p.pill_red_bg, p.pill_red_border, p.pill_red_fg
            else:
                b_bg, b_border, b_fg = p.pill_amber_bg, p.pill_amber_border, p.pill_amber_fg
            banner = ctk.CTkFrame(
                body,
                fg_color=b_bg,
                border_width=1,
                border_color=b_border,
                corner_radius=t.R_CONTROL,
            )
            banner.pack(fill=tk.X, pady=(0, 12))
            ctk.CTkLabel(
                banner,
                text=reason_txt,
                font=t.FONT_BODY,
                text_color=b_fg,
                anchor=tk.W,
                justify=tk.LEFT,
                wraplength=516,
            ).pack(fill=tk.X, padx=12, pady=9)

        # 卡片 1：文件属性（分组列表行）
        info_card = ctk.CTkFrame(
            body,
            fg_color=p.card_bg,
            corner_radius=t.R_CARD,
            border_width=1,
            border_color=p.card_border,
        )
        info_card.pack(fill=tk.X, pady=(0, 12))
        info_in = ctk.CTkFrame(info_card, fg_color="transparent")
        info_in.pack(fill=tk.X, padx=16, pady=12)

        local_path = Path(record.local_abs_path)
        local_exists = local_path.is_file()
        size_text = f"{self._format_size(record.file_size)}  ·  {'本地文件存在' if local_exists else '本地文件不存在或已移动'}"
        mtime_text = self._format_mtime(record.mtime_ns)
        sync_text = (
            "未纳入同步（格式暂不支持）"
            if not allow_state_actions
            else self._format_iso_local(record.last_sync_at)
        )
        media_text = record.ima_media_id or "尚未上传至 IMA"

        rows_spec: List[Tuple[str, str, bool, Optional[str]]] = [
            ("本地路径", record.local_abs_path, True, record.local_abs_path),
            ("文件大小", size_text, False, None),
            ("本地修改", mtime_text, False, None),
            ("同步状态" if not allow_state_actions else "最近同步", sync_text, False, None),
        ]
        if allow_state_actions or record.ima_media_id:
            rows_spec.append(("IMA ID", media_text, bool(record.ima_media_id), record.ima_media_id or None))
        for idx, (k_label, val_text, is_mono, copy_val) in enumerate(rows_spec):
            row = ctk.CTkFrame(info_in, fg_color="transparent")
            row.pack(fill=tk.X, pady=2)
            ctk.CTkLabel(
                row,
                text=k_label,
                width=68,
                anchor=tk.W,
                font=t.FONT_CAPTION,
                text_color=p.text_muted,
            ).pack(side=tk.LEFT, anchor=tk.N, pady=(2, 0))
            if copy_val:
                copy_btn = ctk.CTkButton(
                    row,
                    text="复制",
                    width=48,
                    height=24,
                    corner_radius=7,
                    fg_color=p.btn_bg,
                    hover_color=p.btn_hover,
                    text_color=p.text_secondary,
                    border_width=1,
                    border_color=p.btn_border,
                    font=t.FONT_CAPTION,
                    cursor="hand2",
                )
                copy_btn.configure(command=lambda txt=copy_val, b=copy_btn: self._copy_text(txt, b))
                copy_btn.pack(side=tk.RIGHT, anchor=tk.N, padx=(8, 0))
            ctk.CTkLabel(
                row,
                text=val_text,
                font=t.FONT_MONO if is_mono else t.FONT_BODY,
                text_color=p.text_primary if is_mono or idx == 1 else p.text_secondary,
                anchor=tk.W,
                justify=tk.LEFT,
                wraplength=390 if copy_val else 446,
            ).pack(side=tk.LEFT, fill=tk.X, expand=True)
            if idx < len(rows_spec) - 1:
                ctk.CTkFrame(info_in, height=1, corner_radius=0, fg_color=p.divider).pack(fill=tk.X, pady=6)

        # 卡片 2：该文件的最近同步记录（仅已纳管文件展示）
        if show_logs_section:
            log_card = ctk.CTkFrame(
                body,
                fg_color=p.card_bg,
                corner_radius=t.R_CARD,
                border_width=1,
                border_color=p.card_border,
            )
            log_card.pack(fill=tk.X, pady=(0, 14))
            log_in = ctk.CTkFrame(log_card, fg_color="transparent")
            log_in.pack(fill=tk.X, padx=16, pady=12)

            ctk.CTkLabel(
                log_in,
                text="最近同步记录",
                font=t.FONT_BODY_BOLD,
                text_color=p.text_primary,
                anchor=tk.W,
            ).pack(fill=tk.X, pady=(0, 6))

            recent_logs = list(logs)[:5]
            if not recent_logs:
                ctk.CTkLabel(
                    log_in,
                    text="暂无该文件的历史同步记录。",
                    font=t.FONT_CAPTION,
                    text_color=p.text_muted,
                    anchor=tk.W,
                ).pack(fill=tk.X, pady=2)
            else:
                for log in recent_logs:
                    ts = self._format_iso_local(log.created_at, short=True)
                    detail = f" · {log.detail}" if log.detail else ""
                    ctk.CTkLabel(
                        log_in,
                        text=f"{ts}   [{log.action} / {log.result}]{detail}",
                        font=t.FONT_CAPTION,
                        text_color=p.accent_red if str(log.result).upper() == "ERROR" else p.text_secondary,
                        anchor=tk.W,
                        justify=tk.LEFT,
                        wraplength=508,
                    ).pack(fill=tk.X, pady=2)

        # 底部操作栏：左侧状态操作（忽略 / 恢复同步 / 保留云端），右侧打开文件 / 打开目录
        footer = ctk.CTkFrame(body, fg_color="transparent")
        footer.pack(fill=tk.X)

        if allow_state_actions:
            if record.sync_status in (SyncStatus.MANUAL_REQUIRED, SyncStatus.FAILED) and self._on_auto_resolve is not None:
                is_conflict = "同名" in (record.pending_action or "")
                res_lbl = "以本地覆盖云端" if is_conflict else "立即自动同步"
                ctk.CTkButton(
                    footer,
                    text=res_lbl,
                    width=116 if is_conflict else 104,
                    height=32,
                    corner_radius=9,
                    fg_color=p.cta_bg,
                    hover_color=p.cta_hover,
                    text_color=p.cta_fg,
                    font=t.FONT_BODY_BOLD,
                    cursor="hand2",
                    command=lambda: self._run_and_close(lambda: self._on_auto_resolve(record.file_uid)),
                ).pack(side=tk.LEFT, padx=(0, 8))
            if record.sync_status == SyncStatus.DELETE_CANDIDATE:
                if self._on_execute_delete is not None:
                    ctk.CTkButton(
                        footer,
                        text="删除云端",
                        width=86,
                        height=32,
                        corner_radius=9,
                        fg_color=p.btn_bg,
                        hover_color=p.btn_hover,
                        text_color=p.accent_red,
                        border_width=1,
                        border_color=p.btn_border,
                        font=t.FONT_BODY_BOLD,
                        cursor="hand2",
                        command=lambda: self._run_and_close(lambda: self._on_execute_delete(record.file_uid)),
                    ).pack(side=tk.LEFT, padx=(0, 8))
                self._action_btn(
                    footer,
                    "保留云端",
                    lambda: self._run_and_close(lambda: self._on_cancel_delete(record.file_uid)),
                    width=86,
                ).pack(side=tk.LEFT, padx=(0, 8))

            if record.sync_status == SyncStatus.IGNORED:
                self._action_btn(
                    footer,
                    "恢复同步",
                    lambda: self._run_and_close(lambda: self._on_unignore(record.file_uid)),
                    width=86,
                ).pack(side=tk.LEFT)
            else:
                self._action_btn(
                    footer,
                    "忽略此文件",
                    lambda: self._run_and_close(lambda: self._on_ignore(record.file_uid)),
                    width=94,
                ).pack(side=tk.LEFT)

        if local_exists:
            ctk.CTkButton(
                footer,
                text="打开文件",
                width=90,
                height=32,
                corner_radius=9,
                fg_color=p.cta_bg,
                hover_color=p.cta_hover,
                text_color=p.cta_fg,
                font=t.FONT_BODY_BOLD,
                cursor="hand2",
                command=lambda: self._on_open_file(record),
            ).pack(side=tk.RIGHT)

        self._action_btn(
            footer,
            "打开所在目录",
            lambda: self._on_open_folder(record),
            width=106,
        ).pack(side=tk.RIGHT, padx=(0, 8 if local_exists else 0))

        # 原生物理像素居中定位（避免高分屏二次缩放）
        self.update_idletasks()
        scale = max(1.0, float(self._get_window_scaling()))
        phys_w = max(round(584 * scale), self.winfo_reqwidth())
        phys_h = self.winfo_reqheight()
        try:
            px = parent.winfo_rootx()
            py = parent.winfo_rooty()
            pw = parent.winfo_width()
            ph = parent.winfo_height()
            pos_x = max(20, px + (pw - phys_w) // 2)
            pos_y = max(20, py + (ph - phys_h) // 2)
            tk.Toplevel.geometry(self, f"{phys_w}x{phys_h}+{pos_x}+{pos_y}")
        except Exception:
            tk.Toplevel.geometry(self, f"{phys_w}x{phys_h}")

        _apply_dialog_titlebar_theme(self, dark=(p.mode == "dark"))
        self.after(20, self.lift)
        self.after(30, self.focus_force)

    def _action_btn(
        self,
        parent: tk.Misc,
        text: str,
        command: Callable[[], None],
        *,
        width: int = 96,
    ) -> ctk.CTkButton:
        p = self._palette
        return ctk.CTkButton(
            parent,
            text=text,
            width=width,
            height=32,
            corner_radius=9,
            fg_color=p.btn_bg,
            hover_color=p.btn_hover,
            text_color=p.btn_fg,
            border_width=1,
            border_color=p.btn_border,
            font=DesignTokens.FONT_BODY,
            cursor="hand2",
            command=command,
        )

    def _copy_text(self, text: str, btn: ctk.CTkButton) -> None:
        try:
            self.clipboard_clear()
            self.clipboard_append(text)
            btn.configure(text="已复制")
            self.after(1500, lambda: btn.winfo_exists() and btn.configure(text="复制"))
        except Exception:
            pass

    @staticmethod
    def _format_size(size_bytes: int) -> str:
        if size_bytes < 1024:
            return f"{size_bytes} B"
        if size_bytes < 1024 * 1024:
            return f"{size_bytes / 1024:.1f} KB"
        if size_bytes < 1024 * 1024 * 1024:
            return f"{size_bytes / (1024 * 1024):.1f} MB"
        return f"{size_bytes / (1024 * 1024 * 1024):.2f} GB"

    @staticmethod
    def _format_mtime(mtime_ns: int) -> str:
        if not mtime_ns or mtime_ns <= 0:
            return "-"
        try:
            return datetime.fromtimestamp(mtime_ns / 1_000_000_000).strftime("%Y/%m/%d %H:%M:%S")
        except Exception:
            return "-"

    @staticmethod
    def _format_iso_local(iso_str: Optional[str], *, short: bool = False) -> str:
        if not iso_str or iso_str in ("-", "尚未同步"):
            return iso_str or "尚未同步"
        try:
            dt = datetime.strptime(iso_str, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            local_dt = dt.astimezone()
            return local_dt.strftime("%m/%d %H:%M:%S" if short else "%Y/%m/%d %H:%M:%S")
        except ValueError:
            return iso_str

    def _run_and_close(self, action: Callable[[], None]) -> None:
        self._close()
        action()

    def _close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.destroy()
        if self._on_close is not None:
            self._on_close()


class InitWizardDialog(ctk.CTkToplevel):
    """知识库同步初始化向导：选择目标知识库 + 添加一个或多个本地目录 -> 差异预览 -> 确认建库。"""

    def __init__(
        self,
        parent: tk.Misc,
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

        self.title("IMA Sync — 知识库初始化与多目录配置向导")
        self.geometry("840x680")
        self.minsize(760, 600)
        self.configure(fg_color=self._palette.bg)
        self.transient(parent)
        self.grab_set()
        _apply_dialog_titlebar_theme(self, dark=(self._palette.mode == "dark"))
        self.after(50, self.lift)

        p = self._palette
        root = ctk.CTkFrame(self, fg_color=p.bg)
        root.pack(fill=tk.BOTH, expand=True, padx=20, pady=18)

        # 底部按钮固定在底端，确保任何 DPI 缩放下永远可见
        bottom = ctk.CTkFrame(root, fg_color="transparent")
        bottom.pack(side=tk.BOTTOM, fill=tk.X, pady=(14, 0))

        ctk.CTkButton(
            bottom,
            text="取消",
            width=96,
            height=36,
            corner_radius=10,
            fg_color=p.btn_bg,
            hover_color=p.btn_hover,
            text_color=p.btn_fg,
            border_width=1,
            border_color=p.btn_border,
            command=self.destroy,
        ).pack(side=tk.RIGHT, padx=(10, 0))

        self._apply_btn = ctk.CTkButton(
            bottom,
            text="确认并建立初始对应关系",
            width=196,
            height=36,
            corner_radius=10,
            fg_color=p.cta_bg,
            hover_color=p.cta_hover,
            text_color=p.cta_fg,
            font=("Microsoft YaHei UI", 12, "bold"),
            state=tk.DISABLED,
            command=self._apply_plan,
        )
        self._apply_btn.pack(side=tk.RIGHT)

        # 步骤 1 卡片：选择知识库 + 绑定多个本地目录
        step1 = ctk.CTkFrame(
            root,
            fg_color=p.card_bg,
            corner_radius=14,
            border_width=1,
            border_color=p.card_border,
        )
        step1.pack(fill=tk.X, pady=(0, 12))

        ctk.CTkLabel(
            step1,
            text="步骤 1：选择目标 IMA 知识库，并添加一个或多个本地同步目录",
            font=("Microsoft YaHei UI", 13, "bold"),
            text_color=p.text_primary,
        ).pack(anchor=tk.W, padx=16, pady=(14, 8))

        r_kb = ctk.CTkFrame(step1, fg_color="transparent")
        r_kb.pack(fill=tk.X, padx=16, pady=(0, 10))
        ctk.CTkLabel(r_kb, text="目标知识库", width=88, anchor=tk.W, text_color=p.text_secondary).pack(side=tk.LEFT)
        self._kb_var = tk.StringVar(value="正在加载...")
        self._kb_menu = ctk.CTkOptionMenu(
            r_kb,
            variable=self._kb_var,
            values=["正在加载..."],
            fg_color=p.input_bg,
            button_color=p.nav_selected,
            button_hover_color=p.btn_hover,
            text_color=p.text_primary,
            height=34,
            corner_radius=8,
            command=self._on_kb_selected,
        )
        self._kb_menu.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=8)
        ctk.CTkButton(
            r_kb,
            text="刷新列表",
            width=86,
            height=34,
            corner_radius=8,
            fg_color=p.btn_bg,
            hover_color=p.btn_hover,
            text_color=p.btn_fg,
            border_width=1,
            border_color=p.btn_border,
            command=self._load_kbs_async,
        ).pack(side=tk.LEFT)

        # 多本地目录列表区
        dir_hdr = ctk.CTkFrame(step1, fg_color="transparent")
        dir_hdr.pack(fill=tk.X, padx=16, pady=(0, 6))
        ctk.CTkLabel(
            dir_hdr,
            text="已绑定的本地目录（可添加多个目录同步到同一个知识库）：",
            text_color=p.text_secondary,
            font=("Microsoft YaHei UI", 12),
        ).pack(side=tk.LEFT)
        ctk.CTkButton(
            dir_hdr,
            text="+ 添加本地目录",
            width=120,
            height=30,
            corner_radius=8,
            fg_color=p.btn_bg,
            hover_color=p.btn_hover,
            text_color=p.btn_fg,
            border_width=1,
            border_color=p.btn_border,
            command=self._add_dir,
        ).pack(side=tk.RIGHT)
        ctk.CTkButton(
            dir_hdr,
            text="移除选中",
            width=84,
            height=30,
            corner_radius=8,
            fg_color=p.btn_bg,
            hover_color=p.btn_hover,
            text_color=p.text_secondary,
            border_width=1,
            border_color=p.btn_border,
            command=self._remove_selected_dir,
        ).pack(side=tk.RIGHT, padx=(0, 8))

        list_wrap = ctk.CTkFrame(
            step1,
            fg_color=p.input_bg,
            corner_radius=10,
            border_width=1,
            border_color=p.input_border,
        )
        list_wrap.pack(fill=tk.X, padx=16, pady=(0, 10))
        self._dir_listbox = tk.Listbox(
            list_wrap,
            height=4,
            bg=p.input_bg,
            fg=p.text_primary,
            selectbackground=p.nav_selected,
            selectforeground=p.text_primary,
            borderwidth=0,
            highlightthickness=0,
            font=("Consolas", 10),
        )
        self._dir_listbox.pack(fill=tk.X, padx=8, pady=6)
        self._refresh_dir_listbox()

        scan_row = ctk.CTkFrame(step1, fg_color="transparent")
        scan_row.pack(fill=tk.X, padx=16, pady=(0, 14))
        ctk.CTkButton(
            scan_row,
            text="扫描所选本地目录并生成初始化计划",
            height=34,
            corner_radius=9,
            fg_color=p.cta_bg,
            hover_color=p.cta_hover,
            text_color=p.cta_fg,
            font=("Microsoft YaHei UI", 12, "bold"),
            command=self._build_plan_async,
        ).pack(side=tk.RIGHT)

        # 步骤 2 卡片：差异预览
        step2 = ctk.CTkFrame(
            root,
            fg_color=p.card_bg,
            corner_radius=14,
            border_width=1,
            border_color=p.card_border,
        )
        step2.pack(fill=tk.BOTH, expand=True)

        ctk.CTkLabel(
            step2,
            text="步骤 2：双方差异预览（初始化期间严禁自动删除 IMA 现有文件）",
            font=("Microsoft YaHei UI", 13, "bold"),
            text_color=p.text_primary,
        ).pack(anchor=tk.W, padx=16, pady=(14, 4))

        self._summary_var = tk.StringVar(value="请选择目标知识库并添加至少一个本地目录，然后点击「扫描所选本地目录并生成初始化计划」。")
        ctk.CTkLabel(
            step2,
            textvariable=self._summary_var,
            text_color=p.accent_green,
            font=("Microsoft YaHei UI", 12),
            anchor=tk.W,
            justify=tk.LEFT,
        ).pack(fill=tk.X, padx=16, pady=(0, 8))

        self._preview_text = ctk.CTkTextbox(
            step2,
            fg_color=p.input_bg,
            border_width=1,
            border_color=p.input_border,
            text_color=p.text_primary,
            corner_radius=10,
            font=("Microsoft YaHei UI", 12),
        )
        self._preview_text.pack(fill=tk.BOTH, expand=True, padx=16, pady=(0, 10))
        self._preview_text.configure(state=tk.DISABLED)

        self._trust_matched_var = tk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            step2,
            text="将同目录同名且唯一匹配的现有文件直接关联为「已同步」（取消则标记待人工核对）",
            variable=self._trust_matched_var,
            text_color=p.text_secondary,
            font=("Microsoft YaHei UI", 12),
        ).pack(anchor=tk.W, padx=16, pady=(0, 12))

        self._load_kbs_async()

    def _refresh_dir_listbox(self) -> None:
        self._dir_listbox.delete(0, tk.END)
        for d in self._selected_dirs:
            self._dir_listbox.insert(tk.END, d)

    def _add_dir(self) -> None:
        chosen = filedialog.askdirectory(title="添加本地同步目录", parent=self)
        if not chosen:
            return
        norm = str(Path(chosen).resolve())
        if all(d.lower() != norm.lower() for d in self._selected_dirs):
            self._selected_dirs.append(norm)
            self._refresh_dir_listbox()

    def _remove_selected_dir(self) -> None:
        sel = self._dir_listbox.curselection()
        if not sel:
            return
        idx = int(sel[0])
        if 0 <= idx < len(self._selected_dirs):
            self._selected_dirs.pop(idx)
            self._refresh_dir_listbox()

    def _on_kb_selected(self, _value: str) -> None:
        kb = self._selected_kb()
        if kb is None:
            return
        # 若该知识库之前已有绑定目录，且当前列表为空，自动回填便于继续追加目录
        existing = self._controller.config.get_task(kb["id"])
        if existing and existing.local_dirs and not self._selected_dirs:
            self._selected_dirs = list(existing.local_dirs)
            self._refresh_dir_listbox()

    def _set_preview(self, text: str) -> None:
        self._preview_text.configure(state=tk.NORMAL)
        self._preview_text.delete("1.0", tk.END)
        self._preview_text.insert(tk.END, text)
        self._preview_text.configure(state=tk.DISABLED)

    def _load_kbs_async(self) -> None:
        self._summary_var.set("正在从 IMA OpenAPI 拉取知识库列表...")

        def worker() -> None:
            try:
                kbs = self._controller.fetch_knowledge_bases()
                self.after(0, lambda data=kbs: self._on_kbs_loaded(data))
            except Exception as exc:
                err_msg = f"拉取知识库失败：{exc}"
                self.after(0, lambda m=err_msg: self._summary_var.set(m))

        threading.Thread(target=worker, daemon=True).start()

    def _on_kbs_loaded(self, kbs: List[Dict[str, str]]) -> None:
        self._kbs = kbs
        labels = [f"{kb['name']}  ({kb['id']})" for kb in kbs]
        if labels:
            self._kb_menu.configure(values=labels)
            default_idx = 0
            if self._preset_kb_id:
                default_idx = next((i for i, kb in enumerate(kbs) if kb["id"] == self._preset_kb_id), 0)
            else:
                default_idx = next((i for i, kb in enumerate(kbs) if kb["name"] == "NormSync_Test"), 0)
            self._kb_var.set(labels[default_idx])
            self._on_kb_selected(labels[default_idx])
        else:
            self._kb_menu.configure(values=["无可用知识库"])
            self._kb_var.set("无可用知识库")
        self._summary_var.set(f"已加载 {len(kbs)} 个可用知识库，请添加本地目录后点击扫描。")

    def _selected_kb(self) -> Optional[Dict[str, str]]:
        cur = self._kb_var.get()
        for kb in self._kbs:
            if cur == f"{kb['name']}  ({kb['id']})":
                return kb
        return None

    def _build_plan_async(self) -> None:
        kb = self._selected_kb()
        if kb is None:
            messagebox.showwarning("提示", "请先选择目标 IMA 知识库。", parent=self)
            return
        valid_dirs = [Path(d) for d in self._selected_dirs if Path(d).is_dir()]
        if not valid_dirs:
            messagebox.showwarning("提示", "请先添加至少一个有效的本地目录。", parent=self)
            return

        self._summary_var.set(f"正在扫描 {len(valid_dirs)} 个本地目录并读取 IMA 知识库清单，请稍候...")
        self._apply_btn.configure(state=tk.DISABLED)

        def worker() -> None:
            try:
                plan = self._controller.build_initial_plan(
                    local_dirs=valid_dirs,
                    ima_kb_id=kb["id"],
                    ima_kb_name=kb["name"],
                )
                self.after(0, lambda p=plan: self._on_plan_ready(p))
            except Exception as exc:
                err_msg = f"扫描失败：{exc}"
                self.after(0, lambda m=err_msg: self._summary_var.set(m))

        threading.Thread(target=worker, daemon=True).start()

    def _on_plan_ready(self, plan: InitialSyncPlan) -> None:
        self._plan = plan
        self._summary_var.set(
            f"{len(plan.local_dirs)} 个本地目录共 {len(plan.local_files)} 个文件 | "
            f"IMA 现有 {len(plan.remote_files)} 个 | 已匹配 {len(plan.matched_pairs)} | "
            f"待上传 {len(plan.to_upload)} | 冲突 {len(plan.name_conflicts)} | IMA 独有（保留）{len(plan.remote_only)}"
        )

        lines: List[str] = []
        lines.append(f"【目标知识库】{plan.ima_kb_name} ({plan.ima_kb_id})")
        lines.append("【绑定的本地目录】")
        for d in plan.local_dirs:
            lines.append(f"  • {d}")

        lines.append(f"\n【待上传新增文件 ({len(plan.to_upload)})】")
        for f in plan.to_upload[:50]:
            lines.append(f"  + {f.rel_path}")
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

        self._set_preview("\n".join(lines))
        self._apply_btn.configure(state=tk.NORMAL)

    def _apply_plan(self) -> None:
        if self._plan is None:
            return
        res = self._controller.apply_initial_plan(
            self._plan,
            trust_matched_as_synced=self._trust_matched_var.get(),
        )
        messagebox.showinfo(
            "初始化完成",
            f"已为「{self._plan.ima_kb_name}」建立 {len(self._plan.local_dirs)} 个本地目录的同步关系：\n"
            f"- 已关联现有文件：{res['linked']}\n"
            f"- 加入待上传队列：{res['to_upload']}\n"
            f"- 标记冲突待处理：{res['conflicts']}\n"
            f"- IMA 独有文件保留：{res['remote_only_preserved']}（零删除）",
            parent=self,
        )
        self._on_completed()
        self.destroy()
