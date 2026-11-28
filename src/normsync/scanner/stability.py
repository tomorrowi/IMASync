"""WPS 文件稳定性判断守卫。

防止 WPS 企业云盘本地客户端尚在下载或写入大文件时提前读取与上传：
1. 连续两次采样确认文件大小与修改时间均未变化；
2. 自首次稳定采样起至少经过可配置的静默期（默认 30 秒）；
3. 尝试以只读模式打开并读取文件头部字节，确认文件可正常读取未被独占锁死。
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
from pathlib import Path
import time
from typing import Callable, Dict

logger = logging.getLogger("normsync.scanner.stability")


@dataclass
class _FileSample:
    file_size: int
    mtime_ns: int
    first_seen_ts: float
    last_checked_ts: float
    consecutive_matches: int


class FileStabilityGuard:
    """有状态的文件稳定性评估器。"""

    def __init__(
        self,
        *,
        stability_seconds: float = 30.0,
        required_checks: int = 2,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._stability_seconds = max(0.0, stability_seconds)
        self._required_checks = max(1, required_checks)
        self._clock = clock
        self._samples: Dict[str, _FileSample] = {}

    @staticmethod
    def _is_readable(file_path: Path) -> bool:
        """检查文件是否能正常打开读取（排除 WPS 独占锁或云端占位不可读）。"""
        try:
            with file_path.open("rb") as fp:
                fp.read(16)
            return True
        except OSError as exc:
            logger.debug("文件暂不可读 [%s]: %s", file_path.name, exc)
            return False

    def is_stable(self, file_path: Path) -> bool:
        """对单个文件执行一次稳定性检查；满足全部条件时返回 True。"""
        key = str(file_path.resolve())
        now = self._clock()

        try:
            stat = file_path.stat()
        except OSError:
            self._samples.pop(key, None)
            return False

        size = stat.st_size
        mtime_ns = stat.st_mtime_ns
        prev = self._samples.get(key)

        if prev is None or prev.file_size != size or prev.mtime_ns != mtime_ns:
            self._samples[key] = _FileSample(
                file_size=size,
                mtime_ns=mtime_ns,
                first_seen_ts=now,
                last_checked_ts=now,
                consecutive_matches=1,
            )
            return False

        # 大小和修改时间与上次一致，累加稳定次数
        prev.consecutive_matches += 1
        prev.last_checked_ts = now

        elapsed = now - prev.first_seen_ts
        if prev.consecutive_matches < self._required_checks:
            return False
        if elapsed < self._stability_seconds:
            return False
        if not self._is_readable(file_path):
            return False

        return True

    def forget(self, file_path: Path) -> None:
        """文件删除或同步完成后清理观测缓存。"""
        self._samples.pop(str(file_path.resolve()), None)

    def clear(self) -> None:
        self._samples.clear()
