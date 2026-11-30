"""桌面端 UI 自动化操作器与同步引擎全自动同步（建目录/改名/移动/更新/删除）单元测试。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from normsync.config import SyncConfig
from normsync.db.models import FileRecord, SyncStatus
from normsync.db.repository import SyncRepository
from normsync.ima.desktop_operator import (
    DesktopOperatorStatus,
    compute_rename_input_text,
    find_ima_executable,
    normalize_ui_text,
    split_rel_dir,
)
from normsync.ima.exceptions import ImaDesktopAutomationError
from normsync.scanner.stability import FileStabilityGuard
from normsync.sync.engine import SyncEngine
from normsync.ui.controller import AppController


class FakeHybridImaClient:
    """支持目录树与文件增删改状态追踪的离线假 OpenAPI 客户端。"""

    def __init__(self) -> None:
        self.folders: Dict[str, str] = {}  # rel_dir -> folder_id
        self.items: Dict[str, Dict[str, Any]] = {}  # media_id -> item dict
        self.upload_calls: List[Dict[str, Any]] = []
        self._seq = 0

    def register_folder(self, rel_dir: str) -> str:
        parts = split_rel_dir(rel_dir)
        cur = ""
        last_fid = ""
        for p in parts:
            cur = f"{cur}/{p}" if cur else p
            if cur not in self.folders:
                self.folders[cur] = f"fid_{len(self.folders) + 1}"
            last_fid = self.folders[cur]
        return last_fid

    def upload_file(
        self,
        file_path: Path,
        *,
        knowledge_base_id: str,
        folder_id: str = "",
        media_type: Optional[int] = None,
    ) -> Dict[str, Any]:
        self._seq += 1
        mid = f"media_{self._seq}"
        self.upload_calls.append(
            {
                "file_name": file_path.name,
                "kb_id": knowledge_base_id,
                "folder_id": folder_id,
            }
        )
        rel_dir = next((k for k, v in self.folders.items() if v == folder_id), "")
        self.items[mid] = {
            "media_id": mid,
            "title": file_path.name,
            "normalized_title": file_path.name,
            "parent_folder_id": folder_id,
            "remote_rel_dir": rel_dir,
            "is_folder": False,
        }
        return {"media_id": mid, "cos_key": f"cos/{file_path.name}"}

    def get_knowledge_list(
        self,
        knowledge_base_id: str,
        *,
        folder_id: str = "",
        cursor: str = "",
        limit: int = 50,
    ) -> Dict[str, Any]:
        matched = [
            it for it in self.items.values()
            if (it.get("parent_folder_id") or "") == (folder_id or "")
        ]
        return {"data": {"knowledge_list": matched, "is_end": True, "next_cursor": ""}}

    def list_all_knowledge_items(
        self,
        knowledge_base_id: str,
        *,
        recursive: bool = True,
        page_limit: int = 50,
    ) -> List[Dict[str, Any]]:
        res: List[Dict[str, Any]] = []
        for full_path, fid in self.folders.items():
            parts = full_path.split("/")
            rel_dir = "/".join(parts[:-1])
            title = parts[-1]
            res.append(
                {
                    "folder_id": fid,
                    "title": title,
                    "normalized_title": title,
                    "remote_rel_dir": rel_dir,
                    "is_folder": True,
                }
            )
        res.extend(self.items.values())
        return res


class FakeDesktopOperator:
    """与 FakeHybridImaClient 联动的离线假桌面端操作器。"""

    def __init__(self, client: FakeHybridImaClient, *, fail_on: Optional[set[str]] = None) -> None:
        self.client = client
        self.fail_on = fail_on or set()
        self.calls: List[tuple] = []

    def check_available(self) -> DesktopOperatorStatus:
        return DesktopOperatorStatus(available=True, installed=True, running=True, message="Mock Ready")

    def ensure_folder_path(
        self,
        kb_name: str,
        rel_dir: str,
        *,
        existing_folder_ids: Optional[Dict[str, str]] = None,
    ) -> Dict[str, str]:
        self.calls.append(("ensure_folder_path", kb_name, rel_dir))
        if "create_folder" in self.fail_on:
            raise ImaDesktopAutomationError("模拟建目录失败")
        fid = self.client.register_folder(rel_dir)
        return {rel_dir: fid}

    def rename_item(
        self,
        kb_name: str,
        rel_dir: str,
        *,
        media_id: str = "",
        old_name: str,
        new_name: str,
        folder_ids: Optional[Dict[str, str]] = None,
    ) -> bool:
        self.calls.append(("rename_item", kb_name, rel_dir, media_id, old_name, new_name))
        if "rename" in self.fail_on:
            raise ImaDesktopAutomationError("模拟重命名失败")
        if media_id in self.client.items:
            self.client.items[media_id]["title"] = new_name
            self.client.items[media_id]["normalized_title"] = new_name
        return True

    def move_item(
        self,
        kb_name: str,
        src_rel_dir: str,
        dst_rel_dir: str,
        *,
        media_id: str = "",
        item_name: str,
        folder_ids: Optional[Dict[str, str]] = None,
    ) -> bool:
        self.calls.append(("move_item", kb_name, src_rel_dir, dst_rel_dir, media_id, item_name))
        if "move" in self.fail_on:
            raise ImaDesktopAutomationError("模拟移动失败")
        dst_fid = self.client.register_folder(dst_rel_dir) if dst_rel_dir else ""
        if media_id in self.client.items:
            self.client.items[media_id]["parent_folder_id"] = dst_fid
            self.client.items[media_id]["remote_rel_dir"] = dst_rel_dir
        return True

    def delete_item(
        self,
        kb_name: str,
        rel_dir: str,
        *,
        media_id: str = "",
        item_name: str,
        folder_ids: Optional[Dict[str, str]] = None,
    ) -> bool:
        self.calls.append(("delete_item", kb_name, rel_dir, media_id, item_name))
        if "delete" in self.fail_on:
            raise ImaDesktopAutomationError("模拟删除失败")
        self.client.items.pop(media_id, None)
        return True

    def rename_folder(
        self,
        kb_name: str,
        parent_rel_dir: str,
        *,
        old_name: str,
        new_name: str,
        folder_id: str = "",
    ) -> bool:
        self.calls.append(("rename_folder", kb_name, parent_rel_dir, old_name, new_name, folder_id))
        if "rename_folder" in self.fail_on:
            raise ImaDesktopAutomationError("模拟目录重命名失败")
        old_prefix = f"{parent_rel_dir}/{old_name}".strip("/")
        new_prefix = f"{parent_rel_dir}/{new_name}".strip("/")
        updated_folders: Dict[str, str] = {}
        for path, fid in self.client.folders.items():
            if path == old_prefix:
                updated_folders[new_prefix] = fid
            elif path.startswith(old_prefix + "/"):
                updated_folders[new_prefix + path[len(old_prefix):]] = fid
            else:
                updated_folders[path] = fid
        self.client.folders = updated_folders
        for it in self.client.items.values():
            rdir = str(it.get("remote_rel_dir") or "")
            if rdir == old_prefix:
                it["remote_rel_dir"] = new_prefix
            elif rdir.startswith(old_prefix + "/"):
                it["remote_rel_dir"] = new_prefix + rdir[len(old_prefix):]
        return True

    def delete_folder(
        self,
        kb_name: str,
        parent_rel_dir: str,
        *,
        folder_name: str,
        folder_id: str = "",
    ) -> bool:
        self.calls.append(("delete_folder", kb_name, parent_rel_dir, folder_name, folder_id))
        if "delete_folder" in self.fail_on:
            raise ImaDesktopAutomationError("模拟删除空目录失败")
        full = f"{parent_rel_dir}/{folder_name}".strip("/")
        self.client.folders.pop(full, None)
        return True


def _make_engine(tmp_path: Path, *, auto_delete: bool = False, fail_on: Optional[set[str]] = None):
    local_dir = tmp_path / "local"
    local_dir.mkdir(parents=True, exist_ok=True)
    repo = SyncRepository(tmp_path / "state.db")
    repo.set_kb_initialized("kb_1", True)
    cfg = SyncConfig(
        wps_root_dir=str(local_dir),
        ima_kb_id="kb_1",
        ima_kb_name="NormSync_Test",
        stability_seconds=0.0,
        required_stable_checks=1,
        delete_grace_hours=0.0,
        desktop_automation_enabled=True,
        auto_create_folders=True,
        auto_rename_move=True,
        auto_update_content=True,
        auto_delete_remote=auto_delete,
    )
    client = FakeHybridImaClient()
    desk = FakeDesktopOperator(client, fail_on=fail_on)
    def is_stable_always(_p: Path) -> bool:
        return True

    guard = FileStabilityGuard(stability_seconds=0.0, required_checks=1)
    guard.is_stable = is_stable_always  # type: ignore[method-assign]
    engine = SyncEngine(
        config=cfg,
        repo=repo,
        client=client,  # type: ignore[arg-type]
        desktop_operator=desk,
        stability_guard=guard,
        verify_retries=1,
        verify_interval_seconds=0.0,
    )
    return local_dir, repo, client, desk, engine


def test_desktop_operator_pure_helpers(tmp_path: Path) -> None:
    assert normalize_ui_text("  GB\xa03608-2025\xa0高处作业.pdf ") == "GB 3608-2025 高处作业.pdf"
    assert split_rel_dir("规范\\机电/2026/") == ["规范", "机电", "2026"]
    assert split_rel_dir("") == []
    assert compute_rename_input_text("old_name.pdf", "old_name.pdf", "new_name.pdf") == "new_name.pdf"
    assert compute_rename_input_text("old_name", "old_name.pdf", "new_name.pdf") == "new_name"
    fake_exe = tmp_path / "ima.copilot.exe"
    fake_exe.write_bytes(b"MZ")
    assert find_ima_executable(str(fake_exe)) == fake_exe


def test_openapi_client_parses_real_media_type_99_folders() -> None:
    """回归测试：核实 ImaOpenApiClient.list_all_knowledge_items 正确递归解析 media_type=99 的真实文件夹格式。"""
    from normsync.credentials import ImaCredentials
    from normsync.ima.client import ImaOpenApiClient

    client = ImaOpenApiClient(ImaCredentials(client_id="cid", api_key="key"))
    pages = {
        "": {
            "data": {
                "knowledge_list": [
                    {"media_id": "folder_1001", "title": "机电规范", "parent_folder_id": "kb_1", "media_type": 99},
                    {"media_id": "pdf_1", "title": "root.pdf", "parent_folder_id": "kb_1", "media_type": 1},
                ],
                "is_end": True,
            }
        },
        "folder_1001": {
            "data": {
                "knowledge_list": [
                    {"media_id": "pdf_2", "title": "sub.pdf", "parent_folder_id": "folder_1001", "media_type": 1},
                ],
                "is_end": True,
            }
        },
    }
    client.get_knowledge_list = lambda kb_id, *, folder_id="", cursor="", limit=50: pages[folder_id]  # type: ignore[method-assign]
    all_items = client.list_all_knowledge_items("kb_1", recursive=True)
    folders = [it for it in all_items if it["is_folder"]]
    files = [it for it in all_items if not it["is_folder"]]
    assert len(folders) == 1
    assert folders[0]["folder_id"] == "folder_1001"
    assert folders[0]["normalized_title"] == "机电规范"
    assert {(f["normalized_title"], f["remote_rel_dir"]) for f in files} == {
        ("root.pdf", ""),
        ("sub.pdf", "机电规范"),
    }


def test_auto_create_nested_folders_and_upload_same_cycle(tmp_path: Path) -> None:
    local_dir, repo, client, desk, engine = _make_engine(tmp_path)
    nested = local_dir / "规范" / "机电" / "2026"
    nested.mkdir(parents=True)
    pdf = nested / "GB_TEST.pdf"
    pdf.write_bytes(b"%PDF-1.4 nested")

    s1 = engine.run_sync_cycle(is_full_scan=True)
    assert s1.folders_created == 1
    assert s1.uploaded == 1
    assert ("ensure_folder_path", "NormSync_Test", "规范/机电/2026") in desk.calls
    assert client.upload_calls[-1]["folder_id"] == client.folders["规范/机电/2026"]

    recs = repo.list_active_files(kb_id="kb_1")
    assert len(recs) == 1
    assert recs[0].sync_status == SyncStatus.SYNCED
    assert recs[0].ima_folder_id == client.folders["规范/机电/2026"]
    repo.close()


def test_auto_rename_move_and_move_rename(tmp_path: Path) -> None:
    local_dir, repo, client, desk, engine = _make_engine(tmp_path)
    f1 = local_dir / "v1.pdf"
    f1.write_bytes(b"%PDF-1.4 rename move payload")
    assert engine.run_sync_cycle(is_full_scan=True).uploaded == 1
    orig_mid = repo.list_active_files(kb_id="kb_1")[0].ima_media_id

    # 1. 重命名
    f2 = local_dir / "v2.pdf"
    f1.rename(f2)
    s_ren = engine.run_sync_cycle(is_full_scan=True)
    assert s_ren.auto_renamed == 1
    assert s_ren.uploaded == 0
    rec = repo.list_active_files(kb_id="kb_1")[0]
    assert rec.sync_status == SyncStatus.SYNCED
    assert rec.ima_remote_name == "v2.pdf"
    assert rec.ima_media_id == orig_mid

    # 2. 跨多级目录移动 + 改名（自动先建目标目录再移动再改名）
    dst_dir = local_dir / "归档" / "新版"
    dst_dir.mkdir(parents=True)
    f3 = dst_dir / "v3.pdf"
    f2.rename(f3)
    s_mv = engine.run_sync_cycle(is_full_scan=True)
    assert s_mv.folders_created == 1
    assert s_mv.auto_moved == 1
    assert s_mv.auto_renamed == 1
    assert s_mv.uploaded == 0
    rec = repo.list_active_files(kb_id="kb_1")[0]
    assert rec.sync_status == SyncStatus.SYNCED
    assert rec.ima_remote_name == "v3.pdf"
    assert rec.ima_folder_id == client.folders["归档/新版"]
    repo.close()


def test_auto_content_update_uploads_new_then_deletes_old(tmp_path: Path) -> None:
    local_dir, repo, client, desk, engine = _make_engine(tmp_path)
    f = local_dir / "spec.pdf"
    f.write_bytes(b"%PDF-1.4 version one")
    assert engine.run_sync_cycle(is_full_scan=True).uploaded == 1
    old_mid = repo.list_active_files(kb_id="kb_1")[0].ima_media_id

    # 修改文件内容
    f.write_bytes(b"%PDF-1.4 version two updated content")
    s_upd = engine.run_sync_cycle(is_full_scan=True)
    assert s_upd.auto_updated == 1
    assert s_upd.uploaded == 1
    rec = repo.list_active_files(kb_id="kb_1")[0]
    assert rec.sync_status == SyncStatus.SYNCED
    assert rec.ima_media_id != old_mid
    assert old_mid not in client.items
    assert rec.ima_media_id in client.items
    assert any(c[0] == "delete_item" and c[3] == old_mid for c in desk.calls)
    repo.close()


def test_content_update_delete_failure_preserves_new_version_safely(tmp_path: Path) -> None:
    local_dir, repo, client, desk, engine = _make_engine(tmp_path, fail_on={"delete"})
    f = local_dir / "spec.pdf"
    f.write_bytes(b"%PDF-1.4 v1")
    assert engine.run_sync_cycle(is_full_scan=True).uploaded == 1
    old_mid = repo.list_active_files(kb_id="kb_1")[0].ima_media_id

    f.write_bytes(b"%PDF-1.4 v2")
    s_upd = engine.run_sync_cycle(is_full_scan=True)
    assert s_upd.manual_queued == 1
    rec = repo.list_active_files(kb_id="kb_1")[0]
    assert rec.sync_status == SyncStatus.MANUAL_REQUIRED
    assert rec.ima_media_id != old_mid  # 新版已记录，防重传
    assert "自动移除旧版失败" in rec.pending_action
    repo.close()


def test_one_click_delete_and_auto_delete_after_grace(tmp_path: Path) -> None:
    local_dir, repo, client, desk, engine = _make_engine(tmp_path, auto_delete=False)
    f1 = local_dir / "keep.pdf"
    f2 = local_dir / "remove.pdf"
    f1.write_bytes(b"%PDF-1.4 keep")
    f2.write_bytes(b"%PDF-1.4 remove")
    assert engine.run_sync_cycle(is_full_scan=True).uploaded == 2

    # 本地删除 f2 -> 默认仅进入 DELETE_CANDIDATE，不会自动删
    f2.unlink()
    # 需要总文件数满足 5% 批量熔断阈值：关闭比例拦截以便单测聚焦执行链路
    engine._config.delete_max_batch_ratio = 1.0
    s_del = engine.run_sync_cycle(is_full_scan=True)
    assert s_del.delete_candidates == 1
    assert s_del.auto_deleted == 0

    cand = repo.list_files_by_status(SyncStatus.DELETE_CANDIDATE, kb_id="kb_1")[0]
    # 一键确认执行云端删除
    assert engine.execute_delete_candidate(cand.file_uid) is True
    assert cand.ima_media_id not in client.items
    assert repo.get_file(cand.file_uid).sync_status == SyncStatus.DELETED
    repo.close()


def test_controller_config_persistence_and_execute_delete(tmp_path: Path) -> None:
    local_dir = tmp_path / "docs"
    local_dir.mkdir()
    client = FakeHybridImaClient()
    desk = FakeDesktopOperator(client)
    ctrl = AppController(
        config_path=tmp_path / "config.json",
        db_path=tmp_path / "sync.db",
        client_factory=lambda: client,  # type: ignore[arg-type,return-value]
        desktop_operator_factory=lambda: desk,
    )
    ctrl.upsert_kb_task(ima_kb_id="kb_1", ima_kb_name="NormSync_Test", local_dirs=[str(local_dir)])
    ctrl.repo.set_kb_initialized("kb_1", True)

    cfg = ctrl.config
    cfg.desktop_automation_enabled = True
    cfg.auto_create_folders = True
    cfg.auto_rename_move = True
    cfg.auto_update_content = True
    cfg.auto_delete_remote = False
    ctrl.save_config(cfg)

    reloaded = SyncConfig.load_json(tmp_path / "config.json")
    assert reloaded.desktop_automation_enabled is True
    assert reloaded.auto_create_folders is True
    assert reloaded.auto_delete_remote is False

    # 写入待删记录并通过 controller 一键删除
    client.items["m_99"] = {
        "media_id": "m_99",
        "title": "old.pdf",
        "normalized_title": "old.pdf",
        "parent_folder_id": "",
        "remote_rel_dir": "",
        "is_folder": False,
    }
    ctrl.repo.upsert_file(
        FileRecord(
            file_uid="u_del_1",
            local_abs_path=str(local_dir / "old.pdf"),
            rel_path="old.pdf",
            rel_dir="",
            file_name="old.pdf",
            file_size=12,
            mtime_ns=1,
            ntfs_file_index=1,
            sha256="abc",
            ima_kb_id="kb_1",
            ima_media_id="m_99",
            ima_remote_name="old.pdf",
            sync_status=SyncStatus.DELETE_CANDIDATE,
        )
    )
    res = ctrl.execute_delete_candidates(["u_del_1"])
    assert res == {"deleted": 1, "errors": []}
    assert "m_99" not in client.items
    ctrl.shutdown()


def test_whole_folder_rename_uses_single_folder_rename(tmp_path: Path) -> None:
    local_dir, repo, client, desk, engine = _make_engine(tmp_path)
    old_dir = local_dir / "旧规范"
    sub_dir = old_dir / "子册"
    sub_dir.mkdir(parents=True)
    (old_dir / "a.pdf").write_bytes(b"%PDF-1.4 file A")
    (old_dir / "b.pdf").write_bytes(b"%PDF-1.4 file B")
    (sub_dir / "c.pdf").write_bytes(b"%PDF-1.4 file C")

    s1 = engine.run_sync_cycle(is_full_scan=True)
    assert s1.uploaded == 3
    desk.calls.clear()

    # 整目录重命名：旧规范 -> 新规范
    old_dir.rename(local_dir / "新规范")
    s2 = engine.run_sync_cycle(is_full_scan=True)
    assert s2.folders_renamed == 1
    assert s2.auto_moved == 0
    assert s2.uploaded == 0
    assert sum(1 for c in desk.calls if c[0] == "rename_folder") == 1
    assert sum(1 for c in desk.calls if c[0] == "move_item") == 0

    recs = repo.list_active_files(kb_id="kb_1")
    assert all(r.sync_status == SyncStatus.SYNCED for r in recs)
    assert sorted(r.rel_path for r in recs) == ["新规范/a.pdf", "新规范/b.pdf", "新规范/子册/c.pdf"]
    folder_paths = {f.rel_dir_path for f in repo.list_folders(kb_id="kb_1")}
    assert "新规范" in folder_paths and "新规范/子册" in folder_paths
    assert "旧规范" not in folder_paths
    repo.close()


def test_empty_folder_mirror_and_safe_orphan_cleanup(tmp_path: Path) -> None:
    local_dir, repo, client, desk, engine = _make_engine(tmp_path)
    empty_nested = local_dir / "空目录" / "下级"
    empty_nested.mkdir(parents=True)
    keep_dir = local_dir / "有云端残留"
    keep_dir.mkdir()

    # 1. 空目录自动同步创建
    s1 = engine.run_sync_cycle(is_full_scan=True)
    assert s1.folders_created >= 2
    assert "空目录/下级" in client.folders
    assert "有云端残留" in client.folders

    # 在 `有云端残留` 放入一个仅云端文件，模拟不可误删保护
    keep_fid = client.folders["有云端残留"]
    client.items["m_remote_only"] = {
        "media_id": "m_remote_only",
        "title": "cloud_only.pdf",
        "normalized_title": "cloud_only.pdf",
        "parent_folder_id": keep_fid,
        "remote_rel_dir": "有云端残留",
        "is_folder": False,
    }

    # 2. 本地删除这两个目录
    empty_nested.rmdir()
    (local_dir / "空目录").rmdir()
    keep_dir.rmdir()
    s2 = engine.run_sync_cycle(is_full_scan=True)
    assert s2.folders_deleted == 2  # 仅清理了真正空壳的 `空目录/下级` 与 `空目录`
    assert "空目录" not in client.folders
    assert "空目录/下级" not in client.folders
    assert "有云端残留" in client.folders  # 非空云端目录被保护，绝不删除
    repo.close()


def test_three_mode_delete_policies_and_conflict_overwrite(tmp_path: Path) -> None:
    # 1. keep_remote 策略：本地删除后不进待删、不删云端
    local_dir, repo, client, desk, engine = _make_engine(tmp_path)
    engine._config.delete_policy = "keep_remote"
    engine._config.auto_delete_remote = False
    f1 = local_dir / "doc1.pdf"
    f1.write_bytes(b"%PDF-1.4 keep me")
    assert engine.run_sync_cycle(is_full_scan=True).uploaded == 1
    f1.unlink()
    s_keep = engine.run_sync_cycle(is_full_scan=True)
    assert s_keep.delete_candidates == 0
    assert s_keep.auto_deleted == 0
    assert len(client.items) == 1
    assert repo.list_files_by_status(SyncStatus.IGNORED, kb_id="kb_1")[0].file_name == "doc1.pdf"
    repo.close()

    # 2. auto 策略（0 小时宽限期）：通过熔断检查后自动删除云端
    local_dir2, repo2, client2, desk2, engine2 = _make_engine(tmp_path / "auto_case", auto_delete=True)
    engine2._config.delete_policy = "auto"
    engine2._config.delete_max_batch_ratio = 1.0
    fa = local_dir2 / "keep.pdf"
    fb = local_dir2 / "del_me.pdf"
    fa.write_bytes(b"%PDF-1.4 stay")
    fb.write_bytes(b"%PDF-1.4 bye")
    assert engine2.run_sync_cycle(is_full_scan=True).uploaded == 2
    fb.unlink()
    s_auto = engine2.run_sync_cycle(is_full_scan=True)
    assert s_auto.auto_deleted == 1
    assert len(client2.items) == 1
    repo2.close()

    # 3. 同名冲突一键「以本地覆盖云端」+ 清理仅云端文件
    ctrl_dir = tmp_path / "ctrl_case"
    ctrl_dir.mkdir()
    c_client = FakeHybridImaClient()
    c_desk = FakeDesktopOperator(c_client)
    ctrl = AppController(
        config_path=tmp_path / "ctrl_cfg.json",
        db_path=tmp_path / "ctrl.db",
        client_factory=lambda: c_client,  # type: ignore[arg-type,return-value]
        desktop_operator_factory=lambda: c_desk,
    )
    ctrl.upsert_kb_task(ima_kb_id="kb_1", ima_kb_name="NormSync_Test", local_dirs=[str(ctrl_dir)])
    ctrl.repo.set_kb_initialized("kb_1", True)

    dup_local = ctrl_dir / "dup.pdf"
    dup_local.write_bytes(b"%PDF-1.4 authoritative local")
    c_client.items["dup_old_1"] = {
        "media_id": "dup_old_1",
        "title": "dup.pdf",
        "normalized_title": "dup.pdf",
        "parent_folder_id": "",
        "remote_rel_dir": "",
        "is_folder": False,
    }
    c_client.items["dup_old_2"] = {
        "media_id": "dup_old_2",
        "title": "dup.pdf",
        "normalized_title": "dup.pdf",
        "parent_folder_id": "",
        "remote_rel_dir": "",
        "is_folder": False,
    }
    c_client.items["extra_remote"] = {
        "media_id": "extra_remote",
        "title": "extra.pdf",
        "normalized_title": "extra.pdf",
        "parent_folder_id": "",
        "remote_rel_dir": "",
        "is_folder": False,
    }
    ctrl.repo.upsert_file(
        FileRecord(
            file_uid="u_conflict",
            local_abs_path=str(dup_local),
            rel_path="dup.pdf",
            rel_dir="",
            file_name="dup.pdf",
            file_size=dup_local.stat().st_size,
            mtime_ns=1,
            ntfs_file_index=1,
            sha256="sha_dup",
            ima_kb_id="kb_1",
            sync_status=SyncStatus.MANUAL_REQUIRED,
            pending_action="首次初始化发现 IMA 中存在 2 个同名文件，请人工清理冲突后再同步",
        )
    )

    res_fix = ctrl.auto_resolve_manual_files(["u_conflict"], allow_overwrite_conflict=True)
    assert res_fix == {"resolved": 1, "errors": []}
    assert "dup_old_1" not in c_client.items
    assert "dup_old_2" not in c_client.items
    fixed_rec = ctrl.repo.get_file("u_conflict")
    assert fixed_rec is not None and fixed_rec.sync_status == SyncStatus.SYNCED
    assert fixed_rec.ima_media_id in c_client.items

    # 清理仅云端多余文件
    ctrl._last_remote_only["kb_1"] = [dict(c_client.items["extra_remote"])]
    ctrl._last_remote_counts["kb_1"] = 2
    res_ro = ctrl.delete_remote_only_items([{**c_client.items["extra_remote"], "_kb_id": "kb_1"}])
    assert res_ro == {"deleted": 1, "errors": []}
    assert "extra_remote" not in c_client.items
    assert ctrl.list_remote_only_items("kb_1") == []
    ctrl.shutdown()
