"""Windows 单实例运行互斥锁与已运行实例唤醒机制。

使用 Windows 内核命名互斥体（CreateMutexW）确保同一用户会话中只运行一个 IMA Sync 实例：
1. 进程正常退出或异常崩溃时，操作系统内核自动释放互斥体，绝不会残留死锁文件。
2. 重复启动时通过命名事件（CreateEventW / SetEvent）通知正在运行的实例恢复主窗口并置顶。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import logging
import sys
import threading
from typing import Callable, Optional

logger = logging.getLogger("normsync.system.single_instance")

_ERROR_ALREADY_EXISTS = 183
_WAIT_OBJECT_0 = 0x00000000
_EVENT_MODIFY_STATE = 0x0002


def _load_kernel32():  # type: ignore[no-untyped-def]
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    k32.CreateMutexW.restype = wintypes.HANDLE

    k32.ReleaseMutex.argtypes = [wintypes.HANDLE]
    k32.ReleaseMutex.restype = wintypes.BOOL

    k32.CreateEventW.argtypes = [
        wintypes.LPVOID,
        wintypes.BOOL,
        wintypes.BOOL,
        wintypes.LPCWSTR,
    ]
    k32.CreateEventW.restype = wintypes.HANDLE

    k32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    k32.OpenEventW.restype = wintypes.HANDLE

    k32.SetEvent.argtypes = [wintypes.HANDLE]
    k32.SetEvent.restype = wintypes.BOOL

    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD

    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    return k32


class SingleInstanceGuard:
    """确保 IMA Sync 仅运行单个实例，并支持唤醒已运行的窗口。"""

    def __init__(self, name: str = "IMASync_SingleInstance") -> None:
        self._name = name
        self._mutex_name = f"Local\\{name}_Mutex"
        self._event_name = f"Local\\{name}_Wakeup_Event"
        self._mutex_handle: Optional[int] = None
        self._event_handle: Optional[int] = None
        self._stop_event = threading.Event()
        self._listener_thread: Optional[threading.Thread] = None
        self._acquired = False
        self._kernel32 = _load_kernel32() if sys.platform == "win32" else None

    @property
    def is_acquired(self) -> bool:
        return self._acquired

    def acquire(self) -> bool:
        """尝试获取单实例锁。成功返回 True；若已有实例运行返回 False。"""
        if self._acquired:
            return True
        if self._kernel32 is None:
            self._acquired = True
            return True

        ctypes.set_last_error(0)
        handle = self._kernel32.CreateMutexW(None, True, self._mutex_name)
        last_err = ctypes.get_last_error()
        if not handle:
            logger.warning("创建单实例互斥体失败 (err=%s)，放行本次启动。", last_err)
            return True

        if last_err == _ERROR_ALREADY_EXISTS:
            self._kernel32.CloseHandle(handle)
            return False

        self._mutex_handle = int(handle)
        event_handle = self._kernel32.CreateEventW(None, False, False, self._event_name)
        if event_handle:
            self._event_handle = int(event_handle)
        self._acquired = True
        return True

    def notify_existing(self) -> bool:
        """向正在运行的已有实例发送唤醒信号，使其从托盘恢复并置顶窗口。"""
        if self._kernel32 is None:
            return False
        handle = self._kernel32.OpenEventW(_EVENT_MODIFY_STATE, False, self._event_name)
        if not handle:
            return False
        try:
            return bool(self._kernel32.SetEvent(handle))
        finally:
            self._kernel32.CloseHandle(handle)

    def start_activation_listener(self, on_activate: Callable[[], None]) -> None:
        """启动后台守护线程监听来自重复启动进程的唤醒信号。"""
        if not self._acquired or self._kernel32 is None or not self._event_handle:
            return
        if self._listener_thread is not None and self._listener_thread.is_alive():
            return
        self._stop_event.clear()

        def _watch() -> None:
            while not self._stop_event.is_set() and self._event_handle:
                wait_res = self._kernel32.WaitForSingleObject(self._event_handle, 300)
                if self._stop_event.is_set():
                    break
                if wait_res == _WAIT_OBJECT_0:
                    try:
                        on_activate()
                    except Exception as exc:
                        logger.debug("处理单实例唤醒回调时忽略异常: %s", exc)

        self._listener_thread = threading.Thread(
            target=_watch,
            name="NormSync-SingleInstance-Listener",
            daemon=True,
        )
        self._listener_thread.start()

    def release(self) -> None:
        """停止唤醒监听并释放互斥体与事件句柄。"""
        self._stop_event.set()
        if self._listener_thread is not None and self._listener_thread.is_alive():
            self._listener_thread.join(timeout=1.0)
        self._listener_thread = None

        if self._kernel32 is not None:
            if self._event_handle:
                try:
                    self._kernel32.CloseHandle(self._event_handle)
                except Exception:
                    pass
                self._event_handle = None
            if self._mutex_handle:
                try:
                    self._kernel32.ReleaseMutex(self._mutex_handle)
                except Exception:
                    pass
                try:
                    self._kernel32.CloseHandle(self._mutex_handle)
                except Exception:
                    pass
                self._mutex_handle = None
        self._acquired = False
