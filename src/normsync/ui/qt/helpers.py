"""Qt 界面共用的文案格式化、状态配色映射与分页常量。"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Dict, List, Optional, Sequence, Tuple

from normsync.db.models import SyncStatus
from normsync.ui.controller import (
    FILE_FILTER_ALL,
    FILE_FILTER_FAILED,
    FILE_FILTER_IGNORED,
    FILE_FILTER_MANUAL_DEL,
    FILE_FILTER_PENDING,
    FILE_FILTER_REMOTE_ONLY,
    FILE_FILTER_SYNCED,
    FILE_FILTER_UNSUPPORTED,
)
from normsync.ui.theme import ThemePalette

NAV_TABS: List[str] = ["概览", "知识库", "同步", "设置"]

SETTINGS_SUBTABS: List[Tuple[str, str]] = [
    ("general", "通用与外观"),
    ("sync", "同步与安全"),
    ("credentials", "IMA 凭证"),
    ("logs", "运行日志"),
    ("about", "关于"),
]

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

OPTIONAL_FILE_FILTERS = {
    FILE_FILTER_PENDING,
    FILE_FILTER_MANUAL_DEL,
    FILE_FILTER_FAILED,
    FILE_FILTER_IGNORED,
    FILE_FILTER_UNSUPPORTED,
    FILE_FILTER_REMOTE_ONLY,
}

MAX_INLINE_KB_PILLS = 4
FILES_PAGE_SIZE = 40
SETTINGS_LOGS_PAGE_SIZE = 15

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


def classify_log_level(result: str) -> str:
    upper = str(result or "").strip().upper()
    if upper in ("FAILED", "ERROR"):
        return LOG_LEVEL_ERROR
    if upper in ("SKIPPED", "MANUAL_REQUIRED", "PENDING_CONFIRM", "MANUAL"):
        return LOG_LEVEL_WARN
    return LOG_LEVEL_INFO


def format_file_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    if size_bytes < 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f} MB"
    return f"{size_bytes / (1024 * 1024 * 1024):.2f} GB"


def format_local_time(iso_str: Optional[str], *, short: bool = False) -> str:
    if not iso_str or iso_str in ("-", "尚未同步"):
        return iso_str or "-"
    try:
        dt = datetime.strptime(iso_str, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        local_dt = dt.astimezone()
        return local_dt.strftime("%m/%d %H:%M:%S" if short else "%Y/%m/%d %H:%M:%S")
    except ValueError:
        return iso_str


def format_mtime_ns(mtime_ns: int) -> str:
    if mtime_ns <= 0:
        return "-"
    try:
        dt = datetime.fromtimestamp(mtime_ns / 1_000_000_000)
        return dt.strftime("%Y/%m/%d %H:%M:%S")
    except Exception:
        return "-"


def display_width(text: str) -> int:
    return sum(2 if ord(ch) > 127 else 1 for ch in text)


def truncate_display_text(text: str, max_cols: int = 18) -> str:
    if display_width(text) <= max_cols:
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


def format_dirs_summary(dirs: Sequence[str], max_line_cols: int = 76) -> str:
    if not dirs:
        return "未绑定目录（点击进入添加）"
    if len(dirs) == 1:
        return dirs[0]
    if len(dirs) == 2:
        single = f"{dirs[0]}   |   {dirs[1]}"
        if display_width(single) <= max_line_cols:
            return single
        return f"{dirs[0]}\n{dirs[1]}"
    single = f"{dirs[0]}   |   {dirs[1]}   等 {len(dirs)} 个目录"
    if display_width(single) <= max_line_cols:
        return single
    return f"{dirs[0]}\n{dirs[1]}   （共 {len(dirs)} 个目录）"


def status_badge_spec(p: ThemePalette, state: str) -> Tuple[str, str, str, str]:
    if state == "运行监控中":
        return ("● 监控中", p.pill_green_bg, p.pill_green_border, p.pill_green_fg)
    if state == "已暂停":
        return ("● 已暂停", p.pill_amber_bg, p.pill_amber_border, p.pill_amber_fg)
    if state == "已停用":
        return ("● 已停用", p.pill_muted_bg, p.pill_muted_border, p.pill_muted_fg)
    return ("● 未监控", p.pill_muted_bg, p.pill_muted_border, p.pill_muted_fg)


def file_status_pill_spec(p: ThemePalette, status: SyncStatus) -> Tuple[str, str, str, str]:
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


def log_level_pill_spec(p: ThemePalette, level: str) -> Tuple[str, str, str, str]:
    if level == LOG_LEVEL_ERROR:
        return ("Error", p.pill_red_bg, p.pill_red_border, p.pill_red_fg)
    if level == LOG_LEVEL_WARN:
        return ("Warn", p.pill_amber_bg, p.pill_amber_border, p.pill_amber_fg)
    return ("Info", p.pill_green_bg, p.pill_green_border, p.pill_green_fg)
