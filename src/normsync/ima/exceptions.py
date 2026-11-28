"""IMA OpenAPI 异常体系定义。"""

from __future__ import annotations

from typing import Any, Optional


class ImaApiError(RuntimeError):
    """IMA OpenAPI 调用失败时抛出的基础异常。"""

    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        api_code: Any = None,
        endpoint: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.api_code = api_code
        self.endpoint = endpoint


class ImaAuthError(ImaApiError):
    """鉴权失败（Client ID / API Key 无效、过期或含非法字符）时抛出。"""


class ImaUploadError(ImaApiError):
    """文件申请上传凭证、COS 直传或入库绑定失败时抛出。"""


class ImaUnsupportedFileError(ImaUploadError):
    """本地预检发现文件格式不受 IMA 支持或体积超出平台上限时抛出（不可通过重试解决）。"""
