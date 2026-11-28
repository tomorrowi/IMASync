"""WPS 本地同步目录实时监控（Watchdog）与定时全量扫描调度器。"""

from __future__ import annotations

import logging
from pathlib import Path
import threading
from typing import Callable, Optional

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

logger = logging.getLogger("normsync.sync.watcher")


class _DebouncedEventHandler(FileSystemEventHandler):
    """将高频文件系统事件合并去抖后触发回调，避免一次保存触发十余次扫描。"""

    def __init__(
        self,
        on_change: Callable[[], None],
        debounce_seconds: float = 2.0,
    ) -> None:
        super().__init__()
        self._on_change = on_change
        self._debounce_seconds = max(0.2, debounce_seconds)
        self._lock = threading.Lock()
        self._timer: Optional[threading.Timer] = None

    def _schedule(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
            self._timer = threading.Timer(self._debounce_seconds, self._fire)
            self._timer.daemon = True
            self._timer.start()

    def _fire(self) -> None:
        try:
            self._on_change()
        except Exception as exc:
            logger.exception("Watchdog 回调执行异常: %s", exc)

    def on_any_event(self, event: FileSystemEvent) -> None:
        if event.is_directory and event.event_type == "modified":
            return
        self._schedule()

    def cancel(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None


class WpsDirectoryWatcher:
    """结合 Watchdog 实时事件与定时全量扫描的双轨监控器。"""

    def __init__(
        self,
        root_dir: Path,
        *,
        on_fs_change: Callable[[], None],
        on_periodic_scan: Callable[[], None],
        debounce_seconds: float = 2.0,
        full_scan_interval_seconds: int = 900,
    ) -> None:
        self._root_dir = root_dir.resolve()
        self._on_fs_change = on_fs_change
        self._on_periodic_scan = on_periodic_scan
        self._debounce_seconds = debounce_seconds
        self._full_scan_interval = max(10, full_scan_interval_seconds)

        self._observer: Optional[Observer] = None
        self._handler: Optional[_DebouncedEventHandler] = None
        self._stop_event = threading.Event()
        self._periodic_thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._observer is not None:
            return
        if not self._root_dir.is_dir():
            raise NotADirectoryError(f"无法启动监控，目录不存在: {self._root_dir}")

        self._stop_event.clear()
        self._handler = _DebouncedEventHandler(
            on_change=self._on_fs_change,
            debounce_seconds=self._debounce_seconds,
        )
        self._observer = Observer()
        self._observer.schedule(self._handler, str(self._root_dir), recursive=True)
        self._observer.start()

        self._periodic_thread = threading.Thread(
            target=self._periodic_loop,
            name="NormSync-PeriodicScan",
            daemon=True,
        )
        self._periodic_thread.start()
        logger.info(
            "已启动 WPS 目录监控: %s（定时全量扫描间隔 %d 秒）",
            self._root_dir,
            self._full_scan_interval,
        )

    def _periodic_loop(self) -> None:
        while not self._stop_event.wait(self._full_scan_interval):
            try:
                self._on_periodic_scan()
            except Exception as exc:
                logger.exception("定时全量扫描执行异常: %s", exc)

    def stop(self) -> None:
        self._stop_event.set()
        if self._handler is not None:
            self._handler.cancel()
            self._handler = None
        if self._observer is not None:
            self._observer.stop()
            self._observer.join(timeout=5.0)
            self._observer = None
        if self._periodic_thread is not None:
            self._periodic_thread.join(timeout=2.0)
            self._periodic_thread = None
        logger.info("已停止 WPS 目录监控。")
