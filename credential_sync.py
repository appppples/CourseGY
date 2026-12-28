"""SSH transport and remote task controls for CourseGY."""
from __future__ import annotations

import json
import os
import shlex
import threading
import time
from pathlib import Path
from typing import Any, Dict

import paramiko

import credential_store

ROOT = Path(__file__).resolve().parent
REMOTE_DIR = ".coursegy"
SYNC_DELAYS = (2, 5, 10, 20, 30)
RUNTIME_FILES = ("remote_worker.py", "live_engine.py", "jnu_auth.py", "snatcher.py", "courses_config.py")
_LOCKS_GUARD = threading.Lock()
_NODE_LOCKS: dict[str, threading.Lock] = {}


def auth_payload(auth: Any) -> Dict[str, Any]:
    """Serialize the current local authentication context for SSH sync."""
    return {
        "cookie": str(auth.cookie),
        "token": str(auth.token),
        "student_code": str(getattr(auth, "student_code", "") or ""),
        "campus": str(getattr(auth, "campus", "2") or "2"),
        "student_name": str(getattr(auth, "student_name", "") or ""),
        "referer": str(getattr(auth, "referer", "") or ""),
        "batch_hints": dict(getattr(auth, "batch_hints", {}) or {}),
        "course_type_hints": dict(getattr(auth, "course_type_hints", {}) or {}),
    }


def _node_lock(node: Dict[str, Any]) -> threading.Lock:
    key = f"{node.get('user', '')}@{node.get('host', '')}:{node.get('port', 22)}"
    with _LOCKS_GUARD:
        return _NODE_LOCKS.setdefault(key, threading.Lock())


def _client(node: Dict[str, Any]) -> paramiko.SSHClient:
    client = paramiko.SSHClient()
    client.load_system_host_keys()
    client.set_missing_host_key_policy(paramiko.RejectPolicy())
    kwargs: Dict[str, Any] = {
        "hostname": str(node["host"]),
        "port": int(node.get("port") or 22),
        "username": str(node.get("user") or "codex"),
        "timeout": 15,
        "banner_timeout": 15,
        "auth_timeout": 15,
        "allow_agent": False,
        "look_for_keys": False,
    }
    if node.get("auth_type") == "password":
        target = node.get("secret_target") or f"CourseGY/SSH/{node.get('id', node['host'])}"
        kwargs["password"] = credential_store.read_secret(str(target))
        if not kwargs["password"]:
            raise RuntimeError("Windows 凭据管理器中没有该服务器的 SSH 密码")
    else:
        key_path = os.path.expandvars(os.path.expanduser(str(node.get("key_path") or "")))
        if not key_path:
            raise RuntimeError("尚未设置私钥文件")
        kwargs["key_filename"] = key_path
    client.connect(**kwargs)
    return client


def _exec(node: Dict[str, Any], command: str, payload: Dict[str, Any] | None = None, timeout: int = 60) -> Dict[str, Any]:
    client = _client(node)
    try:
        stdin, stdout, stderr = client.exec_command(command, timeout=timeout, get_pty=False)
        if payload is not None:
            stdin.write(json.dumps(payload, ensure_ascii=False))
            stdin.flush()
            stdin.channel.shutdown_write()
        out = stdout.read().decode("utf-8", "replace").strip()
        err = stderr.read().decode("utf-8", "replace").strip()
        code = stdout.channel.recv_exit_status()
        if code:
            raise RuntimeError(err or out or f"远端命令退出码 {code}")
        try:
            return json.loads(out) if out else {"ok": True}
        except ValueError:
            return {"ok": True, "detail": out}
    finally:
        client.close()


def _remote_python(node: Dict[str, Any], action: str, payload: Dict[str, Any] | None = None) -> Dict[str, Any]:
    path = f"$HOME/{REMOTE_DIR}/remote_worker.py"
    args = " ".join(shlex.quote(part) for part in action.split(" "))
    command = f"cd \"$HOME/{REMOTE_DIR}\" && \"$HOME/{REMOTE_DIR}/venv/bin/python\" {path} {args}"
    return _exec(node, command, payload, timeout=120)


def install_runtime(node: Dict[str, Any]) -> Dict[str, Any]:
    client = _client(node)
    try:
        client.exec_command(f"mkdir -p \"$HOME/{REMOTE_DIR}\" && chmod 700 \"$HOME/{REMOTE_DIR}\"")[1].channel.recv_exit_status()
        sftp = client.open_sftp()
        try:
            for name in RUNTIME_FILES:
                sftp.put(str(ROOT / name), f"{REMOTE_DIR}/{name}")
                sftp.chmod(f"{REMOTE_DIR}/{name}", 0o600)
        finally:
            sftp.close()
    finally:
        client.close()
    _exec(
        node,
        f"(python3 -m venv \"$HOME/{REMOTE_DIR}/venv\" || "
        f"(sudo -n apt-get update -qq && sudo -n apt-get install -y -qq python3-venv && "
        f"python3 -m venv --clear \"$HOME/{REMOTE_DIR}/venv\")) && "
        f"if ! \"$HOME/{REMOTE_DIR}/venv/bin/python\" -c 'import aiohttp, requests, rich' >/dev/null 2>&1; then "
        f"\"$HOME/{REMOTE_DIR}/venv/bin/python\" -m pip install -q aiohttp requests rich; fi",
        timeout=180,
    )
    return _remote_python(node, "prepare")


def sync_auth_one(node: Dict[str, Any], auth_payload: Dict[str, Any]) -> Dict[str, Any]:
    return _remote_python(node, "auth", auth_payload)


def push_auth(auth_payload: Dict[str, Any], node: Dict[str, Any], on_attempt=None) -> Dict[str, Any]:
    """Retry one node with the user-selected schedule."""
    last_error = ""
    for attempt in range(len(SYNC_DELAYS) + 1):
        # Hold the node lock for one SSH lifecycle attempt only. This lets a
        # stop request acquire the same lock between retry delays.
        with _node_lock(node):
            try:
                install_runtime(node)
                response = sync_auth_one(node, auth_payload)
                if response.get("ok"):
                    if on_attempt:
                        on_attempt(attempt + 1, True, "凭证已同步")
                    return {"ok": True, "attempt": attempt + 1, "detail": "凭证已同步"}
                last_error = str(response.get("error") or response)
            except Exception as exc:
                last_error = str(exc)
            if on_attempt:
                on_attempt(attempt + 1, False, last_error)
        if attempt < len(SYNC_DELAYS):
            time.sleep(SYNC_DELAYS[attempt])
    return {"ok": False, "attempt": len(SYNC_DELAYS) + 1, "detail": last_error}


def remote_start(node: Dict[str, Any], task_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    with _node_lock(node):
        return _remote_python(node, f"start {shlex.quote(task_id)}", payload)


def remote_status(node: Dict[str, Any], task_id: str, after: int = 0) -> Dict[str, Any]:
    with _node_lock(node):
        return _remote_python(node, f"status {shlex.quote(task_id)} {int(after)}")


def remote_stop(node: Dict[str, Any], task_id: str) -> Dict[str, Any]:
    with _node_lock(node):
        return _remote_python(node, f"stop {shlex.quote(task_id)}")


def test_connection(node: Dict[str, Any]) -> Dict[str, Any]:
    response = _exec(node, "printf 'coursegy-ssh-ok'")
    return {"ok": True, "detail": "SSH 连接成功", **response}
