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
from typing import Any, Mapping, Optional, Tuple

from normsync.config import (
    KEYRING_API_KEY_KEY,
    KEYRING_CLIENT_ID_KEY,
    KEYRING_SERVICE_NAME,
    KEYRING_WEB_META_KEY,
    KEYRING_WEB_REFRESH_TOKEN_KEY,
    KEYRING_WEB_SESSION_SERVICE_NAME,
    KEYRING_WEB_TOKEN_KEY,
    KEYRING_WEB_UID_KEY,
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


_keyring_mod: Any = None


def _get_keyring() -> Any:
    """延迟加载 keyring，避免冷启动时扫描后端入口拖慢界面首屏（约 450ms）。"""
    global _keyring_mod
    if _keyring_mod is None:
        import keyring as _kr

        _keyring_mod = _kr
    return _keyring_mod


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
        kr = _get_keyring()
        kr.set_password(service_name, KEYRING_CLIENT_ID_KEY, clean_client_id)
        kr.set_password(service_name, KEYRING_API_KEY_KEY, clean_api_key)
    except Exception as exc:
        raise CredentialError(f"无法写入 Windows 凭据管理器: {exc}") from exc

    register_secret(clean_client_id)
    register_secret(clean_api_key)


def load_credentials(service_name: str = KEYRING_SERVICE_NAME) -> ImaCredentials:
    """从 Windows 凭据管理器加载凭证；若缺失则给出明确提示。"""
    try:
        kr = _get_keyring()
        client_id: Optional[str] = kr.get_password(service_name, KEYRING_CLIENT_ID_KEY)
        api_key: Optional[str] = kr.get_password(service_name, KEYRING_API_KEY_KEY)
    except Exception as exc:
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
        kr = _get_keyring()
        client_id = kr.get_password(service_name, KEYRING_CLIENT_ID_KEY) or ""
        api_key = kr.get_password(service_name, KEYRING_API_KEY_KEY) or ""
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
    kr = _get_keyring()
    for key in (KEYRING_CLIENT_ID_KEY, KEYRING_API_KEY_KEY):
        try:
            kr.delete_password(service_name, key)
        except kr.errors.PasswordDeleteError:
            pass
        except Exception as exc:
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


# ======================================================================
# 独立静默后台 API 会话凭证（IMA Web Session，加密存于 Windows Credential Manager）
# ======================================================================
_KEYRING_CHUNK_CHARS = 900  # 远低于 Windows CRED_MAX_CREDENTIAL_BLOB_SIZE (2560 bytes UTF-16LE)


def _set_chunked_secret(service_name: str, base_key: str, value: str) -> None:
    """支持超长令牌自动分片写入 Windows 凭据管理器，彻底规避 2560 字节单条目上限。"""
    kr = _get_keyring()
    _delete_chunked_secret(service_name, base_key)
    if not value:
        return
    if len(value) <= _KEYRING_CHUNK_CHARS:
        kr.set_password(service_name, base_key, value)
        return
    chunks = [value[i : i + _KEYRING_CHUNK_CHARS] for i in range(0, len(value), _KEYRING_CHUNK_CHARS)]
    kr.set_password(service_name, base_key, f"__CHUNKED__:{len(chunks)}")
    for idx, part in enumerate(chunks):
        kr.set_password(service_name, f"{base_key}#{idx}", part)


def _get_chunked_secret(service_name: str, base_key: str) -> str:
    kr = _get_keyring()
    head = kr.get_password(service_name, base_key)
    if not head:
        return ""
    if not head.startswith("__CHUNKED__:"):
        return head
    try:
        count = int(head.split(":", 1)[1])
    except ValueError:
        return ""
    parts = []
    for idx in range(count):
        part = kr.get_password(service_name, f"{base_key}#{idx}")
        if part is None:
            return ""
        parts.append(part)
    return "".join(parts)


def _delete_chunked_secret(service_name: str, base_key: str) -> None:
    kr = _get_keyring()
    head = None
    try:
        head = kr.get_password(service_name, base_key)
    except Exception:
        pass
    try:
        kr.delete_password(service_name, base_key)
    except Exception:
        pass
    max_parts = 8
    if head and head.startswith("__CHUNKED__:"):
        try:
            max_parts = max(max_parts, int(head.split(":", 1)[1]))
        except ValueError:
            pass
    for idx in range(max_parts):
        try:
            kr.delete_password(service_name, f"{base_key}#{idx}")
        except Exception:
            pass


@dataclass(frozen=True)
class ImaWebSession:
    """IMA 独立静默后台 API 授权会话（绝不明文写入配置文件或日志）。"""

    user_id: str
    token: str
    refresh_token: str = ""
    id_type: int = 2
    token_type: int = 0
    guid: str = ""
    q36: str = ""
    nick_name: str = ""
    extra_cookies: Optional[Mapping[str, str]] = None

    def __post_init__(self) -> None:
        register_secret(self.user_id)
        register_secret(self.token)
        if self.refresh_token:
            register_secret(self.refresh_token)

    def __repr__(self) -> str:
        return f"ImaWebSession(user_id={self.masked_uid!r}, token='***REDACTED***')"

    @property
    def masked_uid(self) -> str:
        return mask_secret(self.user_id)

    def with_updated_tokens(self, *, token: str, refresh_token: Optional[str] = None) -> "ImaWebSession":
        return ImaWebSession(
            user_id=self.user_id,
            token=_strip_bom_and_whitespace(token),
            refresh_token=_strip_bom_and_whitespace(refresh_token if refresh_token is not None else self.refresh_token),
            id_type=self.id_type,
            token_type=self.token_type,
            guid=self.guid,
            q36=self.q36,
            nick_name=self.nick_name,
            extra_cookies=dict(self.extra_cookies) if self.extra_cookies else None,
        )

    @classmethod
    def from_account_info_dict(cls, info: Mapping[str, Any]) -> "ImaWebSession":
        """从 IMA 前端 `accountInfo` 对象构造会话。"""
        data: Mapping[str, Any] = info
        if "value" in info and isinstance(info["value"], Mapping):
            data = info["value"]
        uid = _strip_bom_and_whitespace(str(data.get("userId") or data.get("user_id") or data.get("IMA-UID") or ""))
        tok = _strip_bom_and_whitespace(str(data.get("token") or data.get("IMA-TOKEN") or ""))
        rtok = _strip_bom_and_whitespace(
            str(data.get("refreshToken") or data.get("refresh_token") or data.get("IMA-REFRESH-TOKEN") or "")
        )
        if not uid or not tok:
            raise CredentialError("解析 IMA 授权信息失败：缺少有效的 userId 或 token。")

        def _safe_int(val: Any, default: int) -> int:
            try:
                return int(val)
            except (TypeError, ValueError):
                return default

        nick = _strip_bom_and_whitespace(
            str(data.get("customNickName") or data.get("nickName") or data.get("nickname") or "")
        )
        guid = _strip_bom_and_whitespace(str(data.get("guid") or data.get("IMA-GUID") or ""))
        q36 = _strip_bom_and_whitespace(str(data.get("q36") or data.get("IMA-Q36") or ""))
        return cls(
            user_id=uid,
            token=tok,
            refresh_token=rtok,
            id_type=_safe_int(data.get("idType", data.get("id_type", data.get("UID-TYPE"))), 2),
            token_type=_safe_int(data.get("tokenType", data.get("token_type", data.get("TOKEN-TYPE"))), 0),
            guid=guid,
            q36=q36,
            nick_name=nick,
        )


@dataclass(frozen=True)
class WebSessionStatus:
    """后台静默 API 授权会话的脱敏状态快照。"""

    configured: bool
    user_id_masked: str = ""
    nick_name: str = ""
    has_refresh_token: bool = False


def save_web_session(
    session: ImaWebSession,
    service_name: str = KEYRING_WEB_SESSION_SERVICE_NAME,
) -> None:
    """将 IMA 后台 API 会话安全分片加密写入 Windows 凭据管理器。"""
    if not session.user_id or not session.token:
        raise CredentialError("IMA 后台会话的 user_id 与 token 不能为空。")
    meta = {
        "id_type": session.id_type,
        "token_type": session.token_type,
        "guid": session.guid,
        "q36": session.q36,
        "nick_name": session.nick_name,
        "extra_cookies": dict(session.extra_cookies) if session.extra_cookies else {},
    }
    try:
        _set_chunked_secret(service_name, KEYRING_WEB_UID_KEY, session.user_id)
        _set_chunked_secret(service_name, KEYRING_WEB_TOKEN_KEY, session.token)
        _set_chunked_secret(service_name, KEYRING_WEB_REFRESH_TOKEN_KEY, session.refresh_token)
        _set_chunked_secret(service_name, KEYRING_WEB_META_KEY, json.dumps(meta, ensure_ascii=False))
    except Exception as exc:
        raise CredentialError(f"无法将后台授权会话写入 Windows 凭据管理器: {exc}") from exc

    register_secret(session.user_id)
    register_secret(session.token)
    if session.refresh_token:
        register_secret(session.refresh_token)


def load_web_session(service_name: str = KEYRING_WEB_SESSION_SERVICE_NAME) -> ImaWebSession:
    """从 Windows 凭据管理器加载独立后台 API 授权会话。"""
    try:
        uid = _strip_bom_and_whitespace(_get_chunked_secret(service_name, KEYRING_WEB_UID_KEY))
        tok = _strip_bom_and_whitespace(_get_chunked_secret(service_name, KEYRING_WEB_TOKEN_KEY))
        rtok = _strip_bom_and_whitespace(_get_chunked_secret(service_name, KEYRING_WEB_REFRESH_TOKEN_KEY))
        meta_raw = _get_chunked_secret(service_name, KEYRING_WEB_META_KEY)
    except Exception as exc:
        raise CredentialError(f"无法读取 Windows 凭据管理器中的后台会话: {exc}") from exc

    if not uid or not tok:
        raise CredentialError(
            "尚未配置 IMA 后台静默 API 授权会话。"
            "请前往「设置 → 同步与安全」点击「扫码登录授权」（仅需扫码一次，后续全程静默运行）。"
        )

    meta: dict = {}
    if meta_raw:
        try:
            parsed = json.loads(meta_raw)
            if isinstance(parsed, dict):
                meta = parsed
        except ValueError:
            pass

    extra = meta.get("extra_cookies")
    return ImaWebSession(
        user_id=uid,
        token=tok,
        refresh_token=rtok,
        id_type=int(meta.get("id_type", 2)),
        token_type=int(meta.get("token_type", 0)),
        guid=str(meta.get("guid") or ""),
        q36=str(meta.get("q36") or ""),
        nick_name=str(meta.get("nick_name") or ""),
        extra_cookies=extra if isinstance(extra, dict) else None,
    )


def get_web_session_status(service_name: str = KEYRING_WEB_SESSION_SERVICE_NAME) -> WebSessionStatus:
    """安全查询本机是否已配置 IMA 后台静默 API 会话（仅返回脱敏摘要）。"""
    try:
        sess = load_web_session(service_name=service_name)
    except Exception:
        return WebSessionStatus(configured=False)
    return WebSessionStatus(
        configured=True,
        user_id_masked=sess.masked_uid,
        nick_name=sess.nick_name,
        has_refresh_token=bool(sess.refresh_token),
    )


def delete_web_session(service_name: str = KEYRING_WEB_SESSION_SERVICE_NAME) -> None:
    """清除本机 Windows 凭据管理器中保存的 IMA 后台 API 会话。"""
    for k in (KEYRING_WEB_UID_KEY, KEYRING_WEB_TOKEN_KEY, KEYRING_WEB_REFRESH_TOKEN_KEY, KEYRING_WEB_META_KEY):
        _delete_chunked_secret(service_name, k)


def parse_web_session_text(raw: str) -> ImaWebSession:
    """从剪贴板文本智能解析 IMA 后台 API 会话（兼容 JSON / `x-ima-cookie` / cURL / Fetch / 键值对）。"""
    text = _strip_bom_and_whitespace(raw or "")
    if not text:
        raise CredentialError("剪贴板内容为空，未检测到 IMA 会话信息。")

    # 1. JSON 对象（例如 localStorage 中的 ima-universal-local-storage-accountInfo）
    if text.startswith("{") and text.endswith("}"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                if any(k in obj for k in ("userId", "user_id", "IMA-UID", "value")):
                    return ImaWebSession.from_account_info_dict(obj)
                if "x-ima-cookie" in obj and isinstance(obj["x-ima-cookie"], str):
                    text = obj["x-ima-cookie"]
        except ValueError:
            pass

    # 2. 提取 `x-ima-cookie` 或分号分隔的 `IMA-UID=...; IMA-TOKEN=...` 串（兼容 cURL / Fetch / Request Headers）
    cookie_candidates: list[str] = []
    for m in re.finditer(r"x-ima-cookie\s*[:=]\s*['\"]?([^\r\n'\"]+)", text, flags=re.IGNORECASE):
        cookie_candidates.append(m.group(1).strip())
    if "IMA-TOKEN=" in text or "IMA-UID=" in text:
        cookie_candidates.append(text)

    reserved_keys = {
        "IMA-UID",
        "IMA-TOKEN",
        "IMA-REFRESH-TOKEN",
        "UID-TYPE",
        "TOKEN-TYPE",
        "IMA-GUID",
        "IMA-Q36",
        "PLATFORM",
        "CLIENT-TYPE",
        "WEB-VERSION",
    }

    for cand in cookie_candidates:
        pairs: dict[str, str] = {}
        for seg in re.split(r"[;\r\n]+", cand):
            seg = seg.strip().strip("'\"`,\\")
            if "=" not in seg:
                continue
            k, v = seg.split("=", 1)
            ck = k.strip()
            cv = _clean_token(v)
            if ck and cv:
                pairs[ck] = cv
        uid = pairs.get("IMA-UID", "")
        tok = pairs.get("IMA-TOKEN", "")
        if uid and tok:
            rtok = pairs.get("IMA-REFRESH-TOKEN", "")
            extra = {
                k: v
                for k, v in pairs.items()
                if k not in reserved_keys and re.fullmatch(r"[A-Za-z0-9_\-]+", k)
            }

            def _to_int(s: str, d: int) -> int:
                try:
                    return int(s)
                except ValueError:
                    return d

            return ImaWebSession(
                user_id=uid,
                token=tok,
                refresh_token=rtok,
                id_type=_to_int(pairs.get("UID-TYPE", ""), 2),
                token_type=_to_int(pairs.get("TOKEN-TYPE", ""), 0),
                guid=pairs.get("IMA-GUID", ""),
                q36=pairs.get("IMA-Q36", ""),
                extra_cookies=extra or None,
            )

    raise CredentialError(
        "未能从文本中识别出有效的 IMA 会话（需包含 `IMA-UID` 与 `IMA-TOKEN`，或 `accountInfo` JSON）。"
        "推荐直接点击「扫码登录授权」一键自动完成配置。"
    )
