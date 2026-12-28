"""
暨大教务选课系统 (jwxk.jnu.edu.cn) 认证与基础 API 模块
支持：
1. 自动通过 Chrome/Cent Browser/Edge CDP (默认端口 9222) 提取完整 Cookie（含 HttpOnly）与 Token
2. 自动拉起调试浏览器等待人工登录（无需折腾验证码/逆向 CAS）
3. 兜底从 curl_input.txt 解析（兼容 Chrome / Edge / Cent Browser / Windows 双引号格式）
4. 自动获取学生信息、可选批次、官方开抢时间、服务器毫秒级对时与会话保活
"""

from __future__ import annotations

import asyncio
import contextlib
import email.utils
import json
import os
import re
import subprocess
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

BASE_URL = "https://jwxk.jnu.edu.cn/xsxkapp/sys/xsxkapp"
JWXK_HOME = "https://jwxk.jnu.edu.cn"
DEFAULT_CDP_PORT = 9222
CN_TZ = timezone(timedelta(hours=8))

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/150.0.0.0 Safari/537.36"
)

BROWSER_CANDIDATES = [
    r"D:\Cent Browser\CentBrowser\Application\chrome.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]


@dataclass
class AuthContext:
    cookie: str
    token: str
    student_code: str = ""
    campus: str = "2"
    student_name: str = ""
    referer: str = ""
    source: str = "unknown"  # "cdp" | "curl"
    batch_hints: Dict[str, Dict[str, str]] = field(default_factory=dict)
    course_type_hints: Dict[str, str] = field(default_factory=dict)

    def build_headers(self, batch_type: str = "02") -> Dict[str, str]:
        page = "curriculavariable.do" if batch_type == "01" else "grablessons.do"
        ref = self.referer or f"{BASE_URL}/*default/{page}?token={self.token}"
        return {
            "accept": "application/json, text/javascript, */*; q=0.01",
            "accept-language": "zh-CN,zh;q=0.9",
            "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
            "cookie": self.cookie,
            "dnt": "1",
            "language": "zh_cn",
            "origin": JWXK_HOME,
            "referer": ref,
            "token": self.token,
            "user-agent": DEFAULT_UA,
            "x-requested-with": "XMLHttpRequest",
        }


def load_auth_file(filepath: str | os.PathLike[str]) -> Optional[AuthContext]:
    """读取由本机 SSH 同步的认证态文件。"""
    try:
        data = json.loads(Path(filepath).expanduser().read_text("utf-8"))
        if not isinstance(data, dict) or not data.get("cookie") or not data.get("token"):
            return None
        return AuthContext(
            cookie=str(data["cookie"]),
            token=str(data["token"]),
            student_code=str(data.get("student_code") or ""),
            campus=str(data.get("campus") or "2"),
            student_name=str(data.get("student_name") or ""),
            referer=str(data.get("referer") or ""),
            source="sync",
            batch_hints=dict(data.get("batch_hints") or {}),
            course_type_hints=dict(data.get("course_type_hints") or {}),
        )
    except (OSError, ValueError, TypeError):
        return None


def find_browser_executable() -> Optional[str]:
    for path in BROWSER_CANDIDATES:
        if path and os.path.exists(path):
            return path
    return None


_LOCAL_TLS = threading.local()


def _get_local_session() -> requests.Session:
    """每线程独立本地 Session（trust_env=False），避免跨线程共享 requests.Session。"""
    sess = getattr(_LOCAL_TLS, "session", None)
    if sess is None:
        sess = requests.Session()
        sess.trust_env = False
        _LOCAL_TLS.session = sess
    return sess


def _cdp_host_urls(port: int) -> List[str]:
    return [f"http://127.0.0.1:{port}", f"http://[::1]:{port}"]


def cdp_base_url(port: int = DEFAULT_CDP_PORT) -> Optional[str]:
    """探测本地 CDP 端点（同时兼容 IPv4 127.0.0.1 与 IPv6 [::1]，避免 9222 被其他本地进程占用 IPv4 时误判）。"""
    sess = _get_local_session()
    for base in _cdp_host_urls(port):
        try:
            r = sess.get(f"{base}/json/version", timeout=0.4)
            if r.status_code == 200 and "webSocketDebuggerUrl" in r.text:
                return base
        except Exception:
            continue
    return None


def list_cdp_tabs(port: int = DEFAULT_CDP_PORT) -> Tuple[Optional[str], List[Dict[str, Any]]]:
    base = cdp_base_url(port)
    if not base:
        return None, []
    try:
        tabs = _get_local_session().get(f"{base}/json/list", timeout=1.5).json()
        return base, (tabs if isinstance(tabs, list) else [])
    except Exception:
        return base, []


def _fix_ws_url(ws_url: str, base: str) -> str:
    """若 CDP 实际监听在 IPv6 [::1]，修正 Chromium 返回的 ws://127.0.0.1 地址以免连错进程。"""
    if "[::1]" in base and "ws://127.0.0.1:" in ws_url:
        return ws_url.replace("ws://127.0.0.1:", "ws://[::1]:", 1)
    if "[::1]" in base and "ws://localhost:" in ws_url:
        return ws_url.replace("ws://localhost:", "ws://[::1]:", 1)
    return ws_url


def is_cdp_available(port: int = DEFAULT_CDP_PORT) -> bool:
    return cdp_base_url(port) is not None


_DEBUG_BROWSER_PIDS: Dict[int, int] = {}


async def _cdp_bring_tab_front(ws_url: str) -> None:
    import websockets
    async with websockets.connect(ws_url, max_size=4 * 1024 * 1024, open_timeout=3) as ws:
        await ws.send(json.dumps({"id": 1, "method": "Page.bringToFront", "params": {}}))
        with contextlib.suppress(Exception):
            await asyncio.wait_for(ws.recv(), timeout=1.5)


async def _cdp_browser_close(ws_url: str) -> bool:
    import websockets
    async with websockets.connect(ws_url, max_size=4 * 1024 * 1024, open_timeout=3) as ws:
        await ws.send(json.dumps({"id": 1, "method": "Browser.close", "params": {}}))
        with contextlib.suppress(Exception):
            await asyncio.wait_for(ws.recv(), timeout=1.5)
    return True


_WIN32_INITIALIZED = False


def _setup_win32_api():
    """在 64 位 Windows 下统一补全所有用到的 user32 / kernel32 函数 argtypes 与 restype。"""
    global _WIN32_INITIALIZED
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    if _WIN32_INITIALIZED:
        return user32, kernel32

    wndenumproc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [wndenumproc, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL
    user32.SwitchToThisWindow.argtypes = [wintypes.HWND, wintypes.BOOL]
    user32.SwitchToThisWindow.restype = None
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    user32.AttachThreadInput.restype = wintypes.BOOL
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD

    _WIN32_INITIALIZED = True
    return user32, kernel32


def _find_debug_browser_pids(port: int) -> set[int]:
    """通过进程命令行精准识别带 --remote-debugging-port={port} 或 .browser_profile 的调试浏览器 PID 集合。"""
    pids: set[int] = set()
    recorded = _DEBUG_BROWSER_PIDS.get(port)
    if recorded:
        pids.add(recorded)
    if os.name != "nt":
        return pids

    port_re = re.compile(rf"--remote-debugging-port={int(port)}(?:\b|$|\s)", re.IGNORECASE)
    profile_marker = ".browser_profile"

    # 优先尝试 psutil（如果已安装，耗时仅数毫秒）
    try:
        import psutil  # type: ignore
        matched_parents: set[int] = set()
        procs = []
        for p in psutil.process_iter(["pid", "ppid", "cmdline"]):
            cmdline = " ".join(p.info.get("cmdline") or [])
            if not cmdline:
                continue
            procs.append((p.info["pid"], p.info.get("ppid"), cmdline))
            if port_re.search(cmdline) or profile_marker in cmdline.lower():
                pids.add(int(p.info["pid"]))
                if p.info.get("ppid"):
                    matched_parents.add(int(p.info["ppid"]))
        for pid, ppid, _cmd in procs:
            if ppid in pids:
                pids.add(int(pid))
        return pids
    except Exception:
        pass

    # 回退使用 PowerShell CIM 查询 Win32_Process 命令行（隐藏控制台窗口）
    try:
        ps_cmd = (
            "Get-CimInstance Win32_Process | "
            "Where-Object { $_.CommandLine -and ("
            f"$_.CommandLine -match '--remote-debugging-port={int(port)}(\\b|$)' -or "
            "$_.CommandLine -like '*.browser_profile*'"
            ") } | ForEach-Object { \"$($_.ProcessId),$($_.ParentProcessId)\" }"
        )
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
            stderr=subprocess.DEVNULL,
            timeout=4,
            creationflags=creationflags,
            text=True,
        )
        for line in out.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = line.split(",")
            if parts and parts[0].strip().isdigit():
                pids.add(int(parts[0].strip()))
    except Exception:
        pass
    return pids


def _find_debug_browser_hwnds(port: int, tab_titles: Optional[List[str]] = None) -> List[int]:
    """仅通过调试浏览器真实进程 PID 精准定位顶级窗口 HWND，绝不按宽泛标题误伤日常浏览器。"""
    if os.name != "nt":
        return []
    import ctypes
    from ctypes import wintypes

    user32, _ = _setup_win32_api()
    target_pids = _find_debug_browser_pids(port)
    if not target_pids:
        return []

    pid_matches: List[int] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def enum_cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        cls_buf = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(hwnd, cls_buf, 128)
        if "Chrome_WidgetWin" not in cls_buf.value:
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value
        if "暨大选课工作台" in title or "Course Select" in title:
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in target_pids:
            pid_matches.append(hwnd)
        return True

    user32.EnumWindows(enum_cb, 0)
    return pid_matches


def _win32_raise_browser_window(port: int, tab_titles: Optional[List[str]] = None) -> bool:
    """在 64 位 Windows 下真正把调试浏览器窗口置顶弹出到 GUI 最前面。"""
    if os.name != "nt":
        return False
    try:
        import ctypes

        user32, kernel32 = _setup_win32_api()
        hwnds = _find_debug_browser_hwnds(port, tab_titles)
        if not hwnds:
            return False

        hwnd = hwnds[0]
        SW_SHOW = 5
        SW_RESTORE = 9
        HWND_TOPMOST = ctypes.c_void_p(-1)
        HWND_NOTOPMOST = ctypes.c_void_p(-2)
        SWP_NOMOVE = 0x0002
        SWP_NOSIZE = 0x0001
        SWP_SHOWWINDOW = 0x0040
        flags = SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW

        fg_hwnd = user32.GetForegroundWindow()
        fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
        cur_tid = kernel32.GetCurrentThreadId()
        tgt_tid = user32.GetWindowThreadProcessId(hwnd, None)

        attached_fg = False
        attached_tgt = False
        try:
            if fg_tid and fg_tid != cur_tid:
                attached_fg = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
            if tgt_tid and tgt_tid != cur_tid:
                attached_tgt = bool(user32.AttachThreadInput(cur_tid, tgt_tid, True))

            user32.ShowWindow(hwnd, SW_RESTORE if user32.IsIconic(hwnd) else SW_SHOW)
            user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, flags)
            user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, flags)
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
            user32.SwitchToThisWindow(hwnd, True)
        finally:
            if attached_tgt:
                user32.AttachThreadInput(cur_tid, tgt_tid, False)
            if attached_fg:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
        return True
    except Exception:
        return False


def bring_debug_browser_to_front(port: int = DEFAULT_CDP_PORT) -> bool:
    """把调试浏览器（及教务/登录标签页）置顶弹出到 GUI 窗口最前面。"""
    base, tabs = list_cdp_tabs(port)
    titles: List[str] = []
    if base and tabs:
        pages = [t for t in tabs if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
        jnu_or_cas = [
            t for t in pages
            if any(h in (t.get("url") or "") for h in ("jwxk.jnu.edu.cn", "icas.jnu.edu.cn", "/cas/login"))
        ]
        target = (jnu_or_cas or pages)[0] if (jnu_or_cas or pages) else None
        titles = [str(t.get("title") or "") for t in (jnu_or_cas or pages)]
        if target:
            with contextlib.suppress(Exception):
                asyncio.run(_cdp_bring_tab_front(_fix_ws_url(target["webSocketDebuggerUrl"], base)))
    return _win32_raise_browser_window(port, titles)


def minimize_debug_browser(port: int = DEFAULT_CDP_PORT) -> bool:
    """将调试浏览器最小化到任务栏（不遮挡界面，同时保持 CDP 9222 在线用于自动抓 Token 与无感续签）。"""
    if os.name != "nt":
        return False
    try:
        user32, _ = _setup_win32_api()
        hwnds = _find_debug_browser_hwnds(port)
        if not hwnds:
            return False
        SW_MINIMIZE = 6
        for hwnd in hwnds:
            user32.ShowWindow(hwnd, SW_MINIMIZE)
        return True
    except Exception:
        return False


def close_debug_browser(port: int = DEFAULT_CDP_PORT) -> bool:
    """优雅关闭调试浏览器（优先通过 CDP Browser.close，避免下次弹出“未正确关闭/恢复页面”提示）。"""
    base = cdp_base_url(port)
    closed = False
    if base:
        try:
            ver = _get_local_session().get(f"{base}/json/version", timeout=1.5).json()
            ws_url = ver.get("webSocketDebuggerUrl")
            if ws_url:
                closed = asyncio.run(_cdp_browser_close(_fix_ws_url(ws_url, base)))
        except Exception:
            pass

    if closed:
        for _ in range(15):
            time.sleep(0.1)
            if not is_cdp_available(port):
                _DEBUG_BROWSER_PIDS.pop(port, None)
                return True

    # 兜底：仅向精准匹配的调试浏览器窗口发送 WM_CLOSE（优雅关闭）
    if os.name == "nt":
        try:
            user32, _ = _setup_win32_api()
            WM_CLOSE = 0x0010
            hwnds = _find_debug_browser_hwnds(port)
            for hwnd in hwnds:
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            if hwnds:
                _DEBUG_BROWSER_PIDS.pop(port, None)
                return True
        except Exception:
            pass
    return closed


def launch_debug_browser(
    port: int = DEFAULT_CDP_PORT,
    profile_dir: Optional[str] = None,
    url: str = JWXK_HOME,
) -> bool:
    """启动带 --remote-debugging-port 的独立浏览器窗口并置顶弹出到 GUI 前面。"""
    if is_cdp_available(port):
        bring_debug_browser_to_front(port)
        return True
    exe = find_browser_executable()
    if not exe:
        print("[!] 未自动找到 Chrome / Cent Browser / Edge，请手动运行 打开调试浏览器.bat")
        return False
    if not profile_dir:
        profile_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".browser_profile")
    os.makedirs(profile_dir, exist_ok=True)
    args = [
        exe,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        url,
    ]
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _DEBUG_BROWSER_PIDS[port] = proc.pid
    for _ in range(25):
        time.sleep(0.25)
        if is_cdp_available(port):
            # 多次短间隔置顶，确保窗口完全创建并压过当前 GUI 窗口
            for delay in (0.15, 0.35):
                time.sleep(delay)
                if bring_debug_browser_to_front(port):
                    break
            return True
    return False


async def _cdp_extract_from_target(ws_url: str) -> Tuple[str, str, str, str, str]:
    """通过 CDP WebSocket 从目标页面提取 (cookie, token, student_code, campus, href)。"""
    import websockets

    async with websockets.connect(ws_url, max_size=16 * 1024 * 1024, open_timeout=5) as ws:
        msg_id = 0

        async def send_cmd(method: str, params: Optional[dict] = None) -> dict:
            nonlocal msg_id
            msg_id += 1
            req_id = msg_id
            await ws.send(json.dumps({"id": req_id, "method": method, "params": params or {}}))
            while True:
                raw = await asyncio.wait_for(ws.recv(), timeout=5)
                resp = json.loads(raw)
                if resp.get("id") == req_id:
                    return resp.get("result", {})

        # 1. 获取完整 Cookie（包含 HttpOnly）
        c_res = await send_cmd("Network.getCookies", {"urls": [JWXK_HOME]})
        cookies = c_res.get("cookies", [])
        cookie_str = "; ".join(f"{c['name']}={c['value']}" for c in cookies if c.get("name"))

        # 2. 读取页面 sessionStorage & URL
        js_expr = """(() => {
            let token = '';
            let studentCode = '';
            let campus = '';
            try { token = sessionStorage.getItem('token') || ''; } catch(e) {}
            try {
                const si = JSON.parse(sessionStorage.getItem('studentInfo') || '{}');
                studentCode = si.code || '';
                campus = si.campus || '';
            } catch(e) {}
            if (!token) {
                const m = location.href.match(/[?&]token=([^&#]+)/);
                if (m) token = decodeURIComponent(m[1]);
            }
            return JSON.stringify({
                href: location.href,
                token,
                studentCode,
                campus
            });
        })()"""
        ev_res = await send_cmd(
            "Runtime.evaluate",
            {"expression": js_expr, "returnByValue": True},
        )
        val_str = ev_res.get("result", {}).get("value", "{}")
        info = json.loads(val_str) if val_str else {}
        return (
            cookie_str,
            info.get("token", ""),
            info.get("studentCode", ""),
            info.get("campus", ""),
            info.get("href", ""),
        )


def try_extract_from_cdp(port: int = DEFAULT_CDP_PORT) -> Optional[AuthContext]:
    """尝试立刻从本地 CDP 调试浏览器抓取 Cookie 和 Token；未登录则返回 None。"""
    base, tabs = list_cdp_tabs(port)
    if not base or not tabs:
        return None

    # 优先选已经在选课系统页面的 tab
    candidates = [
        t for t in tabs
        if t.get("type") == "page"
        and "jwxk.jnu.edu.cn" in (t.get("url") or "")
        and t.get("webSocketDebuggerUrl")
    ]
    # 排序：包含 token / grablessons / curriculavariable / index 的优先
    def tab_score(t: dict) -> int:
        u = t.get("url") or ""
        score = 0
        if "token=" in u:
            score += 10
        if "grablessons" in u or "curriculavariable" in u:
            score += 5
        if "xsxkapp" in u:
            score += 2
        return score

    candidates.sort(key=tab_score, reverse=True)

    for tab in candidates:
        try:
            ws_url = _fix_ws_url(tab["webSocketDebuggerUrl"], base)
            cookie, token, stu_code, campus, href = asyncio.run(
                _cdp_extract_from_target(ws_url)
            )
            if cookie and token:
                return AuthContext(
                    cookie=cookie,
                    token=token,
                    student_code=stu_code,
                    campus=campus or "2",
                    referer=href,
                    source="cdp",
                )
        except Exception:
            continue
    return None


async def _cdp_reload_target(ws_url: str) -> bool:
    import websockets
    async with websockets.connect(ws_url, max_size=8 * 1024 * 1024, open_timeout=4) as ws:
        await ws.send(json.dumps({"id": 1, "method": "Page.reload", "params": {"ignoreCache": False}}))
        try:
            await asyncio.wait_for(ws.recv(), timeout=3)
        except Exception:
            pass
    return True


def reload_cdp_jnu_tab(port: int = DEFAULT_CDP_PORT) -> bool:
    """向调试浏览器中的教务系统标签页发送 Page.reload，尝试利用 CASTGC 无感续签 Token。"""
    base, tabs = list_cdp_tabs(port)
    if not base:
        return False
    try:
        for t in tabs:
            if t.get("type") == "page" and "jwxk.jnu.edu.cn" in (t.get("url") or "") and t.get("webSocketDebuggerUrl"):
                asyncio.run(_cdp_reload_target(_fix_ws_url(t["webSocketDebuggerUrl"], base)))
                return True
    except Exception:
        pass
    return False


async def watch_and_fast_assist_cdp(
    port: int = DEFAULT_CDP_PORT,
    preferred_keyword: str = "专业课选课轮次",
    login_credentials: Optional[Tuple[str, str]] = None,
    timeout_sec: float = 180.0,
    on_event=None,
) -> Dict[str, Any]:
    """
    毫秒级（复用持久 CDP WebSocket）登录后接力器：
    - 绝不触碰/识别/绕过滑块验证码！
    - 在 CAS 登录页被动监听滑块容器/文案消失与账号密码就绪，页内去重单次点击「立即登录」；
    - 跳到 jwxk.jnu.edu.cn 后，自动勾选「专业课选课轮次」→ 点「确认」→ 点「开始选课」；
    - 定期巡检新打开的 jwxk 标签页，进入选课页后短暂等待 studentInfo 就绪后返回提取 Cookie 与 Token！
    """
    import websockets

    async def emit(stage: str, message: str):
        if on_event:
            try:
                res = on_event(stage, message)
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                pass

    probe_js = """(() => {
        const href = location.href || '';
        const isCasUrl = u => u.includes('icas.jnu.edu.cn') || u.includes('/cas/login');
        const visible = el => {
            if (!el) return false;
            const st = getComputedStyle(el);
            if (st.visibility === 'hidden' || st.display === 'none' || st.opacity === '0') return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const hasVisibleCaptcha = () => {
            const sels = ['#captcha', '.yidun_panel', '.yidun_popup', '.yidun_modal', '.yidun_bgimg', '[class*="yidun_pop"]'];
            for (const s of sels) {
                const els = document.querySelectorAll(s);
                for (const el of els) {
                    if (visible(el)) return true;
                }
            }
            const txt = document.body ? (document.body.innerText || '') : '';
            if (/向右拖动滑块|填充拼图|请完成安全验证|滑动验证/.test(txt)) return true;
            return false;
        };

        const captchaPassed = () => {
            const token = document.querySelector('input[name="NECaptchaValidate"], input#NECaptchaValidate');
            if (token && token.value.trim()) return true;
            return !!document.querySelector('.yidun--success, .yidun_success, [data-validate="success"]');
        };

        if (isCasUrl(href)) {
            const capHidden = !hasVisibleCaptcha();
            const capPassed = captchaPassed();
            const captchaReady = capHidden || capPassed;
            const un = document.querySelector('#un');
            const pd = document.querySelector('#pd');
            const formReady = !!(un && pd && visible(un) && visible(pd));
            const autofilled = !!(pd && (pd.value.length > 0 || (pd.matches && pd.matches(':-webkit-autofill')))) &&
                !!(un && (un.value.trim().length > 0 || (un.matches && un.matches(':-webkit-autofill'))));
            const loginBtn = document.querySelector('#index_login_btn input.login_box_landing_btn, #index_login_btn, button[type=submit]');
            const hasLoginBtn = !!(loginBtn && visible(loginBtn));
            const readyToClick = captchaReady && formReady && autofilled && hasLoginBtn;

            // 统一页内单点锁，防止 MutationObserver 与 Python 主循环双重触发 click()
            if (!window.__jnuFastClickHook3) {
                window.__jnuFastClickHook3 = true;
                window.__jnuLoginClickedAt = window.__jnuLoginClickedAt || 0;
                const tryClick = () => {
                    if (!isCasUrl(location.href || '')) return;
                    if (Date.now() - (window.__jnuLoginClickedAt || 0) < 2500) return;
                    if (hasVisibleCaptcha() && !captchaPassed()) return;
                    const u = document.querySelector('#un');
                    const p = document.querySelector('#pd');
                    const b = document.querySelector('#index_login_btn input.login_box_landing_btn, #index_login_btn, button[type=submit]');
                    if (u && p && visible(u) && visible(p) && b && visible(b)) {
                        const uOk = u.value.trim().length > 0 || (u.matches && u.matches(':-webkit-autofill'));
                        const pOk = p.value.length > 0 || (p.matches && p.matches(':-webkit-autofill'));
                        if (uOk && pOk) {
                            window.__jnuLoginClickedAt = Date.now();
                            window.__jnuLoginJustClicked = true;
                            b.click();
                        }
                    }
                };
                const target = document.querySelector('#login_content') || document.body;
                const obs = new MutationObserver(tryClick);
                obs.observe(target, {subtree: true, childList: true, attributes: true, attributeFilter: ['style', 'class', 'value']});
                const iv = setInterval(() => {
                    if (!isCasUrl(location.href || '')) { clearInterval(iv); obs.disconnect(); return; }
                    tryClick();
                }, 20);
                tryClick();
            }
            const hookClicked = !!window.__jnuLoginJustClicked;
            if (hookClicked) window.__jnuLoginJustClicked = false;
            const recentlyClicked = (Date.now() - (window.__jnuLoginClickedAt || 0)) < 2500;
            return JSON.stringify({
                page: 'cas', href, capHidden, capPassed, formReady, autofilled, hasLoginBtn,
                readyToClick, hookClicked, recentlyClicked
            });
        }

        if (href.includes('grablessons.do') || href.includes('curriculavariable.do')) {
            let token = '';
            let hasStudentInfo = false;
            try { token = sessionStorage.getItem('token') || ''; } catch(e) {}
            try {
                const si = JSON.parse(sessionStorage.getItem('studentInfo') || '{}');
                hasStudentInfo = !!(si && si.code);
            } catch(e) {}
            if (!token) {
                const m = href.match(/[?&]token=([^&#]+)/);
                if (m) token = decodeURIComponent(m[1]);
            }
            return JSON.stringify({page: 'course', href, hasToken: !!token, hasStudentInfo});
        }

        if (href.includes('jwxk.jnu.edu.cn')) {
            const radios = [...document.querySelectorAll('input[type=radio][name="electiveBatchSelect"]')].filter(r => !r.disabled);
            const confirmBtn = [...document.querySelectorAll('button,a,input[type=button]')].find(el => visible(el) && ((el.innerText || el.value || '').trim() === '确认'));
            const startBtn = document.querySelector('#courseBtn');
            let hasToken = false;
            let hasStudentInfo = false;
            try { hasToken = !!sessionStorage.getItem('token'); } catch(e) {}
            try {
                const si = JSON.parse(sessionStorage.getItem('studentInfo') || '{}');
                hasStudentInfo = !!(si && si.code);
            } catch(e) {}
            return JSON.stringify({
                page: 'jwxk_home',
                href,
                hasModal: !!(radios.length && confirmBtn),
                hasStartBtn: !!(startBtn && visible(startBtn)),
                hasToken,
                hasStudentInfo
            });
        }

        return JSON.stringify({page: 'other', href});
    })()"""

    fill_credentials_js = ""
    if login_credentials:
        saved_username = json.dumps(login_credentials[0], ensure_ascii=False)
        saved_password = json.dumps(login_credentials[1], ensure_ascii=False)
        fill_credentials_js = f"""(() => {{
            const visible = el => {{
                if (!el) return false;
                const st = getComputedStyle(el);
                if (st.visibility === 'hidden' || st.display === 'none' || st.opacity === '0') return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            }};
            const username = {saved_username};
            const password = {saved_password};
            const user = document.querySelector('#un') ||
                [...document.querySelectorAll('input[type="text"], input[type="email"], input[type="tel"]')]
                    .find(el => visible(el) && !el.disabled && el.type !== 'hidden');
            const pass = document.querySelector('#pd') ||
                [...document.querySelectorAll('input[type="password"]')]
                    .find(el => visible(el) && !el.disabled);
            const setValue = (el, value) => {{
                if (!el || !value || el.value || (el.matches && el.matches(':-webkit-autofill'))) return;
                const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
                if (setter) setter.call(el, value);
                else el.value = value;
                el.dispatchEvent(new Event('input', {{bubbles: true}}));
                el.dispatchEvent(new Event('change', {{bubbles: true}}));
            }};
            setValue(user, username);
            setValue(pass, password);
            return true;
        }})()"""

    click_login_js = """(() => {
        if (Date.now() - (window.__jnuLoginClickedAt || 0) < 2500) return false;
        const token = document.querySelector('input[name="NECaptchaValidate"], input#NECaptchaValidate');
        const captchaPassed = !!((token && token.value.trim()) ||
            document.querySelector('.yidun--success, .yidun_success, [data-validate="success"]'));
        if (document.querySelector('#captcha, .yidun_panel, .yidun_popup, .yidun_modal, .yidun_bgimg, [class*="yidun_pop"]') &&
            !captchaPassed) return false;
        const visible = el => {
            if (!el) return false;
            const st = getComputedStyle(el);
            if (st.visibility === 'hidden' || st.display === 'none' || st.opacity === '0') return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        };
        const loginBtn = document.querySelector('#index_login_btn input.login_box_landing_btn, #index_login_btn, button[type=submit]');
        if (loginBtn && visible(loginBtn)) {
            window.__jnuLoginClickedAt = Date.now();
            loginBtn.click();
            return true;
        }
        return false;
    })()"""

    click_batch_js = f"""(() => {{
        const visible = el => !!el && el.offsetParent !== null && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none';
        const kw = {json.dumps(preferred_keyword, ensure_ascii=False)};
        const radios = [...document.querySelectorAll('input[type=radio][name="electiveBatchSelect"]')].filter(r => !r.disabled);
        let target = radios.find(r => (r.closest('tr')?.innerText || '').includes(kw));
        if (!target) target = radios.find(r => (r.closest('tr')?.innerText || '').includes('专业课'));
        if (!target && radios.length) target = radios[radios.length - 1];
        const confirmBtn = [...document.querySelectorAll('button,a,input[type=button]')].find(el => visible(el) && ((el.innerText || el.value || '').trim() === '确认'));
        if (target && confirmBtn) {{
            if (!target.checked) target.click();
            confirmBtn.click();
            return (target.closest('tr')?.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 42);
        }}
        return '';
    }})()"""

    click_start_js = """(() => {
        const visible = el => !!el && el.offsetParent !== null && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none';
        const btn = document.querySelector('#courseBtn');
        if (btn && visible(btn)) { btn.click(); return true; }
        return false;
    })()"""

    def pick_best_tab(tabs: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        pages = [t for t in tabs if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]

        def score(t: Dict[str, Any]) -> int:
            u = t.get("url") or ""
            if "grablessons.do" in u or "curriculavariable.do" in u:
                return 30 + (10 if "token=" in u else 0)
            if "jwxk.jnu.edu.cn" in u:
                return 20 + (5 if "token=" in u else 0)
            if "icas.jnu.edu.cn" in u or "/cas/login" in u:
                return 10
            return 0

        scored = [(score(t), t) for t in pages]
        scored = [x for x in scored if x[0] > 0]
        if not scored:
            return None
        scored.sort(key=lambda x: x[0], reverse=True)
        return scored[0][1]

    deadline = time.monotonic() + timeout_sec
    last_stage = ""
    clicked_login_at = 0.0
    clicked_batch_at = 0.0
    clicked_start_at = 0.0
    last_tab_scan = 0.0
    course_token_since = 0.0
    home_token_since = 0.0
    ws = None
    ws_target_url = ""
    msg_id = 0

    async def eval_on_ws(sock, expr: str):
        nonlocal msg_id
        msg_id += 1
        rid = msg_id
        await sock.send(json.dumps({
            "id": rid,
            "method": "Runtime.evaluate",
            "params": {"expression": expr, "returnByValue": True},
        }))
        while True:
            raw = await asyncio.wait_for(sock.recv(), timeout=3)
            msg = json.loads(raw)
            if msg.get("id") == rid:
                return msg.get("result", {}).get("result", {}).get("value")

    try:
        while time.monotonic() < deadline:
            now = time.monotonic()
            # 1. 连接目标标签页，或定期巡检是否新开了更高优先级的 jwxk 选课标签页
            if ws is None or (now - last_tab_scan >= 0.8):
                last_tab_scan = now
                base, tabs = await asyncio.to_thread(list_cdp_tabs, port)
                if not base:
                    return {"ok": False, "stage": "no_cdp", "message": f"未检测到调试浏览器 (CDP :{port})"}
                pick = pick_best_tab(tabs)
                if not pick:
                    if ws is None:
                        await asyncio.sleep(0.15)
                        continue
                else:
                    new_ws_url = _fix_ws_url(pick["webSocketDebuggerUrl"], base)
                    if ws is None or new_ws_url != ws_target_url:
                        if ws is not None:
                            with contextlib.suppress(Exception):
                                await ws.close()
                            ws = None
                        ws_target_url = new_ws_url
                        try:
                            ws = await websockets.connect(ws_target_url, max_size=8 * 1024 * 1024, open_timeout=3)
                            home_token_since = 0.0
                            course_token_since = 0.0
                        except Exception:
                            ws = None
                            await asyncio.sleep(0.15)
                            continue

            try:
                raw_state = await eval_on_ws(ws, probe_js)
                st = json.loads(raw_state) if isinstance(raw_state, str) else {}
            except Exception:
                # 跨域名跳转瞬间（icas -> jwxk）上下文可能重建，立刻重连
                with contextlib.suppress(Exception):
                    await ws.close()
                ws = None
                await asyncio.sleep(0.06)
                continue

            page_kind = st.get("page")

            if page_kind == "cas":
                if fill_credentials_js:
                    await eval_on_ws(ws, fill_credentials_js)
                home_token_since = 0.0
                course_token_since = 0.0
                if st.get("hookClicked"):
                    clicked_login_at = now
                    last_stage = "clicked_login"
                    await emit("clicked_login", "滑块已收起且密码就绪，已自动点击「立即登录」跳转中...")
                elif st.get("readyToClick") and not st.get("recentlyClicked") and (now - clicked_login_at > 2.5):
                    clicked = await eval_on_ws(ws, click_login_js)
                    if clicked:
                        clicked_login_at = now
                        last_stage = "clicked_login"
                        await emit("clicked_login", "滑块已收起且密码就绪，已瞬间点击「立即登录」跳转中...")
                elif not st.get("readyToClick") and not st.get("recentlyClicked"):
                    if last_stage != "waiting_captcha":
                        last_stage = "waiting_captcha"
                        await emit("waiting_captcha", "等待手动划完滑块并填好密码，完成后将自动点击登录！")
                await asyncio.sleep(0.04)
                continue

            if page_kind == "jwxk_home":
                course_token_since = 0.0
                if st.get("hasModal") and (now - clicked_batch_at > 1.0):
                    home_token_since = 0.0
                    chosen = await eval_on_ws(ws, click_batch_js)
                    if chosen:
                        clicked_batch_at = now
                        last_stage = "confirmed_batch"
                        await emit("confirmed_batch", f"已秒选「{chosen}」并确认，准备进入选课页...")
                elif st.get("hasStartBtn") and (now - clicked_start_at > 1.0):
                    home_token_since = 0.0
                    clicked = await eval_on_ws(ws, click_start_js)
                    if clicked:
                        clicked_start_at = now
                        last_stage = "clicked_start"
                        await emit("clicked_start", "已秒点「开始选课」，正在跳转抓 Token...")
                elif st.get("hasToken") and not st.get("hasModal") and not st.get("hasStartBtn"):
                    if home_token_since == 0.0:
                        home_token_since = now
                    elif now - home_token_since >= 3.5:
                        await emit("ready", "已在选课首页获取到有效 Token，正在提取登录态...")
                        return {"ok": True, "stage": "ready", "href": st.get("href", ""), "message": "已自动完成登录接力并提取 Token！"}
                await asyncio.sleep(0.04)
                continue

            if page_kind == "course" and st.get("hasToken"):
                if course_token_since == 0.0:
                    course_token_since = now
                if st.get("hasStudentInfo") or (now - course_token_since >= 1.8):
                    await emit("ready", "已进入选课页面，正在提取完整 Cookie 与 Token...")
                    return {"ok": True, "stage": "ready", "href": st.get("href", ""), "message": "已自动完成登录接力并进入选课页面！"}
                await asyncio.sleep(0.08)
                continue

            await asyncio.sleep(0.08)

        return {"ok": False, "stage": "timeout", "message": "等待登录接力超时，请重新点击「自动点登录 / 进选课」"}
    finally:
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()


def wait_for_cdp_login(
    port: int = DEFAULT_CDP_PORT,
    auto_launch: bool = True,
    timeout_sec: int = 300,
) -> Optional[AuthContext]:
    """确保调试浏览器已打开，并轮询等待用户登录进入选课页面后自动抓取认证信息。"""
    if not is_cdp_available(port):
        if not auto_launch:
            return None
        print(f"[*] 未检测到 CDP 端口 {port}，正在启动调试浏览器...")
        if not launch_debug_browser(port=port):
            return None

    auth = try_extract_from_cdp(port)
    if auth:
        return auth

    print(f"[*] 已连接调试浏览器 (端口 {port})，等待你在浏览器中登录暨大选课系统...")
    print("    提示：扫码/账号登录并进入选课主界面（URL 出现 xsxkapp）后将自动继续，按 Ctrl+C 取消。")
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        auth = try_extract_from_cdp(port)
        if auth:
            print("[+] 已从浏览器自动捕获最新 Cookie 与 Token！")
            return auth
        time.sleep(1.2)
    return None


def _normalize_curl_text(text: str) -> str:
    """兼容 Windows cmd (`Copy as cURL (cmd)` 的 `^"` / `^\\n` / `^%`) 与 `curl.exe`。"""
    s = (text or "").replace("\r\n", "\n")
    # 检测 Windows cmd 转义特征（^" 或行尾续行 ^）
    if '^"' in s or re.search(r"\^\s*\n", s):
        s = re.sub(r"\^\s*\n", " ", s)
        s = re.sub(r"\^([^\n])", r"\1", s)
    # 兼容 bash 反斜杠续行
    s = re.sub(r"\\\s*\n", " ", s)
    return s


def parse_curl_text(text: str) -> Optional[AuthContext]:
    """从 cURL 文本提取 Cookie、Token、studentCode、批次与课程类型映射。"""
    if not text or not text.strip():
        return None
    norm = _normalize_curl_text(text)

    # 兼容 curl / curl.exe、单引号/双引号/无引号 URL
    curl_blocks = re.split(r"(?=curl(?:\.exe)?\s+['\"]?https?://)", norm, flags=re.IGNORECASE)

    cookie = ""
    token = ""
    referer = ""
    student_code = ""
    campus = "2"
    batch_hints: Dict[str, Dict[str, str]] = {}
    course_type_hints: Dict[str, str] = {}

    for block in curl_blocks:
        if "jwxk.jnu.edu.cn" not in block:
            continue

        # Cookie: 兼容 -H 'cookie: ...' / -H "cookie: ..." / -b '...' / -b "..."
        if not cookie:
            for pat in [
                r"(?:-H|--header)\s+'cookie:\s*([^']+)'",
                r'(?:-H|--header)\s+"cookie:\s*([^"]+)"',
                r"(?:-b|--cookie)\s+'([^']+)'",
                r'(?:-b|--cookie)\s+"([^"]+)"',
            ]:
                m = re.search(pat, block, re.IGNORECASE)
                if m:
                    cookie = m.group(1).strip()
                    break

        # Token
        if not token:
            for pat in [
                r"(?:-H|--header)\s+'token:\s*([^']+)'",
                r'(?:-H|--header)\s+"token:\s*([^"]+)"',
            ]:
                m = re.search(pat, block, re.IGNORECASE)
                if m:
                    token = m.group(1).strip()
                    break

        # Referer (也可兜底提取 token)
        if not referer:
            m = re.search(r"(?:-H|--header)\s+['\"]referer:\s*([^'\"]+)['\"]", block, re.IGNORECASE)
            if m:
                referer = m.group(1).strip()
                if not token:
                    tm = re.search(r"[?&]token=([^&#\s]+)", referer)
                    if tm:
                        token = urllib.parse.unquote(tm.group(1))

        # URL 也可兜底提取 studentCode（如 /student/2025000000.do）
        if not student_code:
            sm = re.search(r"/student/(\d+)\.do", block)
            if sm:
                student_code = sm.group(1)

        # Body data
        dm = re.search(r"(?:--data-raw|--data-binary|--data|-d)\s+['\"]([^'\"]+)['\"]", block)
        if not dm:
            continue
        raw_data = dm.group(1)

        for param_name in ("querySetting", "addParam"):
            pm = re.search(rf"{param_name}=([^&]+)", raw_data)
            if not pm:
                continue
            try:
                param_json = json.loads(urllib.parse.unquote(pm.group(1)))
            except Exception:
                continue
            data = param_json.get("data", {})
            sc = str(data.get("studentCode") or "")
            bc = str(data.get("electiveBatchCode") or "")
            tct = str(data.get("teachingClassType") or "")
            cid = str(data.get("teachingClassId") or "")
            cp = str(data.get("campus") or "")
            if sc and not student_code:
                student_code = sc
            if cp:
                campus = cp
            if bc:
                batch_hints[bc] = {"teachingClassType": tct, "campus": cp or campus}
            if param_name == "addParam" and cid and tct:
                course_type_hints[cid] = tct
            break

    if not cookie or not token:
        return None

    return AuthContext(
        cookie=cookie,
        token=token,
        student_code=student_code,
        campus=campus,
        referer=referer,
        source="curl",
        batch_hints=batch_hints,
        course_type_hints=course_type_hints,
    )


def parse_curl_file(filepath: str) -> Optional[AuthContext]:
    """从 curl_input.txt 提取 Cookie、Token、studentCode、批次与课程类型映射。"""
    if not os.path.exists(filepath):
        return None
    with open(filepath, "r", encoding="utf-8") as f:
        return parse_curl_text(f.read())


def verify_student_status(
    auth: AuthContext,
    fallback_student_code: str = "",
    timeout: float = 8.0,
) -> Tuple[str, Optional[Dict[str, Any]], str]:
    """
    验证 Cookie/Token 是否存活，明确区分：
      - ("ok", data, "")
      - ("auth_fail", None, reason): 301/302/401/403、CAS/登录 HTML、JSON code=302/401/403 或明确失效提示
      - ("transient", None, reason): 超时、网络抖动、5xx/429 等瞬时异常
    """
    stu_code = auth.student_code or fallback_student_code
    if not stu_code:
        return "auth_fail", None, "缺少学号(studentCode)"
    url = f"{BASE_URL}/student/{stu_code}.do?timestamp={int(time.time() * 1000)}"
    try:
        r = requests.get(url, headers=auth.build_headers(), timeout=timeout, allow_redirects=False)
    except requests.RequestException as e:
        return "transient", None, f"网络异常: {e}"
    except Exception as e:
        return "transient", None, f"请求异常: {e}"

    if r.status_code in (301, 302, 303, 307, 308, 401, 403):
        return "auth_fail", None, f"HTTP {r.status_code} 登录态失效"
    if r.status_code >= 500 or r.status_code == 429:
        return "transient", None, f"HTTP {r.status_code} 服务端繁忙"

    txt = r.text or ""
    low = txt.lower()
    if "<html" in low or "<!doctype html" in low:
        if "统一身份认证" in txt or "icas.jnu.edu.cn" in low or "/cas/login" in low or "login" in low:
            return "auth_fail", None, "服务端返回登录页 HTML"
        return "transient", None, f"HTTP {r.status_code} 返回非预期 HTML"

    if r.status_code != 200:
        return "transient", None, f"HTTP {r.status_code}"

    try:
        j = r.json()
    except Exception:
        return "transient", None, "非 JSON 响应"

    code = str(j.get("code", ""))
    msg = str(j.get("msg") or "")
    if code == "1" and isinstance(j.get("data"), dict):
        data = j["data"]
        auth.student_code = str(data.get("code") or stu_code)
        auth.campus = str(data.get("campus") or auth.campus or "2")
        auth.student_name = str(data.get("name") or "")
        return "ok", data, ""

    ml = msg.lower()
    if code in ("302", "401", "403") or any(k in ml for k in ("登录失效", "未登录", "请先登录", "token过期", "token失效", "expired", "重新登录")):
        return "auth_fail", None, f"认证失效(code={code}): {msg}"
    return "transient", None, f"接口返回异常(code={code}): {msg}"


def verify_and_fetch_student(
    auth: AuthContext,
    fallback_student_code: str = "",
    timeout: float = 8.0,
) -> Optional[Dict[str, Any]]:
    """验证 Cookie/Token 是否存活，并返回学生信息 + 全部选课批次列表。"""
    status, data, _reason = verify_student_status(auth, fallback_student_code, timeout=timeout)
    return data if status == "ok" else None


def get_valid_auth(
    source: str = "auto",
    cdp_port: int = DEFAULT_CDP_PORT,
    curl_file: str = "curl_input.txt",
    fallback_student_code: str = "",
    wait_cdp_if_needed: bool = True,
) -> Tuple[AuthContext, Dict[str, Any]]:
    """
    获取已验证有效的 AuthContext 和 student_data。
    source:
      - "auto": 优先 CDP（如果已登录且有效）-> 其次 curl_input.txt（如果有效）-> 否则拉起/等待 CDP 登录
      - "cdp":  强制使用 CDP
      - "curl": 强制使用 curl_input.txt
    """
    base_dir = os.path.dirname(os.path.abspath(__file__))
    curl_path = curl_file if os.path.isabs(curl_file) else os.path.join(base_dir, curl_file)

    if source in ("auto", "cdp"):
        cdp_auth = try_extract_from_cdp(cdp_port)
        if cdp_auth:
            stu = verify_and_fetch_student(cdp_auth, fallback_student_code)
            if stu:
                print(f"[+] 通过浏览器 CDP 自动认证成功: {cdp_auth.student_name} ({cdp_auth.student_code})")
                return cdp_auth, stu
            else:
                print("[!] 浏览器 CDP 抓到了 Token，但已失效，继续检查...")

    if source in ("auto", "curl"):
        curl_auth = parse_curl_file(curl_path)
        if curl_auth:
            stu = verify_and_fetch_student(curl_auth, fallback_student_code)
            if stu:
                print(f"[+] 通过 {os.path.basename(curl_path)} 认证成功: {curl_auth.student_name} ({curl_auth.student_code})")
                return curl_auth, stu
            else:
                print(f"[!] {os.path.basename(curl_path)} 中的 Cookie/Token 已过期或无效。")

    synced_path = os.environ.get("COURSEGY_AUTH_FILE", os.path.expanduser("~/.coursegy/auth.json"))
    if source == "auto":
        synced_auth = load_auth_file(synced_path)
        if synced_auth:
            stu = verify_and_fetch_student(synced_auth, fallback_student_code)
            if stu:
                print(f"[+] 通过同步凭证认证成功: {synced_auth.student_name} ({synced_auth.student_code})")
                return synced_auth, stu

    if source in ("auto", "cdp") and wait_cdp_if_needed:
        cdp_auth = wait_for_cdp_login(port=cdp_port, auto_launch=True)
        if cdp_auth:
            stu = verify_and_fetch_student(cdp_auth, fallback_student_code)
            if stu:
                print(f"[+] 登录完成并验证成功: {cdp_auth.student_name} ({cdp_auth.student_code})")
                return cdp_auth, stu

    raise RuntimeError(
        "无法获取有效的 Cookie/Token。\n"
        "方式 1（推荐）：运行 打开调试浏览器.bat 并在里面登录 https://jwxk.jnu.edu.cn\n"
        "方式 2（备用）：在浏览器 F12 复制任意选课请求为 cURL，粘贴到 curl_input.txt"
    )


def get_selectable_batches(student_data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """筛选当前学生可选（canSelect == '1'）的批次。"""
    batches = student_data.get("electiveBatchList") or []
    return [b for b in batches if str(b.get("canSelect")) == "1"]


def sync_server_time_offset(auth: Optional[AuthContext] = None, samples: int = 3) -> Tuple[float, float]:
    """
    校准服务器与本机的时间差。
    返回: (offset_sec, best_rtt_ms)
      其中 server_time ≈ time.time() + offset_sec
    若全部采样均未获取到有效 server_ts，则抛 RuntimeError，绝不返回假绿灯。
    """
    if auth and auth.student_code:
        url = f"{BASE_URL}/student/{auth.student_code}.do"
        headers = auth.build_headers()
    else:
        url = JWXK_HOME
        headers = {"user-agent": DEFAULT_UA}

    best_rtt: Optional[float] = None
    best_offset: Optional[float] = None

    with requests.Session() as s:
        s.headers.update(headers)

        # 先做一次暖机连接
        try:
            s.get(url, params={"timestamp": int(time.time() * 1000)}, timeout=5, allow_redirects=False)
        except Exception:
            pass

        for _ in range(max(1, samples)):
            t0 = time.time()
            try:
                r = s.get(url, params={"timestamp": int(t0 * 1000)}, timeout=5, allow_redirects=False)
                t1 = time.time()
            except Exception:
                continue
            rtt = t1 - t0
            mid = (t0 + t1) / 2.0

            server_ts = None
            date_hdr = r.headers.get("Date")
            if date_hdr:
                try:
                    server_ts = email.utils.parsedate_to_datetime(date_hdr).timestamp()
                except Exception:
                    pass
            if server_ts is None:
                try:
                    batches = (r.json().get("data") or {}).get("electiveBatchList") or []
                    if batches and batches[0].get("currentTime"):
                        dt = datetime.strptime(batches[0]["currentTime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=CN_TZ)
                        server_ts = dt.timestamp()
                except Exception:
                    pass

            if server_ts is not None and (best_rtt is None or rtt < best_rtt):
                # HTTP Date 为整秒向下取整，+0.5s 期望修正误差可把单次采样误差压到 ±0.5s 内
                best_rtt = rtt
                best_offset = (server_ts + 0.5) - mid

        # 进一步抓一次整秒跳变（最多耗时 ~1.1s），可将对时精度提高到 ~50ms！
        try:
            r0 = s.get(url, params={"timestamp": int(time.time() * 1000)}, timeout=3, allow_redirects=False)
            d0 = r0.headers.get("Date")
            if d0:
                deadline = time.time() + 1.3
                while time.time() < deadline:
                    ta = time.time()
                    ri = s.get(url, params={"timestamp": int(ta * 1000)}, timeout=3, allow_redirects=False)
                    tb = time.time()
                    di = ri.headers.get("Date")
                    if di and di != d0:
                        srv_ts = email.utils.parsedate_to_datetime(di).timestamp()
                        best_offset = srv_ts - ((ta + tb) / 2.0)
                        best_rtt = (tb - ta) if best_rtt is None else min(best_rtt, tb - ta)
                        break
                    time.sleep(0.05)
        except Exception:
            pass

    if best_rtt is None or best_offset is None:
        raise RuntimeError("教务服务器对时失败：未获取到有效的服务端时间戳，请检查网络连通性")

    return best_offset, best_rtt * 1000.0


def fetch_selected_courses(
    auth: AuthContext,
    batch_code: str,
    batch_type: str = "02",
    timeout: float = 8.0,
) -> List[Dict[str, Any]]:
    """查询当前批次已选上的课程（正选用 courseResult.do，预选用 volunteerResult.do）。失败抛异常，绝不静默返回空列表。"""
    ep = "volunteerResult.do" if batch_type == "01" else "courseResult.do"
    url = f"{BASE_URL}/elective/{ep}"
    params = {
        "studentCode": auth.student_code,
        "electiveBatchCode": batch_code,
        "timestamp": int(time.time() * 1000),
    }
    try:
        r = requests.get(
            url,
            params=params,
            headers=auth.build_headers(batch_type),
            timeout=timeout,
            allow_redirects=False,
        )
    except Exception as e:
        raise RuntimeError(f"拉取官方已选课表网络异常: {e}") from e

    if r.status_code in (301, 302, 303, 307, 308, 401, 403):
        raise RuntimeError(f"拉取官方已选课表失败：登录态已失效 (HTTP {r.status_code})")
    if r.status_code != 200:
        raise RuntimeError(f"拉取官方已选课表失败 (HTTP {r.status_code})")

    txt = r.text or ""
    if "<html" in txt.lower() or "<!doctype html" in txt.lower():
        raise RuntimeError("拉取官方已选课表失败：返回 HTML（可能登录已过期）")

    try:
        j = r.json()
    except Exception as e:
        raise RuntimeError(f"拉取官方已选课表失败：响应非 JSON ({e})") from e

    if str(j.get("code")) != "1":
        raise RuntimeError(f"拉取官方已选课表失败 (code={j.get('code')}): {j.get('msg') or '未知错误'}")

    return j.get("dataList") or []
