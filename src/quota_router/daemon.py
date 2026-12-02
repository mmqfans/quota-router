"""Daemon lifecycle management (detached background proxy, health check, and XML-safe macOS launchd generator)."""

from __future__ import annotations

import json
import os
import plistlib
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

from quota_router.config import DEFAULT_DATA_DIR

PID_FILE = DEFAULT_DATA_DIR / "proxy.pid"
LOG_FILE = DEFAULT_DATA_DIR / "proxy.log"


def check_readyz(host: str, port: int, timeout: float = 1.5) -> dict[str, Any] | None:
    probe_host = "localhost" if host in ("0.0.0.0", "::", "") else host
    if ":" in probe_host and not probe_host.startswith("["):
        probe_host = f"[{probe_host}]"
    url = f"http://{probe_host}:{port}/readyz"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8", errors="ignore"))
    except Exception:
        return None
    return None


def read_pid(pid_file: Path = PID_FILE) -> int | None:
    try:
        if not pid_file.is_file():
            return None
        pid = int(pid_file.read_text(encoding="utf-8").strip())
        if pid <= 0:
            return None
        os.kill(pid, 0)
        return pid
    except Exception:
        return None


def start_daemon(
    *,
    config_path: str | None,
    host: str,
    port: int,
    pid_file: Path = PID_FILE,
    log_file: Path = LOG_FILE,
    wait_seconds: float = 6.0,
) -> tuple[bool, str]:
    if check_readyz(host, port):
        return True, f"Proxy already running and ready at http://{host}:{port}"

    pid_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.parent.mkdir(parents=True, exist_ok=True)

    cmd = [sys.executable, "-m", "quota_router"]
    if config_path:
        cmd.extend(["--config", config_path])
    cmd.append("serve")

    with log_file.open("a", encoding="utf-8") as lf:
        proc = subprocess.Popen(
            cmd,
            stdout=lf,
            stderr=lf,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    pid_file.write_text(f"{proc.pid}\n", encoding="utf-8")

    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False, f"Proxy exited early (code {proc.returncode}). Check {log_file}."
        if check_readyz(host, port, timeout=0.5):
            return True, f"Proxy started (pid={proc.pid}) at http://{host}:{port} (dashboard: http://{host}:{port}/_dashboard)"
        time.sleep(0.2)

    return False, f"Proxy started (pid={proc.pid}) but /readyz did not become ready within {wait_seconds}s. Check {log_file}."


def _pid_alive(pid: int) -> bool:
    try:
        # Reap our own exited child; otherwise it lingers as a zombie that kill(0) still reports as alive.
        reaped, _ = os.waitpid(pid, os.WNOHANG)
        if reaped:
            return False
    except ChildProcessError:
        pass  # Not our child (e.g. started by an earlier CLI invocation); kill(0) below is authoritative.
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def stop_daemon(pid_file: Path = PID_FILE) -> tuple[bool, str]:
    pid = read_pid(pid_file)
    if pid is None or pid <= 0:
        if pid_file.exists():
            pid_file.unlink(missing_ok=True)
        return False, "Proxy is not running."
    try:
        os.kill(pid, signal.SIGTERM)
        for _ in range(25):
            if not _pid_alive(pid):
                break
            time.sleep(0.1)
        if _pid_alive(pid):
            return False, f"Proxy (pid={pid}) did not exit within timeout."
        pid_file.unlink(missing_ok=True)
        return True, f"Stopped proxy (pid={pid})."
    except OSError as exc:
        return False, f"Failed to stop pid {pid}: {exc}"


def generate_launchd_plist(
    *,
    config_path: str | None = None,
    label: str = "io.quota-router.proxy",
    python_bin: str | None = None,
    log_file: str | None = None,
) -> str:
    py = python_bin or sys.executable
    args = [py, "-m", "quota_router"]
    if config_path:
        args.extend(["--config", config_path])
    args.append("serve")
    out_log = str(log_file or LOG_FILE)
    payload = {
        "Label": label,
        "ProgramArguments": args,
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": out_log,
        "StandardErrorPath": out_log,
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML).decode("utf-8")
