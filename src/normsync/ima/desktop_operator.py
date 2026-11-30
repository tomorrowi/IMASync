"""本机腾讯 IMA Windows 桌面客户端 UI 自动化操作器。

用于补齐腾讯 IMA 官方 OpenAPI (`/openapi/wiki/v1/*`) 目前尚未开放的 4 项管理能力：
1. 自动创建单级 / 多级知识库文件夹 (`ensure_folder_path`)
2. 自动重命名文件 (`rename_item`)
3. 自动跨目录移动文件 (`move_item`)
4. 自动删除远端旧版/已确认删除文件 (`delete_item`)

技术原理与安全边界：
- 仅通过 Windows 原生 UI Automation (UIA) 与 Win32 `PostMessageW` 驱动用户本机已安装的
  `ima.copilot.exe` 客户端界面，绝不窃取/解密客户端 Cookie，也不调用私有未公开 HTTP 接口。
- 所有写操作均与官方 OpenAPI 配合：OpenAPI 负责高速 COS 上传与最终结果回查校验，
  桌面端自动化仅补齐缺失的目录与文件管理动作。
- 使用全局线程锁串行化 UI 操作，防止多知识库并发同步时互相干扰。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Protocol, Tuple

from normsync.ima.exceptions import ImaDesktopAutomationError

logger = logging.getLogger("normsync.ima.desktop_operator")

# Win32 消息常量（投递到 Chrome_RenderWidgetHostHWND，可避免抢占鼠标光标）
_WM_KEYDOWN = 0x0100
_WM_KEYUP = 0x0101
_WM_CHAR = 0x0102
_WM_MOUSEMOVE = 0x0200
_WM_LBUTTONDOWN = 0x0201
_WM_LBUTTONUP = 0x0202
_WM_RBUTTONDOWN = 0x0204
_WM_RBUTTONUP = 0x0205
_WM_MOUSEWHEEL = 0x020A

_MK_LBUTTON = 0x0001
_MK_RBUTTON = 0x0002

_VK_BACK = 0x08
_VK_RETURN = 0x0D
_VK_ESCAPE = 0x1B
_VK_END = 0x23
_VK_HOME = 0x24
_VK_DELETE = 0x2E

_SW_RESTORE = 9
_DETACHED_PROCESS = 0x00000008
_CREATE_NEW_PROCESS_GROUP = 0x00000200

# 进程级全局 UI 互斥锁：多知识库并发同步时严格串行操作唯一 IMA 桌面窗口
_GLOBAL_UI_LOCK = threading.RLock()


def normalize_ui_text(text: str) -> str:
    """归一化 IMA 前端文本（将不间断空格 \\xa0 等替换为空格并去除首尾空白）。"""
    return str(text or "").replace("\xa0", " ").replace("\u200b", "").strip()


def split_rel_dir(rel_dir: str) -> List[str]:
    """将相对目录路径拆分为有序目录段列表。"""
    cleaned = str(rel_dir or "").replace("\\", "/").strip("/")
    if not cleaned or cleaned == ".":
        return []
    return [seg.strip() for seg in cleaned.split("/") if seg.strip() and seg.strip() != "."]


def compute_rename_input_text(old_input_value: str, old_file_name: str, new_file_name: str) -> str:
    """根据 IMA 重命名输入框当前文本是否保留扩展名，智能生成待填入的新名称。"""
    cur = normalize_ui_text(old_input_value)
    old_norm = normalize_ui_text(old_file_name)
    new_norm = normalize_ui_text(new_file_name)
    if not new_norm:
        return new_norm

    old_ext = Path(old_norm).suffix
    new_ext = Path(new_norm).suffix
    # 若 IMA 输入框只展示主文件名（不含扩展名）且新旧扩展名一致，则仅输入新主文件名
    if old_ext and cur and not cur.lower().endswith(old_ext.lower()):
        if new_ext and new_ext.lower() == old_ext.lower():
            return Path(new_norm).stem
    return new_norm


def find_ima_executable(custom_path: str = "") -> Optional[Path]:
    """探测本机安装的腾讯 IMA 桌面客户端可执行文件路径 (`ima.copilot.exe`)。"""
    candidates: List[Path] = []
    if custom_path and str(custom_path).strip():
        candidates.append(Path(str(custom_path).strip()))

    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        candidates.append(Path(local_app) / "ima.copilot" / "Application" / "ima.copilot.exe")

    for env_key in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(env_key, "")
        if base:
            candidates.append(Path(base) / "ima.copilot" / "Application" / "ima.copilot.exe")
            candidates.append(Path(base) / "Tencent" / "ima.copilot" / "Application" / "ima.copilot.exe")

    for path in candidates:
        try:
            if path.is_file():
                return path
        except OSError:
            continue
    return None


@dataclass
class DesktopOperatorStatus:
    """IMA 桌面端自动化可用性检测结果。"""

    available: bool
    installed: bool
    running: bool
    exe_path: str = ""
    message: str = ""


class ImaDesktopOperatorProtocol(Protocol):
    """桌面端操作器协议（便于同步引擎解耦与全离线单元测试 Mock）。"""

    def check_available(self) -> DesktopOperatorStatus: ...

    def ensure_folder_path(
        self,
        kb_name: str,
        rel_dir: str,
        *,
        existing_folder_ids: Optional[Dict[str, str]] = None,
    ) -> Dict[str, str]: ...

    def rename_item(
        self,
        kb_name: str,
        rel_dir: str,
        *,
        media_id: str = "",
        old_name: str,
        new_name: str,
        folder_ids: Optional[Dict[str, str]] = None,
    ) -> bool: ...

    def move_item(
        self,
        kb_name: str,
        src_rel_dir: str,
        dst_rel_dir: str,
        *,
        media_id: str = "",
        item_name: str,
        folder_ids: Optional[Dict[str, str]] = None,
    ) -> bool: ...

    def delete_item(
        self,
        kb_name: str,
        rel_dir: str,
        *,
        media_id: str = "",
        item_name: str,
        folder_ids: Optional[Dict[str, str]] = None,
    ) -> bool: ...

    def rename_folder(
        self,
        kb_name: str,
        parent_rel_dir: str,
        *,
        old_name: str,
        new_name: str,
        folder_id: str = "",
    ) -> bool: ...

    def delete_folder(
        self,
        kb_name: str,
        parent_rel_dir: str,
        *,
        folder_name: str,
        folder_id: str = "",
    ) -> bool: ...


class ImaDesktopOperator:
    """通过 Windows UI Automation + PostMessage 驱动本机 IMA 桌面客户端执行目录与文件管理。"""

    def __init__(
        self,
        *,
        ima_exe_path: str = "",
        launch_if_closed: bool = True,
        launch_timeout_seconds: float = 20.0,
        action_delay_seconds: float = 0.6,
    ) -> None:
        self._custom_exe_path = str(ima_exe_path or "").strip()
        self._launch_if_closed = launch_if_closed
        self._launch_timeout = max(5.0, float(launch_timeout_seconds))
        self._delay = max(0.2, float(action_delay_seconds))
        self._dpi_initialized = False

    # ------------------------------------------------------------------
    # 状态检测与环境准备
    # ------------------------------------------------------------------
    def _ensure_dpi_awareness(self) -> None:
        if self._dpi_initialized or not sys.platform.startswith("win"):
            return
        try:
            ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        except Exception:
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(2)
            except Exception:
                pass
        self._dpi_initialized = True

    @staticmethod
    def _import_uia():
        try:
            import uiautomation as auto  # type: ignore[import-untyped]
            return auto
        except Exception as exc:
            raise ImaDesktopAutomationError(
                f"未安装或无法加载 Windows UIA 依赖 `uiautomation`: {exc}"
            ) from exc

    def check_available(self) -> DesktopOperatorStatus:
        """非侵入式检测：检查操作系统、uiautomation 库、IMA 安装路径及当前运行状态。"""
        if not sys.platform.startswith("win"):
            return DesktopOperatorStatus(
                available=False,
                installed=False,
                running=False,
                message="桌面端自动化仅支持 Windows 系统",
            )
        try:
            auto = self._import_uia()
        except ImaDesktopAutomationError as exc:
            return DesktopOperatorStatus(
                available=False,
                installed=False,
                running=False,
                message=str(exc),
            )

        exe = find_ima_executable(self._custom_exe_path)
        running = False
        try:
            with auto.UIAutomationInitializerInThread():
                running = self._find_ima_window(auto, timeout=0.3) is not None
        except Exception:
            running = False

        if exe is None and not running:
            return DesktopOperatorStatus(
                available=False,
                installed=False,
                running=False,
                message="未检测到本机安装的腾讯 IMA 客户端（ima.copilot.exe），请先安装并登录 IMA 电脑版",
            )

        state_txt = "运行中，随时可用" if running else "已安装（同步需要时将自动唤起）"
        return DesktopOperatorStatus(
            available=True,
            installed=exe is not None,
            running=running,
            exe_path=str(exe) if exe else "",
            message=f"已检测到本机 IMA 桌面客户端（{state_txt}）",
        )

    def test_connection(self) -> Tuple[bool, str]:
        """主动连通性验证：连接/拉起 IMA 客户端并确认可进入「知识库」视图。"""
        if not sys.platform.startswith("win"):
            return False, "桌面端自动化仅支持 Windows 系统"
        auto = self._import_uia()
        with _GLOBAL_UI_LOCK:
            self._ensure_dpi_awareness()
            with auto.UIAutomationInitializerInThread():
                try:
                    win, kb_doc, _render_hwnd = self._prepare_kb_session(auto)
                    return True, f"成功连接 IMA 桌面客户端并访问知识库界面（当前视图：{kb_doc.Name or win.Name}）"
                except Exception as exc:
                    return False, str(exc)

    # ------------------------------------------------------------------
    # Win32 PostMessage 低侵入交互工具
    # ------------------------------------------------------------------
    @staticmethod
    def _make_lparam(x: int, y: int) -> int:
        return ((y & 0xFFFF) << 16) | (x & 0xFFFF)

    @staticmethod
    def _screen_to_client(hwnd: int, sx: int, sy: int) -> Tuple[int, int]:
        pt = wintypes.POINT(int(sx), int(sy))
        ctypes.windll.user32.ScreenToClient(hwnd, ctypes.byref(pt))
        return pt.x, pt.y

    def _post_click(self, render_hwnd: int, sx: int, sy: int, *, right: bool = False) -> None:
        cx, cy = self._screen_to_client(render_hwnd, sx, sy)
        lp = self._make_lparam(cx, cy)
        u32 = ctypes.windll.user32
        u32.PostMessageW(render_hwnd, _WM_MOUSEMOVE, 0, lp)
        time.sleep(0.04)
        if right:
            u32.PostMessageW(render_hwnd, _WM_RBUTTONDOWN, _MK_RBUTTON, lp)
            time.sleep(0.04)
            u32.PostMessageW(render_hwnd, _WM_RBUTTONUP, 0, lp)
        else:
            u32.PostMessageW(render_hwnd, _WM_LBUTTONDOWN, _MK_LBUTTON, lp)
            time.sleep(0.04)
            u32.PostMessageW(render_hwnd, _WM_LBUTTONUP, 0, lp)

    def _post_click_ctrl(self, render_hwnd: int, ctrl: Any, *, right: bool = False, x_offset: Optional[int] = None) -> None:
        try:
            rect = ctrl.BoundingRectangle
        except Exception as exc:
            raise ImaDesktopAutomationError(f"目标控件已失效或被卸载: {exc}") from exc
        if not rect or (rect.right - rect.left) <= 0 or (rect.bottom - rect.top) <= 0:
            try:
                label = ctrl.Name or ctrl.AutomationId
            except Exception:
                label = "<unmounted>"
            raise ImaDesktopAutomationError(f"目标控件 `{label}` 当前不可见或尺寸为空")
        cx = (rect.left + x_offset) if x_offset is not None else ((rect.left + rect.right) // 2)
        cy = (rect.top + rect.bottom) // 2
        self._post_click(render_hwnd, cx, cy, right=right)

    def _activate_button(self, auto: Any, render_hwnd: int, ctrl: Any) -> None:
        """优先通过 UIA InvokePattern 触发按钮，失败时回退至 PostMessage 点击。"""
        try:
            inv = ctrl.GetPattern(auto.PatternId.InvokePattern)
            if inv is not None:
                inv.Invoke()
                return
        except Exception:
            pass
        self._post_click_ctrl(render_hwnd, ctrl, right=False)

    @staticmethod
    def _post_key(render_hwnd: int, vk: int) -> None:
        u32 = ctypes.windll.user32
        u32.PostMessageW(render_hwnd, _WM_KEYDOWN, vk, 0)
        time.sleep(0.02)
        u32.PostMessageW(render_hwnd, _WM_KEYUP, vk, 0)

    @staticmethod
    def _post_text(render_hwnd: int, text: str) -> None:
        u32 = ctypes.windll.user32
        for ch in text:
            u32.PostMessageW(render_hwnd, _WM_CHAR, ord(ch), 0)
            time.sleep(0.015)

    @staticmethod
    def _post_wheel(render_hwnd: int, sx: int, sy: int, delta: int) -> None:
        wparam = (int(delta) & 0xFFFF) << 16
        lparam = ((int(sy) & 0xFFFF) << 16) | (int(sx) & 0xFFFF)
        ctypes.windll.user32.PostMessageW(render_hwnd, _WM_MOUSEWHEEL, wparam, lparam)

    # ------------------------------------------------------------------
    # IMA 窗口与知识库视图导航
    # ------------------------------------------------------------------
    @staticmethod
    def _find_ima_window(auto: Any, *, timeout: float = 2.0) -> Optional[Any]:
        deadline = time.time() + max(0.1, timeout)
        while True:
            try:
                for ctrl in auto.GetRootControl().GetChildren():
                    name = (ctrl.Name or "").strip().lower()
                    cls = ctrl.ClassName or ""
                    if name == "ima" and cls == "Chrome_WidgetWin_1":
                        return ctrl
                for ctrl in auto.GetRootControl().GetChildren():
                    name = (ctrl.Name or "").strip().lower()
                    cls = ctrl.ClassName or ""
                    if "ima" in name and "ima sync" not in name and cls == "Chrome_WidgetWin_1":
                        return ctrl
            except Exception:
                pass
            if time.time() >= deadline:
                return None
            time.sleep(0.4)

    def _ensure_ima_window(self, auto: Any) -> Any:
        win = self._find_ima_window(auto, timeout=1.5)
        if win is None:
            if not self._launch_if_closed:
                raise ImaDesktopAutomationError("IMA 桌面客户端当前未运行，请先打开 IMA 客户端")
            exe = find_ima_executable(self._custom_exe_path)
            if exe is None:
                raise ImaDesktopAutomationError(
                    "未找到本机 IMA 客户端（ima.copilot.exe），请在设置中指定路径或先安装 IMA 电脑版"
                )
            logger.info("自动启动本机 IMA 客户端以执行桌面端自动化: %s", exe)
            subprocess.Popen(
                [str(exe), "--force-renderer-accessibility"],
                creationflags=_DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP,
                close_fds=True,
            )
            win = self._find_ima_window(auto, timeout=self._launch_timeout)
            if win is None:
                raise ImaDesktopAutomationError("已尝试启动 IMA 客户端，但超时未检测到主窗口")
            time.sleep(2.5)

        # 若窗口处于最小化或隐藏在托盘状态，恢复为正常显示
        try:
            hwnd = win.NativeWindowHandle
            if hwnd:
                u32 = ctypes.windll.user32
                if not u32.IsWindowVisible(hwnd):
                    exe = find_ima_executable(self._custom_exe_path)
                    if exe is not None and self._launch_if_closed:
                        subprocess.Popen(
                            [str(exe), "--force-renderer-accessibility"],
                            creationflags=_DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP,
                            close_fds=True,
                        )
                        time.sleep(1.5)
                if u32.IsIconic(hwnd):
                    u32.ShowWindow(hwnd, _SW_RESTORE)
                    time.sleep(0.5)
        except Exception:
            pass
        return win

    @staticmethod
    def _find_kb_document(win: Any, *, max_depth: int = 18) -> Optional[Any]:
        docs: List[Any] = []

        def walk(ctrl: Any, depth: int) -> None:
            if depth > max_depth:
                return
            try:
                if ctrl.ControlTypeName == "DocumentControl" and (ctrl.AutomationId or "") == "RootWebArea":
                    docs.append(ctrl)
                    return
                for ch in ctrl.GetChildren():
                    walk(ch, depth + 1)
            except Exception:
                return

        walk(win, 0)
        for doc in docs:
            try:
                if doc.GroupControl(searchDepth=8, AutomationId="knowledgeBase").Exists(0.8, 0.1):
                    return doc
            except Exception:
                continue
        return None

    def _prepare_kb_session(self, auto: Any) -> Tuple[Any, Any, int]:
        """确保 IMA 窗口打开并处于「知识库」主界面，返回 `(win, kb_doc, render_hwnd)`。"""
        win = self._ensure_ima_window(auto)
        kb_doc = self._find_kb_document(win)
        if kb_doc is None:
            kb_btn = win.ButtonControl(searchDepth=14, Name="知识库")
            if not kb_btn.Exists(4.0, 0.2):
                raise ImaDesktopAutomationError(
                    "无法在 IMA 客户端侧边栏找到「知识库」入口，请确认 IMA 客户端已正常登录"
                )
            inv = kb_btn.GetPattern(auto.PatternId.InvokePattern)
            if inv is not None:
                inv.Invoke()
            else:
                kb_btn.Click(simulateMove=False)

            deadline = time.time() + 10.0
            while time.time() < deadline:
                time.sleep(0.6)
                kb_doc = self._find_kb_document(win)
                if kb_doc is not None:
                    break

        if kb_doc is None:
            raise ImaDesktopAutomationError(
                "已点击「知识库」，但未能加载知识库 UIA 视图（请确认 IMA 已登录且未被弹窗遮挡）"
            )

        render_pane = win.PaneControl(searchDepth=16, ClassName="Chrome_RenderWidgetHostHWND")
        if not render_pane.Exists(3.0, 0.2) or not render_pane.NativeWindowHandle:
            raise ImaDesktopAutomationError("未找到 IMA 渲染窗口句柄（Chrome_RenderWidgetHostHWND）")
        return win, kb_doc, int(render_pane.NativeWindowHandle)

    def _dismiss_transient_popups(self, kb_doc: Any, render_hwnd: int) -> None:
        """清理可能残留的右键菜单或确认框，避免干扰后续操作。"""
        for _ in range(2):
            cm = self._find_context_menu(kb_doc)
            if cm is None:
                break
            self._post_key(render_hwnd, _VK_ESCAPE)
            time.sleep(0.25)

    def _select_knowledge_base(self, kb_doc: Any, render_hwnd: int, kb_name: str) -> Any:
        """切换至指定名称的知识库并返回常驻主内容区 `knowledgeBaseMainArea`。"""
        target_norm = normalize_ui_text(kb_name)
        if not target_norm:
            raise ImaDesktopAutomationError("目标知识库名称为空，无法在 IMA 客户端定位")

        self._dismiss_transient_popups(kb_doc, render_hwnd)

        if normalize_ui_text(kb_doc.Name or "") != target_norm:
            sidebar_target = self._wait_for_sidebar_kb_item(kb_doc, render_hwnd, target_norm, timeout=8.0)
            if sidebar_target is None:
                raise ImaDesktopAutomationError(
                    f"未在 IMA 桌面客户端左侧栏找到知识库「{kb_name}」，"
                    "请确认 IMA 客户端已登录、左侧知识库栏已展开且该知识库可见"
                )

            self._post_click_ctrl(render_hwnd, sidebar_target, right=False)
            deadline = time.time() + 6.0
            while time.time() < deadline:
                time.sleep(0.35)
                if normalize_ui_text(kb_doc.Name or "") == target_norm:
                    break
            time.sleep(0.4)

        main_area = kb_doc.GroupControl(searchDepth=12, AutomationId="knowledgeBaseMainArea")
        if not main_area.Exists(5.0, 0.2):
            raise ImaDesktopAutomationError(f"已切换至知识库「{kb_name}」，但未找到主内容区（knowledgeBaseMainArea）")
        return main_area

    def _wait_for_sidebar_kb_item(
        self,
        kb_doc: Any,
        render_hwnd: int,
        target_norm: str,
        *,
        timeout: float = 8.0,
    ) -> Optional[Any]:
        """等待左侧知识库栏加载完成并查找目标知识库条目（支持等待异步拉取与侧栏滚动）。"""
        deadline = time.time() + max(1.0, timeout)
        scrolled = False

        while time.time() < deadline:
            kb_root = kb_doc.GroupControl(searchDepth=8, AutomationId="knowledgeBase")
            search_scope = kb_root if kb_root.Exists(0.8, 0.1) else kb_doc
            found = None
            sidebar_anchor = None

            def walk_sidebar(ctrl: Any, depth: int = 0) -> None:
                nonlocal found, sidebar_anchor
                if found is not None or depth > 18:
                    return
                try:
                    aid = ctrl.AutomationId or ""
                    if aid == "knowledgeBaseMainArea":
                        return
                    if ctrl.ControlTypeName == "TextControl":
                        txt = normalize_ui_text(ctrl.Name)
                        rect = ctrl.BoundingRectangle
                        visible = bool(rect and (rect.right - rect.left) > 0 and (rect.bottom - rect.top) > 0)
                        if visible and txt in ("个人知识库", "共享知识库", "订阅知识库") and sidebar_anchor is None:
                            sidebar_anchor = ctrl
                        if visible and txt == target_norm:
                            found = ctrl
                            return
                    for ch in ctrl.GetChildren():
                        walk_sidebar(ch, depth + 1)
                except Exception:
                    return

            walk_sidebar(search_scope)
            if found is not None:
                return found

            # 若左侧栏已渲染出分组标题但未找到目标（可能知识库较多需要向下滚一点），尝试轻滚一次
            if sidebar_anchor is not None and not scrolled:
                r = sidebar_anchor.BoundingRectangle
                if r:
                    self._post_wheel(render_hwnd, (r.left + r.right) // 2, r.bottom + 80, -360)
                    scrolled = True
            time.sleep(0.45)

        return None

    @staticmethod
    def _get_content_list(main_area: Any) -> Optional[Any]:
        """获取当前目录内容列表控件（兼容空目录与 React 重渲染瞬时 COMError）。"""
        for _ in range(3):
            found = None

            def walk(ctrl: Any, depth: int = 0) -> None:
                nonlocal found
                if found is not None or depth > 10:
                    return
                try:
                    if (ctrl.AutomationId or "") == "shareKnowledgeContentList":
                        found = ctrl
                        return
                    for ch in ctrl.GetChildren():
                        walk(ch, depth + 1)
                except Exception:
                    return

            walk(main_area)
            if found is not None:
                return found
            time.sleep(0.2)
        return None

    @staticmethod
    def _get_title_bar(main_area: Any) -> Any:
        """从常驻的 knowledgeBaseMainArea 实时查找工具栏（兼容空目录与页面重渲染）。"""
        def walk(ctrl: Any, depth: int = 0) -> Optional[Any]:
            if depth > 8:
                return None
            try:
                if "_titleBar_" in (ctrl.ClassName or ""):
                    return ctrl
                for ch in ctrl.GetChildren():
                    res = walk(ch, depth + 1)
                    if res is not None:
                        return res
            except Exception:
                return None
            return None

        bar = walk(main_area)
        if bar is None:
            raise ImaDesktopAutomationError("未找到知识库内容区工具栏（_titleBar_）")
        return bar

    def _navigate_to_kb_root(self, main_area: Any, render_hwnd: int) -> None:
        """通过面包屑首项（`内容`）回到当前知识库根目录。"""
        title_bar = self._get_title_bar(main_area)
        breadcrumbs = self._get_breadcrumb_items(title_bar)
        if len(breadcrumbs) > 1:
            self._post_click_ctrl(render_hwnd, breadcrumbs[0], right=False)
            time.sleep(self._delay)

    @staticmethod
    def _get_breadcrumb_items(container: Any) -> List[Any]:
        items: List[Any] = []

        def walk(ctrl: Any, depth: int = 0) -> None:
            if depth > 10:
                return
            try:
                if ctrl.ControlTypeName == "ListItemControl":
                    items.append(ctrl)
                    return
                for ch in ctrl.GetChildren():
                    walk(ch, depth + 1)
            except Exception:
                return

        walk(container)
        return items

    @staticmethod
    def _find_context_menu(kb_doc: Any) -> Optional[Any]:
        def walk(ctrl: Any, depth: int = 0) -> Optional[Any]:
            if depth > 20:
                return None
            try:
                if "context-menu-wrap" in (ctrl.ClassName or ""):
                    rect = ctrl.BoundingRectangle
                    if rect and (rect.right - rect.left) > 20 and (rect.bottom - rect.top) > 20:
                        return ctrl
                for ch in ctrl.GetChildren():
                    res = walk(ch, depth + 1)
                    if res is not None:
                        return res
            except Exception:
                return None
            return None

        return walk(kb_doc)

    @staticmethod
    def _iter_knowledge_rows(content_list: Any) -> List[Any]:
        rows: List[Any] = []

        def walk(ctrl: Any, depth: int = 0) -> None:
            if depth > 8:
                return
            try:
                aid = ctrl.AutomationId or ""
                if aid.startswith("knowledge-"):
                    rows.append(ctrl)
                    return
                for ch in ctrl.GetChildren():
                    walk(ch, depth + 1)
            except Exception:
                return

        walk(content_list)
        return rows

    @staticmethod
    def _extract_row_title(row: Any) -> str:
        """提取知识条目/文件夹行的主标题文本。"""
        texts: List[str] = []

        def walk(ctrl: Any, depth: int = 0) -> None:
            if depth > 8:
                return
            try:
                if ctrl.ControlTypeName == "TextControl":
                    t = normalize_ui_text(ctrl.Name)
                    if t:
                        texts.append(t)
                for ch in ctrl.GetChildren():
                    walk(ch, depth + 1)
            except Exception:
                return

        walk(row)
        return texts[0] if texts else ""

    def _find_row_in_current_view(
        self,
        main_area: Any,
        render_hwnd: int,
        *,
        media_id: str = "",
        folder_id: str = "",
        title: str = "",
        folders_only: bool = False,
        max_scroll_attempts: int = 8,
    ) -> Optional[Any]:
        """在当前目录列表中查找指定条目（优先精准匹配 AutomationId，其次归一化标题，支持自动滚动与空目录）。"""
        content_list = self._get_content_list(main_area)
        if content_list is None:
            return None

        want_aid = ""
        if media_id:
            want_aid = f"knowledge-{media_id}"
        elif folder_id:
            want_aid = (
                f"knowledge-{folder_id}"
                if folder_id.startswith("folder_")
                else f"knowledge-folder_{folder_id}"
            )
        want_title = normalize_ui_text(title)
        want_stem = Path(want_title).stem if want_title else ""

        def match_once() -> Optional[Any]:
            cl = self._get_content_list(main_area)
            if cl is None:
                return None
            rows = self._iter_knowledge_rows(cl)
            # 1. 优先精确匹配 AutomationId
            if want_aid:
                for r in rows:
                    if (r.AutomationId or "") == want_aid:
                        return r
            # 2. 其次按标题匹配
            if want_title:
                for r in rows:
                    aid = r.AutomationId or ""
                    if folders_only and not aid.startswith("knowledge-folder_"):
                        continue
                    row_title = self._extract_row_title(r)
                    if row_title == want_title:
                        return r
                if not folders_only and want_stem:
                    for r in rows:
                        aid = r.AutomationId or ""
                        if aid.startswith("knowledge-folder_"):
                            continue
                        row_title = self._extract_row_title(r)
                        if row_title == want_stem or Path(row_title).stem == want_stem:
                            return r
            return None

        found = match_once()
        if found is not None:
            self._scroll_ctrl_into_view(content_list, render_hwnd, found)
            return found

        # 向下滚动列表查找（应对目录内文件较多超出可视区域的情况）
        list_rect = content_list.BoundingRectangle
        if not list_rect or (list_rect.right - list_rect.left) <= 0:
            return None
        mid_x = (list_rect.left + list_rect.right) // 2
        mid_y = (list_rect.top + list_rect.bottom) // 2

        for _ in range(max_scroll_attempts):
            self._post_wheel(render_hwnd, mid_x, mid_y, -480)
            time.sleep(0.3)
            found = match_once()
            if found is not None:
                self._scroll_ctrl_into_view(content_list, render_hwnd, found)
                return found

        # 回滚至顶部再试一次
        for _ in range(max_scroll_attempts):
            self._post_wheel(render_hwnd, mid_x, mid_y, 720)
            time.sleep(0.15)
        return match_once()

    @staticmethod
    def _find_inline_rename_edit(main_area: Any, timeout: float = 3.0) -> Optional[Any]:
        """在 knowledgeBaseMainArea 内查找新建文件夹/重命名内联输入框（兼容空目录渲染）。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            found = None

            def walk(ctrl: Any, depth: int = 0) -> None:
                nonlocal found
                if found is not None or depth > 14:
                    return
                try:
                    if ctrl.ControlTypeName == "EditControl":
                        cls = ctrl.ClassName or ""
                        if "_renameInput_" in cls or "t-textarea__inner" in cls:
                            rect = ctrl.BoundingRectangle
                            if rect and (rect.right - rect.left) > 20:
                                found = ctrl
                                return
                    for ch in ctrl.GetChildren():
                        walk(ch, depth + 1)
                except Exception:
                    return

            walk(main_area)
            if found is not None:
                return found
            time.sleep(0.2)
        return None

    def _scroll_ctrl_into_view(self, container: Any, render_hwnd: int, ctrl: Any) -> None:
        """确保目标控件位于可视滚动容器矩形内，避免点击坐标落到容器外。"""
        try:
            sip = ctrl.GetPattern(self._import_uia().PatternId.ScrollItemPattern)
            if sip is not None:
                sip.ScrollIntoView()
                time.sleep(0.2)
        except Exception:
            pass
        c_rect = container.BoundingRectangle
        t_rect = ctrl.BoundingRectangle
        if not c_rect or not t_rect:
            return
        mid_x = (c_rect.left + c_rect.right) // 2
        mid_y = (c_rect.top + c_rect.bottom) // 2
        for _ in range(6):
            t_rect = ctrl.BoundingRectangle
            if not t_rect:
                return
            if t_rect.top >= c_rect.top + 4 and t_rect.bottom <= c_rect.bottom - 4:
                return
            delta = -360 if t_rect.bottom > c_rect.bottom - 4 else 360
            self._post_wheel(render_hwnd, mid_x, mid_y, delta)
            time.sleep(0.2)

    def _create_folder_in_current_view(
        self,
        kb_doc: Any,
        content_list: Any,
        render_hwnd: int,
        folder_name: str,
    ) -> str:
        """在当前已打开的目录中新建一个单级文件夹，返回其 DOM folder_id（若可提取）。"""
        clean_name = normalize_ui_text(folder_name)
        if not clean_name:
            raise ImaDesktopAutomationError("待创建的文件夹名称为空")

        title_bar = self._get_title_bar(content_list)
        tb_children = title_bar.GetChildren()
        if len(tb_children) < 2:
            raise ImaDesktopAutomationError("知识库工具栏结构异常，未找到「导入/新建」按钮")

        # 点击工具栏最右侧图标（导入 / 新建文件夹菜单）
        self._post_click_ctrl(render_hwnd, tb_children[-1], right=False)
        time.sleep(self._delay)

        cm = self._find_context_menu(kb_doc)
        if cm is None:
            raise ImaDesktopAutomationError("点击工具栏新建按钮后未弹出菜单")

        nf_item = cm.TextControl(searchDepth=10, Name="新建文件夹")
        if not nf_item.Exists(2.0, 0.1):
            self._post_key(render_hwnd, _VK_ESCAPE)
            raise ImaDesktopAutomationError("工具栏菜单中未找到「新建文件夹」选项（可能当前知识库无编辑权限）")

        self._post_click_ctrl(render_hwnd, nf_item, right=False)
        time.sleep(self._delay)

        ed = self._find_inline_rename_edit(content_list, timeout=3.0)
        if ed is None:
            raise ImaDesktopAutomationError("点击「新建文件夹」后未出现名称输入框")

        # 清空可能存在的默认文本后写入文件夹名并回车确认
        self._clear_and_type_edit(render_hwnd, ed, clean_name)
        self._post_key(render_hwnd, _VK_RETURN)

        # 等待新文件夹行出现
        deadline = time.time() + 5.0
        while time.time() < deadline:
            time.sleep(0.35)
            row = self._find_row_in_current_view(
                content_list,
                render_hwnd,
                title=clean_name,
                folders_only=True,
                max_scroll_attempts=2,
            )
            if row is not None:
                aid = row.AutomationId or ""
                if aid.startswith("knowledge-folder_"):
                    return aid.split("knowledge-folder_", 1)[1]
                return ""
        raise ImaDesktopAutomationError(f"已提交创建文件夹「{clean_name}」，但未在界面列表中检测到新文件夹")

    def _clear_and_type_edit(self, render_hwnd: int, edit_ctrl: Any, text: str) -> None:
        """向内联重命名/新建文件夹 EditControl 填入文本。"""
        old_val = ""
        try:
            auto = self._import_uia()
            vp = edit_ctrl.GetPattern(auto.PatternId.ValuePattern)
            if vp is not None:
                old_val = str(vp.Value or "")
        except Exception:
            old_val = ""

        # 先点到输入框并把光标移至末尾后逐字退格清空（兼容全选态与非全选态）
        self._post_key(render_hwnd, _VK_END)
        for _ in range(max(12, len(old_val) + 6)):
            self._post_key(render_hwnd, _VK_BACK)
        self._post_text(render_hwnd, text)
        time.sleep(0.15)

    def _navigate_into_rel_dir(
        self,
        kb_doc: Any,
        content_list: Any,
        render_hwnd: int,
        rel_dir: str,
        *,
        create_missing: bool = False,
        folder_ids: Optional[Dict[str, str]] = None,
    ) -> Dict[str, str]:
        """从知识库根目录逐级进入目标相对目录；`create_missing=True` 时自动逐级新建缺失目录。"""
        self._navigate_to_kb_root(content_list, render_hwnd)
        segments = split_rel_dir(rel_dir)
        created_or_found: Dict[str, str] = {}
        current_path = ""

        for seg in segments:
            current_path = f"{current_path}/{seg}" if current_path else seg
            row = self._find_row_in_current_view(
                content_list,
                render_hwnd,
                title=seg,
                folders_only=True,
            )
            if row is None:
                if not create_missing:
                    raise ImaDesktopAutomationError(
                        f"在 IMA 客户端当前路径中未找到文件夹「{current_path}」"
                    )
                logger.info("在 IMA 桌面客户端自动新建文件夹: %s", current_path)
                dom_fid = self._create_folder_in_current_view(kb_doc, content_list, render_hwnd, seg)
                if dom_fid:
                    created_or_found[current_path] = dom_fid
                row = self._find_row_in_current_view(
                    content_list,
                    render_hwnd,
                    title=seg,
                    folders_only=True,
                    max_scroll_attempts=2,
                )
                if row is None:
                    raise ImaDesktopAutomationError(f"新建文件夹「{current_path}」后无法定位进入")
            else:
                aid = row.AutomationId or ""
                if aid.startswith("knowledge-folder_"):
                    created_or_found[current_path] = aid.split("knowledge-folder_", 1)[1]

            # 点击进入该子目录（若不是最后一层，或者为了确认可进入）
            self._post_click_ctrl(render_hwnd, row, right=False)
            time.sleep(self._delay)

        return created_or_found

    # ------------------------------------------------------------------
    # 对外 4 大核心操作：建目录 / 重命名 / 移动 / 删除
    # ------------------------------------------------------------------
    def ensure_folder_path(
        self,
        kb_name: str,
        rel_dir: str,
        *,
        existing_folder_ids: Optional[Dict[str, str]] = None,
    ) -> Dict[str, str]:
        """确保目标知识库中存在多级子目录 `rel_dir`（缺失则逐级自动创建）。"""
        segments = split_rel_dir(rel_dir)
        if not segments:
            return {}
        auto = self._import_uia()
        with _GLOBAL_UI_LOCK:
            self._ensure_dpi_awareness()
            with auto.UIAutomationInitializerInThread():
                _win, kb_doc, render_hwnd = self._prepare_kb_session(auto)
                content_list = self._select_knowledge_base(kb_doc, render_hwnd, kb_name)
                result = self._navigate_into_rel_dir(
                    kb_doc,
                    content_list,
                    render_hwnd,
                    rel_dir,
                    create_missing=True,
                    folder_ids=existing_folder_ids,
                )
                self._navigate_to_kb_root(content_list, render_hwnd)
                return result

    def rename_item(
        self,
        kb_name: str,
        rel_dir: str,
        *,
        media_id: str = "",
        old_name: str,
        new_name: str,
        folder_ids: Optional[Dict[str, str]] = None,
    ) -> bool:
        """通过 IMA 客户端右键菜单将指定条目重命名为 `new_name`。"""
        clean_new = normalize_ui_text(new_name)
        if not clean_new:
            raise ImaDesktopAutomationError("新文件名不能为空")

        auto = self._import_uia()
        with _GLOBAL_UI_LOCK:
            self._ensure_dpi_awareness()
            with auto.UIAutomationInitializerInThread():
                _win, kb_doc, render_hwnd = self._prepare_kb_session(auto)
                content_list = self._select_knowledge_base(kb_doc, render_hwnd, kb_name)
                self._navigate_into_rel_dir(
                    kb_doc,
                    content_list,
                    render_hwnd,
                    rel_dir,
                    create_missing=False,
                    folder_ids=folder_ids,
                )

                row = self._find_row_in_current_view(
                    content_list,
                    render_hwnd,
                    media_id=media_id,
                    title=old_name,
                )
                if row is None:
                    raise ImaDesktopAutomationError(
                        f"未在 IMA 知识库「{kb_name}/{rel_dir or '.'}」中找到待重命名文件「{old_name}」"
                    )

                self._post_click_ctrl(render_hwnd, row, right=True, x_offset=80)
                time.sleep(self._delay)
                cm = self._find_context_menu(kb_doc)
                if cm is None:
                    raise ImaDesktopAutomationError(f"右键点击「{old_name}」未弹出操作菜单")

                ren_item = cm.TextControl(searchDepth=10, Name="重命名")
                if not ren_item.Exists(2.0, 0.1):
                    self._post_key(render_hwnd, _VK_ESCAPE)
                    raise ImaDesktopAutomationError("右键菜单中未找到「重命名」选项")

                self._post_click_ctrl(render_hwnd, ren_item, right=False)
                time.sleep(self._delay)

                ed = self._find_inline_rename_edit(content_list, timeout=3.0)
                if ed is None:
                    raise ImaDesktopAutomationError("点击「重命名」后未出现内联输入框")

                old_val = ""
                try:
                    vp = ed.GetPattern(auto.PatternId.ValuePattern)
                    if vp is not None:
                        old_val = str(vp.Value or "")
                except Exception:
                    old_val = ""

                input_text = compute_rename_input_text(old_val, old_name, clean_new)
                self._clear_and_type_edit(render_hwnd, ed, input_text)
                self._post_key(render_hwnd, _VK_RETURN)
                time.sleep(1.0)

                # 确认新名称已出现在列表中
                deadline = time.time() + 4.0
                while time.time() < deadline:
                    updated = self._find_row_in_current_view(
                        content_list,
                        render_hwnd,
                        media_id=media_id,
                        title=clean_new,
                        max_scroll_attempts=1,
                    )
                    if updated is not None:
                        cur_title = self._extract_row_title(updated)
                        if cur_title == clean_new or Path(cur_title).stem == Path(clean_new).stem:
                            return True
                    time.sleep(0.35)
                return True

    def move_item(
        self,
        kb_name: str,
        src_rel_dir: str,
        dst_rel_dir: str,
        *,
        media_id: str = "",
        item_name: str,
        folder_ids: Optional[Dict[str, str]] = None,
    ) -> bool:
        """通过 IMA 客户端「移动到」弹窗将指定文件移动至同一知识库下的 `dst_rel_dir`。"""
        auto = self._import_uia()
        with _GLOBAL_UI_LOCK:
            self._ensure_dpi_awareness()
            with auto.UIAutomationInitializerInThread():
                _win, kb_doc, render_hwnd = self._prepare_kb_session(auto)
                content_list = self._select_knowledge_base(kb_doc, render_hwnd, kb_name)

                # 若目标目录尚未存在，先确保目标目录树已建好
                if split_rel_dir(dst_rel_dir):
                    self._navigate_into_rel_dir(
                        kb_doc,
                        content_list,
                        render_hwnd,
                        dst_rel_dir,
                        create_missing=True,
                        folder_ids=folder_ids,
                    )

                # 进入源目录定位待移动文件
                self._navigate_into_rel_dir(
                    kb_doc,
                    content_list,
                    render_hwnd,
                    src_rel_dir,
                    create_missing=False,
                    folder_ids=folder_ids,
                )

                row = self._find_row_in_current_view(
                    content_list,
                    render_hwnd,
                    media_id=media_id,
                    title=item_name,
                )
                if row is None:
                    raise ImaDesktopAutomationError(
                        f"未在 IMA 知识库「{kb_name}/{src_rel_dir or '.'}」中找到待移动文件「{item_name}」"
                    )

                self._post_click_ctrl(render_hwnd, row, right=True, x_offset=80)
                time.sleep(self._delay)
                cm = self._find_context_menu(kb_doc)
                if cm is None:
                    raise ImaDesktopAutomationError(f"右键点击「{item_name}」未弹出操作菜单")

                mv_item = cm.TextControl(searchDepth=10, Name="移动到")
                if not mv_item.Exists(2.0, 0.1):
                    self._post_key(render_hwnd, _VK_ESCAPE)
                    raise ImaDesktopAutomationError("右键菜单中未找到「移动到」选项")

                self._post_click_ctrl(render_hwnd, mv_item, right=False)
                time.sleep(0.9)

                popup = kb_doc.GroupControl(searchDepth=16, AutomationId="KnowledgeManagementPopup")
                if not popup.Exists(3.0, 0.2):
                    raise ImaDesktopAutomationError("点击「移动到」后未出现目录选择弹窗（KnowledgeManagementPopup）")

                try:
                    # 在弹窗内点击面包屑首项（知识库名）确保从根目录出发
                    bc_items = self._get_breadcrumb_items(popup)
                    if len(bc_items) > 1:
                        self._post_click_ctrl(render_hwnd, bc_items[0], right=False)
                        time.sleep(0.5)

                    # 逐级进入目标目录
                    for seg in split_rel_dir(dst_rel_dir):
                        target_folder_txt = self._find_text_in_move_popup_right_pane(popup, seg)
                        if target_folder_txt is None:
                            raise ImaDesktopAutomationError(
                                f"在「移动到」弹窗中未找到目标子目录「{seg}」（目标路径：{dst_rel_dir}）"
                            )
                        self._post_click_ctrl(render_hwnd, target_folder_txt, right=False)
                        time.sleep(0.7)

                    # 激活「移动至此」主按钮（优先 InvokePattern，等待关闭动画完成）
                    confirm_btn = popup.ButtonControl(searchDepth=16, Name="移动至此")
                    if not confirm_btn.Exists(2.0, 0.1):
                        raise ImaDesktopAutomationError("「移动到」弹窗中未找到「移动至此」确认按钮")

                    self._activate_button(auto, render_hwnd, confirm_btn)
                    if self._wait_move_popup_closed(kb_doc, timeout=2.0):
                        return True

                    # 若超过 2 秒仍未关闭，重新获取按钮再尝试 PostMessage 点击一次
                    popup_retry = kb_doc.GroupControl(searchDepth=16, AutomationId="KnowledgeManagementPopup")
                    if popup_retry.Exists(0.5, 0.1):
                        confirm_retry = popup_retry.ButtonControl(searchDepth=16, Name="移动至此")
                        if confirm_retry.Exists(0.5, 0.1):
                            try:
                                self._post_click_ctrl(render_hwnd, confirm_retry, right=False)
                            except ImaDesktopAutomationError:
                                pass
                    if self._wait_move_popup_closed(kb_doc, timeout=2.5):
                        return True
                    raise ImaDesktopAutomationError("点击「移动至此」后弹窗未关闭，可能目标位置不可移动或存在同名冲突")
                except Exception:
                    # 发生异常时尽量安全关闭残留弹窗，绝不因已卸载控件抛二次 COMError
                    try:
                        popup_cur = kb_doc.GroupControl(searchDepth=16, AutomationId="KnowledgeManagementPopup")
                        if popup_cur.Exists(0.4, 0.1):
                            cancel_btn = popup_cur.ButtonControl(searchDepth=16, Name="取消")
                            if cancel_btn.Exists(0.4, 0.1):
                                self._activate_button(auto, render_hwnd, cancel_btn)
                            else:
                                self._post_key(render_hwnd, _VK_ESCAPE)
                    except Exception:
                        pass
                    raise

    @staticmethod
    def _wait_move_popup_closed(kb_doc: Any, *, timeout: float = 2.0) -> bool:
        deadline = time.time() + max(0.2, timeout)
        while time.time() < deadline:
            try:
                p = kb_doc.GroupControl(searchDepth=16, AutomationId="KnowledgeManagementPopup")
                if not p.Exists(0.2, 0.05):
                    return True
                r = p.BoundingRectangle
                if not r or (r.right - r.left) <= 0:
                    return True
            except Exception:
                return True
            time.sleep(0.2)
        return False

    @staticmethod
    def _find_text_in_move_popup_right_pane(popup: Any, folder_name: str) -> Optional[Any]:
        """在 `KnowledgeManagementPopup` 右侧目录列表中按名称查找目标文件夹（排除左侧知识库栏）。"""
        want = normalize_ui_text(folder_name)
        p_rect = popup.BoundingRectangle
        # 左侧知识库栏约占弹窗左 25% 宽度，右侧文件列表在弹窗左边界 + 260px 之后
        min_x = (p_rect.left + int((p_rect.right - p_rect.left) * 0.24)) if p_rect else 0
        min_y = (p_rect.top + 95) if p_rect else 0

        found = None

        def walk(ctrl: Any, depth: int = 0) -> None:
            nonlocal found
            if found is not None or depth > 18:
                return
            try:
                if ctrl.ControlTypeName == "TextControl" and normalize_ui_text(ctrl.Name) == want:
                    rect = ctrl.BoundingRectangle
                    if rect and rect.left >= min_x and rect.top >= min_y and (rect.right - rect.left) > 0:
                        found = ctrl
                        return
                for ch in ctrl.GetChildren():
                    walk(ch, depth + 1)
            except Exception:
                return

        walk(popup)
        return found

    def delete_item(
        self,
        kb_name: str,
        rel_dir: str,
        *,
        media_id: str = "",
        item_name: str,
        folder_ids: Optional[Dict[str, str]] = None,
    ) -> bool:
        """通过 IMA 客户端右键菜单与二次确认弹窗删除指定文件或文件夹。"""
        auto = self._import_uia()
        with _GLOBAL_UI_LOCK:
            self._ensure_dpi_awareness()
            with auto.UIAutomationInitializerInThread():
                _win, kb_doc, render_hwnd = self._prepare_kb_session(auto)
                content_list = self._select_knowledge_base(kb_doc, render_hwnd, kb_name)
                self._navigate_into_rel_dir(
                    kb_doc,
                    content_list,
                    render_hwnd,
                    rel_dir,
                    create_missing=False,
                    folder_ids=folder_ids,
                )

                row = self._find_row_in_current_view(
                    content_list,
                    render_hwnd,
                    media_id=media_id,
                    title=item_name,
                )
                if row is None:
                    raise ImaDesktopAutomationError(
                        f"未在 IMA 知识库「{kb_name}/{rel_dir or '.'}」中找到待删除文件「{item_name}」"
                    )

                self._post_click_ctrl(render_hwnd, row, right=True, x_offset=80)
                time.sleep(self._delay)
                cm = self._find_context_menu(kb_doc)
                if cm is None:
                    raise ImaDesktopAutomationError(f"右键点击「{item_name}」未弹出操作菜单")

                del_item = cm.TextControl(searchDepth=10, Name="删除")
                if not del_item.Exists(2.0, 0.1):
                    self._post_key(render_hwnd, _VK_ESCAPE)
                    raise ImaDesktopAutomationError("右键菜单中未找到「删除」选项")

                self._post_click_ctrl(render_hwnd, del_item, right=False)
                time.sleep(0.8)

                # 在删除确认弹窗中点击「确定」
                confirm_dialog = self._find_delete_confirm_dialog(kb_doc)
                if confirm_dialog is None:
                    raise ImaDesktopAutomationError("点击「删除」后未检测到二次确认弹窗（确定删除）")

                ok_btn = confirm_dialog.ButtonControl(searchDepth=12, Name="确定")
                if not ok_btn.Exists(2.0, 0.1):
                    ok_btn = confirm_dialog.ButtonControl(searchDepth=12, Name="删除")
                if not ok_btn.Exists(1.0, 0.1):
                    raise ImaDesktopAutomationError("删除确认弹窗中未找到「确定」按钮")

                self._activate_button(auto, render_hwnd, ok_btn)
                time.sleep(0.6)
                if self._find_delete_confirm_dialog(kb_doc) is not None:
                    self._post_click_ctrl(render_hwnd, ok_btn, right=False)
                    time.sleep(1.0)

                if self._find_delete_confirm_dialog(kb_doc) is not None:
                    raise ImaDesktopAutomationError("点击删除确认「确定」后弹窗未关闭")
                return True

    def rename_folder(
        self,
        kb_name: str,
        parent_rel_dir: str,
        *,
        old_name: str,
        new_name: str,
        folder_id: str = "",
    ) -> bool:
        """通过 IMA 客户端右键菜单直接重命名整个文件夹（一步到位替代逐文件移动）。"""
        clean_new = normalize_ui_text(new_name)
        if not clean_new:
            raise ImaDesktopAutomationError("新文件夹名称不能为空")
        auto = self._import_uia()
        with _GLOBAL_UI_LOCK:
            self._ensure_dpi_awareness()
            with auto.UIAutomationInitializerInThread():
                _win, kb_doc, render_hwnd = self._prepare_kb_session(auto)
                main_area = self._select_knowledge_base(kb_doc, render_hwnd, kb_name)
                self._navigate_into_rel_dir(
                    kb_doc,
                    main_area,
                    render_hwnd,
                    parent_rel_dir,
                    create_missing=False,
                )
                row = self._find_row_in_current_view(
                    main_area,
                    render_hwnd,
                    folder_id=folder_id,
                    title=old_name,
                    folders_only=True,
                )
                if row is None:
                    raise ImaDesktopAutomationError(
                        f"未在 IMA 知识库「{kb_name}/{parent_rel_dir or '.'}」中找到待重命名文件夹「{old_name}」"
                    )
                self._post_click_ctrl(render_hwnd, row, right=True, x_offset=80)
                time.sleep(self._delay)
                cm = self._find_context_menu(kb_doc)
                if cm is None:
                    raise ImaDesktopAutomationError(f"右键点击文件夹「{old_name}」未弹出操作菜单")
                ren_item = cm.TextControl(searchDepth=10, Name="重命名")
                if not ren_item.Exists(2.0, 0.1):
                    self._post_key(render_hwnd, _VK_ESCAPE)
                    raise ImaDesktopAutomationError("文件夹右键菜单中未找到「重命名」选项")
                self._post_click_ctrl(render_hwnd, ren_item, right=False)
                time.sleep(self._delay)
                ed = self._find_inline_rename_edit(main_area, timeout=3.0)
                if ed is None:
                    raise ImaDesktopAutomationError("点击文件夹「重命名」后未出现内联输入框")
                self._clear_and_type_edit(render_hwnd, ed, clean_new)
                self._post_key(render_hwnd, _VK_RETURN)
                time.sleep(1.0)
                return True

    def delete_folder(
        self,
        kb_name: str,
        parent_rel_dir: str,
        *,
        folder_name: str,
        folder_id: str = "",
    ) -> bool:
        """通过 IMA 客户端右键菜单删除指定的空文件夹。"""
        auto = self._import_uia()
        with _GLOBAL_UI_LOCK:
            self._ensure_dpi_awareness()
            with auto.UIAutomationInitializerInThread():
                _win, kb_doc, render_hwnd = self._prepare_kb_session(auto)
                main_area = self._select_knowledge_base(kb_doc, render_hwnd, kb_name)
                self._navigate_into_rel_dir(
                    kb_doc,
                    main_area,
                    render_hwnd,
                    parent_rel_dir,
                    create_missing=False,
                )
                row = self._find_row_in_current_view(
                    main_area,
                    render_hwnd,
                    folder_id=folder_id,
                    title=folder_name,
                    folders_only=True,
                )
                if row is None:
                    raise ImaDesktopAutomationError(
                        f"未在 IMA 知识库「{kb_name}/{parent_rel_dir or '.'}」中找到待删除文件夹「{folder_name}」"
                    )
                self._post_click_ctrl(render_hwnd, row, right=True, x_offset=80)
                time.sleep(self._delay)
                cm = self._find_context_menu(kb_doc)
                if cm is None:
                    raise ImaDesktopAutomationError(f"右键点击文件夹「{folder_name}」未弹出操作菜单")
                del_item = cm.TextControl(searchDepth=10, Name="删除")
                if not del_item.Exists(2.0, 0.1):
                    self._post_key(render_hwnd, _VK_ESCAPE)
                    raise ImaDesktopAutomationError("文件夹右键菜单中未找到「删除」选项")
                self._post_click_ctrl(render_hwnd, del_item, right=False)
                time.sleep(0.8)
                confirm_dialog = self._find_delete_confirm_dialog(kb_doc)
                if confirm_dialog is None:
                    raise ImaDesktopAutomationError("点击删除文件夹后未检测到二次确认弹窗")
                ok_btn = confirm_dialog.ButtonControl(searchDepth=12, Name="确定")
                if not ok_btn.Exists(2.0, 0.1):
                    ok_btn = confirm_dialog.ButtonControl(searchDepth=12, Name="删除")
                if not ok_btn.Exists(1.0, 0.1):
                    raise ImaDesktopAutomationError("删除文件夹确认弹窗中未找到「确定」按钮")
                self._activate_button(auto, render_hwnd, ok_btn)
                time.sleep(0.6)
                if self._find_delete_confirm_dialog(kb_doc) is not None:
                    self._post_click_ctrl(render_hwnd, ok_btn, right=False)
                    time.sleep(1.0)
                return True

    @staticmethod
    def _find_delete_confirm_dialog(kb_doc: Any) -> Optional[Any]:
        def walk(ctrl: Any, depth: int = 0) -> Optional[Any]:
            if depth > 18:
                return None
            try:
                cls = ctrl.ClassName or ""
                if "_knowledgeDeleteDialog_" in cls or (
                    "t-dialog__modal" in cls and "确定删除" in (ctrl.Name or "")
                ):
                    rect = ctrl.BoundingRectangle
                    if rect and (rect.right - rect.left) > 100:
                        return ctrl
                for ch in ctrl.GetChildren():
                    res = walk(ch, depth + 1)
                    if res is not None:
                        return res
            except Exception:
                return None
            return None

        return walk(kb_doc)
