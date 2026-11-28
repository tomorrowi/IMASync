"""规知同步 NormSync — 第二阶段最小可行性验证（MVP）命令行工具。

职责范围（严格限定）：
1. 本地安全录入 IMA OpenAPI 凭证（Windows Credential Manager）。
2. 扫描本地测试目录并计算 SHA-256。
3. 验证 IMA API 鉴权、查询知识库列表、定位 NormSync_Test。
4. 查询 NormSync_Test 文件列表。
5. 仅允许向 NormSync_Test 上传单个测试 PDF，并回查上传与解析状态。
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
import sys
import time
from typing import Any, Dict, List, Optional

from normsync.config import MVP_ALLOWED_TEST_KB_NAME
from normsync.credentials import (
    CredentialError,
    load_credentials,
    prompt_and_save_credentials,
)
from normsync.ima.client import ImaOpenApiClient
from normsync.ima.exceptions import ImaApiError
from normsync.logging_utils import redact_structure, setup_logging
from normsync.scanner.local_scanner import scan_directory

logger = logging.getLogger("normsync.mvp_cli")


def _extract_kb_items(response: Dict[str, Any]) -> List[Dict[str, Any]]:
    """兼容不同嵌套层级，提取知识库列表条目。"""
    candidates = [
        response.get("knowledge_base_list"),
        response.get("list"),
        response.get("items"),
    ]
    data = response.get("data")
    if isinstance(data, dict):
        candidates.extend(
            [
                data.get("knowledge_base_list"),
                data.get("addable_knowledge_base_list"),
                data.get("list"),
                data.get("items"),
            ]
        )
    elif isinstance(data, list):
        candidates.append(data)

    for cand in candidates:
        if isinstance(cand, list):
            return [item for item in cand if isinstance(item, dict)]
    return []


def _find_kb_by_name(client: ImaOpenApiClient, kb_name: str) -> Optional[Dict[str, Any]]:
    """通过 get_addable_knowledge_base_list 与 search_knowledge_base 联合查找目标知识库。"""
    for fetcher in (
        lambda: client.get_addable_knowledge_base_list(limit=50),
        lambda: client.search_knowledge_base(query=kb_name, limit=20),
    ):
        try:
            resp = fetcher()
        except ImaApiError as exc:
            logger.warning("查询知识库候选接口异常: %s", exc)
            continue
        for item in _extract_kb_items(resp):
            name = item.get("name") or item.get("title") or item.get("knowledge_base_name") or ""
            if str(name).strip() == kb_name:
                return item
    return None


def _save_probe_snapshot(name: str, payload: Any) -> Path:
    """将脱敏后的真实接口返回结构落盘到 docs/mvp_api_probe.json，便于核实字段。"""
    probe_path = Path.cwd() / "docs" / "mvp_api_probe.json"
    probe_path.parent.mkdir(parents=True, exist_ok=True)
    existing: Dict[str, Any] = {}
    if probe_path.exists():
        try:
            existing = json.loads(probe_path.read_text(encoding="utf-8"))
        except ValueError:
            existing = {}

    existing[name] = {
        "captured_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "payload": redact_structure(payload),
    }
    probe_path.write_text(
        json.dumps(existing, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return probe_path


def cmd_setup_credentials(_args: argparse.Namespace) -> int:
    prompt_and_save_credentials()
    return 0


def cmd_scan_local(args: argparse.Namespace) -> int:
    root = Path(args.dir)
    records = scan_directory(root, compute_hash=True)
    print(f"\n本地目录扫描结果（共 {len(records)} 个文件）:")
    for rec in records:
        print(
            f"  - {rec.rel_path} | {rec.file_size} B | "
            f"NTFS_INO={rec.ntfs_file_index} | SHA256={rec.sha256[:16]}..."
        )
    return 0


def cmd_check_auth(_args: argparse.Namespace) -> int:
    creds = load_credentials()
    client = ImaOpenApiClient(creds)

    addable = client.get_addable_knowledge_base_list(limit=50)
    probe_path = _save_probe_snapshot("get_addable_knowledge_base_list", addable)
    items = _extract_kb_items(addable)

    print(f"\n鉴权成功！共获取到 {len(items)} 个可添加知识库：")
    found_test_kb = False
    for item in items:
        kb_id = item.get("knowledge_base_id") or item.get("id") or "UNKNOWN_ID"
        name = item.get("name") or item.get("title") or item.get("knowledge_base_name") or "UNNAMED"
        marker = "  <-- [MVP测试目标]" if name == MVP_ALLOWED_TEST_KB_NAME else ""
        if marker:
            found_test_kb = True
        print(f"  - {name} | knowledge_base_id={kb_id}{marker}")

    if not found_test_kb:
        print(
            f"\n提示：暂未在可添加列表中直接看到 `{MVP_ALLOWED_TEST_KB_NAME}`，"
            "将尝试通过 search_knowledge_base 进一步查找..."
        )
        searched = client.search_knowledge_base(query=MVP_ALLOWED_TEST_KB_NAME, limit=20)
        _save_probe_snapshot("search_knowledge_base", searched)
        search_items = _extract_kb_items(searched)
        for item in search_items:
            kb_id = item.get("knowledge_base_id") or item.get("id") or "UNKNOWN_ID"
            name = item.get("name") or item.get("title") or "UNNAMED"
            print(f"  [搜索结果] {name} | knowledge_base_id={kb_id}")

    print(f"\n脱敏后的接口原始结构已保存至: {probe_path}")
    return 0


def cmd_list_kb(args: argparse.Namespace) -> int:
    creds = load_credentials()
    client = ImaOpenApiClient(creds)

    kb_id = args.kb_id
    if not kb_id:
        kb = _find_kb_by_name(client, args.kb_name)
        if not kb:
            print(f"错误：未找到名为 `{args.kb_name}` 的知识库，请先运行 check-auth 核对名称。")
            return 1
        kb_id = str(kb.get("knowledge_base_id") or kb.get("id"))

    resp = client.get_knowledge_list(kb_id, folder_id=args.folder_id, limit=50)
    probe_path = _save_probe_snapshot("get_knowledge_list", resp)
    print(f"\n知识库 [{args.kb_name}] 内容列表（已脱敏）：")
    print(json.dumps(redact_structure(resp), ensure_ascii=False, indent=2))
    print(f"\n脱敏响应已保存至: {probe_path}")
    return 0


def cmd_upload_test(args: argparse.Namespace) -> int:
    # 第二阶段硬性安全边界：绝不允许误操作正式知识库
    if args.kb_name != MVP_ALLOWED_TEST_KB_NAME:
        print(
            f"安全拦截：第二阶段 MVP 仅允许向 `{MVP_ALLOWED_TEST_KB_NAME}` 上传测试文件，"
            f"已拒绝向 `{args.kb_name}` 执行写入！"
        )
        return 2

    file_path = Path(args.file).resolve()
    if not file_path.is_file():
        print(f"错误：测试文件不存在: {file_path}")
        return 1

    creds = load_credentials()
    client = ImaOpenApiClient(creds)

    kb_id = args.kb_id
    if not kb_id:
        kb = _find_kb_by_name(client, args.kb_name)
        if not kb:
            print(f"错误：未找到测试知识库 `{args.kb_name}`。")
            return 1
        kb_id = str(kb.get("knowledge_base_id") or kb.get("id"))

    print(f"开始向测试知识库 `{args.kb_name}` 上传文件: {file_path.name}")
    upload_res = client.upload_file(
        file_path,
        knowledge_base_id=kb_id,
        folder_id=args.folder_id,
    )
    _save_probe_snapshot("upload_file_result", upload_res)
    media_id = upload_res["media_id"]
    print(f"上传并绑定完成！media_id={media_id}")

    # 立即回查知识库列表与媒体详情，验证是否真实入库及是否返回解析状态
    time.sleep(2)
    kb_list = client.get_knowledge_list(kb_id, folder_id=args.folder_id, limit=50)
    _save_probe_snapshot("post_upload_knowledge_list", kb_list)

    try:
        media_info = client.get_media_info(media_id)
        probe_path = _save_probe_snapshot("post_upload_media_info", media_info)
        print("\nget_media_info 返回结果（已脱敏）：")
        print(json.dumps(redact_structure(media_info), ensure_ascii=False, indent=2))
        print(f"\n完整脱敏探测报告已保存至: {probe_path}")
    except ImaApiError as exc:
        logger.warning("调用 get_media_info 失败（不影响列表回查结果）: %s", exc)
        print(f"提示：get_media_info 调用返回异常：{exc}")

    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="normsync.mvp_cli",
        description="规知同步 NormSync — 第二阶段最小可行性验证（MVP）工具",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_cred = sub.add_parser("setup-credentials", help="安全录入 IMA OpenAPI 凭证到 Windows 凭据管理器")
    p_cred.set_defaults(func=cmd_setup_credentials)

    p_scan = sub.add_parser("scan-local", help="扫描本地 WPS 测试目录并计算 SHA-256")
    p_scan.add_argument("--dir", required=True, help="本地测试目录路径")
    p_scan.set_defaults(func=cmd_scan_local)

    p_auth = sub.add_parser("check-auth", help="验证 IMA OpenAPI 鉴权并列出知识库")
    p_auth.set_defaults(func=cmd_check_auth)

    p_list = sub.add_parser("list-kb", help="查询指定知识库中的目录与文件列表")
    p_list.add_argument("--kb-name", default=MVP_ALLOWED_TEST_KB_NAME, help="目标知识库名称")
    p_list.add_argument("--kb-id", default="", help="可选：直接指定加密 knowledge_base_id")
    p_list.add_argument("--folder-id", default="", help="可选：指定目录 folder_id")
    p_list.set_defaults(func=cmd_list_kb)

    p_up = sub.add_parser("upload-test", help="向 NormSync_Test 上传单个测试 PDF 并回查结果")
    p_up.add_argument("--kb-name", default=MVP_ALLOWED_TEST_KB_NAME, help="仅允许 NormSync_Test")
    p_up.add_argument("--kb-id", default="", help="可选：直接指定加密 knowledge_base_id")
    p_up.add_argument("--folder-id", default="", help="可选：目标 folder_id")
    p_up.add_argument("--file", required=True, help="待上传的公开测试 PDF 路径")
    p_up.set_defaults(func=cmd_upload_test)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    setup_logging()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (CredentialError, ImaApiError, FileNotFoundError, NotADirectoryError) as exc:
        logger.error("执行失败: %s", exc)
        print(f"\n[错误] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
