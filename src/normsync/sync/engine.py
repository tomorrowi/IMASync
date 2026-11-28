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
from normsync.ima.exceptions import ImaApiError, ImaUnsupportedFileError
from normsync.scanner.local_scanner import SkippedFilesSummary, scan_directories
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


class SyncEngine:
    """面向单个目标知识库（支持绑定多个本地目录）的同步引擎。"""

    def __init__(
        self,
        *,
        config: SyncConfig,
        repo: SyncRepository,
        client: ImaOpenApiClient,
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

            # 2. 本地多目录扫描（自动跳过临时文件与 DWG/ZIP 等不支持格式）
            skipped_summary = SkippedFilesSummary()
            local_files = scan_directories(
                root_dirs,
                config=self._scan_config,
                compute_hash=True,
                skipped=skipped_summary,
            )
            self._last_skipped = skipped_summary
            summary.scanned_local = len(local_files)

            # 3. 身份变化识别（相对路径 + NTFS FileIndex + SHA-256）
            events = detect_changes(local_files, active_records)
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

            # 4. 删除保护判定（严禁直接删除）
            if missing_records:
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
                            rec.pending_action = (
                                f"本地已删除，进入待删除清单（宽限期至 {del_res.grace_until_iso}），"
                                "需人工确认后在 IMA 端删除"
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

            # 5. 执行所有 NEW_PENDING / FAILED（尚无 media_id）的安全上传
            self._process_pending_uploads(summary)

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
                if not target_folder_id:
                    rec.sync_status = SyncStatus.MANUAL_REQUIRED
                    rec.pending_action = (
                        f"目标子目录 `{rec.rel_dir}` 尚未在 IMA 中建立映射（IMA 建目录 API 未验证），"
                        "请在 IMA 中创建对应文件夹后重新核对"
                    )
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
    # 人工确认与远程对账消项
    # ------------------------------------------------------------------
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
