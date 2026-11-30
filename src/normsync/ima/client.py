"""腾讯 IMA Knowledge Base OpenAPI (`/openapi/wiki/v1`) 客户端封装。

仅封装官方开放生态中已公开的 Knowledge Base 读写查询端点，
绝不调用客户端内部私有接口或窃取 Cookie。
"""

from __future__ import annotations

import logging
import mimetypes
from pathlib import Path
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional

if TYPE_CHECKING:
    import requests

from normsync.config import ImaApiConfig
from normsync.credentials import ImaCredentials
from normsync.ima.cos_uploader import CosUploadParams, upload_file_to_cos
from normsync.ima.exceptions import (
    ImaApiError,
    ImaAuthError,
    ImaUnsupportedFileError,
    ImaUploadError,
)

logger = logging.getLogger("normsync.ima.client")

# IMA OpenAPI 支持的文件类型映射：(media_type, 最大允许字节数, 中文类型说明)
# 基于官方 preflight-check 与 OpenAPI 生态核实规范：
# PDF / Word / PPT 上限 200 MB；Excel / Markdown / TXT 上限 10 MB；图片上限 20 MB
MEDIA_TYPE_PDF = 1
_MB = 1024 * 1024

SUPPORTED_FILE_SPECS: Dict[str, tuple[int, int, str]] = {
    ".pdf": (1, 200 * _MB, "PDF 文档"),
    ".doc": (3, 200 * _MB, "Word 文档"),
    ".docx": (3, 200 * _MB, "Word 文档"),
    ".ppt": (4, 200 * _MB, "PPT 演示文稿"),
    ".pptx": (4, 200 * _MB, "PPT 演示文稿"),
    ".xls": (5, 10 * _MB, "Excel 表格"),
    ".xlsx": (5, 10 * _MB, "Excel 表格"),
    ".csv": (5, 10 * _MB, "CSV 表格"),
    ".md": (7, 10 * _MB, "Markdown 文档"),
    ".markdown": (7, 10 * _MB, "Markdown 文档"),
    ".txt": (13, 10 * _MB, "纯文本"),
    ".png": (9, 20 * _MB, "图片"),
    ".jpg": (9, 20 * _MB, "图片"),
    ".jpeg": (9, 20 * _MB, "图片"),
    ".webp": (9, 20 * _MB, "图片"),
}


def preflight_check_file(file_path: Path, *, file_size: Optional[int] = None) -> int:
    """上传前本地预检：校验格式是否受 IMA 支持及体积是否超限，返回正确的 media_type。

    不通过时抛出 ImaUnsupportedFileError，避免无效调用 create_media 或浪费带宽上传大文件至 COS。
    """
    ext = file_path.suffix.lower()
    spec = SUPPORTED_FILE_SPECS.get(ext)
    if spec is None:
        hint = "（CAD 图纸建议先导出为 PDF 或图片再同步）" if ext in (".dwg", ".dxf") else ""
        raise ImaUnsupportedFileError(
            f"格式 `{ext or '无扩展名'}` 不受腾讯 IMA 知识库支持，已跳过上传{hint}"
        )

    media_type, max_bytes, type_label = spec
    size = file_size if file_size is not None else file_path.stat().st_size
    if size <= 0:
        raise ImaUnsupportedFileError(f"文件 `{file_path.name}` 为空文件（0 字节），已跳过上传")
    if size > max_bytes:
        actual_mb = size / _MB
        limit_mb = max_bytes / _MB
        raise ImaUnsupportedFileError(
            f"{type_label}体积超限：{actual_mb:.1f} MB > IMA 上限 {limit_mb:.0f} MB"
            "（建议压缩图片/拆分文件或导出精简 PDF 后再同步）"
        )
    return media_type


def _guess_content_type(file_path: Path) -> str:
    guessed, _ = mimetypes.guess_type(str(file_path))
    if guessed:
        return guessed
    if file_path.suffix.lower() == ".pdf":
        return "application/pdf"
    return "application/octet-stream"


def _extract_nested(data: Dict[str, Any], *candidate_keys: str) -> Any:
    """从顶层或常见嵌套容器（data / cos_credential / upload_info）中安全提取字段。"""
    containers: List[Dict[str, Any]] = [data]
    for sub in ("data", "result", "cos_credential", "cos_info", "upload_info", "credential"):
        val = data.get(sub)
        if isinstance(val, dict):
            containers.append(val)
            # 再向下探一层（如 data.cos_credential）
            for inner in ("cos_credential", "cos_info", "upload_info", "credential", "file_info"):
                inner_val = val.get(inner)
                if isinstance(inner_val, dict):
                    containers.append(inner_val)

    for container in containers:
        for key in candidate_keys:
            if key in container and container[key] not in (None, ""):
                return container[key]
    return None


class ImaOpenApiClient:
    """腾讯 IMA 知识库 OpenAPI 客户端。"""

    def __init__(
        self,
        credentials: ImaCredentials,
        config: Optional[ImaApiConfig] = None,
        session: Optional[requests.Session] = None,
    ) -> None:
        self._credentials = credentials
        self._config = config or ImaApiConfig()
        if session is None:
            import requests as _requests

            self._session = _requests.Session()
        else:
            self._session = session

    def _build_headers(self) -> Dict[str, str]:
        return {
            "ima-openapi-clientid": self._credentials.client_id,
            "ima-openapi-apikey": self._credentials.api_key,
            "ima-openapi-ctx": self._config.openapi_ctx,
            "Content-Type": "application/json",
        }

    def _post(self, action: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """发送带有限重试与明确错误分类的 OpenAPI POST 请求。"""
        import requests as _requests

        url = self._config.endpoint(action)
        last_exc: Optional[Exception] = None

        for attempt in range(1, self._config.max_retries + 1):
            try:
                resp = self._session.post(
                    url,
                    json=payload,
                    headers=self._build_headers(),
                    timeout=self._config.timeout_seconds,
                )
            except _requests.RequestException as exc:
                last_exc = exc
                logger.warning(
                    "调用 %s 网络异常（第 %d/%d 次）: %s",
                    action,
                    attempt,
                    self._config.max_retries,
                    exc,
                )
                if attempt < self._config.max_retries:
                    time.sleep(self._config.backoff_seconds * attempt)
                    continue
                raise ImaApiError(
                    f"调用 IMA API [{action}] 网络失败: {exc}",
                    endpoint=action,
                ) from exc

            if resp.status_code in (401, 403):
                raise ImaAuthError(
                    f"IMA OpenAPI 鉴权失败（HTTP {resp.status_code}）。"
                    "请检查 Client ID / API Key 是否正确或已过期（可前往 https://ima.qq.com/agent-interface 核对）。",
                    status_code=resp.status_code,
                    endpoint=action,
                )

            if resp.status_code >= 500 and attempt < self._config.max_retries:
                logger.warning(
                    "IMA 服务暂时异常（HTTP %d，第 %d/%d 次），将重试",
                    resp.status_code,
                    attempt,
                    self._config.max_retries,
                )
                time.sleep(self._config.backoff_seconds * attempt)
                continue

            if resp.status_code != 200:
                raise ImaApiError(
                    f"IMA API [{action}] 返回异常 HTTP {resp.status_code}: {resp.text[:300]}",
                    status_code=resp.status_code,
                    endpoint=action,
                )

            try:
                body: Dict[str, Any] = resp.json()
            except ValueError as exc:
                raise ImaApiError(
                    f"IMA API [{action}] 返回非 JSON 响应: {resp.text[:200]}",
                    status_code=resp.status_code,
                    endpoint=action,
                ) from exc

            # 常见业务错误码校验（code / ret / err_code 非 0 时提示）
            code = body.get("code", body.get("ret", body.get("err_code", 0)))
            if code not in (0, "0", None):
                msg = body.get("msg") or body.get("message") or body.get("err_msg") or "未知业务错误"
                if str(code) in ("200002", "401", "403") or "auth" in str(msg).lower():
                    raise ImaAuthError(
                        f"IMA API [{action}] 鉴权失败（code={code}）: {msg}",
                        status_code=resp.status_code,
                        api_code=code,
                        endpoint=action,
                    )
                raise ImaApiError(
                    f"IMA API [{action}] 返回业务错误（code={code}）: {msg}",
                    status_code=resp.status_code,
                    api_code=code,
                    endpoint=action,
                )

            return body

        raise ImaApiError(f"IMA API [{action}] 请求失败: {last_exc}", endpoint=action)

    # ------------------------------------------------------------------
    # 查询类接口
    # ------------------------------------------------------------------
    def get_addable_knowledge_base_list(
        self,
        *,
        cursor: str = "",
        limit: int = 50,
    ) -> Dict[str, Any]:
        """获取当前账号有写入权限的知识库列表。"""
        logger.info("查询可添加的知识库列表 (limit=%d)", limit)
        return self._post(
            "get_addable_knowledge_base_list",
            {"cursor": cursor, "limit": limit},
        )

    def search_knowledge_base(
        self,
        *,
        query: str = "",
        cursor: str = "",
        limit: int = 20,
    ) -> Dict[str, Any]:
        """按名称搜索知识库（空 query 可用于连通性检查与列举）。"""
        logger.info("搜索知识库 (query=%r, limit=%d)", query, limit)
        return self._post(
            "search_knowledge_base",
            {"query": query, "cursor": cursor, "limit": limit},
        )

    def get_knowledge_base(self, knowledge_base_id: str) -> Dict[str, Any]:
        """获取指定知识库详情。"""
        return self._post("get_knowledge_base", {"knowledge_base_id": knowledge_base_id})

    def get_knowledge_list(
        self,
        knowledge_base_id: str,
        *,
        folder_id: str = "",
        cursor: str = "",
        limit: int = 50,
    ) -> Dict[str, Any]:
        """分页浏览指定知识库或指定文件夹下的条目。"""
        logger.info(
            "查询知识库内容列表 (kb_id=%s..., folder_id=%r)",
            knowledge_base_id[:8],
            folder_id,
        )
        return self._post(
            "get_knowledge_list",
            {
                "knowledge_base_id": knowledge_base_id,
                "folder_id": folder_id,
                "cursor": cursor,
                "limit": limit,
            },
        )

    def get_media_info(self, media_id: str) -> Dict[str, Any]:
        """查询单个媒体/文件条目的详情（用于核实上传及解析状态字段）。"""
        logger.info("查询媒体详情 (media_id=%s)", media_id)
        return self._post("get_media_info", {"media_id": media_id})

    def list_all_knowledge_items(
        self,
        knowledge_base_id: str,
        *,
        recursive: bool = True,
        page_limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """分页拉取知识库内全部条目（含子目录递归，兼容实测 `data.knowledge_list` 结构）。

        返回的每个条目会附加 `remote_rel_dir`（相对目录路径）与 `is_folder` 标记。
        """
        results: List[Dict[str, Any]] = []
        visited_folders: set[str] = set()
        # 队列元素：(folder_id, rel_dir)
        queue: List[tuple[str, str]] = [("", "")]

        while queue:
            folder_id, rel_dir = queue.pop(0)
            visit_key = folder_id or "__ROOT__"
            if visit_key in visited_folders:
                continue
            visited_folders.add(visit_key)

            cursor = ""
            while True:
                resp = self.get_knowledge_list(
                    knowledge_base_id,
                    folder_id=folder_id,
                    cursor=cursor,
                    limit=page_limit,
                )
                data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
                items = data.get("knowledge_list") or data.get("list") or []
                for raw in items:
                    if not isinstance(raw, dict):
                        continue
                    item = dict(raw)
                    title = str(item.get("title") or item.get("name") or "").strip()
                    # 判断是否为文件夹：
                    # 1) 实测 IMA OpenAPI 真实返回格式：media_type == 99 且 media_id 形如 "folder_7532417162172793"
                    # 2) 兼容旧版/Mock 格式：含 folder_id 且无 media_id，或 item_type == "folder"
                    sub_folder_id = str(item.get("folder_id") or "")
                    media_id = str(item.get("media_id") or "")
                    raw_media_type = item.get("media_type")
                    is_folder = (
                        raw_media_type in (99, "99")
                        or media_id.startswith("folder_")
                        or bool(sub_folder_id and not media_id)
                        or str(item.get("item_type", "")).lower() == "folder"
                    )
                    if is_folder and not sub_folder_id and media_id:
                        sub_folder_id = media_id
                    if is_folder and sub_folder_id:
                        item["folder_id"] = sub_folder_id

                    item["remote_rel_dir"] = rel_dir
                    item["is_folder"] = is_folder
                    item["normalized_title"] = title
                    results.append(item)

                    if recursive and is_folder and sub_folder_id:
                        child_dir = f"{rel_dir}/{title}".strip("/") if title else rel_dir
                        queue.append((sub_folder_id, child_dir))

                is_end = bool(data.get("is_end", True))
                next_cursor = str(data.get("next_cursor") or "")
                if is_end or not next_cursor or next_cursor == cursor:
                    break
                cursor = next_cursor

        return results

    def check_repeated_names(
        self,
        knowledge_base_id: str,
        file_names: List[str],
        *,
        folder_id: str = "",
    ) -> Dict[str, Any]:
        """探测重名检测接口（属待实测接口，失败时由上层优雅降级）。"""
        return self._post(
            "check_repeated_names",
            {
                "knowledge_base_id": knowledge_base_id,
                "folder_id": folder_id,
                "names": file_names,
            },
        )

    # ------------------------------------------------------------------
    # 文件上传三步链路：create_media -> COS PUT -> add_knowledge
    # ------------------------------------------------------------------
    def create_media(
        self,
        *,
        knowledge_base_id: str,
        file_name: str,
        file_size: int,
        content_type: str,
        folder_id: str = "",
    ) -> Dict[str, Any]:
        """步骤 1：向 IMA 申请 media_id 与腾讯云 COS 临时上传凭证。"""
        payload: Dict[str, Any] = {
            "knowledge_base_id": knowledge_base_id,
            "file_name": file_name,
            "file_size": file_size,
            "content_type": content_type,
        }
        if folder_id:
            payload["folder_id"] = folder_id
        logger.info("调用 create_media 申请上传凭证: %s (%d 字节)", file_name, file_size)
        return self._post("create_media", payload)

    def add_knowledge(
        self,
        *,
        knowledge_base_id: str,
        media_id: str,
        file_name: str,
        file_size: int,
        cos_key: str,
        folder_id: str = "",
        media_type: int = MEDIA_TYPE_PDF,
    ) -> Dict[str, Any]:
        """步骤 3：将已上传至 COS 的媒体文件绑定到指定知识库/目录。"""
        payload: Dict[str, Any] = {
            "knowledge_base_id": knowledge_base_id,
            "media_id": media_id,
            "folder_id": folder_id,
            "media_type": media_type,
            "file_info": {
                "cos_key": cos_key,
                "file_name": file_name,
                "file_size": file_size,
            },
        }
        logger.info("调用 add_knowledge 绑定文件入库: %s (media_id=%s)", file_name, media_id)
        return self._post("add_knowledge", payload)

    def upload_file(
        self,
        file_path: Path,
        *,
        knowledge_base_id: str,
        folder_id: str = "",
        media_type: Optional[int] = None,
    ) -> Dict[str, Any]:
        """执行本地预检 + 完整三步上传流程，并返回各步骤的原始结果字典供验证与审计。"""
        resolved = file_path.resolve()
        if not resolved.is_file():
            raise ImaUploadError(f"本地文件不存在: {resolved}")

        file_name = resolved.name
        file_size = resolved.stat().st_size
        resolved_media_type = (
            media_type if media_type is not None else preflight_check_file(resolved, file_size=file_size)
        )
        content_type = _guess_content_type(resolved)

        # 1. 申请上传凭证
        create_resp = self.create_media(
            knowledge_base_id=knowledge_base_id,
            file_name=file_name,
            file_size=file_size,
            content_type=content_type,
            folder_id=folder_id,
        )

        media_id = _extract_nested(create_resp, "media_id", "id")
        cos_key = _extract_nested(create_resp, "cos_key", "key", "object_key")
        if not media_id:
            raise ImaUploadError(
                "create_media 响应中未找到 media_id，请检查接口返回结构。"
            )

        cos_params = CosUploadParams(
            cos_key=str(cos_key or ""),
            bucket_name=str(_extract_nested(create_resp, "bucket_name", "bucket") or ""),
            region=str(_extract_nested(create_resp, "region") or ""),
            secret_id=str(_extract_nested(create_resp, "secret_id", "tmp_secret_id", "tmpSecretId") or ""),
            secret_key=str(_extract_nested(create_resp, "secret_key", "tmp_secret_key", "tmpSecretKey") or ""),
            session_token=str(_extract_nested(create_resp, "token", "session_token", "sessionToken") or ""),
            host=str(_extract_nested(create_resp, "host", "cos_host") or ""),
            presigned_url=str(_extract_nested(create_resp, "upload_url", "presigned_url", "cos_url") or ""),
        )

        # 2. 直传文件到腾讯云 COS
        cos_result = upload_file_to_cos(
            resolved,
            cos_params,
            content_type=content_type,
            timeout_seconds=self._config.upload_timeout_seconds,
            session=self._session,
        )

        # 3. 绑定入库
        add_resp = self.add_knowledge(
            knowledge_base_id=knowledge_base_id,
            media_id=str(media_id),
            file_name=file_name,
            file_size=file_size,
            cos_key=cos_params.cos_key,
            folder_id=folder_id,
            media_type=resolved_media_type,
        )

        return {
            "media_id": str(media_id),
            "cos_key": cos_params.cos_key,
            "create_media_response": create_resp,
            "cos_upload_result": cos_result,
            "add_knowledge_response": add_resp,
        }
