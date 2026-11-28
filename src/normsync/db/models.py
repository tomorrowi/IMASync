"""NormSync 核心数据模型与状态枚举定义。"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class SyncStatus(str, Enum):
    """文件同步状态机（严格对应项目任务书第五节状态定义）。"""

    NEW_PENDING = "NEW_PENDING"               # 新增待同步
    CONTENT_CHANGED = "CONTENT_CHANGED"       # 内容变化待更新
    RENAMED = "RENAMED"                       # 名称变化待更新
    MOVED = "MOVED"                           # 目录变化待更新
    DELETE_CANDIDATE = "DELETE_CANDIDATE"     # 待删除（受删除保护与宽限期约束）
    SYNCING = "SYNCING"                       # 同步中（重启时自动恢复）
    SYNCED = "SYNCED"                         # 已同步
    FAILED = "FAILED"                         # 同步失败（可重试）
    MANUAL_REQUIRED = "MANUAL_REQUIRED"       # 待人工确认/处理（如 API 未支持的操作或冲突）
    IGNORED = "IGNORED"                       # 用户主动忽略（不再提示或上传）
    DELETED = "DELETED"                       # 已确认删除（归档记录，保留审计线索）


@dataclass
class FileRecord:
    """SQLite `sync_files` 表对应的文件同步状态记录。"""

    file_uid: str
    local_abs_path: str
    rel_path: str
    rel_dir: str
    file_name: str
    file_size: int
    mtime_ns: int
    ntfs_file_index: int
    sha256: str
    ima_kb_id: str = ""
    ima_folder_id: str = ""
    ima_media_id: str = ""
    ima_remote_name: str = ""
    sync_status: SyncStatus = SyncStatus.NEW_PENDING
    pending_action: str = ""          # 对人工/后续操作的清晰描述，如 "需在 IMA 中重命名为 XXX"
    last_sync_at: Optional[str] = None
    retry_count: int = 0
    last_error: str = ""
    delete_grace_until: Optional[str] = None
    updated_at: str = ""


@dataclass
class FolderRecord:
    """SQLite `sync_folders` 表对应的目录映射记录。"""

    rel_dir_path: str
    ima_kb_id: str
    ima_folder_id: str = ""
    parent_folder_id: str = ""
    status: str = "PENDING"
    updated_at: str = ""


@dataclass
class SyncLogEntry:
    """SQLite `sync_logs` 表对应的同步审计日志记录。"""

    created_at: str
    file_uid: str
    file_name: str
    action: str
    result: str
    detail: str = ""
    kb_id: str = ""
    id: Optional[int] = None


@dataclass
class SyncStats:
    """供状态面板展示的统计摘要。"""

    total_tracked: int = 0
    synced: int = 0
    pending: int = 0
    failed: int = 0
    manual_required: int = 0
    delete_candidates: int = 0
    extra: dict = field(default_factory=dict)
