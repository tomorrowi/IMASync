"""Windows 开机自启动管理模块（基于当前用户注册表 HKCU Run 项，无需管理员权限）。"""

from __future__ import annotations

import logging
from pathlib import Path
import sys
from typing import Optional

logger = logging.getLogger("normsync.system.autostart")

RUN_REGISTRY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_RUN_VALUE_NAME = "NormSync"


def _resolve_pythonw_executable() -> Path:
    """优先使用当前虚拟环境的 pythonw.exe，无黑框静默启动。"""
    exe = Path(sys.executable).resolve()
    candidate = exe.with_name("pythonw.exe")
    if candidate.is_file():
        return candidate
    return exe


def build_autostart_command(
    *,
    start_minimized: bool = True,
    frozen: Optional[bool] = None,
    executable: Optional[Path] = None,
) -> str:
    """构造写入注册表的自启动命令行（自动适配打包后的 x64 .exe 与 Python 脚本模式）。"""
    is_frozen = getattr(sys, "frozen", False) if frozen is None else bool(frozen)
    flag = " --minimized" if start_minimized else ""
    if is_frozen:
        exe = (executable or Path(sys.executable)).resolve()
        return f'"{exe}"{flag}'
    pythonw = executable.resolve() if executable is not None else _resolve_pythonw_executable()
    return f'"{pythonw}" -m normsync{flag}'


def get_autostart_command(value_name: str = APP_RUN_VALUE_NAME) -> Optional[str]:
    """查询当前注册表中的 NormSync 开机自启动命令；未设置返回 None。"""
    if sys.platform != "win32":
        return None
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REGISTRY_PATH, 0, winreg.KEY_READ) as key:
            val, _reg_type = winreg.QueryValueEx(key, value_name)
            return str(val) if val else None
    except FileNotFoundError:
        return None
    except OSError as exc:
        logger.warning("读取 Windows 自启动注册表失败: %s", exc)
        return None


def is_autostart_enabled(value_name: str = APP_RUN_VALUE_NAME) -> bool:
    """判断 NormSync 开机自启动是否已开启。"""
    return bool(get_autostart_command(value_name=value_name))


def set_autostart_enabled(
    enabled: bool,
    *,
    start_minimized: bool = True,
    value_name: str = APP_RUN_VALUE_NAME,
) -> None:
    """开启或关闭当前用户的 Windows 开机自启动。"""
    if sys.platform != "win32":
        raise OSError("仅支持在 Windows 系统配置开机自启动。")
    import winreg

    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER,
        RUN_REGISTRY_PATH,
        0,
        winreg.KEY_SET_VALUE,
    ) as key:
        if enabled:
            cmd = build_autostart_command(start_minimized=start_minimized)
            winreg.SetValueEx(key, value_name, 0, winreg.REG_SZ, cmd)
            logger.info("已开启 Windows 开机自启动: %s", cmd)
        else:
            try:
                winreg.DeleteValue(key, value_name)
                logger.info("已关闭 Windows 开机自启动。")
            except FileNotFoundError:
                pass
