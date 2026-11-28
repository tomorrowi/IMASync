"""PyInstaller 独立打包入口脚本。"""

from __future__ import annotations

import os
import sys

# Windows 无控制台模式（console=False）下 stdout/stderr 初始为 None，
# 必须在导入任何第三方库前安全重定向，防止导入期日志/警告写入报错。
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

from normsync.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main())
