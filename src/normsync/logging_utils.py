"""自动脱敏日志模块。

保证所有控制台与文件日志均不会输出 API Key、Client ID、COS 临时密钥或签名令牌。
"""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import re
import sys
import threading
from typing import Any, Set

from normsync.config import default_log_file

_SECRET_LOCK = threading.Lock()
_REGISTERED_SECRETS: Set[str] = set()

# 匹配常见敏感键值（JSON / Header / Key=Value 形式）
_SENSITIVE_FIELD_PATTERN = re.compile(
    r"(?i)"
    r"([\"']?(?:ima-openapi-apikey|ima-openapi-clientid|x-ima-cookie|ima-token|ima-refresh-token|"
    r"refresh[_-]?token|api[_-]?key|client[_-]?id|"
    r"secret[_-]?key|secret[_-]?id|tmp[_-]?secret[_-]?key|tmp[_-]?secret[_-]?id|"
    r"session[_-]?token|x-cos-security-token|authorization|token)[\"']?"
    r"\s*[:=]\s*[\"']?)([^\"',\r\n\}\]]+)"
)

_SENSITIVE_DICT_KEYS = {
    "ima-openapi-apikey",
    "ima-openapi-clientid",
    "x-ima-cookie",
    "ima-token",
    "ima-refresh-token",
    "refresh_token",
    "refreshtoken",
    "apikey",
    "api_key",
    "client_id",
    "clientid",
    "secret_key",
    "secretkey",
    "secret_id",
    "secretid",
    "tmp_secret_key",
    "tmp_secret_id",
    "session_token",
    "token",
    "x-cos-security-token",
    "authorization",
}


def register_secret(secret: str) -> None:
    """将动态获取的敏感字符串注册到脱敏集合（忽略过短字符串避免误伤）。"""
    clean = (secret or "").strip()
    if len(clean) >= 6:
        with _SECRET_LOCK:
            _REGISTERED_SECRETS.add(clean)


def redact_text(text: str) -> str:
    """对任意文本执行敏感字段正则脱敏与已知密钥精确脱敏。"""
    if not text:
        return text

    masked = _SENSITIVE_FIELD_PATTERN.sub(r"\1***REDACTED***", text)
    with _SECRET_LOCK:
        secrets = sorted(_REGISTERED_SECRETS, key=len, reverse=True)
    for secret in secrets:
        if secret in masked:
            masked = masked.replace(secret, "***REDACTED***")
    return masked


def redact_structure(data: Any) -> Any:
    """递归脱敏字典/列表结构，用于安全落盘 API 探测报告或调试日志。"""
    if isinstance(data, dict):
        result = {}
        for key, value in data.items():
            if str(key).lower() in _SENSITIVE_DICT_KEYS:
                result[key] = "***REDACTED***"
            else:
                result[key] = redact_structure(value)
        return result
    if isinstance(data, list):
        return [redact_structure(item) for item in data]
    if isinstance(data, str):
        return redact_text(data)
    return data


class RedactingFilter(logging.Filter):
    """日志过滤器：在日志格式化后统一脱敏消息体。"""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        record.msg = redact_text(rendered)
        record.args = ()
        return True


def setup_logging(
    level: int = logging.INFO,
    log_path: Path | None = None,
) -> logging.Logger:
    """初始化带脱敏过滤器的项目主日志器。"""
    logger = logging.getLogger("normsync")
    logger.setLevel(level)
    if logger.handlers:
        return logger

    formatter = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    redactor = RedactingFilter()

    if sys.stderr is not None:
        console_handler = logging.StreamHandler()
        console_handler.setLevel(level)
        console_handler.setFormatter(formatter)
        console_handler.addFilter(redactor)
        logger.addHandler(console_handler)

    target_log = log_path or default_log_file()
    target_log.parent.mkdir(parents=True, exist_ok=True)
    file_handler = RotatingFileHandler(
        target_log,
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setLevel(level)
    file_handler.setFormatter(formatter)
    file_handler.addFilter(redactor)
    logger.addHandler(file_handler)

    return logger
