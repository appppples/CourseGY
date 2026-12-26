import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import AioHTTPTestCase

import workbench_server as wb


class WorkbenchTests(AioHTTPTestCase):
    async def get_application(self):
        tmp = tempfile.TemporaryDirectory(dir=wb.ROOT)
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        catalog = root / "mock.json"
        catalog.write_text(json.dumps(dict(batches=[], updated_at="test", courses={
            "1": {"selected": "4", "capacity": "4"},
            "2": {"selected": "1", "capacity": "4"},
        })), encoding="utf-8")
        return wb.create_app(root / "state.json", catalog)

    async def test_assets(self):
        for name in ["", *wb.ASSETS]:
            async with self.client.get("/" + name) as response:
                self.assertEqual(response.status, 200, name)
                self.assertTrue(await response.read())
        self.assertEqual((await self.client.get("/README.txt")).status, 404)

    async def test_catalog_clock(self):
        data = await (await self.client.get("/api/catalog")).json()
        self.assertNotIn("student", data)
        self.assertEqual(len(data["courses"]), 2)
        self.assertIsInstance((await (await self.client.get("/api/clock")).json())["now"], int)

    async def test_state(self):
        origin = str(self.client.make_url("/")).rstrip("/")
        headers = {"Origin": origin}
        state = {"version": 1, "active": 0, "plans": [{"name": "test", "groups": [["1", "2"]]}]}
        self.assertIsNone(await (await self.client.get("/api/state")).json())
        self.assertEqual((await self.client.put("/api/state", json=state, headers=headers)).status, 200)
        self.assertEqual((await self.client.put("/api/state", json={}, headers=headers)).status, 400)
        self.assertEqual((await self.client.put("/api/state", json=state, headers={"Origin": "https://example.org"})).status, 403)
        self.assertEqual(await (await self.client.get("/api/state")).json(), state)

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
        origin = str(self.client.make_url("/")).rstrip("/")
        headers = {"Origin": origin}
        with patch.object(wb.jnu_auth, "is_cdp_available", return_value=False):
            st = await (await self.client.get("/api/auth/status")).json()
            self.assertIn("connected", st)
            self.assertIn("cdp_open", st)
        with patch.object(wb.AuthManager, "import_curl", return_value={"connected": False, "source": "none", "error": "mock"}):
            res = await (await self.client.post("/api/auth/import-curl", json={"curl_text": ""}, headers=headers)).json()
            self.assertFalse(res["connected"])
        with patch.object(wb.AuthManager, "run_diagnostics", return_value={"checked_at": "12:00:00", "all_ok": True, "checks": []}):
            res = await (await self.client.post("/api/diagnostics", json={}, headers=headers)).json()
            self.assertTrue(res["all_ok"])

    async def test_saved_login_credentials_routes(self):
        origin = str(self.client.make_url("/")).rstrip("/")
        headers = {"Origin": origin}
        with patch.object(
            wb.credential_store,
            "credential_status",
            return_value={"configured": True, "username": "student"},
        ):
            res = await (await self.client.get("/api/auth/credentials")).json()
            self.assertEqual(res, {"configured": True, "username": "student"})
            self.assertNotIn("password", res)

        with patch.object(wb.credential_store, "save_login_credentials") as save:
            response = await self.client.post(
                "/api/auth/credentials",
                json={"username": "student", "password": "secret"},
                headers=headers,
            )
            self.assertEqual(response.status, 200)
            save.assert_called_once_with("student", "secret")

        with patch.object(wb.credential_store, "delete_login_credentials") as delete:
            response = await self.client.post(
                "/api/auth/credentials/delete", json={}, headers=headers
            )
            self.assertEqual(response.status, 200)
            delete.assert_called_once_with()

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
