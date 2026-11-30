"""腾讯 IMA 独立静默后台 API 客户端与管理操作器（彻底脱离 `ima.copilot.exe` 客户端 UI）。

技术原理与架构边界：
1. 上传与全量列表拉取仍走官方 `ImaOpenApiClient` (`/openapi/wiki/v1/*` + COS 直传)。
2. 针对官方 OpenAPI 缺失的 6 项结构化管理能力：
   - 新建多级文件夹 (`/cgi-bin/knowledge_tab_writer/create_folder`)
   - 重命名文件 / 文件夹 (`/cgi-bin/knowledge_tab_writer/rename_knowledge`)
   - 跨目录移动文件 (`/cgi-bin/knowledge_tab_sse/move_knowledge`)
   - 删除文件 / 空文件夹 (`/cgi-bin/knowledge_tab_writer/del_knowledge`)
   采用独立授权的 IMA Web 会话在纯后台通过 HTTPS 直接完成，全程零窗口弹出、零鼠标键盘占用、零 DOM 耦合。
3. 内置 `IMA-TOKEN` 小票过期自动静默续期 (`/cgi-bin/auth_login/refresh`)，并将更新后的会话加密写回
   Windows 凭据管理器 (`keyring`)。
4. 内置一次性独立窗口扫码登录助手 (`launch_qr_login_flow`)：使用临时隔离浏览器目录引导用户微信扫码，
   获取授权后自动关闭窗口并清理临时目录，绝不读取用户本机日常浏览器或 `ima.copilot.exe` 的私有 Cookie 库。
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterable, List, Optional, Tuple
import urllib.parse
import urllib.request
import uuid

if TYPE_CHECKING:
    import requests

from normsync.config import IMA_API_BASE_URL, IMA_CGI_API_PREFIX, IMA_WIKIS_WEB_URL
from normsync.credentials import (
    CredentialError,
    ImaWebSession,
    get_web_session_status,
    load_web_session,
    save_web_session,
)
from normsync.ima.client import SUPPORTED_FILE_SPECS
from normsync.ima.desktop_operator import DesktopOperatorStatus, split_rel_dir
from normsync.ima.exceptions import ImaAuthError, ImaBackendApiError

logger = logging.getLogger("normsync.ima.backend_operator")

# IMA 后端业务状态码常量（与前端 bundle `hl` 枚举严格对齐）
CODE_SUCCESS = 0
CODE_LOGIN_EXPIRED = 41
CODE_ACCOUNT_INVALID = 40030
CODE_TOKEN_REFRESH_ERROR = 110030
CODE_TOKEN_REFRESH_ERROR_V2 = 110031
CODE_TOKEN_EXPIRED = 600001
CODE_KNOWLEDGE_NOT_EXIST = 1330045
CODE_RENAMED_SAME_NAME = 40002

MEDIA_TYPE_FOLDER = 99
RENAME_ACTION_DEFAULT = 0
MOVE_ACTION_DEFAULT = 0

_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def calc_ima_bkn(token: str) -> int:
    """精确复刻 IMA 前端 `GI(token)` 的 `x-ima-bkn` 校验值计算。

    前端源码：
    ```js
    let t = 5381;
    for (let n = 0; n < e.length; ++n) t += (t << 5) + e.charCodeAt(n);
    return 2147483647 & t;
    ```
    注意 JS 中 `t` 为 IEEE-754 双精度浮点数，而 `t << 5` 会先对 `t` 执行 `ToInt32` 再有符号左移 5 位，
    当 token 长度超过 5 字符时普通整数模运算会产生偏差，此处严格遵循 JS 浮点 + ToInt32 语义。
    """
    if not token:
        return 0
    t = 5381.0
    for ch in token:
        rem = math.fmod(t, 4294967296.0)
        i32 = int(rem)
        if i32 < 0:
            i32 += 4294967296
        shifted = (i32 << 5) & 0xFFFFFFFF
        if shifted >= 0x80000000:
            shifted -= 0x100000000
        t = float(t + shifted + ord(ch))
    final_i32 = int(math.fmod(t, 4294967296.0))
    if final_i32 < 0:
        final_i32 += 4294967296
    return final_i32 & 0x7FFFFFFF


def guess_ima_media_type(file_name: str) -> int:
    """根据文件名后缀推断 IMA `media_type`（未知时回退为 1 PDF）。"""
    ext = Path(file_name or "").suffix.lower()
    spec = SUPPORTED_FILE_SPECS.get(ext)
    if spec is not None:
        return spec[0]
    return 1


@dataclass(frozen=True)
class SseEvent:
    """单条 Server-Sent Events 事件帧。"""

    event: str
    data: str
    event_id: str = ""


def parse_sse_events(lines: Iterable[str]) -> List[SseEvent]:
    """解析标准 `text/event-stream` 行序列为结构化事件列表。"""
    events: List[SseEvent] = []
    cur_event = ""
    cur_data: List[str] = []
    cur_id = ""

    def flush() -> None:
        nonlocal cur_event, cur_data, cur_id
        if cur_event or cur_data:
            events.append(
                SseEvent(
                    event=cur_event or "message",
                    data="\n".join(cur_data),
                    event_id=cur_id,
                )
            )
        cur_event = ""
        cur_data = []
        cur_id = ""

    for raw_line in lines:
        line = raw_line.rstrip("\r\n")
        if not line:
            flush()
            continue
        if line.startswith(":"):
            continue
        colon = line.find(":")
        if colon < 0:
            field, value = line, ""
        else:
            field = line[:colon]
            value = line[colon + 1 :]
            if value.startswith(" "):
                value = value[1:]
        if field == "event":
            cur_event = value.strip()
        elif field == "data":
            cur_data.append(value)
        elif field == "id":
            cur_id = value.strip()

    flush()
    return events


def _unwrap_payload(body: Dict[str, Any]) -> Dict[str, Any]:
    """兼容 IMA `/cgi-bin/*` 顶层字段与 `data` 嵌套包裹两种响应格式。"""
    data = body.get("data")
    if isinstance(data, dict):
        merged = dict(body)
        for k, v in data.items():
            merged.setdefault(k, v)
        return merged
    return body


class ImaBackendApiClient:
    """腾讯 IMA `/cgi-bin/*` 纯后台协议客户端（支持小票自动续期与线程安全重试）。"""

    def __init__(
        self,
        session_creds: ImaWebSession,
        *,
        base_url: str = IMA_API_BASE_URL,
        cgi_prefix: str = IMA_CGI_API_PREFIX,
        timeout_seconds: float = 30.0,
        http_session: Optional[requests.Session] = None,
        on_session_refreshed: Optional[Callable[[ImaWebSession], None]] = None,
    ) -> None:
        self._creds = session_creds
        self._base_url = base_url.rstrip("/")
        self._cgi_prefix = "/" + cgi_prefix.strip("/")
        self._timeout = max(5.0, float(timeout_seconds))
        if http_session is None:
            import requests as _requests

            self._http = _requests.Session()
        else:
            self._http = http_session
        self._on_refreshed = on_session_refreshed
        self._refresh_lock = threading.Lock()

    @property
    def session_credentials(self) -> ImaWebSession:
        return self._creds

    def _url(self, route: str) -> str:
        clean = route.lstrip("/")
        return f"{self._base_url}{self._cgi_prefix}/{clean}"

    def _build_headers(self, *, include_auth: bool = True, accept: str = "application/json") -> Dict[str, str]:
        creds = self._creds
        guid = creds.guid or f"guid-{uuid.uuid4().hex}"
        cookie_pairs: List[Tuple[str, str]] = [
            ("IMA-GUID", guid),
        ]
        if creds.q36:
            cookie_pairs.append(("IMA-Q36", creds.q36))
        cookie_pairs.extend(
            [
                ("PLATFORM", "H5"),
                ("CLIENT-TYPE", "256053"),
                ("WEB-VERSION", "999.999.999"),
            ]
        )
        if include_auth:
            cookie_pairs.extend(
                [
                    ("IMA-UID", creds.user_id),
                    ("IMA-TOKEN", creds.token),
                    ("IMA-REFRESH-TOKEN", creds.refresh_token),
                    ("UID-TYPE", str(creds.id_type)),
                    ("TOKEN-TYPE", str(creds.token_type)),
                ]
            )
        existing_keys = {k for k, _ in cookie_pairs}
        for k, v in (creds.extra_cookies or {}).items():
            if k not in existing_keys and v:
                cookie_pairs.append((k, v))

        cookie_header = "; ".join(f"{k}={v}" for k, v in cookie_pairs if v != "")
        headers: Dict[str, str] = {
            "x-ima-cookie": cookie_header,
            "from_browser_ima": "1",
            "extension_version": "999.999.999",
            "Content-Type": "application/json",
            "Accept": accept,
            "Origin": self._base_url,
            "Referer": IMA_WIKIS_WEB_URL,
            "User-Agent": _DEFAULT_USER_AGENT,
        }
        if include_auth and creds.token:
            headers["x-ima-bkn"] = str(calc_ima_bkn(creds.token))
        return headers

    def refresh_access_token(self) -> ImaWebSession:
        """通过 `/cgi-bin/auth_login/refresh` 使用 `IMA-REFRESH-TOKEN` 静默换取新 `IMA-TOKEN`。"""
        with self._refresh_lock:
            creds = self._creds
            if not creds.refresh_token or not creds.user_id:
                raise ImaAuthError(
                    "IMA 后台会话缺少 refresh_token，无法自动续期；请前往「设置 → 同步与安全」重新扫码授权。",
                    endpoint="auth_login/refresh",
                )
            url = self._url("auth_login/refresh")
            payload = {
                "user_id": creds.user_id,
                "refresh_token": creds.refresh_token,
                "token_type": creds.token_type,
            }
            import requests as _requests

            try:
                resp = self._http.post(
                    url,
                    json=payload,
                    headers=self._build_headers(include_auth=False),
                    timeout=self._timeout,
                )
            except _requests.RequestException as exc:
                raise ImaBackendApiError(f"刷新 IMA 后台会话令牌网络异常: {exc}", endpoint="auth_login/refresh") from exc

            if resp.status_code != 200:
                raise ImaAuthError(
                    f"刷新 IMA 后台会话令牌失败（HTTP {resp.status_code}），请重新扫码授权。",
                    status_code=resp.status_code,
                    endpoint="auth_login/refresh",
                )

            try:
                raw = resp.json()
            except ValueError as exc:
                raise ImaBackendApiError("刷新 IMA 令牌返回非 JSON 响应", endpoint="auth_login/refresh") from exc

            body = _unwrap_payload(raw)
            code = int(body.get("code", 0) or 0)
            new_token = str(body.get("token") or "").strip()
            if code != CODE_SUCCESS or not new_token:
                msg = str(body.get("msg") or body.get("message") or "登录态已过期")
                raise ImaAuthError(
                    f"IMA 后台管理登录态已过期（code={code}: {msg}），请前往「设置 → 同步与安全」重新扫码授权。",
                    api_code=code,
                    endpoint="auth_login/refresh",
                )

            new_refresh = str(body.get("refresh_token") or body.get("refreshToken") or creds.refresh_token).strip()
            updated = creds.with_updated_tokens(token=new_token, refresh_token=new_refresh)
            self._creds = updated
            if self._on_refreshed is not None:
                try:
                    self._on_refreshed(updated)
                except Exception as exc:
                    logger.warning("持久化刷新后的 IMA 后台会话失败: %s", exc)
            logger.info("已静默自动续期 IMA 后台 API 访问令牌 (uid=%s)", creds.masked_uid)
            return updated

    def post_json(self, route: str, payload: Dict[str, Any], *, allow_refresh: bool = True) -> Dict[str, Any]:
        """发送 `/cgi-bin/*` JSON POST 请求，遇到小票过期时自动续期并透明重试一次。"""
        import requests as _requests

        url = self._url(route)
        old_token = self._creds.token
        try:
            resp = self._http.post(
                url,
                json=payload,
                headers=self._build_headers(include_auth=True),
                timeout=self._timeout,
            )
        except _requests.RequestException as exc:
            raise ImaBackendApiError(f"调用 IMA 后台接口 [{route}] 网络异常: {exc}", endpoint=route) from exc

        trpc_ret = str(resp.headers.get("Trpc-Func-Ret") or resp.headers.get("trpc-func-ret") or "").strip()
        if trpc_ret in (str(CODE_TOKEN_EXPIRED), str(CODE_TOKEN_REFRESH_ERROR)) and allow_refresh:
            if self._creds.token == old_token:
                self.refresh_access_token()
            return self.post_json(route, payload, allow_refresh=False)

        if resp.status_code in (401, 403):
            if allow_refresh and self._creds.refresh_token:
                if self._creds.token == old_token:
                    self.refresh_access_token()
                return self.post_json(route, payload, allow_refresh=False)
            raise ImaAuthError(
                f"IMA 后台接口 [{route}] 鉴权被拒绝（HTTP {resp.status_code}），请重新扫码授权。",
                status_code=resp.status_code,
                endpoint=route,
            )

        if resp.status_code != 200:
            raise ImaBackendApiError(
                f"IMA 后台接口 [{route}] 返回异常 HTTP {resp.status_code}: {resp.text[:240]}",
                status_code=resp.status_code,
                endpoint=route,
            )

        try:
            raw_body: Dict[str, Any] = resp.json()
        except ValueError as exc:
            raise ImaBackendApiError(
                f"IMA 后台接口 [{route}] 返回非 JSON 响应: {resp.text[:200]}",
                status_code=resp.status_code,
                endpoint=route,
            ) from exc

        body = _unwrap_payload(raw_body)
        raw_code = body.get("code", body.get("ret", 0))
        code = int(raw_code) if str(raw_code).lstrip("-").isdigit() else -1

        if code in (CODE_TOKEN_EXPIRED, CODE_TOKEN_REFRESH_ERROR) and allow_refresh:
            if self._creds.token == old_token:
                self.refresh_access_token()
            return self.post_json(route, payload, allow_refresh=False)

        if code in (CODE_LOGIN_EXPIRED, CODE_TOKEN_REFRESH_ERROR_V2, CODE_ACCOUNT_INVALID):
            msg = str(body.get("msg") or body.get("message") or "登录已失效")
            raise ImaAuthError(
                f"IMA 后台管理登录态已失效（code={code}: {msg}），请在「设置 → 同步与安全」重新扫码授权。",
                status_code=resp.status_code,
                api_code=code,
                endpoint=route,
            )

        if code != CODE_SUCCESS:
            msg = str(body.get("msg") or body.get("message") or f"未知业务错误 code={code}")
            raise ImaBackendApiError(
                f"IMA 后台接口 [{route}] 返回错误（code={code}）: {msg}",
                status_code=resp.status_code,
                api_code=code,
                endpoint=route,
            )

        return body

    def post_sse(self, route: str, payload: Dict[str, Any], *, allow_refresh: bool = True) -> List[SseEvent]:
        """发送 `/cgi-bin/knowledge_tab_sse/*` 流式请求并解析全部 SSE 事件帧。"""
        import requests as _requests

        url = self._url(route)
        old_token = self._creds.token
        try:
            resp = self._http.post(
                url,
                json=payload,
                headers=self._build_headers(include_auth=True, accept="text/event-stream"),
                timeout=max(self._timeout, 60.0),
                stream=True,
            )
        except _requests.RequestException as exc:
            raise ImaBackendApiError(f"调用 IMA SSE 接口 [{route}] 网络异常: {exc}", endpoint=route) from exc

        try:
            trpc_ret = str(resp.headers.get("Trpc-Func-Ret") or resp.headers.get("trpc-func-ret") or "").strip()
            if trpc_ret in (str(CODE_TOKEN_EXPIRED), str(CODE_TOKEN_REFRESH_ERROR)) and allow_refresh:
                resp.close()
                if self._creds.token == old_token:
                    self.refresh_access_token()
                return self.post_sse(route, payload, allow_refresh=False)

            if trpc_ret in (str(CODE_LOGIN_EXPIRED), str(CODE_TOKEN_REFRESH_ERROR_V2), str(CODE_ACCOUNT_INVALID)):
                raise ImaAuthError(
                    f"IMA 后台管理登录态已过期（Trpc-Func-Ret={trpc_ret}），请重新扫码授权。",
                    status_code=resp.status_code,
                    api_code=trpc_ret,
                    endpoint=route,
                )

            if resp.status_code != 200:
                text_preview = resp.text[:240]
                raise ImaBackendApiError(
                    f"IMA SSE 接口 [{route}] 返回 HTTP {resp.status_code}: {text_preview}",
                    status_code=resp.status_code,
                    endpoint=route,
                )

            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "application/json" in ctype:
                raw_json = _unwrap_payload(resp.json())
                jcode = int(raw_json.get("code", 0) or 0)
                if jcode in (CODE_TOKEN_EXPIRED, CODE_TOKEN_REFRESH_ERROR) and allow_refresh:
                    resp.close()
                    if self._creds.token == old_token:
                        self.refresh_access_token()
                    return self.post_sse(route, payload, allow_refresh=False)
                if jcode != CODE_SUCCESS:
                    raise ImaBackendApiError(
                        f"IMA 接口 [{route}] 返回错误（code={jcode}）: {raw_json.get('msg') or ''}",
                        api_code=jcode,
                        endpoint=route,
                    )
                return [SseEvent(event="COMPLETE", data=json.dumps(raw_json, ensure_ascii=False))]

            raw_lines = [
                line.decode("utf-8", errors="replace") if isinstance(line, bytes) else str(line)
                for line in resp.iter_lines(decode_unicode=False)
            ]
            return parse_sse_events(raw_lines)
        finally:
            resp.close()

    # ------------------------------------------------------------------
    # 知识库查询与 4 类核心写接口封装
    # ------------------------------------------------------------------
    def get_addable_knowledge_base_list(self, *, cursor: str = "", limit: int = 50) -> List[Dict[str, Any]]:
        """获取当前账号下全部可管理知识库的真实 CGI `id` 与 `name`。

        优先调用 `/cgi-bin/knowledge_tab_reader/get_home_page_data` 聚合个人知识库、我创建的知识库、
        我加入的知识库（含分页续拉），并兼容 `get_addable_knowledge_base_list` (`support_types=[1,2,3,4]`)。
        """
        results: List[Dict[str, Any]] = []
        seen_ids: set[str] = set()

        def _collect_item(raw: Any) -> None:
            if not isinstance(raw, dict):
                return
            kid = str(raw.get("id") or raw.get("knowledge_base_id") or "").strip()
            basic = raw.get("basic_info") or raw.get("basicInfo")
            bname = basic.get("name") if isinstance(basic, dict) else ""
            name = str(raw.get("name") or raw.get("title") or bname or "").strip()
            if kid and not kid.startswith("ima_kb_") and kid not in seen_ids:
                seen_ids.add(kid)
                results.append({"id": kid, "name": name})

        try:
            home = self.post_json(
                "knowledge_tab_reader/get_home_page_data",
                {"knowledge_base_id": "", "need_folder_number": False},
            )
            groups = home.get("results")
            if isinstance(groups, list):
                for grp in groups:
                    if not isinstance(grp, dict):
                        continue
                    for kb in grp.get("knowledge_base_list") or grp.get("knowledgeBaseList") or []:
                        _collect_item(kb)
                    # 若某分组超过首屏上限（默认 7 个），继续分页拉取完整分组
                    is_end = bool(grp.get("is_end", grp.get("isEnd", True)))
                    next_cur = str(grp.get("next_cursor") or grp.get("nextCursor") or "")
                    grp_type = grp.get("type")
                    while not is_end and next_cur and grp_type is not None:
                        more = self.post_json(
                            "knowledge_tab_reader/get_knowledge_base_list",
                            {"list": [{"type": grp_type, "cursor": next_cur, "limit": 50}]},
                        )
                        sub_groups = more.get("results") or []
                        if not isinstance(sub_groups, list) or not sub_groups:
                            break
                        sg = sub_groups[0] if isinstance(sub_groups[0], dict) else {}
                        for kb in sg.get("knowledge_base_list") or sg.get("knowledgeBaseList") or []:
                            _collect_item(kb)
                        new_cur = str(sg.get("next_cursor") or sg.get("nextCursor") or "")
                        is_end = bool(sg.get("is_end", sg.get("isEnd", True))) or not new_cur or new_cur == next_cur
                        next_cur = new_cur
            # 兼容直接返回扁平列表的测试桩
            for flat_key in ("addable_knowledge_base_list", "knowledge_base_list", "list"):
                for kb in home.get(flat_key) or []:
                    _collect_item(kb)
        except ImaAuthError:
            raise
        except Exception as exc:
            logger.debug("get_home_page_data 查询异常，回退至 get_addable_knowledge_base_list: %s", exc)

        if not results:
            body = self.post_json(
                "knowledge_tab_reader/get_addable_knowledge_base_list",
                {"cursor": cursor, "limit": limit, "support_types": [1, 2, 3, 4]},
            )
            for flat_key in ("addable_knowledge_base_list", "knowledge_base_list", "list"):
                for kb in body.get(flat_key) or []:
                    _collect_item(kb)

        return results

    def get_knowledge_list(
        self,
        knowledge_base_id: str,
        *,
        folder_id: str = "",
        cursor: str = "",
        limit: int = 50,
    ) -> Dict[str, Any]:
        return self.post_json(
            "knowledge_tab_reader/get_knowledge_list",
            {
                "knowledge_base_id": knowledge_base_id,
                "folder_id": folder_id or knowledge_base_id,
                "cursor": cursor,
                "limit": limit,
            },
        )

    def create_folder(
        self,
        *,
        knowledge_base_id: str,
        parent_folder_id: str = "",
        title: str,
    ) -> str:
        """在指定父目录下创建单级文件夹，返回新文件夹的 `folder_id`（形如 `folder_...`）。"""
        clean_title = str(title or "").strip()
        if not clean_title:
            raise ImaBackendApiError("待创建的文件夹名称不能为空", endpoint="knowledge_tab_writer/create_folder")

        body = self.post_json(
            "knowledge_tab_writer/create_folder",
            {
                "knowledge_base_id": knowledge_base_id,
                "folder_id": parent_folder_id or knowledge_base_id,
                "title": clean_title,
            },
        )
        know = body.get("knowledge")
        if isinstance(know, dict):
            fid = str(know.get("media_id") or know.get("mediaId") or know.get("folder_id") or "").strip()
            if fid:
                return fid
        fid_top = str(body.get("folder_id") or body.get("media_id") or "").strip()
        if fid_top:
            return fid_top
        raise ImaBackendApiError(
            f"创建文件夹 `{clean_title}` 后未在响应中找到 folder_id",
            endpoint="knowledge_tab_writer/create_folder",
        )

    def rename_knowledge(
        self,
        *,
        knowledge_base_id: str,
        parent_folder_id: str = "",
        media_id: str,
        new_title: str,
        media_type: int,
    ) -> Dict[str, Any]:
        """重命名知识库内的文件或文件夹（文件夹 `media_type=99`）。"""
        clean_title = str(new_title or "").strip()
        if not clean_title:
            raise ImaBackendApiError("新名称不能为空", endpoint="knowledge_tab_writer/rename_knowledge")
        if not media_id:
            raise ImaBackendApiError("重命名缺少目标 media_id / folder_id", endpoint="knowledge_tab_writer/rename_knowledge")

        return self.post_json(
            "knowledge_tab_writer/rename_knowledge",
            {
                "knowledge_base_id": knowledge_base_id,
                "folder_id": parent_folder_id or knowledge_base_id,
                "media_id": media_id,
                "title": clean_title,
                "action": RENAME_ACTION_DEFAULT,
                "media_type": int(media_type),
                "is_searching": False,
            },
        )

    def move_knowledge(
        self,
        *,
        src_knowledge_base_id: str,
        dst_knowledge_base_id: str,
        dst_folder_id: str = "",
        media_ids: List[str],
        action: int = MOVE_ACTION_DEFAULT,
    ) -> bool:
        """通过 `/cgi-bin/knowledge_tab_sse/move_knowledge` 跨目录移动一个或多个条目。"""
        if not media_ids:
            return True
        events = self.post_sse(
            "knowledge_tab_sse/move_knowledge",
            {
                "media_ids": list(media_ids),
                "src_knowledge_base_id": src_knowledge_base_id,
                "dst_knowledge_base_id": dst_knowledge_base_id,
                "dst_folder_id": dst_folder_id or dst_knowledge_base_id,
                "action": int(action),
            },
        )
        if not events:
            raise ImaBackendApiError(
                "移动文件 SSE 流未返回任何确认事件",
                endpoint="knowledge_tab_sse/move_knowledge",
            )

        completed = False
        for ev in events:
            ev_name = ev.event.upper()
            if ev_name == "SAMENAME":
                try:
                    conflict_data = json.loads(ev.data) if ev.data else {}
                except ValueError:
                    conflict_data = {}
                tips = conflict_data.get("tips") or "目标目录中已存在同名文件"
                raise ImaBackendApiError(
                    f"移动文件遇到同名冲突：{tips}",
                    endpoint="knowledge_tab_sse/move_knowledge",
                )
            if ev_name == "COMPLETE":
                completed = True
                if ev.data:
                    try:
                        comp = json.loads(ev.data)
                    except ValueError as exc:
                        raise ImaBackendApiError(
                            f"移动文件 COMPLETE 事件 JSON 解析失败: {ev.data[:160]}",
                            endpoint="knowledge_tab_sse/move_knowledge",
                        ) from exc
                    code = int(comp.get("code", comp.get("Code", 0)) or 0)
                    if code != CODE_SUCCESS:
                        msg = comp.get("msg") or comp.get("Msg") or f"code={code}"
                        raise ImaBackendApiError(
                            f"移动文件失败：{msg}",
                            api_code=code,
                            endpoint="knowledge_tab_sse/move_knowledge",
                        )
                    results = comp.get("results") or []
                    if isinstance(results, dict):
                        results = list(results.values())
                    if isinstance(results, list):
                        for item in results:
                            if not isinstance(item, dict):
                                continue
                            rc = item.get("ret_code", item.get("retCode", 0))
                            if rc not in (0, "0", None):
                                raise ImaBackendApiError(
                                    f"移动条目 {item.get('media_id') or media_ids[0]} 失败 (ret_code={rc})",
                                    api_code=rc,
                                    endpoint="knowledge_tab_sse/move_knowledge",
                                )
        if not completed:
            raise ImaBackendApiError(
                "移动文件流中断，未收到 COMPLETE 完成事件",
                endpoint="knowledge_tab_sse/move_knowledge",
            )
        return True

    def delete_knowledge(self, *, knowledge_base_id: str, media_ids: List[str]) -> bool:
        """通过 `/cgi-bin/knowledge_tab_writer/del_knowledge` 删除文件或文件夹（幂等容忍 1330045 已不存在）。"""
        clean_ids = [str(m).strip() for m in media_ids if str(m).strip()]
        if not clean_ids:
            return True

        body = self.post_json(
            "knowledge_tab_writer/del_knowledge",
            {
                "knowledge_base_id": knowledge_base_id,
                "media_ids": clean_ids,
            },
        )
        results = body.get("results")
        if results is None:
            return True

        entries: Iterable[Any] = results.values() if isinstance(results, dict) else results
        failed: List[str] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            rc_raw = entry.get("ret_code", entry.get("retCode", 0))
            rc = int(rc_raw) if str(rc_raw).lstrip("-").isdigit() else -1
            if rc not in (CODE_SUCCESS, CODE_KNOWLEDGE_NOT_EXIST):
                mid = str(entry.get("media_id") or entry.get("mediaId") or "")
                failed.append(f"{mid or 'unknown'}(ret_code={rc})")

        if failed:
            raise ImaBackendApiError(
                f"删除云端条目部分或全部失败: {', '.join(failed)}",
                endpoint="knowledge_tab_writer/del_knowledge",
            )
        return True


class ImaBackendOperator:
    """实现 `ImaDesktopOperatorProtocol` 的独立静默后台 API 操作器。

    无需安装或运行 `ima.copilot.exe`，所有目录与文件管理动作均通过已授权的 IMA 后台 API 静默完成。
    """

    def __init__(
        self,
        *,
        api_client: Optional[ImaBackendApiClient] = None,
        session_loader: Optional[Callable[[], ImaWebSession]] = None,
        session_saver: Optional[Callable[[ImaWebSession], None]] = None,
        kb_id_resolver: Optional[Callable[[str], str]] = None,
    ) -> None:
        self._explicit_client = api_client
        self._session_loader = session_loader or load_web_session
        self._session_saver = session_saver or save_web_session
        self._kb_id_resolver = kb_id_resolver
        self._cached_client: Optional[ImaBackendApiClient] = None
        self._kb_name_cache: Dict[str, str] = {}
        self._openapi_kb_cache: Dict[str, str] = {}
        self._lock = threading.RLock()

    def _get_client(self) -> ImaBackendApiClient:
        if self._explicit_client is not None:
            return self._explicit_client
        with self._lock:
            if self._cached_client is None:
                try:
                    creds = self._session_loader()
                except CredentialError as exc:
                    raise ImaBackendApiError(str(exc)) from exc
                self._cached_client = ImaBackendApiClient(
                    creds,
                    on_session_refreshed=self._session_saver,
                )
            return self._cached_client

    def invalidate(self) -> None:
        with self._lock:
            self._cached_client = None
            self._kb_name_cache.clear()
            self._openapi_kb_cache.clear()

    def check_available(self) -> DesktopOperatorStatus:
        """非侵入式状态检测：检查本机是否已保存 IMA 后台管理授权会话。"""
        if self._explicit_client is not None:
            uid = self._explicit_client.session_credentials.masked_uid
            return DesktopOperatorStatus(
                available=True,
                installed=True,
                running=True,
                message=f"已授权 IMA 后台静默 API（账号 UID：{uid}）",
            )

        status = get_web_session_status()
        if not status.configured:
            return DesktopOperatorStatus(
                available=False,
                installed=True,
                running=False,
                message="尚未授权 IMA 后台管理会话（点击右侧「扫码登录授权」一次即可永久静默同步，无需打开 IMA 客户端）",
            )
        label = f"{status.nick_name} ({status.user_id_masked})" if status.nick_name else f"UID {status.user_id_masked}"
        return DesktopOperatorStatus(
            available=True,
            installed=True,
            running=True,
            message=f"纯后台静默 API 已就绪（已授权账号：{label}，无需运行 IMA 桌面客户端）",
        )

    def test_connection(self) -> Tuple[bool, str]:
        """主动连通性验证：调用后台接口校验会话有效（若小票过期将自动静默续期）。"""
        try:
            client = self._get_client()
            kbs = client.get_addable_knowledge_base_list(limit=50)
            creds = client.session_credentials
            who = creds.nick_name or creds.masked_uid
            return True, f"IMA 后台静默 API 连通正常（账号：{who}，可管理 {len(kbs)} 个知识库，零客户端依赖）"
        except Exception as exc:
            return False, str(exc)

    # ------------------------------------------------------------------
    # ID 解析辅助（关键：OpenAPI `ima_kb_*` 短 ID 自动映射为 CGI 真实内部知识库 ID）
    # ------------------------------------------------------------------
    @staticmethod
    def _is_openapi_masked_kb_id(kb_id: str) -> bool:
        """判断是否为 OpenAPI 返回的外部掩码 ID（形如 `ima_kb_R7S4RelV`）。

        注意：`/cgi-bin/*` 接口仅接受真实内部知识库 ID（如 `7531703492956808` 或 `001a123a34005361`），
        若直接传入 `ima_kb_*` 会触发 `code=51: 参数错误`。
        """
        return str(kb_id or "").strip().startswith("ima_kb_")

    @staticmethod
    def _normalize_folder_id(folder_id: str, cgi_kb_id: str) -> str:
        """将空字符串或遗留的 `ima_kb_*` 根目录标识归一化为真实 CGI 知识库根 ID。"""
        clean = str(folder_id or "").strip()
        if not clean or clean.startswith("ima_kb_"):
            return cgi_kb_id
        return clean

    def _resolve_kb_id(self, kb_name: str, kb_id: str = "") -> str:
        clean_id = str(kb_id or "").strip()
        clean_name = str(kb_name or "").strip()

        # 1. 若传入本身就是非 `ima_kb_*` 的真实 CGI ID，直接使用
        if clean_id and not self._is_openapi_masked_kb_id(clean_id):
            if clean_name:
                self._kb_name_cache[clean_name] = clean_id
            return clean_id

        # 2. 命中 `ima_kb_* -> cgi_id` 或 `kb_name -> cgi_id` 内存缓存
        if clean_id and clean_id in self._openapi_kb_cache:
            return self._openapi_kb_cache[clean_id]
        if clean_name and clean_name in self._kb_name_cache:
            resolved_cached = self._kb_name_cache[clean_name]
            if clean_id:
                self._openapi_kb_cache[clean_id] = resolved_cached
            return resolved_cached

        # 3. 外部注入的自定义 resolver（仅当返回的不是 `ima_kb_*` 时采纳）
        if clean_name and self._kb_id_resolver is not None:
            cand = str(self._kb_id_resolver(clean_name) or "").strip()
            if cand and not self._is_openapi_masked_kb_id(cand):
                self._kb_name_cache[clean_name] = cand
                if clean_id:
                    self._openapi_kb_cache[clean_id] = cand
                return cand

        # 4. 通过 `/cgi-bin/knowledge_tab_reader/get_home_page_data` 拉取账号全部知识库建立名称 -> 真实 CGI ID 映射
        client = self._get_client()
        for item in client.get_addable_knowledge_base_list(limit=100):
            kid = str(item.get("id") or item.get("knowledge_base_id") or "").strip()
            name = str(item.get("name") or item.get("title") or "").strip()
            if kid and not self._is_openapi_masked_kb_id(kid) and name:
                self._kb_name_cache[name] = kid

        if clean_name and clean_name in self._kb_name_cache:
            cgi_id = self._kb_name_cache[clean_name]
            if clean_id:
                self._openapi_kb_cache[clean_id] = cgi_id
            return cgi_id

        raise ImaBackendApiError(
            f"未能在当前后台授权账号下定位知识库「{clean_name or clean_id}」（请确认扫码登录的微信/QQ 与 OpenAPI 为同一 IMA 账号）"
        )

    def _find_child_in_folder(
        self,
        kb_id: str,
        parent_folder_id: str,
        *,
        want_title: str,
        folders_only: bool = False,
    ) -> Optional[str]:
        """在指定父目录下分页查找同名文件夹或文件的 `media_id`（用于重名幂等恢复或兜底定位）。"""
        client = self._get_client()
        cursor = ""
        target = want_title.strip()
        while True:
            body = client.get_knowledge_list(
                kb_id,
                folder_id=parent_folder_id or kb_id,
                cursor=cursor,
                limit=50,
            )
            items = body.get("knowledge_list") or body.get("knowledgeList") or body.get("list") or []
            for it in items:
                if not isinstance(it, dict):
                    continue
                mid = str(it.get("media_id") or it.get("mediaId") or it.get("folder_id") or "").strip()
                mtype = it.get("media_type", it.get("mediaType"))
                is_folder = mtype in (MEDIA_TYPE_FOLDER, str(MEDIA_TYPE_FOLDER)) or mid.startswith("folder_")
                if folders_only and not is_folder:
                    continue
                if not folders_only and is_folder:
                    continue
                title = str(it.get("title") or it.get("name") or "").strip()
                if title == target and mid:
                    return mid
            is_end = bool(body.get("is_end", body.get("isEnd", True)))
            next_cursor = str(body.get("next_cursor") or body.get("nextCursor") or "")
            if is_end or not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor
        return None

    def _resolve_folder_id_for_rel_dir(
        self,
        kb_id: str,
        rel_dir: str,
        folder_ids: Optional[Dict[str, str]] = None,
    ) -> str:
        """解析相对目录对应的 `folder_id`；根目录返回 `kb_id`。"""
        segments = split_rel_dir(rel_dir)
        if not segments:
            return kb_id
        clean_rel = "/".join(segments)
        if folder_ids and folder_ids.get(clean_rel):
            return self._normalize_folder_id(folder_ids[clean_rel], kb_id)

        cur_parent = kb_id
        cur_path = ""
        for seg in segments:
            cur_path = f"{cur_path}/{seg}" if cur_path else seg
            if folder_ids and folder_ids.get(cur_path):
                cur_parent = self._normalize_folder_id(folder_ids[cur_path], kb_id)
                continue
            found = self._find_child_in_folder(kb_id, cur_parent, want_title=seg, folders_only=True)
            if not found:
                raise ImaBackendApiError(f"云端知识库中不存在目录 `{cur_path}`")
            cur_parent = found
            if folder_ids is not None:
                folder_ids[cur_path] = found
        return cur_parent

    # ------------------------------------------------------------------
    # ImaDesktopOperatorProtocol 6 大管理动作纯后台实现
    # ------------------------------------------------------------------
    def ensure_folder_path(
        self,
        kb_name: str,
        rel_dir: str,
        *,
        existing_folder_ids: Optional[Dict[str, str]] = None,
        kb_id: str = "",
    ) -> Dict[str, str]:
        """逐级确保云端存在多级目录 `rel_dir`，直接通过 `/cgi-bin/knowledge_tab_writer/create_folder` 创建缺失层级。"""
        segments = split_rel_dir(rel_dir)
        if not segments:
            return {}

        resolved_kb_id = self._resolve_kb_id(kb_name, kb_id)
        client = self._get_client()
        known: Dict[str, str] = dict(existing_folder_ids or {})
        result: Dict[str, str] = {}
        parent_fid = resolved_kb_id
        cur_path = ""

        for seg in segments:
            cur_path = f"{cur_path}/{seg}" if cur_path else seg
            if known.get(cur_path):
                parent_fid = known[cur_path]
                result[cur_path] = parent_fid
                continue

            # 先查一次父目录是否已有同名子目录（避免并发或云端已有目录时重复创建同名文件夹）
            existing_fid = self._find_child_in_folder(
                resolved_kb_id,
                parent_fid,
                want_title=seg,
                folders_only=True,
            )
            if existing_fid:
                known[cur_path] = existing_fid
                result[cur_path] = existing_fid
                parent_fid = existing_fid
                continue

            logger.info("[%s] 后台静默 API 新建文件夹: %s", kb_name or resolved_kb_id, cur_path)
            new_fid = client.create_folder(
                knowledge_base_id=resolved_kb_id,
                parent_folder_id=parent_fid,
                title=seg,
            )
            known[cur_path] = new_fid
            result[cur_path] = new_fid
            parent_fid = new_fid

        return result

    def rename_item(
        self,
        kb_name: str,
        rel_dir: str,
        *,
        media_id: str = "",
        old_name: str,
        new_name: str,
        folder_ids: Optional[Dict[str, str]] = None,
        kb_id: str = "",
    ) -> bool:
        resolved_kb_id = self._resolve_kb_id(kb_name, kb_id)
        parent_fid = self._resolve_folder_id_for_rel_dir(resolved_kb_id, rel_dir, folder_ids)
        target_mid = str(media_id or "").strip()
        if not target_mid:
            target_mid = self._find_child_in_folder(
                resolved_kb_id,
                parent_fid,
                want_title=old_name,
                folders_only=False,
            ) or ""
        if not target_mid:
            raise ImaBackendApiError(f"未在云端目录 `{rel_dir or '.'}` 中找到待重命名文件 `{old_name}`")

        mtype = guess_ima_media_type(new_name or old_name)
        self._get_client().rename_knowledge(
            knowledge_base_id=resolved_kb_id,
            parent_folder_id=parent_fid,
            media_id=target_mid,
            new_title=new_name,
            media_type=mtype,
        )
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
        kb_id: str = "",
    ) -> bool:
        resolved_kb_id = self._resolve_kb_id(kb_name, kb_id)
        local_map = dict(folder_ids or {})

        if split_rel_dir(dst_rel_dir):
            clean_dst = "/".join(split_rel_dir(dst_rel_dir))
            if not local_map.get(clean_dst):
                created = self.ensure_folder_path(
                    kb_name,
                    clean_dst,
                    existing_folder_ids=local_map,
                    kb_id=resolved_kb_id,
                )
                local_map.update(created)
                if folder_ids is not None:
                    folder_ids.update(created)
            dst_fid = local_map[clean_dst]
        else:
            dst_fid = resolved_kb_id

        target_mid = str(media_id or "").strip()
        if not target_mid:
            src_fid = self._resolve_folder_id_for_rel_dir(resolved_kb_id, src_rel_dir, local_map)
            target_mid = self._find_child_in_folder(
                resolved_kb_id,
                src_fid,
                want_title=item_name,
                folders_only=False,
            ) or ""
        if not target_mid:
            raise ImaBackendApiError(f"未在云端源目录 `{src_rel_dir or '.'}` 中找到待移动文件 `{item_name}`")

        return self._get_client().move_knowledge(
            src_knowledge_base_id=resolved_kb_id,
            dst_knowledge_base_id=resolved_kb_id,
            dst_folder_id=dst_fid,
            media_ids=[target_mid],
        )

    def delete_item(
        self,
        kb_name: str,
        rel_dir: str,
        *,
        media_id: str = "",
        item_name: str,
        folder_ids: Optional[Dict[str, str]] = None,
        kb_id: str = "",
    ) -> bool:
        resolved_kb_id = self._resolve_kb_id(kb_name, kb_id)
        target_mid = str(media_id or "").strip()
        if not target_mid:
            parent_fid = self._resolve_folder_id_for_rel_dir(resolved_kb_id, rel_dir, folder_ids)
            target_mid = self._find_child_in_folder(
                resolved_kb_id,
                parent_fid,
                want_title=item_name,
                folders_only=False,
            ) or ""
        if not target_mid:
            # 幂等安全：若目标已不在云端，视为已删除
            return True

        return self._get_client().delete_knowledge(
            knowledge_base_id=resolved_kb_id,
            media_ids=[target_mid],
        )

    def rename_folder(
        self,
        kb_name: str,
        parent_rel_dir: str,
        *,
        old_name: str,
        new_name: str,
        folder_id: str = "",
        kb_id: str = "",
    ) -> bool:
        resolved_kb_id = self._resolve_kb_id(kb_name, kb_id)
        parent_fid = self._resolve_folder_id_for_rel_dir(resolved_kb_id, parent_rel_dir)
        target_fid = str(folder_id or "").strip()
        if not target_fid:
            target_fid = self._find_child_in_folder(
                resolved_kb_id,
                parent_fid,
                want_title=old_name,
                folders_only=True,
            ) or ""
        if not target_fid:
            raise ImaBackendApiError(f"未在云端目录 `{parent_rel_dir or '.'}` 中找到文件夹 `{old_name}`")
        if not target_fid.startswith("folder_"):
            target_fid = f"folder_{target_fid}"

        self._get_client().rename_knowledge(
            knowledge_base_id=resolved_kb_id,
            parent_folder_id=parent_fid,
            media_id=target_fid,
            new_title=new_name,
            media_type=MEDIA_TYPE_FOLDER,
        )
        return True

    def delete_folder(
        self,
        kb_name: str,
        parent_rel_dir: str,
        *,
        folder_name: str,
        folder_id: str = "",
        kb_id: str = "",
    ) -> bool:
        resolved_kb_id = self._resolve_kb_id(kb_name, kb_id)
        target_fid = str(folder_id or "").strip()
        if not target_fid:
            parent_fid = self._resolve_folder_id_for_rel_dir(resolved_kb_id, parent_rel_dir)
            target_fid = self._find_child_in_folder(
                resolved_kb_id,
                parent_fid,
                want_title=folder_name,
                folders_only=True,
            ) or ""
        if not target_fid:
            return True
        if not target_fid.startswith("folder_"):
            target_fid = f"folder_{target_fid}"

        return self._get_client().delete_knowledge(
            knowledge_base_id=resolved_kb_id,
            media_ids=[target_fid],
        )


# ======================================================================
# 一次性独立窗口微信扫码授权助手（纯 Python 标准库 CDP + 临时隔离目录）
# ======================================================================
def find_chromium_browser_executable() -> Optional[Path]:
    """查找本机系统自带的 Microsoft Edge 或 Google Chrome 路径（用于弹出一次性独立扫码小窗）。"""
    candidates: List[Path] = []
    for env_key in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        base = os.environ.get(env_key, "")
        if not base:
            continue
        root = Path(base)
        candidates.extend(
            [
                root / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                root / "Google" / "Chrome" / "Application" / "chrome.exe",
            ]
        )
    for cmd_name in ("msedge", "chrome"):
        found = shutil.which(cmd_name)
        if found:
            candidates.append(Path(found))

    for p in candidates:
        try:
            if p.is_file():
                return p
        except OSError:
            continue
    return None


def _pick_free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _LocalCdpWebSocket:
    """零第三方依赖的最小 RFC 6455 本地回环 WebSocket 客户端（仅用于连接临时授权窗口 CDP）。"""

    def __init__(self, ws_url: str, *, timeout: float = 5.0) -> None:
        parsed = urllib.parse.urlparse(ws_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        self._sock = socket.create_connection((host, port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(req.encode("ascii"))

        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("CDP WebSocket 握手被意外关闭")
            buf += chunk
        header_bytes, self._leftover = buf.split(b"\r\n\r\n", 1)
        status_line = header_bytes.split(b"\r\n", 1)[0].decode("latin1", errors="replace")
        if "101" not in status_line:
            raise ConnectionError(f"CDP WebSocket 握手失败: {status_line}")
        expected_accept = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        if expected_accept.encode("ascii") not in header_bytes:
            raise ConnectionError("CDP WebSocket Sec-WebSocket-Accept 校验不匹配")
        self._msg_id = 0

    def _recv_exact(self, n: int) -> bytes:
        out = bytearray()
        if self._leftover:
            take = min(n, len(self._leftover))
            out.extend(self._leftover[:take])
            self._leftover = self._leftover[take:]
        while len(out) < n:
            chunk = self._sock.recv(max(4096, n - len(out)))
            if not chunk:
                raise ConnectionError("CDP WebSocket 连接已关闭")
            need = n - len(out)
            out.extend(chunk[:need])
            if len(chunk) > need:
                self._leftover += chunk[need:]
        return bytes(out)

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        mask_key = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _recv_text_message(self) -> str:
        fragments: List[bytes] = []
        while True:
            b1, b2 = self._recv_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                (length,) = struct.unpack("!H", self._recv_exact(2))
            elif length == 127:
                (length,) = struct.unpack("!Q", self._recv_exact(8))
            mask_key = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length)
            if masked:
                payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))

            if opcode == 0x8:  # Close
                raise ConnectionError("授权窗口已关闭")
            if opcode == 0x9:  # Ping -> Pong
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # Pong
                continue
            fragments.append(payload)
            if fin:
                return b"".join(fragments).decode("utf-8", errors="replace")

    def call(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        self._msg_id += 1
        req_id = self._msg_id
        msg = json.dumps({"id": req_id, "method": method, "params": params or {}})
        self._send_frame(0x1, msg.encode("utf-8"))
        while True:
            raw = self._recv_text_message()
            obj = json.loads(raw)
            if obj.get("id") == req_id:
                return obj

    def close(self) -> None:
        try:
            self._send_frame(0x8, b"")
        except Exception:
            pass
        try:
            self._sock.close()
        except Exception:
            pass


_POLL_AUTH_JS = r"""
(() => {
  try {
    const raw = localStorage.getItem('ima-universal-local-storage-accountInfo');
    if (raw) {
      const info = JSON.parse(raw);
      if (info && info.userId && info.token && info.refreshToken) {
        return JSON.stringify(info);
      }
    }
    if (!window.__imasyncLoginTriggered) {
      const qr = document.getElementById('login-qrcode-frame');
      if (!qr) {
        const candidates = Array.from(document.querySelectorAll('button, div, span, a'));
        const loginBtn = candidates.find(el => (el.textContent || '').trim() === '登录' && el.offsetWidth > 0);
        if (loginBtn) {
          window.__imasyncLoginTriggered = true;
          loginBtn.click();
        }
      } else {
        window.__imasyncLoginTriggered = true;
      }
    }
  } catch (e) {}
  return '';
})()
"""


def launch_qr_login_flow(*, timeout_seconds: float = 180.0) -> ImaWebSession:
    """弹出一次性独立扫码小窗登录 `https://ima.qq.com/wikis`，扫码成功后自动提取会话并关闭小窗。

    全程使用新建的临时空目录作为 `--user-data-dir`，不触碰用户日常浏览器数据，结束后自动销毁临时目录。
    """
    browser_exe = find_chromium_browser_executable()
    if browser_exe is None:
        raise ImaBackendApiError(
            "未检测到本机 Microsoft Edge 或 Chrome 浏览器；请使用浏览器打开 https://ima.qq.com 登录后通过「从剪贴板导入会话」配置。"
        )

    port = _pick_free_local_port()
    temp_profile = Path(tempfile.mkdtemp(prefix="imasync_qr_auth_"))
    proc: Optional[subprocess.Popen[bytes]] = None
    ws: Optional[_LocalCdpWebSocket] = None

    try:
        args = [
            str(browser_exe),
            f"--app={IMA_WIKIS_WEB_URL}",
            f"--user-data-dir={temp_profile}",
            f"--remote-debugging-port={port}",
            "--remote-allow-origins=*",
            "--window-size=520,680",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--disable-sync",
        ]
        proc = subprocess.Popen(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        # 1. 等待本地调试端点就绪并定位 ima.qq.com 页面 Target
        ws_url = ""
        boot_deadline = time.time() + 15.0
        while time.time() < boot_deadline:
            if proc.poll() is not None:
                raise ImaBackendApiError("扫码窗口启动后立即退出，请重试或改用剪贴板导入会话。")
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=1.5) as resp:
                    targets = json.loads(resp.read().decode("utf-8", errors="replace"))
                for tgt in targets:
                    if tgt.get("type") == "page" and "ima.qq.com" in str(tgt.get("url") or ""):
                        ws_url = str(tgt.get("webSocketDebuggerUrl") or "")
                        if ws_url:
                            break
                if not ws_url:
                    for tgt in targets:
                        if tgt.get("type") == "page" and tgt.get("webSocketDebuggerUrl"):
                            ws_url = str(tgt["webSocketDebuggerUrl"])
                            break
                if ws_url:
                    break
            except Exception:
                pass
            time.sleep(0.35)

        if not ws_url:
            raise ImaBackendApiError("无法连接扫码登录窗口调试通道，请重试或改用剪贴板导入会话。")

        ws = _LocalCdpWebSocket(ws_url, timeout=5.0)
        scan_deadline = time.time() + max(30.0, float(timeout_seconds))

        # 2. 轮询等待用户完成微信扫码并在页面写入 accountInfo
        while time.time() < scan_deadline:
            if proc.poll() is not None:
                raise ImaBackendApiError("扫码窗口已关闭，未完成后台授权。")
            try:
                res = ws.call(
                    "Runtime.evaluate",
                    {"expression": _POLL_AUTH_JS, "returnByValue": True},
                )
                val = (
                    res.get("result", {})
                    .get("result", {})
                    .get("value", "")
                )
                if isinstance(val, str) and val.strip().startswith("{"):
                    info = json.loads(val)
                    session = ImaWebSession.from_account_info_dict(info)
                    try:
                        ws.call("Browser.close")
                    except Exception:
                        pass
                    return session
            except ConnectionError as exc:
                raise ImaBackendApiError("扫码登录窗口已关闭，授权已取消。") from exc
            except Exception:
                pass
            time.sleep(0.65)

        raise ImaBackendApiError("等待微信扫码超时（超过 3 分钟），请重新点击「扫码登录授权」。")
    finally:
        if ws is not None:
            ws.close()
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        shutil.rmtree(temp_profile, ignore_errors=True)
