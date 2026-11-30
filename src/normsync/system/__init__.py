"""Windows 系统集成子模块（开机自启动、单实例互斥等）。"""

from normsync.system.autostart import (
    get_autostart_command,
    is_autostart_enabled,
    set_autostart_enabled,
)
from normsync.system.shell import reveal_path_in_explorer
from normsync.system.single_instance import SingleInstanceGuard

__all__ = [
    "SingleInstanceGuard",
    "get_autostart_command",
    "is_autostart_enabled",
    "reveal_path_in_explorer",
    "set_autostart_enabled",
]
