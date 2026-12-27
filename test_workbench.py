import asyncio
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests
from aiohttp.test_utils import AioHTTPTestCase

import jnu_auth
import scanner
import snatcher
import workbench_server as wb


class _FakeAioResp:
    def __init__(self, status=200, text_body="", json_body=None):
        self.status = status
        self._text = json.dumps(json_body, ensure_ascii=False) if json_body is not None else text_body

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeReqResp:
    def __init__(self, status_code=200, text="", json_data=None, headers=None):
        self.status_code = status_code
        self._json_data = json_data
        self.text = json.dumps(json_data, ensure_ascii=False) if (json_data is not None and not text) else text
        self.headers = headers or {}

    def json(self):
        if self._json_data is not None:
            return self._json_data
        return json.loads(self.text)


class BackendUnitTests(unittest.TestCase):
    def test_classify_message_priority_and_exact_already(self):
        # P0 #1: 冲突 / 学分超限 / 人数已满 绝不能被裸匹配 "已选" 误判为 already
        self.assertEqual(snatcher.classify_message("-1", "与已选课程时间冲突", "sprint")[0], "hard_fail")
        self.assertEqual(snatcher.classify_message("-1", "已选学分超出上限", "sprint")[0], "hard_fail")
        self.assertEqual(snatcher.classify_message("-1", "已选人数已满", "sprint")[0], "full")
        self.assertEqual(snatcher.classify_message("-1", "已选人数已满", "leak")[0], "retry")
        # 精确的重复选课短语才判为 already（含实拍短语“存在选课结果”）
        for phrase in ("该课程已经存在选课结果中", "该课程已选", "您已选择该课程", "不能重复选课", "重复选课", "已经选过", "已选该课程"):
            self.assertEqual(snatcher.classify_message("-1", phrase, "sprint")[0], "already", phrase)

    def test_resolve_tasks_uses_catalog_campus(self):
        auth = jnu_auth.AuthContext(cookie="c=1", token="t1", student_code="2025000001", campus="2")
        stu = {"electiveBatchList": [{"code": "B1", "name": "正选", "typeCode": "02", "canSelect": "1", "beginTime": "2026-12-29 10:00:00"}]}
        catalog = {"courses": {"1001": {"batch_code": "B1", "batch_type": "02", "teaching_class_type": "FANKC", "campus": "4"}}}
        with patch.object(snatcher.cfg, "COURSE_LIST", [{"name": "跨校区课", "class_id": "1001"}]):
            groups, earliest = snatcher.resolve_tasks(auth, stu, catalog)
        self.assertEqual(earliest, "2026-12-29 10:00:00")
        self.assertEqual(groups[0].tasks[0].campus, "4")

    def test_mask_token_and_thread_local_session(self):
        self.assertEqual(snatcher._mask_token("abcdefghijklmnop"), "abcdef...mnop")
        self.assertEqual(snatcher._mask_token("short"), "***")
        s1 = jnu_auth._get_local_session()
        other = []

        def worker():
            other.append(jnu_auth._get_local_session())

        t = threading.Thread(target=worker)
        t.start()
        t.join()
        self.assertIsNot(s1, other[0])

    def test_parse_curl_cmd_and_curl_exe(self):
        cmd_curl = (
            'curl.exe ^"https://jwxk.jnu.edu.cn/xsxkapp/sys/xsxkapp/elective/programCourse.do^" ^\n'
            '  -H ^"cookie: JSESSIONID=abc123; route=xyz^" ^\n'
            '  -H ^"token: tok_99887766^" ^\n'
            '  --data-raw ^"querySetting=^%^7B^%^22data^%^22:^%^7B^%^22studentCode^%^22:^%^222025000001^%^22,^%^22campus^%^22:^%^222^%^22^%^7D^%^7D^"'
        )
        ctx = jnu_auth.parse_curl_text(cmd_curl)
        self.assertIsNotNone(ctx)
        assert ctx is not None
        self.assertEqual(ctx.cookie, "JSESSIONID=abc123; route=xyz")
        self.assertEqual(ctx.token, "tok_99887766")
        self.assertEqual(ctx.student_code, "2025000001")

    def test_verify_student_status_distinguishes_auth_fail_and_transient(self):
        auth = jnu_auth.AuthContext(cookie="c=1", token="t1", student_code="2025000001")
        with patch.object(jnu_auth.requests, "get", return_value=_FakeReqResp(status_code=502, text="<html>502 Bad Gateway</html>")):
            st, data, _ = jnu_auth.verify_student_status(auth)
            self.assertEqual(st, "transient")
            self.assertIsNone(data)
        with patch.object(jnu_auth.requests, "get", side_effect=requests.Timeout("timeout")):
            st, _, _ = jnu_auth.verify_student_status(auth)
            self.assertEqual(st, "transient")
        with patch.object(jnu_auth.requests, "get", return_value=_FakeReqResp(status_code=302, text="")):
            st, _, _ = jnu_auth.verify_student_status(auth)
            self.assertEqual(st, "auth_fail")
        with patch.object(jnu_auth.requests, "get", return_value=_FakeReqResp(status_code=200, text="<html>统一身份认证</html>")):
            st, _, _ = jnu_auth.verify_student_status(auth)
            self.assertEqual(st, "auth_fail")
        with patch.object(jnu_auth.requests, "get", return_value=_FakeReqResp(status_code=200, json_data={"code": "302", "msg": "登录失效"})):
            st, _, _ = jnu_auth.verify_student_status(auth)
            self.assertEqual(st, "auth_fail")

    def test_sync_server_time_offset_raises_when_all_samples_fail(self):
        auth = jnu_auth.AuthContext(cookie="c=1", token="t1", student_code="2025000001")
        with patch.object(jnu_auth.requests.Session, "get", side_effect=requests.ConnectionError("offline")):
            with self.assertRaises(RuntimeError):
                jnu_auth.sync_server_time_offset(auth, samples=3)

    def test_fetch_selected_courses_raises_on_failure(self):
        auth = jnu_auth.AuthContext(cookie="c=1", token="t1", student_code="2025000001")
        with patch.object(jnu_auth.requests, "get", return_value=_FakeReqResp(status_code=500, text="err")):
            with self.assertRaises(RuntimeError):
                jnu_auth.fetch_selected_courses(auth, "B1", "02")
        with patch.object(jnu_auth.requests, "get", return_value=_FakeReqResp(status_code=302, text="")):
            with self.assertRaises(RuntimeError):
                jnu_auth.fetch_selected_courses(auth, "B1", "02")

    def test_scanner_fallback_time_format_and_protection(self):
        # 统一备用时间格式，兼容 scheduler.js parseTime
        ts = scanner._parse_time_str({
            "teachingPlace": "",
            "teachingTimeList": [{"dayOfWeek": "1", "beginSection": "3", "endSection": "4", "weekName": "1-16周"}],
        })
        self.assertEqual(ts, "1-16周 星期一 第3节-第4节")

        with tempfile.TemporaryDirectory(dir=wb.ROOT) as td:
            root = Path(td)
            cat_path = root / "catalog.json"
            state_path = root / "state.json"
            cat_path.write_text(json.dumps({
                "updated_at": "old",
                "student": {"code": "2025000001"},
                "batches": [],
                "courses": {
                    "keep_ref": {"class_id": "keep_ref", "course_name": "已排课", "teaching_class_type": "FANKC"},
                    "keep_qx": {"class_id": "keep_qx", "course_name": "全校课", "teaching_class_type": "QXKC"},
                    "keep_type": {"class_id": "keep_type", "course_name": "核心课", "teaching_class_type": "FANKC"},
                },
            }), encoding="utf-8")
            state_path.write_text(json.dumps({
                "version": 1, "active": 0, "plans": [{"name": "p", "groups": [["keep_ref"]]}], "fixed": [], "radar": [],
            }), encoding="utf-8")

            auth = jnu_auth.AuthContext(cookie="c=1", token="t1", student_code="2025000001", student_name="测试", campus="2")
            stu = {"campusName": "番禺", "collegeName": "信息", "electiveBatchList": [{
                "code": "B1", "name": "正选", "typeCode": "02", "typeName": "正选",
                "beginTime": "2026-12-29 10:00:00", "endTime": "", "canSelect": "1",
                "displayFANKC": "1", "displayTJKC": "1", "displayTYKC": "1", "displayALLKC": "1",
            }]}

            # 1) 分页中途报错时中止，不覆盖旧目录
            def fail_post(*args, **kwargs):
                return _FakeReqResp(status_code=500, text="server error")

            with patch.object(scanner.requests.Session, "post", side_effect=fail_post):
                with self.assertRaises(RuntimeError):
                    scanner.scan_all(auth=auth, student_data=stu, catalog_path=str(cat_path), state_path=str(state_path))
            self.assertEqual(json.loads(cat_path.read_text("utf-8"))["updated_at"], "old")

            # 2) 常规抓课保留状态引用的 keep_ref 和未扫描类型的 keep_qx
            def ok_post(url, data=None, **kwargs):
                qs = json.loads(data["querySetting"])["data"]
                tct = qs["teachingClassType"]
                if tct == "FANKC":
                    return _FakeReqResp(200, json_data={"code": "1", "totalCount": 1, "dataList": [
                        {"teachingClassID": "new_1", "courseName": "新课", "teacherName": "李老师", "credit": "2", "teachingPlace": "1-16周 星期一 第1节-第2节"}
                    ]})
                return _FakeReqResp(200, json_data={"code": "1", "totalCount": 0, "dataList": []})

            with patch.object(scanner.requests.Session, "post", side_effect=ok_post):
                scanner.scan_all(auth=auth, student_data=stu, include_qxkc=False, catalog_path=str(cat_path), state_path=str(state_path))
            saved = json.loads(cat_path.read_text("utf-8"))["courses"]
            self.assertIn("new_1", saved)
            self.assertIn("keep_ref", saved)
            self.assertIn("keep_qx", saved)

            # 3) 关键字搜索覆盖 TJKC / TYKC，且 QXKC 不会把已有 FANKC 降级覆盖
            seen_types = []

            def kw_post(url, data=None, **kwargs):
                tct = json.loads(data["querySetting"])["data"]["teachingClassType"]
                seen_types.append(tct)
                if tct == "QXKC":
                    return _FakeReqResp(200, json_data={"code": "1", "totalCount": 1, "dataList": [
                        {"teachingClassID": "keep_type", "courseName": "核心课", "teacherName": "王老师", "credit": "3", "teachingPlace": "1-16周 星期二 第3节-第4节"}
                    ]})
                return _FakeReqResp(200, json_data={"code": "1", "totalCount": 0, "dataList": []})

            # 重新放入 keep_type 到目录中验证 QXKC 保护
            cur = json.loads(cat_path.read_text("utf-8"))
            cur["courses"]["keep_type"] = {"class_id": "keep_type", "course_name": "核心课", "teaching_class_type": "FANKC"}
            cat_path.write_text(json.dumps(cur), encoding="utf-8")

            with patch.object(scanner.requests.Session, "post", side_effect=kw_post):
                scanner.scan_all(auth=auth, student_data=stu, keyword="核心", catalog_path=str(cat_path), state_path=str(state_path))
            self.assertIn("TJKC", seen_types)
            self.assertIn("TYKC", seen_types)
            saved2 = json.loads(cat_path.read_text("utf-8"))["courses"]
            self.assertEqual(saved2["keep_type"]["teaching_class_type"], "FANKC")

    def test_import_curl_validates_before_overwriting_file(self):
        with tempfile.TemporaryDirectory(dir=wb.ROOT) as td:
            curl_path = Path(td) / "curl_input.txt"
            curl_path.write_text("ORIGINAL_VALID_CURL", encoding="utf-8")
            mgr = wb.AuthManager(curl_path=curl_path)
            mgr.auth = jnu_auth.AuthContext(cookie="old=1", token="oldtok", student_code="2025000001", source="curl")
            mgr.student_data = {"code": "2025000001", "name": "原账号", "electiveBatchList": []}

            # 无效 cURL 绝不覆盖原文件、绝不清空内存登录态
            res = mgr.import_curl("not a curl command")
            self.assertFalse(res["import_ok"])
            self.assertTrue(res["connected"])
            self.assertEqual(curl_path.read_text("utf-8"), "ORIGINAL_VALID_CURL")

    def test_auth_manager_preserves_memory_auth_on_transient_or_closed_cdp(self):
        with tempfile.TemporaryDirectory(dir=wb.ROOT) as td:
            mgr = wb.AuthManager(curl_path=Path(td) / "missing.txt")
            mgr.auth = jnu_auth.AuthContext(cookie="c=1", token="tok123", student_code="2025000001", source="curl")
            mgr.student_data = {"code": "2025000001", "name": "测试", "electiveBatchList": []}
            with patch.object(jnu_auth, "is_cdp_available", return_value=False), \
                 patch.object(jnu_auth, "verify_student_status", return_value=("transient", None, "HTTP 502")):
                st = mgr.refresh(source="auto")
            self.assertTrue(st["connected"])
            self.assertIsNotNone(mgr.auth)


class WorkbenchTests(AioHTTPTestCase):
    async def get_application(self):
        tmp = tempfile.TemporaryDirectory(dir=wb.ROOT)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.catalog_path = self.root / "mock.json"
        self.state_path = self.root / "state.json"
        self.catalog_path.write_text(json.dumps(dict(batches=[], updated_at="test", courses={
            "1": {"class_id": "1", "course_name": "课A", "selected": "4", "capacity": "4", "batch_code": "B1", "batch_type": "02", "teaching_class_type": "FANKC", "campus": "2"},
            "2": {"class_id": "2", "course_name": "课B", "selected": "1", "capacity": "4", "batch_code": "B2", "batch_type": "02", "teaching_class_type": "FANKC", "campus": "2"},
            "3": {"class_id": "3", "course_name": "课C", "selected": "1", "capacity": "4", "batch_code": "B1", "batch_type": "02", "teaching_class_type": "FANKC", "campus": "2"},
        })), encoding="utf-8")
        return wb.create_app(self.state_path, self.catalog_path, self.root / "curl.txt")

    def _headers(self):
        origin = str(self.client.make_url("/")).rstrip("/")
        return {"Origin": origin}

    async def test_assets(self):
        for name in ["", *wb.ASSETS]:
            async with self.client.get("/" + name) as response:
                self.assertEqual(response.status, 200, name)
                self.assertTrue(await response.read())
        self.assertEqual((await self.client.get("/README.txt")).status, 404)

    async def test_catalog_clock_and_time_sync(self):
        data = await (await self.client.get("/api/catalog")).json()
        self.assertNotIn("student", data)
        self.assertEqual(len(data["courses"]), 3)
        self.assertIsInstance((await (await self.client.get("/api/clock")).json())["now"], int)

        with patch.object(wb.jnu_auth, "sync_server_time_offset", return_value=(0.125, 24.5)):
            r = await self.client.post("/api/time/sync", json={}, headers=self._headers())
            self.assertEqual(r.status, 200)
            body = await r.json()
            self.assertTrue(body["ok"])
            self.assertTrue(body["clock_synced"])
            self.assertEqual(body["server_offset_ms"], 125)

        with patch.object(wb.jnu_auth, "sync_server_time_offset", side_effect=RuntimeError("offline")):
            r2 = await self.client.post("/api/time/sync", json={}, headers=self._headers())
            body2 = await r2.json()
            self.assertFalse(body2["ok"])
            self.assertFalse(body2["clock_synced"])

    async def test_state_and_merged_extra_rehearsal(self):
        headers = self._headers()
        state = {
            "version": 1, "active": 0,
            "plans": [{"name": "test", "groups": [["1", "2"]]}],
            "extra": {"999": {"class_id": "999", "selected": "0", "capacity": "10", "course_name": "合并课"}},
        }
        self.assertIsNone(await (await self.client.get("/api/state")).json())
        self.assertEqual((await self.client.put("/api/state", json=state, headers=headers)).status, 200)
        self.assertEqual((await self.client.put("/api/state", json={}, headers=headers)).status, 400)
        self.assertEqual((await self.client.put("/api/state", json=state, headers={"Origin": "https://example.org"})).status, 403)
        self.assertEqual(await (await self.client.get("/api/state")).json(), state)

        # P1 #8: 合并目录 s.extra 中的班号 999 可正常参与彩排
        async with self.client.ws_connect("/ws") as ws:
            await ws.send_json({"type": "rehearse", "groups": [["999"]], "dry_run": True, "delay": 50})
            ev1 = await ws.receive_json(timeout=2)
            ev2 = await ws.receive_json(timeout=2)
            ev3 = await ws.receive_json(timeout=2)
            self.assertEqual([ev1["phase"], ev2["phase"], ev3["type"]], ["模拟入队", "模拟确认", "done"])

    async def test_rehearsal(self):
        async with self.client.ws_connect("/ws") as ws:
            msg = {"type": "rehearse", "groups": [["1", "2"]], "dry_run": False, "delay": 50}
            await ws.send_json(msg)
            self.assertEqual((await ws.receive_json(timeout=2))["type"], "error")
            await ws.send_json(dict(msg, dry_run=True))
            events = [await ws.receive_json(timeout=2) for _ in range(5)]
            self.assertEqual([m.get("phase") for m in events], ["模拟入队", "满员，切换备选", "模拟入队", "模拟确认", None])
            self.assertEqual(events[3]["rank"], 2)
            self.assertEqual(events[4]["type"], "done")
            await ws.send_json(dict(msg, dry_run=True, delay=1000))
            await ws.receive_json(timeout=2)
            await ws.send_json({"type": "stop"})
            self.assertEqual((await ws.receive_json(timeout=2))["type"], "stopped")
            # Real live snatch must reject without explicit confirm_live=True
            await ws.send_json({"type": "snatch", "groups": [["1"]], "confirm_live": False})
            self.assertEqual((await ws.receive_json(timeout=2))["type"], "error")

    async def test_auth_and_diagnostics_routes(self):
        headers = self._headers()
        with patch.object(wb.jnu_auth, "list_cdp_tabs", return_value=(None, [])):
            st = await (await self.client.get("/api/auth/status")).json()
            self.assertIn("connected", st)
            self.assertIn("cdp_open", st)
        with patch.object(wb.AuthManager, "import_curl", return_value={"connected": False, "source": "none", "error": "mock"}):
            res = await (await self.client.post("/api/auth/import-curl", json={"curl_text": ""}, headers=headers)).json()
            self.assertFalse(res["connected"])
        with patch.object(wb.AuthManager, "run_diagnostics", return_value={"checked_at": "12:00:00", "all_ok": True, "checks": []}):
            res = await (await self.client.post("/api/diagnostics", json={}, headers=headers)).json()
            self.assertTrue(res["all_ok"])

    async def test_cloud_scan_reuses_memory_auth_without_launching_browser(self):
        headers = self._headers()
        fake_auth = wb.jnu_auth.AuthContext(
            cookie="JSESSIONID=test", token="tok-123", student_code="2025000000",
            student_name="测试同学", campus="2", source="cdp",
        )
        fake_stu = {"code": "2025000000", "name": "测试同学", "electiveBatchList": []}

        def fake_refresh(mgr, source="auto", cdp_port=None, reload_tab=False):
            mgr.auth = fake_auth
            mgr.student_data = fake_stu
            return {"connected": True, "source": "cdp", "error": ""}

        captured = {}

        def fake_scan_all(src, cdp_port, include_qxkc, keyword, all_campus, auth=None, student_data=None, catalog_path=None, state_path=None):
            captured["auth"] = auth
            captured["student_data"] = student_data
            captured["catalog_path"] = catalog_path
            captured["state_path"] = state_path
            return {}, []

        with patch.object(wb.AuthManager, "refresh", fake_refresh), \
             patch.object(wb.scanner, "scan_all", fake_scan_all), \
             patch.object(wb.jnu_auth, "launch_debug_browser") as mock_launch:
            resp = await self.client.post("/api/cloud/scan", json={"keyword": "python"}, headers=headers)
            self.assertEqual(resp.status, 200)
            data = await resp.json()
            self.assertTrue(data["ok"])
            self.assertIs(captured["auth"], fake_auth)
            self.assertIs(captured["student_data"], fake_stu)
            self.assertEqual(captured["catalog_path"], str(self.catalog_path))
            mock_launch.assert_not_called()

    async def test_cloud_capacities_zero_selected_and_auth_expired(self):
        headers = self._headers()
        fake_auth = wb.jnu_auth.AuthContext(cookie="c=1", token="t1", student_code="2025000000", source="cdp")
        fake_stu = {"code": "2025000000", "electiveBatchList": []}

        def fake_refresh(mgr, source="auto", cdp_port=None, reload_tab=False):
            mgr.auth = fake_auth
            mgr.student_data = fake_stu
            return {"connected": True, "source": "cdp", "error": ""}

        # 1) 保留 0 人已选
        class FakeSessZero:
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
            def get(self, *a, **kw):
                return _FakeAioResp(200, json_body={"code": "1", "data": {"numberOfSelected": 0, "classCapacity": 40}})

        with patch.object(wb.AuthManager, "refresh", fake_refresh), \
             patch.object(wb.aiohttp, "ClientSession", return_value=FakeSessZero()):
            r = await self.client.post("/api/cloud/capacities", json={"class_ids": ["1"]}, headers=headers)
            body = await r.json()
            self.assertTrue(body["ok"])
            self.assertEqual(body["capacities"]["1"]["selected"], 0)
            self.assertEqual(body["capacities"]["1"]["capacity"], 40)
            self.assertFalse(body["capacities"]["1"]["is_full"])

        # 2) 302 登录失效显式返回 auth_expired
        class FakeSess302:
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
            def get(self, *a, **kw):
                return _FakeAioResp(302, text_body="")

        with patch.object(wb.AuthManager, "refresh", fake_refresh), \
             patch.object(wb.aiohttp, "ClientSession", return_value=FakeSess302()):
            r = await self.client.post("/api/cloud/capacities", json={"class_ids": ["1"]}, headers=headers)
            body = await r.json()
            self.assertFalse(body["ok"])
            self.assertTrue(body["auth_expired"])

    async def test_cloud_selected_error_does_not_return_empty_ok(self):
        headers = self._headers()
        fake_auth = wb.jnu_auth.AuthContext(cookie="c=1", token="t1", student_code="2025000000", source="cdp")
        fake_stu = {"code": "2025000000", "electiveBatchList": [{"code": "B1", "typeCode": "02", "canSelect": "1"}]}

        def fake_refresh(mgr, source="auto", cdp_port=None, reload_tab=False):
            mgr.auth = fake_auth
            mgr.student_data = fake_stu
            return {"connected": True, "source": "cdp", "error": ""}

        with patch.object(wb.AuthManager, "refresh", fake_refresh), \
             patch.object(wb.jnu_auth, "fetch_selected_courses", side_effect=RuntimeError("网络异常")):
            r = await self.client.post("/api/cloud/selected", json={}, headers=headers)
            self.assertEqual(r.status, 502)

        with patch.object(wb.AuthManager, "refresh", fake_refresh), \
             patch.object(wb.jnu_auth, "fetch_selected_courses", return_value=[{"teachingClassID": "1"}, {"teachingClassID": "8888", "courseName": "未收录课"}]):
            r = await self.client.post("/api/cloud/selected", json={}, headers=headers)
            self.assertEqual(r.status, 200)
            body = await r.json()
            self.assertEqual(body["class_ids"], ["1", "8888"])
            self.assertEqual(len(body["missing_items"]), 1)
            self.assertEqual(body["missing_items"][0]["class_id"], "8888")

    async def test_live_snatch_probe_retry_multibatch_and_global_mutex(self):
        fake_auth = wb.jnu_auth.AuthContext(cookie="c=1", token="t1", student_code="2025000000", source="cdp")
        fake_stu = {"code": "2025000000", "electiveBatchList": []}

        def fake_refresh(mgr, source="auto", cdp_port=None, reload_tab=False):
            mgr.auth = fake_auth
            mgr.student_data = fake_stu
            return {"connected": True, "source": "cdp", "error": ""}

        # 模拟：批次 B1(cid=1) 第1次 502 HTML(探路重试，不破闸)，随后 5 次 not_open 触发延后；
        # 批次 B2(cid=2) 正常入队(code=1)，studentstatus 第1次 502 HTML(不误判 auth_fail)，第2次成功(code=1)，并带 testTeachingClassID
        state_cnt = {"b1_calls": 0, "status_calls": 0, "posted_forms": []}

        class FakeLiveSession:
            def __init__(self, *a, **kw): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False

            def post(self, url, data=None, **kw):
                if url == wb.VOLUNTEER_URL:
                    state_cnt["posted_forms"].append(json.loads(data["addParam"])["data"])
                    cid = state_cnt["posted_forms"][-1]["teachingClassId"]
                    if cid == "1":
                        state_cnt["b1_calls"] += 1
                        if state_cnt["b1_calls"] == 1:
                            return _FakeAioResp(502, text_body="<html>502 Bad Gateway</html>")
                        return _FakeAioResp(200, json_body={"code": "2", "msg": "未开始"})
                    return _FakeAioResp(200, json_body={"code": "1", "msg": "已入队"})
                if url == wb.STATUS_URL:
                    state_cnt["status_calls"] += 1
                    if state_cnt["status_calls"] == 1:
                        return _FakeAioResp(502, text_body="<html>502 Busy</html>")
                    return _FakeAioResp(200, json_body={"code": "1", "msg": "选课成功"})
                return _FakeAioResp(200, json_body={"code": "1"})

        with patch.object(wb.AuthManager, "refresh", fake_refresh), \
             patch.object(wb.aiohttp, "ClientSession", FakeLiveSession):
            async with self.client.ws_connect("/ws") as ws:
                await ws.send_json({
                    "type": "snatch",
                    "confirm_live": True,
                    "groups": [["1"], ["2"]],
                    "options": {
                        "mode": "live_arm",
                        "begin_time": "",
                        "pre_probe_ms": 50,
                        "poll_ms": 30,
                        "max_not_open_probes": 5,
                        "strict_verify": True,
                        "test_class_ids": {"2": "T_EXP_2"},
                    },
                })
                events = []
                while True:
                    m = await ws.receive_json(timeout=5)
                    events.append(m)
                    if m.get("type") == "done":
                        break

        phases = [e.get("phase") for e in events if e.get("type") == "step"]
        self.assertTrue(any(p and p.startswith("探路重试") for p in phases), phases)
        self.assertIn("批次未开放", phases)
        self.assertIn("实操成功 ✓", phases)
        b2_forms = [f for f in state_cnt["posted_forms"] if f["teachingClassId"] == "2"]
        self.assertTrue(b2_forms)
        self.assertEqual(b2_forms[0]["operationType"], "1")
        self.assertEqual(b2_forms[0]["testTeachingClassID"], "T_EXP_2")

        # P1 #12: 全局单实例互斥锁测试（两路 WebSocket 同时发起实操，第二路必须被拒绝）
        gate_ev = asyncio.Event()

        async def slow_snatch(ws, *a, **kw):
            await ws.send_json({"type": "log", "text": "running"})
            await gate_ev.wait()

        with patch.object(wb, "run_live_snatch", slow_snatch):
            async with self.client.ws_connect("/ws") as ws1, self.client.ws_connect("/ws") as ws2:
                await ws1.send_json({"type": "snatch", "confirm_live": True, "groups": [["1"]]})
                log1 = await ws1.receive_json(timeout=2)
                self.assertEqual(log1["type"], "log")
                await ws2.send_json({"type": "snatch", "confirm_live": True, "groups": [["2"]]})
                err2 = await ws2.receive_json(timeout=2)
                self.assertEqual(err2["type"], "error")
                self.assertIn("互斥", err2["message"])
                gate_ev.set()

    async def test_two_wave_reconciliation_with_retry_and_p2_fallback(self):
        """两波流测试：Wave 1 不阻塞 studentstatus.do；Wave 2 遇 500 重试且复查漏单后自动切 P2 补抢。"""
        fake_auth = wb.jnu_auth.AuthContext(cookie="c=1", token="t1", student_code="2025000000", source="cdp")
        fake_stu = {"code": "2025000000", "electiveBatchList": [{"code": "B1", "typeCode": "02", "canSelect": "1"}]}

        def fake_refresh(mgr, source="auto", cdp_port=None, reload_tab=False):
            mgr.auth = fake_auth
            mgr.student_data = fake_stu
            return {"connected": True, "source": "cdp", "error": "", "token_preview": "t1"}

        calls = {"vol": [], "status": 0, "fetch": 0}

        class FakeTwoWaveSession:
            def __init__(self, *a, **kw): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False

            def post(self, url, data=None, **kw):
                if url == wb.STATUS_URL:
                    calls["status"] += 1
                    return _FakeAioResp(200, json_body={"code": "1", "msg": "ok"})
                cid = json.loads(data["addParam"])["data"]["teachingClassId"]
                calls["vol"].append(cid)
                return _FakeAioResp(200, json_body={"code": "1", "msg": "添加选课成功"})

        def fake_fetch_selected(auth, bc, bt="02"):
            calls["fetch"] += 1
            if calls["fetch"] == 1:
                raise RuntimeError("HTTP 500 源站抖动")
            if "2" in calls["vol"]:
                return [{"teachingClassID": "3"}, {"teachingClassID": "2"}]
            # 模拟 cid=1 入队后实际满员未落袋，cid=3 正常落袋
            return [{"teachingClassID": "3"}]

        with patch.object(wb.AuthManager, "refresh", fake_refresh), \
             patch.object(wb.aiohttp, "ClientSession", FakeTwoWaveSession), \
             patch.object(wb.jnu_auth, "fetch_selected_courses", side_effect=fake_fetch_selected):
            async with self.client.ws_connect("/ws") as ws:
                await ws.send_json({
                    "type": "snatch",
                    "confirm_live": True,
                    "groups": [["1", "2"], ["3"]],
                    "options": {
                        "mode": "live_now",
                        "window_size": 3,
                        "hedge_count": 1,
                        "strict_verify": False,
                        "reconcile_wait_ms": 10,
                        "reconcile_recheck_ms": 10,
                        "stagger_ms": 0,
                    },
                })
                events = []
                while True:
                    m = await ws.receive_json(timeout=5)
                    events.append(m)
                    if m.get("type") == "done":
                        break

        self.assertEqual(calls["status"], 0, "两波流 Wave 1 不应阻塞调用 studentstatus.do")
        self.assertIn("2", calls["vol"], "Wave 2 复核未落袋后应自动激活 P2(cid=2) 补抢")
        ok_cids = {e["cid"] for e in events if e.get("type") == "step" and e.get("phase") == "实操成功 ✓"}
        self.assertEqual(ok_cids, {"3", "2"})

    async def test_5xx_storm_never_depletes_max_rounds_or_triggers_auth_fail_and_rotates_conn(self):
        """5xx 三铁律测试：HTTP 500 含 login/cas 字样绝不误判掉线、不耗 max_rounds=2、连 3 次 5xx 带 Connection: close。"""
        fake_auth = wb.jnu_auth.AuthContext(cookie="c=1", token="t1", student_code="2025000000", source="cdp")
        fake_stu = {"code": "2025000000", "electiveBatchList": []}

        def fake_refresh(mgr, source="auto", cdp_port=None, reload_tab=False):
            mgr.auth = fake_auth
            mgr.student_data = fake_stu
            return {"connected": True, "source": "cdp", "error": "", "token_preview": "t1"}

        seen_headers = []

        class FakeStormSession:
            def __init__(self, *a, **kw): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False

            def post(self, url, data=None, headers=None, **kw):
                seen_headers.append(dict(headers or {}))
                if len(seen_headers) <= 5:
                    # 刻意在 500 页面中混入 login/cas 文本，验证先拦截 >=500 不误判 auth_fail
                    return _FakeAioResp(500, text_body="<html><title>500 源站内部错误</title><!-- cas login --></html>")
                return _FakeAioResp(200, json_body={"code": "1", "msg": "添加选课成功"})

        with patch.object(wb.AuthManager, "refresh", fake_refresh), \
             patch.object(wb.aiohttp, "ClientSession", FakeStormSession), \
             patch.object(wb.jnu_auth, "fetch_selected_courses", return_value=[{"teachingClassID": "1"}]):
            async with self.client.ws_connect("/ws") as ws:
                await ws.send_json({
                    "type": "snatch",
                    "confirm_live": True,
                    "groups": [["1"]],
                    "options": {
                        "mode": "live_now",
                        "window_size": 1,
                        "hedge_count": 1,
                        "max_rounds": 2,
                        "retry_ms": 20,
                        "reconcile_wait_ms": 10,
                    },
                })
                events = []
                while True:
                    m = await ws.receive_json(timeout=5)
                    events.append(m)
                    if m.get("type") == "done":
                        break

        self.assertEqual(len(seen_headers), 6)
        self.assertEqual(seen_headers[3].get("Connection"), "close", "连续 3 次 5xx 后第 4 包应带 Connection: close")
        done_ev = [e for e in events if e.get("type") == "done"][-1]
        self.assertEqual(done_ev["overload_count"], 5)
        self.assertTrue(any(e.get("phase") == "实操成功 ✓" for e in events if e.get("type") == "step"))

    async def test_hedged_probes_race_and_rolling_window_cap(self):
        """对冲竞速 + 滚动窗口上限测试：慢包不拖慢快包，同时并发窗口严格不超 window_size。"""
        fake_auth = wb.jnu_auth.AuthContext(cookie="c=1", token="t1", student_code="2025000000", source="cdp")
        fake_stu = {"code": "2025000000", "electiveBatchList": []}

        def fake_refresh(mgr, source="auto", cdp_port=None, reload_tab=False):
            mgr.auth = fake_auth
            mgr.student_data = fake_stu
            return {"connected": True, "source": "cdp", "error": "", "token_preview": "t1"}

        # 1) 对冲竞速：第1包慢 1.5s，第2包 500，第3包立刻返回 code=1 -> 应 <0.5s 完成
        probe_n = {"n": 0}

        class _SlowResp:
            def __init__(self, delay, resp):
                self._delay = delay
                self._resp = resp

            async def __aenter__(self):
                if self._delay:
                    await asyncio.sleep(self._delay)
                return self._resp

            async def __aexit__(self, *a):
                return False

        class FakeHedgeSession:
            def __init__(self, *a, **kw): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False

            def post(self, url, data=None, **kw):
                probe_n["n"] += 1
                if probe_n["n"] == 1:
                    return _SlowResp(1.5, _FakeAioResp(200, json_body={"code": "1", "msg": "慢包"}))
                if probe_n["n"] == 2:
                    return _FakeAioResp(500, text_body="<html>500</html>")
                return _FakeAioResp(200, json_body={"code": "1", "msg": "快包穿透"})

        t0 = asyncio.get_running_loop().time()
        with patch.object(wb.AuthManager, "refresh", fake_refresh), \
             patch.object(wb.aiohttp, "ClientSession", FakeHedgeSession), \
             patch.object(wb.jnu_auth, "fetch_selected_courses", return_value=[{"teachingClassID": "1"}]):
            async with self.client.ws_connect("/ws") as ws:
                await ws.send_json({
                    "type": "snatch",
                    "confirm_live": True,
                    "groups": [["1"]],
                    "options": {
                        "mode": "live_now",
                        "window_size": 1,
                        "hedge_count": 3,
                        "stagger_ms": 15,
                        "reconcile_wait_ms": 10,
                    },
                })
                while True:
                    m = await ws.receive_json(timeout=5)
                    if m.get("type") == "done":
                        break
        elapsed = asyncio.get_running_loop().time() - t0
        self.assertLess(elapsed, 0.7, f"对冲应立刻采纳快包并取消慢包，实际耗时 {elapsed:.2f}s")

        # 2) 滚动窗口上限：window_size=2 跑 3 门课，同时在途绝不超 2，且峰值确实达到 2
        tracker = {"cur": 0, "peak": 0}

        class _TrackedResp:
            async def __aenter__(self):
                tracker["cur"] += 1
                tracker["peak"] = max(tracker["peak"], tracker["cur"])
                await asyncio.sleep(0.05)
                return _FakeAioResp(200, json_body={"code": "1", "msg": "添加选课成功"})

            async def __aexit__(self, *a):
                tracker["cur"] -= 1
                return False

        class FakeWindowSession:
            def __init__(self, *a, **kw): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False

            def post(self, url, data=None, **kw):
                return _TrackedResp()

        with patch.object(wb.AuthManager, "refresh", fake_refresh), \
             patch.object(wb.aiohttp, "ClientSession", FakeWindowSession), \
             patch.object(wb.jnu_auth, "fetch_selected_courses", return_value=[{"teachingClassID": "1"}, {"teachingClassID": "2"}, {"teachingClassID": "3"}]):
            async with self.client.ws_connect("/ws") as ws:
                await ws.send_json({
                    "type": "snatch",
                    "confirm_live": True,
                    "groups": [["1"], ["2"], ["3"]],
                    "options": {
                        "mode": "live_now",
                        "window_size": 2,
                        "hedge_count": 1,
                        "stagger_ms": 0,
                        "reconcile_wait_ms": 10,
                    },
                })
                while True:
                    m = await ws.receive_json(timeout=5)
                    if m.get("type") == "done":
                        break
        self.assertEqual(tracker["peak"], 2)

    async def test_hot_refresh_failure_emits_error_and_null_options_safe(self):
        """回归测试：并发 302 热刷新失败绝不误返 True 且必须发 error 终止；null 选项值不会炸死任务。"""
        fake_auth = wb.jnu_auth.AuthContext(cookie="c=1", token="t1", student_code="2025000000", source="cdp")
        fake_stu = {"code": "2025000000", "electiveBatchList": []}
        refresh_calls = {"n": 0}

        def fake_refresh(mgr, source="auto", cdp_port=None, reload_tab=False):
            refresh_calls["n"] += 1
            if refresh_calls["n"] == 1:
                # 首次启动时假装已认证
                mgr.auth = fake_auth
                mgr.student_data = fake_stu
                return {"connected": True, "source": "cdp", "error": "", "token_preview": "t1"}
            # 热刷新失败但旧 auth 仍留在内存中 -> 绝不能被后续并发 worker 误判为恢复成功
            return {"connected": False, "source": "cdp", "error": "CDP 已过期"}

        class Fake302Session:
            def __init__(self, *a, **kw): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False

            def post(self, url, data=None, **kw):
                return _FakeAioResp(302, text_body="<html>cas login</html>")

        with patch.object(wb.AuthManager, "refresh", fake_refresh), \
             patch.object(wb.aiohttp, "ClientSession", Fake302Session):
            async with self.client.ws_connect("/ws") as ws:
                await ws.send_json({
                    "type": "snatch",
                    "confirm_live": True,
                    "groups": [["1"], ["2"]],
                    "options": {
                        "mode": "live_now",
                        "window_size": None,
                        "timeout_sec": "",
                        "stagger_ms": 0,
                    },
                })
                events = []
                while True:
                    m = await ws.receive_json(timeout=5)
                    events.append(m)
                    if m.get("type") in ("done", "error"):
                        break

        self.assertEqual(events[-1]["type"], "error")
        self.assertIn("失效", events[-1]["message"])
        # 首次启动认证 1 次 + 并发 302 仅触发 1 次热刷新（冷却期内直接复用失败结果）
        self.assertEqual(refresh_calls["n"], 2)

    async def test_launch(self):
        with wb.bind(0) as first:
            first.listen()
            port = first.getsockname()[1]
            with wb.bind(port) as second:
                self.assertGreater(second.getsockname()[1], port)
        with patch.object(wb.subprocess, "Popen") as popen, patch.object(wb, "browsers", return_value=["chrome.exe"]):
            wb.launch("http://127.0.0.1:8765/")
            argv = popen.call_args.args[0]
            self.assertIn("--app=http://127.0.0.1:8765/", argv)
            self.assertIn("--window-size=1440,900", argv)
            self.assertTrue(argv[-1].endswith(".ui_app_profile"))


if __name__ == "__main__":
    unittest.main()
