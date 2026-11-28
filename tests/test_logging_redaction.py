"""日志与结构化数据自动脱敏单元测试。"""

from __future__ import annotations

import logging

from normsync.logging_utils import RedactingFilter, redact_structure, redact_text, register_secret


def test_redact_text_masks_registered_and_pattern_secrets() -> None:
    secret_key = "SUPER_SECRET_API_KEY_987654321"
    register_secret(secret_key)

    raw = f'Header ima-openapi-apikey: {secret_key}, token="abc123456789"'
    masked = redact_text(raw)

    assert secret_key not in masked
    assert "abc123456789" not in masked
    assert "***REDACTED***" in masked


def test_redact_structure_masks_nested_cos_tokens() -> None:
    payload = {
        "code": 0,
        "data": {
            "media_id": "m_001",
            "cos_credential": {
                "secret_id": "AKID_FAKE_12345",
                "secret_key": "SK_FAKE_67890",
                "session_token": "TOK_FAKE_ABCDE",
            },
        },
    }
    clean = redact_structure(payload)
    assert clean["data"]["media_id"] == "m_001"
    assert clean["data"]["cos_credential"]["secret_id"] == "***REDACTED***"
    assert clean["data"]["cos_credential"]["secret_key"] == "***REDACTED***"
    assert clean["data"]["cos_credential"]["session_token"] == "***REDACTED***"


def test_redacting_filter_sanitizes_log_record() -> None:
    record = logging.LogRecord(
        name="normsync.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="auth failed with api_key=%s",
        args=("MY_REAL_KEY_XYZ123",),
        exc_info=None,
    )
    filt = RedactingFilter()
    assert filt.filter(record) is True
    assert "MY_REAL_KEY_XYZ123" not in record.msg
