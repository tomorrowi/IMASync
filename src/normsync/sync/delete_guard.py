"""六道防线删除保护机制（支持单目录及多本地目录健康校验）。

严格落实删除保护要求：
1. 根目录健康检查：任一绑定的本地同步目录离线、不可读，或所有目录异常变空时禁止生成任何删除候选。
2. 全量扫描门槛：只有完整全量扫描完成后才允许生成删除清单。
3. 首次初始化零删除：初始化未完成前严禁自动生成或执行删除。
4. 批量删除熔断：单次待删除数量超过绝对阈值或比例阈值时暂停同步并告警。
5. 宽限期与待删除清单：候选删除先进入可配置的宽限期，支持撤销。
6. 人工确认与实证核验：确认删除后只有在核实远程已无该条目时才归档为 DELETED。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional, Sequence

from normsync.config import SyncConfig
from normsync.db.models import FileRecord


@dataclass(frozen=True)
class DeleteProtectionResult:
    """删除保护评估结果。"""

    allowed: bool
    paused_sync: bool = False
    reason: str = ""
    candidates: List[FileRecord] = field(default_factory=list)
    grace_until_iso: str = ""


class DeleteProtector:
    """删除安全守卫。"""

    def __init__(self, config: SyncConfig) -> None:
        self._config = config

    def check_root_health(self, root_dir: Path, tracked_count: int) -> tuple[bool, str]:
        """单目录健康检查（兼容既有调用）。"""
        return self.check_roots_health([root_dir], tracked_count)

    def check_roots_health(self, root_dirs: Sequence[Path], tracked_count: int) -> tuple[bool, str]:
        """第一道防线：检查所有绑定的本地同步目录是否健康在线。"""
        if not root_dirs:
            return False, "未配置任何本地同步目录。"

        total_entries = 0
        for root_dir in root_dirs:
            if not root_dir.exists():
                return False, f"本地同步目录不存在或已离线: {root_dir}"
            if not root_dir.is_dir():
                return False, f"本地同步路径不是有效目录: {root_dir}"
            try:
                total_entries += len(list(root_dir.iterdir()))
            except OSError as exc:
                return False, f"本地同步目录无法读取（可能磁盘或云盘异常）: {exc}"

        # 若历史跟踪文件数 >= 3 且所有绑定目录突然完全变空，高度怀疑云盘/外置盘离线
        if tracked_count >= 3 and total_entries == 0:
            return (
                False,
                f"检测到绑定的本地同步目录突然全部为空（历史跟踪 {tracked_count} 个文件），"
                "疑似云盘/存储离线或未加载，已触发防误删保护并暂停删除判定。",
            )
        return True, ""

    def evaluate(
        self,
        *,
        root_dir: Optional[Path] = None,
        root_dirs: Optional[Sequence[Path]] = None,
        missing_records: List[FileRecord],
        total_tracked: int,
        is_full_scan: bool,
        is_initialized: bool,
    ) -> DeleteProtectionResult:
        """依次执行全部删除前置防线检查。"""
        if not missing_records:
            return DeleteProtectionResult(allowed=True, candidates=[])

        # 防线 2：全量扫描门槛
        if not is_full_scan:
            return DeleteProtectionResult(
                allowed=False,
                reason="仅允许在完整全量扫描完成后生成删除候选。",
            )

        # 防线 3：首次初始化零删除
        if not is_initialized:
            return DeleteProtectionResult(
                allowed=False,
                reason="首次初始化尚未完成，严禁自动生成删除清单。",
            )

        # 防线 1：所有绑定目录健康检查（含多目录单目录异常变空保护）
        dirs_to_check: List[Path] = list(root_dirs) if root_dirs is not None else ([root_dir] if root_dir is not None else [])
        healthy, err = self.check_roots_health(dirs_to_check, total_tracked)
        if not healthy:
            return DeleteProtectionResult(
                allowed=False,
                paused_sync=True,
                reason=err,
            )

        if len(dirs_to_check) > 1:
            for d in dirs_to_check:
                try:
                    is_empty = not any(d.iterdir())
                except OSError:
                    continue
                if not is_empty:
                    continue
                d_prefix = str(d.resolve()).lower().rstrip("\\/") + "\\"
                missing_in_d = sum(
                    1
                    for rec in missing_records
                    if str(rec.local_abs_path or "").replace("/", "\\").lower().startswith(d_prefix)
                )
                if missing_in_d >= 3:
                    return DeleteProtectionResult(
                        allowed=False,
                        paused_sync=True,
                        reason=(
                            f"检测到绑定目录 `{d}` 突然变空（涉及 {missing_in_d} 个历史跟踪文件），"
                            "疑似云盘/外置存储离线，已触发防误删保护并暂停删除判定。"
                        ),
                    )

        # 防线 4：批量删除数量与比例阈值熔断
        delete_count = len(missing_records)
        ratio = delete_count / max(total_tracked, 1)
        exceeds_count = delete_count > self._config.delete_max_batch_count
        exceeds_ratio = total_tracked >= 20 and ratio > self._config.delete_max_batch_ratio

        if exceeds_count or exceeds_ratio:
            return DeleteProtectionResult(
                allowed=False,
                paused_sync=True,
                reason=(
                    f"单次待删除文件数 {delete_count}（占比 {ratio:.1%}）超过保护阈值"
                    f"（上限 {self._config.delete_max_batch_count} 个或 "
                    f"{self._config.delete_max_batch_ratio:.0%}），"
                    "已自动暂停同步，请人工核查本地目录状态。"
                ),
                candidates=missing_records,
            )

        # 防线 5：计算延迟删除宽限期截止时间
        grace_until = datetime.now(timezone.utc) + timedelta(
            hours=max(0.0, self._config.delete_grace_hours)
        )
        return DeleteProtectionResult(
            allowed=True,
            paused_sync=False,
            candidates=missing_records,
            grace_until_iso=grace_until.strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
