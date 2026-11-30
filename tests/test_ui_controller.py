"""UI 业务控制器、深浅主题配置、开机自启动与系统托盘图标单元测试。"""

from __future__ import annotations

from pathlib import Path
import threading
import uuid
from unittest.mock import MagicMock

from normsync.config import IMA_AGENT_INTERFACE_URL, SyncConfig
from normsync.credentials import (
    discover_local_ima_credentials,
    mask_secret,
    parse_credentials_text,
)
from normsync.db.models import FileRecord, SyncStatus
from normsync.system.autostart import build_autostart_command
from normsync.system.single_instance import SingleInstanceGuard
from normsync.ui.qt.helpers import (
    FILES_PAGE_SIZE,
    LOG_LEVEL_ERROR,
    LOG_LEVEL_INFO,
    LOG_LEVEL_WARN,
    NAV_TABS,
    SETTINGS_SUBTABS,
    classify_log_level as _classify_log_level,
    format_dirs_summary as _format_dirs_summary,
    format_file_size as _format_file_size,
)
from normsync.ui.controller import (
    ALL_KBS_SCOPE,
    AppController,
    FILE_FILTER_ACTIONABLE,
    FILE_FILTER_ALL,
    FILE_FILTER_FAILED,
    FILE_FILTER_IGNORED,
    FILE_FILTER_MANUAL_DEL,
    FILE_FILTER_PENDING,
    FILE_FILTER_REMOTE_ONLY,
    FILE_FILTER_SYNCED,
)
from normsync.ui.theme import ACCENT_PRESETS, DesignTokens, get_heatmap_palette, get_palette, resolve_theme_mode
from normsync.ui.tray import create_tray_icon_image


def test_app_controller_config_migration_and_initial_wizard_flow(tmp_path: Path) -> None:
    wps_dir = tmp_path / "WPS"
    wps_dir.mkdir()
    (wps_dir / "GB_50157.pdf").write_bytes(b"%PDF-1.4\nmetro")

    mock_client = MagicMock()
    mock_client.get_addable_knowledge_base_list.return_value = {
        "code": 0,
        "data": {
            "addable_knowledge_base_list": [
                {"id": "ima_kb_demo_001", "name": "NormSync_Test"},
            ]
        },
    }
    mock_client.list_all_knowledge_items.return_value = [
        {
            "media_id": "m_remote_only",
            "normalized_title": "old_remote.pdf",
            "remote_rel_dir": "",
            "parent_folder_id": "ima_kb_demo_001",
            "is_folder": False,
        }
    ]

    ctrl = AppController(
        config_path=tmp_path / "config.json",
        db_path=tmp_path / "app.db",
        client_factory=lambda: mock_client,
    )
    try:
        # 1. 拉取知识库列表
        kbs = ctrl.fetch_knowledge_bases()
        assert len(kbs) == 1
        assert kbs[0]["name"] == "NormSync_Test"

        # 2. 初始化向导生成与确认计划
        plan = ctrl.build_initial_plan(
            wps_root_dir=wps_dir,
            ima_kb_id="ima_kb_demo_001",
            ima_kb_name="NormSync_Test",
        )
        assert len(plan.to_upload) == 1
        assert len(plan.remote_only) == 1

        res = ctrl.apply_initial_plan(plan)
        assert res["to_upload"] == 1
        assert res["remote_only_preserved"] == 1

        # 3. 检查主面板快照与差异清单
        snap = ctrl.get_dashboard_snapshot()
        assert snap.is_initialized is True
        assert snap.ima_kb_name == "NormSync_Test"
        assert snap.stats.pending == 1
        assert len(snap.remote_only_items) == 1

        diffs = ctrl.list_diff_files()
        assert len(diffs) == 1
        assert diffs[0].sync_status == SyncStatus.NEW_PENDING

        # 4. 导出与导入配置迁移（含深色模式与托盘配置，不含密钥）
        ctrl.config.theme_mode = "light"
        ctrl.config.minimize_to_tray = True
        export_file = tmp_path / "migrated_config.json"
        ctrl.export_config(export_file)
        assert export_file.is_file()
        loaded = ctrl.import_config(export_file)
        assert loaded.ima_kb_id == "ima_kb_demo_001"
        assert loaded.theme_mode == "light"
        assert loaded.minimize_to_tray is True
    finally:
        ctrl.shutdown()


def test_theme_autostart_and_tray_icon_generation(tmp_path: Path) -> None:
    dark = get_palette("dark")
    light = get_palette("light")
    assert dark.bg == "#09090B"
    assert light.bg == "#F4F4F5"
    assert DesignTokens.R_CARD == 14
    assert DesignTokens.SIDEBAR_WIDTH == 172
    assert DesignTokens.SIDEBAR_COLLAPSED_WIDTH == 64
    assert DesignTokens.BREAKPOINT_COMPACT == 880
    assert set(ACCENT_PRESETS.keys()) == {"blue", "emerald", "violet", "amber", "mono"}

    # OLED 纯黑深色模式与强调色种子切换
    oled = get_palette("dark", accent="emerald", pure_black=True)
    assert oled.bg == "#000000"
    assert oled.accent_key == "emerald"
    assert oled.pure_black is True
    assert get_palette("light", accent="violet").accent_key == "violet"

    cmd = build_autostart_command(start_minimized=True)
    assert "-m normsync --minimized" in cmd

    icon_img = create_tray_icon_image(64)
    assert icon_img.size == (64, 64)

    # 旧版 JSON 缺少新字段时默认跟随设备主题并无缝向后兼容加载
    legacy_json = tmp_path / "legacy.json"
    legacy_json.write_text('{"wps_root_dir": "D:/WPS", "ima_kb_id": "kb_1"}', encoding="utf-8")
    loaded = SyncConfig.load_json(legacy_json)
    assert loaded.theme_mode == "system"
    assert resolve_theme_mode("system") in ("dark", "light")
    assert resolve_theme_mode("dark") == "dark"
    assert resolve_theme_mode("light") == "light"
    assert loaded.minimize_to_tray is True

    # 左侧 FlClash 风格导航包含 4 个一级入口（概览 / 知识库 / 同步 / 设置），主题包含胶囊语义色
    assert NAV_TABS == ["概览", "知识库", "同步", "设置"]
    assert dark.pill_green_fg and light.pill_green_fg
    assert _format_file_size(512) == "512 B"
    assert _format_file_size(2048) == "2.0 KB"
    assert _format_file_size(3 * 1024 * 1024) == "3.0 MB"

    # 短路径同行展示，超长多目录自动折分为两行
    short_pair = _format_dirs_summary([r"D:\WPS_Test", r"D:\Documents"], max_line_cols=76)
    assert "\n" not in short_pair and "|" in short_pair
    long_pair = _format_dirs_summary(
        [r"D:\ExampleWorkspace\IMASync\非常长的项目规范目录\建筑结构标准2026", r"D:\ExampleWorkspace\Documents\结构设计图集与规范汇总"],
        max_line_cols=76,
    )
    assert long_pair.count("\n") == 1
    long_triple = _format_dirs_summary(
        [r"D:\ExampleWorkspace\IMASync\非常长的目录A", r"D:\ExampleWorkspace\Documents\非常长的目录B", r"E:\Archive\C"],
        max_line_cols=76,
    )
    assert long_triple.count("\n") == 1 and "共 3 个目录" in long_triple


def test_file_filters_and_disabled_kb_single_start(tmp_path: Path) -> None:
    kb_dir = tmp_path / "KB_Dir"
    kb_dir.mkdir()

    mock_client = MagicMock()
    mock_client.get_knowledge_list.return_value = {
        "code": 0,
        "data": {"knowledge_list": [], "is_end": True, "next_cursor": ""},
    }
    mock_client.list_all_knowledge_items.return_value = []

    cfg_path = tmp_path / "config.json"
    SyncConfig(test_kb_only=False, stability_seconds=0.0, required_stable_checks=1).save_json(cfg_path)
    ctrl = AppController(
        config_path=cfg_path,
        db_path=tmp_path / "filter.db",
        client_factory=lambda: mock_client,
    )
    try:
        ctrl.upsert_kb_task(
            ima_kb_id="kb_alpha",
            ima_kb_name="Alpha",
            local_dirs=[str(kb_dir)],
            enabled=False,
        )
        ctrl.repo.set_kb_initialized("kb_alpha", True)

        # 插入各状态文件记录以验证筛选结果与统计口径严格一致
        samples = [
            ("u_synced", "a.pdf", SyncStatus.SYNCED),
            ("u_pending", "b.pdf", SyncStatus.NEW_PENDING),
            ("u_manual", "c.pdf", SyncStatus.MANUAL_REQUIRED),
            ("u_del", "d.pdf", SyncStatus.DELETE_CANDIDATE),
            ("u_fail", "e.pdf", SyncStatus.FAILED),
            ("u_ign", "f.pdf", SyncStatus.IGNORED),
        ]
        for uid, name, status in samples:
            f_path = kb_dir / name
            if status != SyncStatus.DELETE_CANDIDATE:
                f_path.write_bytes(b"sample-data")
            ctrl.repo.upsert_file(
                FileRecord(
                    file_uid=uid,
                    local_abs_path=str(f_path),
                    rel_path=name,
                    rel_dir="",
                    file_name=name,
                    file_size=1024,
                    mtime_ns=1,
                    ntfs_file_index=1,
                    sha256="0" * 64,
                    ima_kb_id="kb_alpha",
                    sync_status=status,
                )
            )

        counts = ctrl.get_file_filter_counts("kb_alpha")
        assert counts[FILE_FILTER_SYNCED] == 1
        assert counts[FILE_FILTER_PENDING] == 1
        assert counts[FILE_FILTER_MANUAL_DEL] == 2
        assert counts[FILE_FILTER_FAILED] == 1
        assert counts[FILE_FILTER_IGNORED] == 1
        assert counts[FILE_FILTER_ACTIONABLE] == 4
        assert counts[FILE_FILTER_ALL] == 6
        assert counts[FILE_FILTER_REMOTE_ONLY] == 0

        assert [r.file_uid for r in ctrl.list_files_by_filter(FILE_FILTER_PENDING, "kb_alpha")] == ["u_pending"]
        assert {r.file_uid for r in ctrl.list_files_by_filter(FILE_FILTER_MANUAL_DEL, "kb_alpha")} == {"u_manual", "u_del"}
        assert [r.file_uid for r in ctrl.list_files_by_filter(FILE_FILTER_FAILED, "kb_alpha")] == ["u_fail"]
        assert [r.file_uid for r in ctrl.list_files_by_filter(FILE_FILTER_SYNCED, "kb_alpha")] == ["u_synced"]
        assert [r.file_uid for r in ctrl.list_files_by_filter(FILE_FILTER_IGNORED, "kb_alpha")] == ["u_ign"]
        assert len(ctrl.list_files_by_filter(FILE_FILTER_ACTIONABLE, ALL_KBS_SCOPE)) == 4
        assert len(ctrl.list_files_by_filter(FILE_FILTER_ALL, ALL_KBS_SCOPE)) == 6

        # 停用状态下直接点击单库扫描/启动，应自动写回 enabled=True 并切换为运行监控中；
        # 再次取消启用后，全局启动/恢复不会同步已停用的知识库
        assert ctrl.get_kb_runtime_state("kb_alpha")[0] == "已停用"
        ctrl.start_sync(kb_id="kb_alpha")
        assert ctrl.config.get_task("kb_alpha").enabled is True
        assert ctrl.get_kb_runtime_state("kb_alpha")[0] == "运行监控中"

        # 取消启用后立即停掉该库并退出暂停/运行集合，全局启动不会包含它
        ctrl.pause_sync("用户手动暂停", kb_id=ALL_KBS_SCOPE)
        assert ctrl.get_kb_runtime_state("kb_alpha")[0] == "已暂停"
        ctrl.set_kb_enabled("kb_alpha", False)
        assert ctrl.get_kb_runtime_state("kb_alpha")[0] == "已停用"
        ctrl.resume_sync(kb_id=ALL_KBS_SCOPE)
        assert ctrl.get_kb_runtime_state("kb_alpha")[0] == "已停用"
        assert ctrl.is_global_sync_running() is False

        # 验证启动时会自动清理历史残留的未上传不支持格式（DWG/ZIP），不误删已同步文件
        ctrl.repo.upsert_file(
            FileRecord(
                file_uid="u_old_dwg",
                local_abs_path=str(kb_dir / "old.dwg"),
                rel_path="old.dwg",
                rel_dir="",
                file_name="old.dwg",
                file_size=512,
                mtime_ns=1,
                ntfs_file_index=9,
                sha256="1" * 64,
                ima_kb_id="kb_alpha",
                sync_status=SyncStatus.MANUAL_REQUIRED,
            )
        )
        ctrl.shutdown()

        ctrl2 = AppController(
            config_path=cfg_path,
            db_path=tmp_path / "filter.db",
            client_factory=lambda: mock_client,
        )
        try:
            assert ctrl2.repo.get_file("u_old_dwg") is None
            assert ctrl2.repo.get_file("u_synced") is not None
        finally:
            ctrl2.shutdown()
    finally:
        try:
            ctrl.shutdown()
        except Exception:
            pass


def test_single_instance_guard_and_close_action_config(tmp_path: Path) -> None:
    # 1. 验证关闭行为配置（默认 ask，支持 tray / exit 持久化，非法值自动回退 ask）
    cfg = SyncConfig(close_action="invalid_value")
    assert cfg.close_action == "ask"

    cfg_path = tmp_path / "close_cfg.json"
    SyncConfig(close_action="tray", minimize_to_tray=True, sidebar_collapsed=True).save_json(cfg_path)
    loaded = SyncConfig.load_json(cfg_path)
    assert loaded.close_action == "tray"
    assert loaded.minimize_to_tray is True
    assert loaded.sidebar_collapsed is True

    # 2. 验证单实例互斥锁：首实例获取成功、次实例被拒绝并可唤醒首实例、释放后可再次获取
    unique_name = f"IMASync_Test_{uuid.uuid4().hex}"
    guard1 = SingleInstanceGuard(name=unique_name)
    guard2 = SingleInstanceGuard(name=unique_name)
    woke = threading.Event()
    try:
        assert guard1.acquire() is True
        guard1.start_activation_listener(woke.set)

        assert guard2.acquire() is False
        assert guard2.notify_existing() is True
        assert woke.wait(timeout=2.0) is True
    finally:
        guard2.release()
        guard1.release()

    guard3 = SingleInstanceGuard(name=unique_name)
    try:
        assert guard3.acquire() is True
    finally:
        guard3.release()


def test_daily_sync_activity_heatmap_and_log_level_classification(tmp_path: Path) -> None:
    # 1. 日志级别映射：Info / Warn / Error
    assert _classify_log_level("SUCCESS") == LOG_LEVEL_INFO
    assert _classify_log_level("INFO") == LOG_LEVEL_INFO
    assert _classify_log_level("QUEUED") == LOG_LEVEL_INFO
    assert _classify_log_level("SKIPPED") == LOG_LEVEL_WARN
    assert _classify_log_level("MANUAL_REQUIRED") == LOG_LEVEL_WARN
    assert _classify_log_level("PENDING_CONFIRM") == LOG_LEVEL_WARN
    assert _classify_log_level("FAILED") == LOG_LEVEL_ERROR
    assert _classify_log_level("ERROR") == LOG_LEVEL_ERROR

    # 2. 热力图 5 级色阶随深浅/OLED/强调色生成
    for mode, accent, oled in (("dark", "blue", False), ("dark", "emerald", True), ("light", "violet", False)):
        ramp = get_heatmap_palette(get_palette(mode, accent=accent, pure_black=oled))
        assert len(ramp) == 5
        assert len(set(ramp)) == 5

    # 3. 每日同步活动统计去重与按库过滤
    ctrl = AppController(
        config_path=tmp_path / "cfg.json",
        db_path=tmp_path / "act.db",
        client_factory=MagicMock,
    )
    try:
        # 同一 file_uid 同日既有 UPLOAD_NEW/SUCCESS 日志又有 last_sync_at，不应重复计数
        ctrl.repo.add_log(action="UPLOAD_NEW", result="SUCCESS", kb_id="kb_a", file_uid="u1", file_name="a.pdf")
        ctrl.repo.add_log(action="PREFLIGHT_SKIP", result="SKIPPED", kb_id="kb_a", file_uid="u_skip", file_name="big.pptx")
        ctrl.repo.add_log(action="UPLOAD_NEW", result="FAILED", kb_id="kb_a", file_uid="u_err", file_name="err.pdf")
        ctrl.repo.upsert_file(
            FileRecord(
                file_uid="u1",
                local_abs_path="D:/a.pdf",
                rel_path="a.pdf",
                rel_dir="",
                file_name="a.pdf",
                file_size=100,
                mtime_ns=1,
                ntfs_file_index=1,
                sha256="a" * 64,
                ima_kb_id="kb_a",
                sync_status=SyncStatus.SYNCED,
                last_sync_at=ctrl.repo.list_recent_logs(limit=1)[0].created_at,
            )
        )
        # 仅通过初始化对齐写入 last_sync_at 的另一文件也应计入当日同步数
        ctrl.repo.upsert_file(
            FileRecord(
                file_uid="u2",
                local_abs_path="D:/b.pdf",
                rel_path="b.pdf",
                rel_dir="",
                file_name="b.pdf",
                file_size=100,
                mtime_ns=1,
                ntfs_file_index=2,
                sha256="b" * 64,
                ima_kb_id="kb_b",
                sync_status=SyncStatus.SYNCED,
                last_sync_at=ctrl.repo.list_recent_logs(limit=1)[0].created_at,
            )
        )

        all_counts = ctrl.get_daily_sync_activity()
        assert sum(all_counts.values()) == 2
        kb_a_counts = ctrl.get_daily_sync_activity(kb_id="kb_a")
        assert sum(kb_a_counts.values()) == 1
        kb_b_counts = ctrl.get_daily_sync_activity(kb_id="kb_b")
        assert sum(kb_b_counts.values()) == 1
    finally:
        ctrl.shutdown()


def test_ima_credential_parser_local_discovery_and_settings_layout(tmp_path: Path) -> None:
    # 1. 设置页分层子导航与列表分页配置
    assert [k for k, _ in SETTINGS_SUBTABS] == ["general", "sync", "credentials", "logs", "about"]
    assert FILES_PAGE_SIZE >= 20
    assert IMA_AGENT_INTERFACE_URL == "https://ima.qq.com/agent-interface"

    # 2. 密钥脱敏预览
    assert mask_secret("") == ""
    assert mask_secret("123456") == "••••••"
    assert mask_secret("abcdefghij") == "ab••••ij"
    assert mask_secret("cid_1234567890_xyz") == "cid_••••_xyz"

    # 3. 剪贴板智能解析：支持 JSON、键值、export/$env、网页换行复制、shell echo 及纯两行
    assert parse_credentials_text('{"client_id": "cid_json_001", "api_key": "key_json_999"}') == (
        "cid_json_001",
        "key_json_999",
    )
    assert parse_credentials_text("Client ID: cid_label_123\nAPI Key：key_label_456") == (
        "cid_label_123",
        "key_label_456",
    )
    assert parse_credentials_text(
        'export IMA_OPENAPI_CLIENTID="cid_env_aaa"\nexport IMA_OPENAPI_APIKEY="key_env_bbb"'
    ) == ("cid_env_aaa", "key_env_bbb")
    assert parse_credentials_text("Client ID\ncid_web_111\nAPI Key\nkey_web_222") == (
        "cid_web_111",
        "key_web_222",
    )
    assert parse_credentials_text(
        'echo "cid_sh_01" > ~/.config/ima/client_id\necho "key_sh_02" > ~/.config/ima/api_key'
    ) == ("cid_sh_01", "key_sh_02")
    assert parse_credentials_text("cid_plain_line1\nkey_plain_line2") == (
        "cid_plain_line1",
        "key_plain_line2",
    )
    assert parse_credentials_text("https://ima.qq.com/agent-interface") == ("", "")

    # 4. 本机官方 IMA 生态配置探测（~/.config/ima 优先于环境变量）
    cfg_dir = tmp_path / "ima_cfg"
    assert discover_local_ima_credentials(config_dir=cfg_dir, env={}) is None

    env_cand = discover_local_ima_credentials(
        config_dir=cfg_dir,
        env={"IMA_OPENAPI_CLIENTID": "env_cid_001", "IMA_OPENAPI_APIKEY": "env_key_002"},
    )
    assert env_cand is not None
    assert env_cand.source == "env"
    assert env_cand.client_id == "env_cid_001"
    assert env_cand.api_key == "env_key_002"

    cfg_dir.mkdir()
    (cfg_dir / "client_id").write_text("file_cid_003\n", encoding="utf-8")
    (cfg_dir / "api_key").write_text("file_key_004\n", encoding="utf-8")
    file_cand = discover_local_ima_credentials(
        config_dir=cfg_dir,
        env={"IMA_OPENAPI_CLIENTID": "env_cid_001", "IMA_OPENAPI_APIKEY": "env_key_002"},
    )
    assert file_cand is not None
    assert file_cand.source == "config_dir"
    assert file_cand.client_id == "file_cid_003"
    assert file_cand.api_key == "file_key_004"


def test_frozen_packaging_autostart_and_client_invalidation(tmp_path: Path) -> None:
    # 1. 打包态（x64 .exe）自启动命令绝不附加 `-m normsync`
    exe_cmd = build_autostart_command(
        start_minimized=True,
        frozen=True,
        executable=tmp_path / "IMA Sync.exe",
    )
    assert "-m normsync" not in exe_cmd
    assert "IMA Sync.exe" in exe_cmd and "--minimized" in exe_cmd

    # 2. invalidate_clients 应清理已缓存引擎，确保更新凭证后无需重启即刻生效
    kb_dir = tmp_path / "kb"
    kb_dir.mkdir()
    created_clients = []

    def factory():
        c = MagicMock()
        created_clients.append(c)
        return c

    ctrl = AppController(
        config_path=tmp_path / "cfg.json",
        db_path=tmp_path / "inv.db",
        client_factory=factory,
    )
    try:
        ctrl.upsert_kb_task(ima_kb_id="kb_1", ima_kb_name="DemoKB", local_dirs=[str(kb_dir)], enabled=True)
        ctrl._ensure_engine("kb_1")
        assert len(created_clients) == 1
        ctrl.invalidate_clients()
        ctrl._ensure_engine("kb_1")
        assert len(created_clients) == 2
    finally:
        ctrl.shutdown()
