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
import threading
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
from live_engine import run_live_snatch

ROOT = Path(__file__).resolve().parent
CATALOG = ROOT / "courses_catalog.json"
STATE = ROOT / "workbench_state.json"
CURL_FILE = ROOT / "curl_input.txt"
LOG_FILE = ROOT / "snatch.log"
ASSETS = {
    "index.html", "styles.css", "app.js", "scheduler.js",
    "timetable.js", "exporter.js", "icons.js", "views.js", "snatch.js",
}

STATUS_URL = f"{jnu_auth.BASE_URL}/elective/studentstatus.do"
CAPACITY_URL = f"{jnu_auth.BASE_URL}/elective/teachingclass/capacity.do"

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


def load_merged_courses(catalog_path: Path, state_path: Path) -> Dict[str, Any]:
    """加载主课程目录并合并 workbench_state.json 中的 extra 课程（主目录字段优先）。"""
    merged: Dict[str, Any] = {}
    if state_path.exists():
        try:
            st = json.loads(state_path.read_text("utf-8-sig"))
            extra = st.get("extra") if isinstance(st, dict) else None
            if isinstance(extra, dict):
                for cid, c in extra.items():
                    if isinstance(cid, str) and isinstance(c, dict):
                        merged[cid] = c
        except Exception:
            pass
    if catalog_path.exists():
        merged.update(read_catalog(catalog_path)["courses"])
    return merged


def _first_not_none(d: Dict[str, Any], *keys: str):
    for k in keys:
        if k in d and d[k] is not None and d[k] != "":
            return d[k]
    return None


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
    if not isinstance(state, dict) or state.get("version") not in (1, 2):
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


def read_enabled_login_credentials(state_path: Path):
    try:
        if not state_path.exists():
            return None
        state = json.loads(state_path.read_text("utf-8"))
        if state.get("useSavedLoginCredentials") is not True:
            return None
        return credential_store.read_login_credentials()
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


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
        self.ever_connected: bool = False
        self.drop_notified: bool = False
        self._last_cdp_info: Dict[str, Any] = {"cdp_open": False, "jnu_tab": False, "tab_title": ""}
        self._last_cdp_port: Optional[int] = None
        self._state_lock = threading.RLock()
        self.lock: asyncio.Lock = asyncio.Lock()

    def verify_alive_status(self) -> tuple[str, str]:
        """轻量心跳保活与存活检测（明确区分 ok / auth_fail / transient）。"""
        if not self.auth:
            return "auth_fail", "尚未认证"
        status, stu, reason = jnu_auth.verify_student_status(self.auth, self.auth.student_code, timeout=6.0)
        if status == "ok" and stu:
            self.student_data = stu
            self.last_verified_at = datetime.now().strftime("%H:%M:%S")
            self.drop_notified = False
            return "ok", ""
        return status, reason

    def verify_alive_fast(self) -> bool:
        """兼容旧接口的布尔心跳检测。"""
        return self.verify_alive_status()[0] == "ok"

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
        with self._state_lock:
            port = self.cdp_port
        if probe_cdp:
            probed = self._cdp_tab_summary(port)
            with self._state_lock:
                self._last_cdp_info = probed
                self._last_cdp_port = port
                cdp_info = dict(probed)
        else:
            with self._state_lock:
                if self._last_cdp_port == port:
                    cdp_info = dict(self._last_cdp_info)
                else:
                    cdp_info = {"cdp_open": False, "jnu_tab": False, "tab_title": ""}
        with self._state_lock:
            a = self.auth
            stu = self.student_data
            offset_sec = self.server_offset_sec
            rtt_ms = self.rtt_ms
            clock_synced = self.clock_synced
            last_verified_at = self.last_verified_at
            last_error = self.last_error
        batches = jnu_auth.get_selectable_batches(stu) if stu else []
        cookie_count = len([x for x in (a.cookie.split(";") if a and a.cookie else []) if "=" in x])
        return {
            "connected": bool(a and stu),
            "source": a.source if a else "none",
            "cdp_port": port,
            "cdp_open": cdp_info["cdp_open"],
            "jnu_tab": cdp_info["jnu_tab"],
            "tab_title": cdp_info["tab_title"],
            "has_curl_file": self.curl_path.exists(),
            "student_code": a.student_code if a else "",
            "student_name": a.student_name if a else "",
            "campus": a.campus if a else "",
            "campus_name": (stu or {}).get("campusName", ""),
            "college_name": (stu or {}).get("collegeName", ""),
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
            "server_offset_ms": round(offset_sec * 1000),
            "rtt_ms": round(rtt_ms, 1) if rtt_ms is not None else None,
            "clock_synced": clock_synced,
            "last_verified_at": last_verified_at,
            "error": last_error,
        }

    def refresh(
        self,
        source: str = "auto",
        cdp_port: Optional[int] = None,
        reload_tab: bool = False,
        sync_clock: bool = True,
    ) -> Dict[str, Any]:
        if cdp_port:
            self.cdp_port = int(cdp_port)
        self.last_error = ""
        fb_code = fallback_student_code()

        if reload_tab and source in ("auto", "cdp"):
            if jnu_auth.reload_cdp_jnu_tab(self.cdp_port):
                time.sleep(1.2)

        tried = []
        cdp_open = False
        if source in ("auto", "cdp"):
            cdp_open = jnu_auth.is_cdp_available(self.cdp_port)
            cdp_auth = jnu_auth.try_extract_from_cdp(self.cdp_port) if cdp_open else None
            if cdp_auth:
                st_kind, stu, reason = jnu_auth.verify_student_status(cdp_auth, fb_code)
                if st_kind == "ok" and stu:
                    self.auth = cdp_auth
                    self.student_data = stu
                    self.ever_connected = True
                    self.drop_notified = False
                    self.last_verified_at = datetime.now().strftime("%H:%M:%S")
                    if sync_clock:
                        self._try_sync_clock()
                    return self.status_dict()
                tried.append(f"CDP Token 校验失败({reason})" if reason else "CDP Token 已失效")
            else:
                tried.append("CDP 端口未打开" if not cdp_open else "调试浏览器尚未进入选课页")

        if source in ("auto", "curl"):
            curl_auth = jnu_auth.parse_curl_file(str(self.curl_path))
            if curl_auth:
                st_kind, stu, reason = jnu_auth.verify_student_status(curl_auth, fb_code)
                if st_kind == "ok" and stu:
                    self.auth = curl_auth
                    self.student_data = stu
                    self.ever_connected = True
                    self.drop_notified = False
                    self.last_verified_at = datetime.now().strftime("%H:%M:%S")
                    if sync_clock:
                        self._try_sync_clock()
                    return self.status_dict()
                tried.append(f"curl_input.txt 校验失败({reason})" if reason else "curl_input.txt 已过期")
            else:
                tried.append("curl_input.txt 缺失或格式无效")

        # 保护内存中已有登录态：若 CDP 关闭、cURL 不可用或单次网络抖动，先校验内存登录态，非明确 auth_fail 绝不误清空
        if self.auth is not None:
            st_kind, stu, reason = jnu_auth.verify_student_status(self.auth, fb_code)
            if st_kind == "ok" and stu:
                self.student_data = stu
                self.ever_connected = True
                self.drop_notified = False
                self.last_verified_at = datetime.now().strftime("%H:%M:%S")
                if sync_clock:
                    self._try_sync_clock()
                res = self.status_dict()
                if source == "cdp" and not cdp_open:
                    res["error"] = "调试浏览器未运行，已保留当前有效登录态"
                return res
            if st_kind == "transient":
                # 瞬时网络抖动/5xx：保留内存登录态并提示错误
                self.last_error = f"网络波动({reason})，已保留当前内存登录态"
                return self.status_dict()

        self.auth = None
        self.student_data = None
        self.last_error = "；".join(tried) or "未获取到有效认证"
        return self.status_dict()

    def import_curl(self, curl_text: str) -> Dict[str, Any]:
        text = (curl_text or "").strip()
        if not text:
            return self.refresh(source="curl")

        # 先解析并校验有效，再原子落盘覆盖 curl_input.txt，避免无效文本破坏原文件或清空有效登录态
        parsed = jnu_auth.parse_curl_text(text)
        if not parsed:
            res = self.status_dict()
            res["import_ok"] = False
            res["error"] = "cURL 格式无效：未找到 jwxk.jnu.edu.cn 的 Cookie 或 Token（未覆盖原 curl_input.txt）"
            return res

        fb_code = fallback_student_code()
        st_kind, stu, reason = jnu_auth.verify_student_status(parsed, fb_code)
        if st_kind != "ok" or not stu:
            res = self.status_dict()
            res["import_ok"] = False
            res["error"] = f"粘贴的 cURL 验证未通过({reason or '已过期或无效'})，未覆盖原 curl_input.txt"
            return res

        tmp = self.curl_path.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(self.curl_path)

        self.auth = parsed
        self.student_data = stu
        self.ever_connected = True
        self.drop_notified = False
        self.last_error = ""
        self.last_verified_at = datetime.now().strftime("%H:%M:%S")
        self._try_sync_clock()
        res = self.status_dict()
        res["import_ok"] = True
        return res

    def _try_sync_clock(self) -> bool:
        with self._state_lock:
            a = self.auth
        if not a:
            return False
        try:
            off, rtt = jnu_auth.sync_server_time_offset(a, samples=2)
            with self._state_lock:
                self.server_offset_sec = off
                self.rtt_ms = rtt
                self.clock_synced = True
            return True
        except Exception:
            return False

    def sync_clock(self, samples: int = 3) -> Dict[str, Any]:
        """独立轻量教务服务器对时接口逻辑。失败时绝不亮假绿灯。"""
        try:
            off, rtt = jnu_auth.sync_server_time_offset(self.auth, samples=samples)
            self.server_offset_sec = off
            self.rtt_ms = rtt
            self.clock_synced = True
            now_ms = time.time_ns() // 1_000_000
            srv_str = datetime.fromtimestamp(time.time() + off, tz=jnu_auth.CN_TZ).strftime("%H:%M:%S.%f")[:-3]
            return {
                "ok": True,
                "now": now_ms,
                "server_offset_ms": round(off * 1000),
                "rtt_ms": round(rtt, 1),
                "clock_synced": True,
                "server_time": srv_str,
            }
        except Exception as exc:
            self.clock_synced = False
            self.rtt_ms = None
            return {
                "ok": False,
                "now": time.time_ns() // 1_000_000,
                "server_offset_ms": round(self.server_offset_sec * 1000),
                "rtt_ms": None,
                "clock_synced": False,
                "error": str(exc),
            }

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
                self.clock_synced = False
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
            sel_err = ""
            if self.auth and st["batches"]:
                try:
                    total_sel = 0
                    for b in st["batches"]:
                        total_sel += len(jnu_auth.fetch_selected_courses(self.auth, b["code"], b["type_code"]))
                    sel_count = total_sel
                except Exception as se:
                    sel_err = str(se)
            checks.append({
                "id": "catalog", "name": "课程目录与官方已选同步",
                "status": "warn" if sel_err else "ok", "latency_ms": None,
                "summary": f"本地目录 {len(cat['courses'])} 班" + (f" · 官方已选 {sel_count} 门" if sel_count is not None else (" · 官方已选拉取失败" if sel_err else "")),
                "detail": sel_err or f"最近扫描：{cat['updated']} · 如需最新余量可点「云端抓课」",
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


def create_app(state_path: Path = STATE, catalog_path: Path = CATALOG, curl_path: Path = CURL_FILE) -> web.Application:
    app = web.Application(middlewares=[local_only], client_max_size=2**20)
    auth_mgr = AuthManager(curl_path=curl_path)
    active_sockets: set[web.WebSocketResponse] = set()
    assist_task_holder: Dict[str, Optional[asyncio.Task]] = {"task": None}
    launch_task_holder: Dict[str, Optional[asyncio.Task]] = {"task": None}
    clock_task_holder: Dict[str, Optional[asyncio.Task]] = {"task": None}
    bg_tasks: set[asyncio.Task] = set()
    # 全局实操单实例互斥锁状态：防止多标签页同时发起实操抢课撞锁
    live_snatch_holder: Dict[str, Any] = {"task": None, "ws": None}

    def is_live_snatch_running() -> bool:
        t = live_snatch_holder.get("task")
        return bool(t and not t.done())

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
        login_credentials: Optional[tuple[str, str]] = None,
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
                    login_credentials=login_credentials,
                    timeout_sec=180.0,
                    on_event=on_evt,
                )
                if res.get("ok"):
                    # 首次进入选课页时 studentInfo 可能延迟写入，短间隔重试避免竞态失败
                    st: Dict[str, Any] = {}
                    for delay in (0.0, 0.2, 0.4, 0.8):
                        if delay > 0:
                            await asyncio.sleep(delay)
                        async with auth_mgr.lock:
                            st = await asyncio.to_thread(auth_mgr.refresh, "cdp", port, False, False)
                        if st.get("connected"):
                            break
                    after_login = "minimize"  # minimize(推荐:保留CDP续签) | keep | close
                    try:
                        if state_path.exists():
                            st_disk = json.loads(state_path.read_text("utf-8"))
                            if st_disk.get("afterLoginBrowser") in ("minimize", "keep", "close"):
                                after_login = st_disk["afterLoginBrowser"]
                    except Exception:
                        pass
                    extra_tip = ""
                    if st.get("connected"):
                        if after_login == "minimize":
                            if await asyncio.to_thread(jnu_auth.minimize_debug_browser, port):
                                extra_tip = "，已自动最小化调试浏览器（保留后台 CDP 续签）"
                        elif after_login == "close":
                            if await asyncio.to_thread(jnu_auth.close_debug_browser, port):
                                st = await asyncio.to_thread(auth_mgr.status_dict, True)
                                extra_tip = "，已自动关闭调试浏览器"
                    msg_ok = f"登录认证成功：{st['student_name']} ({st['student_code']}){extra_tip}"
                    await broadcast({
                        "type": "assist_done",
                        "ok": bool(st.get("connected")),
                        "message": msg_ok if st.get("connected") else res.get("message", ""),
                        "auth": st,
                    })
                    if st.get("connected"):
                        # 在 assist_done 广播之后再启动后台对时，保证前端不会收到旧快照反向覆盖对时状态。
                        prev_clock = clock_task_holder.get("task")
                        if prev_clock and not prev_clock.done():
                            prev_clock.cancel()

                        async def sync_clock_later():
                            with contextlib.suppress(Exception):
                                synced = await asyncio.to_thread(auth_mgr._try_sync_clock)
                                if synced:
                                    await broadcast({
                                        "type": "auth_recovered",
                                        "message": "服务器时间校准完成",
                                        "auth": await asyncio.to_thread(auth_mgr.status_dict, True),
                                    })

                        clock_task_holder["task"] = asyncio.create_task(sync_clock_later())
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

    async def time_sync(_):
        res = await asyncio.to_thread(auth_mgr.sync_clock, 3)
        return web.json_response(res)

    async def auth_status(_):
        st = await asyncio.to_thread(auth_mgr.status_dict, True)
        return web.json_response(st)

    async def auth_launch(request: web.Request):
        body = await request.json() if request.can_read_body else {}
        port = int(body.get("cdp_port") or auth_mgr.cdp_port or 9222)
        preferred = str(body.get("preferred_batch") or "专业课选课轮次")
        pending_launch = launch_task_holder.get("task")
        if pending_launch and not pending_launch.done():
            return web.json_response({
                "ok": True,
                "message": f"正在启动调试浏览器 (:{auth_mgr.cdp_port})，请稍候...",
                "auth": await asyncio.to_thread(auth_mgr.status_dict, False),
            })
        auth_mgr.cdp_port = port

        async def launch_and_assist():
            try:
                ok = await asyncio.to_thread(jnu_auth.launch_debug_browser, port)
                if not ok:
                    await broadcast({"type": "assist", "stage": "launch_failed", "message": "调试浏览器启动失败，请检查浏览器路径"})
                    return
                st = await asyncio.to_thread(auth_mgr.status_dict, True)
                if not st.get("connected"):
                    credentials = await asyncio.to_thread(read_enabled_login_credentials, state_path)
                    start_fast_assist_bg(port, preferred, credentials)
                    await broadcast({
                        "type": "assist",
                        "stage": "launched",
                        "message": f"调试浏览器已就绪 (:{port})，请完成滑块后将自动接力登录",
                        "auth": st,
                    })
                else:
                    await broadcast({"type": "assist", "stage": "launched", "message": f"调试浏览器已就绪 (:{port})", "auth": st})
            except Exception as exc:
                logger.exception("launch_debug_browser background task failed")
                await broadcast({"type": "assist", "stage": "launch_failed", "message": f"调试浏览器启动异常: {exc}"})

        launch_task_holder["task"] = asyncio.create_task(launch_and_assist())
        return web.json_response({
            "ok": True,
            "message": f"正在启动调试浏览器 (:{port})，就绪后会自动接力登录并提取认证信息",
            "auth": await asyncio.to_thread(auth_mgr.status_dict, False),
        })

    async def auth_refresh(request: web.Request):
        body = await request.json() if request.can_read_body else {}
        src = str(body.get("source") or "auto")
        port = int(body.get("cdp_port") or auth_mgr.cdp_port or 9222)
        reload_tab = bool(body.get("reload_tab", False))
        async with auth_mgr.lock:
            st = await asyncio.to_thread(auth_mgr.refresh, src, port, reload_tab)
        return web.json_response(st)

    async def auth_import_curl(request: web.Request):
        body = await request.json()
        curl_text = str(body.get("curl_text") or "")
        async with auth_mgr.lock:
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
        await asyncio.to_thread(jnu_auth.bring_debug_browser_to_front, port)
        credentials = await asyncio.to_thread(read_enabled_login_credentials, state_path)
        start_fast_assist_bg(port, preferred, credentials)
        return web.json_response({
            "ok": True,
            "stage": "watching",
            "message": "已将调试浏览器置顶并开启极速接力监听：划完滑块瞬间将自动点登录 → 选专业课轮次 → 确认 → 抓 Token！",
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
            await asyncio.to_thread(credential_store.save_login_credentials, username, password)
            return web.json_response({"configured": True, "username": username})
        except ValueError as exc:
            raise web.HTTPBadRequest(text=str(exc))
        except (OSError, RuntimeError) as exc:
            raise web.HTTPServiceUnavailable(text=str(exc))

    async def clear_credentials(_request):
        try:
            await asyncio.to_thread(credential_store.delete_login_credentials)
            return web.json_response({"configured": False, "username": ""})
        except (OSError, RuntimeError) as exc:
            raise web.HTTPServiceUnavailable(text=str(exc))

    async def auth_bring_front(request: web.Request):
        body = await request.json() if request.can_read_body else {}
        port = int(body.get("cdp_port") or auth_mgr.cdp_port or 9222)
        ok = await asyncio.to_thread(jnu_auth.bring_debug_browser_to_front, port)
        return web.json_response({"ok": ok})

    async def auth_close_browser(request: web.Request):
        body = await request.json() if request.can_read_body else {}
        port = int(body.get("cdp_port") or auth_mgr.cdp_port or 9222)
        ok = await asyncio.to_thread(jnu_auth.close_debug_browser, port)
        st = await asyncio.to_thread(auth_mgr.status_dict, True)
        return web.json_response({"ok": ok, "auth": st})

    async def diagnostics(_):
        async with auth_mgr.lock:
            res = await asyncio.to_thread(auth_mgr.run_diagnostics, catalog_path)
        return web.json_response(res)

    async def cloud_scan(request: web.Request):
        body = await request.json() if request.can_read_body else {}
        include_qxkc = bool(body.get("include_qxkc", False))
        keyword = str(body.get("keyword") or "").strip()
        all_campus = bool(body.get("all_campus", False))

        if not auth_mgr.auth or not auth_mgr.student_data:
            async with auth_mgr.lock:
                st = await asyncio.to_thread(auth_mgr.refresh, "auto")
            if not st["connected"]:
                raise web.HTTPUnauthorized(text=f"云端抓课前请先完成认证：{st['error']}")

        src = auth_mgr.auth.source if auth_mgr.auth else "auto"
        try:
            # 直接复用内存中已验证的 auth + student_data，并透传 catalog_path/state_path 原子写盘保护历史引用
            cat_dict, ordered = await asyncio.to_thread(
                scanner.scan_all,
                src,
                auth_mgr.cdp_port,
                include_qxkc,
                keyword,
                all_campus,
                auth_mgr.auth,
                auth_mgr.student_data,
                str(catalog_path),
                str(state_path),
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
            async with auth_mgr.lock:
                st = await asyncio.to_thread(auth_mgr.refresh, "auto")
            if not st["connected"]:
                raise web.HTTPUnauthorized(text=f"同步官方已选前请先认证：{st['error']}")
        assert auth_mgr.auth is not None and auth_mgr.student_data is not None
        batches = jnu_auth.get_selectable_batches(auth_mgr.student_data)
        items = []
        class_ids = []
        try:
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
        except Exception as exc:
            msg = str(exc)
            if "登录" in msg or "302" in msg or "401" in msg or "403" in msg:
                raise web.HTTPUnauthorized(text=msg)
            raise web.HTTPBadGateway(text=msg)

        local_courses = load_merged_courses(catalog_path, state_path)
        missing_items = [it for it in items if it["class_id"] and it["class_id"] not in local_courses]
        return web.json_response({
            "ok": True,
            "class_ids": class_ids,
            "items": items,
            "missing_items": missing_items,
        })

    async def cloud_capacities(request: web.Request):
        body = await request.json()
        cids = [str(x) for x in (body.get("class_ids") or [])][:40]
        if not cids:
            return web.json_response({"ok": True, "live": False, "capacities": {}})
        if not auth_mgr.auth:
            async with auth_mgr.lock:
                st = await asyncio.to_thread(auth_mgr.refresh, "auto")
            if not st["connected"]:
                return web.json_response({"ok": False, "live": False, "auth_expired": True, "error": st["error"], "capacities": {}})
        assert auth_mgr.auth is not None

        results: Dict[str, Dict[str, Any]] = {}
        auth_expired = False
        headers = auth_mgr.auth.build_headers("02")
        sem = asyncio.Semaphore(5)

        async with aiohttp.ClientSession() as sess:
            async def fetch_one(cid: str):
                nonlocal auth_expired
                params = {"teachingClassId": cid, "capacitySuffix": "", "timestamp": str(int(time.time() * 1000))}
                async with sem:
                    try:
                        async with sess.get(
                            CAPACITY_URL,
                            params=params,
                            headers=headers,
                            timeout=aiohttp.ClientTimeout(total=5),
                            allow_redirects=False,
                        ) as r:
                            if r.status in (301, 302, 303, 307, 308, 401, 403):
                                auth_expired = True
                                return
                            if r.status != 200:
                                return
                            txt = await r.text()
                            low = txt.lower()
                            if "<html" in low or "<!doctype" in low:
                                if jnu_auth.is_login_html(txt):
                                    auth_expired = True
                                return
                            j = json.loads(txt)
                            if str(j.get("code", "")) in ("302", "401", "403"):
                                auth_expired = True
                                return
                            d = j.get("data") if isinstance(j.get("data"), dict) else j
                            sel = _first_not_none(d, "numberOfSelected", "selected", "yxrs")
                            cap = _first_not_none(d, "classCapacity", "capacity", "krl")
                            if sel is not None and cap is not None:
                                sel_i = int(sel)
                                cap_i = int(cap)
                                results[cid] = {
                                    "selected": sel_i,
                                    "capacity": cap_i,
                                    "is_full": sel_i >= cap_i,
                                }
                    except Exception:
                        pass

            await asyncio.gather(*(fetch_one(cid) for cid in cids))

        if auth_expired and not results:
            return web.json_response({
                "ok": False,
                "live": False,
                "auth_expired": True,
                "error": "云端余量探测发现登录已失效，请重新抓取 Token 或导入 cURL",
                "capacities": results,
            })
        return web.json_response({
            "ok": True,
            "live": True,
            "auth_expired": auth_expired,
            "checked_at": datetime.now().strftime("%H:%M:%S"),
            "capacities": results,
        })

    async def socket_handler(request: web.Request):
        ws = web.WebSocketResponse(heartbeat=25, max_msg_size=65536)
        await ws.prepare(request)
        active_sockets.add(ws)
        task: Optional[asyncio.Task] = None
        active_run_id: Any = None

        class _TaggedSocket:
            def __init__(self, inner: web.WebSocketResponse, run_id: Any):
                self._inner = inner
                self._run_id = run_id

            async def send_json(self, data: Any):
                if self._run_id is not None and isinstance(data, dict) and "run_id" not in data:
                    data = {**data, "run_id": self._run_id}
                await self._inner.send_json(data)

        async def stop(req_run_id: Any = None):
            nonlocal task, active_run_id
            if (
                req_run_id is not None
                and task is not None
                and not task.done()
                and active_run_id is not None
                and req_run_id != active_run_id
            ):
                return req_run_id
            old_task = task
            old_run_id = active_run_id
            task = None
            active_run_id = None
            stopped_id = old_run_id if req_run_id is None else req_run_id
            if not old_task:
                return stopped_id
            old_task.cancel()
            done, _ = await asyncio.wait({old_task}, timeout=1.0)
            if done:
                with contextlib.suppress(asyncio.CancelledError, ConnectionError, Exception):
                    old_task.result()
                return stopped_id

            # If cleanup exceeds 1s, unblock the websocket loop while keeping
            # live_snatch_holder locked until old_task's own finally finishes.
            async def finish_cancel():
                with contextlib.suppress(asyncio.CancelledError, ConnectionError, Exception):
                    await old_task

            cleaner = asyncio.create_task(finish_cancel())
            bg_tasks.add(cleaner)
            cleaner.add_done_callback(bg_tasks.discard)
            return stopped_id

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
                        stopped_id = await stop(payload.get("run_id"))
                        reply: Dict[str, Any] = {"type": "stopped"}
                        if stopped_id is not None:
                            reply["run_id"] = stopped_id
                        await ws.send_json(reply)
                        continue
                    if task and not task.done():
                        raise ValueError("当前连接已有任务运行中，请先停止")

                    courses = load_merged_courses(catalog_path, state_path)
                    groups = payload.get("groups")
                    if not isinstance(groups, list) or not 1 <= len(groups) <= 100:
                        raise ValueError
                    if not all(isinstance(g, list) and 1 <= len(g) <= 3 and all(i in courses for i in g) for g in groups):
                        raise ValueError

                    if mtype == "snatch":
                        if payload.get("confirm_live") is not True:
                            raise ValueError("缺少实操二次确认标志")
                        if is_live_snatch_running():
                            raise ValueError("已有实操抢课任务正在运行（全局单实例互斥保护），请先停止后再启动")
                        wishes = payload.get("wishes") if isinstance(payload.get("wishes"), dict) else {}
                        opts = payload.get("options") if isinstance(payload.get("options"), dict) else {}
                        req_run_id = payload.get("run_id")
                        tagged_ws = _TaggedSocket(ws, req_run_id)

                        async def _live_wrapper():
                            try:
                                await run_live_snatch(tagged_ws, auth_mgr, groups, courses, wishes, opts)
                            except asyncio.CancelledError:
                                raise
                            except Exception as exc:
                                logger.exception("[LIVE] unhandled exception in run_live_snatch")
                                with contextlib.suppress(ConnectionError, RuntimeError):
                                    await tagged_ws.send_json({"type": "error", "live": True, "message": f"实操引擎异常终止: {exc}"})
                            finally:
                                if (
                                    live_snatch_holder.get("ws") is ws
                                    and live_snatch_holder.get("task") is asyncio.current_task()
                                ):
                                    live_snatch_holder["task"] = None
                                    live_snatch_holder["ws"] = None

                        task = asyncio.create_task(_live_wrapper())
                        active_run_id = req_run_id
                        live_snatch_holder["task"] = task
                        live_snatch_holder["ws"] = ws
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
    app.router.add_post("/api/time/sync", time_sync)
    app.router.add_get("/api/auth/status", auth_status)
    app.router.add_post("/api/auth/launch-browser", auth_launch)
    app.router.add_post("/api/auth/refresh", auth_refresh)
    app.router.add_post("/api/auth/import-curl", auth_import_curl)
    app.router.add_post("/api/auth/assist-login", auth_assist_login)
    app.router.add_get("/api/auth/credentials", credentials_status)
    app.router.add_post("/api/auth/credentials", save_credentials)
    app.router.add_post("/api/auth/credentials/delete", clear_credentials)
    app.router.add_post("/api/auth/bring-front", auth_bring_front)
    app.router.add_post("/api/auth/close-browser", auth_close_browser)

    # 全程后台自动保活与掉线检测守护：区分明确认证失效与瞬时网络抖动，实操运行期间自动暂停干扰
    guard_holder: Dict[str, Optional[asyncio.Task]] = {"task": None}

    async def session_guard_loop():
        transient_fails = 0
        while True:
            try:
                guard_on = True
                interval = 40.0
                after_login = "minimize"
                try:
                    if state_path.exists():
                        st_disk = json.loads(state_path.read_text("utf-8"))
                        guard_on = st_disk.get("sessionGuard", True) is not False
                        if st_disk.get("afterLoginBrowser") in ("minimize", "keep", "close"):
                            after_login = st_disk["afterLoginBrowser"]
                        if st_disk.get("cdpPort"):
                            auth_mgr.cdp_port = int(st_disk["cdpPort"])
                except Exception:
                    pass

                await asyncio.sleep(interval)
                if not guard_on or not auth_mgr.ever_connected:
                    continue
                # 实操抢课运行期间暂停后台保活守护，避免与实操并发争抢认证锁或弹窗干扰
                if is_live_snatch_running():
                    continue

                async with auth_mgr.lock:
                    if is_live_snatch_running():
                        continue
                    prev_source = auth_mgr.auth.source if auth_mgr.auth else "none"
                    if auth_mgr.auth:
                        v_status, v_reason = await asyncio.to_thread(auth_mgr.verify_alive_status)
                        if v_status == "ok":
                            transient_fails = 0
                            continue
                        if v_status == "transient":
                            transient_fails += 1
                            logger.warning("[GUARD] 保活遇到瞬时网络异常 (%d次): %s", transient_fails, v_reason)
                            if transient_fails < 3:
                                continue
                            # 连续 3 次网络异常仍不清空内存登录态、不乱弹浏览器，仅继续观测
                            continue
                        # 明确认证失效 (302 / 401 / 403 / CAS HTML)
                        transient_fails = 0

                    logger.warning("[GUARD] 检测到明确认证失效，尝试自动续签...")
                    cdp_open = await asyncio.to_thread(jnu_auth.is_cdp_available, auth_mgr.cdp_port)

                    # 使用 cURL 或用户显式关闭了调试浏览器时：不乱弹调试浏览器，仅尝试刷新 cURL 并推送掉线提醒
                    if prev_source == "curl" or (not cdp_open and after_login == "close"):
                        st_curl = await asyncio.to_thread(auth_mgr.refresh, "curl", auth_mgr.cdp_port, False)
                        if st_curl.get("connected"):
                            await broadcast({"type": "auth_recovered", "message": f"后台保活：已从 curl_input.txt 恢复认证 ({st_curl['token_preview']})", "auth": st_curl})
                            continue
                        if not auth_mgr.drop_notified:
                            auth_mgr.drop_notified = True
                            st_now = await asyncio.to_thread(auth_mgr.status_dict, True)
                            await broadcast({
                                "type": "auth_dropped",
                                "message": "⚠ 检测到教务登录态已失效！请重新粘贴最新 cURL 或手动唤起调试浏览器重新登录",
                                "auth": st_now,
                            })
                        continue

                    # CDP 模式下尝试 2 级静默自救（1. 直接重抓 CDP  2. Page.reload 无感 CAS 续签）
                    if cdp_open:
                        st1 = await asyncio.to_thread(auth_mgr.refresh, "cdp", auth_mgr.cdp_port, False)
                        if st1.get("connected"):
                            await broadcast({"type": "auth_recovered", "message": f"后台保活：已自动从浏览器续签 Token ({st1['token_preview']})", "auth": st1})
                            continue

                        st2 = await asyncio.to_thread(auth_mgr.refresh, "cdp", auth_mgr.cdp_port, True)
                        if st2.get("connected"):
                            await broadcast({"type": "auth_recovered", "message": f"后台保活：已无感刷新续签成功 ({st2['token_preview']})", "auth": st2})
                            continue

                    # 无法静默恢复（需要人工划滑块/扫码）：仅在 CDP 模式下置顶/唤起调试浏览器 + 开启接力 + 强提醒
                    if not auth_mgr.drop_notified:
                        auth_mgr.drop_notified = True
                        logger.warning("[GUARD] 无法静默恢复，自动弹出置顶调试浏览器等待人工过滑块")
                        await asyncio.to_thread(jnu_auth.launch_debug_browser, auth_mgr.cdp_port)
                        await asyncio.to_thread(jnu_auth.bring_debug_browser_to_front, auth_mgr.cdp_port)
                        start_fast_assist_bg(auth_mgr.cdp_port, "专业课选课轮次")
                        st_now = await asyncio.to_thread(auth_mgr.status_dict, True)
                        await broadcast({
                            "type": "auth_dropped",
                            "message": "⚠ 检测到教务登录已掉线且无法无感续签！已自动将调试浏览器弹到最前面，请划一下滑块（划完将自动恢复）",
                            "auth": st_now,
                        })
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("[GUARD] loop error: %s", exc)
                await asyncio.sleep(5)

    async def start_guard(_app):
        guard_holder["task"] = asyncio.create_task(session_guard_loop())

    async def stop_guard(_app):
        to_cancel: list[asyncio.Task] = []
        for holder in (guard_holder, assist_task_holder, launch_task_holder, clock_task_holder, live_snatch_holder):
            t = holder.get("task")
            if t and not t.done():
                to_cancel.append(t)
        for t in list(bg_tasks):
            if not t.done():
                to_cancel.append(t)
        for t in to_cancel:
            t.cancel()
        if to_cancel:
            await asyncio.gather(*to_cancel, return_exceptions=True)

    app.on_startup.append(start_guard)
    app.on_cleanup.append(stop_guard)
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
