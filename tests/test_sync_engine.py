"""SyncEngine 端到端行为单元测试（上传回查、改名不重传、删除保护与远程核销）。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

from normsync.config import SyncConfig
from normsync.db.models import SyncStatus
from normsync.db.repository import SyncRepository
from normsync.scanner.stability import FileStabilityGuard
from normsync.sync.engine import SyncEngine


def test_sync_engine_full_lifecycle_upload_rename_delete_and_reconcile(tmp_path: Path) -> None:
    wps_dir = tmp_path / "WPS_Root"
    wps_dir.mkdir()
    pdf1 = wps_dir / "sample_spec_2026.pdf"
    pdf1.write_bytes(b"%PDF-1.4\nsample specification")

    repo = SyncRepository(tmp_path / "engine.db")
    repo.set_meta("initialized", "true")

    # 模拟 IMA 远程知识库内存状态
    remote_items = []
    mock_client = MagicMock()

    def fake_upload(file_path: Path, *, knowledge_base_id: str, folder_id: str = "", media_type: int = 1):
        mid = f"media_{len(remote_items) + 1}"
        remote_items.append(
            {
                "media_id": mid,
                "title": file_path.name,
                "normalized_title": file_path.name,
                "parent_folder_id": folder_id or knowledge_base_id,
                "remote_rel_dir": "",
                "is_folder": False,
            }
        )
        return {"media_id": mid}

    mock_client.upload_file.side_effect = fake_upload
    mock_client.get_knowledge_list.side_effect = lambda kb_id, folder_id="", cursor="", limit=50: {
        "code": 0,
        "data": {"knowledge_list": list(remote_items), "is_end": True, "next_cursor": ""},
    }
    mock_client.list_all_knowledge_items.side_effect = lambda kb_id, recursive=True: list(remote_items)

    now = [0.0]
    stability = FileStabilityGuard(stability_seconds=30.0, required_checks=2, clock=lambda: now[0])
    cfg = SyncConfig(
        wps_root_dir=str(wps_dir),
        ima_kb_id="ima_kb_demo_001",
        ima_kb_name="NormSync_Test",
        stability_seconds=30.0,
        required_stable_checks=2,
        test_kb_only=True,
    )

    try:
        engine = SyncEngine(config=cfg, repo=repo, client=mock_client, stability_guard=stability)

        # 第 1 次扫描：文件刚出现未满 30 秒，跳过上传
        s1 = engine.run_sync_cycle(is_full_scan=True)
        assert s1.skipped_unstable == 1
        assert s1.uploaded == 0

        # 35 秒后第 2 次扫描：稳定并通过验证上传
        now[0] = 35.0
        s2 = engine.run_sync_cycle(is_full_scan=True)
        assert s2.uploaded == 1
        assert mock_client.upload_file.call_count == 1

        # 本地改名：不应触发重复上传，而是进入 MANUAL_REQUIRED
        renamed = wps_dir / "sample_spec_2026_正式版.pdf"
        pdf1.rename(renamed)
        s3 = engine.run_sync_cycle(is_full_scan=True)
        assert s3.manual_queued == 1
        assert mock_client.upload_file.call_count == 1  # 绝不重复上传！

        # 模拟用户在 IMA 客户端手动改名后，调用远程核销
        remote_items[0]["title"] = renamed.name
        remote_items[0]["normalized_title"] = renamed.name
        rec_res = engine.reconcile_with_remote()
        assert rec_res["resolved_manual"] == 1
        assert repo.get_stats().synced == 1

        # 本地删除（保留另一个文件避免触发空目录熔断）
        keep = wps_dir / "keep.pdf"
        keep.write_bytes(b"keep")
        renamed.unlink()
        s4 = engine.run_sync_cycle(is_full_scan=True)
        assert s4.delete_candidates == 1
        assert repo.get_stats().delete_candidates == 1

        # 模拟用户在 IMA 客户端确认删除后，调用远程核销归档为 DELETED
        remote_items.clear()
        rec_del = engine.reconcile_with_remote()
        assert rec_del["confirmed_deleted"] == 1
        assert repo.get_stats().delete_candidates == 0
    finally:
        repo.close()
