"""本地同步目录扫描模块（支持单目录及多本地目录联合扫描）。

仅扫描用户指定的本地同步目录，自动跳过临时文件，并记录 NTFS 文件索引与 SHA-256，
为后续文件身份识别（改名/移动）和同步状态比对提供基础数据。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from normsync.config import ARCHIVE_EXTENSIONS, IMA_SUPPORTED_EXTENSIONS, ScanConfig
from normsync.scanner.hasher import compute_sha256

logger = logging.getLogger("normsync.scanner")


@dataclass(frozen=True)
class SkippedFileItem:
    """本地扫描中自动跳过的不支持格式或压缩包文件条目。"""

    abs_path: Path
    rel_path: str
    file_name: str
    extension: str
    file_size: int
    kind: str  # "archive" 或 "unsupported"


@dataclass
class SkippedFilesSummary:
    """扫描过程中自动跳过的不支持格式文件汇总（不进入同步队列与待处理清单）。"""

    archive_files: List[str] = field(default_factory=list)
    unsupported_files: List[str] = field(default_factory=list)
    items: List[SkippedFileItem] = field(default_factory=list)

    def format_archive_hint(self) -> str:
        """若存在压缩文件，返回一句温和简洁的解压提示；无压缩文件时返回空字符串。"""
        unique_names: List[str] = []
        seen: set[str] = set()
        for raw in self.archive_files:
            name = Path(raw).name
            key = name.lower()
            if key not in seen:
                seen.add(key)
                unique_names.append(name)
        count = len(unique_names)
        if count <= 0:
            return ""
        sample_str = "、".join(unique_names[:2])
        if count > 2:
            sample_str += f" 等 {count} 个"
        return f"含压缩包（{sample_str}），需解压后同步"


@dataclass(frozen=True)
class LocalFileRecord:
    """本地扫描得到的单个文件元数据快照。"""

    abs_path: Path
    rel_path: str          # 使用正斜杠 '/' 归一化的唯一相对路径（多目录时含来源目录标签前缀）
    rel_dir: str           # 所在相对子目录（各同步根目录直接下级为 ""）
    file_name: str
    file_size: int
    mtime_ns: int
    ntfs_file_index: int   # Windows NTFS st_ino，同卷改名/移动时通常保持不变
    sha256: str


def _is_temp_or_system_ignored(file_name: str, config: ScanConfig) -> bool:
    """判断文件名是否属于应静默忽略的临时文件或系统文件。"""
    lower_name = file_name.lower()
    if any(lower_name.startswith(prefix.lower()) for prefix in config.ignore_prefixes):
        return True
    if any(lower_name.endswith(suffix.lower()) for suffix in config.ignore_suffixes):
        return True
    return False


def _classify_extension_skip(file_name: str, config: ScanConfig) -> Optional[str]:
    """按扩展名判断是否跳过：返回 None 表示支持，'archive' 表示压缩包，'unsupported' 表示其他不支持格式。"""
    lower_name = file_name.lower()
    if config.include_extensions:
        allowed = tuple(ext.lower() for ext in config.include_extensions)
        if lower_name.endswith(allowed):
            return None
        return "archive" if lower_name.endswith(ARCHIVE_EXTENSIONS) else "unsupported"
    if config.only_supported_extensions:
        if lower_name.endswith(IMA_SUPPORTED_EXTENSIONS):
            return None
        return "archive" if lower_name.endswith(ARCHIVE_EXTENSIONS) else "unsupported"
    return None


def scan_directory(
    root_dir: Path,
    config: ScanConfig | None = None,
    compute_hash: bool = True,
    path_prefix: str = "",
    skipped: Optional[SkippedFilesSummary] = None,
) -> List[LocalFileRecord]:
    """递归扫描单个本地目录并返回排序后的文件快照列表。"""
    cfg = config or ScanConfig()
    resolved_root = root_dir.resolve()
    if not resolved_root.exists():
        raise FileNotFoundError(f"指定的本地目录不存在: {resolved_root}")
    if not resolved_root.is_dir():
        raise NotADirectoryError(f"指定路径不是目录: {resolved_root}")

    records: List[LocalFileRecord] = []
    for current_dir, dir_names, file_names in os.walk(
        resolved_root, followlinks=cfg.follow_symlinks
    ):
        # 过滤隐藏系统目录（如 .git / $RECYCLE.BIN）
        dir_names[:] = sorted(
            d for d in dir_names if not d.startswith(".") and not d.startswith("$")
        )
        for file_name in sorted(file_names):
            if _is_temp_or_system_ignored(file_name, cfg):
                logger.debug("跳过临时/系统文件: %s", file_name)
                continue

            abs_path = Path(current_dir) / file_name
            skip_kind = _classify_extension_skip(file_name, cfg)
            if skip_kind is not None:
                if skipped is not None:
                    try:
                        raw_rel = abs_path.relative_to(resolved_root).as_posix()
                        rel_display = f"{path_prefix}/{raw_rel}" if path_prefix else raw_rel
                    except ValueError:
                        rel_display = file_name
                    if skip_kind == "archive":
                        skipped.archive_files.append(rel_display)
                    else:
                        skipped.unsupported_files.append(rel_display)
                    try:
                        fsize = abs_path.stat().st_size
                    except OSError:
                        fsize = 0
                    skipped.items.append(
                        SkippedFileItem(
                            abs_path=abs_path,
                            rel_path=rel_display,
                            file_name=file_name,
                            extension=Path(file_name).suffix.lower(),
                            file_size=fsize,
                            kind=skip_kind,
                        )
                    )
                logger.debug("跳过不支持格式文件 [%s]: %s", skip_kind, file_name)
                continue

            try:
                stat = abs_path.stat()
                rel_path_obj = abs_path.relative_to(resolved_root)
                raw_rel_path = rel_path_obj.as_posix()
                rel_path = f"{path_prefix}/{raw_rel_path}" if path_prefix else raw_rel_path
                rel_dir = "" if rel_path_obj.parent == Path(".") else rel_path_obj.parent.as_posix()
                digest = compute_sha256(abs_path) if compute_hash else ""
            except OSError as exc:
                logger.warning("读取本地文件失败，已跳过 [%s]: %s", abs_path, exc)
                continue

            records.append(
                LocalFileRecord(
                    abs_path=abs_path,
                    rel_path=rel_path,
                    rel_dir=rel_dir,
                    file_name=file_name,
                    file_size=stat.st_size,
                    mtime_ns=stat.st_mtime_ns,
                    ntfs_file_index=stat.st_ino,
                    sha256=digest,
                )
            )

    logger.info("本地目录扫描完成: %s（共发现 %d 个有效文件）", resolved_root, len(records))
    return records


def scan_directories(
    root_dirs: Sequence[Path],
    config: ScanConfig | None = None,
    compute_hash: bool = True,
    skipped: Optional[SkippedFilesSummary] = None,
) -> List[LocalFileRecord]:
    """扫描一个或多个绑定到同一知识库的本地目录。

    - 单个目录时：保持原始相对路径不变（与既有记录完全兼容）。
    - 多个目录时：自动为每个目录生成唯一 `[目录名]` 前缀用于 `rel_path` 区分，
      同时保持 `rel_dir` 为各目录内部子路径，确保各目录根下的文件均可直传目标知识库根目录。
    """
    unique_roots: List[Path] = []
    seen_resolved: set[str] = set()
    for d in root_dirs:
        resolved = d.resolve()
        key = str(resolved).lower()
        if key not in seen_resolved:
            seen_resolved.add(key)
            unique_roots.append(resolved)

    if not unique_roots:
        return []
    if len(unique_roots) == 1:
        return scan_directory(
            unique_roots[0],
            config=config,
            compute_hash=compute_hash,
            skipped=skipped,
        )

    # 为多个本地目录生成互不冲突的来源标签
    name_counts: Dict[str, int] = {}
    records: List[LocalFileRecord] = []
    for root in unique_roots:
        base = root.name or str(root)
        count = name_counts.get(base, 0) + 1
        name_counts[base] = count
        label = f"[{base}]" if count == 1 else f"[{base}#{count}]"
        records.extend(
            scan_directory(
                root,
                config=config,
                compute_hash=compute_hash,
                path_prefix=label,
                skipped=skipped,
            )
        )

    records.sort(key=lambda r: r.rel_path)
    return records


def scan_local_dirs(
    root_dirs: Sequence[Path],
    config: ScanConfig | None = None,
) -> List[str]:
    """扫描所有绑定本地目录下的相对子目录路径列表（含空目录，按层级升序去重）。"""
    cfg = config or ScanConfig()
    found: set[str] = set()
    for raw_root in root_dirs:
        root = Path(raw_root)
        if not root.is_dir():
            continue
        resolved = root.resolve()
        for current_dir, dir_names, _file_names in os.walk(
            resolved, followlinks=cfg.follow_symlinks
        ):
            dir_names[:] = sorted(
                d for d in dir_names if not d.startswith(".") and not d.startswith("$")
            )
            for dname in dir_names:
                sub = Path(current_dir) / dname
                try:
                    rel = sub.relative_to(resolved).as_posix().strip("/")
                except ValueError:
                    continue
                if rel and rel != ".":
                    found.add(rel)
    # 按路径深度优先、同深度按字母序排列（保证父目录总在子目录前）
    return sorted(found, key=lambda p: (p.count("/"), p.lower()))


def collect_skipped_files(
    root_dirs: Sequence[Path],
    config: ScanConfig | None = None,
) -> SkippedFilesSummary:
    """快速仅遍历文件名，收集目录中自动跳过的压缩文件与不支持格式（不计算哈希、开销极低）。"""
    cfg = config or ScanConfig()
    summary = SkippedFilesSummary()

    unique_roots: List[Path] = []
    seen_resolved: set[str] = set()
    for raw_root in root_dirs:
        root = Path(raw_root)
        if not root.is_dir():
            continue
        resolved = root.resolve()
        key = str(resolved).lower()
        if key not in seen_resolved:
            seen_resolved.add(key)
            unique_roots.append(resolved)

    multi_root = len(unique_roots) > 1
    name_counts: Dict[str, int] = {}
    for resolved_root in unique_roots:
        path_prefix = ""
        if multi_root:
            base = resolved_root.name or str(resolved_root)
            count = name_counts.get(base, 0) + 1
            name_counts[base] = count
            path_prefix = f"[{base}]" if count == 1 else f"[{base}#{count}]"

        for current_dir, dir_names, file_names in os.walk(
            resolved_root, followlinks=cfg.follow_symlinks
        ):
            dir_names[:] = sorted(
                d for d in dir_names if not d.startswith(".") and not d.startswith("$")
            )
            for file_name in sorted(file_names):
                if _is_temp_or_system_ignored(file_name, cfg):
                    continue
                skip_kind = _classify_extension_skip(file_name, cfg)
                if skip_kind is None:
                    continue
                abs_path = Path(current_dir) / file_name
                try:
                    raw_rel = abs_path.relative_to(resolved_root).as_posix()
                    rel_display = f"{path_prefix}/{raw_rel}" if path_prefix else raw_rel
                except ValueError:
                    rel_display = file_name
                try:
                    fsize = abs_path.stat().st_size
                except OSError:
                    fsize = 0
                if skip_kind == "archive":
                    summary.archive_files.append(rel_display)
                else:
                    summary.unsupported_files.append(rel_display)
                summary.items.append(
                    SkippedFileItem(
                        abs_path=abs_path,
                        rel_path=rel_display,
                        file_name=file_name,
                        extension=Path(file_name).suffix.lower(),
                        file_size=fsize,
                        kind=skip_kind,
                    )
                )
    return summary
