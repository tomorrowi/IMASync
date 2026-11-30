"""SQLite（WAL 模式）同步状态仓储层（支持多知识库隔离存储与自动表结构迁移）。

负责持久化文件映射、目录映射、审计日志与系统元数据（如各知识库初始化状态），
支持崩溃恢复与线程安全访问。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import threading
from typing import Dict, List, Optional

from normsync.db.models import FileRecord, FolderRecord, SyncLogEntry, SyncStats, SyncStatus
from normsync.logging_utils import redact_text


def utc_now_iso() -> str:
    """返回统一 UTC ISO-8601 时间戳字符串。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sync_files (
    file_uid TEXT PRIMARY KEY,
    local_abs_path TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    rel_dir TEXT NOT NULL,
    file_name TEXT NOT NULL,
    file_size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    ntfs_file_index INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    ima_kb_id TEXT NOT NULL DEFAULT '',
    ima_folder_id TEXT NOT NULL DEFAULT '',
    ima_media_id TEXT NOT NULL DEFAULT '',
    ima_remote_name TEXT NOT NULL DEFAULT '',
    sync_status TEXT NOT NULL,
    pending_action TEXT NOT NULL DEFAULT '',
    last_sync_at TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    delete_grace_until TEXT,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sync_files_rel_path ON sync_files(rel_path);
CREATE INDEX IF NOT EXISTS idx_sync_files_sha256 ON sync_files(sha256);
CREATE INDEX IF NOT EXISTS idx_sync_files_status ON sync_files(sync_status);
CREATE INDEX IF NOT EXISTS idx_sync_files_media_id ON sync_files(ima_media_id);
CREATE INDEX IF NOT EXISTS idx_sync_files_kb_id ON sync_files(ima_kb_id);

CREATE TABLE IF NOT EXISTS sync_folders (
    ima_kb_id TEXT NOT NULL,
    rel_dir_path TEXT NOT NULL,
    ima_folder_id TEXT NOT NULL DEFAULT '',
    parent_folder_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'PENDING',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (ima_kb_id, rel_dir_path)
);

CREATE TABLE IF NOT EXISTS sync_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    kb_id TEXT NOT NULL DEFAULT '',
    file_uid TEXT NOT NULL DEFAULT '',
    file_name TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    result TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_sync_logs_created_at ON sync_logs(created_at DESC);

CREATE TABLE IF NOT EXISTS sync_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


class SyncRepository:
    """线程安全的 SQLite 状态数据库访问类（支持按知识库 ID 隔离或全库聚合）。"""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._closed = False
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.executescript(SCHEMA_SQL)
            self._migrate_schema()
            self._conn.commit()

    def _migrate_schema(self) -> None:
        """无损迁移旧版单知识库数据库结构至多知识库结构。"""
        # 1. sync_logs 补充 kb_id 列
        log_cols = {
            r["name"] for r in self._conn.execute("PRAGMA table_info(sync_logs)").fetchall()
        }
        if "kb_id" not in log_cols:
            self._conn.execute("ALTER TABLE sync_logs ADD COLUMN kb_id TEXT NOT NULL DEFAULT ''")

        # 2. 若旧版 sync_folders 主键仅为 rel_dir_path，则迁移为复合主键 (ima_kb_id, rel_dir_path)
        folder_info = self._conn.execute("PRAGMA table_info(sync_folders)").fetchall()
        pk_cols = [r["name"] for r in folder_info if int(r["pk"]) > 0]
        if pk_cols == ["rel_dir_path"]:
            self._conn.executescript(
                """
                CREATE TABLE sync_folders_new (
                    ima_kb_id TEXT NOT NULL,
                    rel_dir_path TEXT NOT NULL,
                    ima_folder_id TEXT NOT NULL DEFAULT '',
                    parent_folder_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (ima_kb_id, rel_dir_path)
                );
                INSERT OR REPLACE INTO sync_folders_new
                    (ima_kb_id, rel_dir_path, ima_folder_id, parent_folder_id, status, updated_at)
                SELECT ima_kb_id, rel_dir_path, ima_folder_id, parent_folder_id, status, updated_at
                FROM sync_folders;
                DROP TABLE sync_folders;
                ALTER TABLE sync_folders_new RENAME TO sync_folders;
                """
            )

        # 3. 回填多知识库初始化标记：修复旧版单库初始化后新增第二个知识库时，
        #    旧知识库因 legacy `ima_kb_id` 被覆盖而丢失 `initialized:<kb_id>` 导致删除检测被静默拦截的问题。
        init_row = self._conn.execute(
            "SELECT value FROM sync_meta WHERE key = 'initialized'"
        ).fetchone()
        if init_row and str(init_row["value"]) == "true":
            now = utc_now_iso()
            existing_kb_ids: set[str] = set()
            legacy_kb_row = self._conn.execute(
                "SELECT value FROM sync_meta WHERE key = 'ima_kb_id'"
            ).fetchone()
            if legacy_kb_row and str(legacy_kb_row["value"]).strip():
                existing_kb_ids.add(str(legacy_kb_row["value"]).strip())
            for r in self._conn.execute(
                "SELECT DISTINCT ima_kb_id FROM sync_files WHERE ima_kb_id != '' AND sync_status = ?",
                (SyncStatus.SYNCED.value,),
            ).fetchall():
                existing_kb_ids.add(str(r["ima_kb_id"]).strip())
            for r in self._conn.execute(
                "SELECT key FROM sync_meta WHERE key LIKE 'last_sync_at:%'"
            ).fetchall():
                kid = str(r["key"]).split("last_sync_at:", 1)[1].strip()
                if kid:
                    existing_kb_ids.add(kid)
            for kid in existing_kb_ids:
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO sync_meta (key, value, updated_at)
                    VALUES (?, 'true', ?)
                    """,
                    (f"initialized:{kid}", now),
                )

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._conn.close()

    # ------------------------------------------------------------------
    # sync_meta 键值存储（支持按知识库隔离及旧键回退）
    # ------------------------------------------------------------------
    def get_meta(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM sync_meta WHERE key = ?", (key,)
            ).fetchone()
            return str(row["value"]) if row else default

    def set_meta(self, key: str, value: str) -> None:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO sync_meta (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, value, now),
            )
            self._conn.commit()

    def is_kb_initialized(self, kb_id: str) -> bool:
        if kb_id:
            per_kb = self.get_meta(f"initialized:{kb_id}", "")
            if per_kb:
                return per_kb == "true"
            # 兼容旧版单库 meta 键
            legacy_kb = self.get_meta("ima_kb_id", "")
            if legacy_kb == kb_id or not legacy_kb:
                return self.get_meta("initialized", "false") == "true"
            return False
        return self.get_meta("initialized", "false") == "true"

    def set_kb_initialized(self, kb_id: str, initialized: bool = True) -> None:
        val = "true" if initialized else "false"
        if kb_id:
            self.set_meta(f"initialized:{kb_id}", val)
        self.set_meta("initialized", val)

    def get_kb_last_sync(self, kb_id: Optional[str] = None) -> str:
        if kb_id:
            val = self.get_meta(f"last_sync_at:{kb_id}", "")
            if val:
                return val
            legacy_kb = self.get_meta("ima_kb_id", "")
            if legacy_kb == kb_id:
                return self.get_meta("last_sync_at", "尚未同步")
            return "尚未同步"
        return self.get_meta("last_sync_at", "尚未同步")

    def set_kb_last_sync(self, kb_id: str, timestamp: Optional[str] = None) -> None:
        ts = timestamp or utc_now_iso()
        if kb_id:
            self.set_meta(f"last_sync_at:{kb_id}", ts)
        self.set_meta("last_sync_at", ts)

    # ------------------------------------------------------------------
    # sync_files CRUD
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_file(row: sqlite3.Row) -> FileRecord:
        return FileRecord(
            file_uid=row["file_uid"],
            local_abs_path=row["local_abs_path"],
            rel_path=row["rel_path"],
            rel_dir=row["rel_dir"],
            file_name=row["file_name"],
            file_size=int(row["file_size"]),
            mtime_ns=int(row["mtime_ns"]),
            ntfs_file_index=int(row["ntfs_file_index"]),
            sha256=row["sha256"],
            ima_kb_id=row["ima_kb_id"],
            ima_folder_id=row["ima_folder_id"],
            ima_media_id=row["ima_media_id"],
            ima_remote_name=row["ima_remote_name"],
            sync_status=SyncStatus(row["sync_status"]),
            pending_action=row["pending_action"],
            last_sync_at=row["last_sync_at"],
            retry_count=int(row["retry_count"]),
            last_error=row["last_error"],
            delete_grace_until=row["delete_grace_until"],
            updated_at=row["updated_at"],
        )

    def upsert_file(self, rec: FileRecord) -> None:
        now = utc_now_iso()
        rec.updated_at = now
        safe_error = redact_text(rec.last_error)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO sync_files (
                    file_uid, local_abs_path, rel_path, rel_dir, file_name,
                    file_size, mtime_ns, ntfs_file_index, sha256,
                    ima_kb_id, ima_folder_id, ima_media_id, ima_remote_name,
                    sync_status, pending_action, last_sync_at, retry_count,
                    last_error, delete_grace_until, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(file_uid) DO UPDATE SET
                    local_abs_path = excluded.local_abs_path,
                    rel_path = excluded.rel_path,
                    rel_dir = excluded.rel_dir,
                    file_name = excluded.file_name,
                    file_size = excluded.file_size,
                    mtime_ns = excluded.mtime_ns,
                    ntfs_file_index = excluded.ntfs_file_index,
                    sha256 = excluded.sha256,
                    ima_kb_id = excluded.ima_kb_id,
                    ima_folder_id = excluded.ima_folder_id,
                    ima_media_id = excluded.ima_media_id,
                    ima_remote_name = excluded.ima_remote_name,
                    sync_status = excluded.sync_status,
                    pending_action = excluded.pending_action,
                    last_sync_at = excluded.last_sync_at,
                    retry_count = excluded.retry_count,
                    last_error = excluded.last_error,
                    delete_grace_until = excluded.delete_grace_until,
                    updated_at = excluded.updated_at
                """,
                (
                    rec.file_uid,
                    rec.local_abs_path,
                    rec.rel_path,
                    rec.rel_dir,
                    rec.file_name,
                    rec.file_size,
                    rec.mtime_ns,
                    rec.ntfs_file_index,
                    rec.sha256,
                    rec.ima_kb_id,
                    rec.ima_folder_id,
                    rec.ima_media_id,
                    rec.ima_remote_name,
                    rec.sync_status.value,
                    rec.pending_action,
                    rec.last_sync_at,
                    rec.retry_count,
                    safe_error,
                    rec.delete_grace_until,
                    now,
                ),
            )
            self._conn.commit()

    def get_file(self, file_uid: str) -> Optional[FileRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sync_files WHERE file_uid = ?", (file_uid,)
            ).fetchone()
            return self._row_to_file(row) if row else None

    def list_active_files(self, kb_id: Optional[str] = None) -> List[FileRecord]:
        """返回指定知识库（或全部知识库）未归档删除的跟踪文件。"""
        with self._lock:
            if kb_id:
                rows = self._conn.execute(
                    "SELECT * FROM sync_files WHERE sync_status != ? AND ima_kb_id = ? ORDER BY rel_path",
                    (SyncStatus.DELETED.value, kb_id),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM sync_files WHERE sync_status != ? ORDER BY ima_kb_id, rel_path",
                    (SyncStatus.DELETED.value,),
                ).fetchall()
            return [self._row_to_file(r) for r in rows]

    def list_files_by_status(
        self,
        *statuses: SyncStatus,
        kb_id: Optional[str] = None,
    ) -> List[FileRecord]:
        if not statuses:
            return []
        placeholders = ",".join("?" for _ in statuses)
        values = [s.value for s in statuses]
        with self._lock:
            if kb_id:
                rows = self._conn.execute(
                    f"SELECT * FROM sync_files WHERE sync_status IN ({placeholders}) AND ima_kb_id = ? ORDER BY rel_path",
                    values + [kb_id],
                ).fetchall()
            else:
                rows = self._conn.execute(
                    f"SELECT * FROM sync_files WHERE sync_status IN ({placeholders}) ORDER BY ima_kb_id, rel_path",
                    values,
                ).fetchall()
            return [self._row_to_file(r) for r in rows]

    def purge_unsupported_unsynced_files(
        self,
        supported_extensions: tuple[str, ...],
        kb_id: Optional[str] = None,
    ) -> int:
        """清理历史残留的、从未上传过（ima_media_id 为空）且扩展名不受 IMA 支持的记录。

        避免开启自动跳过 DWG/ZIP 等不支持格式后，旧数据库残留记录继续留在待处理清单或被误判为本地删除。
        绝不触碰任何已同步到 IMA 云端（ima_media_id 非空）的记录。
        """
        allowed = tuple(ext.lower() for ext in supported_extensions)
        with self._lock:
            if kb_id:
                rows = self._conn.execute(
                    "SELECT file_uid, file_name FROM sync_files WHERE ima_media_id = '' AND ima_kb_id = ?",
                    (kb_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT file_uid, file_name FROM sync_files WHERE ima_media_id = ''",
                ).fetchall()
            to_remove = [
                row["file_uid"]
                for row in rows
                if not str(row["file_name"] or "").lower().endswith(allowed)
            ]
            if not to_remove:
                return 0
            placeholders = ",".join("?" for _ in to_remove)
            cur = self._conn.execute(
                f"DELETE FROM sync_files WHERE file_uid IN ({placeholders})",
                to_remove,
            )
            self._conn.commit()
            return cur.rowcount

    def recover_interrupted_syncing(self, kb_id: Optional[str] = None) -> int:
        """程序异常退出后重启时，将残留的 SYNCING 状态安全恢复为 NEW_PENDING/FAILED。"""
        now = utc_now_iso()
        with self._lock:
            if kb_id:
                cur = self._conn.execute(
                    """
                    UPDATE sync_files
                    SET sync_status = CASE WHEN ima_media_id = '' THEN ? ELSE ? END,
                        last_error = '上次同步中断，已自动恢复待重试',
                        updated_at = ?
                    WHERE sync_status = ? AND ima_kb_id = ?
                    """,
                    (
                        SyncStatus.NEW_PENDING.value,
                        SyncStatus.FAILED.value,
                        now,
                        SyncStatus.SYNCING.value,
                        kb_id,
                    ),
                )
            else:
                cur = self._conn.execute(
                    """
                    UPDATE sync_files
                    SET sync_status = CASE WHEN ima_media_id = '' THEN ? ELSE ? END,
                        last_error = '上次同步中断，已自动恢复待重试',
                        updated_at = ?
                    WHERE sync_status = ?
                    """,
                    (
                        SyncStatus.NEW_PENDING.value,
                        SyncStatus.FAILED.value,
                        now,
                        SyncStatus.SYNCING.value,
                    ),
                )
            self._conn.commit()
            return cur.rowcount

    def get_stats(self, kb_id: Optional[str] = None) -> SyncStats:
        with self._lock:
            if kb_id:
                rows = self._conn.execute(
                    "SELECT sync_status, COUNT(*) AS cnt FROM sync_files WHERE sync_status != ? AND ima_kb_id = ? GROUP BY sync_status",
                    (SyncStatus.DELETED.value, kb_id),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT sync_status, COUNT(*) AS cnt FROM sync_files WHERE sync_status != ? GROUP BY sync_status",
                    (SyncStatus.DELETED.value,),
                ).fetchall()
        counts: Dict[str, int] = {r["sync_status"]: int(r["cnt"]) for r in rows}
        pending = (
            counts.get(SyncStatus.NEW_PENDING.value, 0)
            + counts.get(SyncStatus.CONTENT_CHANGED.value, 0)
            + counts.get(SyncStatus.RENAMED.value, 0)
            + counts.get(SyncStatus.MOVED.value, 0)
            + counts.get(SyncStatus.SYNCING.value, 0)
        )
        return SyncStats(
            total_tracked=sum(
                cnt for status_key, cnt in counts.items() if status_key != SyncStatus.IGNORED.value
            ),
            synced=counts.get(SyncStatus.SYNCED.value, 0),
            pending=pending,
            failed=counts.get(SyncStatus.FAILED.value, 0),
            manual_required=counts.get(SyncStatus.MANUAL_REQUIRED.value, 0),
            delete_candidates=counts.get(SyncStatus.DELETE_CANDIDATE.value, 0),
            extra=counts,
        )

    # ------------------------------------------------------------------
    # sync_folders CRUD
    # ------------------------------------------------------------------
    def upsert_folder(self, folder: FolderRecord) -> None:
        now = utc_now_iso()
        folder.updated_at = now
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO sync_folders (ima_kb_id, rel_dir_path, ima_folder_id, parent_folder_id, status, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(ima_kb_id, rel_dir_path) DO UPDATE SET
                    ima_folder_id = excluded.ima_folder_id,
                    parent_folder_id = excluded.parent_folder_id,
                    status = excluded.status,
                    updated_at = excluded.updated_at
                """,
                (
                    folder.ima_kb_id,
                    folder.rel_dir_path,
                    folder.ima_folder_id,
                    folder.parent_folder_id,
                    folder.status,
                    now,
                ),
            )
            self._conn.commit()

    def list_folders(self, kb_id: Optional[str] = None) -> List[FolderRecord]:
        with self._lock:
            if kb_id:
                rows = self._conn.execute(
                    "SELECT * FROM sync_folders WHERE ima_kb_id = ? ORDER BY rel_dir_path",
                    (kb_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM sync_folders ORDER BY ima_kb_id, rel_dir_path"
                ).fetchall()
            return [
                FolderRecord(
                    rel_dir_path=r["rel_dir_path"],
                    ima_kb_id=r["ima_kb_id"],
                    ima_folder_id=r["ima_folder_id"],
                    parent_folder_id=r["parent_folder_id"],
                    status=r["status"],
                    updated_at=r["updated_at"],
                )
                for r in rows
            ]

    def delete_folder(self, kb_id: str, rel_dir_path: str) -> bool:
        """从 `sync_folders` 移除已删除的目录映射记录。"""
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM sync_folders WHERE ima_kb_id = ? AND rel_dir_path = ?",
                (kb_id, rel_dir_path),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def rename_folder_prefix(self, kb_id: str, old_prefix: str, new_prefix: str) -> int:
        """整目录改名时，将 `sync_folders` 中该目录及其所有子目录的 `rel_dir_path` 原子改写为新前缀。"""
        old_clean = old_prefix.strip("/")
        new_clean = new_prefix.strip("/")
        if not old_clean or not new_clean or old_clean == new_clean:
            return 0
        now = utc_now_iso()
        updated = 0
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM sync_folders WHERE ima_kb_id = ?",
                (kb_id,),
            ).fetchall()
            for r in rows:
                path = str(r["rel_dir_path"] or "")
                if path == old_clean:
                    target = new_clean
                elif path.startswith(old_clean + "/"):
                    target = new_clean + path[len(old_clean):]
                else:
                    continue
                self._conn.execute(
                    "DELETE FROM sync_folders WHERE ima_kb_id = ? AND rel_dir_path = ?",
                    (kb_id, path),
                )
                self._conn.execute(
                    """
                    INSERT INTO sync_folders (ima_kb_id, rel_dir_path, ima_folder_id, parent_folder_id, status, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(ima_kb_id, rel_dir_path) DO UPDATE SET
                        ima_folder_id = excluded.ima_folder_id,
                        parent_folder_id = excluded.parent_folder_id,
                        status = excluded.status,
                        updated_at = excluded.updated_at
                    """,
                    (
                        kb_id,
                        target,
                        r["ima_folder_id"],
                        r["parent_folder_id"],
                        r["status"],
                        now,
                    ),
                )
                updated += 1
            self._conn.commit()
        return updated

    # ------------------------------------------------------------------
    # sync_logs 审计日志
    # ------------------------------------------------------------------
    def add_log(
        self,
        *,
        action: str,
        result: str,
        file_uid: str = "",
        file_name: str = "",
        detail: str = "",
        kb_id: str = "",
    ) -> None:
        now = utc_now_iso()
        safe_detail = redact_text(detail)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO sync_logs (created_at, kb_id, file_uid, file_name, action, result, detail)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (now, kb_id, file_uid, file_name, action, result, safe_detail),
            )
            self._conn.commit()

    def list_recent_logs(self, limit: int = 100, kb_id: Optional[str] = None) -> List[SyncLogEntry]:
        with self._lock:
            if kb_id:
                rows = self._conn.execute(
                    "SELECT * FROM sync_logs WHERE kb_id = ? ORDER BY id DESC LIMIT ?",
                    (kb_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM sync_logs ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
            return [
                SyncLogEntry(
                    id=int(r["id"]),
                    created_at=r["created_at"],
                    kb_id=r["kb_id"],
                    file_uid=r["file_uid"],
                    file_name=r["file_name"],
                    action=r["action"],
                    result=r["result"],
                    detail=r["detail"],
                )
                for r in rows
            ]

    def list_logs_for_file(self, file_uid: str, limit: int = 12) -> List[SyncLogEntry]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM sync_logs WHERE file_uid = ? ORDER BY id DESC LIMIT ?",
                (file_uid, limit),
            ).fetchall()
            return [
                SyncLogEntry(
                    id=int(r["id"]),
                    created_at=r["created_at"],
                    kb_id=r["kb_id"],
                    file_uid=r["file_uid"],
                    file_name=r["file_name"],
                    action=r["action"],
                    result=r["result"],
                    detail=r["detail"],
                )
                for r in rows
            ]

    def get_daily_sync_counts(self, *, days: int = 371, kb_id: Optional[str] = None) -> Dict[str, int]:
        """按本地自然日（YYYY-MM-DD）汇总近 N 天内成功同步的文件数，用于概览页同步活动热力图。"""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, days) + 2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        counts: Dict[str, int] = {}
        seen_uid_days: set[tuple[str, str]] = set()

        def _to_local_day(iso_str: Optional[str]) -> Optional[str]:
            if not iso_str:
                return None
            try:
                dt = datetime.strptime(iso_str, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                return dt.astimezone().strftime("%Y-%m-%d")
            except ValueError:
                return None

        with self._lock:
            if kb_id:
                log_rows = self._conn.execute(
                    """
                    SELECT created_at, file_uid FROM sync_logs
                    WHERE created_at >= ? AND kb_id = ? AND result = 'SUCCESS'
                      AND action IN ('UPLOAD_NEW', 'RECONCILE_MANUAL', 'RECONCILE_DELETE')
                    """,
                    (cutoff, kb_id),
                ).fetchall()
                file_rows = self._conn.execute(
                    """
                    SELECT file_uid, last_sync_at FROM sync_files
                    WHERE last_sync_at IS NOT NULL AND last_sync_at >= ?
                      AND ima_kb_id = ? AND sync_status != ?
                    """,
                    (cutoff, kb_id, SyncStatus.DELETED.value),
                ).fetchall()
            else:
                log_rows = self._conn.execute(
                    """
                    SELECT created_at, file_uid FROM sync_logs
                    WHERE created_at >= ? AND result = 'SUCCESS'
                      AND action IN ('UPLOAD_NEW', 'RECONCILE_MANUAL', 'RECONCILE_DELETE')
                    """,
                    (cutoff,),
                ).fetchall()
                file_rows = self._conn.execute(
                    """
                    SELECT file_uid, last_sync_at FROM sync_files
                    WHERE last_sync_at IS NOT NULL AND last_sync_at >= ?
                      AND sync_status != ?
                    """,
                    (cutoff, SyncStatus.DELETED.value),
                ).fetchall()

        for row in log_rows:
            day = _to_local_day(row["created_at"])
            if not day:
                continue
            counts[day] = counts.get(day, 0) + 1
            fuid = str(row["file_uid"] or "")
            if fuid:
                seen_uid_days.add((day, fuid))

        for row in file_rows:
            day = _to_local_day(row["last_sync_at"])
            if not day:
                continue
            fuid = str(row["file_uid"] or "")
            if fuid and (day, fuid) in seen_uid_days:
                continue
            counts[day] = counts.get(day, 0) + 1
            if fuid:
                seen_uid_days.add((day, fuid))

        return counts
