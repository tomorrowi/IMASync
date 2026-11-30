"""PySide6 (Qt 6) 原生桌面界面集成与冒烟测试。"""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import MagicMock

from PySide6.QtWidgets import QApplication

from normsync.config import KbSyncTask, SyncConfig
from normsync.db.models import FileRecord, SyncStatus
from normsync.ui.controller import (
    AppController,
    FILE_FILTER_REMOTE_ONLY,
    FILE_FILTER_SYNCED,
    FILE_FILTER_UNSUPPORTED,
)
from normsync.ui.qt.dialogs import CloseConfirmDialog, FileDetailDialog, InitWizardDialog
from normsync.ui.qt.helpers import file_status_pill_spec
from normsync.ui.qt.window import NormSyncQtWindow
from normsync.ui.theme import get_palette


def _ensure_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        os.environ.setdefault("QT_QPA_PLATFORM", "windows")
        app = QApplication([])
    return app  # type: ignore[return-value]


def _make_seeded_controller(tmp_path: Path) -> AppController:
    kb_dir = tmp_path / "KB_Docs"
    kb_dir.mkdir(parents=True, exist_ok=True)
    sample_pdf = kb_dir / "GB 3608-2025 高处作业分级.pdf"
    sample_pdf.write_bytes(b"%PDF-1.4 sample")
    (kb_dir / "图纸.dwg").write_bytes(b"DWG")

    cfg_path = tmp_path / "config.json"
    db_path = tmp_path / "state.db"
    SyncConfig(
        kb_tasks=[
            KbSyncTask(
                ima_kb_id="kb_test_1",
                ima_kb_name="NormSync_Test",
                local_dirs=[str(kb_dir)],
                enabled=True,
            )
        ],
        auto_start_sync_on_launch=False,
    ).save_json(cfg_path)

    mock_client = MagicMock()
    mock_client.list_knowledge_bases.return_value = [{"id": "kb_test_1", "name": "NormSync_Test"}]
    ctrl = AppController(
        config_path=cfg_path,
        db_path=db_path,
        client_factory=lambda: mock_client,
    )
    ctrl.repo.upsert_file(
        FileRecord(
            file_uid="uid_pdf_1",
            local_abs_path=str(sample_pdf),
            rel_path="GB 3608-2025 高处作业分级.pdf",
            rel_dir="",
            file_name="GB 3608-2025 高处作业分级.pdf",
            file_size=sample_pdf.stat().st_size,
            mtime_ns=sample_pdf.stat().st_mtime_ns,
            ntfs_file_index=1,
            sha256="a" * 64,
            ima_kb_id="kb_test_1",
            ima_media_id="pdf_media_001",
            sync_status=SyncStatus.SYNCED,
        )
    )
    ctrl.repo.add_log(
        kb_id="kb_test_1",
        action="UPLOAD_NEW",
        result="SUCCESS",
        file_uid="uid_pdf_1",
        file_name="GB 3608-2025 高处作业分级.pdf",
        detail="已上传并确认入库",
    )
    return ctrl


def test_qt_main_window_all_tabs_subtabs_and_theme_hotswap(tmp_path: Path) -> None:
    app = _ensure_qapp()
    ctrl = _make_seeded_controller(tmp_path)
    win = NormSyncQtWindow(ctrl, enable_tray=False, start_minimized=True)
    try:
        # 1. 启动阶段仅构建首屏「概览」页（懒加载生效）
        assert list(win._page_widgets.keys()) == ["概览"]
        assert win._active_tab == "概览"

        # 2. 切换全部主页面与同步筛选
        win._switch_tab("知识库")
        assert "知识库" in win._page_widgets
        win._set_kb_sort_mode("name_asc")

        win._open_kb_detail("kb_test_1")
        assert win._active_tab == "知识库详情"
        for sub in ("overview", "files", "logs"):
            win._switch_kb_detail_subtab(sub)
            app.processEvents()

        win._jump_to_files("kb_test_1", FILE_FILTER_SYNCED)
        assert win._active_tab == "同步"
        assert win._files_panel is not None
        for fk in (FILE_FILTER_UNSUPPORTED, FILE_FILTER_REMOTE_ONLY, FILE_FILTER_SYNCED):
            win._files_panel.set_filter(fk)
            app.processEvents()

        # 3. 切换设置页全部 5 个懒加载子页
        win._switch_tab("设置")
        assert win._settings_page is not None
        for sub in ("general", "sync", "credentials", "logs", "about"):
            win._settings_page.switch_subtab(sub)
            app.processEvents()

        # 4. 主题热切换（不重建窗口、不丢失页面）
        win._on_theme_changed("浅色模式")
        assert win._palette.mode == "light"
        win._on_accent_changed("emerald")
        assert win._palette.accent_key == "emerald"
        win._on_theme_changed("深色模式")
        win._on_pure_black_changed(True)
        assert win._palette.pure_black is True

        # 5. 侧栏折叠与响应式布局
        win._on_toggle_sidebar_collapsed()
        win.resize(800, 650)
        app.processEvents()
        win.resize(1100, 780)
        app.processEvents()
    finally:
        win._finalize_quit()
        win.close()
        win.deleteLater()
        app.processEvents()


def test_qt_dialogs_construct_cleanly(tmp_path: Path) -> None:
    app = _ensure_qapp()
    ctrl = _make_seeded_controller(tmp_path)
    palette = get_palette("dark", accent="blue", pure_black=False)
    rec = ctrl.repo.get_file("uid_pdf_1")
    assert rec is not None

    d_close = CloseConfirmDialog(None, palette)
    d_detail = FileDetailDialog(
        None,
        rec,
        kb_name="NormSync_Test",
        status_spec=file_status_pill_spec(palette, rec.sync_status),
        logs=ctrl.list_file_logs(rec.file_uid, limit=20),
        palette=palette,
        on_open_file=lambda _r: None,
        on_open_folder=lambda _r: None,
        on_ignore=lambda _u: None,
        on_unignore=lambda _u: None,
        on_cancel_delete=lambda _u: None,
    )
    d_wizard = InitWizardDialog(None, ctrl, on_completed=lambda: None, preset_kb_id="kb_test_1")
    try:
        assert d_close.windowTitle() == "关闭 IMA Sync"
        assert d_detail.windowTitle() == "文件详情"
        assert "向导" in d_wizard.windowTitle()
        app.processEvents()
    finally:
        for d in (d_close, d_detail, d_wizard):
            d.close()
            d.deleteLater()
        ctrl.shutdown()
        app.processEvents()
