"""Private SSH command endpoint for a CourseGY worker."""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path.home() / ".coursegy"
TASKS = ROOT / "tasks"
TASK_ID_RE = re.compile(r"^[a-f0-9-]{16,64}$")


def _task_dir(task_id: str) -> Path:
    if not TASK_ID_RE.fullmatch(task_id):
        raise ValueError("任务 ID 无效")
    path = TASKS / task_id
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)
    return path


def _write(path: Path, data: Any) -> None:
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
    os.chmod(temp, 0o600)
    temp.replace(path)


class WorkerAuth:
    def __init__(self):
        self.auth = jnu_auth.load_auth_file(ROOT / "auth.json")
        self.student_data = None
        self.server_offset_sec = 0.0
        self.clock_synced = False
        self.lock = asyncio.Lock()

    def refresh_from_file(self):
        candidate = jnu_auth.load_auth_file(ROOT / "auth.json")
        if candidate:
            self.auth = candidate
            return True
        return False

    def refresh(self, *_args, **_kwargs):
        self.refresh_from_file()
        if self.auth:
            status, student, reason = jnu_auth.verify_student_status(self.auth, self.auth.student_code)
            if status == "ok" and student:
                self.student_data = student
                return {"connected": True}
            return {"connected": False, "error": reason or status}
        return {"connected": False, "error": "没有同步的凭证"}


class EventSink:
    def __init__(self, task_dir: Path):
        self.task_dir = task_dir
        self.events_path = task_dir / "events.jsonl"
        self.state_path = task_dir / "state.json"
        self.seq = 0
        state = {"status": "running", "started_at": time.time(), "success_count": 0, "failed_count": 0}
        _write(self.state_path, state)

    async def send_json(self, event: dict):
        self.seq += 1
        event = {**event, "seq": self.seq, "at": time.time()}
        with self.events_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
        os.chmod(self.events_path, 0o600)
        if event.get("type") == "step" and event.get("phase") == "实操成功":
            state = self._state()
            state["success_count"] = int(state.get("success_count", 0)) + 1
            _write(self.state_path, state)
        if event.get("type") == "done":
            state = self._state()
            state.update(status="done", ended_at=time.time(), **event)
            _write(self.state_path, state)
        elif event.get("type") == "error":
            state = self._state()
            state.update(status="error", ended_at=time.time(), error=event.get("message", ""))
            _write(self.state_path, state)

    def _state(self):
        try:
            return json.loads(self.state_path.read_text("utf-8"))
        except (OSError, ValueError):
            return {"status": "running"}


async def _run(task_id: str):
    global jnu_auth, run_live_snatch
    import jnu_auth
    from live_engine import run_live_snatch
    task_dir = _task_dir(task_id)
    job = json.loads((task_dir / "job.json").read_text("utf-8"))
    manager = WorkerAuth()
    sink = EventSink(task_dir)
    if not manager.auth:
        await sink.send_json({"type": "error", "message": "远端没有有效的 auth.json"})
        return
    try:
        status, student, reason = await asyncio.to_thread(
            jnu_auth.verify_student_status, manager.auth, manager.auth.student_code
        )
        if status != "ok" or not student:
            await sink.send_json({"type": "error", "message": f"远端凭证校验失败：{reason or status}"})
            return
        manager.student_data = student
        task = asyncio.create_task(run_live_snatch(
            sink, manager, job["groups"], job["courses"], job.get("wishes", {}), job.get("options", {})
        ))
        async def watch_auth_updates():
            last_mtime = (ROOT / "auth.json").stat().st_mtime
            while True:
                await asyncio.sleep(1)
                try:
                    current_mtime = (ROOT / "auth.json").stat().st_mtime
                    if current_mtime <= last_mtime:
                        continue
                    candidate = jnu_auth.load_auth_file(ROOT / "auth.json")
                    if not candidate:
                        last_mtime = current_mtime
                        continue
                    check, updated_student, why = await asyncio.to_thread(
                        jnu_auth.verify_student_status, candidate, candidate.student_code
                    )
                    last_mtime = current_mtime
                    if check == "ok" and updated_student:
                        async with manager.lock:
                            manager.auth = candidate
                            manager.student_data = updated_student
                        await sink.send_json({"type": "log", "text": "本地刷新后的 Cookie/Token 已热加载"})
                    else:
                        await sink.send_json({"type": "log", "text": f"新凭证暂未通过校验：{why or check}"})
                except OSError:
                    continue

        auth_watch = asyncio.create_task(watch_auth_updates())
        while not task.done():
            if (task_dir / "stop").exists():
                task.cancel()
                break
            await asyncio.sleep(0.2)
        auth_watch.cancel()
        await asyncio.gather(auth_watch, return_exceptions=True)
        try:
            await task
        except asyncio.CancelledError:
            state = sink._state()
            state.update(status="stopped", ended_at=time.time())
            _write(sink.state_path, state)
    except Exception as exc:
        await sink.send_json({"type": "error", "message": f"远端任务异常：{exc}"})


def _emit(data: dict):
    print(json.dumps(data, ensure_ascii=False))


def main(argv: list[str]) -> int:
    if not argv:
        raise ValueError("命令缺失")
    action = argv[0]
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(ROOT, 0o700)
    if action == "prepare":
        import aiohttp  # noqa: F401
        import requests  # noqa: F401
        import rich  # noqa: F401
        _emit({"ok": True, "python": sys.version.split()[0]})
        return 0
    if action == "auth":
        data = json.load(sys.stdin)
        _write(ROOT / "auth.json", data)
        _emit({"ok": bool(data.get("cookie") and data.get("token"))})
        return 0
    if action == "start":
        task_id = argv[1]
        task_dir = _task_dir(task_id)
        stop_path = task_dir / "stop"
        if stop_path.exists():
            _emit({"ok": True, "status": "stopped", "reused": True})
            return 0
        payload = json.load(sys.stdin)
        _write(task_dir / "job.json", payload)
        pid_path = task_dir / "pid"
        if pid_path.exists() and (task_dir / "state.json").exists():
            try:
                state = json.loads((task_dir / "state.json").read_text("utf-8"))
                if state.get("status") in ("running", "done", "stopped", "error"):
                    _emit({"ok": True, "status": state["status"], "reused": True})
                    return 0
            except ValueError:
                pass
        log = open(task_dir / "worker.log", "ab", buffering=0)
        process = __import__("subprocess").Popen(
            [sys.executable, str(Path(__file__).resolve()), "run", task_id],
            stdin=__import__("subprocess").DEVNULL, stdout=log, stderr=log,
            start_new_session=True, close_fds=True,
        )
        pid_path.write_text(str(process.pid), "utf-8")
        os.chmod(pid_path, 0o600)
        _emit({"ok": True, "status": "started", "pid": process.pid})
        return 0
    if action == "run":
        asyncio.run(_run(argv[1]))
        return 0
    if action == "status":
        task_id, after = argv[1], int(argv[2] or "0")
        task_dir = _task_dir(task_id)
        try:
            state = json.loads((task_dir / "state.json").read_text("utf-8"))
        except (OSError, ValueError):
            state = {"status": "unknown"}
        events = []
        try:
            with (task_dir / "events.jsonl").open(encoding="utf-8") as f:
                for line in f:
                    try:
                        event = json.loads(line)
                        if int(event.get("seq", 0)) > after:
                            events.append(event)
                    except ValueError:
                        continue
        except OSError:
            pass
        _emit({"ok": True, "state": state, "events": events})
        return 0
    if action == "stop":
        task_dir = _task_dir(argv[1])
        (task_dir / "stop").write_text("stop", "utf-8")
        os.chmod(task_dir / "stop", 0o600)
        _emit({"ok": True, "status": "stopping"})
        return 0
    raise ValueError("未知命令")


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except Exception as exc:
        _emit({"ok": False, "error": str(exc)})
        raise SystemExit(1)
