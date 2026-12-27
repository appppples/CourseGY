"""暨大选课工作台本地桌面后端服务（支持真实 CDP 自动抓 Token、cURL 导入、云端扫课、网络全面自检、余量雷达与实操抢课）。"""
from __future__ import annotations

import argparse
import ast
import asyncio
import contextlib
import json
import logging
import os
import random
import socket
from collections import deque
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
        self.ever_connected: bool = False
        self.drop_notified: bool = False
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

    def _try_sync_clock(self) -> None:
        if not self.auth:
            return
        try:
            off, rtt = jnu_auth.sync_server_time_offset(self.auth, samples=2)
            self.server_offset_sec = off
            self.rtt_ms = rtt
            self.clock_synced = True
        except Exception:
            self.clock_synced = False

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
        async with auth_mgr.lock:
            st = await asyncio.to_thread(auth_mgr.refresh, "auto")
        if not st["connected"]:
            await ws.send_json({"type": "error", "message": f"实操启动失败：尚未通过认证（{st['error']}）"})
            return

    def cur_auth() -> jnu_auth.AuthContext:
        a = auth_mgr.auth
        assert a is not None
        return a

    def _opt_int(key: str, default: int, lo: int, hi: int) -> int:
        raw = opts.get(key, default)
        try:
            v = int(default if raw in (None, "") else raw)
        except (TypeError, ValueError):
            v = default
        return max(lo, min(hi, v))

    def _opt_float(key: str, default: float, lo: float, hi: float) -> float:
        raw = opts.get(key, default)
        try:
            v = float(default if raw in (None, "") else raw)
            if v != v or v in (float("inf"), float("-inf")):
                v = default
        except (TypeError, ValueError):
            v = default
        return max(lo, min(hi, v))

    mode = str(opts.get("mode") or "live_now")  # live_arm | live_now | live_general | live_single
    snatch_strategy = "leak" if opts.get("leak_mode") else "sprint"
    pre_fire_sec = _opt_float("pre_fire_sec", 0.40, 0.0, 5.0)
    pre_probe_interval = _opt_float("pre_probe_ms", 120.0, 50.0, 5000.0) / 1000.0
    poll_interval = _opt_float("poll_ms", 60.0, 30.0, 2000.0) / 1000.0
    poll_timeout_sec = _opt_float("poll_timeout_sec", 8.0, 1.0, 30.0)
    req_timeout = _opt_float("timeout_sec", 2.5, 0.5, 15.0)
    retry_base_sec = _opt_float("retry_ms", 150.0, 20.0, 2000.0) / 1000.0
    keep_alive_sec = _opt_float("keep_alive_sec", 45.0, 15.0, 180.0)
    window_size = _opt_int("window_size", 3, 0, 100)
    hedge_count = _opt_int("hedge_count", 1, 1, 4)
    max_inflight = _opt_int("max_inflight", 8, 1, 32)
    stagger_sec = _opt_float("stagger_ms", 50.0, 0.0, 500.0) / 1000.0
    strict_verify = bool(opts.get("strict_verify", False))
    default_max_rounds = 4 if mode == "live_single" else 60
    max_rounds = _opt_int("max_rounds", default_max_rounds, 0, 999999)  # 0 = 不限有效轮数
    reconcile_wait_sec = _opt_float("reconcile_wait_ms", 600.0, 0.0, 10000.0) / 1000.0
    reconcile_recheck_sec = _opt_float("reconcile_recheck_ms", 800.0, 0.0, 10000.0) / 1000.0
    target_begin = str(opts.get("begin_time") or "")
    test_class_ids = opts.get("test_class_ids") if isinstance(opts.get("test_class_ids"), dict) else {}
    max_not_open_probes = _opt_int("max_not_open_probes", 120, 5, 10000)
    max_not_open_sec = _opt_float("max_not_open_sec", 30.0, 2.0, 600.0)

    async def send_log(text: str):
        logger.info("[LIVE] %s", text)
        with contextlib.suppress(ConnectionError):
            await ws.send_json({"type": "log", "text": text})

    hot_refresh_lock = asyncio.Lock()
    last_hot_refresh_ts = 0.0
    last_hot_refresh_ok = False

    async def try_hot_refresh() -> bool:
        nonlocal last_hot_refresh_ts, last_hot_refresh_ok
        async with hot_refresh_lock:
            now_m = time.monotonic()
            if last_hot_refresh_ts > 0.0 and (now_m - last_hot_refresh_ts) < 2.0:
                return last_hot_refresh_ok
            last_hot_refresh_ts = now_m
            await send_log("检测到 302/登录态失效，尝试从 CDP 自动热刷新 Token...")
            async with auth_mgr.lock:
                st = await asyncio.to_thread(auth_mgr.refresh, "cdp", None, True)
            if st.get("connected") and auth_mgr.auth:
                last_hot_refresh_ok = True
                await send_log(f"Token 热刷新成功 ({st.get('token_preview', '')})")
                return True
            last_hot_refresh_ok = False
            await send_log("自动热刷新失败，请检查调试浏览器登录态！")
            return False

    def batch_code_of(cid: str) -> str:
        return str((courses.get(cid) or {}).get("batch_code") or "")

    def batch_type_of(cid: str) -> str:
        return str((courses.get(cid) or {}).get("batch_type") or "02")

    def build_form(cid: str) -> tuple[Dict[str, str], str]:
        a = cur_auth()
        c = courses[cid]
        b_type = str(c.get("batch_type") or "02")
        tct = str(c.get("teaching_class_type") or ("XGXK" if b_type == "01" else "FANKC"))
        if tct == "FLQXKC":
            tct = "QXKC"
        payload_data: Dict[str, Any] = {
            "operationType": "1",
            "studentCode": a.student_code,
            "electiveBatchCode": str(c.get("batch_code") or ""),
            "teachingClassId": str(cid),
            "isMajor": "1",
            "campus": str(c.get("campus") or a.campus or "2"),
            "teachingClassType": tct,
        }
        if b_type == "01":
            payload_data["chooseVolunteer"] = str(wishes.get(cid) or "1")
        test_cid = str(test_class_ids.get(cid) or c.get("test_class_id") or c.get("testTeachingClassID") or "").strip()
        if test_cid:
            payload_data["testTeachingClassID"] = test_cid
        return {"addParam": json.dumps({"data": payload_data}, separators=(",", ":"))}, b_type

    async def poll_status(session: aiohttp.ClientSession, batch_type: str) -> tuple[str, str]:
        deadline = time.monotonic() + poll_timeout_sec
        await asyncio.sleep(0.05)
        while time.monotonic() < deadline:
            a = cur_auth()
            try:
                async with session.post(
                    STATUS_URL,
                    data={"studentCode": a.student_code},
                    headers=a.build_headers(batch_type),
                    timeout=aiohttp.ClientTimeout(total=req_timeout),
                    allow_redirects=False,
                ) as resp:
                    txt = await resp.text()
                    low = txt.lower()
                    if resp.status in (301, 302, 401, 403):
                        return "auth_fail", f"studentstatus HTTP {resp.status} 登录重定向"
                    if resp.status >= 500:
                        logger.warning("studentstatus HTTP %s, retrying...", resp.status)
                        await asyncio.sleep(poll_interval)
                        continue
                    if "<html" in low or "<!doctype html" in low:
                        if "统一身份认证" in txt or "cas" in low or "login" in low:
                            return "auth_fail", f"studentstatus HTTP {resp.status} 返回登录页"
                        logger.warning("studentstatus HTTP %s transient HTML, retrying...", resp.status)
                        await asyncio.sleep(poll_interval)
                        continue
                    j = json.loads(txt)
                    code = str(j.get("code", ""))
                    msg = str(j.get("msg") or "")
                    if code in ("1", "-1", "302"):
                        return ("auth_fail" if code == "302" else code), msg
            except Exception as e:
                logger.warning("studentstatus poll err: %s", e)
            await asyncio.sleep(poll_interval)
        return "timeout", "队列确认超时"

    async def keep_alive_once(
        session: aiohttp.ClientSession,
        timeout: float = 5.0,
        allow_refresh: bool = True,
    ) -> bool:
        a = cur_auth()
        url = f"{jnu_auth.BASE_URL}/student/{a.student_code}.do?timestamp={int(time.time() * 1000)}"
        try:
            async with session.get(
                url,
                headers=a.build_headers(),
                timeout=aiohttp.ClientTimeout(total=timeout),
                allow_redirects=False,
            ) as r:
                txt = await r.text()
                low = txt.lower()
                if r.status in (301, 302, 401, 403):
                    return (await try_hot_refresh()) if allow_refresh else False
                if r.status >= 500:
                    return False
                if "<html" in low or "<!doctype html" in low:
                    if "统一身份认证" in txt or "cas" in low or "login" in low:
                        return (await try_hot_refresh()) if allow_refresh else False
                    return False
                try:
                    j = json.loads(txt)
                except Exception:
                    return False
                code = str(j.get("code", ""))
                if r.status == 200 and code == "1":
                    return True
                if code in ("302", "401", "403"):
                    return (await try_hot_refresh()) if allow_refresh else False
                return False
        except Exception:
            return False

    def jitter_delay() -> float:
        return retry_base_sec * random.uniform(0.67, 1.33)

    started_all = time.monotonic()
    connector = aiohttp.TCPConnector(limit=max(16, max_inflight * 2), keepalive_timeout=60, ssl=True)
    inflight_sem = asyncio.Semaphore(max_inflight)
    consec_5xx = 0
    overload_count = 0
    rate_limit_count = 0

    async with aiohttp.ClientSession(connector=connector) as session:
        # 1. 实操倒计时待命阶段（精准对齐教务服务器时间 + 定时保活 + 提前5秒限超时预热）
        if mode == "live_arm" and target_begin:
            try:
                target_ts = datetime.strptime(target_begin, "%Y-%m-%d %H:%M:%S").replace(tzinfo=jnu_auth.CN_TZ).timestamp()
            except ValueError:
                target_ts = time.time()
            fire_ts = target_ts - pre_fire_sec
            last_ka = time.monotonic()
            warmed = False
            sync_desc = f"服务器偏差 {auth_mgr.server_offset_sec:+.3f}s" if auth_mgr.clock_synced else "未对时(按本机时钟)"
            await send_log(f"已进入实操待命：目标 {target_begin}（{sync_desc}，提前 {pre_fire_sec}s 探路，保活每 {int(keep_alive_sec)}s）")
            while True:
                rem = fire_ts - (time.time() + (auth_mgr.server_offset_sec if auth_mgr.clock_synced else 0.0))
                if rem <= 0:
                    await send_log("到点！发起实操突刺！")
                    break
                if rem > 8 and (time.monotonic() - last_ka >= keep_alive_sec):
                    ok = await keep_alive_once(session)
                    last_ka = time.monotonic()
                    await send_log(f"保活心跳：{'会话正常 ✓' if ok else '保活异常！'}（距开抢 {int(rem)}s）")
                if not warmed and rem <= 5.0:
                    warmed = True
                    if rem > 1.2:
                        warm_to = min(1.8, max(0.4, rem - 0.8))
                        await send_log("倒计时 5 秒：预热 HTTPS 长连接...")
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(
                                keep_alive_once(session, timeout=warm_to, allow_refresh=False),
                                timeout=warm_to + 0.2,
                            )
                await asyncio.sleep(0.25 if rem > 5 else 0.02)

        win_desc = "全量" if window_size == 0 else str(window_size)
        wave_desc = "逐门严格校验 studentstatus.do" if strict_verify else "两波流(P1入队直推 + Wave 2 courseResult.do 总对账)"
        rounds_desc = "不限" if max_rounds == 0 else str(max_rounds)
        await send_log(
            f"引擎启动：窗口={win_desc} × 对冲={hedge_count} (总在途上限 {max_inflight}) · "
            f"超时 {req_timeout:.1f}s · 抖动重试 {int(retry_base_sec * 1000)}ms · 有效轮数={rounds_desc} · {wave_desc}"
        )

        # 2. 状态表（按组跟踪，按批次独立开闸保护，5xx/超时不消耗有效轮数）
        active_indices = [0] * len(groups)
        group_state = ["pending"] * len(groups)  # pending | queued_tentative | done_ok | done_fail | deferred
        tentative_cids: List[str] = [""] * len(groups)
        attempts_count = [0] * len(groups)
        biz_rounds = [0] * len(groups)
        gate_opened_by_batch: Dict[str, bool] = {}
        for g in groups:
            for cid in g:
                bc = batch_code_of(cid)
                gate_opened_by_batch.setdefault(bc, mode != "live_arm")
        not_open_counts: Dict[str, int] = {}
        not_open_since: Dict[str, float] = {}
        closed_batches: set[str] = set()
        auth_dead = False
        last_verified_ids: List[str] = []
        verified_emitted = False

        async def emit_step(gi: int, cid: str, rank: int, phase: str, detail: str = "", ms: Optional[int] = None):
            payload: Dict[str, Any] = {
                "type": "step",
                "group": groups[gi][0],
                "cid": cid,
                "rank": rank,
                "phase": phase,
                "detail": detail,
                "attempts": attempts_count[gi],
                "live": True,
                "overload_count": overload_count,
                "rate_limit_count": rate_limit_count,
            }
            if ms is not None:
                payload["ms"] = ms
            with contextlib.suppress(ConnectionError):
                await ws.send_json(payload)

        async def defer_batch_groups(bc: str, detail: str, ms: int):
            closed_batches.add(bc)
            for idx_g, grp in enumerate(groups):
                if group_state[idx_g] != "pending":
                    continue
                cur_idx = active_indices[idx_g]
                if cur_idx < len(grp) and batch_code_of(grp[cur_idx]) == bc:
                    group_state[idx_g] = "deferred"
                    await emit_step(idx_g, grp[cur_idx], cur_idx + 1, "批次未开放", detail, ms)

        async def post_volunteer_once(cid: str, force_close: bool = False) -> tuple[str, str, str, int, int]:
            """发送单次 volunteer.do，执行源站 5xx 三条铁律（先于 HTML 登录检测拦截 >=500）。"""
            t0 = time.monotonic()
            form_data, b_type = build_form(cid)
            a = cur_auth()
            headers = a.build_headers(b_type)
            if force_close:
                headers["Connection"] = "close"
            async with inflight_sem:
                try:
                    async with session.post(
                        VOLUNTEER_URL,
                        data=form_data,
                        headers=headers,
                        timeout=aiohttp.ClientTimeout(total=req_timeout),
                        allow_redirects=False,
                    ) as resp:
                        raw_text = await resp.text()
                        http_status = resp.status
                except asyncio.TimeoutError:
                    return "overload", "", f"请求超时(>{req_timeout:.1f}s)", 0, round((time.monotonic() - t0) * 1000)
                except Exception as e:
                    return "overload", "", f"网络异常: {e}", 0, round((time.monotonic() - t0) * 1000)

            ms = round((time.monotonic() - t0) * 1000)
            if http_status in (301, 302, 401, 403):
                return "auth_fail", str(http_status), f"HTTP {http_status} 登录重定向", http_status, ms
            if http_status == 429:
                return "rate_limit", "429", "HTTP 429 云防护限流", 429, ms
            if http_status >= 500:
                return "overload", str(http_status), f"HTTP {http_status} 源站过载", http_status, ms

            low = raw_text.lower()
            if "<html" in low or "<!doctype html" in low:
                if "统一身份认证" in raw_text or "cas" in low or "login" in low:
                    return "auth_fail", str(http_status), f"HTTP {http_status} 登录页重定向", http_status, ms
                return "overload", str(http_status), f"HTTP {http_status} 网关/源站拥挤 HTML", http_status, ms

            try:
                rj = json.loads(raw_text)
                code = str(rj.get("code", ""))
                msg = str(rj.get("msg") or "")
            except Exception:
                return "overload", str(http_status), f"HTTP {http_status} 非 JSON 响应", http_status, ms

            if code == "1":
                return "queued", code, msg or "添加选课成功", http_status, ms
            kind, reason = snatcher.classify_message(code, msg, snatch_strategy)
            return kind, code, reason, http_status, ms

        decisive_kinds = {"queued", "already", "full", "hard_fail", "not_open", "auth_fail", "rate_limit"}

        async def submit_cid(g_idx: int, rank: int, cid: str) -> tuple[str, str, int]:
            nonlocal consec_5xx, overload_count, rate_limit_count
            t0 = time.monotonic()
            attempts_count[g_idx] += 1
            b_type = batch_type_of(cid)
            await emit_step(g_idx, cid, rank, f"实操发包中{f' (×{hedge_count})' if hedge_count > 1 else ''}")

            force_close = consec_5xx >= 3
            if force_close:
                consec_5xx = 0

            if hedge_count <= 1:
                kind, code, detail, http_status, ms = await post_volunteer_once(cid, force_close=force_close)
            else:
                async def _hedged_probe(idx_p: int):
                    if idx_p > 0 and stagger_sec > 0:
                        await asyncio.sleep(idx_p * stagger_sec)
                    return await post_volunteer_once(cid, force_close=(force_close or idx_p > 0 and consec_5xx >= 2))

                tasks = [asyncio.create_task(_hedged_probe(i)) for i in range(hedge_count)]
                pending_t = set(tasks)
                winner = None
                fallback = None
                try:
                    while pending_t:
                        done_t, pending_t = await asyncio.wait(pending_t, return_when=asyncio.FIRST_COMPLETED)
                        for dt in done_t:
                            res = dt.result()
                            if res[0] in decisive_kinds:
                                winner = res
                                break
                            # 优先保留真正到达业务层的 busy/retry 结果，其次 overload
                            if fallback is None or (fallback[0] == "overload" and res[0] != "overload"):
                                fallback = res
                        if winner is not None:
                            break
                finally:
                    for pt in pending_t:
                        pt.cancel()
                    if pending_t:
                        await asyncio.gather(*pending_t, return_exceptions=True)
                kind, code, detail, http_status, ms = winner if winner is not None else fallback  # type: ignore[misc]

            cname = courses[cid].get("course_name", cid)
            if kind == "overload":
                consec_5xx += 1
                overload_count += 1
                if attempts_count[g_idx] <= 2 or overload_count % 5 == 0:
                    await send_log(f"[{cname}] 源站拥挤({detail}) · 累计5xx/超时 {overload_count} 次，不扣有效轮数")
                return "overload", detail, ms
            if kind == "rate_limit":
                consec_5xx += 1
                rate_limit_count += 1
                await send_log(f"⚠ [{cname}] 触发 HTTP 429 云防护限流！自动暂停 1s 避让（累计 429: {rate_limit_count}）")
                return "rate_limit", detail, ms

            consec_5xx = 0
            await send_log(f"[{cname}] volunteer.do HTTP {http_status} code={code} {detail[:60]}")

            if kind == "queued":
                if not strict_verify:
                    return "queued_tentative", detail or "添加选课成功(已入队)", ms
                await emit_step(g_idx, cid, rank, "队列确认中...")
                p_code, p_msg = await poll_status(session, b_type)
                total_ms = round((time.monotonic() - t0) * 1000)
                await send_log(f"[{cname}] studentstatus.do code={p_code} {p_msg[:60]} ({total_ms}ms)")
                if p_code == "1":
                    return "success", p_msg or "队列确认成功", total_ms
                if p_code == "auth_fail":
                    return "auth_fail", p_msg, total_ms
                if p_code == "-1":
                    p_kind, p_reason = snatcher.classify_message(p_code, p_msg, snatch_strategy)
                    if p_kind == "already":
                        return "success", p_reason, total_ms
                    if p_kind in ("full", "hard_fail", "auth_fail"):
                        return p_kind, p_reason, total_ms
                    return "retry", p_reason, total_ms
                return "retry", p_msg, total_ms

            if kind == "already":
                return "success", detail, ms
            if kind in ("auth_fail", "not_open", "full", "hard_fail"):
                return kind, detail, ms
            if kind == "busy":
                if strict_verify:
                    await poll_status(session, b_type)
                return "busy", detail, ms
            return "retry", detail, ms

        def fail_phase(outcome: str, has_next: bool) -> str:
            if outcome == "full":
                return "满员切备选" if has_next else "实操未中"
            return "失败切备选" if has_next else "实操失败"

        async def fetch_selected_with_retry(target_batches: List[tuple[str, str]], retries: int = 4) -> tuple[bool, set[str]]:
            """拉取官方 courseResult.do，遇 5xx/超时自动短重试，绝不因查表抖动误判未选。"""
            seen_ids: set[str] = set()
            all_ok = True
            for bc, bt in target_batches:
                ok_one = False
                last_err = ""
                for attempt in range(retries):
                    try:
                        items = await asyncio.to_thread(jnu_auth.fetch_selected_courses, cur_auth(), bc, bt)
                        for it in items:
                            sid = str(it.get("teachingClassID") or it.get("teachingClassId") or "")
                            if sid:
                                seen_ids.add(sid)
                        ok_one = True
                        break
                    except Exception as exc:
                        last_err = str(exc)
                        if "302" in last_err or "401" in last_err or "403" in last_err or "登录" in last_err:
                            if not await try_hot_refresh():
                                break
                        if attempt + 1 < retries:
                            await asyncio.sleep(0.35)
                if not ok_one:
                    all_ok = False
                    await send_log(f"courseResult.do 核验批次 {bc[:8] or '默认'} 失败: {last_err}")
            return all_ok, seen_ids

        async def run_gate_probe_if_needed() -> None:
            """live_arm 模式下先用最高优先级单课探路，确认该批次真正开闸后再放行滚动窗口。"""
            nonlocal auth_dead
            while not auth_dead:
                pending = [i for i, st_g in enumerate(group_state) if st_g == "pending"]
                if not pending:
                    return
                gi = pending[0]
                idx = active_indices[gi]
                if idx >= len(groups[gi]):
                    group_state[gi] = "done_fail"
                    continue
                cid = groups[gi][idx]
                bc = batch_code_of(cid)
                if gate_opened_by_batch.get(bc, False):
                    return
                outcome, detail, ms = await submit_cid(gi, idx + 1, cid)
                if outcome == "not_open":
                    not_open_counts[bc] = not_open_counts.get(bc, 0) + 1
                    not_open_since.setdefault(bc, time.monotonic())
                    await emit_step(gi, cid, idx + 1, "探路：尚未开闸", detail, ms)
                    if (
                        not_open_counts[bc] >= max_not_open_probes
                        or (time.monotonic() - not_open_since[bc]) >= max_not_open_sec
                    ):
                        await send_log(f"批次 {bc[:8] or '默认'} 持续未开放（已探路 {not_open_counts[bc]} 次），已自动延后退出探路")
                        await defer_batch_groups(bc, f"批次未开放(探路超限): {detail}", ms)
                        continue
                    await asyncio.sleep(pre_probe_interval)
                    continue
                if outcome == "auth_fail":
                    if not await try_hot_refresh():
                        auth_dead = True
                        return
                    continue
                if outcome == "rate_limit":
                    await emit_step(gi, cid, idx + 1, "探路 429 限流暂停 1s", detail, ms)
                    await asyncio.sleep(1.0)
                    continue
                if outcome in ("overload", "retry", "busy"):
                    # 探路遇到超时/5xx 绝不提前破闸，保持探路并回传状态
                    await emit_step(gi, cid, idx + 1, f"探路重试 ({detail[:14]})", detail, ms)
                    await asyncio.sleep(jitter_delay() if outcome == "overload" else pre_probe_interval)
                    continue

                # 明确收到业务结果（queued_tentative / success / full / hard_fail）→ 标记该批次开闸！
                gate_opened_by_batch[bc] = True
                if outcome == "success":
                    group_state[gi] = "done_ok"
                    await emit_step(gi, cid, idx + 1, "实操成功 ✓", detail, ms)
                elif outcome == "queued_tentative":
                    group_state[gi] = "queued_tentative"
                    tentative_cids[gi] = cid
                    await emit_step(gi, cid, idx + 1, "已入队(待总对账)", detail, ms)
                elif outcome in ("full", "hard_fail"):
                    active_indices[gi] += 1
                    has_next = active_indices[gi] < len(groups[gi])
                    if not has_next:
                        group_state[gi] = "done_fail"
                    await emit_step(gi, cid, idx + 1, fail_phase(outcome, has_next), detail, ms)
                return

        async def run_rolling_window() -> None:
            """自定义滚动窗口并发引擎：任意槽位完成/入队立即从优先队列顶进下一门课。"""
            nonlocal auth_dead
            pending_list = [i for i, st_g in enumerate(group_state) if st_g == "pending"]
            if not pending_list or auth_dead:
                return
            ready_q: deque[int] = deque(pending_list)
            eff_win = len(pending_list) if window_size == 0 else min(window_size, len(pending_list))
            if mode == "live_single":
                eff_win = 1

            async def worker(w_idx: int):
                nonlocal auth_dead
                if w_idx > 0 and stagger_sec > 0:
                    await asyncio.sleep(w_idx * stagger_sec)
                while ready_q and not auth_dead:
                    gi = ready_q.popleft()
                    while group_state[gi] == "pending" and not auth_dead:
                        idx = active_indices[gi]
                        if idx >= len(groups[gi]):
                            group_state[gi] = "done_fail"
                            break
                        cid = groups[gi][idx]
                        bc = batch_code_of(cid)
                        if bc in closed_batches:
                            group_state[gi] = "deferred"
                            await emit_step(gi, cid, idx + 1, "批次未开放", "该批次未开放已延后", 0)
                            break

                        outcome, detail, ms = await submit_cid(gi, idx + 1, cid)

                        if outcome == "success":
                            gate_opened_by_batch[bc] = True
                            group_state[gi] = "done_ok"
                            await emit_step(gi, cid, idx + 1, "实操成功 ✓", detail, ms)
                            break
                        if outcome == "queued_tentative":
                            gate_opened_by_batch[bc] = True
                            group_state[gi] = "queued_tentative"
                            tentative_cids[gi] = cid
                            await emit_step(gi, cid, idx + 1, "已入队(待总对账)", detail, ms)
                            break
                        if outcome in ("full", "hard_fail"):
                            gate_opened_by_batch[bc] = True
                            active_indices[gi] += 1
                            biz_rounds[gi] = 0
                            has_next = active_indices[gi] < len(groups[gi])
                            if not has_next:
                                group_state[gi] = "done_fail"
                            await emit_step(gi, cid, idx + 1, fail_phase(outcome, has_next), detail, ms)
                            continue
                        if outcome == "auth_fail":
                            if await try_hot_refresh():
                                continue
                            auth_dead = True
                            break
                        if outcome == "rate_limit":
                            # 429 限流不扣有效轮数，暂停 1s
                            await emit_step(gi, cid, idx + 1, "429 限流暂停 1s", detail, ms)
                            await asyncio.sleep(1.0)
                            continue
                        if outcome == "overload":
                            # 铁律 2：5xx / 超时不消耗 max_rounds，抖动短间隔直接重打
                            await emit_step(gi, cid, idx + 1, f"源站拥挤重打 ({detail[:14]})", detail, ms)
                            await asyncio.sleep(jitter_delay())
                            continue
                        if outcome == "not_open":
                            gate_opened_by_batch[bc] = False
                            not_open_counts[bc] = not_open_counts.get(bc, 0) + 1
                            not_open_since.setdefault(bc, time.monotonic())
                            await emit_step(gi, cid, idx + 1, "尚未开闸", detail, ms)
                            other_open = any(v for k, v in gate_opened_by_batch.items() if k != bc)
                            limit = min(6, max_not_open_probes) if other_open else max_not_open_probes
                            if not_open_counts[bc] >= limit or (time.monotonic() - not_open_since[bc]) >= max_not_open_sec:
                                await send_log(f"批次 {bc[:8] or '默认'} 尚未开放，已标记延后以避免阻塞其余批次")
                                await defer_batch_groups(bc, f"批次未开放(已延后): {detail}", ms)
                                break
                            await asyncio.sleep(pre_probe_interval)
                            continue

                        # busy / retry（有效业务重试，计入 max_rounds）
                        biz_rounds[gi] += 1
                        await emit_step(gi, cid, idx + 1, f"重试中 ({detail[:16]})", detail, ms)
                        if max_rounds > 0 and biz_rounds[gi] >= max_rounds:
                            group_state[gi] = "done_fail"
                            await emit_step(gi, cid, idx + 1, "达到轮数上限", f"已达最大有效轮数({max_rounds}): {detail}", ms)
                            break
                        await asyncio.sleep(jitter_delay())
                        # 捡漏模式轮询多门课时轮转队尾，避免单门独占槽位
                        if snatch_strategy == "leak" and ready_q:
                            ready_q.append(gi)
                            break

            await asyncio.gather(*(worker(i) for i in range(eff_win)))

        # 3. 执行波次循环（Wave 1 极速推进 → Wave 2 统一 courseResult.do 总对账，漏单自动切 P2 再跑一轮）
        for wave_cycle in range(1, 4):
            if auth_dead:
                break
            if mode == "live_arm" and wave_cycle == 1:
                await run_gate_probe_if_needed()
                if auth_dead:
                    break

            await run_rolling_window()
            if auth_dead:
                break

            tentative_groups = [i for i, st_g in enumerate(group_state) if st_g == "queued_tentative"]
            if strict_verify or not tentative_groups:
                break

            # Wave 2：统一查 courseResult.do 总对账（含 5xx 重试 + 慢消化复查防误切 P2）
            with contextlib.suppress(ConnectionError):
                await ws.send_json({"type": "wave", "wave": 2, "cycle": wave_cycle, "tentative": len(tentative_groups)})
            await send_log(
                f"Wave 1 完成（{len(tentative_groups)} 门已入队），等待 {reconcile_wait_sec:.1f}s 后调 courseResult.do 总对账..."
            )
            if reconcile_wait_sec > 0:
                await asyncio.sleep(reconcile_wait_sec)

            batch_pairs_set: set[tuple[str, str]] = set()
            for gi in tentative_groups:
                tcid = tentative_cids[gi]
                bc = batch_code_of(tcid)
                bt = batch_type_of(tcid)
                if bc:
                    batch_pairs_set.add((bc, bt))
            if not batch_pairs_set and auth_mgr.student_data:
                for b in jnu_auth.get_selectable_batches(auth_mgr.student_data):
                    batch_pairs_set.add((b["code"], str(b.get("typeCode") or "02")))
            target_batches = sorted(batch_pairs_set)

            ok1, sel_ids = await fetch_selected_with_retry(target_batches)
            if sel_ids or ok1:
                last_verified_ids = sorted(sel_ids)
                verified_emitted = True
                with contextlib.suppress(ConnectionError):
                    await ws.send_json({"type": "verified", "class_ids": last_verified_ids})

            for gi in tentative_groups:
                tcid = tentative_cids[gi]
                if tcid in sel_ids:
                    group_state[gi] = "done_ok"
                    idx = active_indices[gi]
                    await emit_step(gi, tcid, idx + 1, "实操成功 ✓", "Wave 2 官方课表总对账确认落袋")

            still_missing = [gi for gi in tentative_groups if group_state[gi] == "queued_tentative"]
            if still_missing and ok1:
                await send_log(
                    f"初次对账有 {len(still_missing)} 门暂未出现在课表，{reconcile_recheck_sec:.1f}s 后复查一次 courseResult.do（防队列消化延迟）..."
                )
                if reconcile_recheck_sec > 0:
                    await asyncio.sleep(reconcile_recheck_sec)
                ok2, sel_ids2 = await fetch_selected_with_retry(target_batches)
                sel_ids |= sel_ids2
                if sel_ids2 or ok2:
                    last_verified_ids = sorted(sel_ids)
                    verified_emitted = True
                    with contextlib.suppress(ConnectionError):
                        await ws.send_json({"type": "verified", "class_ids": last_verified_ids})
                for gi in list(still_missing):
                    tcid = tentative_cids[gi]
                    if tcid in sel_ids:
                        group_state[gi] = "done_ok"
                        idx = active_indices[gi]
                        await emit_step(gi, tcid, idx + 1, "实操成功 ✓", "Wave 2 复查确认已落袋")
                still_missing = [gi for gi in tentative_groups if group_state[gi] == "queued_tentative"]
                if not ok2:
                    ok1 = False

            if not still_missing:
                await send_log("Wave 2 总对账完成：全部入队课程均已确认落袋 ✓")
                break

            if not ok1:
                await send_log("⚠ courseResult.do 连续异常无法完成复核，保留已入队状态，请稍后手动点击「核验已选」")
                break

            promoted = 0
            for gi in still_missing:
                tcid = tentative_cids[gi]
                old_idx = active_indices[gi]
                active_indices[gi] += 1
                biz_rounds[gi] = 0
                if active_indices[gi] < len(groups[gi]):
                    group_state[gi] = "pending"
                    tentative_cids[gi] = ""
                    promoted += 1
                    await emit_step(
                        gi, tcid, old_idx + 1, "复核未落袋，切备选",
                        "Wave 2 课表未见该班，自动激活同组备选补抢",
                    )
                else:
                    group_state[gi] = "done_fail"
                    await emit_step(
                        gi, tcid, old_idx + 1, "复核未落袋",
                        "入队后复核未落袋(可能满员或冲突)，无更多备选",
                    )
            if promoted == 0:
                break
            await send_log(f"Wave 2 发现 {promoted} 门未落袋，已自动激活备选发起补抢！")

        # 4. 战后自动拉取官方最终已选课表核验（若尚未拉取或严格模式）
        if not auth_dead and auth_mgr.student_data and auth_mgr.auth and (not verified_emitted or strict_verify):
            batches = jnu_auth.get_selectable_batches(auth_mgr.student_data)
            b_pairs = [(b["code"], str(b.get("typeCode") or "02")) for b in batches]
            ok_v, ver_set = await fetch_selected_with_retry(b_pairs, retries=2)
            if ok_v or ver_set:
                with contextlib.suppress(ConnectionError):
                    await ws.send_json({"type": "verified", "class_ids": sorted(ver_set)})

    with contextlib.suppress(ConnectionError):
        if auth_dead:
            await ws.send_json({
                "type": "error",
                "live": True,
                "message": "登录态已失效且 CDP 自动热刷新失败，实操抢课已终止，请重新登录后再试",
            })
        else:
            await ws.send_json({
                "type": "done",
                "live": True,
                "overload_count": overload_count,
                "rate_limit_count": rate_limit_count,
                "ms": round((time.monotonic() - started_all) * 1000),
            })


def create_app(state_path: Path = STATE, catalog_path: Path = CATALOG, curl_path: Path = CURL_FILE) -> web.Application:
    app = web.Application(middlewares=[local_only], client_max_size=2**20)
    auth_mgr = AuthManager(curl_path=curl_path)
    active_sockets: set[web.WebSocketResponse] = set()
    assist_task_holder: Dict[str, Optional[asyncio.Task]] = {"task": None}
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

    def start_fast_assist_bg(port: int, preferred: str = "专业课选课轮次"):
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
                    timeout_sec=180.0,
                    on_event=on_evt,
                )
                if res.get("ok"):
                    # 首次进入选课页时 studentInfo 可能延迟写入，短间隔重试 3 次避免竞态失败
                    st: Dict[str, Any] = {}
                    for delay in (0.0, 0.45, 0.85):
                        if delay > 0:
                            await asyncio.sleep(delay)
                        async with auth_mgr.lock:
                            st = await asyncio.to_thread(auth_mgr.refresh, "cdp", port, False)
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
        auth_mgr.cdp_port = port
        ok = await asyncio.to_thread(jnu_auth.launch_debug_browser, port)
        st = await asyncio.to_thread(auth_mgr.status_dict, True)
        if ok and not st.get("connected"):
            start_fast_assist_bg(port, str(body.get("preferred_batch") or "专业课选课轮次"))
        return web.json_response({
            "ok": ok,
            "message": f"调试浏览器已就绪 (:{port})！请手动划完滑块，划完后 60ms 内自动秒点登录并进专业课轮次" if ok else "未能启动调试浏览器，请检查浏览器路径",
            "auth": st,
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
        start_fast_assist_bg(port, preferred)
        return web.json_response({
            "ok": True,
            "stage": "watching",
            "message": "已将调试浏览器置顶并开启极速接力监听：划完滑块瞬间将自动点登录 → 选专业课轮次 → 确认 → 抓 Token！",
            "auth": await asyncio.to_thread(auth_mgr.status_dict, True),
        })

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
                            if "<html" in low or "<!doctype html" in low:
                                if "统一身份认证" in txt or "cas" in low or "login" in low:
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

        async def stop():
            nonlocal task
            if task:
                is_global_live = live_snatch_holder.get("task") is task
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, ConnectionError):
                    await task
                if is_global_live:
                    live_snatch_holder["task"] = None
                    live_snatch_holder["ws"] = None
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
                        raise ValueError("当前连接已有任务运行中，请先停止")

                    courses = load_merged_courses(catalog_path, state_path)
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
                        if is_live_snatch_running():
                            raise ValueError("已有实操抢课任务正在运行（全局单实例互斥保护），请先停止后再启动")
                        wishes = payload.get("wishes") if isinstance(payload.get("wishes"), dict) else {}
                        opts = payload.get("options") if isinstance(payload.get("options"), dict) else {}

                        async def _live_wrapper():
                            try:
                                await run_live_snatch(ws, auth_mgr, groups, courses, wishes, opts)
                            except asyncio.CancelledError:
                                raise
                            except Exception as exc:
                                logger.exception("[LIVE] unhandled exception in run_live_snatch")
                                with contextlib.suppress(ConnectionError, RuntimeError):
                                    await ws.send_json({"type": "error", "live": True, "message": f"实操引擎异常终止: {exc}"})
                            finally:
                                if live_snatch_holder.get("ws") is ws:
                                    live_snatch_holder["task"] = None
                                    live_snatch_holder["ws"] = None

                        task = asyncio.create_task(_live_wrapper())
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
                        interval = max(15.0, float(st_disk.get("keepAliveSec") or 40))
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
        for holder in (guard_holder, assist_task_holder, live_snatch_holder):
            t = holder.get("task")
            if t and not t.done():
                t.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await t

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
