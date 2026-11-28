"""多知识库并行管理与单知识库绑定多个本地目录单元测试。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

from normsync.config import SyncConfig
from normsync.scanner.local_scanner import scan_directories
from normsync.ui.controller import ALL_KBS_SCOPE, AppController


def test_scan_directories_disambiguates_multiple_roots_and_preserves_rel_dir(tmp_path: Path) -> None:
    dir_a = tmp_path / "国标"
    dir_b = tmp_path / "行标"
    (dir_a / "信号").mkdir(parents=True)
    dir_b.mkdir(parents=True)

    (dir_a / "a.pdf").write_bytes(b"pdf_a")
    (dir_a / "信号" / "sig.pdf").write_bytes(b"pdf_sig")
    (dir_b / "a.pdf").write_bytes(b"pdf_b_same_name")

    records = scan_directories([dir_a, dir_b], compute_hash=True)
    assert len(records) == 3

    by_rel = {r.rel_path: r for r in records}
    assert "[国标]/a.pdf" in by_rel
    assert "[行标]/a.pdf" in by_rel
    assert "[国标]/信号/sig.pdf" in by_rel

    # 各自根目录直接下的文件 rel_dir 为 ""，确保可直接上传至目标知识库根目录
    assert by_rel["[国标]/a.pdf"].rel_dir == ""
    assert by_rel["[行标]/a.pdf"].rel_dir == ""
    assert by_rel["[国标]/信号/sig.pdf"].rel_dir == "信号"


def test_multi_kb_and_multi_local_dirs_isolation(tmp_path: Path) -> None:
    kb1_dir1 = tmp_path / "KB1_Dir1"
    kb1_dir2 = tmp_path / "KB1_Dir2"
    kb2_dir1 = tmp_path / "KB2_Dir1"
    for d in (kb1_dir1, kb1_dir2, kb2_dir1):
        d.mkdir()

    (kb1_dir1 / "doc1.pdf").write_bytes(b"%PDF-1.4\ndoc1")
    (kb1_dir2 / "doc2.pdf").write_bytes(b"%PDF-1.4\ndoc2")
    (kb2_dir1 / "simpack_guide.pdf").write_bytes(b"%PDF-1.4\nsimpack")

    remote_by_kb = {"kb_1": [], "kb_2": []}
    mock_client = MagicMock()

    def fake_upload(file_path: Path, *, knowledge_base_id: str, folder_id: str = "", media_type: int = 1):
        mid = f"m_{knowledge_base_id}_{file_path.stem}"
        remote_by_kb[knowledge_base_id].append(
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
        "data": {"knowledge_list": list(remote_by_kb[kb_id]), "is_end": True, "next_cursor": ""},
    }
    mock_client.list_all_knowledge_items.side_effect = lambda kb_id, recursive=True: list(remote_by_kb[kb_id])

    cfg_path = tmp_path / "config.json"
    SyncConfig(
        test_kb_only=False,
        stability_seconds=0.0,
        required_stable_checks=1,
    ).save_json(cfg_path)

    ctrl = AppController(
        config_path=cfg_path,
        db_path=tmp_path / "multi.db",
        client_factory=lambda: mock_client,
    )
    try:
        # 知识库 1 绑定 2 个本地目录
        plan1 = ctrl.build_initial_plan(
            ima_kb_id="kb_1",
            ima_kb_name="设计规范",
            local_dirs=[kb1_dir1, kb1_dir2],
        )
        assert len(plan1.to_upload) == 2
        ctrl.apply_initial_plan(plan1)

        # 知识库 2 绑定 1 个本地目录
        plan2 = ctrl.build_initial_plan(
            ima_kb_id="kb_2",
            ima_kb_name="SIMPACK",
            local_dirs=[kb2_dir1],
        )
        assert len(plan2.to_upload) == 1
        ctrl.apply_initial_plan(plan2)

        assert len(ctrl.list_kb_tasks()) == 2

        # 一键全量扫描全部知识库，3 个文件全部入库且按 kb_id 严格隔离
        summary = ctrl.scan_now(kb_id=ALL_KBS_SCOPE)
        assert summary.uploaded == 3
        assert len(remote_by_kb["kb_1"]) == 2
        assert len(remote_by_kb["kb_2"]) == 1

        snap_kb1 = ctrl.get_dashboard_snapshot("kb_1")
        snap_kb2 = ctrl.get_dashboard_snapshot("kb_2")
        snap_all = ctrl.get_dashboard_snapshot(ALL_KBS_SCOPE)

        assert snap_kb1.stats.synced == 2
        assert len(snap_kb1.local_dirs) == 2
        assert snap_kb2.stats.synced == 1
        assert snap_all.stats.synced == 3

        # 动态给 kb_2 追加一个本地目录并移除
        extra_dir = tmp_path / "KB2_Extra"
        extra_dir.mkdir()
        ctrl.add_dir_to_kb("kb_2", str(extra_dir))
        assert len(ctrl.config.get_task("kb_2").normalized_dirs()) == 2
        ctrl.remove_dir_from_kb("kb_2", str(extra_dir))
        assert len(ctrl.config.get_task("kb_2").normalized_dirs()) == 1

        # 移除任务不删除本地文件
        assert ctrl.remove_kb_task("kb_2") is True
        assert (kb2_dir1 / "simpack_guide.pdf").is_file()
        assert len(ctrl.list_kb_tasks()) == 1

        # DWG/ZIP 等 ima 不支持的格式自动跳过（不进待处理清单），压缩包给出解压提醒
        (kb1_dir1 / "cad_plan.dwg").write_bytes(b"dwg_data")
        (kb1_dir1 / "打包资料.zip").write_bytes(b"PK\x03\x04zip")
        ctrl.scan_now(kb_id="kb_1")
        ctrl.scan_now(kb_id="kb_1")
        assert len(ctrl.list_diff_files("kb_1")) == 0
        hint = ctrl.get_archive_hint("kb_1")
        assert "打包资料.zip" in hint

        # 支持格式若触发预检异常（如 0 字节空 PDF）可手动忽略与取消忽略
        empty_pdf = kb1_dir1 / "empty_draft.pdf"
        empty_pdf.write_bytes(b"")
        ctrl.scan_now(kb_id="kb_1")
        ctrl.scan_now(kb_id="kb_1")
        diffs_before = ctrl.list_diff_files("kb_1")
        assert len(diffs_before) == 1
        assert ctrl.ignore_files([diffs_before[0].file_uid]) == 1
        assert len(ctrl.list_diff_files("kb_1")) == 0
        # 再次扫描保持忽略不弹窗也不进待处理
        ctrl.scan_now(kb_id="kb_1")
        assert len(ctrl.list_diff_files("kb_1")) == 0
        # 取消忽略可恢复
        assert ctrl.unignore_files([diffs_before[0].file_uid]) == 1
    finally:
        ctrl.shutdown()


def test_legacy_kb_initialized_flag_preserved_and_healed_for_delete_detection(tmp_path: Path) -> None:
    """回归测试：旧版单库初始化后新增第二知识库时，旧库不得丢失初始化标记而导致本地删除检测失效。"""
    from normsync.db.models import FileRecord, SyncStatus
    from normsync.db.repository import SyncRepository

    db_path = tmp_path / "legacy_multi.db"
    d1 = tmp_path / "kb1_dir"
    d2 = tmp_path / "kb2_dir"
    d1.mkdir()
    d2.mkdir()
    keep_f = d1 / "keep.pdf"
    keep_f.write_bytes(b"keep-data")
    del_f = d1 / "deleted_later.pdf"
    del_f.write_bytes(b"del-data")

    # 模拟旧版单库状态：仅写了 initialized=true 与 ima_kb_id=kb_1（未写 initialized:kb_1），
    # 随后初始化 kb_2 覆盖了 legacy ima_kb_id=kb_2
    repo1 = SyncRepository(db_path)
    repo1.set_meta("initialized", "true")
    repo1.set_meta("ima_kb_id", "kb_2")
    repo1.set_meta("initialized:kb_2", "true")
    repo1.set_meta("last_sync_at:kb_1", "2026-11-27T10:00:00Z")
    repo1.upsert_file(
        FileRecord(
            file_uid="u_keep",
            ima_kb_id="kb_1",
            rel_path="keep.pdf",
            rel_dir="",
            file_name="keep.pdf",
            local_abs_path=str(keep_f),
            file_size=len(b"keep-data"),
            mtime_ns=keep_f.stat().st_mtime_ns,
            ntfs_file_index=keep_f.stat().st_ino,
            sha256="sha_keep",
            ima_media_id="m_keep",
            sync_status=SyncStatus.SYNCED,
        )
    )
    repo1.upsert_file(
        FileRecord(
            file_uid="u_del",
            ima_kb_id="kb_1",
            rel_path="deleted_later.pdf",
            rel_dir="",
            file_name="deleted_later.pdf",
            local_abs_path=str(del_f),
            file_size=len(b"del-data"),
            mtime_ns=del_f.stat().st_mtime_ns,
            ntfs_file_index=del_f.stat().st_ino,
            sha256="sha_del",
            ima_media_id="m_del",
            sync_status=SyncStatus.SYNCED,
        )
    )
    repo1.close()

    # 重新打开数据库：_migrate_schema 应自动回填 initialized:kb_1 = true
    del_f.unlink()
    ctrl = AppController(
        config_path=tmp_path / "cfg.json",
        db_path=db_path,
        client_factory=lambda: MagicMock(),
    )
    try:
        ctrl.upsert_kb_task(ima_kb_id="kb_1", ima_kb_name="NormSync_Test", local_dirs=[str(d1)], enabled=True)
        assert ctrl.repo.is_kb_initialized("kb_1") is True

        summary = ctrl.scan_now(kb_id="kb_1")
        assert summary.delete_candidates == 1
        rec = ctrl.repo.get_file("u_del")
        assert rec is not None and rec.sync_status == SyncStatus.DELETE_CANDIDATE
    finally:
        ctrl.shutdown()
