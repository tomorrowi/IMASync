"""测试 Windows 资源管理器文件定位与目录打开逻辑。"""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

from normsync.system.shell import (
    _build_explorer_select_cmdline,
    reveal_path_in_explorer,
)


def test_build_explorer_select_cmdline_quotes_only_path() -> None:
    """路径含空格与中文时，双引号只能包裹路径，不得包裹 /select, 开关。"""
    p = r"D:\Downloads\MuseLink\IMASync\WPS_Test\GB 3608-2025 高处作业分级.pdf"
    cmd = _build_explorer_select_cmdline(p)
    assert cmd == f'explorer.exe /select,"{p}"'
    assert not cmd.startswith('explorer.exe "/select,')


def test_reveal_existing_file_prefers_shell32_api(tmp_path: Path) -> None:
    """已存在文件（含空格、逗号、中文）优先走 Shell32 API 定位。"""
    target = tmp_path / "WPS_Test" / "GB 3608-2025 高处作业分级, 修订版.pdf"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"%PDF-1.4")

    expected = os.path.normpath(os.path.abspath(str(target)))
    with (
        patch("normsync.system.shell._select_item_via_shell32", return_value=True) as mock_shell32,
        patch("normsync.system.shell.subprocess.Popen") as mock_popen,
    ):
        assert reveal_path_in_explorer(target) is True
        mock_shell32.assert_called_once_with(expected)
        mock_popen.assert_not_called()


def test_reveal_existing_file_falls_back_to_properly_quoted_explorer(tmp_path: Path) -> None:
    """Shell32 API 返回 False 时，回退至正确引号格式的 explorer.exe /select 命令行。"""
    target = tmp_path / "dir with space" / "GB 3608-2025 高处作业分级.pdf"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"%PDF-1.4")

    expected = os.path.normpath(os.path.abspath(str(target)))
    with (
        patch("normsync.system.shell._select_item_via_shell32", return_value=False) as mock_shell32,
        patch("normsync.system.shell.subprocess.Popen") as mock_popen,
    ):
        assert reveal_path_in_explorer(target) is True
        mock_shell32.assert_called_once_with(expected)
        mock_popen.assert_called_once_with(f'explorer.exe /select,"{expected}"')


def test_reveal_existing_file_falls_back_to_parent_dir_when_explorer_raises(tmp_path: Path) -> None:
    """Shell32 与 explorer.exe 均异常时，回退至直接打开父目录。"""
    target = tmp_path / "sub dir" / "doc 1.pdf"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"ok")

    expected_parent = os.path.normpath(os.path.abspath(str(target.parent)))
    with (
        patch("normsync.system.shell._select_item_via_shell32", side_effect=OSError("shell32 error")),
        patch("normsync.system.shell.subprocess.Popen", side_effect=OSError("popen error")),
        patch("normsync.system.shell.os.startfile") as mock_startfile,
    ):
        assert reveal_path_in_explorer(target) is True
        mock_startfile.assert_called_once_with(expected_parent)


def test_reveal_missing_file_opens_existing_parent_dir(tmp_path: Path) -> None:
    """文件已删除但父目录仍存在时，打开父目录。"""
    missing = tmp_path / "existing_dir" / "deleted file.pdf"
    missing.parent.mkdir(parents=True, exist_ok=True)

    expected_parent = os.path.normpath(os.path.abspath(str(missing.parent)))
    with patch("normsync.system.shell.os.startfile") as mock_startfile:
        assert reveal_path_in_explorer(missing) is True
        mock_startfile.assert_called_once_with(expected_parent)


def test_reveal_directory_opens_directory(tmp_path: Path) -> None:
    """目标本身是目录时，直接打开该目录。"""
    folder = tmp_path / "folder with space"
    folder.mkdir(parents=True, exist_ok=True)

    expected = os.path.normpath(os.path.abspath(str(folder)))
    with patch("normsync.system.shell.os.startfile") as mock_startfile:
        assert reveal_path_in_explorer(folder) is True
        mock_startfile.assert_called_once_with(expected)


def test_reveal_empty_or_nonexistent_returns_false(tmp_path: Path) -> None:
    """空路径或文件与父目录均不存在时返回 False。"""
    assert reveal_path_in_explorer("") is False
    assert reveal_path_in_explorer("   ") is False
    missing = tmp_path / "no_such_parent" / "no_such_file.pdf"
    assert reveal_path_in_explorer(missing) is False
