"""基于 Windows Credential Manager 的安全凭证管理模块。

所有 IMA OpenAPI 凭证（Client ID / API Key）均通过 keyring 读写本机系统凭据库，
严禁写入代码、配置文件、环境变量文件或日志。
"""

from __future__ import annotations

from dataclasses import dataclass
import getpass
import json
import os
from pathlib import Path
import re
from typing import Mapping, Optional, Tuple

import keyring
from keyring.errors import KeyringError

from normsync.config import (
    KEYRING_API_KEY_KEY,
    KEYRING_CLIENT_ID_KEY,
    KEYRING_SERVICE_NAME,
)
from normsync.logging_utils import register_secret


@dataclass(frozen=True)
class ImaCredentials:
    """IMA OpenAPI 鉴权凭证对象。"""

    client_id: str
    api_key: str

    def __post_init__(self) -> None:
        # 自动注册到全局日志脱敏器，防止任何异常栈或调试日志意外打印明文
        register_secret(self.client_id)
        register_secret(self.api_key)

    def __repr__(self) -> str:
        return "ImaCredentials(client_id='***REDACTED***', api_key='***REDACTED***')"


@dataclass(frozen=True)
class CredentialStatus:
    """本机 Windows 凭据管理器中 IMA 凭证的配置状态（仅含脱敏预览，绝不暴露明文）。"""

    configured: bool
    client_id_masked: str = ""
    api_key_masked: str = ""


@dataclass(frozen=True)
class LocalCredentialCandidate:
    """从本机官方 IMA 生态标准位置（~/.config/ima 或环境变量）探测到的凭证候选项。"""

    source: str        # "config_dir" | "env"
    source_label: str  # 面向用户展示的来源说明
    client_id: str
    api_key: str

    def __post_init__(self) -> None:
        register_secret(self.client_id)
        register_secret(self.api_key)

    def __repr__(self) -> str:
        return f"LocalCredentialCandidate(source={self.source!r}, client_id='***REDACTED***', api_key='***REDACTED***')"


class CredentialError(RuntimeError):
    """凭证缺失、格式异常或系统凭据库访问失败时抛出。"""


def _strip_bom_and_whitespace(value: str) -> str:
    """去除可能由 Windows 剪贴板/文本编辑器引入的 UTF-8 BOM 与首尾空白。"""
    return value.lstrip("\ufeff").strip()


def mask_secret(value: str) -> str:
    """生成可安全展示在界面上的脱敏预览字符串。"""
    cleaned = _strip_bom_and_whitespace(value)
    if not cleaned:
        return ""
    if len(cleaned) <= 6:
        return "•" * len(cleaned)
    if len(cleaned) <= 12:
        return f"{cleaned[:2]}••••{cleaned[-2:]}"
    return f"{cleaned[:4]}••••{cleaned[-4:]}"


def save_credentials(
    client_id: str,
    api_key: str,
    service_name: str = KEYRING_SERVICE_NAME,
) -> None:
    """将 Client ID 和 API Key 安全保存到 Windows 凭据管理器。"""
    clean_client_id = _strip_bom_and_whitespace(client_id)
    clean_api_key = _strip_bom_and_whitespace(api_key)
    if not clean_client_id or not clean_api_key:
        raise CredentialError("Client ID 和 API Key 均不能为空。")

    try:
        keyring.set_password(service_name, KEYRING_CLIENT_ID_KEY, clean_client_id)
        keyring.set_password(service_name, KEYRING_API_KEY_KEY, clean_api_key)
    except (KeyringError, Exception) as exc:
        raise CredentialError(f"无法写入 Windows 凭据管理器: {exc}") from exc

    register_secret(clean_client_id)
    register_secret(clean_api_key)


def load_credentials(service_name: str = KEYRING_SERVICE_NAME) -> ImaCredentials:
    """从 Windows 凭据管理器加载凭证；若缺失则给出明确提示。"""
    try:
        client_id: Optional[str] = keyring.get_password(service_name, KEYRING_CLIENT_ID_KEY)
        api_key: Optional[str] = keyring.get_password(service_name, KEYRING_API_KEY_KEY)
    except (KeyringError, Exception) as exc:
        raise CredentialError(f"无法读取 Windows 凭据管理器: {exc}") from exc

    if not client_id or not api_key:
        raise CredentialError(
            "未在本机 Windows 凭据管理器中找到 IMA OpenAPI 凭证。"
            "请前往「设置 → IMA 凭证」完成配置，或运行 `python -m normsync.mvp_cli setup-credentials`。"
        )

    return ImaCredentials(
        client_id=_strip_bom_and_whitespace(client_id),
        api_key=_strip_bom_and_whitespace(api_key),
    )


def get_credential_status(service_name: str = KEYRING_SERVICE_NAME) -> CredentialStatus:
    """安全查询本机是否已配置 IMA OpenAPI 凭证，仅返回脱敏摘要。"""
    try:
        client_id = keyring.get_password(service_name, KEYRING_CLIENT_ID_KEY) or ""
        api_key = keyring.get_password(service_name, KEYRING_API_KEY_KEY) or ""
    except Exception:
        return CredentialStatus(configured=False)

    clean_cid = _strip_bom_and_whitespace(client_id)
    clean_key = _strip_bom_and_whitespace(api_key)
    if not clean_cid or not clean_key:
        return CredentialStatus(configured=False)
    register_secret(clean_cid)
    register_secret(clean_key)
    return CredentialStatus(
        configured=True,
        client_id_masked=mask_secret(clean_cid),
        api_key_masked=mask_secret(clean_key),
    )


def delete_credentials(service_name: str = KEYRING_SERVICE_NAME) -> None:
    """清除本机 Windows 凭据管理器中保存的 IMA Sync 凭证。"""
    for key in (KEYRING_CLIENT_ID_KEY, KEYRING_API_KEY_KEY):
        try:
            keyring.delete_password(service_name, key)
        except keyring.errors.PasswordDeleteError:
            pass
        except (KeyringError, Exception) as exc:
            raise CredentialError(f"清除凭据失败: {exc}") from exc


def discover_local_ima_credentials(
    *,
    config_dir: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[LocalCredentialCandidate]:
    """探测本机官方 IMA 生态（ima-skills / Claw 等）已保存的标准凭证位置。

    按官方规范依次检查：
    1. ~/.config/ima/client_id 与 ~/.config/ima/api_key
    2. 环境变量 IMA_OPENAPI_CLIENTID 与 IMA_OPENAPI_APIKEY
    """
    cfg_dir = config_dir if config_dir is not None else (Path.home() / ".config" / "ima")
    cid_file = cfg_dir / "client_id"
    key_file = cfg_dir / "api_key"
    try:
        if cid_file.is_file() and key_file.is_file():
            cid = _strip_bom_and_whitespace(cid_file.read_text(encoding="utf-8-sig"))
            key = _strip_bom_and_whitespace(key_file.read_text(encoding="utf-8-sig"))
            if cid and key:
                return LocalCredentialCandidate(
                    source="config_dir",
                    source_label=str(cfg_dir),
                    client_id=cid,
                    api_key=key,
                )
    except OSError:
        pass

    env_map = env if env is not None else os.environ
    env_cid = _strip_bom_and_whitespace(str(env_map.get("IMA_OPENAPI_CLIENTID") or ""))
    env_key = _strip_bom_and_whitespace(str(env_map.get("IMA_OPENAPI_APIKEY") or ""))
    if env_cid and env_key:
        return LocalCredentialCandidate(
            source="env",
            source_label="系统环境变量 (IMA_OPENAPI_*)",
            client_id=env_cid,
            api_key=env_key,
        )

    return None


_CLIENT_ID_KEYS = {
    "client_id",
    "client-id",
    "clientid",
    "client id",
    "ima-openapi-clientid",
    "ima_openapi_clientid",
    "ima_client_id",
}
_API_KEY_KEYS = {
    "api_key",
    "api-key",
    "apikey",
    "api key",
    "ima-openapi-apikey",
    "ima_openapi_apikey",
    "ima_api_key",
}


def _clean_token(raw: str) -> str:
    val = _strip_bom_and_whitespace(raw)
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"', "`"):
        val = val[1:-1].strip()
    return val.rstrip(",;").strip().strip("\"'`")


def _looks_like_credential_token(value: str) -> bool:
    if not value or len(value) < 6 or len(value) > 256:
        return False
    if any(ch.isspace() for ch in value):
        return False
    if value.lower().startswith(("http://", "https://")):
        return False
    return True


def parse_credentials_text(raw: str) -> Tuple[str, str]:
    """智能解析剪贴板文本中的 IMA Client ID 与 API Key。

    支持多种常见复制格式：
    1. JSON 对象（如 {"client_id": "...", "api_key": "..."}）
    2. 键值对行（如 Client ID: xxx / IMA_OPENAPI_CLIENTID=xxx / export ... / $env:...）
    3. 网页复制的标签+换行值（Client ID 下一行为值，API Key 下一行为值）
    4. Shell 写入命令（echo "xxx" > ~/.config/ima/client_id）
    5. 纯两行凭据（第 1 行 Client ID，第 2 行 API Key）
    返回 (client_id, api_key)，未识别出的字段为空字符串。
    """
    text = _strip_bom_and_whitespace(raw or "")
    if not text:
        return ("", "")

    cid = ""
    key = ""

    # 1. JSON 格式尝试
    if text.startswith("{") and text.endswith("}"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                for k, v in obj.items():
                    nk = str(k).strip().lower()
                    if isinstance(v, str):
                        if nk in _CLIENT_ID_KEYS and not cid:
                            cid = _clean_token(v)
                        elif nk in _API_KEY_KEYS and not key:
                            key = _clean_token(v)
                if cid or key:
                    return (cid, key)
        except ValueError:
            pass

    # 2. 识别 shell echo 重定向命令
    for match in re.finditer(
        r"""echo\s+["']?([^\s"'`>]+)["']?\s*>\s*[^\r\n]*(client_id|api_key)""",
        text,
        flags=re.IGNORECASE,
    ):
        val = _clean_token(match.group(1))
        target = match.group(2).lower()
        if target == "client_id" and not cid:
            cid = val
        elif target == "api_key" and not key:
            key = val

    if cid and key:
        return (cid, key)

    # 3. 逐行解析标签：支持同行分隔（:/：/=）以及网页复制常见的「标签独占一行 + 下一行为值」
    lines = [_strip_bom_and_whitespace(ln) for ln in text.splitlines()]
    non_empty = [ln for ln in lines if ln]

    kv_pattern = re.compile(
        r"""^(?:export\s+|\$env:)?["']?([a-zA-Z0-9_\- ]+?)["']?\s*[:：=]\s*(.+)$""",
        flags=re.IGNORECASE,
    )
    label_only_pattern = re.compile(r"""^([a-zA-Z0-9_\- ]+?)[:：]?$""")

    i = 0
    while i < len(non_empty):
        ln = non_empty[i]
        m = kv_pattern.match(ln)
        if m:
            norm_k = re.sub(r"\s+", " ", m.group(1).strip().lower())
            val = _clean_token(m.group(2))
            if norm_k in _CLIENT_ID_KEYS and _looks_like_credential_token(val) and not cid:
                cid = val
            elif norm_k in _API_KEY_KEYS and _looks_like_credential_token(val) and not key:
                key = val
            i += 1
            continue

        ml = label_only_pattern.match(ln)
        if ml and i + 1 < len(non_empty):
            norm_k = re.sub(r"\s+", " ", ml.group(1).strip().lower())
            nxt = _clean_token(non_empty[i + 1])
            if norm_k in _CLIENT_ID_KEYS and _looks_like_credential_token(nxt) and not cid:
                cid = nxt
                i += 2
                continue
            if norm_k in _API_KEY_KEYS and _looks_like_credential_token(nxt) and not key:
                key = nxt
                i += 2
                continue
        i += 1

    if cid or key:
        return (cid, key)

    # 4. 兜底：纯两行 token（常见于手动整理保存的两行凭证文本）
    if len(non_empty) == 2:
        t1 = _clean_token(non_empty[0])
        t2 = _clean_token(non_empty[1])
        if _looks_like_credential_token(t1) and _looks_like_credential_token(t2):
            return (t1, t2)

    return ("", "")


def prompt_and_save_credentials(service_name: str = KEYRING_SERVICE_NAME) -> None:
    """以不回显的方式引导用户在本地终端安全录入凭证。"""
    print("请在本地安全输入腾讯 IMA OpenAPI 凭证（输入内容不会在屏幕上显示，也不会写入日志）：")
    client_id = getpass.getpass("IMA Client ID: ")
    api_key = getpass.getpass("IMA API Key: ")
    save_credentials(client_id, api_key, service_name=service_name)
    print(f"凭证已安全保存至本机 Windows 凭据管理器（服务名：{service_name}）。")
