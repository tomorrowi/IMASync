"""UI 与多知识库同步引擎之间的线程安全业务控制器。

支持：
1. 管理多个 IMA 知识库的独立同步任务（每个知识库拥有独立的引擎、目录监控与状态隔离）。
2. 单个知识库绑定一个或多个本地目录。
3. 配置持久化与跨电脑 JSON 迁移（绝不含密钥）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
from pathlib import Path
import threading
from typing import Any, Callable, Dict, List, Optional, Sequence

from normsync.config import (
    IMA_SUPPORTED_EXTENSIONS,
    KbSyncTask,
    SyncConfig,
    default_config_file,
    default_db_file,
)
from normsync.credentials import (
    CredentialStatus,
    ImaCredentials,
    ImaWebSession,
    LocalCredentialCandidate,
    WebSessionStatus,
    delete_credentials,
    delete_web_session,
    discover_local_ima_credentials,
    get_credential_status,
    get_web_session_status,
    load_credentials,
    parse_web_session_text,
    save_credentials,
    save_web_session,
)
from normsync.db.models import FileRecord, SyncLogEntry, SyncStats, SyncStatus
from normsync.db.repository import SyncRepository
from normsync.ima.backend_operator import ImaBackendOperator, launch_qr_login_flow
from normsync.ima.client import ImaOpenApiClient
from normsync.ima.desktop_operator import (
    DesktopOperatorStatus,
    ImaDesktopOperatorProtocol,
)
from normsync.scanner.local_scanner import SkippedFilesSummary, collect_skipped_files
from normsync.sync.engine import SyncCycleSummary, SyncEngine
from normsync.sync.initializer import InitialSyncPlan, InitialSyncPlanner
from normsync.sync.watcher import WpsDirectoryWatcher

logger = logging.getLogger("normsync.ui.controller")

ALL_KBS_SCOPE = "__ALL__"

FILE_FILTER_ACTIONABLE = "actionable"
FILE_FILTER_PENDING = "pending"
FILE_FILTER_MANUAL_DEL = "manual_del"
FILE_FILTER_FAILED = "failed"
FILE_FILTER_SYNCED = "synced"
FILE_FILTER_IGNORED = "ignored"
FILE_FILTER_ALL = "all"
FILE_FILTER_UNSUPPORTED = "unsupported"
FILE_FILTER_REMOTE_ONLY = "remote_only"

PENDING_STATUSES = (
    SyncStatus.NEW_PENDING,
    SyncStatus.CONTENT_CHANGED,
    SyncStatus.RENAMED,
    SyncStatus.MOVED,
    SyncStatus.SYNCING,
)
MANUAL_DEL_STATUSES = (
    SyncStatus.MANUAL_REQUIRED,
    SyncStatus.DELETE_CANDIDATE,
)
ACTIONABLE_STATUSES = PENDING_STATUSES + MANUAL_DEL_STATUSES + (SyncStatus.FAILED,)


@dataclass
class DashboardSnapshot:
    """主界面实时状态面板快照（支持单知识库视角或全部知识库聚合视角）。"""

    scope_kb_id: str = ""
    wps_root_dir: str = ""  # 兼容旧单测：首个本地目录展示文本
    local_dirs: List[str] = field(default_factory=list)
    ima_kb_name: str = ""
    ima_kb_id: str = ""
    run_state: str = "未启动"
    pause_reason: str = ""
    last_sync_at: str = "尚未同步"
    is_initialized: bool = False
    wps_file_count: int = 0
    ima_file_count: int = 0
    task_count: int = 0
    stats: SyncStats = field(default_factory=SyncStats)
    remote_only_items: List[Dict[str, Any]] = field(default_factory=list)


class AppController:
    """IMA Sync 多知识库桌面应用主控制器。"""

    def __init__(
        self,
        *,
        config_path: Optional[Path] = None,
        db_path: Optional[Path] = None,
        client_factory: Optional[Callable[[], ImaOpenApiClient]] = None,
        desktop_operator_factory: Optional[Callable[[], Optional[ImaDesktopOperatorProtocol]]] = None,
    ) -> None:
        self._config_path = config_path or default_config_file()
        self._db_path = db_path or default_db_file()
        self._repo = SyncRepository(self._db_path)
        self._config = self._load_or_default_config()
        self._client_factory = client_factory or self._default_client_factory
        self._backend_operator = ImaBackendOperator(kb_id_resolver=self._resolve_kb_id_by_name)
        self._custom_operator_factory = desktop_operator_factory
        self._desktop_operator_factory = desktop_operator_factory or self._default_desktop_operator_factory

        self._engines: Dict[str, SyncEngine] = {}
        self._watchers: Dict[str, List[WpsDirectoryWatcher]] = {}
        self._stability_timers: Dict[str, threading.Timer] = {}
        self._running_kbs: set[str] = set()
        self._lock = threading.RLock()

        self._last_remote_counts: Dict[str, int] = {}
        self._last_remote_only: Dict[str, List[Dict[str, Any]]] = {}
        self._last_skipped: Dict[str, SkippedFilesSummary] = {}
        self._scanning_skipped_kbs: set[str] = set()

        # 启动时自动清理历史数据库中未上传的不支持格式（如 DWG / ZIP），不再污染待处理清单
        purged = self._repo.purge_unsupported_unsynced_files(IMA_SUPPORTED_EXTENSIONS)
        if purged > 0:
            logger.info("启动自动清理 %d 条历史不支持格式（如 DWG/ZIP）的未上传记录", purged)

    def _load_or_default_config(self) -> SyncConfig:
        if self._config_path.is_file():
            try:
                return SyncConfig.load_json(self._config_path)
            except Exception as exc:
                logger.warning("加载配置文件失败，将使用默认配置: %s", exc)
        return SyncConfig()

    @staticmethod
    def _default_client_factory() -> ImaOpenApiClient:
        creds = load_credentials()
        return ImaOpenApiClient(creds)

    def _resolve_kb_id_by_name(self, kb_name: str) -> str:
        want = str(kb_name or "").strip()
        for task in self._config.kb_tasks:
            if task.ima_kb_name.strip() == want and task.ima_kb_id.strip():
                return task.ima_kb_id.strip()
        if self._config.ima_kb_name.strip() == want and self._config.ima_kb_id.strip():
            return self._config.ima_kb_id.strip()
        return ""

    def _default_desktop_operator_factory(self) -> Optional[ImaDesktopOperatorProtocol]:
        if not self._config.desktop_automation_enabled:
            return None
        return self._backend_operator

    def get_desktop_operator_status(self) -> DesktopOperatorStatus:
        """检测独立后台静默 API 会话可用性（非侵入式）。"""
        if self._custom_operator_factory is not None:
            op = self._custom_operator_factory()
            if op is not None:
                return op.check_available()
        return self._backend_operator.check_available()

    def test_desktop_operator_connection(self) -> tuple[bool, str]:
        """主动连通测试：验证 IMA 后台静默 API 会话有效（必要时自动续期小票）。"""
        if self._custom_operator_factory is not None:
            op = self._custom_operator_factory()
            test_fn = getattr(op, "test_connection", None)
            if callable(test_fn):
                return test_fn()
        return self._backend_operator.test_connection()

    @staticmethod
    def get_web_session_status() -> WebSessionStatus:
        """查询本机 Windows 凭据管理器中保存的 IMA 后台静默 API 授权状态。"""
        return get_web_session_status()

    def authorize_web_session_via_qr(self, *, timeout_seconds: float = 180.0) -> tuple[ImaWebSession, str]:
        """弹出一次性隔离扫码窗口完成授权，加密保存会话并立即在线验证连通性。"""
        session = launch_qr_login_flow(timeout_seconds=timeout_seconds)
        save_web_session(session)
        self.invalidate_clients()
        ok, msg = self._backend_operator.test_connection()
        if not ok:
            raise ValueError(f"扫码已完成但后台连通校验失败：{msg}")
        return session, msg

    def save_web_session_from_text(self, raw_text: str) -> tuple[ImaWebSession, str]:
        """从剪贴板文本智能解析并保存 IMA 后台 API 会话，同时在线验证有效性。"""
        session = parse_web_session_text(raw_text)
        save_web_session(session)
        self.invalidate_clients()
        ok, msg = self._backend_operator.test_connection()
        if not ok:
            delete_web_session()
            self.invalidate_clients()
            raise ValueError(f"已解析会话但后台接口验证未通过：{msg}")
        return session, msg

    def clear_web_session(self) -> None:
        """清除本机保存的 IMA 后台 API 授权会话。"""
        delete_web_session()
        self.invalidate_clients()

    @property
    def config(self) -> SyncConfig:
        return self._config

    @property
    def repo(self) -> SyncRepository:
        return self._repo

    # ------------------------------------------------------------------
    # 配置与多知识库任务管理
    # ------------------------------------------------------------------
    def save_config(self, new_config: SyncConfig) -> None:
        with self._lock:
            old = self._config
            engine_cfg_changed = (
                old.stability_seconds != new_config.stability_seconds
                or old.full_scan_interval_seconds != new_config.full_scan_interval_seconds
                or old.delete_max_batch_count != new_config.delete_max_batch_count
                or old.delete_max_batch_ratio != new_config.delete_max_batch_ratio
                or old.delete_grace_hours != new_config.delete_grace_hours
                or old.test_kb_only != new_config.test_kb_only
                or old.desktop_automation_enabled != new_config.desktop_automation_enabled
                or old.auto_create_folders != new_config.auto_create_folders
                or old.sync_empty_folders != new_config.sync_empty_folders
                or old.auto_rename_move != new_config.auto_rename_move
                or old.auto_update_content != new_config.auto_update_content
                or old.delete_policy != new_config.delete_policy
                or old.auto_delete_remote != new_config.auto_delete_remote
                or old.ima_exe_path != new_config.ima_exe_path
            )
            self._config = new_config
            self._config.save_json(self._config_path)
            # 未在运行的知识库直接清空引擎缓存；若同步核心参数变更，同步平滑重启运行中监控使其即时生效
            for kb_id in list(self._engines.keys()):
                if kb_id not in self._running_kbs:
                    self._engines.pop(kb_id, None)
            if engine_cfg_changed:
                for kb_id in list(self._running_kbs):
                    self._restart_watchers_if_running(kb_id)

    def invalidate_clients(self) -> None:
        """更新或清除 IMA 凭证后立即失效所有已缓存的引擎客户端，无需重启软件即可生效。"""
        with self._lock:
            self._backend_operator.invalidate()
            running = list(self._running_kbs)
            for kb_id in list(self._engines.keys()):
                if kb_id not in self._running_kbs:
                    self._engines.pop(kb_id, None)
            for kb_id in running:
                self._restart_watchers_if_running(kb_id)

    def export_config(self, target_path: Path) -> None:
        self._config.save_json(target_path)

    def import_config(self, source_path: Path) -> SyncConfig:
        loaded = SyncConfig.load_json(source_path)
        self.save_config(loaded)
        return loaded

    def save_api_credentials(self, client_id: str, api_key: str) -> None:
        save_credentials(client_id, api_key)
        self.invalidate_clients()

    def clear_api_credentials(self) -> None:
        delete_credentials()
        self.invalidate_clients()

    @staticmethod
    def get_credential_status() -> CredentialStatus:
        return get_credential_status()

    @staticmethod
    def discover_local_credentials() -> Optional[LocalCredentialCandidate]:
        return discover_local_ima_credentials()

    def import_local_credentials(self) -> LocalCredentialCandidate:
        found = discover_local_ima_credentials()
        if found is None:
            raise ValueError("未在本机 ~/.config/ima 目录或 IMA_OPENAPI_* 环境变量中检测到可用凭证。")
        save_credentials(found.client_id, found.api_key)
        self.invalidate_clients()
        return found

    def verify_credentials(
        self,
        *,
        client_id: Optional[str] = None,
        api_key: Optional[str] = None,
    ) -> List[Dict[str, str]]:
        """校验指定凭证（或本机已保存凭证）是否可正常连通 IMA OpenAPI，返回可访问的知识库列表。"""
        if client_id is not None and api_key is not None:
            client = ImaOpenApiClient(ImaCredentials(client_id=client_id.strip(), api_key=api_key.strip()))
        else:
            client = self._client_factory()
        resp = client.get_addable_knowledge_base_list(limit=50)
        data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
        raw_items = data.get("addable_knowledge_base_list") or data.get("list") or []
        results: List[Dict[str, str]] = []
        for item in raw_items:
            if isinstance(item, dict):
                results.append(
                    {
                        "id": str(item.get("id") or item.get("knowledge_base_id") or ""),
                        "name": str(item.get("name") or item.get("title") or "未命名知识库"),
                    }
                )
        return results

    def list_kb_tasks(self) -> List[KbSyncTask]:
        return list(self._config.kb_tasks)

    def get_kb_name(self, kb_id: str) -> str:
        task = self._config.get_task(kb_id)
        return task.ima_kb_name if task else (kb_id or "未命名")

    def upsert_kb_task(
        self,
        *,
        ima_kb_id: str,
        ima_kb_name: str,
        local_dirs: Sequence[str],
        enabled: bool = True,
    ) -> KbSyncTask:
        with self._lock:
            task = KbSyncTask(
                ima_kb_id=ima_kb_id.strip(),
                ima_kb_name=(ima_kb_name or ima_kb_id).strip(),
                local_dirs=[str(d).strip() for d in local_dirs if str(d).strip()],
                enabled=enabled,
            )
            self._config.upsert_task(task)
            self._config.save_json(self._config_path)
            self._restart_watchers_if_running(task.ima_kb_id)
            return task

    def add_dir_to_kb(self, kb_id: str, directory: str) -> KbSyncTask:
        with self._lock:
            task = self._config.get_task(kb_id)
            if task is None:
                raise ValueError(f"未找到知识库任务: {kb_id}")
            dirs = list(task.local_dirs) + [directory]
            self._last_skipped.pop(kb_id, None)
            return self.upsert_kb_task(
                ima_kb_id=task.ima_kb_id,
                ima_kb_name=task.ima_kb_name,
                local_dirs=dirs,
                enabled=task.enabled,
            )

    def remove_dir_from_kb(self, kb_id: str, directory: str) -> KbSyncTask:
        with self._lock:
            task = self._config.get_task(kb_id)
            if task is None:
                raise ValueError(f"未找到知识库任务: {kb_id}")
            target = directory.strip().lower()
            dirs = [d for d in task.local_dirs if d.strip().lower() != target]
            self._last_skipped.pop(kb_id, None)
            return self.upsert_kb_task(
                ima_kb_id=task.ima_kb_id,
                ima_kb_name=task.ima_kb_name,
                local_dirs=dirs,
                enabled=task.enabled,
            )

    def set_kb_enabled(self, kb_id: str, enabled: bool) -> None:
        with self._lock:
            task = self._config.get_task(kb_id)
            if task is None:
                return
            task.enabled = enabled
            self._config.save_json(self._config_path)
            if not enabled:
                self._stop_kb_watchers(kb_id)
                self._engines.pop(kb_id, None)

    def is_global_sync_running(self) -> bool:
        """当前是否存在至少一个正在主动运行（未暂停）的知识库监控。"""
        with self._lock:
            for kb_id in self._running_kbs:
                eng = self._engines.get(kb_id)
                if eng is None or not eng.is_paused:
                    return True
            return False

    def has_unstarted_enabled_kbs(self) -> bool:
        """是否存在已启用且绑定了目录、但尚未进入监控状态的知识库。"""
        with self._lock:
            for task in self._config.kb_tasks:
                if task.enabled and task.normalized_dirs() and task.ima_kb_id not in self._running_kbs:
                    return True
            return False

    def remove_kb_task(self, kb_id: str) -> bool:
        """移除知识库同步任务（仅移除本地同步配置，绝不删除本地文件或 IMA 云端文件）。"""
        with self._lock:
            self._stop_kb_watchers(kb_id)
            self._engines.pop(kb_id, None)
            self._last_remote_counts.pop(kb_id, None)
            self._last_remote_only.pop(kb_id, None)
            self._last_skipped.pop(kb_id, None)
            removed = self._config.remove_task(kb_id)
            if removed:
                self._config.save_json(self._config_path)
                self._repo.add_log(
                    action="REMOVE_KB_TASK",
                    result="INFO",
                    kb_id=kb_id,
                    detail="已从同步任务列表移除该知识库（本地与云端文件均未删除）",
                )
            return removed

    def fetch_knowledge_bases(self) -> List[Dict[str, str]]:
        """拉取账号下可添加的知识库列表，供初始化向导与知识库管理选择。"""
        client = self._client_factory()
        resp = client.get_addable_knowledge_base_list(limit=50)
        data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
        raw_items = data.get("addable_knowledge_base_list") or data.get("list") or []
        results: List[Dict[str, str]] = []
        for item in raw_items:
            if isinstance(item, dict):
                results.append(
                    {
                        "id": str(item.get("id") or item.get("knowledge_base_id") or ""),
                        "name": str(item.get("name") or item.get("title") or "未命名知识库"),
                    }
                )
        return results

    def _ensure_engine(self, kb_id: str) -> SyncEngine:
        with self._lock:
            task = self._config.get_task(kb_id)
            if task is None:
                raise ValueError(f"未配置目标知识库任务: {kb_id}")
            if kb_id not in self._engines:
                client = self._client_factory()
                desktop_op = (
                    self._desktop_operator_factory()
                    if self._config.desktop_automation_enabled
                    else None
                )
                self._engines[kb_id] = SyncEngine(
                    config=self._config.for_task(task),
                    repo=self._repo,
                    client=client,
                    desktop_operator=desktop_op,
                )
            return self._engines[kb_id]

    def _stop_kb_watchers(self, kb_id: str) -> None:
        timer = self._stability_timers.pop(kb_id, None)
        if timer is not None:
            timer.cancel()
        for watcher in self._watchers.pop(kb_id, []):
            watcher.stop()
        self._running_kbs.discard(kb_id)

    def _restart_watchers_if_running(self, kb_id: str) -> None:
        was_running = kb_id in self._running_kbs
        self._stop_kb_watchers(kb_id)
        self._engines.pop(kb_id, None)
        if was_running:
            task = self._config.get_task(kb_id)
            if task and task.enabled and task.local_dirs:
                self._start_kb_watchers(task)

    def _start_kb_watchers(self, task: KbSyncTask) -> SyncEngine:
        engine = self._ensure_engine(task.ima_kb_id)
        engine.resume()
        if task.ima_kb_id not in self._watchers:
            watchers: List[WpsDirectoryWatcher] = []
            for idx, raw_dir in enumerate(task.normalized_dirs()):
                # 定时全量扫描仅挂在第一个目录监听器上，避免多目录重复定时触发
                watcher = WpsDirectoryWatcher(
                    Path(raw_dir),
                    # run_sync_cycle 内始终执行完整目录扫描，开启 is_full_scan=True 以便本地删除后实时进入待确认清单
                    on_fs_change=lambda eng=engine: self._run_cycle_with_stability_followup(eng, is_full_scan=True),
                    on_periodic_scan=(
                        (lambda eng=engine: self._run_cycle_with_stability_followup(eng, is_full_scan=True))
                        if idx == 0
                        else (lambda: None)
                    ),
                    debounce_seconds=self._config.watch_debounce_seconds,
                    full_scan_interval_seconds=self._config.full_scan_interval_seconds,
                )
                watcher.start()
                watchers.append(watcher)
            self._watchers[task.ima_kb_id] = watchers
        self._running_kbs.add(task.ima_kb_id)
        return engine

    # ------------------------------------------------------------------
    # 首次初始化向导（支持多本地目录）
    # ------------------------------------------------------------------
    def build_initial_plan(
        self,
        *,
        ima_kb_id: str,
        ima_kb_name: str,
        local_dirs: Optional[Sequence[Path]] = None,
        wps_root_dir: Optional[Path] = None,
    ) -> InitialSyncPlan:
        client = self._client_factory()
        planner = InitialSyncPlanner(self._repo, client)
        plan = planner.build_plan(
            local_dirs=local_dirs,
            wps_root_dir=wps_root_dir,
            ima_kb_id=ima_kb_id,
            ima_kb_name=ima_kb_name,
        )
        self._last_remote_counts[ima_kb_id] = len(plan.remote_files)
        self._last_remote_only[ima_kb_id] = list(plan.remote_only)
        self._last_skipped[ima_kb_id] = SkippedFilesSummary(
            archive_files=list(plan.skipped_archives),
            unsupported_files=list(plan.skipped_unsupported),
        )
        return plan

    def apply_initial_plan(
        self,
        plan: InitialSyncPlan,
        *,
        trust_matched_as_synced: bool = True,
    ) -> Dict[str, int]:
        client = self._client_factory()
        planner = InitialSyncPlanner(self._repo, client)
        result = planner.apply_plan(plan, trust_matched_as_synced=trust_matched_as_synced)
        dirs = plan.local_dirs or ([plan.wps_root_dir] if plan.wps_root_dir else [])
        with self._lock:
            self._config.active_kb_id = plan.ima_kb_id
            self.upsert_kb_task(
                ima_kb_id=plan.ima_kb_id,
                ima_kb_name=plan.ima_kb_name,
                local_dirs=dirs,
                enabled=True,
            )
            self._engines.pop(plan.ima_kb_id, None)
        return result

    # ------------------------------------------------------------------
    # 同步控制：支持单知识库或全部启用知识库
    # ------------------------------------------------------------------
    def _run_cycle_with_stability_followup(self, engine: SyncEngine, *, is_full_scan: bool) -> SyncCycleSummary:
        """执行同步周期；若存在尚在稳定期的新文件，自动预约复检上传。"""
        res = engine.run_sync_cycle(is_full_scan=is_full_scan)
        self._last_skipped[engine.kb_id] = engine.last_skipped
        if res.skipped_unstable > 0 and not engine.is_paused:
            delay = max(2.0, self._config.stability_seconds + 2.0)
            with self._lock:
                prev = self._stability_timers.get(engine.kb_id)
                if prev is not None:
                    prev.cancel()
                timer = threading.Timer(
                    delay,
                    lambda eng=engine: self._run_cycle_with_stability_followup(eng, is_full_scan=False),
                )
                timer.daemon = True
                self._stability_timers[engine.kb_id] = timer
                timer.start()
        return res

    def _resolve_target_tasks(self, kb_id: Optional[str]) -> List[KbSyncTask]:
        if kb_id and kb_id != ALL_KBS_SCOPE:
            task = self._config.get_task(kb_id)
            if task is None:
                raise ValueError(f"未找到知识库同步配置: {kb_id}")
            if not task.normalized_dirs():
                raise ValueError(f"知识库「{task.ima_kb_name}」尚未绑定任何本地目录。")
            return [task]

        tasks = [t for t in self._config.kb_tasks if t.enabled and t.normalized_dirs()]
        if not tasks:
            raise ValueError("请先启用至少一个已绑定本地目录的知识库同步任务。")
        return tasks

    @staticmethod
    def _merge_summaries(summaries: List[SyncCycleSummary]) -> SyncCycleSummary:
        merged = SyncCycleSummary()
        reasons: List[str] = []
        for s in summaries:
            merged.scanned_local += s.scanned_local
            merged.uploaded += s.uploaded
            merged.skipped_unstable += s.skipped_unstable
            merged.manual_queued += s.manual_queued
            merged.delete_candidates += s.delete_candidates
            merged.failed += s.failed
            merged.folders_created += s.folders_created
            merged.folders_renamed += s.folders_renamed
            merged.folders_deleted += s.folders_deleted
            merged.auto_renamed += s.auto_renamed
            merged.auto_moved += s.auto_moved
            merged.auto_updated += s.auto_updated
            merged.auto_deleted += s.auto_deleted
            merged.manual_healed += s.manual_healed
            if s.paused_reason:
                reasons.append(s.paused_reason)
        merged.paused_reason = "；".join(reasons)
        return merged

    def start_sync(self, kb_id: Optional[str] = None) -> SyncCycleSummary:
        """启动指定知识库（或全部已启用知识库）的目录监控与首轮扫描。"""
        tasks = self._resolve_target_tasks(kb_id)
        summaries: List[SyncCycleSummary] = []
        for task in tasks:
            with self._lock:
                # 若用户显式启动某个已停用的单个知识库，同步将其启用状态写回配置，避免状态显示与运行态冲突
                if kb_id and kb_id != ALL_KBS_SCOPE and not task.enabled:
                    task.enabled = True
                    self._config.save_json(self._config_path)
                engine = self._start_kb_watchers(task)
            summaries.append(self._run_cycle_with_stability_followup(engine, is_full_scan=True))
        return self._merge_summaries(summaries)

    def stop_sync(self, kb_id: Optional[str] = None) -> None:
        """停止指定知识库（或全部知识库）的目录监控并回到未启动状态。"""
        with self._lock:
            if kb_id and kb_id != ALL_KBS_SCOPE:
                target_ids = [kb_id]
            else:
                target_ids = list(
                    set(self._running_kbs) | set(self._watchers.keys()) | set(self._engines.keys())
                )
            for kid in target_ids:
                self._stop_kb_watchers(kid)
                eng = self._engines.get(kid)
                if eng is not None and eng.is_paused:
                    eng.resume()

    def pause_sync(self, reason: str = "用户手动暂停", kb_id: Optional[str] = None) -> None:
        with self._lock:
            targets = (
                [self._engines[kb_id]]
                if kb_id and kb_id != ALL_KBS_SCOPE and kb_id in self._engines
                else list(self._engines.values())
            )
            for eng in targets:
                eng.pause(reason)

    def resume_sync(self, kb_id: Optional[str] = None) -> None:
        with self._lock:
            if kb_id and kb_id != ALL_KBS_SCOPE:
                eng = self._engines.get(kb_id)
                if eng is not None:
                    eng.resume()
                return
            for kid, eng in list(self._engines.items()):
                task = self._config.get_task(kid)
                if task is not None and task.enabled:
                    eng.resume()

    def scan_now(self, kb_id: Optional[str] = None) -> SyncCycleSummary:
        tasks = self._resolve_target_tasks(kb_id)
        summaries: List[SyncCycleSummary] = []
        for task in tasks:
            engine = self._ensure_engine(task.ima_kb_id)
            summaries.append(self._run_cycle_with_stability_followup(engine, is_full_scan=True))
        return self._merge_summaries(summaries)

    def reconcile_remote(self, kb_id: Optional[str] = None) -> Dict[str, int]:
        tasks = self._resolve_target_tasks(kb_id)
        total = {"resolved_manual": 0, "confirmed_deleted": 0, "folders_synced": 0}
        client = self._client_factory()

        for task in tasks:
            engine = self._ensure_engine(task.ima_kb_id)
            res = engine.reconcile_with_remote()
            total["resolved_manual"] += res["resolved_manual"]
            total["confirmed_deleted"] += res["confirmed_deleted"]
            total["folders_synced"] += res["folders_synced"]

            all_remote = client.list_all_knowledge_items(task.ima_kb_id, recursive=True)
            remote_files = [r for r in all_remote if not r.get("is_folder")]
            tracked_ids = {
                f.ima_media_id
                for f in self._repo.list_active_files(kb_id=task.ima_kb_id)
                if f.ima_media_id
            }
            self._last_remote_counts[task.ima_kb_id] = len(remote_files)
            self._last_remote_only[task.ima_kb_id] = [
                r for r in remote_files if str(r.get("media_id") or "") not in tracked_ids
            ]

        return total

    def cancel_delete_candidate(self, file_uid: str) -> bool:
        rec = self._repo.get_file(file_uid)
        if not rec:
            return False
        kb_id = rec.ima_kb_id or self._config.active_kb_id
        if kb_id and self._config.get_task(kb_id):
            engine = self._ensure_engine(kb_id)
            return engine.cancel_delete_candidate(file_uid)
        return False

    def execute_delete_candidate(self, file_uid: str) -> bool:
        """立即通过本机 IMA 桌面客户端执行指定待删除文件的云端删除。"""
        rec = self._repo.get_file(file_uid)
        if not rec or rec.sync_status != SyncStatus.DELETE_CANDIDATE:
            return False
        kb_id = rec.ima_kb_id or self._config.active_kb_id
        if kb_id and self._config.get_task(kb_id):
            engine = self._ensure_engine(kb_id)
            return engine.execute_delete_candidate(file_uid)
        return False

    def execute_delete_candidates(self, file_uids: Sequence[str]) -> Dict[str, Any]:
        """批量执行所选待删除文件的云端删除。"""
        deleted = 0
        errors: List[str] = []
        for uid in file_uids:
            try:
                if self.execute_delete_candidate(uid):
                    deleted += 1
            except Exception as exc:
                errors.append(str(exc))
        return {"deleted": deleted, "errors": errors}

    def auto_resolve_manual_files(
        self,
        file_uids: Sequence[str],
        *,
        allow_overwrite_conflict: bool = True,
    ) -> Dict[str, Any]:
        """批量一键自动修复所选的 `MANUAL_REQUIRED` / `FAILED` 文件。"""
        resolved = 0
        errors: List[str] = []
        for uid in file_uids:
            rec = self._repo.get_file(uid)
            if not rec:
                continue
            kb_id = rec.ima_kb_id or self._config.active_kb_id
            if not kb_id or not self._config.get_task(kb_id):
                continue
            try:
                if self._ensure_engine(kb_id).auto_resolve_manual_file(
                    uid,
                    allow_overwrite_conflict=allow_overwrite_conflict,
                ):
                    resolved += 1
            except Exception as exc:
                errors.append(f"{rec.file_name}: {exc}")
        return {"resolved": resolved, "errors": errors}

    def delete_remote_only_items(self, items: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        """批量删除用户确认清理的「仅云端」多余文件，并刷新对应缓存。"""
        deleted = 0
        errors: List[str] = []
        deleted_mids_by_kb: Dict[str, set[str]] = {}
        for it in items:
            kb_id = str(it.get("_kb_id") or "")
            media_id = str(it.get("media_id") or "")
            title = str(it.get("normalized_title") or it.get("title") or "")
            rel_dir = str(it.get("remote_rel_dir") or "").strip("/")
            if not kb_id or not media_id or not self._config.get_task(kb_id):
                continue
            try:
                if self._ensure_engine(kb_id).delete_remote_only_item(
                    media_id=media_id,
                    title=title,
                    remote_rel_dir=rel_dir,
                ):
                    deleted += 1
                    deleted_mids_by_kb.setdefault(kb_id, set()).add(media_id)
            except Exception as exc:
                errors.append(f"{title or media_id}: {exc}")

        with self._lock:
            for kb_id, removed_mids in deleted_mids_by_kb.items():
                if kb_id in self._last_remote_only:
                    self._last_remote_only[kb_id] = [
                        r for r in self._last_remote_only[kb_id]
                        if str(r.get("media_id") or "") not in removed_mids
                    ]
                if kb_id in self._last_remote_counts:
                    self._last_remote_counts[kb_id] = max(
                        0, self._last_remote_counts[kb_id] - len(removed_mids)
                    )
        return {"deleted": deleted, "errors": errors}

    def ignore_files(self, file_uids: Sequence[str]) -> int:
        """批量忽略选中的文件，将其移出待处理清单。"""
        count = 0
        for uid in file_uids:
            rec = self._repo.get_file(uid)
            if not rec:
                continue
            kb_id = rec.ima_kb_id or self._config.active_kb_id
            if kb_id and self._config.get_task(kb_id):
                if self._ensure_engine(kb_id).ignore_file(uid):
                    count += 1
            else:
                rec.sync_status = SyncStatus.IGNORED
                rec.pending_action = "已手动忽略，不再同步"
                rec.last_error = ""
                self._repo.upsert_file(rec)
                count += 1
        return count

    def unignore_files(self, file_uids: Sequence[str]) -> int:
        """批量取消忽略，让文件重新参与同步。"""
        count = 0
        for uid in file_uids:
            rec = self._repo.get_file(uid)
            if not rec or rec.sync_status != SyncStatus.IGNORED:
                continue
            kb_id = rec.ima_kb_id or self._config.active_kb_id
            if kb_id and self._config.get_task(kb_id):
                if self._ensure_engine(kb_id).unignore_file(uid):
                    count += 1
            else:
                rec.sync_status = SyncStatus.SYNCED if rec.ima_media_id else SyncStatus.NEW_PENDING
                rec.pending_action = ""
                self._repo.upsert_file(rec)
                count += 1
        return count

    def shutdown(self) -> None:
        with self._lock:
            for kb_id in list(self._watchers.keys()):
                self._stop_kb_watchers(kb_id)
            for timer in list(self._stability_timers.values()):
                timer.cancel()
            self._stability_timers.clear()
            self._running_kbs.clear()
            self._repo.close()

    # ------------------------------------------------------------------
    # 查询视图数据（单知识库 / 全部知识库聚合）
    # ------------------------------------------------------------------
    def get_kb_runtime_state(self, kb_id: str) -> tuple[str, str]:
        """返回单个知识库的 (运行状态文本, 暂停原因)。"""
        task = self._config.get_task(kb_id)
        if task is not None and not task.enabled:
            return "已停用", ""
        eng = self._engines.get(kb_id)
        if eng is not None and eng.is_paused:
            return "已暂停", eng.pause_reason
        if kb_id in self._running_kbs:
            return "运行监控中", ""
        if self._repo.is_kb_initialized(kb_id):
            return "已就绪（未启动监控）", ""
        return "未初始化", ""

    def get_dashboard_snapshot(self, kb_id: Optional[str] = None) -> DashboardSnapshot:
        tasks = self._config.kb_tasks
        # 默认视角：若未指定 kb_id，当仅有 1 个任务或指定了 active_kb_id 时优先显示该任务，否则显示全部聚合
        scope = kb_id
        if scope is None:
            if len(tasks) == 1:
                scope = tasks[0].ima_kb_id
            elif self._config.active_kb_id and self._config.get_task(self._config.active_kb_id):
                scope = self._config.active_kb_id
            else:
                scope = ALL_KBS_SCOPE

        if scope and scope != ALL_KBS_SCOPE:
            task = self._config.get_task(scope)
            stats = self._repo.get_stats(kb_id=scope)
            is_init = self._repo.is_kb_initialized(scope)
            last_sync = self._repo.get_kb_last_sync(scope)
            run_state, pause_reason = self.get_kb_runtime_state(scope)
            local_dirs = task.normalized_dirs() if task else []
            wps_count = max(0, stats.total_tracked - stats.delete_candidates)
            ima_count = (
                self._last_remote_counts[scope]
                if scope in self._last_remote_counts
                else stats.synced + stats.delete_candidates
            )
            return DashboardSnapshot(
                scope_kb_id=scope,
                wps_root_dir=local_dirs[0] if local_dirs else "未配置",
                local_dirs=local_dirs,
                ima_kb_name=task.ima_kb_name if task else "未选择",
                ima_kb_id=scope,
                run_state=run_state,
                pause_reason=pause_reason,
                last_sync_at=last_sync,
                is_initialized=is_init,
                wps_file_count=wps_count,
                ima_file_count=ima_count,
                task_count=len(tasks),
                stats=stats,
                remote_only_items=list(self._last_remote_only.get(scope, [])),
            )

        # 全部知识库聚合视角
        stats = self._repo.get_stats(kb_id=None)
        all_dirs: List[str] = []
        for t in tasks:
            all_dirs.extend(t.normalized_dirs())
        any_init = any(self._repo.is_kb_initialized(t.ima_kb_id) for t in tasks)
        paused_reasons = [
            f"[{e.kb_name}] {e.pause_reason}"
            for e in self._engines.values()
            if e.is_paused and e.pause_reason
        ]
        if self._running_kbs and not paused_reasons:
            run_state = f"运行监控中（{len(self._running_kbs)}/{len(tasks)} 个知识库）"
        elif paused_reasons:
            run_state = "部分/全部已暂停"
        elif any_init:
            run_state = "已就绪（未启动监控）"
        else:
            run_state = "未初始化"

        wps_count = max(0, stats.total_tracked - stats.delete_candidates)
        ima_count = (
            sum(self._last_remote_counts.values())
            if self._last_remote_counts
            else stats.synced + stats.delete_candidates
        )
        remote_only_all: List[Dict[str, Any]] = []
        for items in self._last_remote_only.values():
            remote_only_all.extend(items)

        return DashboardSnapshot(
            scope_kb_id=ALL_KBS_SCOPE,
            wps_root_dir=all_dirs[0] if all_dirs else "未配置",
            local_dirs=all_dirs,
            ima_kb_name=f"全部知识库（共 {len(tasks)} 个）" if tasks else "未选择",
            ima_kb_id="",
            run_state=run_state,
            pause_reason="；".join(paused_reasons),
            last_sync_at=self._repo.get_kb_last_sync(None),
            is_initialized=any_init,
            wps_file_count=wps_count,
            ima_file_count=ima_count,
            task_count=len(tasks),
            stats=stats,
            remote_only_items=remote_only_all,
        )

    def list_diff_files(self, kb_id: Optional[str] = None) -> List[FileRecord]:
        """返回指定知识库（或全部知识库）非 SYNCED 状态的差异与待处理清单。"""
        return self.list_files_by_filter(FILE_FILTER_ACTIONABLE, kb_id=kb_id)

    def list_files_by_filter(
        self,
        status_filter: str = FILE_FILTER_ALL,
        kb_id: Optional[str] = None,
    ) -> List[FileRecord]:
        """按状态分组筛选指定知识库（或全部知识库）的文件记录，确保与概览 KPI 统计口径严格一致。"""
        scope = None if (not kb_id or kb_id == ALL_KBS_SCOPE) else kb_id
        if status_filter == FILE_FILTER_ACTIONABLE:
            return self._repo.list_files_by_status(*ACTIONABLE_STATUSES, kb_id=scope)
        if status_filter == FILE_FILTER_PENDING:
            return self._repo.list_files_by_status(*PENDING_STATUSES, kb_id=scope)
        if status_filter == FILE_FILTER_MANUAL_DEL:
            return self._repo.list_files_by_status(*MANUAL_DEL_STATUSES, kb_id=scope)
        if status_filter == FILE_FILTER_FAILED:
            return self._repo.list_files_by_status(SyncStatus.FAILED, kb_id=scope)
        if status_filter == FILE_FILTER_SYNCED:
            return self._repo.list_files_by_status(SyncStatus.SYNCED, kb_id=scope)
        if status_filter == FILE_FILTER_IGNORED:
            return self._repo.list_files_by_status(SyncStatus.IGNORED, kb_id=scope)
        if status_filter in (FILE_FILTER_REMOTE_ONLY, FILE_FILTER_UNSUPPORTED):
            return []
        return self._repo.list_active_files(kb_id=scope)

    def get_file_filter_counts(
        self,
        kb_id: Optional[str] = None,
        *,
        allow_sync_scan: bool = True,
    ) -> Dict[str, int]:
        """返回指定范围内各文件筛选分组的数量，供文件页筛选胶囊展示。"""
        snap = self.get_dashboard_snapshot(kb_id or ALL_KBS_SCOPE)
        st = snap.stats
        ignored_cnt = int(st.extra.get(SyncStatus.IGNORED.value, 0))
        manual_del_cnt = st.manual_required + st.delete_candidates
        actionable_cnt = st.pending + manual_del_cnt + st.failed
        return {
            FILE_FILTER_ACTIONABLE: actionable_cnt,
            FILE_FILTER_PENDING: st.pending,
            FILE_FILTER_MANUAL_DEL: manual_del_cnt,
            FILE_FILTER_FAILED: st.failed,
            FILE_FILTER_SYNCED: st.synced,
            FILE_FILTER_IGNORED: ignored_cnt,
            FILE_FILTER_ALL: st.total_tracked + ignored_cnt,
            FILE_FILTER_UNSUPPORTED: len(
                self.list_unsupported_items(kb_id, allow_sync_scan=allow_sync_scan)
            ),
            FILE_FILTER_REMOTE_ONLY: len(snap.remote_only_items),
        }

    def list_remote_only_items(self, kb_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """返回仅存在于 IMA 云端的文件列表（带归属知识库名称）。"""
        if kb_id and kb_id != ALL_KBS_SCOPE:
            kb_name = self.get_kb_name(kb_id)
            return [
                {**it, "_kb_id": kb_id, "_kb_name": kb_name}
                for it in self._last_remote_only.get(kb_id, [])
            ]
        results: List[Dict[str, Any]] = []
        for kid, items in self._last_remote_only.items():
            kb_name = self.get_kb_name(kid)
            for it in items:
                results.append({**it, "_kb_id": kid, "_kb_name": kb_name})
        return results

    def get_kb_skipped_summary(self, kb_id: str, *, allow_sync_scan: bool = True) -> SkippedFilesSummary:
        """返回指定知识库目录中自动跳过的压缩包/不支持格式汇总（可配置仅读缓存，避免阻塞 UI 线程）。"""
        cached = self._last_skipped.get(kb_id)
        if cached is not None and (cached.items or (not cached.archive_files and not cached.unsupported_files)):
            return cached
        if not allow_sync_scan:
            return SkippedFilesSummary()
        task = self._config.get_task(kb_id)
        if task is None or not task.normalized_dirs():
            return SkippedFilesSummary()
        summary = collect_skipped_files([Path(d) for d in task.normalized_dirs()])
        self._last_skipped[kb_id] = summary
        return summary

    def trigger_async_skipped_scan(
        self,
        kb_ids: Optional[Sequence[str]] = None,
        *,
        on_done: Optional[Callable[[], None]] = None,
    ) -> bool:
        """在后台线程异步预热未缓存知识库的跳过文件统计，彻底避免启动/切页时同步遍历大目录卡死界面。"""
        if kb_ids is None:
            candidates = [t.ima_kb_id for t in self._config.kb_tasks]
        else:
            candidates = [kid for kid in kb_ids if kid and kid != ALL_KBS_SCOPE]

        pending: List[tuple[str, List[Path]]] = []
        with self._lock:
            for kid in candidates:
                if kid in self._last_skipped or kid in self._scanning_skipped_kbs:
                    continue
                task = self._config.get_task(kid)
                if task is None:
                    continue
                dirs = [Path(d) for d in task.normalized_dirs()]
                if not dirs:
                    self._last_skipped[kid] = SkippedFilesSummary()
                    continue
                self._scanning_skipped_kbs.add(kid)
                pending.append((kid, dirs))

        if not pending:
            return False

        def _worker() -> None:
            changed = False
            try:
                for kid, dirs in pending:
                    try:
                        summary = collect_skipped_files(dirs)
                        with self._lock:
                            self._last_skipped[kid] = summary
                        changed = True
                    except Exception as exc:
                        logger.debug("后台扫描跳过文件失败 (%s): %s", kid, exc)
                    finally:
                        with self._lock:
                            self._scanning_skipped_kbs.discard(kid)
            finally:
                if changed and on_done is not None:
                    try:
                        on_done()
                    except Exception:
                        pass

        threading.Thread(target=_worker, name="normsync-skipped-scan", daemon=True).start()
        return True

    def list_unsupported_items(
        self,
        kb_id: Optional[str] = None,
        *,
        allow_sync_scan: bool = True,
    ) -> List[Dict[str, Any]]:
        """返回指定知识库（或全部知识库）中被自动跳过的不支持格式与压缩包文件列表。"""
        if kb_id and kb_id != ALL_KBS_SCOPE:
            target_tasks = [t for t in self._config.kb_tasks if t.ima_kb_id == kb_id]
        else:
            target_tasks = list(self._config.kb_tasks)

        results: List[Dict[str, Any]] = []
        for task in target_tasks:
            summary = self.get_kb_skipped_summary(task.ima_kb_id, allow_sync_scan=allow_sync_scan)
            for item in summary.items:
                results.append(
                    {
                        "abs_path": str(item.abs_path),
                        "rel_path": item.rel_path,
                        "file_name": item.file_name,
                        "extension": item.extension,
                        "file_size": item.file_size,
                        "kind": item.kind,
                        "_kb_id": task.ima_kb_id,
                        "_kb_name": task.ima_kb_name,
                    }
                )
        # 压缩包优先展示（用户可能需要解压），同类型按相对路径排序
        results.sort(key=lambda it: (0 if it["kind"] == "archive" else 1, it["_kb_name"].lower(), it["rel_path"].lower()))
        return results

    def get_archive_hint(self, kb_id: Optional[str] = None) -> str:
        """返回指定知识库（或全部知识库）的压缩文件解压提醒文案；无压缩文件时返回空字符串。"""
        if kb_id and kb_id != ALL_KBS_SCOPE:
            return self.get_kb_skipped_summary(kb_id).format_archive_hint()
        all_archives: List[str] = []
        for task in self._config.kb_tasks:
            all_archives.extend(self.get_kb_skipped_summary(task.ima_kb_id).archive_files)
        return SkippedFilesSummary(archive_files=all_archives).format_archive_hint()

    def list_all_files(self, kb_id: Optional[str] = None) -> List[FileRecord]:
        scope = None if (not kb_id or kb_id == ALL_KBS_SCOPE) else kb_id
        return self._repo.list_active_files(kb_id=scope)

    def list_logs(self, limit: int = 200, kb_id: Optional[str] = None) -> List[SyncLogEntry]:
        scope = None if (not kb_id or kb_id == ALL_KBS_SCOPE) else kb_id
        return self._repo.list_recent_logs(limit=limit, kb_id=scope)

    def list_file_logs(self, file_uid: str, limit: int = 12) -> List[SyncLogEntry]:
        return self._repo.list_logs_for_file(file_uid, limit=limit)

    def get_daily_sync_activity(self, *, days: int = 371, kb_id: Optional[str] = None) -> Dict[str, int]:
        """按本地日期返回近 N 天每日成功同步文件数，供概览页活动热力图展示。"""
        scope = None if (not kb_id or kb_id == ALL_KBS_SCOPE) else kb_id
        return self._repo.get_daily_sync_counts(days=days, kb_id=scope)
