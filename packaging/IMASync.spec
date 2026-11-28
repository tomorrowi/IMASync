# -*- mode: python ; coding: utf-8 -*-
"""IMA Sync Windows x64 PyInstaller 打包配置（--onedir 极速启动模式）。"""

from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

PROJECT_ROOT = Path(SPECPATH).resolve().parent
ICON_PATH = PROJECT_ROOT / "assets" / "app.ico"

datas = collect_data_files("customtkinter")
if ICON_PATH.is_file():
    datas.append((str(ICON_PATH), "assets"))

hiddenimports = [
    "keyring.backends.Windows",
    "win32ctypes.pywin32",
    "win32ctypes.pywin32.win32cred",
    "win32ctypes.pywin32.pywintypes",
    "pystray._win32",
    "PIL._tkinter_finder",
    "watchdog.observers.read_directory_changes",
    *collect_submodules("customtkinter"),
]

a = Analysis(
    [str(PROJECT_ROOT / "packaging" / "entrypoint.py")],
    pathex=[str(PROJECT_ROOT / "src")],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["matplotlib", "numpy", "scipy", "pandas", "pytest"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="IMA Sync",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ICON_PATH) if ICON_PATH.is_file() else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="IMA Sync",
)
