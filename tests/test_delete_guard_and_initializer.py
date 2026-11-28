"""删除保护机制与首次初始化对齐单元测试。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

from normsync.config import SyncConfig
from normsync.db.models import FileRecord, SyncStatus
from normsync.db.repository import SyncRepository
from normsync.sync.delete_guard import DeleteProtector
from normsync.sync.initializer import InitialSyncPlanner


def _make_record(uid: str, name: str) -> FileRecord:
    return FileRecord(
        file_uid=uid,
        local_abs_path=f"D:/WPS/{name}",
        rel_path=name,
        rel_dir="",
        file_name=name,
        file_size=10,
        mtime_ns=1,
        ntfs_file_index=1,
        sha256=f"sha_{uid}",
        ima_kb_id="kb_test",
        ima_media_id=f"m_{uid}",
        sync_status=SyncStatus.SYNCED,
    )


def test_delete_protector_blocks_uninitialized_empty_dir_and_batch_spike(tmp_path: Path) -> None:
    cfg = SyncConfig(delete_max_batch_count=2, delete_max_batch_ratio=0.2, delete_grace_hours=24.0)
    guard = DeleteProtector(cfg)
    missing = [_make_record("1", "a.pdf")]

    # 未初始化严禁删除
    res = guard.evaluate(
        root_dir=tmp_path,
        missing_records=missing,
        total_tracked=5,
        is_full_scan=True,
        is_initialized=False,
    )
    assert res.allowed is False

    # 目录突然变空（历史跟踪 >= 3）触发熔断暂停
    res_empty = guard.evaluate(
        root_dir=tmp_path,
        missing_records=missing,
        total_tracked=5,
        is_full_scan=True,
        is_initialized=True,
    )
    assert res_empty.allowed is False
    assert res_empty.paused_sync is True

    # 放入一个保留文件后，超过批量阈值（3 > 2）触发熔断暂停
    (tmp_path / "keep.pdf").write_bytes(b"ok")
    res_spike = guard.evaluate(
        root_dir=tmp_path,
        missing_records=[_make_record("1", "a.pdf"), _make_record("2", "b.pdf"), _make_record("3", "c.pdf")],
        total_tracked=10,
        is_full_scan=True,
        is_initialized=True,
    )
    assert res_spike.allowed is False
    assert res_spike.paused_sync is True

    # 正常单文件删除进入宽限期
    res_ok = guard.evaluate(
        root_dir=tmp_path,
        missing_records=missing,
        total_tracked=10,
        is_full_scan=True,
        is_initialized=True,
    )
    assert res_ok.allowed is True
    assert res_ok.grace_until_iso != ""


def test_initial_sync_planner_never_deletes_remote_only_and_detects_conflicts(tmp_path: Path) -> None:
    wps_dir = tmp_path / "wps"
    wps_dir.mkdir()
    (wps_dir / "matched.pdf").write_bytes(b"m1")
    (wps_dir / "brand_new.pdf").write_bytes(b"n1")
    (wps_dir / "dup.pdf").write_bytes(b"d1")

    mock_client = MagicMock()
    mock_client.list_all_knowledge_items.return_value = [
        {"media_id": "m_1", "normalized_title": "matched.pdf", "remote_rel_dir": "", "parent_folder_id": "kb_t", "is_folder": False},
        {"media_id": "m_2", "normalized_title": "dup.pdf", "remote_rel_dir": "", "parent_folder_id": "kb_t", "is_folder": False},
        {"media_id": "m_3", "normalized_title": "dup.pdf", "remote_rel_dir": "", "parent_folder_id": "kb_t", "is_folder": False},
        {"media_id": "m_only", "normalized_title": "remote_only.pdf", "remote_rel_dir": "", "parent_folder_id": "kb_t", "is_folder": False},
    ]

    repo = SyncRepository(tmp_path / "init.db")
    try:
        planner = InitialSyncPlanner(repo, mock_client)
        plan = planner.build_plan(wps_root_dir=wps_dir, ima_kb_id="kb_t", ima_kb_name="NormSync_Test")

        assert len(plan.matched_pairs) == 1
        assert len(plan.to_upload) == 1
        assert len(plan.name_conflicts) == 1
        assert len(plan.remote_only) == 1

        stats = planner.apply_plan(plan, trust_matched_as_synced=True)
        assert stats == {
            "linked": 1,
            "to_upload": 1,
            "conflicts": 1,
            "remote_only_preserved": 1,
        }
        assert repo.get_meta("initialized") == "true"
        assert len(repo.list_files_by_status(SyncStatus.DELETE_CANDIDATE)) == 0
    finally:
        repo.close()
