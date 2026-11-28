"""首次初始化对齐与计划生成模块（支持单个或多个本地目录绑定至目标知识库）。

核心安全红线：
1. 首次初始化期间严禁自动删除 IMA 现有文件。
2. 严禁未经人工确认覆盖同名文件。
3. 必须清晰展示双方数量、已匹配项、待上传新增项、同名冲突项及 IMA 独有文件。
4. 只有用户显式确认计划后，才将映射写入 SQLite 并标记新增文件进入上传队列。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
import uuid

from normsync.config import ScanConfig
from normsync.db.models import FileRecord, FolderRecord, SyncStatus
from normsync.db.repository import SyncRepository, utc_now_iso
from normsync.ima.client import ImaOpenApiClient
from normsync.scanner.local_scanner import LocalFileRecord, SkippedFilesSummary, scan_directories


@dataclass
class InitialSyncPlan:
    """首次初始化比对计划（展示给用户确认）。"""

    wps_root_dir: str
    ima_kb_id: str
    ima_kb_name: str
    local_dirs: List[str] = field(default_factory=list)
    local_files: List[LocalFileRecord] = field(default_factory=list)
    remote_files: List[Dict[str, Any]] = field(default_factory=list)
    remote_folders: List[Dict[str, Any]] = field(default_factory=list)
    # 明确分类的比对结果
    matched_pairs: List[Tuple[LocalFileRecord, Dict[str, Any]]] = field(default_factory=list)
    to_upload: List[LocalFileRecord] = field(default_factory=list)
    name_conflicts: List[Tuple[LocalFileRecord, List[Dict[str, Any]]]] = field(default_factory=list)
    remote_only: List[Dict[str, Any]] = field(default_factory=list)
    skipped_archives: List[str] = field(default_factory=list)
    skipped_unsupported: List[str] = field(default_factory=list)


class InitialSyncPlanner:
    """首次初始化向导核心逻辑（支持多本地目录合并比对）。"""

    def __init__(
        self,
        repo: SyncRepository,
        client: ImaOpenApiClient,
        scan_config: ScanConfig | None = None,
    ) -> None:
        self._repo = repo
        self._client = client
        self._scan_config = scan_config or ScanConfig()

    def build_plan(
        self,
        *,
        ima_kb_id: str,
        ima_kb_name: str,
        local_dirs: Optional[Sequence[Path]] = None,
        wps_root_dir: Optional[Path] = None,
    ) -> InitialSyncPlan:
        """扫描指定的一个或多个本地目录并拉取 IMA 现有列表，生成非破坏性同步计划。"""
        dirs: List[Path] = []
        if local_dirs:
            dirs = [Path(d).resolve() for d in local_dirs]
        elif wps_root_dir is not None:
            dirs = [Path(wps_root_dir).resolve()]

        if not dirs:
            raise ValueError("请至少选择一个有效的本地目录。")

        skipped = SkippedFilesSummary()
        local_files = scan_directories(
            dirs,
            config=self._scan_config,
            compute_hash=True,
            skipped=skipped,
        )
        all_remote = self._client.list_all_knowledge_items(ima_kb_id, recursive=True)

        remote_folders = [r for r in all_remote if r.get("is_folder")]
        remote_files = [r for r in all_remote if not r.get("is_folder")]

        # 建立 (相对目录, 文件名) -> 远程条目列表 的索引
        remote_by_key: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        for rf in remote_files:
            key = (str(rf.get("remote_rel_dir") or ""), str(rf.get("normalized_title") or ""))
            remote_by_key.setdefault(key, []).append(rf)

        matched_pairs: List[Tuple[LocalFileRecord, Dict[str, Any]]] = []
        to_upload: List[LocalFileRecord] = []
        name_conflicts: List[Tuple[LocalFileRecord, List[Dict[str, Any]]]] = []
        matched_remote_ids: set[str] = set()

        for lf in local_files:
            key = (lf.rel_dir, lf.file_name)
            candidates = remote_by_key.get(key, [])
            if not candidates:
                to_upload.append(lf)
            elif len(candidates) == 1:
                matched_pairs.append((lf, candidates[0]))
                matched_remote_ids.add(str(candidates[0].get("media_id") or ""))
            else:
                name_conflicts.append((lf, candidates))
                for c in candidates:
                    matched_remote_ids.add(str(c.get("media_id") or ""))

        remote_only = [
            rf
            for rf in remote_files
            if str(rf.get("media_id") or "") not in matched_remote_ids
        ]

        dir_strs = [str(d) for d in dirs]
        return InitialSyncPlan(
            wps_root_dir=dir_strs[0],
            local_dirs=dir_strs,
            ima_kb_id=ima_kb_id,
            ima_kb_name=ima_kb_name,
            local_files=local_files,
            remote_files=remote_files,
            remote_folders=remote_folders,
            matched_pairs=matched_pairs,
            to_upload=to_upload,
            name_conflicts=name_conflicts,
            remote_only=remote_only,
            skipped_archives=list(skipped.archive_files),
            skipped_unsupported=list(skipped.unsupported_files),
        )

    def apply_plan(
        self,
        plan: InitialSyncPlan,
        *,
        trust_matched_as_synced: bool = True,
    ) -> Dict[str, int]:
        """在用户确认计划后写入 SQLite 初始映射（按知识库隔离，零删除、零静默覆盖）。"""
        now = utc_now_iso()

        # 若该知识库之前已有已跟踪记录，按 rel_path 复用既有 file_uid 避免重复行
        existing_by_rel = {
            r.rel_path: r for r in self._repo.list_active_files(kb_id=plan.ima_kb_id)
        }

        # 记录远程已有目录映射
        for folder in plan.remote_folders:
            rel_dir = str(folder.get("remote_rel_dir") or "")
            name = str(folder.get("normalized_title") or "")
            full_dir = f"{rel_dir}/{name}".strip("/") if name else rel_dir
            if full_dir:
                self._repo.upsert_folder(
                    FolderRecord(
                        rel_dir_path=full_dir,
                        ima_kb_id=plan.ima_kb_id,
                        ima_folder_id=str(folder.get("folder_id") or ""),
                        parent_folder_id=str(folder.get("parent_folder_id") or ""),
                        status="SYNCED",
                    )
                )

        linked_count = 0
        for lf, rf in plan.matched_pairs:
            status = SyncStatus.SYNCED if trust_matched_as_synced else SyncStatus.MANUAL_REQUIRED
            action = "" if trust_matched_as_synced else "首次初始化存在同名文件，请人工核对内容是否一致"
            existing = existing_by_rel.get(lf.rel_path)
            uid = existing.file_uid if existing else str(uuid.uuid4())
            self._repo.upsert_file(
                FileRecord(
                    file_uid=uid,
                    local_abs_path=str(lf.abs_path),
                    rel_path=lf.rel_path,
                    rel_dir=lf.rel_dir,
                    file_name=lf.file_name,
                    file_size=lf.file_size,
                    mtime_ns=lf.mtime_ns,
                    ntfs_file_index=lf.ntfs_file_index,
                    sha256=lf.sha256,
                    ima_kb_id=plan.ima_kb_id,
                    ima_folder_id=str(rf.get("parent_folder_id") or ""),
                    ima_media_id=str(rf.get("media_id") or ""),
                    ima_remote_name=str(rf.get("normalized_title") or lf.file_name),
                    sync_status=status,
                    pending_action=action,
                    last_sync_at=now if trust_matched_as_synced else None,
                )
            )
            linked_count += 1

        upload_queued = 0
        for lf in plan.to_upload:
            existing = existing_by_rel.get(lf.rel_path)
            uid = existing.file_uid if existing else str(uuid.uuid4())
            self._repo.upsert_file(
                FileRecord(
                    file_uid=uid,
                    local_abs_path=str(lf.abs_path),
                    rel_path=lf.rel_path,
                    rel_dir=lf.rel_dir,
                    file_name=lf.file_name,
                    file_size=lf.file_size,
                    mtime_ns=lf.mtime_ns,
                    ntfs_file_index=lf.ntfs_file_index,
                    sha256=lf.sha256,
                    ima_kb_id=plan.ima_kb_id,
                    sync_status=SyncStatus.NEW_PENDING,
                )
            )
            upload_queued += 1

        conflict_count = 0
        for lf, candidates in plan.name_conflicts:
            existing = existing_by_rel.get(lf.rel_path)
            uid = existing.file_uid if existing else str(uuid.uuid4())
            self._repo.upsert_file(
                FileRecord(
                    file_uid=uid,
                    local_abs_path=str(lf.abs_path),
                    rel_path=lf.rel_path,
                    rel_dir=lf.rel_dir,
                    file_name=lf.file_name,
                    file_size=lf.file_size,
                    mtime_ns=lf.mtime_ns,
                    ntfs_file_index=lf.ntfs_file_index,
                    sha256=lf.sha256,
                    ima_kb_id=plan.ima_kb_id,
                    sync_status=SyncStatus.MANUAL_REQUIRED,
                    pending_action=(
                        f"首次初始化发现 IMA 中存在 {len(candidates)} 个同名文件，"
                        "请人工清理冲突后再同步"
                    ),
                )
            )
            conflict_count += 1

        # 在覆盖旧版单库 `ima_kb_id` 前，先保留先前已完成初始化的知识库独立标记，防止多库场景下丢失初始化状态
        prev_kb_id = self._repo.get_meta("ima_kb_id", "").strip()
        if (
            prev_kb_id
            and prev_kb_id != plan.ima_kb_id
            and self._repo.get_meta("initialized", "false") == "true"
            and not self._repo.get_meta(f"initialized:{prev_kb_id}", "")
        ):
            self._repo.set_meta(f"initialized:{prev_kb_id}", "true")

        # 标记该知识库初始化完成；remote_only 文件绝不自动删除，仅写审计日志提示
        self._repo.set_kb_initialized(plan.ima_kb_id, True)
        self._repo.set_meta("initialized_at", now)
        self._repo.set_meta("wps_root_dir", plan.wps_root_dir)
        self._repo.set_meta("ima_kb_id", plan.ima_kb_id)
        self._repo.set_meta("ima_kb_name", plan.ima_kb_name)
        self._repo.add_log(
            action="INITIALIZE",
            result="SUCCESS",
            kb_id=plan.ima_kb_id,
            detail=(
                f"[{plan.ima_kb_name}] 初始化完成（{len(plan.local_dirs) or 1} 个本地目录）："
                f"已关联 {linked_count}，待上传 {upload_queued}，"
                f"同名冲突 {conflict_count}，IMA 独有保留（未删除）{len(plan.remote_only)}"
            ),
        )

        return {
            "linked": linked_count,
            "to_upload": upload_queued,
            "conflicts": conflict_count,
            "remote_only_preserved": len(plan.remote_only),
        }
