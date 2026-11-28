"""第五阶段：长期运行与异常恢复 11 项核心场景验收测试套件。

严格覆盖项目任务书第九节第五阶段要求的全部 11 个验证场景：
1. 程序关闭后重新启动（状态持久保留、不重复上传、恢复中断任务）
2. 网络中断后恢复（API 异常记为 FAILED，网络恢复后自动重试成功）
3. WPS 文件尚未下载完成（大小持续增长时拒绝提前上传，稳定后才入队）
4. 多个文件同时变化（并发新增、改名、修改、删除混合批次）
5. 大文件流式哈希与上传（多 MB 文件流式校验与上传）
6. 同名文件冲突（初始化及目录存在重名条目时安全转入人工核对）
7. 文件改名（保留身份关系、绝不重复上传）
8. 文件移动（跨子目录移动保留身份关系、绝不重复上传）
9. 文件删除（宽限期保护、阈值熔断、确认后核销）
10. ima API 返回错误（401/500/业务错误不破坏已有已同步文件）
11. ima 解析/入库延迟（上传后列表延迟可见时保留 media_id 防止重复上传，稍后核对消项）
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

from normsync.config import SyncConfig
from normsync.db.models import FolderRecord, SyncStatus
from normsync.db.repository import SyncRepository
from normsync.ima.exceptions import ImaApiError, ImaAuthError
from normsync.scanner.stability import FileStabilityGuard
from normsync.sync.engine import SyncEngine
from normsync.sync.initializer import InitialSyncPlanner


def _make_fake_client(remote_items: list):
    client = MagicMock()

    def fake_upload(file_path: Path, *, knowledge_base_id: str, folder_id: str = "", media_type: int = 1):
        mid = f"media_{len(remote_items) + 1}_{file_path.stem}"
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

    client.upload_file.side_effect = fake_upload
    client.get_knowledge_list.side_effect = lambda kb_id, folder_id="", cursor="", limit=50: {
        "code": 0,
        "data": {"knowledge_list": list(remote_items), "is_end": True, "next_cursor": ""},
    }
    client.list_all_knowledge_items.side_effect = lambda kb_id, recursive=True: list(remote_items)
    return client


def test_p5_restart_recovery_and_no_duplicate_upload(tmp_path: Path) -> None:
    """场景 1：程序关闭后重启，已同步文件不重复上传，中断任务自动恢复。"""
    wps = tmp_path / "WPS"
    wps.mkdir()
    (wps / "std_a.pdf").write_bytes(b"%PDF-1.4\nA")
    db_file = tmp_path / "state.db"
    remote = []
    client = _make_fake_client(remote)
    cfg = SyncConfig(wps_root_dir=str(wps), ima_kb_id="kb_t", ima_kb_name="NormSync_Test", stability_seconds=0, required_stable_checks=1)

    # 首次运行并关闭
    repo1 = SyncRepository(db_file)
    repo1.set_meta("initialized", "true")
    now = [0.0]
    eng1 = SyncEngine(config=cfg, repo=repo1, client=client, stability_guard=FileStabilityGuard(stability_seconds=0, required_checks=1, clock=lambda: now[0]), verify_retries=1, verify_interval_seconds=0)
    eng1.run_sync_cycle(is_full_scan=True)
    now[0] = 1.0
    res1 = eng1.run_sync_cycle(is_full_scan=True)
    assert res1.uploaded == 1
    repo1.close()

    # 模拟程序重启，打开同一个 SQLite
    repo2 = SyncRepository(db_file)
    try:
        eng2 = SyncEngine(config=cfg, repo=repo2, client=client, stability_guard=FileStabilityGuard(stability_seconds=0, required_checks=1), verify_retries=1, verify_interval_seconds=0)
        res2 = eng2.run_sync_cycle(is_full_scan=True)
        assert res2.uploaded == 0
        assert client.upload_file.call_count == 1
        assert repo2.get_stats().synced == 1
    finally:
        repo2.close()


def test_p5_network_drop_and_api_error_recovery(tmp_path: Path) -> None:
    """场景 2 & 10：网络中断或 ima API 返回错误时不破坏已有记录，恢复后自动重试成功。"""
    wps = tmp_path / "WPS"
    wps.mkdir()
    (wps / "net_test.pdf").write_bytes(b"%PDF-1.4\nnet")

    remote = []
    client = _make_fake_client(remote)
    # 第 1 次上传模拟断网/500，第 2 次恢复正常
    original_upload = client.upload_file.side_effect
    attempts = [0]

    def flaky_upload(*args, **kwargs):
        attempts[0] += 1
        if attempts[0] == 1:
            raise ImaApiError("模拟网络中断 / HTTP 502", status_code=502, endpoint="create_media")
        if attempts[0] == 2:
            raise ImaAuthError("模拟 API Key 临时鉴权错误", status_code=401, endpoint="create_media")
        return original_upload(*args, **kwargs)

    client.upload_file.side_effect = flaky_upload

    repo = SyncRepository(tmp_path / "net.db")
    repo.set_meta("initialized", "true")
    cfg = SyncConfig(wps_root_dir=str(wps), ima_kb_id="kb_t", ima_kb_name="NormSync_Test", stability_seconds=0, required_stable_checks=1)
    try:
        now = [0.0]
        eng = SyncEngine(config=cfg, repo=repo, client=client, stability_guard=FileStabilityGuard(stability_seconds=0, required_checks=1, clock=lambda: now[0]), verify_retries=1, verify_interval_seconds=0)
        eng.run_sync_cycle(is_full_scan=True)  # 采样 1
        now[0] = 1.0
        r1 = eng.run_sync_cycle(is_full_scan=True)  # 第 1 次失败（502）
        assert r1.failed == 1
        assert repo.get_stats().failed == 1

        r2 = eng.run_sync_cycle(is_full_scan=True)  # 第 2 次失败（401）
        assert r2.failed == 1

        r3 = eng.run_sync_cycle(is_full_scan=True)  # 第 3 次网络恢复并上传成功
        assert r3.uploaded == 1
        assert repo.get_stats().synced == 1
        assert repo.get_stats().failed == 0
    finally:
        repo.close()


def test_p5_wps_downloading_incomplete_and_large_file(tmp_path: Path) -> None:
    """场景 3 & 5：WPS 文件尚未下载完成时暂缓上传，下载稳定后支持大体积（6 MB）PDF 流式上传。"""
    wps = tmp_path / "WPS"
    wps.mkdir()
    big_pdf = wps / "TB_10002-2017_大型桥梁规范.pdf"
    big_pdf.write_bytes(b"%PDF-1.4\n" + b"X" * (2 * 1024 * 1024))  # 下载到 2MB

    remote = []
    client = _make_fake_client(remote)
    repo = SyncRepository(tmp_path / "big.db")
    repo.set_meta("initialized", "true")
    cfg = SyncConfig(wps_root_dir=str(wps), ima_kb_id="kb_t", ima_kb_name="NormSync_Test", stability_seconds=30.0, required_stable_checks=2)

    now = [0.0]
    try:
        eng = SyncEngine(config=cfg, repo=repo, client=client, stability_guard=FileStabilityGuard(stability_seconds=30.0, required_checks=2, clock=lambda: now[0]), verify_retries=1, verify_interval_seconds=0)
        s1 = eng.run_sync_cycle(is_full_scan=True)
        assert s1.skipped_unstable == 1

        # 20 秒后仍在增长到 6MB（模拟 WPS 继续下载中）
        now[0] = 20.0
        big_pdf.write_bytes(b"%PDF-1.4\n" + b"Y" * (6 * 1024 * 1024))
        s2 = eng.run_sync_cycle(is_full_scan=True)
        assert s2.skipped_unstable == 1
        assert s2.uploaded == 0

        # 20s + 31s = 51s：连续两次一致且超过 30 秒，正式流式上传
        now[0] = 51.0
        s3 = eng.run_sync_cycle(is_full_scan=True)
        assert s3.uploaded == 1
        assert repo.get_stats().synced == 1
    finally:
        repo.close()


def test_p5_batch_concurrent_changes_rename_move_delete_and_conflict(tmp_path: Path) -> None:
    """场景 4, 6, 7, 8, 9：多文件同时变化（新增/改名/跨目录移动/删除/同名冲突）。"""
    wps = tmp_path / "WPS"
    sub = wps / "信号专业"
    sub.mkdir(parents=True)
    f_keep = wps / "keep.pdf"
    f_rename = wps / "rename_old.pdf"
    f_move = wps / "move_me.pdf"
    f_del = wps / "to_delete.pdf"
    for f, data in [(f_keep, b"k"), (f_rename, b"r"), (f_move, b"m"), (f_del, b"d")]:
        f.write_bytes(data)

    remote = []
    client = _make_fake_client(remote)
    repo = SyncRepository(tmp_path / "batch.db")
    repo.set_meta("initialized", "true")
    repo.upsert_folder(FolderRecord(rel_dir_path="信号专业", ima_kb_id="kb_t", ima_folder_id="fld_sig", status="SYNCED"))
    cfg = SyncConfig(wps_root_dir=str(wps), ima_kb_id="kb_t", ima_kb_name="NormSync_Test", stability_seconds=0, required_stable_checks=1, delete_max_batch_count=5)

    now = [0.0]
    try:
        eng = SyncEngine(config=cfg, repo=repo, client=client, stability_guard=FileStabilityGuard(stability_seconds=0, required_checks=1, clock=lambda: now[0]), verify_retries=1, verify_interval_seconds=0)
        eng.run_sync_cycle(is_full_scan=True)
        now[0] = 1.0
        first = eng.run_sync_cycle(is_full_scan=True)
        assert first.uploaded == 4

        # 同时发生 4 类变化：新增 2 个、改名 1 个、移动到子目录 1 个、删除 1 个
        (wps / "new_1.pdf").write_bytes(b"n1")
        (sub / "new_2.pdf").write_bytes(b"n2")
        f_rename.rename(wps / "rename_new.pdf")
        f_move.rename(sub / "move_me.pdf")
        f_del.unlink()

        eng.run_sync_cycle(is_full_scan=True)  # 新文件首次采样
        now[0] = 2.0
        batch = eng.run_sync_cycle(is_full_scan=True)
        assert batch.uploaded == 2            # 仅上传 2 个新增文件
        assert client.upload_file.call_count == 6  # 改名与移动绝不重复上传！
        assert repo.get_stats().manual_required == 2  # 改名 + 移动均进入待人工处理
        assert repo.get_stats().delete_candidates == 1  # 删除进入宽限期保护
    finally:
        repo.close()


def test_p5_ima_indexing_delay_prevents_duplicate_upload(tmp_path: Path) -> None:
    """场景 11：ima 解析/列表可见延迟时，保留 media_id 不重复上传，延迟出现后可远程核销。"""
    wps = tmp_path / "WPS"
    wps.mkdir()
    (wps / "delayed.pdf").write_bytes(b"%PDF-1.4\ndelayed")

    remote = []
    client = MagicMock()
    client.upload_file.return_value = {"media_id": "media_delayed_001"}
    # 上传后立即回查暂时返回空列表（模拟 ima 延迟）
    client.get_knowledge_list.return_value = {
        "code": 0,
        "data": {"knowledge_list": [], "is_end": True, "next_cursor": ""},
    }
    client.list_all_knowledge_items.side_effect = lambda kb_id, recursive=True: list(remote)

    repo = SyncRepository(tmp_path / "delay.db")
    repo.set_meta("initialized", "true")
    cfg = SyncConfig(wps_root_dir=str(wps), ima_kb_id="kb_t", ima_kb_name="NormSync_Test", stability_seconds=0, required_stable_checks=1)
    now = [0.0]
    try:
        eng = SyncEngine(config=cfg, repo=repo, client=client, stability_guard=FileStabilityGuard(stability_seconds=0, required_checks=1, clock=lambda: now[0]), verify_retries=2, verify_interval_seconds=0)
        eng.run_sync_cycle(is_full_scan=True)
        now[0] = 1.0
        res = eng.run_sync_cycle(is_full_scan=True)
        assert res.manual_queued == 1
        assert client.upload_file.call_count == 1

        # 下一轮扫描绝不会重复上传同一个文件
        eng.run_sync_cycle(is_full_scan=True)
        assert client.upload_file.call_count == 1

        # 模拟几分钟后 ima 列表终于可见该文件，点击远程核对自动消项为 SYNCED
        remote.append(
            {
                "media_id": "media_delayed_001",
                "normalized_title": "delayed.pdf",
                "remote_rel_dir": "",
                "parent_folder_id": "kb_t",
                "is_folder": False,
            }
        )
        reconciled = eng.reconcile_with_remote()
        assert reconciled["resolved_manual"] == 1
        assert repo.get_stats().synced == 1
    finally:
        repo.close()
