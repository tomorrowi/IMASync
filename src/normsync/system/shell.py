"""Windows 文件资源管理器定位与打开辅助模块。

使用 Win32 Shell API（`SHOpenFolderAndSelectItems`）优先定位并选中目标文件，
规避 `subprocess.Popen(["explorer", f"/select,{path}"])` 在路径包含空格时
将 `/select,` 一并包裹进双引号导致资源管理器回退打开“文档”目录的问题。
"""

from __future__ import annotations

import ctypes
import logging
import os
from pathlib import Path
import subprocess
import sys
from typing import Union

logger = logging.getLogger("normsync.system.shell")

_COINIT_APARTMENTTHREADED = 0x2
_S_OK = 0
_S_FALSE = 1


def _build_explorer_select_cmdline(norm_path: str) -> str:
    """构造 Windows explorer.exe 正确带引号的 /select 命令行。

    注意：不能使用 ``["explorer", f"/select,{path}"]``，因为当 ``path`` 含空格时，
    Python 会将其转义为 ``explorer "/select,D:\\a b\\c.pdf"``，导致 explorer
    无法识别 ``/select,`` 开关并回退打开系统默认的“文档”文件夹。
    """
    return f'explorer.exe /select,"{norm_path}"'


def _select_item_via_shell32(norm_path: str) -> bool:
    """通过 Win32 Shell32 API 打开所在目录并高亮选中目标文件。"""
    if sys.platform != "win32":
        return False

    ole32 = ctypes.WinDLL("ole32")
    shell32 = ctypes.WinDLL("shell32")

    co_init = ole32.CoInitializeEx
    co_init.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    co_init.restype = ctypes.c_long

    co_uninit = ole32.CoUninitialize
    co_uninit.argtypes = []
    co_uninit.restype = None

    il_create = shell32.ILCreateFromPathW
    il_create.argtypes = [ctypes.c_wchar_p]
    il_create.restype = ctypes.c_void_p

    il_free = shell32.ILFree
    il_free.argtypes = [ctypes.c_void_p]
    il_free.restype = None

    sh_open = shell32.SHOpenFolderAndSelectItems
    sh_open.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_ulong]
    sh_open.restype = ctypes.c_long

    hr_init = int(co_init(None, _COINIT_APARTMENTTHREADED))
    if hr_init not in (_S_OK, _S_FALSE):
        logger.debug("CoInitializeEx 返回非 STA 状态 (hr=0x%08X)，回退至 explorer.exe。", hr_init & 0xFFFFFFFF)
        return False

    try:
        pidl = il_create(norm_path)
        if not pidl:
            logger.debug("ILCreateFromPathW 无法解析路径: %s", norm_path)
            return False
        try:
            hr = int(sh_open(pidl, 0, None, 0))
            if hr != _S_OK:
                logger.debug("SHOpenFolderAndSelectItems 返回失败 (hr=0x%08X): %s", hr & 0xFFFFFFFF, norm_path)
                return False
            return True
        finally:
            il_free(pidl)
    finally:
        co_uninit()


def reveal_path_in_explorer(target: Union[Path, str]) -> bool:
    """在系统文件管理器中打开目标文件所在目录并选中该文件。

    处理策略：
    1. 目标为已存在文件：优先使用 ``SHOpenFolderAndSelectItems`` 定位选中；
       失败时回退至正确引号格式的 ``explorer.exe /select,"<path>"``；
       仍失败时回退至直接打开其父目录。
    2. 目标为已存在目录：直接打开该目录。
    3. 目标已不存在但其父目录存在：打开其父目录。
    4. 路径为空或文件与父目录均不存在：返回 ``False``。
    """
    raw = str(target).strip() if target is not None else ""
    if not raw:
        return False

    path = Path(raw)
    if path.is_file():
        norm_path = os.path.normpath(os.path.abspath(str(path)))
        if sys.platform == "win32":
            try:
                if _select_item_via_shell32(norm_path):
                    return True
            except Exception as exc:
                logger.debug("SHOpenFolderAndSelectItems 调用异常，回退 explorer.exe: %s", exc)
            try:
                subprocess.Popen(_build_explorer_select_cmdline(norm_path))
                return True
            except Exception as exc:
                logger.warning("explorer.exe /select 启动失败，回退打开父目录: %s", exc)
                parent_dir = os.path.dirname(norm_path)
                if parent_dir and os.path.isdir(parent_dir):
                    os.startfile(parent_dir)
                    return True
                return False
        return False

    if path.is_dir():
        norm_dir = os.path.normpath(os.path.abspath(str(path)))
        os.startfile(norm_dir)
        return True

    parent = path.parent
    if str(parent) and parent.is_dir():
        norm_parent = os.path.normpath(os.path.abspath(str(parent)))
        os.startfile(norm_parent)
        return True

    return False
