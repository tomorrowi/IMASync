"""腾讯云 COS v5 签名直传模块（纯 Python 实现，零重量级 SDK 依赖）。

用于使用 `create_media` 返回的临时 STS 凭证（或预签名 URL）将本地文件原始字节流
安全上传至腾讯云 COS，不对文件内容做任何转码处理。
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import logging
from pathlib import Path
import time
from typing import TYPE_CHECKING, Dict, Optional
from urllib.parse import quote, unquote

if TYPE_CHECKING:
    import requests

from normsync.ima.exceptions import ImaUploadError
from normsync.logging_utils import register_secret

logger = logging.getLogger("normsync.ima.cos")


@dataclass(frozen=True)
class CosUploadParams:
    """COS 上传所需的临时参数。"""

    cos_key: str
    bucket_name: str = ""
    region: str = ""
    secret_id: str = ""
    secret_key: str = ""
    session_token: str = ""
    host: str = ""
    presigned_url: str = ""
    expired_time: int = 0

    def __post_init__(self) -> None:
        # 立即注册临时凭证到日志脱敏集合
        register_secret(self.secret_id)
        register_secret(self.secret_key)
        register_secret(self.session_token)

    def resolved_host(self) -> str:
        """推导目标 COS Bucket 域名。"""
        if self.host:
            return self.host.replace("https://", "").replace("http://", "").rstrip("/")
        if self.bucket_name and self.region:
            return f"{self.bucket_name}.cos.{self.region}.myqcloud.com"
        raise ImaUploadError("create_media 响应缺少 COS host 或 bucket_name/region 信息。")


def build_cos_v5_authorization(
    *,
    method: str,
    uri_path: str,
    headers: Dict[str, str],
    secret_id: str,
    secret_key: str,
    start_time: Optional[int] = None,
    expire_seconds: int = 600,
) -> str:
    """按腾讯云 COS XML API v5 规范计算 Authorization 签名头。"""
    now = int(time.time()) if start_time is None else int(start_time)
    key_time = f"{now};{now + expire_seconds}"

    sign_key = hmac.new(
        secret_key.encode("utf-8"),
        key_time.encode("utf-8"),
        hashlib.sha1,
    ).hexdigest()

    normalized_headers = {k.lower(): str(v).strip() for k, v in headers.items()}
    sorted_keys = sorted(normalized_headers.keys())
    header_list = ";".join(sorted_keys)
    http_headers = "&".join(
        f"{k}={quote(normalized_headers[k], safe='')}" for k in sorted_keys
    )

    decoded_uri = unquote(uri_path)
    if not decoded_uri.startswith("/"):
        decoded_uri = "/" + decoded_uri

    http_string = f"{method.lower()}\n{decoded_uri}\n\n{http_headers}\n"
    sha1_http_string = hashlib.sha1(http_string.encode("utf-8")).hexdigest()
    string_to_sign = f"sha1\n{key_time}\n{sha1_http_string}\n"
    signature = hmac.new(
        sign_key.encode("utf-8"),
        string_to_sign.encode("utf-8"),
        hashlib.sha1,
    ).hexdigest()

    return (
        f"q-sign-algorithm=sha1"
        f"&q-ak={secret_id}"
        f"&q-sign-time={key_time}"
        f"&q-key-time={key_time}"
        f"&q-header-list={header_list}"
        f"&q-url-param-list="
        f"&q-signature={signature}"
    )


def upload_file_to_cos(
    file_path: Path,
    params: CosUploadParams,
    *,
    content_type: str = "application/pdf",
    timeout_seconds: int = 300,
    session: Optional[requests.Session] = None,
) -> Dict[str, str]:
    """将本地文件原样 PUT 到腾讯云 COS，返回响应 ETag 等信息。"""
    if not file_path.is_file():
        raise ImaUploadError(f"待上传文件不存在: {file_path}")

    import requests as _requests

    owned_session = session is None
    http = session or _requests.Session()
    file_size = file_path.stat().st_size

    try:
        # 兼容直接返回预签名 URL 的情况
        if params.presigned_url:
            logger.info("使用预签名 URL 上传文件至 COS（大小: %d 字节）", file_size)
            with file_path.open("rb") as fp:
                resp = http.put(
                    params.presigned_url,
                    data=fp,
                    headers={"Content-Type": content_type, "Content-Length": str(file_size)},
                    timeout=timeout_seconds,
                )
        else:
            if not params.secret_id or not params.secret_key or not params.cos_key:
                raise ImaUploadError("缺少 COS 临时签名凭证（secret_id / secret_key / cos_key）。")

            host = params.resolved_host()
            raw_path = "/" + params.cos_key.lstrip("/")
            encoded_path = quote(raw_path, safe="/")
            url = f"https://{host}{encoded_path}"

            sign_headers: Dict[str, str] = {
                "host": host,
                "content-type": content_type,
                "content-length": str(file_size),
            }
            if params.session_token:
                sign_headers["x-cos-security-token"] = params.session_token

            authorization = build_cos_v5_authorization(
                method="PUT",
                uri_path=raw_path,
                headers=sign_headers,
                secret_id=params.secret_id,
                secret_key=params.secret_key,
            )

            req_headers = {
                "Host": host,
                "Content-Type": content_type,
                "Content-Length": str(file_size),
                "Authorization": authorization,
            }
            if params.session_token:
                req_headers["x-cos-security-token"] = params.session_token

            logger.info("正在直传文件至 COS: %s（大小: %d 字节）", host, file_size)
            with file_path.open("rb") as fp:
                resp = http.put(
                    url,
                    data=fp,
                    headers=req_headers,
                    timeout=timeout_seconds,
                )
    except _requests.RequestException as exc:
        raise ImaUploadError(f"COS 上传网络异常: {exc}", endpoint="COS PUT") from exc
    finally:
        if owned_session:
            http.close()

    if resp.status_code not in (200, 201, 204):
        snippet = (resp.text or "")[:300]
        raise ImaUploadError(
            f"COS 上传失败（HTTP {resp.status_code}）: {snippet}",
            status_code=resp.status_code,
            endpoint="COS PUT",
        )

    etag = resp.headers.get("ETag", "").strip('"')
    logger.info("COS 上传成功（HTTP %d, ETag=%s）", resp.status_code, etag or "N/A")
    return {"status_code": str(resp.status_code), "etag": etag}
