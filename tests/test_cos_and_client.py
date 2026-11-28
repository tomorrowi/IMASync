"""COS v5 签名、ima OpenAPI 客户端与 MVP 安全边界单元测试。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from normsync.credentials import ImaCredentials
from normsync.ima.client import ImaOpenApiClient, preflight_check_file
from normsync.ima.cos_uploader import build_cos_v5_authorization
from normsync.ima.exceptions import ImaUnsupportedFileError
from normsync.mvp_cli import main as mvp_main


def test_cos_v5_authorization_format() -> None:
    auth = build_cos_v5_authorization(
        method="PUT",
        uri_path="/wiki/test/sample.pdf",
        headers={
            "host": "demo-1250000000.cos.ap-guangzhou.myqcloud.com",
            "content-type": "application/pdf",
            "content-length": "123",
            "x-cos-security-token": "tmp-token",
        },
        secret_id="AKID_TEST",
        secret_key="SK_TEST",
        start_time=1700000000,
        expire_seconds=600,
    )
    assert auth.startswith("q-sign-algorithm=sha1&q-ak=AKID_TEST&")
    assert "q-sign-time=1700000000;1700000600" in auth
    assert "q-header-list=content-length;content-type;host;x-cos-security-token" in auth
    assert "&q-signature=" in auth


def test_client_sends_official_headers_and_uploads_file(tmp_path: Path) -> None:
    pdf = tmp_path / "standard.pdf"
    pdf.write_bytes(b"%PDF-1.4\nhello")

    mock_session = MagicMock()
    create_resp = MagicMock(status_code=200)
    create_resp.json.return_value = {
        "code": 0,
        "data": {
            "media_id": "media_123",
            "cos_key": "uploads/standard.pdf",
            "bucket_name": "ima-bucket",
            "region": "ap-guangzhou",
            "secret_id": "TMP_SID_123456",
            "secret_key": "TMP_SKEY_123456",
            "token": "TMP_TOK_123456",
        },
    }
    add_resp = MagicMock(status_code=200)
    add_resp.json.return_value = {"code": 0, "data": {"knowledge_id": "k_999"}}
    mock_session.post.side_effect = [create_resp, add_resp]

    cos_resp = MagicMock(status_code=200, headers={"ETag": '"etag123"'})
    mock_session.put.return_value = cos_resp

    creds = ImaCredentials(client_id="CLIENT_TEST_001", api_key="APIKEY_TEST_001")
    client = ImaOpenApiClient(creds, session=mock_session)
    result = client.upload_file(pdf, knowledge_base_id="kb_enc_001")

    assert result["media_id"] == "media_123"
    assert result["cos_upload_result"]["etag"] == "etag123"
    first_call_headers = mock_session.post.call_args_list[0].kwargs["headers"]
    assert first_call_headers["ima-openapi-clientid"] == "CLIENT_TEST_001"
    assert first_call_headers["ima-openapi-apikey"] == "APIKEY_TEST_001"


def test_mvp_cli_blocks_upload_to_non_test_kb(tmp_path: Path) -> None:
    pdf = tmp_path / "dummy.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    exit_code = mvp_main(
        ["upload-test", "--kb-name", "Production_KB", "--file", str(pdf)]
    )
    assert exit_code == 2


def test_preflight_check_media_types_and_limits(tmp_path: Path) -> None:
    assert preflight_check_file(tmp_path / "a.pdf", file_size=1024) == 1
    assert preflight_check_file(tmp_path / "b.docx", file_size=1024) == 3
    assert preflight_check_file(tmp_path / "c.pptx", file_size=1024) == 4
    assert preflight_check_file(tmp_path / "d.xlsx", file_size=1024) == 5
    assert preflight_check_file(tmp_path / "e.md", file_size=1024) == 7
    assert preflight_check_file(tmp_path / "f.txt", file_size=1024) == 13

    # 不支持的 CAD / 压缩包格式必须在上传前拦截
    with pytest.raises(ImaUnsupportedFileError):
        preflight_check_file(tmp_path / "drawing.dwg", file_size=1024)
    with pytest.raises(ImaUnsupportedFileError):
        preflight_check_file(tmp_path / "archive.zip", file_size=1024)

    # 超出 200MB 的 PPTX 与超出 10MB 的 Excel 必须在上传 COS 前拦截
    with pytest.raises(ImaUnsupportedFileError):
        preflight_check_file(tmp_path / "huge.pptx", file_size=274 * 1024 * 1024)
    with pytest.raises(ImaUnsupportedFileError):
        preflight_check_file(tmp_path / "big.xlsx", file_size=12 * 1024 * 1024)
