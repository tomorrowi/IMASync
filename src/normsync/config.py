"""IMA Sync 配置常量与数据结构（支持多知识库、多本地目录映射与跨机迁移）。

配置与业务逻辑严格分离；本模块绝不存放任何敏感密钥。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Tuple


# 腾讯 IMA OpenAPI 官方基础地址、凭证管理页、网页知识库地址与路径前缀
IMA_API_BASE_URL = "https://ima.qq.com"
IMA_AGENT_INTERFACE_URL = "https://ima.qq.com/agent-interface"
IMA_WIKIS_WEB_URL = "https://ima.qq.com/wikis"
IMA_WIKI_API_PREFIX = "/openapi/wiki/v1"
IMA_CGI_API_PREFIX = "/cgi-bin"

# Windows Credential Manager 服务命名空间（保留原命名以兼容已保存的本机凭据）
KEYRING_SERVICE_NAME = "NormSync.ima.openapi"
KEYRING_CLIENT_ID_KEY = "client_id"
KEYRING_API_KEY_KEY = "api_key"

# 独立静默后台 API 会话凭据命名空间（仅加密存于 Windows Credential Manager）
KEYRING_WEB_SESSION_SERVICE_NAME = "NormSync.ima.web_session"
KEYRING_WEB_UID_KEY = "user_id"
KEYRING_WEB_TOKEN_KEY = "token"
KEYRING_WEB_REFRESH_TOKEN_KEY = "refresh_token"
KEYRING_WEB_META_KEY = "meta_json"

# 测试保护模式默认允许写入的测试知识库名称
MVP_ALLOWED_TEST_KB_NAME = "NormSync_Test"

# 默认忽略的临时文件与系统文件前缀/后缀（WPS/Office 锁文件、临时文件等）
DEFAULT_IGNORE_PREFIXES: Tuple[str, ...] = ("~$", ".~", ".wps", ".DS_Store")
DEFAULT_IGNORE_SUFFIXES: Tuple[str, ...] = (".tmp", ".temp", ".crdownload", ".part", ".lnk")

# 腾讯 IMA 知识库原生支持同步的文档与图片扩展名
IMA_SUPPORTED_EXTENSIONS: Tuple[str, ...] = (
    ".pdf",
    ".doc",
    ".docx",
    ".ppt",
    ".pptx",
    ".xls",
    ".xlsx",
    ".csv",
    ".md",
    ".markdown",
    ".txt",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
)

# 常见压缩包扩展名（自动跳过不进待处理，仅作“是否解压同步”轻量提醒）
ARCHIVE_EXTENSIONS: Tuple[str, ...] = (
    ".zip",
    ".rar",
    ".7z",
    ".tar",
    ".gz",
    ".tgz",
    ".bz2",
    ".xz",
)

# 文件哈希分块大小（1 MB，兼顾大 PDF 性能与低内存占用）
HASH_CHUNK_SIZE = 1024 * 1024


@dataclass(frozen=True)
class ImaApiConfig:
    """IMA OpenAPI 请求配置（不含密钥）。"""

    base_url: str = IMA_API_BASE_URL
    wiki_prefix: str = IMA_WIKI_API_PREFIX
    timeout_seconds: int = 30
    upload_timeout_seconds: int = 300
    max_retries: int = 3
    backoff_seconds: float = 1.5
    openapi_ctx: str = "imasync=0.5.0"

    def endpoint(self, action: str) -> str:
        """拼接完整 OpenAPI 端点 URL。"""
        clean_action = action.lstrip("/")
        return f"{self.base_url.rstrip('/')}{self.wiki_prefix}/{clean_action}"


@dataclass(frozen=True)
class ScanConfig:
    """本地同步目录扫描配置。"""

    ignore_prefixes: Tuple[str, ...] = field(default_factory=lambda: DEFAULT_IGNORE_PREFIXES)
    ignore_suffixes: Tuple[str, ...] = field(default_factory=lambda: DEFAULT_IGNORE_SUFFIXES)
    include_extensions: Tuple[str, ...] = ()  # 非空时仅扫描指定扩展名
    only_supported_extensions: bool = True    # 默认仅扫描 IMA 支持同步的文件格式，自动跳过 DWG/ZIP 等不支持格式
    follow_symlinks: bool = False


@dataclass
class KbSyncTask:
    """单个 IMA 知识库的同步任务定义（支持绑定多个本地目录）。"""

    ima_kb_id: str
    ima_kb_name: str
    local_dirs: List[str] = field(default_factory=list)
    enabled: bool = True

    def normalized_dirs(self) -> List[str]:
        """去重并清理空白后的本地目录列表。"""
        seen: set[str] = set()
        result: List[str] = []
        for raw in self.local_dirs:
            cleaned = str(raw).strip()
            if not cleaned:
                continue
            key = cleaned.lower()
            if key not in seen:
                seen.add(key)
                result.append(cleaned)
        return result


def get_app_data_root() -> Path:
    """解析应用数据根目录（自动适配 Windows 安装版、绿色便携版与源码开发态）。

    - 打包态（PyInstaller / frozen）：若 exe 同级存在 `portable.flag` 或 `data/` 目录则使用绿色便携模式；
      否则写入 `%LOCALAPPDATA%\\IMASync`，确保安装在 `Program Files` 下仍拥有完整读写权限。
    - 源码开发态：使用当前工作目录（向后兼容既有项目结构）。
    """
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        if (exe_dir / "portable.flag").is_file() or (exe_dir / "data").is_dir():
            return exe_dir
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data) / "IMASync"
        return Path.home() / "AppData" / "Local" / "IMASync"
    return Path.cwd()


def default_config_file() -> Path:
    """返回默认配置文件路径。"""
    return get_app_data_root() / "data" / "config.json"


def default_log_file() -> Path:
    """返回默认脱敏日志文件路径。"""
    return get_app_data_root() / "logs" / "normsync.log"


def default_db_file() -> Path:
    """返回默认 SQLite 状态数据库路径。"""
    return get_app_data_root() / "data" / "normsync.db"


@dataclass
class SyncConfig:
    """同步引擎与安全保护配置（支持多知识库与多本地目录，可导出迁移，绝不含密钥）。"""

    # 兼容单库旧字段（自动与 kb_tasks 保持同步）
    wps_root_dir: str = ""
    ima_kb_id: str = ""
    ima_kb_name: str = ""
    # 多知识库同步任务列表：每个知识库可配置多个本地目录
    kb_tasks: List[KbSyncTask] = field(default_factory=list)
    active_kb_id: str = ""
    # 文件稳定性判断参数
    stability_seconds: float = 30.0
    stability_check_interval_seconds: float = 5.0
    required_stable_checks: int = 2
    # 定时全量扫描与 Watchdog 去抖参数
    full_scan_interval_seconds: int = 900  # 默认 15 分钟
    watch_debounce_seconds: float = 2.0
    # 删除保护参数
    delete_max_batch_count: int = 10
    delete_max_batch_ratio: float = 0.05   # 单次删除超过 5% 总文件数触发熔断
    delete_grace_hours: float = 24.0       # 延迟删除宽限期（小时）
    require_manual_delete_confirm: bool = True
    # 测试保护：True 时仅允许向 NormSync_Test 执行写入（正式开源版默认关闭）
    test_kb_only: bool = False
    # IMA 独立后台静默 API 自动同步（补齐官方 OpenAPI 缺失的建目录/改名/移动/更新/删除能力，保留字段名兼容历史配置）
    desktop_automation_enabled: bool = True
    auto_create_folders: bool = True
    sync_empty_folders: bool = True        # 同步创建本地空文件夹并自动清理云端空壳目录
    auto_rename_move: bool = True
    auto_update_content: bool = True
    delete_policy: str = "confirm"         # "confirm"（确认后一键删）| "auto"（过宽限期自动删）| "keep_remote"（仅增不删）
    auto_delete_remote: bool = False       # 兼容旧字段：与 delete_policy == "auto" 保持联动
    ima_exe_path: str = ""                 # 兼容旧版配置保留字段
    # 外观与系统集成配置
    theme_mode: str = "system"             # "system" | "dark" | "light"
    accent_color: str = "blue"             # "blue" | "emerald" | "violet" | "amber" | "mono"
    pure_black: bool = False               # OLED 纯黑深色背景（参考 FlClash themeProps.pureBlack）
    sidebar_collapsed: bool = False        # 左侧导航栏是否折叠为纯图标栏
    auto_start_windows: bool = False       # Windows 开机自启动
    minimize_to_tray: bool = True          # 关闭窗口时是否最小化到系统托盘（兼容旧版配置）
    close_action: str = "ask"              # "ask" | "tray" | "exit"
    auto_start_sync_on_launch: bool = False  # 启动后自动开始同步监控

    def __post_init__(self) -> None:
        normalized_close = str(self.close_action or "ask").strip().lower()
        if normalized_close not in ("ask", "tray", "exit"):
            normalized_close = "ask"
        self.close_action = normalized_close

        normalized_accent = str(self.accent_color or "blue").strip().lower()
        if normalized_accent not in ("blue", "emerald", "violet", "amber", "mono"):
            normalized_accent = "blue"
        self.accent_color = normalized_accent
        self.pure_black = bool(self.pure_black)
        self.sidebar_collapsed = bool(self.sidebar_collapsed)
        # 删除策略归一化并兼容旧版 auto_delete_remote 布尔开关
        raw_policy = str(self.delete_policy or "").strip().lower()
        if raw_policy not in ("confirm", "auto", "keep_remote"):
            raw_policy = "auto" if self.auto_delete_remote else "confirm"
        elif raw_policy == "confirm" and self.auto_delete_remote:
            raw_policy = "auto"
        self.delete_policy = raw_policy
        self.auto_delete_remote = (raw_policy == "auto")
        self.sync_empty_folders = bool(self.sync_empty_folders)
        # 兼容从字典反序列化 kb_tasks
        normalized_tasks: List[KbSyncTask] = []
        for item in self.kb_tasks:
            if isinstance(item, KbSyncTask):
                item.local_dirs = item.normalized_dirs()
                normalized_tasks.append(item)
            elif isinstance(item, dict):
                task = KbSyncTask(
                    ima_kb_id=str(item.get("ima_kb_id") or "").strip(),
                    ima_kb_name=str(item.get("ima_kb_name") or "").strip(),
                    local_dirs=list(item.get("local_dirs") or []),
                    enabled=bool(item.get("enabled", True)),
                )
                task.local_dirs = task.normalized_dirs()
                if task.ima_kb_id:
                    normalized_tasks.append(task)
        self.kb_tasks = normalized_tasks

        # 若仅有旧版单库字段且 kb_tasks 为空，自动迁移为第一条 KbSyncTask
        if not self.kb_tasks and self.ima_kb_id:
            dirs = [self.wps_root_dir] if self.wps_root_dir else []
            self.kb_tasks = [
                KbSyncTask(
                    ima_kb_id=self.ima_kb_id,
                    ima_kb_name=self.ima_kb_name or self.ima_kb_id,
                    local_dirs=dirs,
                    enabled=True,
                )
            ]
        if not self.active_kb_id and self.kb_tasks:
            self.active_kb_id = self.kb_tasks[0].ima_kb_id

    def get_task(self, kb_id: str) -> Optional[KbSyncTask]:
        for task in self.kb_tasks:
            if task.ima_kb_id == kb_id:
                return task
        return None

    def upsert_task(self, task: KbSyncTask) -> None:
        task.local_dirs = task.normalized_dirs()
        for idx, existing in enumerate(self.kb_tasks):
            if existing.ima_kb_id == task.ima_kb_id:
                self.kb_tasks[idx] = task
                break
        else:
            self.kb_tasks.append(task)

        if not self.active_kb_id:
            self.active_kb_id = task.ima_kb_id
        self._sync_legacy_fields()

    def remove_task(self, kb_id: str) -> bool:
        before = len(self.kb_tasks)
        self.kb_tasks = [t for t in self.kb_tasks if t.ima_kb_id != kb_id]
        if self.active_kb_id == kb_id:
            self.active_kb_id = self.kb_tasks[0].ima_kb_id if self.kb_tasks else ""
        self._sync_legacy_fields()
        return len(self.kb_tasks) < before

    def _sync_legacy_fields(self) -> None:
        """同步维护旧版单库字段，保持对既有脚本与单测的完全兼容。"""
        active = self.get_task(self.active_kb_id) if self.active_kb_id else (self.kb_tasks[0] if self.kb_tasks else None)
        if active is not None:
            self.ima_kb_id = active.ima_kb_id
            self.ima_kb_name = active.ima_kb_name
            self.wps_root_dir = active.local_dirs[0] if active.local_dirs else ""
        else:
            self.ima_kb_id = ""
            self.ima_kb_name = ""
            self.wps_root_dir = ""

    def for_task(self, task: KbSyncTask) -> "SyncConfig":
        """生成面向单个知识库引擎的派生配置副本。"""
        return SyncConfig(
            wps_root_dir=task.local_dirs[0] if task.local_dirs else "",
            ima_kb_id=task.ima_kb_id,
            ima_kb_name=task.ima_kb_name,
            kb_tasks=[task],
            active_kb_id=task.ima_kb_id,
            stability_seconds=self.stability_seconds,
            stability_check_interval_seconds=self.stability_check_interval_seconds,
            required_stable_checks=self.required_stable_checks,
            full_scan_interval_seconds=self.full_scan_interval_seconds,
            watch_debounce_seconds=self.watch_debounce_seconds,
            delete_max_batch_count=self.delete_max_batch_count,
            delete_max_batch_ratio=self.delete_max_batch_ratio,
            delete_grace_hours=self.delete_grace_hours,
            require_manual_delete_confirm=self.require_manual_delete_confirm,
            test_kb_only=self.test_kb_only,
            desktop_automation_enabled=self.desktop_automation_enabled,
            auto_create_folders=self.auto_create_folders,
            sync_empty_folders=self.sync_empty_folders,
            auto_rename_move=self.auto_rename_move,
            auto_update_content=self.auto_update_content,
            delete_policy=self.delete_policy,
            auto_delete_remote=self.auto_delete_remote,
            ima_exe_path=self.ima_exe_path,
            theme_mode=self.theme_mode,
            accent_color=self.accent_color,
            pure_black=self.pure_black,
            sidebar_collapsed=self.sidebar_collapsed,
            auto_start_windows=self.auto_start_windows,
            minimize_to_tray=self.minimize_to_tray,
            close_action=self.close_action,
            auto_start_sync_on_launch=self.auto_start_sync_on_launch,
        )

    def effective_local_dirs(self) -> List[Path]:
        """返回当前配置（或激活任务）对应的全部本地目录列表。"""
        task = self.get_task(self.ima_kb_id) if self.ima_kb_id else None
        if task and task.local_dirs:
            return [Path(d) for d in task.normalized_dirs()]
        if self.wps_root_dir:
            return [Path(self.wps_root_dir)]
        return []

    def save_json(self, path: Path) -> None:
        """导出可迁移配置文件（UTF-8 无 BOM，不含任何密钥）。"""
        self._sync_legacy_fields()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(asdict(self), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    @classmethod
    def load_json(cls, path: Path) -> "SyncConfig":
        """从配置文件加载同步配置（向后兼容旧版单目录单知识库 JSON）。"""
        raw: Dict[str, Any] = json.loads(path.read_text(encoding="utf-8-sig"))
        valid_keys = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in raw.items() if k in valid_keys}
        return cls(**filtered)
