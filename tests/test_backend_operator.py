"""IMA 独立静默后台 API 客户端、会话分片加密存储、小票自动续期与同步引擎端到端单元测试。"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import socket
import struct
import threading
from typing import Any, Dict, List, Optional

import pytest
import requests

from normsync.config import SyncConfig
from normsync.credentials import (
    CredentialError,
    ImaWebSession,
    delete_web_session,
    get_web_session_status,
    load_web_session,
    parse_web_session_text,
    save_web_session,
)
from normsync.db.models import SyncStatus
from normsync.db.repository import SyncRepository
from normsync.ima.backend_operator import (
    CODE_KNOWLEDGE_NOT_EXIST,
    CODE_LOGIN_EXPIRED,
    CODE_TOKEN_EXPIRED,
    MEDIA_TYPE_FOLDER,
    ImaBackendApiClient,
    ImaBackendOperator,
    _LocalCdpWebSocket,
    calc_ima_bkn,
    parse_sse_events,
)
from normsync.ima.exceptions import ImaAuthError, ImaBackendApiError
from normsync.logging_utils import RedactingFilter, redact_text
from normsync.scanner.stability import FileStabilityGuard
from normsync.sync.engine import SyncEngine
from normsync.ui.controller import AppController


# ----------------------------------------------------------------------
# 1. x-ima-bkn 签名算法与 SSE 帧解析测试
# ----------------------------------------------------------------------
def test_calc_ima_bkn_matches_js_gi_semantics() -> None:
    assert calc_ima_bkn("") == 0
    # 短串（未溢出 32 位有符号整数）
    # t0 = 5381; 'a'(97): 5381 + (5381<<5) + 97 = 177670
    assert calc_ima_bkn("a") == 177670
    # 长令牌（超过 5 字符，验证 JS float64 + ToInt32 << 5 语义稳定输出 31 位正整数）
    long_tok = "ima_prod_token_9f8e7d6c5b4a3210_very_long_jwt_like_payload_string_2026"
    bkn = calc_ima_bkn(long_tok)
    assert isinstance(bkn, int)
    assert 0 < bkn <= 0x7FFFFFFF
    assert calc_ima_bkn(long_tok) == bkn


def test_parse_sse_events_handles_multiline_and_comments() -> None:
    raw_lines = [
        ": keep-alive comment\n",
        "event: PROGRESS\n",
        'data: {"progress": 50}\n',
        "id: 1\n",
        "\n",
        "event: COMPLETE\n",
        'data: {"code": 0, "results": [{"media_id": "m1", "ret_code": 0}]}\n',
        "\n",
    ]
    events = parse_sse_events(raw_lines)
    assert len(events) == 2
    assert events[0].event == "PROGRESS"
    assert events[0].event_id == "1"
    assert json.loads(events[0].data) == {"progress": 50}
    assert events[1].event == "COMPLETE"
    assert json.loads(events[1].data)["code"] == 0


# ----------------------------------------------------------------------
# 2. 会话智能解析、日志脱敏与超长 Token 分片 Keyring 存储测试
# ----------------------------------------------------------------------
def test_parse_web_session_supports_json_cookie_and_curl() -> None:
    # 格式 1：localStorage `ima-universal-local-storage-accountInfo` JSON
    raw_json = json.dumps(
        {
            "userId": "u_7532001",
            "token": "tok_secret_abc123",
            "refreshToken": "rtok_secret_xyz789",
            "idType": 2,
            "tokenType": 1,
            "guid": "guid-demo",
            "nickName": "测试工程师",
        }
    )
    s1 = parse_web_session_text(raw_json)
    assert s1.user_id == "u_7532001"
    assert s1.token == "tok_secret_abc123"
    assert s1.refresh_token == "rtok_secret_xyz789"
    assert s1.id_type == 2
    assert s1.token_type == 1
    assert s1.nick_name == "测试工程师"
    assert "tok_secret_abc123" not in repr(s1)

    # 验证密钥自动注册进全局日志脱敏器 + x-ima-cookie 正则兜底脱敏
    import logging

    flt = RedactingFilter()
    rec = logging.LogRecord("test", logging.INFO, __file__, 1, f"leak={s1.token} r={s1.refresh_token}", (), None)
    flt.filter(rec)
    assert "tok_secret_abc123" not in str(rec.msg)
    assert "rtok_secret_xyz789" not in str(rec.msg)
    assert "unregistered_secret" not in redact_text("x-ima-cookie: IMA-TOKEN=unregistered_secret; PLATFORM=H5")

    # 格式 2：浏览器 Copy as cURL 含 x-ima-cookie
    raw_curl = (
        "curl 'https://ima.qq.com/cgi-bin/knowledge_tab_reader/get_home_page_data' \\\n"
        "  -H 'x-ima-cookie: IMA-GUID=g1; IMA-UID=u_998877; IMA-TOKEN=tok_curl_001; "
        "IMA-REFRESH-TOKEN=rtok_curl_002; UID-TYPE=2; TOKEN-TYPE=0; CUSTOM-FLAG=ok' \\\n"
        "  -H 'from_browser_ima: 1'"
    )
    s2 = parse_web_session_text(raw_curl)
    assert s2.user_id == "u_998877"
    assert s2.token == "tok_curl_001"
    assert s2.refresh_token == "rtok_curl_002"
    assert s2.guid == "g1"
    assert s2.extra_cookies == {"CUSTOM-FLAG": "ok"}

    with pytest.raises(CredentialError):
        parse_web_session_text("invalid random text without tokens")


def test_chunked_keyring_roundtrip_for_oversized_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    store: Dict[tuple[str, str], str] = {}

    def fake_set(service: str, key: str, val: str) -> None:
        # 模拟 Windows Credential Manager 单条目长度红线断言
        assert len(val) <= 1000
        store[(service, key)] = val

    def fake_get(service: str, key: str) -> Optional[str]:
        return store.get((service, key))

    def fake_del(service: str, key: str) -> None:
        store.pop((service, key), None)

    monkeypatch.setattr("keyring.set_password", fake_set)
    monkeypatch.setattr("keyring.get_password", fake_get)
    monkeypatch.setattr("keyring.delete_password", fake_del)

    huge_token = "T" * 2600
    huge_refresh = "R" * 2200
    sess = ImaWebSession(
        user_id="uid_chunk_test_12345",
        token=huge_token,
        refresh_token=huge_refresh,
        nick_name="大令牌用户",
    )
    save_web_session(sess, service_name="Test.ima.web")
    loaded = load_web_session(service_name="Test.ima.web")
    assert loaded.user_id == "uid_chunk_test_12345"
    assert loaded.token == huge_token
    assert loaded.refresh_token == huge_refresh
    assert loaded.nick_name == "大令牌用户"

    st = get_web_session_status(service_name="Test.ima.web")
    assert st.configured is True
    assert st.has_refresh_token is True
    assert st.nick_name == "大令牌用户"

    delete_web_session(service_name="Test.ima.web")
    assert get_web_session_status(service_name="Test.ima.web").configured is False


# ----------------------------------------------------------------------
# 3. 模拟 IMA `/cgi-bin/*` 网关：验证写操作协议、SSE 与小票自动静默续期
# ----------------------------------------------------------------------
class FakeResponse:
    def __init__(
        self,
        *,
        status_code: int = 200,
        json_body: Optional[Dict[str, Any]] = None,
        sse_lines: Optional[List[bytes]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self.status_code = status_code
        self._json_body = json_body
        self._sse_lines = sse_lines or []
        default_ct = "text/event-stream" if sse_lines is not None else "application/json"
        self.headers: Dict[str, str] = {"Content-Type": default_ct, **(headers or {})}
        self.text = json.dumps(json_body or {})
        self.closed = False

    def json(self) -> Dict[str, Any]:
        if self._json_body is None:
            raise ValueError("Not a JSON response")
        return self._json_body

    def iter_lines(self, decode_unicode: bool = False):
        for ln in self._sse_lines:
            yield ln.decode("utf-8") if decode_unicode else ln

    def close(self) -> None:
        self.closed = True


class MockImaCgiServer:
    """内存态模拟腾讯 IMA `/cgi-bin/*` + OpenAPI 共享云端知识库状态。"""

    def __init__(self, *, valid_token: str = "tok_fresh_v2") -> None:
        self.valid_token = valid_token
        self.refresh_calls = 0
        self.requests_log: List[Dict[str, Any]] = []
        # parent_folder_id -> list of knowledge dicts
        self.kb_id = "kb_1"
        self.items_by_id: Dict[str, Dict[str, Any]] = {}
        self._seq = 100
        self.force_same_name_on_move = False
        self.force_login_expired = False

    def post(self, url: str, *, json: Any = None, headers: Optional[Dict[str, str]] = None, **kwargs: Any) -> FakeResponse:
        hdrs = headers or {}
        route = url.split("/cgi-bin/", 1)[1]
        self.requests_log.append({"route": route, "json": json, "headers": dict(hdrs)})

        if self.force_login_expired:
            return FakeResponse(json_body={"code": CODE_LOGIN_EXPIRED, "msg": "login expired"})

        if route == "auth_login/refresh":
            self.refresh_calls += 1
            if json.get("refresh_token") == "rtok_valid":
                return FakeResponse(
                    json_body={"code": 0, "token": self.valid_token, "token_valid_time": 7200}
                )
            return FakeResponse(json_body={"code": CODE_LOGIN_EXPIRED, "msg": "bad refresh token"})

        # 校验 Cookie 与 x-ima-bkn 是否匹配当前有效 token
        cookie_str = hdrs.get("x-ima-cookie", "")
        expected_frag = f"IMA-TOKEN={self.valid_token}"
        if expected_frag not in cookie_str:
            if route.startswith("knowledge_tab_sse/"):
                return FakeResponse(
                    sse_lines=[],
                    headers={"Content-Type": "text/event-stream", "Trpc-Func-Ret": str(CODE_TOKEN_EXPIRED)},
                )
            return FakeResponse(json_body={"code": CODE_TOKEN_EXPIRED, "msg": "token expired"})

        assert hdrs.get("x-ima-bkn") == str(calc_ima_bkn(self.valid_token))
        assert hdrs.get("from_browser_ima") == "1"

        # 真实 IMA CGI 服务端行为：拒绝 OpenAPI 的 `ima_kb_*` 掩码 ID，返回 code=51 参数错误
        for kb_field in ("knowledge_base_id", "src_knowledge_base_id", "dst_knowledge_base_id", "folder_id", "dst_folder_id"):
            val = str((json or {}).get(kb_field) or "")
            if val.startswith("ima_kb_"):
                return FakeResponse(json_body={"code": 51, "msg": "参数错误"})

        if route == "knowledge_tab_reader/get_home_page_data":
            return FakeResponse(
                json_body={
                    "code": 0,
                    "results": [
                        {
                            "type": 2,
                            "knowledge_base_list_name": "我创建的知识库",
                            "is_end": True,
                            "knowledge_base_list": [
                                {"id": self.kb_id, "basic_info": {"name": "NormSync_Test"}},
                            ],
                        }
                    ],
                }
            )

        if route == "knowledge_tab_reader/get_addable_knowledge_base_list":
            return FakeResponse(
                json_body={
                    "code": 0,
                    "addable_knowledge_base_list": [{"id": self.kb_id, "name": "NormSync_Test"}],
                }
            )

        if route == "knowledge_tab_reader/get_knowledge_list":
            fid = json.get("folder_id") or self.kb_id
            children = [
                it for it in self.items_by_id.values() if (it.get("parent_folder_id") or self.kb_id) == fid
            ]
            return FakeResponse(
                json_body={"code": 0, "knowledge_list": children, "is_end": True, "next_cursor": ""}
            )

        if route == "knowledge_tab_writer/create_folder":
            self._seq += 1
            new_fid = f"folder_{self._seq}"
            parent_fid = json["folder_id"]
            title = json["title"]
            item = {
                "media_id": new_fid,
                "folder_id": new_fid,
                "title": title,
                "normalized_title": title,
                "parent_folder_id": "" if parent_fid == self.kb_id else parent_fid,
                "media_type": MEDIA_TYPE_FOLDER,
                "is_folder": True,
            }
            self.items_by_id[new_fid] = item
            return FakeResponse(json_body={"code": 0, "knowledge": {"media_id": new_fid, "title": title}})

        if route == "knowledge_tab_writer/rename_knowledge":
            mid = json["media_id"]
            if mid not in self.items_by_id:
                return FakeResponse(json_body={"code": 300102, "msg": "not found"})
            self.items_by_id[mid]["title"] = json["title"]
            self.items_by_id[mid]["normalized_title"] = json["title"]
            return FakeResponse(json_body={"code": 0, "knowledge": self.items_by_id[mid]})

        if route == "knowledge_tab_sse/move_knowledge":
            if self.force_same_name_on_move:
                return FakeResponse(
                    sse_lines=[
                        b"event: SAMENAME\n",
                        b'data: {"tips": "same file name exists"}\n',
                        b"\n",
                    ]
                )
            dst_fid = json["dst_folder_id"]
            norm_parent = "" if dst_fid == self.kb_id else dst_fid
            results = []
            for mid in json["media_ids"]:
                if mid in self.items_by_id:
                    self.items_by_id[mid]["parent_folder_id"] = norm_parent
                    results.append({"media_id": mid, "ret_code": 0})
            comp_payload = json_dumps_bytes({"code": 0, "results": results})
            return FakeResponse(
                sse_lines=[
                    b"event: PROGRESS\n",
                    b'data: {"progress": 100}\n',
                    b"\n",
                    b"event: COMPLETE\n",
                    b"data: " + comp_payload + b"\n",
                    b"\n",
                ]
            )

        if route == "knowledge_tab_writer/del_knowledge":
            res_map = {}
            for mid in json["media_ids"]:
                if mid in self.items_by_id:
                    self.items_by_id.pop(mid)
                    res_map[mid] = {"media_id": mid, "ret_code": 0}
                else:
                    # 模拟云端条目已不存在，返回 1330045
                    res_map[mid] = {"media_id": mid, "ret_code": CODE_KNOWLEDGE_NOT_EXIST}
            return FakeResponse(json_body={"code": 0, "results": res_map})

        raise AssertionError(f"Unexpected CGI route: {route}")


def json_dumps_bytes(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def test_backend_client_auto_refreshes_expired_token_on_json_and_sse() -> None:
    server = MockImaCgiServer(valid_token="tok_refreshed_999")
    persisted: List[ImaWebSession] = []

    # 初始传入已过期的小票 `tok_stale_000`
    stale_session = ImaWebSession(
        user_id="u_1001",
        token="tok_stale_000",
        refresh_token="rtok_valid",
        nick_name="Tester",
    )
    api = ImaBackendApiClient(
        stale_session,
        http_session=server,  # type: ignore[arg-type]
        on_session_refreshed=persisted.append,
    )

    # 1. JSON 请求遇到 600001 自动刷票重试成功
    fid = api.create_folder(knowledge_base_id="kb_1", parent_folder_id="kb_1", title="规范")
    assert fid.startswith("folder_")
    assert server.refresh_calls == 1
    assert len(persisted) == 1
    assert persisted[0].token == "tok_refreshed_999"

    # 2. SSE 请求遇到 Trpc-Func-Ret=600001 同样自动刷票重试成功
    server.valid_token = "tok_refreshed_v3"
    server.items_by_id["m_doc_1"] = {
        "media_id": "m_doc_1",
        "title": "a.pdf",
        "normalized_title": "a.pdf",
        "parent_folder_id": "",
        "media_type": 1,
        "is_folder": False,
    }
    assert api.move_knowledge(
        src_knowledge_base_id="kb_1",
        dst_knowledge_base_id="kb_1",
        dst_folder_id=fid,
        media_ids=["m_doc_1"],
    )
    assert server.refresh_calls == 2
    assert persisted[-1].token == "tok_refreshed_v3"
    assert server.items_by_id["m_doc_1"]["parent_folder_id"] == fid

    # 3. 幂等删除不存在的条目（1330045）不报错
    assert api.delete_knowledge(knowledge_base_id="kb_1", media_ids=["m_already_gone"]) is True

    # 4. 同名移动冲突准确抛出 ImaBackendApiError
    server.force_same_name_on_move = True
    with pytest.raises(ImaBackendApiError, match="同名冲突"):
        api.move_knowledge(
            src_knowledge_base_id="kb_1",
            dst_knowledge_base_id="kb_1",
            dst_folder_id="kb_1",
            media_ids=["m_doc_1"],
        )

    # 5. 大票过期（code=41）准确抛出 ImaAuthError
    server.force_login_expired = True
    with pytest.raises(ImaAuthError, match="重新扫码授权"):
        api.get_addable_knowledge_base_list()


# ----------------------------------------------------------------------
# 4. SyncEngine + ImaBackendOperator 全链路静默同步回归验证
# ----------------------------------------------------------------------
class HybridOpenApiAdapter:
    """与 MockImaCgiServer 共享同一云端存储的假 OpenAPI 客户端。"""

    def __init__(self, server: MockImaCgiServer) -> None:
        self.server = server
        self._upload_seq = 0

    def _compute_rel_dir(self, parent_fid: str) -> str:
        parts: List[str] = []
        cur = parent_fid
        while cur and cur != self.server.kb_id:
            folder = self.server.items_by_id.get(cur)
            if not folder:
                break
            parts.append(folder["title"])
            cur = folder.get("parent_folder_id") or ""
        return "/".join(reversed(parts))

    def upload_file(
        self,
        file_path: Path,
        *,
        knowledge_base_id: str,
        folder_id: str = "",
        media_type: Optional[int] = None,
    ) -> Dict[str, Any]:
        self._upload_seq += 1
        mid = f"media_{self._upload_seq}"
        norm_parent = "" if folder_id in ("", knowledge_base_id) else folder_id
        self.server.items_by_id[mid] = {
            "media_id": mid,
            "title": file_path.name,
            "normalized_title": file_path.name,
            "parent_folder_id": norm_parent,
            "media_type": 1,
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
        norm_parent = "" if folder_id in ("", knowledge_base_id) else folder_id
        matched = [
            dict(it)
            for it in self.server.items_by_id.values()
            if (it.get("parent_folder_id") or "") == norm_parent
        ]
        return {"data": {"knowledge_list": matched, "is_end": True, "next_cursor": ""}}

    def list_all_knowledge_items(
        self,
        knowledge_base_id: str,
        *,
        recursive: bool = True,
        page_limit: int = 50,
    ) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for it in self.server.items_by_id.values():
            cp = dict(it)
            cp["remote_rel_dir"] = self._compute_rel_dir(cp.get("parent_folder_id") or "")
            out.append(cp)
        return out


def test_sync_engine_with_real_backend_operator_full_lifecycle(tmp_path: Path) -> None:
    local_dir = tmp_path / "local"
    local_dir.mkdir()
    repo = SyncRepository(tmp_path / "state.db")
    repo.set_kb_initialized("ima_kb_R7S4RelV", True)

    server = MockImaCgiServer(valid_token="tok_live")
    server.kb_id = "7531703492956808"  # CGI 真实数字 ID
    openapi_client = HybridOpenApiAdapter(server)
    api_client = ImaBackendApiClient(
        ImaWebSession(user_id="u_1", token="tok_live", refresh_token="rtok_valid"),
        http_session=server,  # type: ignore[arg-type]
    )
    backend_op = ImaBackendOperator(api_client=api_client)

    # SyncConfig 中保存的是 OpenAPI 返回的 `ima_kb_R7S4RelV` 掩码 ID！
    # 验证 ImaBackendOperator 自动将其解析映射为 CGI 真实 ID `7531703492956808`，绝不触发 code=51
    cfg = SyncConfig(
        wps_root_dir=str(local_dir),
        ima_kb_id="ima_kb_R7S4RelV",
        ima_kb_name="NormSync_Test",
        stability_seconds=0.0,
        required_stable_checks=1,
        delete_grace_hours=0.0,
        delete_max_batch_ratio=1.0,
        desktop_automation_enabled=True,
        auto_create_folders=True,
        sync_empty_folders=True,
        auto_rename_move=True,
        auto_update_content=True,
        delete_policy="auto",
        auto_delete_remote=True,
    )
    guard = FileStabilityGuard(stability_seconds=0.0, required_checks=1)
    guard.is_stable = lambda _p: True  # type: ignore[method-assign]

    engine = SyncEngine(
        config=cfg,
        repo=repo,
        client=openapi_client,  # type: ignore[arg-type]
        desktop_operator=backend_op,
        stability_guard=guard,
        verify_retries=1,
        verify_interval_seconds=0.0,
    )

    # 1. 本地创建多级目录 + PDF -> 后台 API 自动逐级 create_folder 并上传入库
    sub = local_dir / "专业规范" / "轨道"
    sub.mkdir(parents=True)
    doc = sub / "GB_100.pdf"
    doc.write_bytes(b"%PDF-1.4 v1")

    s1 = engine.run_sync_cycle(is_full_scan=True)
    assert s1.uploaded == 1
    assert s1.folders_created >= 1
    recs = repo.list_active_files(kb_id="ima_kb_R7S4RelV")
    assert len(recs) == 1 and recs[0].sync_status == SyncStatus.SYNCED
    orig_mid = recs[0].ima_media_id

    # 2. 整目录改名：专业规范 -> 国家标准（仅发 1 次 rename_knowledge(media_type=99)，零重传）
    (local_dir / "专业规范").rename(local_dir / "国家标准")
    s2 = engine.run_sync_cycle(is_full_scan=True)
    assert s2.folders_renamed == 1
    assert s2.uploaded == 0

    # 3. 跨目录移动至根目录并改名 -> 后台 SSE move_knowledge + rename_knowledge
    moved_doc = local_dir / "GB_100_v2.pdf"
    (local_dir / "国家标准" / "轨道" / "GB_100.pdf").rename(moved_doc)
    # 同时删除本地已空的目录 -> 自动清理云端空壳目录
    (local_dir / "国家标准" / "轨道").rmdir()
    (local_dir / "国家标准").rmdir()

    s3 = engine.run_sync_cycle(is_full_scan=True)
    assert s3.auto_moved == 1
    assert s3.auto_renamed == 1
    assert s3.folders_deleted == 2
    rec = repo.list_active_files(kb_id="ima_kb_R7S4RelV")[0]
    assert rec.ima_media_id == orig_mid
    assert rec.rel_path == "GB_100_v2.pdf"
    assert server.items_by_id[orig_mid]["title"] == "GB_100_v2.pdf"
    assert server.items_by_id[orig_mid]["parent_folder_id"] == ""

    # 4. 删除文件（保留另一个文件满足非空盘保护）
    keep_doc = local_dir / "keep.pdf"
    keep_doc.write_bytes(b"%PDF-1.4 keep")
    assert engine.run_sync_cycle(is_full_scan=True).uploaded == 1
    moved_doc.unlink()
    s4 = engine.run_sync_cycle(is_full_scan=True)
    assert s4.auto_deleted == 1
    assert orig_mid not in server.items_by_id

    repo.close()


# ----------------------------------------------------------------------
# 5. 本地回环 RFC 6455 CDP WebSocket 握手与消息收发自检
# ----------------------------------------------------------------------
def test_local_cdp_websocket_handshake_and_call() -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def server_worker() -> None:
        conn, _ = srv.accept()
        with conn:
            req = b""
            while b"\r\n\r\n" not in req:
                req += conn.recv(1024)
            key = ""
            for line in req.decode("latin1").split("\r\n"):
                if line.lower().startswith("sec-websocket-key:"):
                    key = line.split(":", 1)[1].strip()
            accept = base64.b64encode(
                hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
            ).decode("ascii")
            conn.sendall(
                (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode("ascii")
            )
            b1, b2 = conn.recv(2)
            assert b1 == 0x81
            assert bool(b2 & 0x80)  # 客户端帧必须带掩码
            length = b2 & 0x7F
            if length == 126:
                (length,) = struct.unpack("!H", conn.recv(2))
            mask = conn.recv(4)
            masked_payload = conn.recv(length)
            raw = bytes(b ^ mask[i % 4] for i, b in enumerate(masked_payload))
            msg = json.loads(raw.decode("utf-8"))
            reply = json.dumps(
                {"id": msg["id"], "result": {"result": {"value": '{"userId":"u1","token":"t1","refreshToken":"r1"}'}}}
            ).encode("utf-8")
            header = bytes([0x81, len(reply)])
            conn.sendall(header + reply)

    t = threading.Thread(target=server_worker, daemon=True)
    t.start()
    try:
        ws = _LocalCdpWebSocket(f"ws://127.0.0.1:{port}/devtools/page/1")
        resp = ws.call("Runtime.evaluate", {"expression": "1+1"})
        assert resp["result"]["result"]["value"] == '{"userId":"u1","token":"t1","refreshToken":"r1"}'
        ws.close()
    finally:
        srv.close()
        t.join(timeout=2.0)


def test_app_controller_save_session_from_text_and_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store: Dict[tuple[str, str], str] = {}
    monkeypatch.setattr("keyring.set_password", lambda s, k, v: store.__setitem__((s, k), v))
    monkeypatch.setattr("keyring.get_password", lambda s, k: store.get((s, k)))
    monkeypatch.setattr("keyring.delete_password", lambda s, k: store.pop((s, k), None))

    server = MockImaCgiServer(valid_token="tok_ctrl_ok")
    monkeypatch.setattr(requests, "Session", lambda: server)

    ctrl = AppController(config_path=tmp_path / "cfg.json", db_path=tmp_path / "db.sqlite")
    assert ctrl.get_desktop_operator_status().available is False

    sess, msg = ctrl.save_web_session_from_text(
        json.dumps({"userId": "u_8888", "token": "tok_ctrl_ok", "refreshToken": "rtok_valid", "nickName": "Alice"})
    )
    assert sess.user_id == "u_8888"
    assert "Alice" in msg
    assert ctrl.get_desktop_operator_status().available is True

    ctrl.clear_web_session()
    assert ctrl.get_desktop_operator_status().available is False
    ctrl.shutdown()
