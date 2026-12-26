"""暨大选课工作台本地桌面后端服务（支持真实 CDP 自动抓 Token、cURL 导入、云端扫课、网络全面自检、余量雷达与实操抢课）。"""
from __future__ import annotations

import argparse
import ast
import asyncio
import contextlib
import json
import logging
import os
import socket
import subprocess
import time
import urllib.request
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiohttp
import requests
from aiohttp import WSMsgType, web

import credential_store
import jnu_auth
import scanner
import snatcher

ROOT = Path(__file__).resolve().parent
CATALOG = ROOT / "courses_catalog.json"
STATE = ROOT / "workbench_state.json"
CURL_FILE = ROOT / "curl_input.txt"
LOG_FILE = ROOT / "snatch.log"
ASSETS = {
    "index.html", "styles.css", "app.js", "scheduler.js",
    "timetable.js", "exporter.js", "icons.js", "views.js",
}

VOLUNTEER_URL = f"{jnu_auth.BASE_URL}/elective/volunteer.do"
STATUS_URL = f"{jnu_auth.BASE_URL}/elective/studentstatus.do"
CAPACITY_URL = f"{jnu_auth.BASE_URL}/elective/teachingclass/capacity.do"
BATCH_OPEN_URL = f"{jnu_auth.BASE_URL}/elective/batchisopen.do"

logger = logging.getLogger("workbench_server")
if not logger.handlers:
    logger.setLevel(logging.INFO)
    fh = logging.FileHandler(LOG_FILE, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    logger.addHandler(fh)


def browsers() -> List[str]:
    roots = [Path(os.environ.get(k, "")) for k in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")]
    paths = [Path(r"D:\Cent Browser\CentBrowser\Application\chrome.exe")]
    paths += [
        root / suffix
        for suffix in ("Google/Chrome/Application/chrome.exe", "Microsoft/Edge/Application/msedge.exe")
        for root in roots if root.is_absolute()
    ]
    return [str(p) for p in paths if p.is_file()]


def references() -> List[str]:
    cfg_path = ROOT / "courses_config.py"
    if not cfg_path.exists():
        return []
    tree = ast.parse(cfg_path.read_text("utf-8-sig"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "COURSE_LIST":
            return [str(item["class_id"]) for item in ast.literal_eval(node.value)]
    return []


def read_catalog(path: Path) -> Dict[str, Any]:
    data = json.loads(path.read_text("utf-8-sig"))
    return dict(
        courses=data["courses"],
        batches=data["batches"],
        updated=data["updated_at"],
        campus=data.get("student", {}).get("campus_name", ""),
    )


def fallback_student_code() -> str:
    try:
        if CATALOG.exists():
            code = json.loads(CATALOG.read_text("utf-8-sig")).get("student", {}).get("code", "")
            if code:
                return str(code)
    except Exception:
        pass
    return ""


@web.middleware
async def local_only(request: web.Request, handler):
    port = request.transport.get_extra_info("sockname")[1]
    host = f"127.0.0.1:{port}"
    origin = request.headers.get("Origin")
    if request.host != host or (origin and origin != f"http://{host}"):
        raise web.HTTPForbidden()
    if request.method != "GET" and (not origin or request.content_type != "application/json"):
        raise web.HTTPForbidden()
    response = await handler(request)
    if not response.prepared:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            f"default-src 'self'; connect-src 'self' ws://{host}; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; frame-ancestors 'none'; base-uri 'none'; object-src 'none'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
    return response


async def asset(request: web.Request) -> web.Response:
    name = request.match_info.get("file", "index.html")
    if name not in ASSETS:
        raise web.HTTPNotFound()
    mime = {"js": "text/javascript", "css": "text/css", "html": "text/html"}[name.split(".")[-1]]
    return web.Response(body=(ROOT / "web" / name).read_bytes(), content_type=mime, charset="utf-8")


def valid_state(state: Any) -> bool:
    if not isinstance(state, dict) or state.get("version") != 1:
        return False
    plans = state.get("plans")
    if not isinstance(plans, list) or not plans or type(state.get("active")) is not int or not 0 <= state["active"] < len(plans):
        return False
    for plan in plans:
        if not isinstance(plan, dict) or not isinstance(plan.get("name"), str) or not isinstance(plan.get("groups"), list):
            return False
        for group in plan["groups"]:
            if not isinstance(group, list) or not 1 <= len(group) <= 3 or not all(isinstance(i, str) for i in group):
                return False
    return True


class AuthManager:
    """管理本地活体 Cookie/Token、CDP 端口、服务器时间偏差与学生信息。"""

    def __init__(self, curl_path: Path = CURL_FILE):
        self.curl_path = curl_path
        self.auth: Optional[jnu_auth.AuthContext] = None
        self.student_data: Optional[Dict[str, Any]] = None
        self.cdp_port: int = jnu_auth.DEFAULT_CDP_PORT
        self.server_offset_sec: float = 0.0
        self.rtt_ms: Optional[float] = None
        self.clock_synced: bool = False
        self.last_verified_at: str = ""
        self.last_error: str = ""

    def _cdp_tab_summary(self, port: int) -> Dict[str, Any]:
        base, tabs = jnu_auth.list_cdp_tabs(port)
        cdp_open = base is not None
        jnu_tab = False
        tab_title = ""
        if cdp_open:
            for t in tabs:
                if t.get("type") == "page" and "jwxk.jnu.edu.cn" in (t.get("url") or ""):
                    jnu_tab = True
                    tab_title = t.get("title") or ""
                    break
        return {"cdp_open": cdp_open, "jnu_tab": jnu_tab, "tab_title": tab_title}

    def status_dict(self, probe_cdp: bool = True) -> Dict[str, Any]:
        cdp_info = self._cdp_tab_summary(self.cdp_port) if probe_cdp else {
            "cdp_open": False, "jnu_tab": False, "tab_title": ""
        }
        batches = jnu_auth.get_selectable_batches(self.student_data) if self.student_data else []
        a = self.auth
        cookie_count = len([x for x in (a.cookie.split(";") if a and a.cookie else []) if "=" in x])
        return {
            "connected": bool(a and self.student_data),
            "source": a.source if a else "none",
            "cdp_port": self.cdp_port,
            "cdp_open": cdp_info["cdp_open"],
            "jnu_tab": cdp_info["jnu_tab"],
            "tab_title": cdp_info["tab_title"],
            "has_curl_file": self.curl_path.exists(),
            "student_code": a.student_code if a else "",
            "student_name": a.student_name if a else "",
            "campus": a.campus if a else "",
            "campus_name": (self.student_data or {}).get("campusName", ""),
            "college_name": (self.student_data or {}).get("collegeName", ""),
            "token_preview": (a.token[:8] + "…" + a.token[-4:]) if a and len(a.token) > 14 else (a.token if a else ""),
            "cookie_count": cookie_count,
            "batches": [
                {
                    "code": b["code"],
                    "name": b["name"],
                    "type_code": str(b.get("typeCode") or "02"),
                    "type_name": b.get("typeName") or "",
                    "begin_time": b.get("beginTime") or "",
                    "end_time": b.get("endTime") or "",
                }
                for b in batches
            ],
            "server_offset_ms": round(self.server_offset_sec * 1000),
            "rtt_ms": round(self.rtt_ms, 1) if self.rtt_ms is not None else None,
            "clock_synced": self.clock_synced,
            "last_verified_at": self.last_verified_at,
            "error": self.last_error,
        }

    def refresh(self, source: str = "auto", cdp_port: Optional[int] = None, reload_tab: bool = False) -> Dict[str, Any]:
        if cdp_port:
            self.cdp_port = int(cdp_port)
        self.last_error = ""
        fb_code = fallback_student_code()

        if reload_tab and source in ("auto", "cdp"):
            if jnu_auth.reload_cdp_jnu_tab(self.cdp_port):
                time.sleep(1.2)

        tried = []
        if source in ("auto", "cdp"):
            cdp_auth = jnu_auth.try_extract_from_cdp(self.cdp_port)
            if cdp_auth:
                stu = jnu_auth.verify_and_fetch_student(cdp_auth, fb_code)
                if stu:
                    self.auth = cdp_auth
                    self.student_data = stu
                    self.last_verified_at = datetime.now().strftime("%H:%M:%S")
                    self._try_sync_clock()
                    return self.status_dict()
                tried.append("CDP Token 已失效")
            else:
                tried.append("CDP 端口未打开或尚未登录选课页" if not jnu_auth.is_cdp_available(self.cdp_port) else "调试浏览器尚未进入选课页")

        if source in ("auto", "curl"):
            curl_auth = jnu_auth.parse_curl_file(str(self.curl_path))
            if curl_auth:
                stu = jnu_auth.verify_and_fetch_student(curl_auth, fb_code)
                if stu:
                    self.auth = curl_auth
                    self.student_data = stu
                    self.last_verified_at = datetime.now().strftime("%H:%M:%S")
                    self._try_sync_clock()
                    return self.status_dict()
                tried.append("curl_input.txt 已过期")
            else:
                tried.append("curl_input.txt 缺失或格式无效")

        self.auth = None
        self.student_data = None
        self.last_error = "；".join(tried) or "未获取到有效认证"
        return self.status_dict()

    def import_curl(self, curl_text: str) -> Dict[str, Any]:
        text = (curl_text or "").strip()
        if text:
            self.curl_path.write_text(text, encoding="utf-8")
        return self.refresh(source="curl")

    def _try_sync_clock(self) -> None:
        if not self.auth:
            return
        try:
            off, rtt = jnu_auth.sync_server_time_offset(self.auth, samples=2)
            self.server_offset_sec = off
            self.rtt_ms = rtt
            self.clock_synced = True
        except Exception:
            pass

    def run_diagnostics(self, catalog_path: Path) -> Dict[str, Any]:
        checks: List[Dict[str, Any]] = []

        # 1. DNS + HTTPS 连通性与代理检测
        t0 = time.perf_counter()
        proxies = urllib.request.getproxies()
        proxy_note = f"系统代理: {proxies.get('https') or proxies.get('http')}" if proxies else "直连无系统代理"
        try:
            ip = socket.gethostbyname("jwxk.jnu.edu.cn")
            r = requests.get("https://jwxk.jnu.edu.cn", timeout=6, allow_redirects=True)
            ms = round((time.perf_counter() - t0) * 1000)
            checks.append({
                "id": "network", "name": "教务域名 DNS 与 HTTPS 连通",
                "status": "ok" if r.status_code < 500 else "warn",
                "latency_ms": ms,
                "summary": f"连通正常 ({ms} ms · {ip})",
                "detail": f"HTTP {r.status_code} · {proxy_note}",
            })
        except Exception as e:
            ms = round((time.perf_counter() - t0) * 1000)
            checks.append({
                "id": "network", "name": "教务域名 DNS 与 HTTPS 连通",
                "status": "fail", "latency_ms": ms,
                "summary": "无法连通 jwxk.jnu.edu.cn",
                "detail": f"{e} · {proxy_note}",
            })

        # 2. 调试浏览器 CDP (9222) 检测
        t1 = time.perf_counter()
        cdp_info = self._cdp_tab_summary(self.cdp_port)
        ms1 = round((time.perf_counter() - t1) * 1000)
        if cdp_info["cdp_open"] and cdp_info["jnu_tab"]:
            checks.append({
                "id": "cdp", "name": f"调试浏览器 CDP (:{self.cdp_port})",
                "status": "ok", "latency_ms": ms1,
                "summary": f"已发现选课标签页 ({cdp_info['tab_title'] or 'jwxk.jnu.edu.cn'})",
                "detail": "支持自动提取含 HttpOnly 的完整 Cookie 与 Token，支持 302 热刷新",
            })
        elif cdp_info["cdp_open"]:
            checks.append({
                "id": "cdp", "name": f"调试浏览器 CDP (:{self.cdp_port})",
                "status": "warn", "latency_ms": ms1,
                "summary": "端口已开启，但尚未登录进 jwxk.jnu.edu.cn",
                "detail": "请在弹出的调试浏览器中完成扫码/账号登录",
            })
        else:
            checks.append({
                "id": "cdp", "name": f"调试浏览器 CDP (:{self.cdp_port})",
                "status": "warn", "latency_ms": ms1,
                "summary": "调试浏览器未启动（将优先回退 curl_input.txt）",
                "detail": "点击「一键唤起调试浏览器」即可实现免手动复制 cURL",
            })

        # 3. 认证 Token + Cookie 存活校验
        t2 = time.perf_counter()
        st = self.refresh(source="auto")
        ms2 = round((time.perf_counter() - t2) * 1000)
        if st["connected"]:
            checks.append({
                "id": "auth", "name": "Cookie / Token 存活验证",
                "status": "ok", "latency_ms": ms2,
                "summary": f"{st['source'].upper()} 认证有效 · {st['student_name']} ({st['student_code']})",
                "detail": f"Token={st['token_preview']} · Cookie {st['cookie_count']} 项 · {st['campus_name']} · 可选批次 {len(st['batches'])} 个",
            })
        else:
            checks.append({
                "id": "auth", "name": "Cookie / Token 存活验证",
                "status": "fail", "latency_ms": ms2,
                "summary": "未获取到有效登录态",
                "detail": st["error"] or "请唤起调试浏览器登录，或粘贴最新 cURL",
            })

        # 4. 服务器毫秒级对时
        if self.auth:
            t3 = time.perf_counter()
            try:
                off, rtt = jnu_auth.sync_server_time_offset(self.auth, samples=3)
                self.server_offset_sec = off
                self.rtt_ms = rtt
                self.clock_synced = True
                ms3 = round((time.perf_counter() - t3) * 1000)
                srv_str = datetime.fromtimestamp(time.time() + off, tz=jnu_auth.CN_TZ).strftime("%H:%M:%S.%f")[:-3]
                checks.append({
                    "id": "clock", "name": "教务服务器高精度对时",
                    "status": "ok", "latency_ms": round(rtt),
                    "summary": f"偏差 {off:+.3f}s · 网络 RTT {rtt:.0f} ms",
                    "detail": f"服务器当前时间 {srv_str}（总校准耗时 {ms3} ms）",
                })
            except Exception as e:
                checks.append({
                    "id": "clock", "name": "教务服务器高精度对时",
                    "status": "warn", "latency_ms": None,
                    "summary": "对时失败，暂使用本机时间", "detail": str(e),
                })
        else:
            checks.append({
                "id": "clock", "name": "教务服务器高精度对时",
                "status": "warn", "latency_ms": None,
                "summary": "需先通过认证后才能与教务服务器对时", "detail": "暂使用本机时钟",
            })

        # 5. 队列状态接口 studentstatus.do & 批次开放探针
        if self.auth:
            t4 = time.perf_counter()
            try:
                r_st = requests.post(
                    STATUS_URL,
                    data={"studentCode": self.auth.student_code},
                    headers=self.auth.build_headers("02"),
                    timeout=6,
                )
                ms4 = round((time.perf_counter() - t4) * 1000)
                j_st = r_st.json()
                ok_st = r_st.status_code == 200 and str(j_st.get("code")) in ("1", "0", "-1")
                b_summary = " / ".join(f"{b['type_name']}:{b['begin_time']}" for b in st["batches"][:2])
                checks.append({
                    "id": "queue", "name": "选课队列探针 (studentstatus.do)",
                    "status": "ok" if ok_st else "warn", "latency_ms": ms4,
                    "summary": f"接口响应正常 (code={j_st.get('code')} · {ms4} ms)",
                    "detail": f"可选批次：{b_summary or '暂无'}",
                })
            except Exception as e:
                checks.append({
                    "id": "queue", "name": "选课队列探针 (studentstatus.do)",
                    "status": "fail", "latency_ms": None,
                    "summary": "队列探针异常", "detail": str(e),
                })
        else:
            checks.append({
                "id": "queue", "name": "选课队列探针 (studentstatus.do)",
                "status": "warn", "latency_ms": None,
                "summary": "待认证后检测", "detail": "登录后可验证实操提交队列通道",
            })

        # 6. 本地目录完整性 & 官方已选课表拉取
        try:
            cat = read_catalog(catalog_path)
            sel_count = None
            if self.auth and st["batches"]:
                total_sel = 0
                for b in st["batches"]:
                    total_sel += len(jnu_auth.fetch_selected_courses(self.auth, b["code"], b["type_code"]))
                sel_count = total_sel
            checks.append({
                "id": "catalog", "name": "课程目录与官方已选同步",
                "status": "ok", "latency_ms": None,
                "summary": f"本地目录 {len(cat['courses'])} 班" + (f" · 官方已选 {sel_count} 门" if sel_count is not None else ""),
                "detail": f"最近扫描：{cat['updated']} · 如需最新余量可点「云端抓课」",
            })
        except Exception as e:
            checks.append({
                "id": "catalog", "name": "课程目录与官方已选同步",
                "status": "fail", "latency_ms": None,
                "summary": "本地课程目录异常", "detail": str(e),
            })

        return {
            "checked_at": datetime.now().strftime("%H:%M:%S"),
            "all_ok": all(c["status"] == "ok" for c in checks),
            "checks": checks,
            "auth": self.status_dict(probe_cdp=False),
        }


async def rehearse(ws: web.WebSocketResponse, groups: List[List[str]], courses: Dict[str, Any], delay: float):
    """Dry-Run 离线彩排引擎（不向教务系统发送任何真实请求）。"""
    started = time.monotonic()
    for group in groups:
        begin = time.monotonic()
        for rank, cid in enumerate(group, 1):
            course = courses[cid]
            event = dict(type="step", group=group[0], cid=cid, rank=rank)
            await ws.send_json(dict(event, phase="模拟入队"))
            await asyncio.sleep(delay)
            full = course.get("is_full") or float(course.get("selected") or 0) >= float(course.get("capacity") or 0)
            phase = ("满员，切换备选" if rank < len(group) else "模拟未中") if full else "模拟确认"
            await ws.send_json(dict(event, phase=phase, ms=round((time.monotonic() - begin) * 1000)))
            if not full:
                break
    await ws.send_json(dict(type="done", ms=round((time.monotonic() - started) * 1000)))


async def run_live_snatch(
    ws: web.WebSocketResponse,
    auth_mgr: AuthManager,
    groups: List[List[str]],
    courses: Dict[str, Any],
    wishes: Dict[str, Any],
    opts: Dict[str, Any],
):
    """
    真实实操抢课引擎（直接对接 volunteer.do → studentstatus.do 异步队列闭环）。
    安全红线：仅发 operationType="1" 选课请求，绝不调用退课接口。
    """
    if not auth_mgr.auth or not auth_mgr.student_data:
        st = await asyncio.to_thread(auth_mgr.refresh, "auto")
        if not st["connected"]:
            await ws.send_json({"type": "error", "message": f"实操启动失败：尚未通过认证（{st['error']}）"})
            return

    auth = auth_mgr.auth
    assert auth is not None

    mode = str(opts.get("mode") or "live_now")  # live_arm | live_now | live_general | live_single
    snatch_strategy = "leak" if opts.get("leak_mode") else "sprint"
    pre_fire_sec = float(opts.get("pre_fire_sec", 0.40))
    pre_probe_interval = max(0.05, float(opts.get("pre_probe_ms", 120)) / 1000.0)
    poll_interval = max(0.03, float(opts.get("poll_ms", 60)) / 1000.0)
    req_timeout = max(2.0, float(opts.get("timeout_sec", 6.0)))
    keep_alive_sec = max(15.0, float(opts.get("keep_alive_sec", 45.0)))
    target_begin = str(opts.get("begin_time") or "")

    async def send_log(text: str):
        logger.info("[LIVE] %s", text)
        with contextlib.suppress(ConnectionError):
            await ws.send_json({"type": "log", "text": text})

    async def try_hot_refresh() -> bool:
        await send_log("检测到 302/登录态失效，尝试从 CDP 自动热刷新 Token...")
        st = await asyncio.to_thread(auth_mgr.refresh, "cdp", None, True)
        if st["connected"] and auth_mgr.auth:
            auth.cookie = auth_mgr.auth.cookie
            auth.token = auth_mgr.auth.token
            auth.referer = auth_mgr.auth.referer
            await send_log(f"Token 热刷新成功 ({st['token_preview']})")
            return True
        await send_log("自动热刷新失败，请检查调试浏览器登录态！")
        return False

    def build_form(cid: str) -> tuple[Dict[str, str], str]:
        c = courses[cid]
        b_type = str(c.get("batch_type") or "02")
        tct = str(c.get("teaching_class_type") or ("XGXK" if b_type == "01" else "FANKC"))
        if tct == "FLQXKC":
            tct = "QXKC"
        payload_data: Dict[str, Any] = {
            "operationType": "1",
            "studentCode": auth.student_code,
            "electiveBatchCode": str(c.get("batch_code") or ""),
            "teachingClassId": str(cid),
            "isMajor": "1",
            "campus": str(c.get("campus") or auth.campus or "2"),
            "teachingClassType": tct,
        }
        if b_type == "01":
            payload_data["chooseVolunteer"] = str(wishes.get(cid) or "1")
        return {"addParam": json.dumps({"data": payload_data}, separators=(",", ":"))}, b_type

    async def poll_status(session: aiohttp.ClientSession, batch_type: str) -> tuple[str, str]:
        deadline = time.monotonic() + 10.0
        await asyncio.sleep(0.05)
        while time.monotonic() < deadline:
            try:
                async with session.post(
                    STATUS_URL,
                    data={"studentCode": auth.student_code},
                    headers=auth.build_headers(batch_type),
                    timeout=aiohttp.ClientTimeout(total=req_timeout),
                ) as resp:
                    txt = await resp.text()
                    if "<html" in txt.lower():
                        return "auth_fail", "studentstatus 返回 HTML"
                    j = json.loads(txt)
                    code = str(j.get("code", ""))
                    msg = str(j.get("msg") or "")
                    if code in ("1", "-1", "302"):
                        return ("auth_fail" if code == "302" else code), msg
            except Exception as e:
                logger.warning("studentstatus poll err: %s", e)
            await asyncio.sleep(poll_interval)
        return "timeout", "队列确认超时"

    async def keep_alive_once(session: aiohttp.ClientSession) -> bool:
        url = f"{jnu_auth.BASE_URL}/student/{auth.student_code}.do?timestamp={int(time.time() * 1000)}"
        try:
            async with session.get(url, headers=auth.build_headers(), timeout=aiohttp.ClientTimeout(total=5)) as r:
                txt = await r.text()
                if r.status == 200 and '"code":"1"' in txt:
                    return True
                return await try_hot_refresh()
        except Exception:
            return False

    started_all = time.monotonic()
    connector = aiohttp.TCPConnector(limit=16, keepalive_timeout=60, ssl=True)
    async with aiohttp.ClientSession(connector=connector) as session:
        # 1. 实操倒计时待命阶段（精准对齐教务服务器时间 + 定时保活 + 提前5秒预热）
        if mode == "live_arm" and target_begin:
            try:
                target_ts = datetime.strptime(target_begin, "%Y-%m-%d %H:%M:%S").replace(tzinfo=jnu_auth.CN_TZ).timestamp()
            except ValueError:
                target_ts = time.time()
            fire_ts = target_ts - pre_fire_sec
            last_ka = time.monotonic()
            warmed = False
            await send_log(f"已进入实操待命：目标 {target_begin}（服务器偏差 {auth_mgr.server_offset_sec:+.3f}s，提前 {pre_fire_sec}s 探路）")
            while True:
                rem = fire_ts - (time.time() + auth_mgr.server_offset_sec)
                if rem <= 0:
                    await send_log("到点！发起实操突刺！")
                    break
                if rem > 8 and (time.monotonic() - last_ka >= keep_alive_sec):
                    ok = await keep_alive_once(session)
                    last_ka = time.monotonic()
                    await send_log(f"保活心跳：{'会话正常 ✓' if ok else '保活异常！'}（距开抢 {int(rem)}s）")
                if not warmed and rem <= 5.0:
                    warmed = True
                    await send_log("倒计时 5 秒：预热 HTTPS 长连接...")
                    await keep_alive_once(session)
                await asyncio.sleep(0.25 if rem > 5 else 0.02)

        # 2. 按优先级串行队列执行（避免账号内撞锁）
        active_indices = [0] * len(groups)
        done_flags = [False] * len(groups)
        attempts_count = [0] * len(groups)
        gate_opened = mode != "live_arm"
        auth_dead = False
        max_rounds = 1 if mode == "live_single" else 60

        async def submit_cid(g_idx: int, rank: int, cid: str) -> tuple[str, str, int]:
            t0 = time.monotonic()
            attempts_count[g_idx] += 1
            form_data, b_type = build_form(cid)
            await ws.send_json({
                "type": "step", "group": groups[g_idx][0], "cid": cid, "rank": rank,
                "phase": "实操入队中", "attempts": attempts_count[g_idx], "live": True,
            })
            try:
                async with session.post(
                    VOLUNTEER_URL,
                    data=form_data,
                    headers=auth.build_headers(b_type),
                    timeout=aiohttp.ClientTimeout(total=req_timeout),
                ) as resp:
                    raw_text = await resp.text()
                    http_status = resp.status
            except asyncio.TimeoutError:
                return "retry", "请求超时", round((time.monotonic() - t0) * 1000)
            except Exception as e:
                return "retry", f"网络异常: {e}", round((time.monotonic() - t0) * 1000)

            if "<html" in raw_text.lower() or "<!doctype html" in raw_text.lower():
                if http_status in (301, 302, 401, 403) or "统一身份认证" in raw_text or "cas" in raw_text.lower():
                    return "auth_fail", f"HTTP {http_status} 登录重定向", round((time.monotonic() - t0) * 1000)
                return "retry", f"HTTP {http_status} 服务端拥挤", round((time.monotonic() - t0) * 1000)

            try:
                rj = json.loads(raw_text)
                code = str(rj.get("code", ""))
                msg = str(rj.get("msg") or "")
            except Exception:
                return "retry", f"非 JSON 响应", round((time.monotonic() - t0) * 1000)

            await send_log(f"[{courses[cid].get('course_name', cid)}] volunteer.do HTTP {http_status} code={code} {msg[:60]}")

            if code == "1":
                await ws.send_json({
                    "type": "step", "group": groups[g_idx][0], "cid": cid, "rank": rank,
                    "phase": "队列确认中...", "attempts": attempts_count[g_idx], "live": True,
                })
                p_code, p_msg = await poll_status(session, b_type)
                ms = round((time.monotonic() - t0) * 1000)
                await send_log(f"[{courses[cid].get('course_name', cid)}] studentstatus.do code={p_code} {p_msg[:60]} ({ms}ms)")
                if p_code == "1":
                    return "success", p_msg or "队列确认成功", ms
                if p_code == "auth_fail":
                    return "auth_fail", p_msg, ms
                if p_code == "-1":
                    kind, reason = snatcher.classify_message(p_code, p_msg, snatch_strategy)
                    if kind == "already":
                        return "success", reason, ms
                    if kind in ("full", "hard_fail"):
                        return "fail", reason, ms
                    if kind == "auth_fail":
                        return "auth_fail", reason, ms
                    return "retry", reason, ms
                return "retry", p_msg, ms

            ms = round((time.monotonic() - t0) * 1000)
            kind, reason = snatcher.classify_message(code, msg, snatch_strategy)
            if kind == "already":
                return "success", reason, ms
            if kind == "auth_fail":
                return "auth_fail", reason, ms
            if kind == "not_open":
                return "not_open", reason, ms
            if kind == "busy":
                await poll_status(session, b_type)
                return "retry", reason, ms
            if kind in ("full", "hard_fail"):
                return "fail", reason, ms
            return "retry", reason, ms

        round_num = 0
        while round_num < max_rounds and not auth_dead:
            pending = [i for i, d in enumerate(done_flags) if not d]
            if not pending:
                break

            if not gate_opened:
                gi = pending[0]
                idx = active_indices[gi]
                cid = groups[gi][idx]
                outcome, detail, ms = await submit_cid(gi, idx + 1, cid)
                if outcome == "not_open":
                    await ws.send_json({
                        "type": "step", "group": groups[gi][0], "cid": cid, "rank": idx + 1,
                        "phase": "探路：尚未开闸", "detail": detail, "attempts": attempts_count[gi], "ms": ms, "live": True,
                    })
                    await asyncio.sleep(pre_probe_interval)
                    continue
                if outcome == "auth_fail":
                    if not await try_hot_refresh():
                        auth_dead = True
                        break
                    continue
                gate_opened = True
                if outcome == "success":
                    done_flags[gi] = True
                    await ws.send_json({
                        "type": "step", "group": groups[gi][0], "cid": cid, "rank": idx + 1,
                        "phase": "实操成功 ✓", "detail": detail, "attempts": attempts_count[gi], "ms": ms, "live": True,
                    })
                elif outcome == "fail":
                    active_indices[gi] += 1
                    has_next = active_indices[gi] < len(groups[gi])
                    if not has_next:
                        done_flags[gi] = True
                    await ws.send_json({
                        "type": "step", "group": groups[gi][0], "cid": cid, "rank": idx + 1,
                        "phase": "满员切备选" if has_next else "实操未中",
                        "detail": detail, "attempts": attempts_count[gi], "ms": ms, "live": True,
                    })
                continue

            round_num += 1
            any_progress = False
            for gi in pending:
                while not done_flags[gi]:
                    idx = active_indices[gi]
                    if idx >= len(groups[gi]):
                        done_flags[gi] = True
                        break
                    cid = groups[gi][idx]
                    outcome, detail, ms = await submit_cid(gi, idx + 1, cid)
                    if outcome == "success":
                        done_flags[gi] = True
                        any_progress = True
                        await ws.send_json({
                            "type": "step", "group": groups[gi][0], "cid": cid, "rank": idx + 1,
                            "phase": "实操成功 ✓", "detail": detail, "attempts": attempts_count[gi], "ms": ms, "live": True,
                        })
                        break
                    if outcome == "fail":
                        active_indices[gi] += 1
                        any_progress = True
                        has_next = active_indices[gi] < len(groups[gi])
                        if not has_next:
                            done_flags[gi] = True
                        await ws.send_json({
                            "type": "step", "group": groups[gi][0], "cid": cid, "rank": idx + 1,
                            "phase": "满员切备选" if has_next else "实操未中",
                            "detail": detail, "attempts": attempts_count[gi], "ms": ms, "live": True,
                        })
                        continue
                    if outcome == "auth_fail":
                        if await try_hot_refresh():
                            continue
                        auth_dead = True
                        break
                    if outcome == "not_open":
                        gate_opened = False
                        await ws.send_json({
                            "type": "step", "group": groups[gi][0], "cid": cid, "rank": idx + 1,
                            "phase": "尚未开闸", "detail": detail, "attempts": attempts_count[gi], "ms": ms, "live": True,
                        })
                        break
                    await ws.send_json({
                        "type": "step", "group": groups[gi][0], "cid": cid, "rank": idx + 1,
                        "phase": f"重试中 ({detail[:16]})", "detail": detail, "attempts": attempts_count[gi], "ms": ms, "live": True,
                    })
                    break
                if auth_dead:
                    break
            if auth_dead:
                break
            if not any_progress and round_num < max_rounds:
                await asyncio.sleep(0.15)

        # 3. 战后自动拉取官方最终已选课表核验
        verified_ids: List[str] = []
        if not auth_dead and auth_mgr.student_data:
            batches = jnu_auth.get_selectable_batches(auth_mgr.student_data)
            for b in batches:
                items = await asyncio.to_thread(jnu_auth.fetch_selected_courses, auth, b["code"], str(b.get("typeCode") or "02"))
                for it in items:
                    sid = str(it.get("teachingClassID") or it.get("teachingClassId") or "")
                    if sid:
                        verified_ids.append(sid)
            await ws.send_json({"type": "verified", "class_ids": verified_ids})

    await ws.send_json({
        "type": "done",
        "live": True,
        "ms": round((time.monotonic() - started_all) * 1000),
    })


def create_app(state_path: Path = STATE, catalog_path: Path = CATALOG, curl_path: Path = CURL_FILE) -> web.Application:
    app = web.Application(middlewares=[local_only], client_max_size=2**20)
    auth_mgr = AuthManager(curl_path=curl_path)
    active_sockets: set[web.WebSocketResponse] = set()
    assist_task_holder: Dict[str, Optional[asyncio.Task]] = {"task": None}

    async def broadcast(payload: Dict[str, Any]):
        for sock in list(active_sockets):
            if sock.closed:
                active_sockets.discard(sock)
                continue
            with contextlib.suppress(ConnectionError, RuntimeError):
                await sock.send_json(payload)

    def start_fast_assist_bg(
        port: int,
        preferred: str = "专业课选课轮次",
        credentials: Optional[tuple[str, str]] = None,
    ):
        old = assist_task_holder.get("task")
        if old and not old.done():
            old.cancel()

        async def _runner():
            try:
                async def on_evt(stage: str, message: str):
                    await broadcast({"type": "assist", "stage": stage, "message": message})

                res = await jnu_auth.watch_and_fast_assist_cdp(
                    port=port,
                    preferred_keyword=preferred,
                    login_credentials=credentials,
                    timeout_sec=180.0,
                    on_event=on_evt,
                )
                if res.get("ok"):
                    st = await asyncio.to_thread(auth_mgr.refresh, "cdp", port, False)
                    await broadcast({
                        "type": "assist_done",
                        "ok": bool(st.get("connected")),
                        "message": f"秒接力完成！已自动认证：{st['student_name']} ({st['student_code']})" if st.get("connected") else res.get("message", ""),
                        "auth": st,
                    })
                else:
                    await broadcast({"type": "assist_done", "ok": False, "message": res.get("message", "接力结束")})
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                await broadcast({"type": "assist_done", "ok": False, "message": f"接力异常: {exc}"})

        assist_task_holder["task"] = asyncio.create_task(_runner())

    async def catalog(_):
        if not catalog_path.exists():
            return web.json_response({
                "courses": {},
                "batches": [{"code": "", "name": "请先登录并点击云端抓课", "type_code": "02", "type_name": "正选", "begin_time": "2026-12-29 10:00:00", "end_time": ""}],
                "updated": "尚未扫描（请先认证后点击云端抓课）",
                "campus": "",
                "reference": [],
                "browsers": browsers(),
            })
        try:
            data = read_catalog(catalog_path)
        except (OSError, ValueError, KeyError):
            raise web.HTTPServiceUnavailable(text="课程目录不可用，请检查 courses_catalog.json")
        try:
            data["reference"] = references()
        except (OSError, ValueError, SyntaxError, KeyError):
            data["reference"] = []
        data["browsers"] = browsers()
        return web.json_response(data)

    async def state(request: web.Request):
        if request.method == "GET":
            if not state_path.exists():
                return web.json_response(None)
            return web.Response(body=state_path.read_bytes(), content_type="application/json")
        try:
            obj = await request.json()
            if not valid_state(obj):
                raise ValueError
            text = json.dumps(obj, ensure_ascii=False, allow_nan=False, indent=2)
        except (ValueError, TypeError, RecursionError):
            raise web.HTTPBadRequest(text="方案数据不合法")
        tmp = state_path.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(state_path)
        return web.json_response({"saved": True})

    async def clock(_):
        now_ms = time.time_ns() // 1_000_000
        return web.json_response({
            "now": now_ms,
            "server_offset_ms": round(auth_mgr.server_offset_sec * 1000),
            "rtt_ms": round(auth_mgr.rtt_ms, 1) if auth_mgr.rtt_ms is not None else None,
            "clock_synced": auth_mgr.clock_synced,
        })

    async def auth_status(_):
        st = await asyncio.to_thread(auth_mgr.status_dict, True)
        return web.json_response(st)

    async def auth_launch(request: web.Request):
        body = await request.json() if request.can_read_body else {}
        port = int(body.get("cdp_port") or auth_mgr.cdp_port or 9222)
        auth_mgr.cdp_port = port
        ok = await asyncio.to_thread(jnu_auth.launch_debug_browser, port)
        st = await asyncio.to_thread(auth_mgr.status_dict, True)
        if ok and not st.get("connected"):
            credentials = await asyncio.to_thread(credential_store.read_login_credentials)
            start_fast_assist_bg(port, str(body.get("preferred_batch") or "专业课选课轮次"), credentials)
        else:
            credentials = None
        if not ok:
            message = "未能启动调试浏览器，请检查浏览器路径"
        elif credentials:
            message = (
                f"调试浏览器已就绪 (:{port})！已保存账号会自动填入，请手动完成滑块。"
                "通过后自动提交登录并进入专业课轮次。"
            )
        else:
            message = (
                f"调试浏览器已就绪 (:{port})！请手动输入账号密码并登录，"
                "工作台会自动检测登录状态并接力进入选课。"
            )
        return web.json_response({
            "ok": ok,
            "message": message,
            "auth": st,
        })

    async def auth_refresh(request: web.Request):
        body = await request.json() if request.can_read_body else {}
        src = str(body.get("source") or "auto")
        port = int(body.get("cdp_port") or auth_mgr.cdp_port or 9222)
        reload_tab = bool(body.get("reload_tab", False))
        st = await asyncio.to_thread(auth_mgr.refresh, src, port, reload_tab)
        return web.json_response(st)

    async def auth_import_curl(request: web.Request):
        body = await request.json()
        curl_text = str(body.get("curl_text") or "")
        st = await asyncio.to_thread(auth_mgr.import_curl, curl_text)
        return web.json_response(st)

    async def auth_assist_login(request: web.Request):
        body = await request.json() if request.can_read_body else {}
        port = int(body.get("cdp_port") or auth_mgr.cdp_port or 9222)
        auth_mgr.cdp_port = port
        preferred = str(body.get("preferred_batch") or "专业课选课轮次")
        if not await asyncio.to_thread(jnu_auth.is_cdp_available, port):
            return web.json_response({
                "ok": False, "stage": "no_cdp",
                "message": f"未检测到调试浏览器 (:{port})，请先点「唤起调试浏览器」",
                "auth": await asyncio.to_thread(auth_mgr.status_dict, True),
            })
        credentials = await asyncio.to_thread(credential_store.read_login_credentials)
        start_fast_assist_bg(port, preferred, credentials)
        return web.json_response({
            "ok": True,
            "stage": "watching",
            "message": (
                "已开启登录接力：保存的账号密码会自动填入，完成滑块后自动登录并进入选课。"
                if credentials else
                "已开启登录接力：请手动填写账号密码并登录，工作台会自动检测后进入选课。"
            ),
            "auth": await asyncio.to_thread(auth_mgr.status_dict, True),
        })

    async def credentials_status(_):
        try:
            return web.json_response(credential_store.credential_status())
        except (OSError, RuntimeError) as exc:
            raise web.HTTPServiceUnavailable(text=str(exc))

    async def save_credentials(request: web.Request):
        try:
            body = await request.json()
            username = str(body.get("username") or "").strip()
            password = str(body.get("password") or "")
            if not username or not password:
                raise ValueError("请输入账号和密码")
            await asyncio.to_thread(credential_store.save_login_credentials, username, password)
            return web.json_response({"configured": True, "username": username})
        except ValueError as exc:
            raise web.HTTPBadRequest(text=str(exc))
        except (OSError, RuntimeError) as exc:
            raise web.HTTPServiceUnavailable(text=str(exc))

    async def clear_credentials(_request: web.Request):
        try:
            await asyncio.to_thread(credential_store.delete_login_credentials)
            return web.json_response({"configured": False, "username": ""})
        except (OSError, RuntimeError) as exc:
            raise web.HTTPServiceUnavailable(text=str(exc))

    async def diagnostics(_):
        res = await asyncio.to_thread(auth_mgr.run_diagnostics, catalog_path)
        return web.json_response(res)

    async def cloud_scan(request: web.Request):
        body = await request.json() if request.can_read_body else {}
        include_qxkc = bool(body.get("include_qxkc", False))
        keyword = str(body.get("keyword") or "").strip()
        all_campus = bool(body.get("all_campus", False))

        if not auth_mgr.auth:
            st = await asyncio.to_thread(auth_mgr.refresh, "auto")
            if not st["connected"]:
                raise web.HTTPUnauthorized(text=f"云端抓课前请先完成认证：{st['error']}")

        src = auth_mgr.auth.source if auth_mgr.auth else "auto"
        try:
            cat_dict, ordered = await asyncio.to_thread(
                scanner.scan_all,
                src,
                auth_mgr.cdp_port,
                include_qxkc,
                keyword,
                all_campus,
            )
            fresh = read_catalog(catalog_path)
            return web.json_response({
                "ok": True,
                "scanned_count": len(ordered),
                "total_catalog": len(fresh["courses"]),
                "updated": fresh["updated"],
                "keyword": keyword,
            })
        except Exception as e:
            raise web.HTTPBadGateway(text=f"云端抓课失败: {e}")

    async def cloud_selected(_):
        if not auth_mgr.auth or not auth_mgr.student_data:
            st = await asyncio.to_thread(auth_mgr.refresh, "auto")
            if not st["connected"]:
                raise web.HTTPUnauthorized(text=f"同步官方已选前请先认证：{st['error']}")
        assert auth_mgr.auth is not None and auth_mgr.student_data is not None
        batches = jnu_auth.get_selectable_batches(auth_mgr.student_data)
        items = []
        class_ids = []
        for b in batches:
            bt = str(b.get("typeCode") or "02")
            res = await asyncio.to_thread(jnu_auth.fetch_selected_courses, auth_mgr.auth, b["code"], bt)
            for it in res:
                cid = str(it.get("teachingClassID") or it.get("teachingClassId") or "")
                if cid and cid not in class_ids:
                    class_ids.append(cid)
                items.append({
                    "class_id": cid,
                    "course_name": it.get("courseName") or "",
                    "teacher": it.get("teacherName") or "",
                    "batch_code": b["code"],
                    "batch_type": bt,
                })
        return web.json_response({"ok": True, "class_ids": class_ids, "items": items})

    async def cloud_capacities(request: web.Request):
        body = await request.json()
        cids = [str(x) for x in (body.get("class_ids") or [])][:40]
        if not cids:
            return web.json_response({"ok": True, "live": False, "capacities": {}})
        if not auth_mgr.auth:
            st = await asyncio.to_thread(auth_mgr.refresh, "auto")
            if not st["connected"]:
                return web.json_response({"ok": False, "live": False, "error": st["error"], "capacities": {}})
        assert auth_mgr.auth is not None

        results: Dict[str, Dict[str, Any]] = {}
        headers = auth_mgr.auth.build_headers("02")
        async with aiohttp.ClientSession() as sess:
            async def fetch_one(cid: str):
                params = {"teachingClassId": cid, "capacitySuffix": "", "timestamp": str(int(time.time() * 1000))}
                try:
                    async with sess.get(CAPACITY_URL, params=params, headers=headers, timeout=aiohttp.ClientTimeout(total=5)) as r:
                        if r.status != 200:
                            return
                        txt = await r.text()
                        if "<html" in txt.lower():
                            return
                        j = json.loads(txt)
                        d = j.get("data") if isinstance(j.get("data"), dict) else j
                        sel = d.get("numberOfSelected") or d.get("selected") or d.get("yxrs")
                        cap = d.get("classCapacity") or d.get("capacity") or d.get("krl")
                        if sel is not None and cap is not None:
                            results[cid] = {
                                "selected": int(sel),
                                "capacity": int(cap),
                                "is_full": int(sel) >= int(cap),
                            }
                except Exception:
                    pass

            await asyncio.gather(*(fetch_one(cid) for cid in cids))
        return web.json_response({
            "ok": True,
            "live": True,
            "checked_at": datetime.now().strftime("%H:%M:%S"),
            "capacities": results,
        })

    async def socket_handler(request: web.Request):
        ws = web.WebSocketResponse(heartbeat=25, max_msg_size=65536)
        await ws.prepare(request)
        active_sockets.add(ws)
        task: Optional[asyncio.Task] = None

        async def stop():
            nonlocal task
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, ConnectionError):
                    await task
                task = None

        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    break
                try:
                    payload = msg.json()
                    if not isinstance(payload, dict):
                        raise ValueError
                    mtype = payload.get("type")
                    if mtype == "stop":
                        await stop()
                        await ws.send_json({"type": "stopped"})
                        continue
                    if task and not task.done():
                        raise ValueError

                    courses = read_catalog(catalog_path)["courses"]
                    groups = payload.get("groups")
                    if not isinstance(groups, list) or not 1 <= len(groups) <= 100:
                        raise ValueError
                    if not all(isinstance(g, list) and 1 <= len(g) <= 3 and all(i in courses for i in g) for g in groups):
                        raise ValueError

                    if mtype == "rehearse":
                        if payload.get("dry_run") is not True:
                            raise ValueError
                        delay = min(2.0, max(0.05, float(payload.get("delay", 350)) / 1000.0))
                        task = asyncio.create_task(rehearse(ws, groups, courses, delay))
                    elif mtype == "snatch":
                        if payload.get("confirm_live") is not True:
                            raise ValueError("缺少实操二次确认标志")
                        wishes = payload.get("wishes") if isinstance(payload.get("wishes"), dict) else {}
                        opts = payload.get("options") if isinstance(payload.get("options"), dict) else {}
                        task = asyncio.create_task(run_live_snatch(ws, auth_mgr, groups, courses, wishes, opts))
                    else:
                        raise ValueError
                except (ValueError, TypeError, KeyError, OSError) as exc:
                    await ws.send_json({"type": "error", "message": str(exc) or "仅支持本地目录中的有效队列"})
        finally:
            active_sockets.discard(ws)
            await stop()
        return ws

    app.router.add_get("/api/catalog", catalog)
    app.router.add_get("/api/state", state)
    app.router.add_put("/api/state", state)
    app.router.add_get("/api/clock", clock)
    app.router.add_get("/api/auth/status", auth_status)
    app.router.add_post("/api/auth/launch-browser", auth_launch)
    app.router.add_post("/api/auth/refresh", auth_refresh)
    app.router.add_post("/api/auth/import-curl", auth_import_curl)
    app.router.add_post("/api/auth/assist-login", auth_assist_login)
    app.router.add_get("/api/auth/credentials", credentials_status)
    app.router.add_post("/api/auth/credentials", save_credentials)
    app.router.add_post("/api/auth/credentials/delete", clear_credentials)
    app.router.add_post("/api/diagnostics", diagnostics)
    app.router.add_post("/api/cloud/scan", cloud_scan)
    app.router.add_post("/api/cloud/selected", cloud_selected)
    app.router.add_post("/api/cloud/capacities", cloud_capacities)
    app.router.add_get("/ws", socket_handler)
    app.router.add_get("/", asset)
    app.router.add_get("/{file}", asset)
    return app


def bind(port: int) -> socket.socket:
    for candidate in range(port, min(port + 100, 65536)):
        sock = socket.socket()
        try:
            sock.bind(("127.0.0.1", candidate))
            return sock
        except OSError:
            sock.close()
    raise OSError("No free local port")


def launch(url: str):
    try:
        preferred = json.loads(STATE.read_text("utf-8")).get("browser")
    except (OSError, ValueError, AttributeError):
        preferred = None
    for exe in sorted(browsers(), key=lambda x: x != preferred):
        try:
            subprocess.Popen([
                exe, "--app=" + url, "--window-size=1440,900", "--no-first-run",
                "--no-default-browser-check", f"--user-data-dir={ROOT / '.ui_app_profile'}",
            ])
            return
        except OSError:
            continue
    webbrowser.open(url)


async def serve(args):
    runner = web.AppRunner(create_app())
    await runner.setup()
    sock = bind(args.port)
    await web.SockSite(runner, sock).start()
    url = f"http://127.0.0.1:{sock.getsockname()[1]}/"
    print(url, flush=True)
    try:
        if not args.no_window:
            launch(url)
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-window", action="store_true")
    parser.add_argument("--port", type=int, default=8765)
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(serve(parser.parse_args()))
