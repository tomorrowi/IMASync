"""IMA Sync 核心单向同步引擎（支持多知识库隔离与单库绑定多个本地目录）。

原则与边界：
1. 本地目录单向控制 IMA，绝不修改任何本地文件。
2. 已验证的 IMA OpenAPI 操作（新增文件上传 + 回查校验）自动执行。
3. 尚未验证可靠的 IMA 写/管理操作（内容原位更新、改名、移动、删除、建/删目录）
   绝不假定成功，而是精准记录到状态库并标记为 MANUAL_REQUIRED / DELETE_CANDIDATE，
   支持用户确认或在客户端处理后通过 `reconcile_with_remote()` 自动核验消项。
4. 全程受文件稳定性守卫、多目录健康校验、删除六道防线与崩溃恢复保护。
"""

from __future__ import annotations

from dataclasses import dataclass
import inspect
import logging
from pathlib import Path
import threading
import time
from typing import Dict, List, Optional
import uuid

from normsync.config import IMA_SUPPORTED_EXTENSIONS, MVP_ALLOWED_TEST_KB_NAME, ScanConfig, SyncConfig
from normsync.db.models import FileRecord, FolderRecord, SyncStats, SyncStatus
from normsync.db.repository import SyncRepository, utc_now_iso
from normsync.ima.client import ImaOpenApiClient, preflight_check_file
from normsync.ima.desktop_operator import ImaDesktopOperatorProtocol
from normsync.ima.exceptions import ImaApiError, ImaDesktopAutomationError, ImaUnsupportedFileError
from normsync.scanner.local_scanner import SkippedFilesSummary, scan_directories, scan_local_dirs
from normsync.scanner.stability import FileStabilityGuard
from normsync.sync.delete_guard import DeleteProtector
from normsync.sync.identity import ChangeEvent, ChangeType, detect_changes

logger = logging.getLogger("normsync.sync.engine")


@dataclass
class SyncCycleSummary:
    """单次同步周期的执行摘要。"""

    scanned_local: int = 0
    uploaded: int = 0
    skipped_unstable: int = 0
    manual_queued: int = 0
    delete_candidates: int = 0
    failed: int = 0
    paused_reason: str = ""
    folders_created: int = 0
    folders_renamed: int = 0
    folders_deleted: int = 0
    auto_renamed: int = 0
    auto_moved: int = 0
    auto_updated: int = 0
    auto_deleted: int = 0
    manual_healed: int = 0


class SyncEngine:
    """面向单个目标知识库（支持绑定多个本地目录）的同步引擎。"""

    def __init__(
        self,
        *,
        config: SyncConfig,
        repo: SyncRepository,
        client: ImaOpenApiClient,
        desktop_operator: Optional[ImaDesktopOperatorProtocol] = None,
        scan_config: Optional[ScanConfig] = None,
        stability_guard: Optional[FileStabilityGuard] = None,
        verify_retries: int = 3,
        verify_interval_seconds: float = 1.5,
    ) -> None:
        self._config = config
        self._kb_id = config.ima_kb_id
        self._kb_name = config.ima_kb_name or config.ima_kb_id
        self._repo = repo
        self._client = client
        self._desktop_operator = desktop_operator
        self._scan_config = scan_config or ScanConfig()
        self._stability = stability_guard or FileStabilityGuard(
            stability_seconds=config.stability_seconds,
            required_checks=config.required_stable_checks,
        )
        self._verify_retries = max(1, verify_retries)
        self._verify_interval_seconds = max(0.0, verify_interval_seconds)
        self._delete_protector = DeleteProtector(config)
        self._run_lock = threading.Lock()
        self._paused = False
        self._pause_reason = ""
        self._last_skipped = SkippedFilesSummary()

        # 启动时自动恢复该知识库上次异常中断的 SYNCING 任务
        recovered = self._repo.recover_interrupted_syncing(kb_id=self._kb_id or None)
        if recovered > 0:
            logger.warning("[%s] 检测到 %d 条上次中断的同步任务，已自动恢复待重试。", self._kb_name, recovered)
            self._repo.add_log(
                action="RECOVERY",
                result="SUCCESS",
                kb_id=self._kb_id,
                detail=f"[{self._kb_name}] 启动时恢复 {recovered} 条中断的 SYNCING 记录",
            )

    @property
    def kb_id(self) -> str:
        return self._kb_id

    @property
    def kb_name(self) -> str:
        return self._kb_name

    @property
    def is_paused(self) -> bool:
        return self._paused

    @property
    def pause_reason(self) -> str:
        return self._pause_reason

    @property
    def last_skipped(self) -> SkippedFilesSummary:
        return self._last_skipped

    def pause(self, reason: str = "用户手动暂停") -> None:
        self._paused = True
        self._pause_reason = reason
        logger.info("[%s] 同步引擎已暂停: %s", self._kb_name, reason)
        self._repo.add_log(action="PAUSE", result="INFO", kb_id=self._kb_id, detail=f"[{self._kb_name}] {reason}")

    def resume(self) -> None:
        self._paused = False
        self._pause_reason = ""
        logger.info("[%s] 同步引擎已恢复运行。", self._kb_name)
        self._repo.add_log(action="RESUME", result="INFO", kb_id=self._kb_id, detail=f"[{self._kb_name}] 恢复同步")

    def get_stats(self) -> SyncStats:
        return self._repo.get_stats(kb_id=self._kb_id or None)

    def _assert_safe_target_kb(self) -> None:
        """测试保护：当 test_kb_only=True 时，禁止向非 NormSync_Test 知识库写入。"""
        if self._config.test_kb_only and self._config.ima_kb_name != MVP_ALLOWED_TEST_KB_NAME:
            raise PermissionError(
                f"当前处于测试保护模式，仅允许同步至 `{MVP_ALLOWED_TEST_KB_NAME}`，"
                f"已阻止向 `{self._config.ima_kb_name}` 写入。"
            )

    # ------------------------------------------------------------------
    # 桌面端自动化开关与目录映射辅助
    # ------------------------------------------------------------------
    def _desktop_ready(self) -> bool:
        return self._desktop_operator is not None and bool(self._config.desktop_automation_enabled)

    def _can_auto_create_folders(self) -> bool:
        return self._desktop_ready() and bool(self._config.auto_create_folders)

    def _can_auto_rename_move(self) -> bool:
        return self._desktop_ready() and bool(self._config.auto_rename_move)

    def _can_auto_update_content(self) -> bool:
        return self._desktop_ready() and bool(self._config.auto_update_content)

    def _can_auto_delete_remote(self) -> bool:
        return self._desktop_ready() and (
            self._config.delete_policy == "auto" or bool(self._config.auto_delete_remote)
        )

    def _can_sync_empty_folders(self) -> bool:
        return self._can_auto_create_folders() and bool(self._config.sync_empty_folders)

    def _load_folder_map(self) -> Dict[str, str]:
        return {
            f.rel_dir_path: f.ima_folder_id
            for f in self._repo.list_folders(kb_id=self._kb_id or None)
            if f.ima_folder_id
        }

    def _refresh_remote_folders(self, folder_map: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        """通过 OpenAPI 重新拉取远程目录树并更新本地 `sync_folders` 映射，返回最新 `rel_dir -> folder_id`。"""
        all_remote = self._client.list_all_knowledge_items(self._kb_id, recursive=True)
        remote_folders: Dict[str, str] = {}
        for item in all_remote:
            if not item.get("is_folder"):
                continue
            rel_dir = str(item.get("remote_rel_dir") or "")
            title = str(item.get("normalized_title") or "")
            full_path = f"{rel_dir}/{title}".strip("/") if title else rel_dir
            fid = str(item.get("folder_id") or "")
            if full_path and fid:
                remote_folders[full_path] = fid
                self._repo.upsert_folder(
                    FolderRecord(
                        rel_dir_path=full_path,
                        ima_kb_id=self._kb_id,
                        ima_folder_id=fid,
                        status="SYNCED",
                    )
                )
        if folder_map is not None:
            folder_map.update(remote_folders)
            return folder_map
        return remote_folders

    @staticmethod
    def _call_op(method: object, *args: object, kb_id: str = "", **kwargs: object) -> Any:
        """调用管理操作器方法；若实现支持 `kb_id` 参数（如 `ImaBackendOperator`）则直传 `kb_id` 免二次反查。"""
        fn = method  # type: ignore[assignment]
        if kb_id:
            try:
                sig = inspect.signature(fn)  # type: ignore[arg-type]
                if "kb_id" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                ):
                    kwargs["kb_id"] = kb_id
            except (TypeError, ValueError):
                pass
        return fn(*args, **kwargs)  # type: ignore[operator]

    def _ensure_remote_folder(
        self,
        rel_dir: str,
        folder_map: Dict[str, str],
        summary: Optional[SyncCycleSummary] = None,
    ) -> str:
        """确保相对目录 `rel_dir` 在 IMA 知识库中已存在并返回 OpenAPI 可用的 `folder_id`。"""
        if not rel_dir:
            return ""
        existing = folder_map.get(rel_dir, "")
        if existing:
            return existing

        # 先刷新一次远程目录树，避免云端其实已存在同名目录
        self._refresh_remote_folders(folder_map)
        if folder_map.get(rel_dir):
            return folder_map[rel_dir]

        if not self._can_auto_create_folders() or self._desktop_operator is None:
            return ""

        self._assert_safe_target_kb()
        logger.info("[%s] 通过 IMA 后台静默 API 自动创建目录: %s", self._kb_name, rel_dir)
        created = self._call_op(
            self._desktop_operator.ensure_folder_path,
            self._kb_name,
            rel_dir,
            existing_folder_ids=dict(folder_map),
            kb_id=self._kb_id,
        )

        # 若后台 API 已直接返回权威 folder_id（如 folder_...），立即写入映射与状态库
        if isinstance(created, dict):
            for c_path, c_fid in created.items():
                clean_fid = str(c_fid or "").strip()
                if c_path and clean_fid:
                    folder_map[c_path] = clean_fid
                    self._repo.upsert_folder(
                        FolderRecord(
                            rel_dir_path=c_path,
                            ima_kb_id=self._kb_id,
                            ima_folder_id=clean_fid,
                            status="SYNCED",
                        )
                    )

        # 用 OpenAPI 回查对齐权威目录树（兼容云端短暂延迟与仅返回空 ID 的旧实现）
        for attempt in range(self._verify_retries):
            self._refresh_remote_folders(folder_map)
            fid = folder_map.get(rel_dir, "")
            if fid:
                if summary is not None:
                    summary.folders_created += 1
                self._repo.add_log(
                    action="AUTO_CREATE_FOLDER",
                    result="SUCCESS",
                    kb_id=self._kb_id,
                    file_name=rel_dir,
                    detail=f"[{self._kb_name}] 已通过后台 API 自动创建目录 `{rel_dir}` 并完成映射 (folder_id={fid[:16]}...)",
                )
                return fid
            if attempt + 1 < self._verify_retries and self._verify_interval_seconds > 0:
                time.sleep(self._verify_interval_seconds)

        if created:
            logger.warning(
                "[%s] 已创建目录 `%s`，但 OpenAPI 目录树暂未刷新出 folder_id",
                self._kb_name,
                rel_dir,
            )
        return ""

    # ------------------------------------------------------------------
    # 核心同步周期：扫描所有绑定本地目录 -> 识别变化 -> 更新状态 -> 执行已验证上传
    # ------------------------------------------------------------------
    def run_sync_cycle(self, *, is_full_scan: bool = True) -> SyncCycleSummary:
        """执行一次完整的扫描、差异分析与安全同步周期。"""
        summary = SyncCycleSummary()
        if self._paused:
            summary.paused_reason = self._pause_reason
            return summary

        if not self._run_lock.acquire(blocking=False):
            logger.info("[%s] 上一轮同步周期尚未结束，跳过本次并发触发。", self._kb_name)
            return summary

        try:
            root_dirs = self._config.effective_local_dirs()
            if self._scan_config.only_supported_extensions and not self._scan_config.include_extensions:
                self._repo.purge_unsupported_unsynced_files(
                    IMA_SUPPORTED_EXTENSIONS, kb_id=self._kb_id or None
                )
            active_records = self._repo.list_active_files(kb_id=self._kb_id or None)

            # 1. 所有绑定本地目录健康检查（任一离线或全部异常变空时立即保护）
            healthy, err = self._delete_protector.check_roots_health(root_dirs, len(active_records))
            if not healthy:
                self.pause(err)
                summary.paused_reason = err
                return summary

            # 2. 本地多目录扫描（文件 + 目录结构，含空目录）
            skipped_summary = SkippedFilesSummary()
            local_files = scan_directories(
                root_dirs,
                config=self._scan_config,
                compute_hash=True,
                skipped=skipped_summary,
            )
            local_dirs = scan_local_dirs(root_dirs, config=self._scan_config)
            local_dirs_set = set(local_dirs)
            self._last_skipped = skipped_summary
            summary.scanned_local = len(local_files)

            # 3. 身份变化识别（相对路径 + NTFS FileIndex + SHA-256）
            events = detect_changes(local_files, active_records)

            # 3.1 整目录改名优化：若整目录内全部已同步文件整体迁至同级新目录名，直接重命名 IMA 文件夹
            if self._can_auto_rename_move():
                events = self._try_auto_rename_folders(events, active_records, local_dirs_set, summary)

            missing_records: List[FileRecord] = []

            for ev in events:
                # 用户已设为「忽略」的文件不再产生任何待处理提醒；若本地已删则静默归档
                if ev.db_record is not None and ev.db_record.sync_status == SyncStatus.IGNORED:
                    if ev.change_type == ChangeType.DELETED:
                        ev.db_record.sync_status = SyncStatus.DELETED
                        self._repo.upsert_file(ev.db_record)
                    elif ev.local_file is not None:
                        ev.db_record.local_abs_path = str(ev.local_file.abs_path)
                        ev.db_record.rel_path = ev.local_file.rel_path
                        ev.db_record.rel_dir = ev.local_file.rel_dir
                        ev.db_record.file_name = ev.local_file.file_name
                        ev.db_record.file_size = ev.local_file.file_size
                        ev.db_record.mtime_ns = ev.local_file.mtime_ns
                        ev.db_record.sha256 = ev.local_file.sha256
                        self._repo.upsert_file(ev.db_record)
                    continue

                if ev.change_type == ChangeType.UNCHANGED:
                    self._handle_unchanged(ev)
                elif ev.change_type == ChangeType.NEW:
                    self._handle_new(ev, summary)
                elif ev.change_type == ChangeType.CONTENT_CHANGED:
                    self._handle_content_changed(ev, summary)
                elif ev.change_type in (
                    ChangeType.RENAMED,
                    ChangeType.MOVED,
                    ChangeType.MOVED_AND_RENAMED,
                ):
                    self._handle_relocated(ev, summary)
                elif ev.change_type == ChangeType.DELETED and ev.db_record is not None:
                    missing_records.append(ev.db_record)

            # 4. 本地删除策略处理（三档：confirm / auto / keep_remote；始终受熔断防误删保护）
            if missing_records:
                if self._config.delete_policy == "keep_remote":
                    for rec in missing_records:
                        rec.sync_status = SyncStatus.IGNORED
                        rec.delete_grace_until = None
                        rec.pending_action = "本地已删除（当前策略为「仅增不删」，云端文件已保留）"
                        self._repo.upsert_file(rec)
                        self._repo.add_log(
                            action="KEEP_REMOTE_ON_DELETE",
                            result="INFO",
                            kb_id=self._kb_id,
                            file_uid=rec.file_uid,
                            file_name=rec.file_name,
                            detail=rec.pending_action,
                        )
                else:
                    is_initialized = self._repo.is_kb_initialized(self._kb_id)
                    del_res = self._delete_protector.evaluate(
                        root_dirs=root_dirs,
                        missing_records=missing_records,
                        total_tracked=len(active_records),
                        is_full_scan=is_full_scan,
                        is_initialized=is_initialized,
                    )
                    if del_res.paused_sync:
                        self.pause(del_res.reason)
                        summary.paused_reason = del_res.reason
                        return summary
                    if not del_res.allowed:
                        logger.info(
                            "[%s] 检测到 %d 个本地缺失文件，但被删除保护拦截：%s",
                            self._kb_name,
                            len(missing_records),
                            del_res.reason,
                        )
                    if del_res.allowed:
                        for rec in del_res.candidates:
                            if rec.sync_status != SyncStatus.DELETE_CANDIDATE:
                                rec.sync_status = SyncStatus.DELETE_CANDIDATE
                                rec.delete_grace_until = del_res.grace_until_iso
                                if self._can_auto_delete_remote():
                                    rec.pending_action = (
                                        f"本地已删除，将在宽限期满后自动删除云端（{del_res.grace_until_iso}），"
                                        "也可立即确认删除或取消保留"
                                    )
                                else:
                                    rec.pending_action = (
                                        "本地已删除，进入待确认删除清单；可在 IMA Sync 内一键「删除云端」或「保留云端」"
                                    )
                                self._repo.upsert_file(rec)
                                self._repo.add_log(
                                    action="MARK_DELETE_CANDIDATE",
                                    result="PENDING_CONFIRM",
                                    kb_id=self._kb_id,
                                    file_uid=rec.file_uid,
                                    file_name=rec.file_name,
                                    detail=rec.pending_action,
                                )
                            summary.delete_candidates += 1

            # 4.5 若用户选择自动同步删除策略，执行已过宽限期的 DELETE_CANDIDATE
            if self._can_auto_delete_remote():
                self._process_expired_delete_candidates(summary)

            # 4.6 桌面端自动化就绪时，自动自愈此前积压的 MANUAL_REQUIRED 记录（不含需显式确认的同名冲突）
            if self._desktop_ready():
                self._auto_heal_manual_records(summary)

            # 5. 执行所有 NEW_PENDING / FAILED（尚无 media_id）的安全上传
            self._process_pending_uploads(summary)

            # 5.5 同步本地空目录 & 自动清理本地已删且云端已清空的空壳文件夹
            if self._can_sync_empty_folders():
                self._sync_empty_and_orphan_folders(local_dirs, local_dirs_set, summary)

            self._repo.set_kb_last_sync(self._kb_id)
            return summary
        finally:
            self._run_lock.release()

    def _handle_unchanged(self, ev: ChangeEvent) -> None:
        assert ev.local_file is not None and ev.db_record is not None
        rec = ev.db_record
        if rec.sync_status == SyncStatus.DELETE_CANDIDATE:
            rec.sync_status = SyncStatus.SYNCED if rec.ima_media_id else SyncStatus.NEW_PENDING
            rec.delete_grace_until = None
            rec.pending_action = ""
            self._repo.upsert_file(rec)
            self._repo.add_log(
                action="AUTO_CANCEL_DELETE",
                result="SUCCESS",
                kb_id=self._kb_id,
                file_uid=rec.file_uid,
                file_name=rec.file_name,
                detail="本地文件已重新出现，自动撤销待删除状态",
            )

    def _handle_new(self, ev: ChangeEvent, summary: SyncCycleSummary) -> None:
        assert ev.local_file is not None
        lf = ev.local_file
        if not self._stability.is_stable(lf.abs_path):
            summary.skipped_unstable += 1
            logger.debug("[%s] 新增文件尚未稳定，暂缓入队: %s", self._kb_name, lf.rel_path)
            return

        rec = FileRecord(
            file_uid=str(uuid.uuid4()),
            local_abs_path=str(lf.abs_path),
            rel_path=lf.rel_path,
            rel_dir=lf.rel_dir,
            file_name=lf.file_name,
            file_size=lf.file_size,
            mtime_ns=lf.mtime_ns,
            ntfs_file_index=lf.ntfs_file_index,
            sha256=lf.sha256,
            ima_kb_id=self._kb_id,
            sync_status=SyncStatus.NEW_PENDING,
        )
        self._repo.upsert_file(rec)
        self._repo.add_log(
            action="DETECT_NEW",
            result="QUEUED",
            kb_id=self._kb_id,
            file_uid=rec.file_uid,
            file_name=rec.file_name,
            detail=f"[{self._kb_name}] 检测到稳定新文件: {rec.rel_path}",
        )

    def _handle_content_changed(self, ev: ChangeEvent, summary: SyncCycleSummary) -> None:
        assert ev.local_file is not None and ev.db_record is not None
        lf = ev.local_file
        rec = ev.db_record
        if not self._stability.is_stable(lf.abs_path):
            summary.skipped_unstable += 1
            return

        rec.file_size = lf.file_size
        rec.mtime_ns = lf.mtime_ns
        rec.sha256 = lf.sha256
        if not rec.ima_media_id:
            rec.sync_status = SyncStatus.NEW_PENDING
            self._repo.upsert_file(rec)
            return

        old_media_id = rec.ima_media_id
        old_remote_name = rec.ima_remote_name or rec.file_name

        # 若启用桌面端自动化覆盖更新：先预检并安全上传新版，确认入库后再删除旧版（零数据丢失窗口）
        if self._can_auto_update_content() and self._desktop_operator is not None:
            try:
                preflight_check_file(lf.abs_path, file_size=lf.file_size)
                self._assert_safe_target_kb()
                folder_map = self._load_folder_map()
                target_folder_id = ""
                if rec.rel_dir:
                    target_folder_id = self._ensure_remote_folder(rec.rel_dir, folder_map, summary)
                    if not target_folder_id:
                        raise ImaDesktopAutomationError(f"无法确保目标目录 `{rec.rel_dir}` 在 IMA 中存在")

                upload_res = self._client.upload_file(
                    lf.abs_path,
                    knowledge_base_id=self._kb_id,
                    folder_id=target_folder_id,
                )
                new_media_id = str(upload_res["media_id"])
                if not self._verify_media_exists(new_media_id, folder_id=target_folder_id):
                    rec.ima_media_id = new_media_id
                    rec.sync_status = SyncStatus.MANUAL_REQUIRED
                    rec.pending_action = (
                        f"新版文件已提交上传（media_id={new_media_id[:16]}...），但列表延迟未立即显示；"
                        f"暂未删除旧版（{old_media_id[:16]}...），请稍后核对"
                    )
                    self._repo.upsert_file(rec)
                    summary.manual_queued += 1
                    return

                # 新版确认入库后，再通过后台 API 精准删除旧版 media_id
                try:
                    self._call_op(
                        self._desktop_operator.delete_item,
                        self._kb_name,
                        rec.rel_dir,
                        media_id=old_media_id,
                        item_name=old_remote_name,
                        folder_ids=folder_map,
                        kb_id=self._kb_id,
                    )
                except Exception as del_exc:
                    rec.ima_media_id = new_media_id
                    rec.ima_folder_id = target_folder_id or self._kb_id
                    rec.ima_remote_name = rec.file_name
                    rec.sync_status = SyncStatus.MANUAL_REQUIRED
                    rec.last_error = str(del_exc)
                    rec.pending_action = (
                        f"已自动上传新版（{new_media_id[:16]}...），但自动移除旧版失败：{del_exc}；"
                        "请在 IMA 客户端手动移除旧版后点击核对"
                    )
                    self._repo.upsert_file(rec)
                    self._repo.add_log(
                        action="AUTO_UPDATE_CONTENT",
                        result="MANUAL_REQUIRED",
                        kb_id=self._kb_id,
                        file_uid=rec.file_uid,
                        file_name=rec.file_name,
                        detail=rec.pending_action,
                    )
                    summary.manual_queued += 1
                    return

                rec.ima_media_id = new_media_id
                rec.ima_folder_id = target_folder_id or self._kb_id
                rec.ima_remote_name = rec.file_name
                rec.sync_status = SyncStatus.SYNCED
                rec.pending_action = ""
                rec.last_error = ""
                rec.retry_count = 0
                rec.last_sync_at = utc_now_iso()
                self._repo.upsert_file(rec)
                self._stability.forget(lf.abs_path)
                self._repo.add_log(
                    action="AUTO_UPDATE_CONTENT",
                    result="SUCCESS",
                    kb_id=self._kb_id,
                    file_uid=rec.file_uid,
                    file_name=rec.file_name,
                    detail=(
                        f"[{self._kb_name}] 已自动上传新版（{new_media_id[:16]}...）"
                        f"并移除旧版（{old_media_id[:16]}...）"
                    ),
                )
                summary.auto_updated += 1
                summary.uploaded += 1
                return
            except ImaUnsupportedFileError as exc:
                rec.sync_status = SyncStatus.MANUAL_REQUIRED
                rec.pending_action = str(exc)
                rec.last_error = ""
                self._repo.upsert_file(rec)
                summary.manual_queued += 1
                return
            except Exception as exc:
                logger.warning("[%s] 自动覆盖更新 `%s` 失败，降级为待人工处理: %s", self._kb_name, rec.file_name, exc)
                rec.last_error = str(exc)

        rec.sync_status = SyncStatus.MANUAL_REQUIRED
        rec.pending_action = (
            f"文件内容已更新（SHA-256 变化），IMA 暂未开放原位更新 API；"
            f"请确认是否上传新版并手动移除旧版（旧 media_id={rec.ima_media_id[:16]}...）"
        )
        self._repo.upsert_file(rec)
        self._repo.add_log(
            action="DETECT_CONTENT_CHANGED",
            result="MANUAL_REQUIRED",
            kb_id=self._kb_id,
            file_uid=rec.file_uid,
            file_name=rec.file_name,
            detail=rec.pending_action,
        )
        summary.manual_queued += 1

    def _handle_relocated(self, ev: ChangeEvent, summary: SyncCycleSummary) -> None:
        assert ev.local_file is not None and ev.db_record is not None
        lf = ev.local_file
        rec = ev.db_record
        old_rel_path = rec.rel_path
        old_rel_dir = rec.rel_dir
        old_remote_name = rec.ima_remote_name or rec.file_name

        rec.local_abs_path = str(lf.abs_path)
        rec.rel_path = lf.rel_path
        rec.rel_dir = lf.rel_dir
        rec.file_name = lf.file_name
        rec.mtime_ns = lf.mtime_ns
        rec.ntfs_file_index = lf.ntfs_file_index
        rec.delete_grace_until = None

        if not rec.ima_media_id:
            rec.sync_status = SyncStatus.NEW_PENDING
            self._repo.upsert_file(rec)
            return

        # 若启用后台 API 自动改名/移动，则在纯后台直接同步云端目录与文件名
        if self._can_auto_rename_move() and self._desktop_operator is not None:
            try:
                self._assert_safe_target_kb()
                folder_map = self._load_folder_map()
                did_move = ev.change_type in (ChangeType.MOVED, ChangeType.MOVED_AND_RENAMED)
                did_rename = ev.change_type in (ChangeType.RENAMED, ChangeType.MOVED_AND_RENAMED)

                if did_move:
                    if lf.rel_dir:
                        dst_fid = self._ensure_remote_folder(lf.rel_dir, folder_map, summary)
                        if not dst_fid:
                            raise ImaDesktopAutomationError(f"无法确保目标目录 `{lf.rel_dir}` 已建立映射")
                    self._call_op(
                        self._desktop_operator.move_item,
                        self._kb_name,
                        old_rel_dir,
                        lf.rel_dir,
                        media_id=rec.ima_media_id,
                        item_name=old_remote_name,
                        folder_ids=folder_map,
                        kb_id=self._kb_id,
                    )
                    summary.auto_moved += 1

                if did_rename:
                    self._call_op(
                        self._desktop_operator.rename_item,
                        self._kb_name,
                        lf.rel_dir if did_move else old_rel_dir,
                        media_id=rec.ima_media_id,
                        old_name=old_remote_name,
                        new_name=lf.file_name,
                        folder_ids=folder_map,
                        kb_id=self._kb_id,
                    )
                    summary.auto_renamed += 1

                rec.ima_remote_name = lf.file_name
                if did_move:
                    rec.ima_folder_id = folder_map.get(lf.rel_dir, self._kb_id) if lf.rel_dir else self._kb_id
                rec.sync_status = SyncStatus.SYNCED
                rec.pending_action = ""
                rec.last_error = ""
                rec.last_sync_at = utc_now_iso()
                self._repo.upsert_file(rec)
                self._repo.add_log(
                    action=f"AUTO_{ev.change_type.value}",
                    result="SUCCESS",
                    kb_id=self._kb_id,
                    file_uid=rec.file_uid,
                    file_name=rec.file_name,
                    detail=f"[{self._kb_name}] 已通过后台 API 自动同步：{old_rel_path} -> {lf.rel_path}",
                )
                return
            except Exception as exc:
                logger.warning(
                    "[%s] 自动同步 %s 失败（%s -> %s），降级为待人工处理: %s",
                    self._kb_name,
                    ev.change_type.value,
                    old_rel_path,
                    lf.rel_path,
                    exc,
                )
                rec.last_error = str(exc)

        if ev.change_type == ChangeType.RENAMED:
            action_desc = f"文件改名：{old_rel_path} -> {lf.rel_path}（请在 IMA 客户端同步重命名，完成后点击核对）"
        elif ev.change_type == ChangeType.MOVED:
            action_desc = f"文件移动：{old_rel_path} -> {lf.rel_path}（请在 IMA 客户端调整目录，完成后点击核对）"
        else:
            action_desc = f"文件移动并改名：{old_rel_path} -> {lf.rel_path}（请在 IMA 客户端同步调整）"

        rec.sync_status = SyncStatus.MANUAL_REQUIRED
        rec.pending_action = action_desc
        self._repo.upsert_file(rec)
        self._repo.add_log(
            action=f"DETECT_{ev.change_type.value}",
            result="MANUAL_REQUIRED",
            kb_id=self._kb_id,
            file_uid=rec.file_uid,
            file_name=rec.file_name,
            detail=action_desc,
        )
        summary.manual_queued += 1

    def _process_pending_uploads(self, summary: SyncCycleSummary) -> None:
        """执行新增文件上传，并在上传后通过 get_knowledge_list 实证确认入库。"""
        candidates = self._repo.list_files_by_status(
            SyncStatus.NEW_PENDING,
            SyncStatus.FAILED,
            kb_id=self._kb_id or None,
        )
        folder_map = {
            f.rel_dir_path: f.ima_folder_id
            for f in self._repo.list_folders(kb_id=self._kb_id or None)
            if f.ima_folder_id
        }

        for rec in candidates:
            if self._paused:
                break
            if rec.ima_media_id:
                continue

            local_path = Path(rec.local_abs_path)
            if not local_path.is_file():
                continue

            # 上传前本地预检：拦截不受 IMA 支持的格式（如 .dwg / .zip）或超限大文件（如 >200MB PPTX）
            try:
                preflight_check_file(local_path)
            except ImaUnsupportedFileError as exc:
                rec.sync_status = SyncStatus.MANUAL_REQUIRED
                rec.pending_action = str(exc)
                rec.last_error = ""
                self._repo.upsert_file(rec)
                self._repo.add_log(
                    action="PREFLIGHT_SKIP",
                    result="SKIPPED",
                    kb_id=self._kb_id,
                    file_uid=rec.file_uid,
                    file_name=rec.file_name,
                    detail=str(exc),
                )
                summary.manual_queued += 1
                continue

            target_folder_id = ""
            if rec.rel_dir:
                target_folder_id = folder_map.get(rec.rel_dir, "")
                if not target_folder_id and self._can_auto_create_folders():
                    try:
                        target_folder_id = self._ensure_remote_folder(rec.rel_dir, folder_map, summary)
                    except Exception as exc:
                        logger.warning("[%s] 自动创建子目录 `%s` 失败: %s", self._kb_name, rec.rel_dir, exc)
                        rec.last_error = str(exc)
                if not target_folder_id:
                    rec.sync_status = SyncStatus.MANUAL_REQUIRED
                    err_hint = f"（自动建目录失败：{rec.last_error}）" if rec.last_error else "（请开启桌面端自动化或手动在 IMA 中创建对应文件夹后重新核对）"
                    rec.pending_action = f"目标子目录 `{rec.rel_dir}` 尚未在 IMA 中建立映射{err_hint}"
                    self._repo.upsert_file(rec)
                    summary.manual_queued += 1
                    continue

            self._assert_safe_target_kb()

            rec.sync_status = SyncStatus.SYNCING
            rec.last_error = ""
            self._repo.upsert_file(rec)

            try:
                upload_res = self._client.upload_file(
                    local_path,
                    knowledge_base_id=self._kb_id,
                    folder_id=target_folder_id,
                )
                media_id = str(upload_res["media_id"])

                # 实证校验：拉取知识库列表确认该 media_id 已真实可见（支持短暂延迟重试）
                if not self._verify_media_exists(media_id, folder_id=target_folder_id):
                    rec.ima_kb_id = self._kb_id
                    rec.ima_folder_id = target_folder_id or self._kb_id
                    rec.ima_media_id = media_id
                    rec.ima_remote_name = rec.file_name
                    rec.sync_status = SyncStatus.MANUAL_REQUIRED
                    rec.pending_action = (
                        f"已提交入库（media_id={media_id[:16]}...），但 IMA 列表延迟未立即显示；"
                        "请稍后点击「远程核对消项」确认，避免重复上传"
                    )
                    rec.last_error = "回查知识库列表暂未发现该条目（疑似 IMA 解析/入库延迟）"
                    self._repo.upsert_file(rec)
                    self._repo.add_log(
                        action="UPLOAD_VERIFY_DELAYED",
                        result="MANUAL_REQUIRED",
                        kb_id=self._kb_id,
                        file_uid=rec.file_uid,
                        file_name=rec.file_name,
                        detail=rec.pending_action,
                    )
                    summary.manual_queued += 1
                    continue

                rec.ima_kb_id = self._kb_id
                rec.ima_folder_id = target_folder_id or self._kb_id
                rec.ima_media_id = media_id
                rec.ima_remote_name = rec.file_name
                rec.sync_status = SyncStatus.SYNCED
                rec.pending_action = ""
                rec.last_error = ""
                rec.retry_count = 0
                rec.last_sync_at = utc_now_iso()
                self._repo.upsert_file(rec)
                self._stability.forget(local_path)
                self._repo.add_log(
                    action="UPLOAD_NEW",
                    result="SUCCESS",
                    kb_id=self._kb_id,
                    file_uid=rec.file_uid,
                    file_name=rec.file_name,
                    detail=f"[{self._kb_name}] 已上传并回查确认入库 (media_id={media_id})",
                )
                summary.uploaded += 1
            except ImaUnsupportedFileError as exc:
                rec.sync_status = SyncStatus.MANUAL_REQUIRED
                rec.pending_action = str(exc)
                rec.last_error = ""
                self._repo.upsert_file(rec)
                self._repo.add_log(
                    action="PREFLIGHT_SKIP",
                    result="SKIPPED",
                    kb_id=self._kb_id,
                    file_uid=rec.file_uid,
                    file_name=rec.file_name,
                    detail=str(exc),
                )
                summary.manual_queued += 1
            except (ImaApiError, OSError, PermissionError) as exc:
                rec.sync_status = SyncStatus.FAILED
                rec.retry_count += 1
                rec.last_error = str(exc)
                self._repo.upsert_file(rec)
                self._repo.add_log(
                    action="UPLOAD_NEW",
                    result="FAILED",
                    kb_id=self._kb_id,
                    file_uid=rec.file_uid,
                    file_name=rec.file_name,
                    detail=str(exc),
                )
                summary.failed += 1

    def _verify_media_exists(self, media_id: str, *, folder_id: str = "") -> bool:
        """通过 get_knowledge_list 分页回查，确认 media_id 真实存在于目标目录（带延迟重试）。"""
        for attempt in range(1, self._verify_retries + 1):
            cursor = ""
            while True:
                resp = self._client.get_knowledge_list(
                    self._kb_id,
                    folder_id=folder_id,
                    cursor=cursor,
                    limit=50,
                )
                data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
                items = data.get("knowledge_list") or []
                for item in items:
                    if str(item.get("media_id") or "") == media_id:
                        return True
                if bool(data.get("is_end", True)):
                    break
                next_cursor = str(data.get("next_cursor") or "")
                if not next_cursor or next_cursor == cursor:
                    break
                cursor = next_cursor
            if attempt < self._verify_retries and self._verify_interval_seconds > 0:
                time.sleep(self._verify_interval_seconds)
        return False

    # ------------------------------------------------------------------
    # 目录级同步：整目录改名优化、空目录同步、云端空壳清理与历史积压自愈
    # ------------------------------------------------------------------
    def _try_auto_rename_folders(
        self,
        events: List[ChangeEvent],
        active_records: List[FileRecord],
        local_dirs_set: set[str],
        summary: SyncCycleSummary,
    ) -> List[ChangeEvent]:
        """识别整目录重命名（如 50 个文件整体从 `旧目录/...` 迁至 `新目录/...`），直接一次重命名 IMA 文件夹。"""
        rename_fn = getattr(self._desktop_operator, "rename_folder", None)
        if not callable(rename_fn):
            return events

        folder_map = self._load_folder_map()
        if not folder_map:
            return events

        # 收集所有 (old_prefix, new_prefix) 候选
        candidates: Dict[tuple[str, str], List[ChangeEvent]] = {}
        for ev in events:
            if (
                ev.change_type != ChangeType.MOVED
                or ev.db_record is None
                or ev.local_file is None
                or not ev.db_record.ima_media_id
                or ev.db_record.sync_status == SyncStatus.IGNORED
            ):
                continue
            old_dir = ev.db_record.rel_dir
            new_dir = ev.local_file.rel_dir
            if not old_dir or not new_dir or old_dir == new_dir:
                continue
            old_parts = old_dir.split("/")
            new_parts = new_dir.split("/")
            if len(old_parts) != len(new_parts):
                continue
            diff_indices = [i for i, (a, b) in enumerate(zip(old_parts, new_parts)) if a != b]
            if len(diff_indices) != 1:
                continue
            idx = diff_indices[0]
            old_prefix = "/".join(old_parts[: idx + 1])
            new_prefix = "/".join(new_parts[: idx + 1])
            candidates.setdefault((old_prefix, new_prefix), []).append(ev)

        if not candidates:
            return events

        consumed_uids: set[str] = set()
        # 按目录深度由浅入深处理
        for (old_prefix, new_prefix), matched_events in sorted(
            candidates.items(), key=lambda kv: kv[0][0].count("/")
        ):
            if old_prefix in local_dirs_set or new_prefix not in local_dirs_set:
                continue
            old_fid = folder_map.get(old_prefix, "")
            if not old_fid or new_prefix in folder_map:
                continue

            # 校验该旧目录下所有活跃已跟踪文件都整体随目录改名迁移，无残留
            under_old = [
                r
                for r in active_records
                if r.sync_status not in (SyncStatus.IGNORED, SyncStatus.DELETED)
                and (r.rel_dir == old_prefix or r.rel_dir.startswith(old_prefix + "/"))
            ]
            matched_uids = {ev.db_record.file_uid for ev in matched_events if ev.db_record is not None}
            if not under_old or any(r.file_uid not in matched_uids for r in under_old):
                continue

            parts_old = old_prefix.split("/")
            parts_new = new_prefix.split("/")
            parent_dir = "/".join(parts_old[:-1])
            old_seg = parts_old[-1]
            new_seg = parts_new[-1]

            try:
                self._assert_safe_target_kb()
                self._call_op(
                    rename_fn,
                    self._kb_name,
                    parent_dir,
                    old_name=old_seg,
                    new_name=new_seg,
                    folder_id=old_fid,
                    kb_id=self._kb_id,
                )
            except Exception as exc:
                logger.warning(
                    "[%s] 整目录重命名 `%s` -> `%s` 失败，回退至逐文件移动: %s",
                    self._kb_name,
                    old_prefix,
                    new_prefix,
                    exc,
                )
                continue

            # 原子更新目录映射与所有下属文件记录
            self._repo.rename_folder_prefix(self._kb_id, old_prefix, new_prefix)
            folder_map = self._load_folder_map()
            now_iso = utc_now_iso()
            for ev in matched_events:
                assert ev.db_record is not None and ev.local_file is not None
                rec = ev.db_record
                lf = ev.local_file
                rec.local_abs_path = str(lf.abs_path)
                rec.rel_path = lf.rel_path
                rec.rel_dir = lf.rel_dir
                rec.file_name = lf.file_name
                rec.mtime_ns = lf.mtime_ns
                rec.ntfs_file_index = lf.ntfs_file_index
                rec.ima_folder_id = folder_map.get(lf.rel_dir, rec.ima_folder_id)
                rec.sync_status = SyncStatus.SYNCED
                rec.pending_action = ""
                rec.last_error = ""
                rec.last_sync_at = now_iso
                self._repo.upsert_file(rec)
                consumed_uids.add(rec.file_uid)

            summary.folders_renamed += 1
            self._repo.add_log(
                action="AUTO_RENAME_FOLDER",
                result="SUCCESS",
                kb_id=self._kb_id,
                file_name=new_prefix,
                detail=(
                    f"[{self._kb_name}] 检测到整目录改名 `{old_prefix}` -> `{new_prefix}`，"
                    f"已一步重命名 IMA 文件夹（同步 {len(matched_events)} 个文件，无空壳残留）"
                ),
            )

        if not consumed_uids:
            return events
        return [
            ev
            for ev in events
            if not (ev.db_record is not None and ev.db_record.file_uid in consumed_uids)
        ]

    def _auto_heal_manual_records(self, summary: SyncCycleSummary) -> None:
        """桌面端自动化就绪时，自动自愈此前积压的 `MANUAL_REQUIRED` 记录（不自动覆盖未确认的同名冲突）。"""
        manuals = self._repo.list_files_by_status(SyncStatus.MANUAL_REQUIRED, kb_id=self._kb_id or None)
        for rec in manuals:
            if self._paused:
                break
            action_txt = rec.pending_action or ""
            # 不支持格式/超限文件、首次初始化多同名冲突、延迟核对或需清理旧版副本的记录，不自动静默吞掉
            if (
                "不受腾讯 IMA" in action_txt
                or "体积超限" in action_txt
                or "同名文件" in action_txt
                or "延迟未立即显示" in action_txt
                or "移除旧版" in action_txt
            ):
                continue
            if not rec.ima_media_id:
                if self._can_auto_create_folders() and ("目标子目录" in action_txt or not action_txt):
                    rec.sync_status = SyncStatus.NEW_PENDING
                    rec.pending_action = ""
                    rec.last_error = ""
                    self._repo.upsert_file(rec)
                continue
            try:
                if self.auto_resolve_manual_file(rec.file_uid, allow_overwrite_conflict=False):
                    summary.manual_healed += 1
            except Exception as exc:
                logger.debug("[%s] 自愈历史待处理项 `%s` 暂未完成: %s", self._kb_name, rec.file_name, exc)

    def _sync_empty_and_orphan_folders(
        self,
        local_dirs: List[str],
        local_dirs_set: set[str],
        summary: SyncCycleSummary,
    ) -> None:
        """同步创建本地空文件夹，并安全清理本地已删除且云端已 100% 清空的空壳文件夹。"""
        folder_map = self._load_folder_map()

        # 1. 本地存在（含空目录）但云端尚无映射 -> 自动新建
        for ldir in local_dirs:
            if self._paused:
                break
            if ldir in folder_map:
                continue
            try:
                self._ensure_remote_folder(ldir, folder_map, summary)
            except Exception as exc:
                logger.warning("[%s] 自动同步空目录 `%s` 失败: %s", self._kb_name, ldir, exc)

        # 2. 清理本地已消失且云端已清空的空壳目录（策略为 keep_remote 或未初始化时绝不删）
        delete_folder_fn = getattr(self._desktop_operator, "delete_folder", None)
        if (
            not callable(delete_folder_fn)
            or self._config.delete_policy == "keep_remote"
            or not self._repo.is_kb_initialized(self._kb_id)
        ):
            return

        tracked_folders = self._repo.list_folders(kb_id=self._kb_id or None)
        orphan_folders = [
            f for f in tracked_folders if f.rel_dir_path and f.ima_folder_id and f.rel_dir_path not in local_dirs_set
        ]
        # 从最深子目录开始删，保证父目录随后变空也能一并清理
        orphan_folders.sort(key=lambda f: f.rel_dir_path.count("/"), reverse=True)

        for f in orphan_folders:
            if self._paused:
                break
            try:
                resp = self._client.get_knowledge_list(
                    self._kb_id,
                    folder_id=f.ima_folder_id,
                    cursor="",
                    limit=5,
                )
                data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
                items = data.get("knowledge_list") or data.get("list") or []
                if items:
                    # 云端目录非空（可能仍有仅云端文件或待确认删除文件），绝不删除
                    continue

                parts = f.rel_dir_path.split("/")
                parent_dir = "/".join(parts[:-1])
                folder_name = parts[-1]
                self._assert_safe_target_kb()
                self._call_op(
                    delete_folder_fn,
                    self._kb_name,
                    parent_dir,
                    folder_name=folder_name,
                    folder_id=f.ima_folder_id,
                    kb_id=self._kb_id,
                )
                self._repo.delete_folder(self._kb_id, f.rel_dir_path)
                summary.folders_deleted += 1
                self._repo.add_log(
                    action="AUTO_DELETE_EMPTY_FOLDER",
                    result="SUCCESS",
                    kb_id=self._kb_id,
                    file_name=f.rel_dir_path,
                    detail=f"[{self._kb_name}] 本地目录已删除且云端已清空，已自动清理空壳文件夹 `{f.rel_dir_path}`",
                )
            except Exception as exc:
                logger.warning("[%s] 清理云端空壳文件夹 `%s` 失败: %s", self._kb_name, f.rel_dir_path, exc)

    def auto_resolve_manual_file(
        self,
        file_uid: str,
        *,
        allow_overwrite_conflict: bool = True,
    ) -> bool:
        """一键自动修复单条 `MANUAL_REQUIRED` / `FAILED` 记录（支持建目录上传、自动改名/移动、内容覆盖与同名冲突以本地覆盖）。"""
        rec = self._repo.get_file(file_uid)
        if not rec or rec.sync_status not in (SyncStatus.MANUAL_REQUIRED, SyncStatus.FAILED):
            return False
        if not self._desktop_ready() or self._desktop_operator is None:
            raise ImaDesktopAutomationError(
                "尚未启用本机 IMA 桌面端自动化，无法自动修复（可在「设置 → 同步与安全」开启）"
            )

        local_path = Path(rec.local_abs_path)
        if not local_path.is_file():
            raise ImaDesktopAutomationError(f"本地文件不存在，无法自动同步：{rec.local_abs_path}")

        self._assert_safe_target_kb()
        folder_map = self._load_folder_map()
        target_folder_id = ""
        if rec.rel_dir:
            target_folder_id = self._ensure_remote_folder(rec.rel_dir, folder_map)
            if not target_folder_id:
                raise ImaDesktopAutomationError(f"无法确保目标目录 `{rec.rel_dir}` 在 IMA 中存在")

        # 情况 1：尚未关联云端 media_id（缺目录、上传失败、或首次初始化多同名冲突）
        if not rec.ima_media_id:
            action_txt = rec.pending_action or ""
            is_conflict = "同名" in action_txt
            if is_conflict and not allow_overwrite_conflict:
                return False

            preflight_check_file(local_path)
            all_remote = self._client.list_all_knowledge_items(self._kb_id, recursive=True)
            conflict_mids = [
                (str(it.get("media_id") or ""), str(it.get("normalized_title") or rec.file_name))
                for it in all_remote
                if not it.get("is_folder")
                and str(it.get("remote_rel_dir") or "") == rec.rel_dir
                and str(it.get("normalized_title") or "") == rec.file_name
                and str(it.get("media_id") or "")
            ]

            upload_res = self._client.upload_file(
                local_path,
                knowledge_base_id=self._kb_id,
                folder_id=target_folder_id,
            )
            new_mid = str(upload_res["media_id"])
            if not self._verify_media_exists(new_mid, folder_id=target_folder_id):
                raise ImaDesktopAutomationError("文件已提交上传，但云端列表暂未刷出，请稍后重试")

            # 若为同名冲突以本地覆盖，上传新版确认后再清理所有旧同名副本
            if is_conflict and conflict_mids:
                for old_mid, old_title in conflict_mids:
                    if old_mid != new_mid:
                        self._call_op(
                            self._desktop_operator.delete_item,
                            self._kb_name,
                            rec.rel_dir,
                            media_id=old_mid,
                            item_name=old_title,
                            folder_ids=folder_map,
                            kb_id=self._kb_id,
                        )

            rec.ima_kb_id = self._kb_id
            rec.ima_folder_id = target_folder_id or self._kb_id
            rec.ima_media_id = new_mid
            rec.ima_remote_name = rec.file_name
            rec.sync_status = SyncStatus.SYNCED
            rec.pending_action = ""
            rec.last_error = ""
            rec.retry_count = 0
            rec.last_sync_at = utc_now_iso()
            self._repo.upsert_file(rec)
            self._repo.add_log(
                action="AUTO_OVERWRITE_CONFLICT" if is_conflict else "AUTO_HEAL_UPLOAD",
                result="SUCCESS",
                kb_id=self._kb_id,
                file_uid=rec.file_uid,
                file_name=rec.file_name,
                detail=f"[{self._kb_name}] 已自动完成上传对齐（media_id={new_mid[:16]}...）",
            )
            return True

        # 情况 2：已有 media_id -> 查询云端真实状态，按需自动移动 / 重命名 / 覆盖更新
        all_remote = self._client.list_all_knowledge_items(self._kb_id, recursive=True)
        remote = next(
            (it for it in all_remote if not it.get("is_folder") and str(it.get("media_id") or "") == rec.ima_media_id),
            None,
        )
        if remote is None:
            # 云端已不存在该 media_id，改为重新上传
            rec.ima_media_id = ""
            self._repo.upsert_file(rec)
            return self.auto_resolve_manual_file(file_uid, allow_overwrite_conflict=allow_overwrite_conflict)

        r_dir = str(remote.get("remote_rel_dir") or "")
        r_title = str(remote.get("normalized_title") or rec.ima_remote_name or rec.file_name)
        action_txt = rec.pending_action or ""

        # 旧版残留清理（此前新版已入库，但删旧版失败）-> 删除同目录同名的其他旧 media_id
        if "移除旧版" in action_txt:
            stale_mids = [
                (str(it.get("media_id") or ""), str(it.get("normalized_title") or r_title))
                for it in all_remote
                if not it.get("is_folder")
                and str(it.get("remote_rel_dir") or "") == r_dir
                and str(it.get("normalized_title") or "") == r_title
                and str(it.get("media_id") or "") not in ("", rec.ima_media_id)
            ]
            for stale_mid, stale_title in stale_mids:
                self._call_op(
                    self._desktop_operator.delete_item,
                    self._kb_name,
                    r_dir,
                    media_id=stale_mid,
                    item_name=stale_title,
                    folder_ids=folder_map,
                    kb_id=self._kb_id,
                )
            rec.sync_status = SyncStatus.SYNCED
            rec.pending_action = ""
            rec.last_error = ""
            rec.last_sync_at = utc_now_iso()
            self._repo.upsert_file(rec)
            self._repo.add_log(
                action="AUTO_CLEAN_STALE_VERSION",
                result="SUCCESS",
                kb_id=self._kb_id,
                file_uid=rec.file_uid,
                file_name=rec.file_name,
                detail=f"[{self._kb_name}] 已自动清理残留旧版（共 {len(stale_mids)} 个）",
            )
            return True

        # 内容更新类积压 -> 传新版删旧版
        if "内容已更新" in action_txt or "SHA-256" in action_txt:
            if not self._can_auto_update_content():
                return False
            preflight_check_file(local_path)
            upload_res = self._client.upload_file(
                local_path,
                knowledge_base_id=self._kb_id,
                folder_id=target_folder_id,
            )
            new_mid = str(upload_res["media_id"])
            if not self._verify_media_exists(new_mid, folder_id=target_folder_id):
                raise ImaDesktopAutomationError("新版上传后列表暂未刷出，已暂缓删除旧版")
            old_mid = rec.ima_media_id
            self._call_op(
                self._desktop_operator.delete_item,
                self._kb_name,
                r_dir,
                media_id=old_mid,
                item_name=r_title,
                folder_ids=folder_map,
                kb_id=self._kb_id,
            )
            rec.ima_media_id = new_mid
            rec.ima_folder_id = target_folder_id or self._kb_id
            rec.ima_remote_name = rec.file_name
            rec.sync_status = SyncStatus.SYNCED
            rec.pending_action = ""
            rec.last_error = ""
            rec.last_sync_at = utc_now_iso()
            self._repo.upsert_file(rec)
            self._repo.add_log(
                action="AUTO_HEAL_UPDATE",
                result="SUCCESS",
                kb_id=self._kb_id,
                file_uid=rec.file_uid,
                file_name=rec.file_name,
                detail=f"[{self._kb_name}] 已自动补齐内容覆盖更新（新 media_id={new_mid[:16]}...）",
            )
            return True

        # 目录或文件名不一致 -> 自动移动 / 重命名
        if r_dir != rec.rel_dir:
            if not self._can_auto_rename_move():
                return False
            self._call_op(
                self._desktop_operator.move_item,
                self._kb_name,
                r_dir,
                rec.rel_dir,
                media_id=rec.ima_media_id,
                item_name=r_title,
                folder_ids=folder_map,
                kb_id=self._kb_id,
            )
            r_dir = rec.rel_dir

        if r_title != rec.file_name:
            if not self._can_auto_rename_move():
                return False
            self._call_op(
                self._desktop_operator.rename_item,
                self._kb_name,
                r_dir,
                media_id=rec.ima_media_id,
                old_name=r_title,
                new_name=rec.file_name,
                folder_ids=folder_map,
                kb_id=self._kb_id,
            )

        rec.ima_remote_name = rec.file_name
        rec.ima_folder_id = target_folder_id or self._kb_id
        rec.sync_status = SyncStatus.SYNCED
        rec.pending_action = ""
        rec.last_error = ""
        rec.last_sync_at = utc_now_iso()
        self._repo.upsert_file(rec)
        self._repo.add_log(
            action="AUTO_HEAL_SYNC",
            result="SUCCESS",
            kb_id=self._kb_id,
            file_uid=rec.file_uid,
            file_name=rec.file_name,
            detail=f"[{self._kb_name}] 已自动补齐云端名称与目录一致",
        )
        return True

    def delete_remote_only_item(
        self,
        *,
        media_id: str,
        title: str,
        remote_rel_dir: str = "",
    ) -> bool:
        """在用户明确确认后，删除仅存在于 IMA 云端的多余文件。"""
        if not self._desktop_ready() or self._desktop_operator is None:
            raise ImaDesktopAutomationError(
                "尚未开启并授权 IMA 后台静默 API，无法删除云端文件（可在「设置 → 同步与安全」扫码授权）"
            )
        self._assert_safe_target_kb()
        folder_map = self._load_folder_map()
        self._call_op(
            self._desktop_operator.delete_item,
            self._kb_name,
            remote_rel_dir,
            media_id=media_id,
            item_name=title,
            folder_ids=folder_map,
            kb_id=self._kb_id,
        )
        self._repo.add_log(
            action="DELETE_REMOTE_ONLY",
            result="SUCCESS",
            kb_id=self._kb_id,
            file_name=title,
            detail=f"[{self._kb_name}] 已删除仅云端多余文件 `{remote_rel_dir + '/' if remote_rel_dir else ''}{title}`",
        )
        return True

    # ------------------------------------------------------------------
    # 人工确认、后台一键删除与远程对账消项
    # ------------------------------------------------------------------
    def _process_expired_delete_candidates(self, summary: SyncCycleSummary) -> None:
        """当用户显式开启宽限期满自动删除时，对已超宽限期的 DELETE_CANDIDATE 自动执行云端删除。"""
        now_iso = utc_now_iso()
        candidates = self._repo.list_files_by_status(
            SyncStatus.DELETE_CANDIDATE,
            kb_id=self._kb_id or None,
        )
        for rec in candidates:
            if self._paused:
                break
            grace = str(rec.delete_grace_until or "").strip()
            if grace and grace > now_iso:
                continue
            try:
                if self.execute_delete_candidate(rec.file_uid):
                    summary.auto_deleted += 1
            except Exception as exc:
                logger.warning("[%s] 自动删除过期候选项 `%s` 失败: %s", self._kb_name, rec.file_name, exc)

    def execute_delete_candidate(self, file_uid: str) -> bool:
        """通过 IMA 后台静默 API 立即执行指定 DELETE_CANDIDATE 的云端删除。"""
        rec = self._repo.get_file(file_uid)
        if not rec or rec.sync_status != SyncStatus.DELETE_CANDIDATE:
            return False
        if not self._desktop_ready() or self._desktop_operator is None:
            raise ImaDesktopAutomationError(
                "尚未开启并授权 IMA 后台静默 API，无法自动删除云端文件（可在「设置 → 同步与安全」扫码授权）"
            )

        self._assert_safe_target_kb()
        folder_map = self._load_folder_map()
        if rec.ima_media_id:
            self._call_op(
                self._desktop_operator.delete_item,
                self._kb_name,
                rec.rel_dir,
                media_id=rec.ima_media_id,
                item_name=rec.ima_remote_name or rec.file_name,
                folder_ids=folder_map,
                kb_id=self._kb_id,
            )

        rec.sync_status = SyncStatus.DELETED
        rec.delete_grace_until = None
        rec.pending_action = ""
        rec.last_error = ""
        rec.last_sync_at = utc_now_iso()
        self._repo.upsert_file(rec)
        self._repo.add_log(
            action="AUTO_DELETE",
            result="SUCCESS",
            kb_id=self._kb_id,
            file_uid=rec.file_uid,
            file_name=rec.file_name,
            detail=f"[{self._kb_name}] 已通过后台静默 API 删除云端文件并归档",
        )
        return True

    def cancel_delete_candidate(self, file_uid: str) -> bool:
        """用户取消删除提醒，保留云端文件。"""
        rec = self._repo.get_file(file_uid)
        if not rec or rec.sync_status != SyncStatus.DELETE_CANDIDATE:
            return False
        rec.sync_status = SyncStatus.IGNORED
        rec.delete_grace_until = None
        rec.pending_action = "已取消删除提醒并保留 IMA 云端文件"
        self._repo.upsert_file(rec)
        self._repo.add_log(
            action="CANCEL_DELETE",
            result="SUCCESS",
            kb_id=self._kb_id,
            file_uid=rec.file_uid,
            file_name=rec.file_name,
            detail="已取消删除提醒，保留 IMA 云端文件",
        )
        return True

    def ignore_file(self, file_uid: str) -> bool:
        """将选中文件设为忽略，不再出现在待处理清单或重复尝试上传。"""
        rec = self._repo.get_file(file_uid)
        if not rec or rec.sync_status == SyncStatus.IGNORED:
            return False
        rec.sync_status = SyncStatus.IGNORED
        rec.delete_grace_until = None
        rec.pending_action = "已手动忽略，不再同步"
        rec.last_error = ""
        self._repo.upsert_file(rec)
        self._repo.add_log(
            action="IGNORE_FILE",
            result="SUCCESS",
            kb_id=self._kb_id,
            file_uid=rec.file_uid,
            file_name=rec.file_name,
            detail="用户已设为忽略，后续不再提示同步",
        )
        return True

    def unignore_file(self, file_uid: str) -> bool:
        """取消忽略，让该文件重新参与同步检测。"""
        rec = self._repo.get_file(file_uid)
        if not rec or rec.sync_status != SyncStatus.IGNORED:
            return False
        rec.sync_status = SyncStatus.SYNCED if rec.ima_media_id else SyncStatus.NEW_PENDING
        rec.pending_action = ""
        rec.last_error = ""
        self._repo.upsert_file(rec)
        self._repo.add_log(
            action="UNIGNORE_FILE",
            result="SUCCESS",
            kb_id=self._kb_id,
            file_uid=rec.file_uid,
            file_name=rec.file_name,
            detail="已取消忽略，重新加入同步",
        )
        return True

    def reconcile_with_remote(self) -> Dict[str, int]:
        """重新拉取目标 IMA 知识库快照，自动核销用户在客户端手动完成的改名、移动、建目录与删除。"""
        all_remote = self._client.list_all_knowledge_items(self._kb_id, recursive=True)
        remote_by_media_id: Dict[str, Dict] = {}
        remote_folders_by_path: Dict[str, str] = {}

        for item in all_remote:
            if item.get("is_folder"):
                rel_dir = str(item.get("remote_rel_dir") or "")
                title = str(item.get("normalized_title") or "")
                full_path = f"{rel_dir}/{title}".strip("/") if title else rel_dir
                if full_path and item.get("folder_id"):
                    remote_folders_by_path[full_path] = str(item["folder_id"])
            else:
                mid = str(item.get("media_id") or "")
                if mid:
                    remote_by_media_id[mid] = item

        resolved_manual = 0
        confirmed_deleted = 0

        for path_str, fid in remote_folders_by_path.items():
            self._repo.upsert_folder(
                FolderRecord(
                    rel_dir_path=path_str,
                    ima_kb_id=self._kb_id,
                    ima_folder_id=fid,
                    status="SYNCED",
                )
            )

        for rec in self._repo.list_files_by_status(
            SyncStatus.MANUAL_REQUIRED,
            SyncStatus.DELETE_CANDIDATE,
            kb_id=self._kb_id or None,
        ):
            if rec.sync_status == SyncStatus.DELETE_CANDIDATE:
                if rec.ima_media_id and rec.ima_media_id not in remote_by_media_id:
                    rec.sync_status = SyncStatus.DELETED
                    rec.pending_action = ""
                    rec.delete_grace_until = None
                    rec.last_sync_at = utc_now_iso()
                    self._repo.upsert_file(rec)
                    self._repo.add_log(
                        action="RECONCILE_DELETE",
                        result="SUCCESS",
                        kb_id=self._kb_id,
                        file_uid=rec.file_uid,
                        file_name=rec.file_name,
                        detail=f"[{self._kb_name}] 远程核验确认文件已从 IMA 移除，归档为 DELETED",
                    )
                    confirmed_deleted += 1
                continue

            remote = remote_by_media_id.get(rec.ima_media_id)
            if remote is not None:
                r_title = str(remote.get("normalized_title") or "")
                r_dir = str(remote.get("remote_rel_dir") or "")
                if r_title == rec.file_name and r_dir == rec.rel_dir:
                    rec.ima_remote_name = r_title
                    rec.ima_folder_id = str(remote.get("parent_folder_id") or rec.ima_folder_id)
                    rec.sync_status = SyncStatus.SYNCED
                    rec.pending_action = ""
                    rec.last_sync_at = utc_now_iso()
                    self._repo.upsert_file(rec)
                    self._repo.add_log(
                        action="RECONCILE_MANUAL",
                        result="SUCCESS",
                        kb_id=self._kb_id,
                        file_uid=rec.file_uid,
                        file_name=rec.file_name,
                        detail=f"[{self._kb_name}] 远程核验确认改名/移动已一致，自动更新为 SYNCED",
                    )
                    resolved_manual += 1
            elif not rec.ima_media_id and (
                not rec.rel_dir or rec.rel_dir in remote_folders_by_path
            ):
                rec.sync_status = SyncStatus.NEW_PENDING
                rec.pending_action = ""
                self._repo.upsert_file(rec)
                resolved_manual += 1

        return {
            "resolved_manual": resolved_manual,
            "confirmed_deleted": confirmed_deleted,
            "folders_synced": len(remote_folders_by_path),
        }
