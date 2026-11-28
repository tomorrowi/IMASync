"""流式 SHA-256 文件内容哈希计算模块。"""

from __future__ import annotations

import hashlib
from pathlib import Path

from normsync.config import HASH_CHUNK_SIZE


def compute_sha256(file_path: Path, chunk_size: int = HASH_CHUNK_SIZE) -> str:
    """以分块流式方式计算文件 SHA-256 十六进制摘要，支持大体积规范 PDF。"""
    sha256 = hashlib.sha256()
    with file_path.open("rb") as fp:
        while True:
            chunk = fp.read(chunk_size)
            if not chunk:
                break
            sha256.update(chunk)
    return sha256.hexdigest()
