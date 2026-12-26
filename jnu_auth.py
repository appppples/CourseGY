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
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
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


def find_browser_executable() -> Optional[str]:
    for path in BROWSER_CANDIDATES:
        if path and os.path.exists(path):
            return path
    return None


_LOCAL_SESSION = requests.Session()
_LOCAL_SESSION.trust_env = False


def _cdp_host_urls(port: int) -> List[str]:
    return [f"http://127.0.0.1:{port}", f"http://[::1]:{port}"]


def cdp_base_url(port: int = DEFAULT_CDP_PORT) -> Optional[str]:
    """探测本地 CDP 端点（同时兼容 IPv4 127.0.0.1 与 IPv6 [::1]，避免 9222 被其他本地进程占用 IPv4 时误判）。"""
    for base in _cdp_host_urls(port):
        try:
            r = _LOCAL_SESSION.get(f"{base}/json/version", timeout=0.4)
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
        tabs = _LOCAL_SESSION.get(f"{base}/json/list", timeout=1.5).json()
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


def launch_debug_browser(
    port: int = DEFAULT_CDP_PORT,
    profile_dir: Optional[str] = None,
    url: str = JWXK_HOME,
) -> bool:
    """启动带 --remote-debugging-port 的独立浏览器窗口（不干扰你日常使用的浏览器）。"""
    if is_cdp_available(port):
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
    subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(20):
        time.sleep(0.3)
        if is_cdp_available(port):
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


async def _cdp_assist_target(ws_url: str, preferred_keyword: str = "专业课选课轮次") -> Dict[str, Any]:
    """
    在调试浏览器当前页面执行合规辅助点击：
    1. 若处于 CAS 登录页且已自动填充密码：若存在可见滑块/验证码，立即停止交由人工完成；否则点击「立即登录」。
    2. 若处于 jwxk.jnu.edu.cn 首页且出现轮次选择弹窗：勾选匹配 preferred_keyword（默认专业课选课轮次）的单选框并点击「确认」。
    3. 若已在选课主界面（grablessons.do / curriculavariable.do）：直接返回就绪。
    """
    import websockets

    js = f"""(() => {{
        const href = location.href || '';
        const textAll = document.body ? (document.body.innerText || '') : '';
        const visible = el => !!el && el.offsetParent !== null && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none';

        // 1. 处于统一身份认证登录页
        if (href.includes('icas.jnu.edu.cn') || href.includes('/cas/login')) {{
            // 严格遵守：若页面已弹出滑块拼图/人机验证码，绝不触碰，立刻交由人工完成
            if (/向右拖动滑块|填充拼图|请完成安全验证|滑动验证/.test(textAll)) {{
                return JSON.stringify({{stage: 'captcha_required', href, message: '检测到滑块验证码，请在调试浏览器中手动拖动拼图，完成后工作台会自动继续进入选课'}});
            }}
            const loginBtn = document.querySelector('#index_login_btn input.login_box_landing_btn, #index_login_btn, button[type=submit]');
            if (loginBtn && visible(loginBtn)) {{
                const pwd = document.querySelector('input[type=password]');
                if (pwd && !pwd.value) {{
                    return JSON.stringify({{stage: 'need_password', href, message: '浏览器尚未填充密码，请先在登录页填入或让浏览器自动填充后再点登录'}});
                }}
                loginBtn.click();
                return JSON.stringify({{stage: 'clicked_login', href, message: '已点击「立即登录」，若弹出滑块验证码请手动拖动拼图'}});
            }}
            return JSON.stringify({{stage: 'waiting_login', href, message: '当前处于登录页，等待登录完成'}});
        }}

        // 2. 已进入选课子界面
        if (href.includes('grablessons.do') || href.includes('curriculavariable.do')) {{
            return JSON.stringify({{stage: 'already_in_course_page', href, message: '已处于选课页面'}});
        }}

        // 3. 处于 jwxk.jnu.edu.cn 首页：检测轮次弹窗并选择目标轮次 + 点确认
        if (href.includes('jwxk.jnu.edu.cn')) {{
            const radios = [...document.querySelectorAll('input[type=radio][name="electiveBatchSelect"]')].filter(r => !r.disabled);
            const kw = {json.dumps(preferred_keyword, ensure_ascii=False)};
            let targetRadio = radios.find(r => (r.closest('tr')?.innerText || '').includes(kw));
            if (!targetRadio) targetRadio = radios.find(r => (r.closest('tr')?.innerText || '').includes('专业课'));
            if (!targetRadio && radios.length) targetRadio = radios[radios.length - 1];
            const confirmBtn = [...document.querySelectorAll('button,a,input[type=button]')].find(el => visible(el) && ((el.innerText || el.value || '').trim() === '确认'));

            if (targetRadio && confirmBtn) {{
                const rowTitle = (targetRadio.closest('tr')?.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 40);
                if (!targetRadio.checked) targetRadio.click();
                confirmBtn.click();
                setTimeout(() => {{
                    const startBtn = document.querySelector('#courseBtn');
                    if (startBtn && visible(startBtn)) startBtn.click();
                }}, 400);
                return JSON.stringify({{stage: 'confirmed_batch', href, batch: rowTitle, message: '已自动选择「' + rowTitle + '」并点击确认进入选课'}});
            }}
            const startBtn = document.querySelector('#courseBtn');
            if (startBtn && visible(startBtn)) {{
                startBtn.click();
                return JSON.stringify({{stage: 'confirmed_batch', href, message: '已点击「开始选课」进入选课界面'}});
            }}
            if (sessionStorage.getItem('token')) {{
                return JSON.stringify({{stage: 'home_authenticated', href, message: '已在选课系统首页且拿到 Token'}});
            }}
        }}
        return JSON.stringify({{stage: 'idle', href, message: '未找到可点击的登录或轮次确认按钮'}});
    }})()"""

    async with websockets.connect(ws_url, max_size=8 * 1024 * 1024, open_timeout=5) as ws:
        await ws.send(json.dumps({
            "id": 1,
            "method": "Runtime.evaluate",
            "params": {"expression": js, "returnByValue": True},
        }))
        while True:
            raw = await asyncio.wait_for(ws.recv(), timeout=5)
            msg = json.loads(raw)
            if msg.get("id") == 1:
                val = msg.get("result", {}).get("result", {}).get("value", "{}")
                return json.loads(val) if val else {"stage": "idle", "message": "无返回"}


def assist_cdp_login(port: int = DEFAULT_CDP_PORT, preferred_keyword: str = "专业课选课轮次") -> Dict[str, Any]:
    """
    合规辅助点击登录与选择选课轮次（不识别/不绕过任何验证码；遇滑块立刻停下提醒人工处理）。
    """
    base, tabs = list_cdp_tabs(port)
    if not base:
        return {"ok": False, "stage": "no_cdp", "message": f"未检测到调试浏览器 (CDP :{port})，请先点击「唤起调试浏览器」"}

    pages = [t for t in tabs if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    jnu_tabs = [t for t in pages if "jwxk.jnu.edu.cn" in (t.get("url") or "")]
    cas_tabs = [t for t in pages if "icas.jnu.edu.cn" in (t.get("url") or "") or "/cas/login" in (t.get("url") or "")]
    ordered = sorted(jnu_tabs, key=lambda t: ("grablessons" in (t.get("url") or ""), "curriculavariable" in (t.get("url") or ""))) + cas_tabs
    if not ordered:
        return {"ok": False, "stage": "no_tab", "message": "调试浏览器中未打开暨大登录页或选课页"}

    for tab in ordered:
        try:
            ws_url = _fix_ws_url(tab["webSocketDebuggerUrl"], base)
            res = asyncio.run(_cdp_assist_target(ws_url, preferred_keyword))
            res["ok"] = res.get("stage") not in ("idle", "need_password")
            if res.get("stage") != "idle":
                return res
        except Exception as exc:
            return {"ok": False, "stage": "error", "message": f"辅助点击异常: {exc}"}
    return {"ok": False, "stage": "idle", "message": "当前页面无可点击的登录或轮次确认按钮"}


async def watch_and_fast_assist_cdp(
    port: int = DEFAULT_CDP_PORT,
    preferred_keyword: str = "专业课选课轮次",
    login_credentials: Optional[Tuple[str, str]] = None,
    timeout_sec: float = 180.0,
    on_event=None,
) -> Dict[str, Any]:
    """
    毫秒级（60ms 轮询，复用持久 CDP WebSocket）登录后接力器：
    - 绝不触碰/识别/绕过滑块验证码！
    - 若提供了本机保存的账号密码，在 CAS 登录页自动填入；
    - 被动监听网易易盾 NECaptchaValidate 值或验证成功状态，有凭据时才自动点击登录；
      未保存账号密码时保持手动登录，避免提交空表单；
    - 跳到 jwxk.jnu.edu.cn 后，60ms 内秒选「专业课选课轮次」→ 点「确认」→ 点「开始选课」；
    - 进入 grablessons.do?token=... 后立即提取 Cookie(含HttpOnly) 与 Token 返回！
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

    saved_username = json.dumps(login_credentials[0] if login_credentials else "", ensure_ascii=False)
    saved_password = json.dumps(login_credentials[1] if login_credentials else "", ensure_ascii=False)
    probe_js = f"""(() => {{
        const href = location.href || '';
        const visible = el => !!el && el.offsetParent !== null && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none';

        if (href.includes('icas.jnu.edu.cn') || href.includes('/cas/login')) {{
            const savedUsername = {saved_username};
            const savedPassword = {saved_password};
            const userSelectors = [
                '#username', '#userName', '#usercode', '#userCode', '#loginName', '#loginId',
                '#account', 'input[name="username"]', 'input[name="userName"]',
                'input[name="j_username"]', 'input[name="usercode"]',
                'input[name="loginName"]', 'input[name="account"]',
                'input[autocomplete="username"]', 'input[type="text"]',
                'input[type="email"]', 'input[type="tel"]'
            ];
            const accountInput = userSelectors
                .flatMap(selector => [...document.querySelectorAll(selector)])
                .find(el => visible(el) && !el.disabled && el.type !== 'hidden');
            const passwordInput = [...document.querySelectorAll('input[type="password"]')]
                .find(el => visible(el) && !el.disabled);
            const setValue = (el, value) => {{
                if (!el || !value || el.value) return;
                const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
                if (setter) setter.call(el, value);
                else el.value = value;
                el.dispatchEvent(new Event('input', {{bubbles: true}}));
                el.dispatchEvent(new Event('change', {{bubbles: true}}));
            }};
            setValue(accountInput, savedUsername);
            setValue(passwordInput, savedPassword);

            // 兼容验证码组件创建的多个同名隐藏输入框。
            const neInputs = [...document.querySelectorAll('input[name="NECaptchaValidate"]')];
            const neVal = neInputs.some(el => (el.value || '').trim().length > 0);
            const yidunSuccess = !!document.querySelector('.yidun--success') ||
                [...document.querySelectorAll('.yidun_tips__text')].some(el => (el.innerText || '').includes('成功'));
            const loginBtn = document.querySelector('#index_login_btn input.login_box_landing_btn, #index_login_btn, button[type=submit]');
            const hasLoginBtn = !!(loginBtn && visible(loginBtn));
            return JSON.stringify({{
                page: 'cas', href, neVal, yidunSuccess,
                hasAccount: !!(accountInput && accountInput.value),
                hasPwd: !!(passwordInput && passwordInput.value),
                hasLoginBtn
            }});
        }}

        if (href.includes('grablessons.do') || href.includes('curriculavariable.do')) {{
            let token = '';
            try {{ token = sessionStorage.getItem('token') || ''; }} catch(e) {{}}
            if (!token) {{
                const m = href.match(/[?&]token=([^&#]+)/);
                if (m) token = decodeURIComponent(m[1]);
            }}
            return JSON.stringify({{page: 'course', href, hasToken: !!token}});
        }}

        if (href.includes('jwxk.jnu.edu.cn')) {{
            const radios = [...document.querySelectorAll('input[type=radio][name="electiveBatchSelect"]')].filter(r => !r.disabled);
            const confirmBtn = [...document.querySelectorAll('button,a,input[type=button]')].find(el => visible(el) && ((el.innerText || el.value || '').trim() === '确认'));
            const startBtn = document.querySelector('#courseBtn');
            return JSON.stringify({{
                page: 'jwxk_home',
                href,
                hasModal: !!(radios.length && confirmBtn),
                hasStartBtn: !!(startBtn && visible(startBtn)),
                hasToken: !!sessionStorage.getItem('token')
            }});
        }}

        return JSON.stringify({{page: 'other', href}});
    }})()"""

    click_login_js = """(() => {
        const visible = el => !!el && el.offsetParent !== null && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none';
        const accountSelectors = [
            '#username', '#userName', '#usercode', '#userCode', '#loginName', '#loginId',
            '#account', 'input[name="username"]', 'input[name="userName"]',
            'input[name="j_username"]', 'input[name="usercode"]',
            'input[name="loginName"]', 'input[name="account"]',
            'input[autocomplete="username"]', 'input[type="text"]',
            'input[type="email"]', 'input[type="tel"]'
        ];
        const accountInput = accountSelectors.flatMap(s => [...document.querySelectorAll(s)])
            .find(el => visible(el) && !el.disabled && el.type !== 'hidden');
        const passwordInput = [...document.querySelectorAll('input[type="password"]')]
            .find(el => visible(el) && !el.disabled);
        if (!accountInput?.value || !passwordInput?.value) return false;
        const loginBtn = document.querySelector('#index_login_btn input.login_box_landing_btn, #index_login_btn, button[type=submit]');
        if (loginBtn && visible(loginBtn)) { loginBtn.click(); return true; }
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

    deadline = time.monotonic() + timeout_sec
    last_stage = ""
    login_submitted = False
    clicked_batch_at = 0.0
    clicked_start_at = 0.0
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
            # 1. 确保连上了正确的目标标签页（复用同一 WebSocket，减少握手开销）
            if ws is None:
                base, tabs = await asyncio.to_thread(list_cdp_tabs, port)
                if not base:
                    return {"ok": False, "stage": "no_cdp", "message": f"未检测到调试浏览器 (CDP :{port})"}
                pages = [t for t in tabs if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
                jnu_tabs = [t for t in pages if "jwxk.jnu.edu.cn" in (t.get("url") or "")]
                cas_tabs = [t for t in pages if "icas.jnu.edu.cn" in (t.get("url") or "") or "/cas/login" in (t.get("url") or "")]
                pick = (jnu_tabs + cas_tabs)[0] if (jnu_tabs + cas_tabs) else None
                if not pick:
                    await asyncio.sleep(0.15)
                    continue
                ws_target_url = _fix_ws_url(pick["webSocketDebuggerUrl"], base)
                try:
                    ws = await websockets.connect(ws_target_url, max_size=8 * 1024 * 1024, open_timeout=3)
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
                captcha_passed = st.get("neVal") or st.get("yidunSuccess")
                if captcha_passed:
                    # 只有明确配置了凭据时才自动提交，且探针需确认账号和密码均已填入。
                    if (
                        login_credentials
                        and st.get("hasAccount")
                        and st.get("hasPwd")
                        and st.get("hasLoginBtn")
                        and not login_submitted
                    ):
                        clicked = await eval_on_ws(ws, click_login_js)
                        if clicked:
                            login_submitted = True
                            last_stage = "clicked_login"
                            await emit("clicked_login", "账号密码已填妥且滑块通过，正在提交登录...")
                else:
                    login_submitted = False
                    if last_stage != "waiting_captcha":
                        last_stage = "waiting_captcha"
                        if login_credentials:
                            tip = "账号密码已自动填入，请手动完成滑块；验证通过后将自动登录并进入选课。"
                        else:
                            tip = "请手动填写账号密码并登录，工作台会自动检测登录状态并接力进入选课。"
                        await emit("waiting_captcha", tip)
                await asyncio.sleep(0.03)
                continue

            if page_kind == "jwxk_home":
                now = time.monotonic()
                if st.get("hasModal") and (now - clicked_batch_at > 1.0):
                    chosen = await eval_on_ws(ws, click_batch_js)
                    if chosen:
                        clicked_batch_at = now
                        last_stage = "confirmed_batch"
                        await emit("confirmed_batch", f"已秒选「{chosen}」并确认，准备进入选课页...")
                elif st.get("hasStartBtn") and (now - clicked_start_at > 1.0):
                    clicked = await eval_on_ws(ws, click_start_js)
                    if clicked:
                        clicked_start_at = now
                        last_stage = "clicked_start"
                        await emit("clicked_start", "已秒点「开始选课」，正在跳转抓 Token...")
                await asyncio.sleep(0.03)
                continue

            if page_kind == "course" and st.get("hasToken"):
                await emit("ready", "已进入选课页面，正在提取完整 Cookie 与 Token...")
                return {"ok": True, "stage": "ready", "href": st.get("href", ""), "message": "已自动完成登录接力并进入选课页面！"}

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


def parse_curl_file(filepath: str) -> Optional[AuthContext]:
    """从 curl_input.txt 提取 Cookie、Token、studentCode、批次与课程类型映射。"""
    if not os.path.exists(filepath):
        return None
    with open(filepath, "r", encoding="utf-8") as f:
        text = f.read()

    # 兼容 curl 'https://...' 和 curl "https://..."
    curl_blocks = re.split(r"(?=curl\s+['\"]https?://)", text)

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

        # Body data
        dm = re.search(r"(?:--data-raw|--data|-d)\s+['\"]([^'\"]+)['\"]", block)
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


def verify_and_fetch_student(
    auth: AuthContext,
    fallback_student_code: str = "",
    timeout: float = 8.0,
) -> Optional[Dict[str, Any]]:
    """验证 Cookie/Token 是否存活，并返回学生信息 + 全部选课批次列表。"""
    stu_code = auth.student_code or fallback_student_code
    if not stu_code:
        return None
    url = f"{BASE_URL}/student/{stu_code}.do?timestamp={int(time.time() * 1000)}"
    try:
        r = requests.get(url, headers=auth.build_headers(), timeout=timeout)
        if r.status_code != 200 or "<html" in r.text.lower():
            return None
        j = r.json()
        if str(j.get("code")) != "1" or not isinstance(j.get("data"), dict):
            return None
        data = j["data"]
        auth.student_code = str(data.get("code") or stu_code)
        auth.campus = str(data.get("campus") or auth.campus or "2")
        auth.student_name = str(data.get("name") or "")
        return data
    except Exception:
        return None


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


def sync_server_time_offset(auth: AuthContext, samples: int = 3) -> Tuple[float, float]:
    """
    校准服务器与本机的时间差。
    返回: (offset_sec, best_rtt_ms)
      其中 server_time ≈ time.time() + offset_sec
    """
    url = f"{BASE_URL}/student/{auth.student_code}.do"
    headers = auth.build_headers()
    s = requests.Session()
    s.headers.update(headers)

    best_rtt = 999.0
    best_offset = 0.0

    # 先做一次暖机连接
    try:
        s.get(url, params={"timestamp": int(time.time() * 1000)}, timeout=5)
    except Exception:
        pass

    for _ in range(samples):
        t0 = time.time()
        try:
            r = s.get(url, params={"timestamp": int(t0 * 1000)}, timeout=5)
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

        if server_ts is not None and rtt < best_rtt:
            # HTTP Date 为整秒向下取整，+0.5s 期望修正误差可把单次采样误差压到 ±0.5s 内
            best_rtt = rtt
            best_offset = (server_ts + 0.5) - mid

    # 进一步抓一次整秒跳变（最多耗时 ~1.1s），可将对时精度提高到 ~50ms！
    try:
        r0 = s.get(url, params={"timestamp": int(time.time() * 1000)}, timeout=3)
        d0 = r0.headers.get("Date")
        if d0:
            deadline = time.time() + 1.3
            while time.time() < deadline:
                ta = time.time()
                ri = s.get(url, params={"timestamp": int(ta * 1000)}, timeout=3)
                tb = time.time()
                di = ri.headers.get("Date")
                if di and di != d0:
                    srv_ts = email.utils.parsedate_to_datetime(di).timestamp()
                    best_offset = srv_ts - ((ta + tb) / 2.0)
                    best_rtt = min(best_rtt, tb - ta)
                    break
                time.sleep(0.05)
    except Exception:
        pass

    return best_offset, best_rtt * 1000.0


def fetch_selected_courses(
    auth: AuthContext,
    batch_code: str,
    batch_type: str = "02",
    timeout: float = 8.0,
) -> List[Dict[str, Any]]:
    """查询当前批次已选上的课程（正选用 courseResult.do，预选用 volunteerResult.do）。"""
    ep = "volunteerResult.do" if batch_type == "01" else "courseResult.do"
    url = f"{BASE_URL}/elective/{ep}"
    params = {
        "studentCode": auth.student_code,
        "electiveBatchCode": batch_code,
        "timestamp": int(time.time() * 1000),
    }
    try:
        r = requests.get(url, params=params, headers=auth.build_headers(batch_type), timeout=timeout)
        j = r.json()
        if str(j.get("code")) == "1":
            return j.get("dataList") or []
    except Exception:
        pass
    return []
