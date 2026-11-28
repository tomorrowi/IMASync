"""文件身份识别与变化分类器。

结合相对路径、Windows NTFS 文件索引（st_ino）与 SHA-256 三元指纹，
准确区分：无变化、新增、内容修改、改名、移动、移动并改名、删除候选，
确保改名与移动不会被误判为“删除旧文件 + 重新上传新文件”。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Dict, List, Optional, Set

from normsync.db.models import FileRecord
from normsync.scanner.local_scanner import LocalFileRecord


class ChangeType(str, Enum):
    UNCHANGED = "UNCHANGED"
    NEW = "NEW"
    CONTENT_CHANGED = "CONTENT_CHANGED"
    RENAMED = "RENAMED"
    MOVED = "MOVED"
    MOVED_AND_RENAMED = "MOVED_AND_RENAMED"
    DELETED = "DELETED"


@dataclass(frozen=True)
class ChangeEvent:
    """一次本地快照与数据库记录比对产生的单文件变化事件。"""

    change_type: ChangeType
    local_file: Optional[LocalFileRecord] = None
    db_record: Optional[FileRecord] = None


def detect_changes(
    local_files: List[LocalFileRecord],
    db_records: List[FileRecord],
) -> List[ChangeEvent]:
    """将本地完整扫描结果与数据库活跃记录进行匹配并输出变化清单。"""
    events: List[ChangeEvent] = []

    local_by_path: Dict[str, LocalFileRecord] = {f.rel_path: f for f in local_files}
    db_by_path: Dict[str, FileRecord] = {r.rel_path: r for r in db_records}

    matched_local_paths: Set[str] = set()
    matched_db_uids: Set[str] = set()

    # 1. 路径精确匹配：区分无变化与内容修改
    for rel_path, local in local_by_path.items():
        db_rec = db_by_path.get(rel_path)
        if db_rec is None:
            continue
        matched_local_paths.add(rel_path)
        matched_db_uids.add(db_rec.file_uid)

        if local.sha256 == db_rec.sha256:
            events.append(ChangeEvent(ChangeType.UNCHANGED, local_file=local, db_record=db_rec))
        else:
            events.append(
                ChangeEvent(ChangeType.CONTENT_CHANGED, local_file=local, db_record=db_rec)
            )

    unmatched_locals = [f for f in local_files if f.rel_path not in matched_local_paths]
    unmatched_dbs = [r for r in db_records if r.file_uid not in matched_db_uids]

    # 2. 对未按路径匹配的项，优先使用 NTFS File Index (st_ino) 识别同卷改名/移动
    db_by_ino: Dict[int, List[FileRecord]] = {}
    for rec in unmatched_dbs:
        if rec.ntfs_file_index > 0:
            db_by_ino.setdefault(rec.ntfs_file_index, []).append(rec)

    remaining_locals: List[LocalFileRecord] = []
    for local in unmatched_locals:
        ino_candidates = [
            r
            for r in db_by_ino.get(local.ntfs_file_index, [])
            if r.file_uid not in matched_db_uids
        ]
        if len(ino_candidates) == 1:
            rec = ino_candidates[0]
            matched_local_paths.add(local.rel_path)
            matched_db_uids.add(rec.file_uid)
            events.append(_classify_relocation(local, rec))
        else:
            remaining_locals.append(local)

    # 3. 其次使用 SHA-256 唯一内容指纹匹配（兼容跨卷移动或 NTFS 索引变化）
    db_by_sha: Dict[str, List[FileRecord]] = {}
    for rec in unmatched_dbs:
        if rec.file_uid not in matched_db_uids and rec.sha256:
            db_by_sha.setdefault(rec.sha256, []).append(rec)

    final_new_locals: List[LocalFileRecord] = []
    for local in remaining_locals:
        sha_candidates = [
            r for r in db_by_sha.get(local.sha256, []) if r.file_uid not in matched_db_uids
        ]
        if len(sha_candidates) == 1:
            rec = sha_candidates[0]
            matched_local_paths.add(local.rel_path)
            matched_db_uids.add(rec.file_uid)
            events.append(_classify_relocation(local, rec))
        else:
            final_new_locals.append(local)

    # 4. 剩余未匹配的本地文件视为新增
    for local in final_new_locals:
        events.append(ChangeEvent(ChangeType.NEW, local_file=local))

    # 5. 剩余未匹配的数据库记录视为本地已消失（候选删除）
    for rec in unmatched_dbs:
        if rec.file_uid not in matched_db_uids:
            events.append(ChangeEvent(ChangeType.DELETED, db_record=rec))

    return events


def _classify_relocation(local: LocalFileRecord, rec: FileRecord) -> ChangeEvent:
    """区分改名、移动、移动并改名。"""
    same_dir = local.rel_dir == rec.rel_dir
    same_name = local.file_name == rec.file_name
    if same_dir and not same_name:
        return ChangeEvent(ChangeType.RENAMED, local_file=local, db_record=rec)
    if not same_dir and same_name:
        return ChangeEvent(ChangeType.MOVED, local_file=local, db_record=rec)
    return ChangeEvent(ChangeType.MOVED_AND_RENAMED, local_file=local, db_record=rec)
