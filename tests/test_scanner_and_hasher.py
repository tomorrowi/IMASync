"""本地扫描与 SHA-256 哈希单元测试。"""

from __future__ import annotations

import hashlib
from pathlib import Path

from normsync.scanner.hasher import compute_sha256
from normsync.scanner.local_scanner import SkippedFilesSummary, scan_directory


def test_compute_sha256_matches_hashlib(tmp_path: Path) -> None:
    sample = tmp_path / "GB_T_50157-2013.pdf"
    content = b"%PDF-1.4\nNormSync railway standard test payload\n" * 100
    sample.write_bytes(content)

    expected = hashlib.sha256(content).hexdigest()
    assert compute_sha256(sample, chunk_size=64) == expected


def test_scan_directory_skips_temp_files_and_normalizes_paths(tmp_path: Path) -> None:
    sub = tmp_path / "国家标准" / "信号"
    sub.mkdir(parents=True)
    pdf1 = sub / "GB_T_XXXX-2020.pdf"
    pdf2 = sub / "GB_T_XXXX-2025.pdf"
    temp_lock = sub / "~$GB_T_XXXX-2025.docx"
    tmp_dl = tmp_path / "downloading.tmp"
    dwg = sub / "station_layout.dwg"
    archive = tmp_path / "规范合集.zip"

    pdf1.write_bytes(b"v2020")
    pdf2.write_bytes(b"v2025")
    temp_lock.write_bytes(b"lock")
    tmp_dl.write_bytes(b"partial")
    dwg.write_bytes(b"dwg_raw")
    archive.write_bytes(b"PK\x03\x04")

    skipped = SkippedFilesSummary()
    records = scan_directory(tmp_path, compute_hash=True, skipped=skipped)
    rel_paths = [r.rel_path for r in records]

    assert rel_paths == [
        "国家标准/信号/GB_T_XXXX-2020.pdf",
        "国家标准/信号/GB_T_XXXX-2025.pdf",
    ]
    assert skipped.unsupported_files == ["国家标准/信号/station_layout.dwg"]
    assert skipped.archive_files == ["规范合集.zip"]
    assert "规范合集.zip" in skipped.format_archive_hint()
    # 同名压缩包（如多知识库绑定同一目录）汇总提示应自动去重
    dup_hint = SkippedFilesSummary(archive_files=["a/模板.zip", "b/模板.zip"]).format_archive_hint()
    assert dup_hint.count("模板.zip") == 1
    assert records[0].sha256 != records[1].sha256
    assert records[0].ntfs_file_index > 0
