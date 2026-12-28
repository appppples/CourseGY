"""GUI course submission with independent pacing and low-frequency batch verification."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from datetime import datetime

import aiohttp

import jnu_auth
import snatcher

logger = logging.getLogger("workbench_server")
VOLUNTEER_URL = f"{jnu_auth.BASE_URL}/elective/volunteer.do"
DEFAULT_VERIFY_DELAY_SEC = 3.0


async def run_live_snatch(ws, auth_mgr, groups, courses, wishes, opts):
    """Submit only operationType=1. Each group owns its requests and alternatives."""
    if not auth_mgr.auth or not auth_mgr.student_data:
        async with auth_mgr.lock:
            status = await asyncio.to_thread(auth_mgr.refresh, "auto")
        if not status["connected"]:
            raise RuntimeError(f"实操启动失败：{status.get('error') or '尚未认证'}")

    def number(key, default):
        value = float(default if opts.get(key) is None else opts[key])
        if not math.isfinite(value):
            raise ValueError(f"{key} 必须是有限数值")
        return value

    interval = number("request_interval_ms", 100) / 1000
    timeout = number("timeout_sec", 5)
    pre_fire = number("pre_fire_sec", 2)
    stagger = number("stagger_ms", 5) / 1000
    later_delay = number("later_delay_sec", 3)
    verify_delay = number("verify_delay_sec", DEFAULT_VERIFY_DELAY_SEC)
    if interval <= 0 or timeout <= 0:
        raise ValueError("发包间隔和超时必须大于零")
    if pre_fire < 0 or later_delay < 0 or verify_delay < 0:
        raise ValueError("提前量、延后时间和核验等待不能为负数")
    if stagger < 0 or stagger > 0.05:
        raise ValueError("首轮错峰间隔必须在 0 到 50ms 之间")
    strategy = "leak" if opts.get("leak_mode") else "sprint"
    later_groups = set(opts.get("later_groups") or []) if opts.get("mode") != "live_single" else set()
    later_mode = opts.get("later_start_mode") or "priority_or_delay"
    if later_mode not in ("together", "after_priority", "priority_or_delay"):
        raise ValueError("随后课启动方式无效")
    begin_times = opts.get("begin_times") or {}
    started = time.monotonic()

    def server_time():
        return time.time() + (auth_mgr.server_offset_sec if auth_mgr.clock_synced else 0)

    launch_time = server_time()
    official_starts = {}
    start_times = {}
    for cid in dict.fromkeys(cid for group in groups for cid in group):
        official_at = launch_time
        start_at = launch_time
        if opts.get("mode") == "live_arm":
            begin = begin_times.get(cid)
            if begin:
                official_at = datetime.strptime(begin, "%Y-%m-%d %H:%M:%S").replace(tzinfo=jnu_auth.CN_TZ).timestamp()
                # Probe continuously ahead of the opening edge; early "not open"
                # replies keep retrying at the normal cadence until the batch opens.
                start_at = official_at - pre_fire
        official_starts[cid] = max(launch_time, official_at)
        start_times[cid] = max(launch_time, start_at)

    states = ["waiting"] * len(groups)
    priority_indices = [gi for gi, group in enumerate(groups) if group[0] not in later_groups]
    priority_done = asyncio.Event()
    if not priority_indices:
        priority_done.set()

    # Assign stagger positions within each launch cohort so later groups and
    # plans with >10 groups never pile onto the exact same millisecond.
    cohort_pos = [0] * len(groups)
    cohort_size = [1] * len(groups)
    cohorts: dict[tuple[bool, float], list[int]] = {}
    for gi, group in enumerate(groups):
        key = (group[0] in later_groups and later_mode != "together", start_times[group[0]])
        cohorts.setdefault(key, []).append(gi)
    for members in cohorts.values():
        total = len(members)
        for pos, gi in enumerate(members):
            cohort_pos[gi] = pos
            cohort_size[gi] = total

    def stagger_delay(gi):
        if stagger <= 0:
            return 0.0
        if stagger < interval:
            slots = max(1, int((interval + 1e-9) / stagger))
            return (cohort_pos[gi] % slots) * stagger
        slots = min(cohort_size[gi], 10)
        return (cohort_pos[gi] % slots) * (interval / slots) if slots > 1 else 0.0

    indices = [0] * len(groups)
    attempts = [0] * len(groups)
    queued_at = [0.0] * len(groups)
    verify_epoch = [0] * len(groups)
    resumed_epoch = [0] * len(groups)
    confirmed_groups: set[int] = set()
    last_emit = [0.0] * len(groups)
    queues = [asyncio.Queue() for _ in groups]
    overload_count = rate_limit_count = 0
    auth_ready = asyncio.Event()
    auth_ready.set()
    refresh_lock = asyncio.Lock()
    auth_dead = False
    batch_groups: dict[tuple[str, str], set[int]] = {}
    verify_wake: dict[tuple[str, str], asyncio.Event] = {}
    verified_by_batch: dict[tuple[str, str], set[str]] = {}
    for gi, group in enumerate(groups):
        for cid in group:
            c = courses[cid]
            pair = (str(c.get("batch_code") or ""), str(c.get("batch_type") or "02"))
            batch_groups.setdefault(pair, set()).add(gi)
            verify_wake.setdefault(pair, asyncio.Event())

    def batch_of(cid):
        c = courses[cid]
        return str(c.get("batch_code") or ""), str(c.get("batch_type") or "02")

    async def wait_for_open(cid):
        while True:
            remaining = start_times[cid] - server_time()
            if remaining <= 0:
                return
            await asyncio.sleep(min(remaining, 0.25))

    async def send_log(text):
        logger.info("[LIVE] %s", text)
        await ws.send_json({"type": "log", "text": text})

    async def emit(gi, cid, rank, phase, detail="", ms=None, force=False):
        now = time.monotonic()
        if not force and now - last_emit[gi] < 0.25:
            return
        last_emit[gi] = now
        await ws.send_json({
            "type": "step", "group": groups[gi][0], "cid": cid, "rank": rank + 1,
            "phase": phase, "detail": detail, "ms": ms, "attempts": attempts[gi],
            "live": True, "overload_count": overload_count, "rate_limit_count": rate_limit_count,
        })

    async def refresh_auth(used_auth):
        nonlocal auth_dead
        async with refresh_lock:
            if auth_dead:
                raise RuntimeError("登录态已失效，CDP 自动刷新失败")
            if auth_mgr.auth is not used_auth:
                return
            auth_ready.clear()
            try:
                await send_log("登录态失效，正在通过 CDP 刷新 Token")
                async with auth_mgr.lock:
                    status = await asyncio.to_thread(auth_mgr.refresh, "cdp", None, True)
                if not status.get("connected"):
                    auth_dead = True
                    raise RuntimeError("登录态已失效且 CDP 自动刷新失败，请重新登录")
                await send_log("Token 刷新成功，继续提交")
            finally:
                auth_ready.set()

    async def post_once(session, cid):
        a = auth_mgr.auth
        c = courses[cid]
        bc, bt = batch_of(cid)
        class_type = str(c.get("teaching_class_type") or ("XGXK" if bt == "01" else "FANKC"))
        data = {
            "operationType": "1", "studentCode": a.student_code,
            "electiveBatchCode": bc, "teachingClassId": cid, "isMajor": "1",
            "campus": str(c.get("campus") or a.campus or "2"),
            "teachingClassType": "QXKC" if class_type == "FLQXKC" else class_type,
        }
        if bt == "01":
            data["chooseVolunteer"] = str(wishes.get(cid) or "1")
        test_cid = c.get("test_class_id") or c.get("testTeachingClassID")
        if test_cid:
            data["testTeachingClassID"] = str(test_cid)
        t0 = time.monotonic()

        async def request():
            async with session.post(
                VOLUNTEER_URL, data={"addParam": json.dumps({"data": data}, separators=(",", ":"))},
                headers=a.build_headers(bt), timeout=aiohttp.ClientTimeout(total=timeout),
                allow_redirects=False,
            ) as response:
                text = await response.text()
                status = response.status
                # Drop keep-alive connection on 404/408/5xx or unexpected busy HTML
                # so the next retry opens a fresh TCP socket and avoids sticky bad nodes.
                if (status >= 400 and status not in (401, 403, 429)) or (
                    status < 400 and ("<html" in text.lower() or "<!doctype" in text.lower()) and not jnu_auth.is_login_html(text)
                ):
                    if hasattr(response, "close"):
                        response.close()
                return text, status

        try:
            # The deadline includes connection acquisition and response-body reading.
            text, status = await asyncio.wait_for(request(), timeout)
        except asyncio.TimeoutError:
            return "overload", f"请求超时（{timeout:g}s）", round((time.monotonic() - t0) * 1000), a
        except (aiohttp.ClientError, OSError) as exc:
            return "overload", f"网络异常：{exc or type(exc).__name__}", round((time.monotonic() - t0) * 1000), a
        ms = round((time.monotonic() - t0) * 1000)
        if status in (301, 302, 303, 307, 308, 401, 403):
            return "auth_fail", f"HTTP {status}", ms, a
        if status == 429:
            return "rate_limit", "HTTP 429，暂停该课 1 秒", ms, a
        if status >= 400:
            return "overload", f"HTTP {status}", ms, a
        low = text.lower()
        if "<html" in low or "<!doctype" in low:
            kind = "auth_fail" if jnu_auth.is_login_html(text) else "overload"
            return kind, f"HTTP {status} 返回{'登录页' if kind == 'auth_fail' else '非预期'} HTML", ms, a
        try:
            result = json.loads(text)
            code, message = str(result.get("code", "")), str(result.get("msg") or "")
        except (ValueError, AttributeError):
            return "overload", f"HTTP {status} 返回非 JSON 数据", ms, a
        if code == "1":
            return "queued", message or "已入队", ms, a
        kind, detail = snatcher.classify_message(code, message, strategy)
        return kind, detail, ms, a

    async def verify_batch(pair):
        """Silent until queued, then coalesce bursts with verify_delay before querying."""
        bc, bt = pair
        next_allowed_query = 0.0
        resume_threshold = verify_delay * 0.75
        error_backoff = max(verify_delay, 0.25)

        def pending_verifying():
            return [
                gi for gi in batch_groups[pair]
                if states[gi] == "verifying"
                and batch_of(groups[gi][indices[gi]]) == pair
                and gi not in confirmed_groups
                and resumed_epoch[gi] != verify_epoch[gi]
            ]

        while any(states[gi] not in ("done", "failed") for gi in batch_groups[pair]):
            # 1. Stay completely silent (0 queries) while nothing in this batch needs verification.
            while True:
                verify_wake[pair].clear()
                if not any(states[gi] not in ("done", "failed") for gi in batch_groups[pair]):
                    return
                verifying = pending_verifying()
                if verifying:
                    break
                await verify_wake[pair].wait()

            # 2. Wait verify_delay from the earliest pending queued course (and respect
            #    any cooldown from a prior query or error) so JNU's async queue settles
            #    and same-wave bursts merge into a single courseResult.do request.
            earliest_queued = min(queued_at[gi] for gi in verifying)
            target_time = max(earliest_queued + verify_delay, next_allowed_query)
            while True:
                verify_wake[pair].clear()
                if not any(states[gi] not in ("done", "failed") for gi in batch_groups[pair]):
                    return
                verifying = pending_verifying()
                if not verifying:
                    break
                remaining = target_time - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    await asyncio.wait_for(verify_wake[pair].wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    break

            if not pending_verifying():
                continue

            # 3. Query official selected courses once for this batch.
            await auth_ready.wait()
            a = auth_mgr.auth
            query_started = time.monotonic()
            next_allowed_query = query_started + verify_delay
            verify_timeout = max(timeout, 6.0)
            try:
                items = await asyncio.to_thread(jnu_auth.fetch_selected_courses, a, bc, bt, verify_timeout)
            except Exception as exc:
                detail = str(exc)
                if any(x in detail for x in ("302", "401", "403", "登录")):
                    await refresh_auth(a)
                    # Auth recovered cleanly; allow immediate re-check without an extra backoff.
                    next_allowed_query = 0.0
                else:
                    next_allowed_query = time.monotonic() + error_backoff
                    await send_log(f"官方课表暂时无法核验，{error_backoff:g}s 后重试：{detail}")
                continue

            ids = {str(item.get("teachingClassID") or item.get("teachingClassId") or "") for item in items}
            ids.discard("")
            verified_by_batch[pair] = ids
            await ws.send_json({
                "type": "verified",
                "class_ids": sorted(set().union(*verified_by_batch.values())),
            })

            # 4. Reconcile active groups in this batch.
            for gi in batch_groups[pair]:
                if states[gi] in ("waiting", "done", "failed") or gi in confirmed_groups:
                    continue
                selected = next((cid for cid in groups[gi] if cid in ids), None)
                if selected:
                    confirmed_groups.add(gi)
                    queues[gi].put_nowait((groups[gi].index(selected), "verified", "官方课表确认已选", None, a))
                elif (
                    states[gi] == "verifying"
                    and batch_of(groups[gi][indices[gi]]) == pair
                    and resumed_epoch[gi] != verify_epoch[gi]
                    and query_started >= queued_at[gi]
                    and query_started - queued_at[gi] >= resume_threshold
                ):
                    resumed_epoch[gi] = verify_epoch[gi]
                    queues[gi].put_nowait((indices[gi], "resume", "课表仍未见当前班，继续尝试当前班", None, a))

    async def run_group(session, gi):
        nonlocal overload_count, rate_limit_count
        group = groups[gi]
        await emit(gi, group[0], 0, "随后选待命" if group[0] in later_groups else "优先抢待命", force=True)
        await wait_for_open(group[0])

        if group[0] in later_groups and later_mode != "together":
            await emit(gi, group[0], 0, "等待优先课处理", force=True)
            if later_mode == "after_priority":
                await priority_done.wait()
            else:
                remaining = official_starts[group[0]] + later_delay - server_time()
                if remaining > 0:
                    try:
                        await asyncio.wait_for(priority_done.wait(), remaining)
                    except asyncio.TimeoutError:
                        pass

        pending = set()

        async def submit(rank, cid):
            try:
                result = await post_once(session, cid)
            except Exception as exc:
                result = ("fatal", str(exc), None, auth_mgr.auth)
            queues[gi].put_nowait((rank, *result))

        try:
            for rank, cid in enumerate(group):
                indices[gi] = rank
                if rank and start_times[cid] > server_time():
                    await emit(gi, cid, rank, "等待备选批次开抢", force=True)
                    await wait_for_open(cid)
                states[gi] = "sending"
                terminal = None
                next_start = time.monotonic() + (stagger_delay(gi) if rank == 0 else 0.0)
                await emit(gi, cid, rank, "持续提交中", force=True)
                while True:
                    pending = {task for task in pending if not task.done()}
                    # A queued response from any outstanding request takes precedence over failure.
                    if terminal and not pending and queues[gi].empty():
                        await emit(gi, cid, rank, "失败切备选" if rank + 1 < len(group) else "实操未中", terminal, force=True)
                        break
                    wait = None
                    if states[gi] == "sending" and terminal is None:
                        await auth_ready.wait()
                        now = time.monotonic()
                        if now >= next_start:
                            attempts[gi] += 1
                            pending.add(asyncio.create_task(submit(rank, cid)))
                            next_start = now + interval
                        wait = max(0, next_start - time.monotonic())
                    try:
                        event_rank, kind, detail, ms, used_auth = await asyncio.wait_for(queues[gi].get(), wait)
                    except asyncio.TimeoutError:
                        continue
                    if kind == "verified":
                        states[gi] = "done"
                        await emit(gi, group[event_rank], event_rank, "实操成功", detail, ms, force=True)
                        return
                    if event_rank != rank:
                        continue
                    if kind == "fatal":
                        raise RuntimeError(detail)
                    if kind == "auth_fail":
                        await refresh_auth(used_auth)
                    elif kind in ("queued", "already"):
                        if states[gi] != "verifying":
                            verify_epoch[gi] += 1
                            queued_at[gi] = time.monotonic()
                            states[gi] = "verifying"
                            terminal = None
                            verify_wake[batch_of(cid)].set()
                            await emit(gi, cid, rank, "已入队待核验", detail, ms, force=True)
                        else:
                            terminal = None
                    elif kind == "resume":
                        if states[gi] == "verifying":
                            states[gi] = "sending"
                            queued_at[gi] = 0.0
                            next_start = time.monotonic() + stagger_delay(gi)
                            await emit(gi, cid, rank, "继续提交当前班", detail, force=True)
                    elif kind in ("full", "hard_fail"):
                        if states[gi] != "verifying":
                            terminal = detail
                    elif kind == "rate_limit":
                        rate_limit_count += 1
                        next_start = max(next_start, time.monotonic() + 1)
                        await emit(gi, cid, rank, "429 暂停该课", detail, ms)
                    else:
                        if kind == "overload":
                            overload_count += 1
                        await emit(gi, cid, rank, "已入队待核验" if states[gi] == "verifying" else "持续重试中", detail, ms)
            states[gi] = "failed"
        finally:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            if all(states[index] in ("done", "failed") for index in priority_indices):
                priority_done.set()
            for pair in batch_groups:
                if gi in batch_groups[pair]:
                    verify_wake[pair].set()

    async def keep_alive(session):
        first_start = min(start_times[group[0]] for group in groups)
        warm_at = first_start - 5 if opts.get("mode") == "live_arm" and first_start > launch_time else None
        while True:
            now = server_time()
            delay = min(40, max(0, warm_at - now)) if warm_at is not None else 40
            await asyncio.sleep(delay)
            if warm_at is not None and server_time() >= warm_at:
                warm_at = None
            await auth_ready.wait()
            a = auth_mgr.auth
            try:
                async with session.get(
                    f"{jnu_auth.BASE_URL}/student/{a.student_code}.do",
                    headers=a.build_headers(), timeout=aiohttp.ClientTimeout(total=5), allow_redirects=False,
                ) as response:
                    text = await response.text()
                    if response.status in (301, 302, 303, 307, 308, 401, 403) or (
                        response.status == 200 and jnu_auth.is_login_html(text)
                    ):
                        await refresh_auth(a)
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                pass

    # Pacing and hard request deadlines bound outstanding requests without a second admission queue.
    connector = aiohttp.TCPConnector(limit=0, keepalive_timeout=60, ssl=True)
    async with aiohttp.ClientSession(connector=connector) as session:
        later_text = {
            "together": "随后课同时启动",
            "after_priority": "随后课等待优先课处理完",
            "priority_or_delay": f"随后课在优先课处理完或开抢 {later_delay:g}s 后启动，以先到者为准",
        }[later_mode]
        await send_log(
            f"优先课全量并发，每课 {interval * 1000:g}ms 发起一次，首轮错峰 {stagger * 1000:g}ms，"
            f"请求超时 {timeout:g}s，核验合并等待 {verify_delay:g}s，{later_text}"
        )
        jobs = [asyncio.create_task(run_group(session, gi)) for gi in range(len(groups))]
        jobs += [asyncio.create_task(verify_batch(pair)) for pair in batch_groups]
        keeper = asyncio.create_task(keep_alive(session))
        work = asyncio.gather(*jobs)
        try:
            finished, _ = await asyncio.wait((work, keeper), return_when=asyncio.FIRST_COMPLETED)
            for task in finished:
                task.result()
        finally:
            work.cancel()
            for task in [*jobs, keeper]:
                task.cancel()
            await asyncio.gather(work, *jobs, keeper, return_exceptions=True)
    await ws.send_json({
        "type": "done", "live": True, "overload_count": overload_count,
        "rate_limit_count": rate_limit_count, "success_count": states.count("done"),
        "failed_count": states.count("failed"), "ms": round((time.monotonic() - started) * 1000),
    })
