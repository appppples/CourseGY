"""
暨大新一代异步抢课引擎 (snatcher.py)

相比旧版的核心升级：
1. 自动获取 Cookie / Token（通过调试浏览器 CDP 9222，含 HttpOnly Cookie），支持 302 过期自动热刷新
2. 真正适配金智教务的「单账号异步选课队列」机制：
   - volunteer.do 返回 code=1 后，立即高频轮询 studentstatus.do 确认最终是成功(code=1)还是失败(code=-1及真实原因)
   - 彻底修复旧版「刚入队就误判成功并取消备选」以及「多线程互相撞锁导致上次提交未处理完」的问题
3. 精准服务器对时（对齐到 ~50ms 级别）+ 倒计时全程保活 + 开抢前连接池预热
4. 自动读取 courses_catalog.json 精准匹配每门课的 batch_code 与 teachingClassType（彻底修复跨类课程传错类型）
5. 开抢前自动跳过已选课程，结束后通过 courseResult.do / volunteerResult.do 做官方课表终验
6. 支持 --dry-run 完整彩排演练（不真正提交选课）

用法：
  python snatcher.py --dry-run            # 开抢前完整彩排（推荐先跑一次！）
  python snatcher.py                      # 正式运行（自动倒计时 + 精准开抢）
  python snatcher.py --mode leak          # 捡漏模式（满员继续刷退课）
  python snatcher.py --now                # 跳过倒计时立刻开抢（用于已经开闸时补抢/捡漏）
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import random
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple

import aiohttp
from rich.console import Console
from rich.table import Table

import courses_config as cfg
from jnu_auth import (
    BASE_URL,
    CN_TZ,
    AuthContext,
    fetch_selected_courses,
    get_selectable_batches,
    get_valid_auth,
    sync_server_time_offset,
    try_extract_from_cdp,
    verify_and_fetch_student,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CATALOG_FILE = os.path.join(BASE_DIR, "courses_catalog.json")
LOG_FILE = os.path.join(BASE_DIR, "snatch.log")

VOLUNTEER_URL = f"{BASE_URL}/elective/volunteer.do"
STATUS_URL = f"{BASE_URL}/elective/studentstatus.do"

console = Console()


def _mask_token(tok: str) -> str:
    if not tok:
        return ""
    if len(tok) <= 12:
        return "***"
    return f"{tok[:6]}...{tok[-4:]}"


def setup_logger() -> logging.Logger:
    logger = logging.getLogger("jnu_snatcher")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    fh = logging.FileHandler(LOG_FILE, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    logger.addHandler(fh)
    return logger


logger = setup_logger()


@dataclass
class CourseTask:
    name: str
    class_id: str
    group: str
    priority: int
    order: int
    batch_code: str
    batch_type: str  # "02"=正选, "01"=预选
    teaching_class_type: str
    campus: str
    choose_volunteer: str = ""
    test_class_id: str = ""
    status: str = "pending"  # pending | running | success | fail | cancelled | skipped
    detail: str = ""
    attempts: int = 0
    elapsed_ms: float = 0.0

    def build_form_data(self, student_code: str) -> Dict[str, str]:
        data: Dict[str, Any] = {
            "operationType": "1",
            "studentCode": student_code,
            "electiveBatchCode": self.batch_code,
            "teachingClassId": self.class_id,
            "isMajor": "1",
            "campus": self.campus,
            "teachingClassType": self.teaching_class_type,
        }
        if self.batch_type == "01":
            data["chooseVolunteer"] = self.choose_volunteer or "1"
        if self.test_class_id:
            data["testTeachingClassID"] = self.test_class_id
        return {"addParam": json.dumps({"data": data}, separators=(",", ":"))}


@dataclass
class TaskGroup:
    name: str
    order: int
    tasks: List[CourseTask] = field(default_factory=list)
    active_idx: int = 0
    done: bool = False
    winner: Optional[CourseTask] = None

    def current_task(self) -> Optional[CourseTask]:
        if self.done:
            return None
        while self.active_idx < len(self.tasks):
            t = self.tasks[self.active_idx]
            if t.status in ("pending", "running"):
                return t
            self.active_idx += 1
        self.done = True
        return None

    def mark_success(self, task: CourseTask, detail: str):
        task.status = "success"
        task.detail = detail
        self.winner = task
        self.done = True
        for other in self.tasks:
            if other is not task and other.status in ("pending", "running"):
                other.status = "cancelled"
                other.detail = f"已被首选 [{task.name}] 替代"

    def mark_fail_and_advance(self, task: CourseTask, detail: str):
        task.status = "fail"
        task.detail = detail
        self.active_idx += 1
        if self.active_idx >= len(self.tasks):
            self.done = True


def load_catalog() -> Dict[str, Any]:
    if not os.path.exists(CATALOG_FILE):
        return {}
    try:
        with open(CATALOG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def resolve_tasks(
    auth: AuthContext,
    student_data: Dict[str, Any],
    catalog: Dict[str, Any],
) -> Tuple[List[TaskGroup], Optional[str]]:
    """
    解析 courses_config.COURSE_LIST，结合 courses_catalog.json 和批次信息补全每门课的参数。
    返回 (groups, auto_start_time)
    """
    selectable_batches = get_selectable_batches(student_data)
    batch_by_code = {b["code"]: b for b in selectable_batches}
    catalog_courses: Dict[str, Dict[str, Any]] = catalog.get("courses") or {}

    # 找默认正选批次（优先 typeCode == "02"）
    default_batch = None
    for b in selectable_batches:
        if str(b.get("typeCode")) == "02":
            default_batch = b
            break
    if not default_batch and selectable_batches:
        default_batch = selectable_batches[0]

    groups_map: Dict[str, TaskGroup] = {}
    groups_ordered: List[TaskGroup] = []
    earliest_begin: Optional[str] = None

    for idx, item in enumerate(cfg.COURSE_LIST):
        cid = str(item["class_id"]).strip()
        name = str(item.get("name") or cid)
        cat = catalog_courses.get(cid) or {}

        # 确定 batch_code（优先级：手动指定 > catalog > curl_hints > 默认正选批次）
        bc = str(item.get("batch_code") or cat.get("batch_code") or "")
        if not bc and auth.batch_hints:
            bc = next(iter(auth.batch_hints.keys()))
        if not bc and default_batch:
            bc = default_batch["code"]

        b_info = batch_by_code.get(bc) or default_batch or {}
        b_type = str(item.get("batch_type") or cat.get("batch_type") or b_info.get("typeCode") or "02")
        b_begin = str(cat.get("batch_begin_time") or b_info.get("beginTime") or "").strip()
        if b_begin:
            try:
                datetime.strptime(b_begin, "%Y-%m-%d %H:%M:%S")
                if earliest_begin is None or b_begin < earliest_begin:
                    earliest_begin = b_begin
            except ValueError:
                pass

        # 确定 teachingClassType（优先级：手动指定 > catalog > curl course_type_hints > curl batch_hints > FANKC）
        tct = (
            item.get("teaching_class_type")
            or cat.get("teaching_class_type")
            or auth.course_type_hints.get(cid)
            or (auth.batch_hints.get(bc, {}).get("teachingClassType") if bc in auth.batch_hints else "")
            or ("XGXK" if b_type == "01" else "FANKC")
        )
        if tct == "FLQXKC":
            tct = "QXKC"

        campus = str(item.get("campus") or cat.get("campus") or auth.campus or "2")
        group_name = str(item.get("group") or f"__single_{idx}_{name}")
        priority = int(item.get("priority", 1))

        task = CourseTask(
            name=name,
            class_id=cid,
            group=group_name,
            priority=priority,
            order=idx,
            batch_code=bc,
            batch_type=b_type,
            teaching_class_type=tct,
            campus=campus,
            choose_volunteer=str(item.get("choose_volunteer") or ("1" if b_type == "01" else "")),
            test_class_id=str(item.get("test_class_id") or ""),
        )

        if group_name not in groups_map:
            tg = TaskGroup(name=group_name if item.get("group") else name, order=idx)
            groups_map[group_name] = tg
            groups_ordered.append(tg)
        groups_map[group_name].tasks.append(task)

    for tg in groups_ordered:
        tg.tasks.sort(key=lambda t: (t.priority, t.order))

    return groups_ordered, earliest_begin


def classify_message(code: str, msg: str, mode: str) -> Tuple[str, str]:
    """
    对服务端错误/提示文本进行精确分类。
    返回 (kind, reason)
      kind: "already" | "auth_fail" | "not_open" | "busy" | "full" | "hard_fail" | "retry"
    """
    m = (msg or "").strip()
    ml = m.lower()

    if code == "302" or any(k in ml for k in ("登录失效", "未登录", "请先登录", "token过期", "token失效", "expired", "重新登录")):
        return "auth_fail", f"认证失效({code}): {m}"

    if code == "2" or any(k in m for k in ("未开始", "不在选课时间", "未到选课时间", "不在选课开放时间", "未开放", "选课未开放")):
        return "not_open", f"尚未开闸({code}): {m}"

    if any(k in m for k in ("上次提交", "未处理完", "正在处理", "请勿重复提交", "处理中")):
        return "busy", f"队列处理中({code}): {m}"

    # 必须先于 already 判定满员与冲突/学分上限，避免“已选人数已满 / 与已选课程冲突 / 已选学分超限”误判为已选成功
    if any(k in m for k in ("已满", "满员", "容量已满", "人数已满", "无余量", "选课人数已满", "超出容量")):
        if mode == "leak":
            return "retry", f"已满-捡漏继续刷({code}): {m}"
        return "full", f"人数已满({code}): {m}"

    if any(k in ml for k in ("冲突", "conflict", "学分", "上限", "超出上限", "不能选", "限制", "先修", "不满足", "不符合", "非本", "无权")):
        return "hard_fail", f"条件不符/冲突({code}): {m}"

    if any(k in m for k in ("存在选课结果", "已在选课结果", "该课程已选", "您已选择该课程", "您已选该课程", "不能重复选课", "不能重复选", "重复选课", "已经选过", "已选该课程", "已选过该课", "已选此课")):
        return "already", f"已选过({code}): {m}"

    if any(k in m for k in ("繁忙", "稍后", "超时", "拥挤", "限流", "异常")):
        return "retry", f"系统繁忙({code}): {m}"

    return "retry", f"其他提示({code}): {m}"


def print_plan_table(groups: List[TaskGroup]):
    table = Table(title="抢课任务清单（按抢课优先级排序）", show_lines=False)
    table.add_column("顺序", justify="right", style="cyan")
    table.add_column("组别/课程", style="bold")
    table.add_column("组内顺位", justify="center")
    table.add_column("class_id", style="green")
    table.add_column("类型", justify="center")
    table.add_column("批次", style="dim")
    table.add_column("状态")

    for g_idx, g in enumerate(groups, 1):
        for t in g.tasks:
            st_style = {
                "success": "[bold green]已选成功[/]",
                "skipped": "[green]原本已选[/]",
                "fail": "[red]失败[/]",
                "cancelled": "[dim]已取消[/]",
            }.get(t.status, "[yellow]待抢[/]")
            table.add_row(
                str(g_idx),
                t.name,
                f"P{t.priority}" if len(g.tasks) > 1 else "-",
                t.class_id,
                t.teaching_class_type,
                f"{t.batch_code[:8]}({'预选' if t.batch_type == '01' else '正选'})",
                f"{st_style} {t.detail}".strip(),
            )
    console.print(table)


class JnuSnatcher:
    def __init__(
        self,
        auth: AuthContext,
        student_data: Dict[str, Any],
        groups: List[TaskGroup],
        mode: str,
        dry_run: bool,
        cdp_port: int,
        server_offset: float,
    ):
        self.auth = auth
        self.student_data = student_data
        self.groups = groups
        self.mode = mode
        self.dry_run = dry_run
        self.cdp_port = cdp_port
        self.server_offset = server_offset
        self.gate_opened_by_batch: Dict[str, bool] = {}
        self.auth_dead = False
        self._last_cdp_refresh = 0.0
        self.consec_5xx = 0
        self.overload_count = 0
        self.synced_auth_path = os.environ.get(
            "COURSEGY_AUTH_FILE", os.path.expanduser("~/.coursegy/auth.json")
        )
        self.synced_auth_mtime = 0.0

    def is_gate_opened(self, batch_code: str) -> bool:
        return bool(self.gate_opened_by_batch.get(batch_code, False))

    def set_gate_opened(self, batch_code: str, opened: bool) -> None:
        self.gate_opened_by_batch[batch_code] = opened

    def server_now(self) -> float:
        return time.time() + self.server_offset

    def _headers_for(self, batch_type: str = "02") -> Dict[str, str]:
        return self.auth.build_headers(batch_type)

    async def try_load_synced_auth(self) -> bool:
        """在远端运行时热加载本机通过 SSH 推送的新凭证。"""
        try:
            mtime = os.path.getmtime(self.synced_auth_path)
        except OSError:
            return False
        if mtime <= self.synced_auth_mtime:
            return False
        from jnu_auth import load_auth_file
        new_auth = load_auth_file(self.synced_auth_path)
        if not new_auth:
            return False
        stu = await asyncio.to_thread(verify_and_fetch_student, new_auth, self.auth.student_code)
        if not stu:
            logger.warning("Synced auth file failed verification")
            self.synced_auth_mtime = mtime
            return False
        self.auth = new_auth
        self.student_data = stu
        self.auth_dead = False
        self.synced_auth_mtime = mtime
        logger.info("Hot loaded SSH-synced auth token")
        console.print("[bold green][+] 已热加载 SSH 同步的最新登录态[/]")
        return True

    async def try_hot_refresh_auth(self) -> bool:
        """收到 302/登录页时，自动尝试从 CDP 浏览器重新抓取最新 Cookie & Token。"""
        if time.time() - self._last_cdp_refresh < 5.0:
            return False
        self._last_cdp_refresh = time.time()
        console.print("[bold yellow][!] 检测到登录态失效，尝试从浏览器 CDP 自动热刷新 Token...[/]")
        new_auth = await asyncio.to_thread(try_extract_from_cdp, self.cdp_port)
        if new_auth:
            stu = await asyncio.to_thread(verify_and_fetch_student, new_auth, self.auth.student_code)
            if stu:
                self.auth.cookie = new_auth.cookie
                self.auth.token = new_auth.token
                self.auth.referer = new_auth.referer
                masked = _mask_token(self.auth.token)
                console.print(f"[bold green][+] Token 热刷新成功！新 Token: {masked}[/]")
                logger.info("Hot refreshed token via CDP: %s", masked)
                return True
        console.print("[bold red][X] 自动热刷新失败，请检查调试浏览器是否仍处于登录状态！[/]")
        return False

    async def keep_alive_once(
        self,
        session: aiohttp.ClientSession,
        timeout: float = 5.0,
        allow_refresh: bool = True,
    ) -> bool:
        await self.try_load_synced_auth()
        url = f"{BASE_URL}/student/{self.auth.student_code}.do?timestamp={int(time.time() * 1000)}"
        try:
            async with session.get(
                url,
                headers=self._headers_for(),
                timeout=aiohttp.ClientTimeout(total=timeout),
                allow_redirects=False,
            ) as resp:
                txt = await resp.text()
                low = txt.lower()
                if resp.status in (301, 302, 401, 403):
                    return (await self.try_hot_refresh_auth()) if allow_refresh else False
                if resp.status >= 500:
                    logger.warning("Keep-alive transient HTTP %s", resp.status)
                    return False
                if "<html" in low or "<!doctype html" in low:
                    if "统一身份认证" in txt or "cas" in low or "login" in low:
                        return (await self.try_hot_refresh_auth()) if allow_refresh else False
                    logger.warning("Keep-alive transient HTML response (HTTP %s)", resp.status)
                    return False
                try:
                    j = json.loads(txt)
                except Exception:
                    logger.warning("Keep-alive non-JSON response (HTTP %s)", resp.status)
                    return False
                code = str(j.get("code", ""))
                if resp.status == 200 and code == "1":
                    return True
                if code in ("302", "401", "403"):
                    return (await self.try_hot_refresh_auth()) if allow_refresh else False
                return False
        except Exception as e:
            logger.warning("Keep-alive error: %s", e)
            return False

    async def wait_until_open(self, session: aiohttp.ClientSession, target_server_ts: float):
        """精准倒计时 + 保活 + 开抢前 5 秒连接池预热。"""
        fire_ts = target_server_ts - cfg.PRE_FIRE_SEC
        last_ka = time.time()
        warmed = False

        target_dt = datetime.fromtimestamp(target_server_ts, tz=CN_TZ).strftime("%Y-%m-%d %H:%M:%S")
        console.print(
            f"\n[*] 目标开抢时间(服务器): [bold cyan]{target_dt}[/] | "
            f"提前探路: {cfg.PRE_FIRE_SEC}s | 模式: [bold]{'DRY-RUN 演练' if self.dry_run else self.mode}[/]"
        )

        while True:
            rem = fire_ts - self.server_now()
            if rem <= 0:
                console.print(f"\n[bold magenta]>>> [{datetime.now().strftime('%H:%M:%S.%f')[:-3]}] 到点！全速开抢！ <<<[/]")
                return

            # 倒计时期间定时保活
            if rem > 8 and (time.time() - last_ka >= cfg.KEEP_ALIVE_INTERVAL):
                ok = await self.keep_alive_once(session)
                last_ka = time.time()
                status_txt = "[green]会话正常[/]" if ok else "[red]保活异常[/]"
                console.print(f"    [{datetime.now().strftime('%H:%M:%S')}] 保活心跳: {status_txt} (剩余 {int(rem)}s)")

            # 开抢前 5 秒预热长连接（限制短超时，绝不因阻塞拖过开闸时刻）
            if not warmed and rem <= 5.0:
                warmed = True
                if rem > 1.2:
                    warm_timeout = min(1.8, max(0.4, rem - 0.8))
                    console.print(f"\n[*] [{datetime.now().strftime('%H:%M:%S.%f')[:-3]}] 倒计时 5 秒：预热 HTTPS 长连接...")
                    try:
                        await asyncio.wait_for(
                            self.keep_alive_once(session, timeout=warm_timeout, allow_refresh=False),
                            timeout=warm_timeout + 0.2,
                        )
                    except Exception:
                        pass

            if rem > 5.0:
                print(
                    f"\r    倒计时(按服务器时间): {int(rem // 60):02d}分{rem % 60:04.1f}秒  ",
                    end="",
                    flush=True,
                )
                await asyncio.sleep(0.2)
            elif rem > 0.3:
                print(f"\r    即将开抢: {rem:0.2f}s  ", end="", flush=True)
                await asyncio.sleep(0.02)
            else:
                await asyncio.sleep(0.005)

    async def poll_student_status(
        self,
        session: aiohttp.ClientSession,
        batch_type: str,
    ) -> Tuple[str, str]:
        """
        核心：轮询 studentstatus.do，等待金智异步选课队列返回真正结果。
        返回: (code, msg) -> code 为 '1'(真正成功) | '-1'(真正失败) | 'timeout' | 'auth_fail'
        """
        deadline = time.time() + cfg.STATUS_POLL_TIMEOUT
        # 给后端 worker 极短的处理窗口再查，减少无意义空轮询
        await asyncio.sleep(0.05)

        while time.time() < deadline:
            try:
                async with session.post(
                    STATUS_URL,
                    data={"studentCode": self.auth.student_code},
                    headers=self._headers_for(batch_type),
                    timeout=aiohttp.ClientTimeout(total=cfg.REQUEST_TIMEOUT),
                    allow_redirects=False,
                ) as resp:
                    txt = await resp.text()
                    low = txt.lower()
                    if resp.status in (301, 302, 401, 403):
                        return "auth_fail", f"studentstatus HTTP {resp.status} 登录重定向"
                    if resp.status >= 500:
                        logger.warning("studentstatus HTTP %s, retrying...", resp.status)
                        await asyncio.sleep(cfg.STATUS_POLL_INTERVAL)
                        continue
                    if "<html" in low or "<!doctype html" in low:
                        if "统一身份认证" in txt or "cas" in low or "login" in low:
                            return "auth_fail", f"studentstatus HTTP {resp.status} 返回登录页"
                        logger.warning("studentstatus HTTP %s transient HTML, retrying...", resp.status)
                        await asyncio.sleep(cfg.STATUS_POLL_INTERVAL)
                        continue
                    j = json.loads(txt)
                    code = str(j.get("code", ""))
                    msg = str(j.get("msg") or "")
                    if code in ("1", "-1", "302"):
                        return ("auth_fail" if code == "302" else code), msg
            except Exception as e:
                logger.warning("studentstatus poll error: %s", e)
            await asyncio.sleep(cfg.STATUS_POLL_INTERVAL)

        return "timeout", "队列确认超时"

    async def submit_one_attempt(
        self,
        session: aiohttp.ClientSession,
        task: CourseTask,
    ) -> Tuple[str, str]:
        """
        对单个课程发起一次完整的「提交 volunteer.do -> 队列确认 studentstatus.do」。
        返回 (outcome, detail):
          outcome: "success" | "fail" | "not_open" | "retry" | "auth_fail"
        """
        task.attempts += 1
        t0 = time.perf_counter()

        if self.dry_run:
            payload = task.build_form_data(self.auth.student_code)
            await asyncio.sleep(0.03)
            task.elapsed_ms = (time.perf_counter() - t0) * 1000
            logger.info("[DRY-RUN] Would POST %s | %s", task.name, payload["addParam"])
            return "success", f"[DRY-RUN] 演练包构造无误 ({task.teaching_class_type})"

        form_data = task.build_form_data(self.auth.student_code)
        req_headers = self._headers_for(task.batch_type)
        if self.consec_5xx >= 3:
            req_headers["Connection"] = "close"
            self.consec_5xx = 0
        try:
            async with session.post(
                VOLUNTEER_URL,
                data=form_data,
                headers=req_headers,
                timeout=aiohttp.ClientTimeout(total=min(cfg.REQUEST_TIMEOUT, 2.5)),
                allow_redirects=False,
            ) as resp:
                raw_text = await resp.text()
                http_status = resp.status
        except asyncio.TimeoutError:
            task.elapsed_ms = (time.perf_counter() - t0) * 1000
            self.consec_5xx += 1
            self.overload_count += 1
            return "overload", "请求超时"
        except Exception as e:
            task.elapsed_ms = (time.perf_counter() - t0) * 1000
            self.consec_5xx += 1
            self.overload_count += 1
            return "overload", f"网络异常: {e}"

        # 铁律 1：先于 HTML 登录关键字扫描拦截 301/302/401/403、429 与 >=500，绝不将 500/502 误判掉线
        if http_status in (301, 302, 401, 403):
            return "auth_fail", f"HTTP {http_status} 登录重定向"
        if http_status == 429:
            self.consec_5xx += 1
            return "rate_limit", "HTTP 429 云防护限流"
        if http_status >= 500:
            self.consec_5xx += 1
            self.overload_count += 1
            return "overload", f"HTTP {http_status} 源站过载"

        low = raw_text.lower()
        if "<html" in low or "<!doctype html" in low:
            if "统一身份认证" in raw_text or "cas" in low or "login" in low:
                return "auth_fail", f"HTTP {http_status} 登录重定向"
            self.consec_5xx += 1
            self.overload_count += 1
            return "overload", f"HTTP {http_status} 网关/源站拥挤 HTML"

        try:
            rj = json.loads(raw_text)
            code = str(rj.get("code", ""))
            msg = str(rj.get("msg") or "")
        except Exception:
            self.consec_5xx += 1
            self.overload_count += 1
            return "overload", f"非 JSON 响应: {raw_text[:80]}"

        self.consec_5xx = 0

        logger.info("[%s] volunteer.do HTTP=%s code=%s msg=%s", task.name, http_status, code, msg)

        # 情况 1：volunteer.do 返回 code == "1" -> 进入了服务端异步处理队列，必须查 studentstatus.do 确认！
        if code == "1":
            self.set_gate_opened(task.batch_code, True)
            p_code, p_msg = await self.poll_student_status(session, task.batch_type)
            task.elapsed_ms = (time.perf_counter() - t0) * 1000
            logger.info("[%s] studentstatus.do code=%s msg=%s (%.0fms)", task.name, p_code, p_msg, task.elapsed_ms)

            if p_code == "1":
                return "success", f"队列确认成功! ({task.elapsed_ms:.0f}ms) {p_msg}".strip()
            if p_code == "auth_fail":
                return "auth_fail", p_msg
            if p_code == "-1":
                kind, reason = classify_message(p_code, p_msg, self.mode)
                if kind == "already":
                    return "success", reason
                if kind in ("full", "hard_fail"):
                    return "fail", reason
                if kind == "auth_fail":
                    return "auth_fail", reason
                return "retry", reason
            return "retry", p_msg

        # 情况 2：volunteer.do 直接返回非 1
        task.elapsed_ms = (time.perf_counter() - t0) * 1000
        kind, reason = classify_message(code, msg, self.mode)

        if kind == "already":
            self.set_gate_opened(task.batch_code, True)
            return "success", reason
        if kind == "auth_fail":
            return "auth_fail", reason
        if kind == "not_open":
            return "not_open", reason
        if kind == "busy":
            # 队列中上一笔还没结算，先等队列清空再重试
            await self.poll_student_status(session, task.batch_type)
            return "retry", reason
        if kind in ("full", "hard_fail"):
            self.set_gate_opened(task.batch_code, True)
            return "fail", reason
        return "retry", reason

    async def run(self, target_server_ts: Optional[float]):
        connector = aiohttp.TCPConnector(limit=16, keepalive_timeout=60, ssl=True)
        async with aiohttp.ClientSession(connector=connector) as session:
            # 1. 倒计时等待
            if target_server_ts is not None and not self.dry_run:
                await self.wait_until_open(session, target_server_ts)
            elif self.dry_run:
                console.print("\n[bold cyan][DRY-RUN] 跳过长时间倒计时，直接演练发包流程（不真实提交）...[/]")

            # 2. 主调度循环：严格遵守单账号串行队列特性，按批次独立维护开闸状态，绝不互相撞锁或死循环！
            max_rounds = 1 if self.dry_run else (999999 if self.mode == "leak" else 80)
            max_not_open_probes = 120
            max_not_open_sec = 30.0
            not_open_counts: Dict[str, int] = {}
            not_open_since: Dict[str, float] = {}
            closed_batches: set[str] = set()
            round_num = 0

            def defer_batch(bc: str, reason: str):
                closed_batches.add(bc)
                for g in self.groups:
                    t = g.current_task()
                    if t is not None and t.batch_code == bc:
                        for item in g.tasks:
                            if item.status in ("pending", "running") and item.batch_code == bc:
                                item.status = "fail"
                                item.detail = reason
                        if g.current_task() is None:
                            g.done = True

            while round_num < max_rounds and not self.auth_dead:
                active_groups = [g for g in self.groups if g.current_task() is not None]
                if not active_groups:
                    break

                # 开闸前阶段：仅当首位活跃任务所属批次尚未开闸时用最高优先级的第 1 门课探路
                first_task = active_groups[0].current_task()
                assert first_task is not None
                first_bc = first_task.batch_code
                if not self.is_gate_opened(first_bc) and not self.dry_run:
                    probe_group = active_groups[0]
                    probe_task = first_task
                    outcome, detail = await self.submit_one_attempt(session, probe_task)
                    if outcome == "not_open":
                        not_open_counts[first_bc] = not_open_counts.get(first_bc, 0) + 1
                        not_open_since.setdefault(first_bc, time.monotonic())
                        if probe_task.attempts <= 3 or probe_task.attempts % 10 == 0:
                            console.print(
                                f"  [dim][{datetime.now().strftime('%H:%M:%S.%f')[:-3]}] "
                                f"探路 [{probe_task.name}] 第{probe_task.attempts}次: {detail}[/]"
                            )
                        if (
                            not_open_counts[first_bc] >= max_not_open_probes
                            or (time.monotonic() - not_open_since[first_bc]) >= max_not_open_sec
                        ):
                            console.print(f"  [yellow][!] 批次 {first_bc[:8]} 持续未开放，已延后退出探路[/]")
                            defer_batch(first_bc, f"批次未开放(探路超限): {detail}")
                            continue
                        await asyncio.sleep(cfg.PRE_PROBE_INTERVAL)
                        continue
                    elif outcome == "auth_fail":
                        if not await self.try_hot_refresh_auth():
                            self.auth_dead = True
                            break
                        continue
                    elif outcome == "success":
                        probe_group.mark_success(probe_task, detail)
                        console.print(f"[bold green]★★★★ [{probe_task.name}] 抢课成功！{detail} ★★★★[/]")
                    elif outcome == "fail":
                        probe_group.mark_fail_and_advance(probe_task, detail)
                        console.print(f"[bold red]  [x] [{probe_task.name}] 失败切备选: {detail}[/]")
                    elif outcome == "rate_limit":
                        console.print(f"  [bold red][429] [{probe_task.name}] {detail}，暂停 1s[/]")
                        await asyncio.sleep(1.0)
                    else:
                        # overload/retry（超时/500/502）不提前破闸，抖动短间隔重试
                        console.print(f"  [yellow][~] [{probe_task.name}] 探路重试: {detail}[/]")
                        await asyncio.sleep(random.uniform(0.10, 0.20) if outcome == "overload" else cfg.PRE_PROBE_INTERVAL)
                    continue

                # 开闸后阶段：按优先级顺序遍历所有未完成组（5xx/超时不消耗有效轮数）
                any_progress = False
                any_business_reply = False
                hit_rate_limit = False
                for g in active_groups:
                    while True:
                        task = g.current_task()
                        if task is None:
                            break
                        if task.batch_code in closed_batches:
                            g.mark_fail_and_advance(task, "批次未开放(已延后)")
                            continue
                        outcome, detail = await self.submit_one_attempt(session, task)

                        if outcome == "success":
                            any_business_reply = True
                            g.mark_success(task, detail)
                            any_progress = True
                            console.print(f"[bold green]★★★★ [{task.name}] 抢课成功！{detail} ★★★★[/]")
                            break
                        elif outcome == "fail":
                            any_business_reply = True
                            g.mark_fail_and_advance(task, detail)
                            any_progress = True
                            nxt = g.current_task()
                            nxt_tip = f" -> 立即切换备选 [{nxt.name}]" if nxt else " -> 本组无更多备选"
                            console.print(f"[bold red]  [x] [{task.name}] {detail}{nxt_tip}[/]")
                            continue
                        elif outcome == "auth_fail":
                            if await self.try_hot_refresh_auth():
                                continue
                            self.auth_dead = True
                            break
                        elif outcome == "not_open":
                            any_business_reply = True
                            bc = task.batch_code
                            self.set_gate_opened(bc, False)
                            not_open_counts[bc] = not_open_counts.get(bc, 0) + 1
                            not_open_since.setdefault(bc, time.monotonic())
                            task.detail = detail
                            # 多批次混合时若该批次持续未开放，及时延后避免拖死已开闸批次
                            other_open = any(self.is_gate_opened(obc) for obc in self.gate_opened_by_batch if obc != bc)
                            limit = 8 if other_open else max_not_open_probes
                            if not_open_counts[bc] >= limit or (time.monotonic() - not_open_since[bc]) >= max_not_open_sec:
                                console.print(f"  [yellow][!] 批次 {bc[:8]} 尚未开放，已标记延后[/]")
                                defer_batch(bc, f"批次未开放(已延后): {detail}")
                            break
                        elif outcome == "rate_limit":
                            hit_rate_limit = True
                            task.detail = detail
                            console.print(f"  [bold red][429] [{task.name}] {detail}，停 1s[/]")
                            break
                        elif outcome == "overload":
                            task.detail = detail
                            if task.attempts <= 2 or task.attempts % 10 == 0:
                                console.print(f"  [yellow][5xx] [{task.name}] (第{task.attempts}次/累计5xx:{self.overload_count}) {detail}[/]")
                            break
                        else:
                            # retry（如繁忙、捡漏满员）-> 记为有效业务轮次，下一轮重试
                            any_business_reply = True
                            task.detail = detail
                            if task.attempts <= 2 or task.attempts % 10 == 0:
                                console.print(f"  [yellow][~] [{task.name}] (第{task.attempts}次) {detail}[/]")
                            break

                    if self.auth_dead:
                        break

                if any_business_reply:
                    round_num += 1
                if self.auth_dead:
                    break

                if hit_rate_limit:
                    await asyncio.sleep(1.0)
                elif not any_progress:
                    sleep_sec = cfg.LEAK_ROUND_INTERVAL if self.mode == "leak" else random.uniform(0.10, 0.20)
                    await asyncio.sleep(sleep_sec)


def main():
    parser = argparse.ArgumentParser(description="暨大新一代异步抢课脚本")
    parser.add_argument("--dry-run", action="store_true", help="彩排模式：完整测试认证、对时、参数解析与发包构造，但不真实提交选课")
    parser.add_argument("--mode", choices=["sprint", "leak"], default=cfg.MODE, help="sprint=冲刺切备选 | leak=满员捡漏刷退课")
    parser.add_argument("--source", choices=["auto", "cdp", "curl"], default=cfg.AUTH_SOURCE, help="认证来源")
    parser.add_argument("--port", type=int, default=cfg.CDP_PORT, help="CDP 调试端口")
    parser.add_argument("--now", action="store_true", help="忽略 START_TIME 倒计时，立即开抢")
    args = parser.parse_args()

    console.rule("[bold cyan]暨大抢课引擎 v2[/]")

    # 1. 获取并校验认证信息
    try:
        auth, student_data = get_valid_auth(
            source=args.source,
            cdp_port=args.port,
            fallback_student_code=cfg.FALLBACK_STUDENT_CODE,
            wait_cdp_if_needed=True,
        )
    except Exception as e:
        console.print(f"[bold red][FATAL] {e}[/]")
        return

    # 2. 校准服务器时间
    console.print("[*] 正在校准教务服务器时间...")
    try:
        server_offset, rtt_ms = sync_server_time_offset(auth)
        srv_str = datetime.fromtimestamp(time.time() + server_offset, tz=CN_TZ).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        console.print(f"[+] 服务器时间: [cyan]{srv_str}[/] | 相对本机偏差: {server_offset:+.3f}s | RTT: {rtt_ms:.0f}ms")
    except Exception as e:
        server_offset = 0.0
        console.print(f"[bold yellow][!] 教务服务器对时失败（暂使用本机时间）: {e}[/]")

    # 3. 解析课程列表 + 自动补全 batch_code / teachingClassType
    catalog = load_catalog()
    if not catalog:
        console.print("[yellow][!] 未找到 courses_catalog.json，建议先运行一次 python scanner.py 以确保每门课类型 100% 精准。[/]")

    groups, auto_begin_time = resolve_tasks(auth, student_data, catalog)
    if not groups:
        console.print("[bold red][!] COURSE_LIST 为空，请先在 courses_config.py 中配置要抢的课程。[/]")
        return

    # 4. 预查已选课程，跳过已经选上的
    checked_batches = set()
    already_ids = set()
    for g in groups:
        for t in g.tasks:
            key = (t.batch_code, t.batch_type)
            if t.batch_code and key not in checked_batches:
                checked_batches.add(key)
                try:
                    selected_list = fetch_selected_courses(auth, t.batch_code, t.batch_type)
                    for sc in selected_list:
                        sid = str(sc.get("teachingClassID") or sc.get("teachingClassId") or "")
                        if sid:
                            already_ids.add(sid)
                except Exception as e:
                    console.print(f"[yellow][!] 预查批次 {t.batch_code[:8]} 已选课表失败: {e}[/]")

    for g in groups:
        for t in g.tasks:
            if t.class_id in already_ids:
                g.mark_success(t, "开抢前已在课表中")
                t.status = "skipped"
                break

    print_plan_table(groups)

    # 5. 计算目标开抢时间
    target_server_ts: Optional[float] = None
    if not args.now:
        start_str = cfg.START_TIME
        if not start_str or str(start_str).upper() == "AUTO":
            start_str = auto_begin_time or ""
        if start_str:
            try:
                dt = datetime.strptime(start_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=CN_TZ)
                target_server_ts = dt.timestamp()
            except ValueError:
                console.print(f"[bold red][FATAL] START_TIME 格式错误: {start_str}（应为 YYYY-MM-DD HH:MM:SS 或 AUTO）[/]")
                return

    # 6. 运行抢课引擎
    snatcher = JnuSnatcher(
        auth=auth,
        student_data=student_data,
        groups=groups,
        mode=args.mode,
        dry_run=args.dry_run,
        cdp_port=args.port,
        server_offset=server_offset,
    )

    try:
        asyncio.run(snatcher.run(target_server_ts))
    except KeyboardInterrupt:
        console.print("\n[yellow][!] 用户手动停止。[/]")

    # 7. 打印最终汇总 + 官方课表二次核验
    console.rule("[bold green]执行结果汇总[/]")
    print_plan_table(groups)

    if not args.dry_run:
        console.print("\n[*] 正在拉取教务系统官方最终选课结果进行二次核验...")
        for bc, bt in checked_batches:
            try:
                res = fetch_selected_courses(auth, bc, bt)
                console.print(f"  批次 {bc[:8]}... 当前官方已选 [bold green]{len(res)}[/] 门:")
                for item in res:
                    console.print(f"    - {item.get('courseName', '?')} | {item.get('teacherName', '?')} | cid={item.get('teachingClassID', '?')}")
            except Exception as e:
                console.print(f"  [yellow]批次 {bc[:8]}... 拉取官方课表失败: {e}[/]")

    console.print(f"\n[*] 详细日志已写入: {LOG_FILE}")


if __name__ == "__main__":
    main()
