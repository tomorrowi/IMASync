"""SQLite WAL 状态库、崩溃恢复与脱敏审计日志单元测试。"""

from __future__ import annotations

from pathlib import Path

from normsync.db.models import FileRecord, SyncStatus
from normsync.db.repository import SyncRepository


def test_repository_upsert_stats_and_crash_recovery(tmp_path: Path) -> None:
    repo = SyncRepository(tmp_path / "normsync.db")
    try:
        r1 = FileRecord(
            file_uid="u-1",
            local_abs_path="D:/WPS/a.pdf",
            rel_path="a.pdf",
            rel_dir="",
            file_name="a.pdf",
            file_size=100,
            mtime_ns=1000,
            ntfs_file_index=11,
            sha256="aaa",
            ima_kb_id="kb_1",
            ima_media_id="m_1",
            sync_status=SyncStatus.SYNCED,
        )
        r2 = FileRecord(
            file_uid="u-2",
            local_abs_path="D:/WPS/b.pdf",
            rel_path="b.pdf",
            rel_dir="",
            file_name="b.pdf",
            file_size=200,
            mtime_ns=2000,
            ntfs_file_index=22,
            sha256="bbb",
            ima_kb_id="kb_1",
            ima_media_id="",
            sync_status=SyncStatus.SYNCING,
        )
        repo.upsert_file(r1)
        repo.upsert_file(r2)

        recovered = repo.recover_interrupted_syncing()
        assert recovered == 1

        r2_after = repo.get_file("u-2")
        assert r2_after is not None
        assert r2_after.sync_status == SyncStatus.NEW_PENDING

        stats = repo.get_stats()
        assert stats.total_tracked == 2
        assert stats.synced == 1
        assert stats.pending == 1

        repo.add_log(
            action="TEST",
            result="FAILED",
            file_uid="u-2",
            file_name="b.pdf",
            detail="ima-openapi-apikey=SECRET_SHOULD_NOT_APPEAR",
        )
        logs = repo.list_recent_logs(limit=10)
        assert len(logs) == 1
        assert "SECRET_SHOULD_NOT_APPEAR" not in logs[0].detail
    finally:
        repo.close()
