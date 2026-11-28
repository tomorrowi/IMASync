"""文件稳定性守卫与三元身份变化识别单元测试。"""

from __future__ import annotations

from pathlib import Path

from normsync.db.models import FileRecord, SyncStatus
from normsync.scanner.local_scanner import LocalFileRecord
from normsync.scanner.stability import FileStabilityGuard
from normsync.sync.identity import ChangeType, detect_changes


def test_stability_guard_requires_window_and_two_matching_checks(tmp_path: Path) -> None:
    pdf = tmp_path / "norm.pdf"
    pdf.write_bytes(b"%PDF-1.4\ninitial")

    now = [100.0]
    guard = FileStabilityGuard(
        stability_seconds=30.0,
        required_checks=2,
        clock=lambda: now[0],
    )

    # 第 1 次采样：尚未稳定
    assert guard.is_stable(pdf) is False

    # 10 秒后第 2 次采样：不足 30 秒，仍未稳定
    now[0] = 110.0
    assert guard.is_stable(pdf) is False

    # 31 秒后第 3 次采样：满足 >= 30 秒且连续一致且可读
    now[0] = 131.0
    assert guard.is_stable(pdf) is True

    # 文件被修改后必须重置计时
    pdf.write_bytes(b"%PDF-1.4\nmodified_content_longer")
    now[0] = 132.0
    assert guard.is_stable(pdf) is False


def test_identity_detects_rename_move_content_change_and_version_coexistence() -> None:
    db_records = [
        FileRecord(
            file_uid="u1",
            local_abs_path="D:/WPS/GB_T_XXXX-2020.pdf",
            rel_path="GB_T_XXXX-2020.pdf",
            rel_dir="",
            file_name="GB_T_XXXX-2020.pdf",
            file_size=100,
            mtime_ns=1,
            ntfs_file_index=1001,
            sha256="sha_2020",
            ima_media_id="m_1",
            sync_status=SyncStatus.SYNCED,
        ),
        FileRecord(
            file_uid="u2",
            local_abs_path="D:/WPS/old_name.pdf",
            rel_path="old_name.pdf",
            rel_dir="",
            file_name="old_name.pdf",
            file_size=200,
            mtime_ns=2,
            ntfs_file_index=1002,
            sha256="sha_u2",
            ima_media_id="m_2",
            sync_status=SyncStatus.SYNCED,
        ),
        FileRecord(
            file_uid="u3",
            local_abs_path="D:/WPS/subA/move_me.pdf",
            rel_path="subA/move_me.pdf",
            rel_dir="subA",
            file_name="move_me.pdf",
            file_size=300,
            mtime_ns=3,
            ntfs_file_index=1003,
            sha256="sha_u3",
            ima_media_id="m_3",
            sync_status=SyncStatus.SYNCED,
        ),
        FileRecord(
            file_uid="u4",
            local_abs_path="D:/WPS/removed.pdf",
            rel_path="removed.pdf",
            rel_dir="",
            file_name="removed.pdf",
            file_size=400,
            mtime_ns=4,
            ntfs_file_index=1004,
            sha256="sha_u4",
            ima_media_id="m_4",
            sync_status=SyncStatus.SYNCED,
        ),
    ]

    local_files = [
        # 旧版 2020 保留不变
        LocalFileRecord(
            abs_path=Path("D:/WPS/GB_T_XXXX-2020.pdf"),
            rel_path="GB_T_XXXX-2020.pdf",
            rel_dir="",
            file_name="GB_T_XXXX-2020.pdf",
            file_size=100,
            mtime_ns=1,
            ntfs_file_index=1001,
            sha256="sha_2020",
        ),
        # 新版 2025 并存新增
        LocalFileRecord(
            abs_path=Path("D:/WPS/GB_T_XXXX-2025.pdf"),
            rel_path="GB_T_XXXX-2025.pdf",
            rel_dir="",
            file_name="GB_T_XXXX-2025.pdf",
            file_size=150,
            mtime_ns=5,
            ntfs_file_index=1005,
            sha256="sha_2025",
        ),
        # 同目录改名（NTFS ino 相同）
        LocalFileRecord(
            abs_path=Path("D:/WPS/new_name.pdf"),
            rel_path="new_name.pdf",
            rel_dir="",
            file_name="new_name.pdf",
            file_size=200,
            mtime_ns=6,
            ntfs_file_index=1002,
            sha256="sha_u2",
        ),
        # 跨目录移动（即使 ino 变了，SHA-256 唯一匹配）
        LocalFileRecord(
            abs_path=Path("D:/WPS/subB/move_me.pdf"),
            rel_path="subB/move_me.pdf",
            rel_dir="subB",
            file_name="move_me.pdf",
            file_size=300,
            mtime_ns=7,
            ntfs_file_index=9999,
            sha256="sha_u3",
        ),
    ]

    events = detect_changes(local_files, db_records)
    by_type = {e.change_type: e for e in events}

    assert ChangeType.UNCHANGED in by_type
    assert ChangeType.NEW in by_type
    assert by_type[ChangeType.NEW].local_file.file_name == "GB_T_XXXX-2025.pdf"
    assert ChangeType.RENAMED in by_type
    assert by_type[ChangeType.RENAMED].db_record.file_uid == "u2"
    assert ChangeType.MOVED in by_type
    assert by_type[ChangeType.MOVED].db_record.file_uid == "u3"
    assert ChangeType.DELETED in by_type
    assert by_type[ChangeType.DELETED].db_record.file_uid == "u4"
