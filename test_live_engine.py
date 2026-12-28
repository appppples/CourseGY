import asyncio
import json
import time
import unittest
from collections import Counter
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import jnu_auth
import live_engine as engine


class Response:
    def __init__(self, owner, status=200, code="1", msg="已入队", delay=0, text=None, on_read=None):
        self.owner, self.status, self.delay = owner, status, delay
        self.body = text if text is not None else json.dumps({"code": code, "msg": msg})
        self.on_read = on_read
        self.closed = False

    def close(self):
        self.closed = True
        self.owner.closed_responses += 1

    async def __aenter__(self):
        self.owner.active += 1
        self.owner.peak = max(self.owner.peak, self.owner.active)
        try:
            await asyncio.sleep(self.delay)
        except BaseException:
            self.owner.active -= 1
            raise
        return self

    async def __aexit__(self, *args):
        self.owner.active -= 1

    async def text(self):
        if self.on_read:
            self.on_read()
        return self.body


class FakeSession:
    def __init__(self, test):
        self.test = test
        self.calls = []
        self.counts = Counter()
        self.active = self.peak = 0
        self.closed_responses = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def post(self, url, data, **kwargs):
        assert url == engine.VOLUNTEER_URL
        payload = json.loads(data["addParam"])["data"]
        assert payload["operationType"] == "1"
        cid = payload["teachingClassId"]
        self.counts[cid] += 1
        self.calls.append((cid, time.monotonic(), payload, kwargs))
        return self.test.respond(cid, self.counts[cid])

    def get(self, url, **kwargs):
        return Response(self, status=200, text="{}")


class FakeSocket:
    def __init__(self):
        self.messages = []
        self.events = asyncio.Queue()

    async def send_json(self, message):
        self.messages.append(message)
        self.events.put_nowait(message)

    async def until(self, predicate, timeout=5):
        async with asyncio.timeout(timeout):
            while True:
                message = await self.events.get()
                if predicate(message):
                    return message


class LiveEngineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.auth = jnu_auth.AuthContext(cookie="c=1", token="old", student_code="test", source="cdp")
        self.manager = SimpleNamespace(
            auth=self.auth, student_data={"code": "test"}, lock=asyncio.Lock(),
            server_offset_sec=0, clock_synced=False, refresh=Mock(),
        )
        self.courses = {
            str(i): {"course_name": f"course{i}", "batch_code": "B1", "batch_type": "02", "campus": "2"}
            for i in range(1, 15)
        }
        self.socket = FakeSocket()
        self.session = FakeSession(self)
        self.respond = lambda cid, count: Response(self.session)
        self.selected = lambda *args: []
        self.patches = [
            patch.object(engine.aiohttp, "ClientSession", return_value=self.session),
            patch.object(engine.aiohttp, "TCPConnector"),
            patch.object(engine.jnu_auth, "fetch_selected_courses", side_effect=lambda *args: self.selected(*args)),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.tasks = []

    def start(self, groups, **options):
        options = {
            "request_interval_ms": 20,
            "timeout_sec": 0.12,
            "later_delay_sec": 0,
            "verify_delay_sec": 0.08,
            **options,
        }
        task = asyncio.create_task(engine.run_live_snatch(self.socket, self.manager, groups, self.courses, {"3": "2"}, options))
        self.tasks.append(task)
        return task

    async def asyncTearDown(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.assertEqual(self.session.active, 0, "所有在途请求必须在结束或取消时清理")

    async def test_all_priority_groups_start_and_verify_without_global_gate(self):
        self.respond = lambda cid, count: Response(self.session, delay=100 if cid != "4" else 0)
        self.selected = lambda *args: [{"teachingClassID": "4"}] if self.session.counts["4"] else []
        self.start([["1"], ["2"], ["3"], ["4"]], mode="live_arm")
        await self.socket.until(lambda m: m.get("cid") == "4" and m.get("phase") == "实操成功", timeout=2)
        self.assertTrue(all(self.session.counts[str(i)] for i in range(1, 5)))
        self.assertTrue(any(not task.done() for task in self.tasks))

    async def test_pacing_replenishes_before_timeout_and_deadline_cleans_requests(self):
        self.respond = lambda cid, count: Response(self.session, delay=100)
        self.start([["1"]], timeout_sec=0.15)
        await asyncio.sleep(0.45)
        self.assertGreaterEqual(self.session.counts["1"], 10)
        self.assertGreater(self.session.peak, 3)
        self.assertLessEqual(self.session.peak, 9)
        self.assertTrue(any(m.get("overload_count", 0) for m in self.socket.messages))

    async def test_queued_course_verifies_while_other_course_keeps_retrying(self):
        queries = 0

        def selected(*args):
            nonlocal queries
            queries += 1
            if queries == 1:
                raise RuntimeError("HTTP 502")
            return [{"teachingClassID": "1"}]

        self.selected = selected
        self.respond = lambda cid, count: Response(self.session, code="1" if cid == "1" else "-1", msg="已入队" if cid == "1" else "繁忙")
        self.start([["1"], ["2"]], verify_delay_sec=0.16)
        await self.socket.until(lambda m: m.get("cid") == "1" and m.get("phase") == "实操成功", timeout=2)
        self.assertEqual(self.session.counts["1"], 1)
        self.assertGreater(self.session.counts["2"], 10)

    async def test_missing_result_resumes_same_candidate_without_switching_backup(self):
        self.selected = lambda *args: [{"teachingClassID": "1"}] if self.session.counts["1"] >= 2 else []
        task = self.start([["1", "2"]])
        await asyncio.wait_for(task, 5)
        self.assertGreaterEqual(self.session.counts["1"], 2)
        self.assertEqual(self.session.counts["2"], 0)
        self.assertEqual(self.socket.messages[-1]["success_count"], 1)

    async def test_late_queued_response_overrides_full_before_switch(self):
        queued = False

        def mark_queued():
            nonlocal queued
            queued = True

        def respond(cid, count):
            if count == 1:
                return Response(self.session, delay=0.07, on_read=mark_queued)
            return Response(self.session, code="-1", msg="人数已满")

        self.respond = respond
        self.selected = lambda *args: [{"teachingClassID": "1"}] if queued else []
        await asyncio.wait_for(self.start([["1", "2"]]), 3)
        self.assertEqual(self.session.counts["2"], 0)
        self.assertEqual(self.socket.messages[-1]["success_count"], 1)

    async def test_explicit_failures_switch_alternatives_and_preserve_payload(self):
        self.courses["3"].update(batch_code="B2", batch_type="01", teaching_class_type="FLQXKC", test_class_id="lab")
        self.respond = lambda cid, count: Response(self.session, code="1" if cid == "3" else "-1", msg={"1": "人数已满", "2": "时间冲突", "3": "已入队"}[cid])
        self.selected = lambda a, bc, *args: [{"teachingClassID": "3"}] if bc == "B2" and self.session.counts["3"] else []
        await asyncio.wait_for(self.start([["1", "2", "3"]]), 3)
        self.assertEqual([x[0] for x in self.session.calls], ["1", "2", "3"])
        payload = self.session.calls[-1][2]
        self.assertEqual(payload["testTeachingClassID"], "lab")
        self.assertEqual(payload["chooseVolunteer"], "2")
        self.assertEqual(payload["teachingClassType"], "QXKC")

    async def test_exhausted_group_finishes_and_unused_batch_verifier_exits(self):
        self.courses["2"]["batch_code"] = "B2"
        self.respond = lambda cid, count: Response(self.session, code="-1", msg="时间冲突")
        await asyncio.wait_for(self.start([["1", "2"]]), 2)
        self.assertEqual(self.socket.messages[-1]["failed_count"], 1)

    async def test_5xx_html_never_refreshes_or_stops_retries(self):
        self.respond = lambda cid, count: Response(self.session, status=502, text="<html>cas login overloaded</html>")
        self.start([["1"]])
        await asyncio.sleep(0.45)
        self.assertGreaterEqual(self.session.counts["1"], 10)
        self.manager.refresh.assert_not_called()
        self.assertTrue(all("Connection" not in call[3]["headers"] for call in self.session.calls))

    async def test_failed_auth_refresh_is_shared_and_cancels_siblings(self):
        self.respond = lambda cid, count: Response(self.session, status=302, delay=0.03)
        self.manager.refresh.return_value = {"connected": False}
        with self.assertRaisesRegex(RuntimeError, "刷新失败"):
            await asyncio.wait_for(self.start([["1"], ["2"], ["3"]]), 2)
        self.manager.refresh.assert_called_once()

    async def test_successful_auth_refresh_deduplicates_old_responses(self):
        new_auth = jnu_auth.AuthContext(cookie="c=2", token="new", student_code="test", source="cdp")

        def refresh(*args):
            self.manager.auth = new_auth
            return {"connected": True}

        self.manager.refresh.side_effect = refresh
        self.respond = lambda cid, count: Response(self.session, status=302, delay=0.04) if self.manager.auth is self.auth else Response(self.session, code="-1", msg="时间冲突")
        await asyncio.wait_for(self.start([["1"], ["2"]]), 3)
        self.manager.refresh.assert_called_once()

    async def test_rate_limit_pauses_only_affected_group(self):
        self.respond = lambda cid, count: Response(self.session, status=429) if cid == "1" else Response(self.session, code="-1", msg="繁忙")
        self.start([["1"], ["2"]])
        await asyncio.sleep(0.45)
        self.assertEqual(self.session.counts["1"], 1)
        self.assertGreaterEqual(self.session.counts["2"], 10)

    async def test_later_groups_join_by_time_with_server_clock_offset(self):
        self.manager.clock_synced = True
        self.manager.server_offset_sec = -10
        self.respond = lambda cid, count: Response(self.session, code="1" if cid == "2" else "-1", msg="已入队" if cid == "2" else "繁忙")
        self.selected = lambda *args: [{"teachingClassID": "2"}] if self.session.counts["2"] else []
        start = time.monotonic()
        self.start([["1"], ["2"]], later_groups=["2"], later_delay_sec=0.2)
        await asyncio.sleep(0.12)
        self.assertGreater(self.session.counts["1"], 0)
        self.assertEqual(self.session.counts["2"], 0)
        await self.socket.until(lambda m: m.get("cid") == "2" and m.get("phase") == "实操成功", timeout=2)
        first = next(call[1] for call in self.session.calls if call[0] == "2")
        self.assertGreaterEqual(first - start, 0.19)

    async def test_together_mode_ignores_delay_and_unfinished_priority(self):
        self.respond = lambda cid, count: Response(self.session, delay=100)
        self.start([["1"], ["2"]], later_groups=["2"], later_delay_sec=60, later_start_mode="together")
        await asyncio.sleep(0.15)
        self.assertGreater(self.session.counts["1"], 0)
        self.assertGreater(self.session.counts["2"], 0)

    async def test_after_priority_waits_for_all_official_confirmations(self):
        confirm = False
        self.selected = lambda *args: (
            [{"teachingClassID": "1"}]
            + ([{"teachingClassID": "2"}] if confirm else [])
            + ([{"teachingClassID": "3"}] if self.session.counts["3"] else [])
        )
        task = self.start([["1"], ["2"], ["3"]], later_groups=["3"], later_delay_sec=0, later_start_mode="after_priority")
        await self.socket.until(lambda m: m.get("cid") == "2" and m.get("phase") == "已入队待核验")
        confirmed = lambda m: m.get("cid") == "1" and m.get("phase") == "实操成功"
        if not any(confirmed(m) for m in self.socket.messages):
            await self.socket.until(confirmed)
        await asyncio.sleep(0.15)
        self.assertEqual(self.session.counts["3"], 0)
        confirm = True
        await asyncio.wait_for(task, 3)
        self.assertGreater(self.session.counts["3"], 0)

    async def test_priority_or_delay_releases_early_when_priority_finishes(self):
        self.selected = lambda *args: [{"teachingClassID": cid} for cid in ("1", "2") if self.session.counts[cid]]
        await asyncio.wait_for(self.start(
            [["1"], ["2"]], later_groups=["2"], later_delay_sec=60, later_start_mode="priority_or_delay",
        ), 3)
        self.assertEqual(self.socket.messages[-1]["success_count"], 2)

    async def test_failed_priority_group_also_releases_later_courses(self):
        self.respond = lambda cid, count: Response(self.session, code="-1", msg="时间冲突") if cid == "1" else Response(self.session)
        self.selected = lambda *args: [{"teachingClassID": "2"}] if self.session.counts["2"] else []
        await asyncio.wait_for(self.start(
            [["1"], ["2"]], later_groups=["2"], later_start_mode="after_priority",
        ), 3)
        self.assertEqual(self.socket.messages[-1]["failed_count"], 1)
        self.assertEqual(self.socket.messages[-1]["success_count"], 1)

    async def test_no_priority_groups_start_without_waiting(self):
        self.selected = lambda *args: [{"teachingClassID": "1"}] if self.session.counts["1"] else []
        await asyncio.wait_for(self.start(
            [["1"]], later_groups=["1"], later_start_mode="after_priority",
        ), 2)
        self.assertEqual(self.session.counts["1"], 1)

    async def test_future_batch_does_not_block_open_batch(self):
        future = (datetime.now(jnu_auth.CN_TZ) + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        past = (datetime.now(jnu_auth.CN_TZ) - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        self.courses["2"]["batch_code"] = "B2"
        self.selected = lambda *args: [{"teachingClassID": "2"}]
        self.start([["1"], ["2"]], mode="live_arm", begin_times={"1": future, "2": past})
        await self.socket.until(lambda m: m.get("cid") == "2" and m.get("phase") == "实操成功", timeout=2)
        self.assertEqual(self.session.counts["1"], 0)

    async def test_single_course_starts_immediately_despite_later_flag(self):
        self.selected = lambda *args: [{"teachingClassID": "1"}] if self.session.counts["1"] else []
        await asyncio.wait_for(self.start(
            [["1"]], mode="live_single", later_groups=["1"], later_delay_sec=60,
        ), 2)
        self.assertEqual(self.session.counts["1"], 1)

    async def test_backup_waits_for_its_own_batch_opening(self):
        future = datetime.now(jnu_auth.CN_TZ) + timedelta(seconds=2)
        begin = future.strftime("%Y-%m-%d %H:%M:%S")
        self.courses["2"]["batch_code"] = "B2"
        self.respond = lambda cid, count: Response(self.session, code="-1", msg="人数已满") if cid == "1" else Response(self.session)
        self.selected = lambda a, bc, *args: [{"teachingClassID": "2"}] if bc == "B2" and self.session.counts["2"] else []
        wall_start, mono_start = time.time(), time.monotonic()
        task = self.start([["1", "2"]], mode="live_arm", begin_times={"2": begin}, pre_fire_sec=0)
        await self.socket.until(lambda m: m.get("cid") == "2" and m.get("phase") == "等待备选批次开抢")
        self.assertEqual(self.session.counts["2"], 0)
        await asyncio.wait_for(task, 4)
        first = next(call[1] for call in self.session.calls if call[0] == "2")
        self.assertGreaterEqual(first - mono_start, future.replace(microsecond=0).timestamp() - wall_start - 0.01)
        self.assertEqual(self.socket.messages[-1]["success_count"], 1)

    async def test_invalid_timing_fails_before_any_request(self):
        for options in (
            {"request_interval_ms": 0},
            {"timeout_sec": float("nan")},
            {"pre_fire_sec": -0.1},
            {"stagger_ms": -1},
            {"stagger_ms": 51},
            {"verify_delay_sec": -1},
            {"later_delay_sec": -1},
            {"later_start_mode": "unknown"},
        ):
            with self.assertRaises(ValueError):
                await self.start([["1"]], **options)
        self.assertEqual(self.session.calls, [])

    async def test_default_verify_delay_is_3s_and_silent_until_queued(self):
        self.assertEqual(engine.DEFAULT_VERIFY_DELAY_SEC, 3.0)
        queries = 0

        def selected(*args):
            nonlocal queries
            queries += 1
            return []

        self.selected = selected
        self.respond = lambda cid, count: Response(self.session, code="-1", msg="繁忙")
        self.start([["1"], ["2"]])
        await asyncio.sleep(0.25)
        self.assertGreater(self.session.counts["1"], 5)
        self.assertEqual(queries, 0)

    async def test_scheme_b_coalesces_burst_and_sleeps_between_waves(self):
        queries = 0

        def selected(*args):
            nonlocal queries
            queries += 1
            return [{"teachingClassID": cid} for cid in ("1", "2", "3") if self.session.counts[cid]]

        self.selected = selected
        task = self.start(
            [["1"], ["2"], ["3"]],
            later_groups=["3"],
            later_start_mode="after_priority",
            verify_delay_sec=0.12,
        )
        await asyncio.wait_for(task, 3)
        self.assertEqual(queries, 2)
        self.assertEqual(self.socket.messages[-1]["success_count"], 3)

    async def test_query_error_does_not_resume_verifying_course(self):
        queries = 0

        def selected(*args):
            nonlocal queries
            queries += 1
            if queries == 1:
                raise RuntimeError("HTTP 502")
            return [{"teachingClassID": "1"}]

        self.selected = selected
        task = self.start([["1"]], verify_delay_sec=0.08)
        await asyncio.wait_for(task, 3)
        self.assertEqual(queries, 2)
        self.assertEqual(self.session.counts["1"], 1)

    async def test_pre_fire_starts_early_while_later_delay_uses_official_start(self):
        future = datetime.now(jnu_auth.CN_TZ) + timedelta(seconds=2)
        begin = future.strftime("%Y-%m-%d %H:%M:%S")
        official_ts = future.replace(microsecond=0).timestamp()
        self.respond = lambda cid, count: Response(self.session, code="1" if cid == "2" else "2", msg="已入队" if cid == "2" else "不在选课时间")
        self.selected = lambda *args: [{"teachingClassID": "2"}] if self.session.counts["2"] else []
        wall_start, mono_start = time.time(), time.monotonic()
        self.start(
            [["1"], ["2"]],
            mode="live_arm",
            begin_times={"1": begin, "2": begin},
            pre_fire_sec=1.6,
            later_groups=["2"],
            later_start_mode="priority_or_delay",
            later_delay_sec=0.15,
            verify_delay_sec=0.08,
        )
        await self.socket.until(lambda m: m.get("cid") == "2" and m.get("phase") == "实操成功", timeout=4)
        first_p = next(call[1] for call in self.session.calls if call[0] == "1")
        first_l = next(call[1] for call in self.session.calls if call[0] == "2")
        official_mono = mono_start + (official_ts - wall_start)
        self.assertLess(first_p, official_mono - 0.1)
        self.assertGreaterEqual(first_l, official_mono + 0.12)

    async def test_stagger_spreads_many_groups_without_clumping(self):
        groups = [[str(i)] for i in range(1, 13)]
        self.selected = lambda *args: [{"teachingClassID": str(i)} for i in range(1, 13) if self.session.counts[str(i)]]
        task = self.start(groups, request_interval_ms=80, stagger_ms=5, verify_delay_sec=0.08)
        await asyncio.wait_for(task, 3)
        first_times = {cid: next(t for c, t, *_ in self.session.calls if c == cid) for cid in [str(i) for i in range(1, 13)]}
        # Group 12 should be noticeably staggered after group 1 (55ms apart), not clumped with group 11 at 50ms.
        self.assertGreaterEqual(first_times["12"] - first_times["1"], 0.04)

    async def test_zero_verify_delay_never_spin_loops(self):
        queries = 0

        def selected(*args):
            nonlocal queries
            queries += 1
            return [{"teachingClassID": "1"}] if self.session.counts["1"] >= 2 else []

        self.selected = selected
        task = self.start([["1"]], verify_delay_sec=0)
        await asyncio.wait_for(task, 2)
        self.assertLessEqual(queries, 4)
        self.assertEqual(self.socket.messages[-1]["success_count"], 1)

    async def test_404_and_non_login_html_never_refresh_auth_and_drop_connection(self):
        pages = [
            Response(self.session, status=404, text="<html><body>404 Not Found <a href='/login'>login</a></body></html>"),
            Response(self.session, status=502, text="<html>502 Bad Gateway</html>"),
            Response(self.session, status=200, text="<html><script>switch(x){case 1:break;}</script>busy</html>"),
            Response(self.session, code="1", msg="已入队"),
        ]
        self.respond = lambda cid, count: pages[min(count - 1, len(pages) - 1)]
        self.selected = lambda *args: [{"teachingClassID": "1"}] if self.session.counts["1"] >= 4 else []
        await asyncio.wait_for(self.start([["1"]]), 3)
        self.manager.refresh.assert_not_called()
        self.assertGreaterEqual(self.session.closed_responses, 3)
        self.assertEqual(self.socket.messages[-1]["success_count"], 1)

    async def test_real_cas_login_html_triggers_auth_refresh(self):
        new_auth = jnu_auth.AuthContext(cookie="c=2", token="new", student_code="test", source="cdp")

        def refresh(*args):
            self.manager.auth = new_auth
            return {"connected": True}

        self.manager.refresh.side_effect = refresh
        self.respond = lambda cid, count: (
            Response(self.session, status=200, text="<html><title>统一身份认证</title></html>")
            if self.manager.auth is self.auth
            else Response(self.session, code="1", msg="已入队")
        )
        self.selected = lambda *args: [{"teachingClassID": "1"}] if self.manager.auth is new_auth else []
        await asyncio.wait_for(self.start([["1"]]), 3)
        self.manager.refresh.assert_called_once()
        self.assertEqual(self.socket.messages[-1]["success_count"], 1)

    async def test_verify_error_backs_off_even_when_verify_delay_is_zero(self):
        queries = 0

        def selected(*args):
            nonlocal queries
            queries += 1
            if queries == 1:
                raise RuntimeError("HTTP 502")
            return [{"teachingClassID": "1"}]

        self.selected = selected
        t0 = time.monotonic()
        await asyncio.wait_for(self.start([["1"]], verify_delay_sec=0), 2)
        self.assertEqual(queries, 2)
        self.assertGreaterEqual(time.monotonic() - t0, 0.22)

    async def test_together_mode_staggers_priority_and_later_without_overlap(self):
        groups = [["1"], ["2"], ["3"], ["4"], ["5"], ["6"]]
        self.selected = lambda *args: [{"teachingClassID": str(i)} for i in range(1, 7) if self.session.counts[str(i)]]
        task = self.start(
            groups,
            later_groups=["4", "5", "6"],
            later_start_mode="together",
            request_interval_ms=150,
            stagger_ms=25,
            verify_delay_sec=0.08,
        )
        await asyncio.wait_for(task, 3)
        first_times = {cid: next(t for c, t, *_ in self.session.calls if c == cid) for cid in [str(i) for i in range(1, 7)]}
        # In together mode, group 6 gets slot 5 (125ms after group 1), not slot 2 or 0.
        self.assertGreaterEqual(first_times["6"] - first_times["1"], 0.10)
