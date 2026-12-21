"""Chrome/Edge/Brave Native Messaging host for on-demand Captur server startup."""
from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

HOST_VERSION = "1.4.0"
DEFAULT_PORT = 9847
DEFAULT_IDLE_TIMEOUT = 600
SERVER_DIR = Path(__file__).resolve().parent


if os.name == "nt":
    import msvcrt

    msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
    msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)


def read_message() -> dict[str, Any] | None:
    raw_len = sys.stdin.buffer.read(4)
    if not raw_len or len(raw_len) < 4:
        return None
    msg_len = struct.unpack("<I", raw_len)[0]
    if msg_len == 0 or msg_len > 1024 * 1024:
        return None
    raw_body = sys.stdin.buffer.read(msg_len)
    if len(raw_body) < msg_len:
        return None
    return json.loads(raw_body.decode("utf-8"))


def send_message(payload: dict[str, Any]) -> None:
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    sys.stdout.buffer.write(struct.pack("<I", len(encoded)))
    sys.stdout.buffer.write(encoded)
    sys.stdout.buffer.flush()


def probe_health(port: int, timeout: float = 0.6) -> dict[str, Any] | None:
    url = f"http://127.0.0.1:{port}/api/health"
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                if isinstance(data, dict) and data.get("ok"):
                    return data
    except Exception:
        return None
    return None


def spawn_detached_server(port: int, idle_timeout: int) -> None:
    scripts_dir = SERVER_DIR / ".venv" / "Scripts"
    pythonw = scripts_dir / "pythonw.exe"
    python_exe = pythonw if pythonw.exists() else (scripts_dir / "python.exe")
    if not python_exe.exists():
        python_exe = Path(sys.executable)

    server_py = SERVER_DIR / "server.py"
    if os.name == "nt":
        user_data = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "Captur"
    else:
        user_data = Path.home() / ".captur"
    log_file = user_data / "captur_server.log"

    cmd = [
        str(python_exe),
        str(server_py),
        "--port",
        str(port),
        "--idle-timeout",
        str(idle_timeout),
        "--log-file",
        str(log_file),
    ]

    kwargs: dict[str, Any] = {
        "cwd": str(SERVER_DIR),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = (
            subprocess.CREATE_NO_WINDOW
            | subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    else:
        kwargs["start_new_session"] = True

    subprocess.Popen(cmd, **kwargs)


def handle_ensure_server(msg: dict[str, Any]) -> dict[str, Any]:
    port = int(msg.get("port") or DEFAULT_PORT)
    idle_timeout = int(msg.get("idle_timeout") or DEFAULT_IDLE_TIMEOUT)

    existing = probe_health(port, timeout=0.6)
    if existing:
        return {
            "ok": True,
            "already_running": True,
            "port": port,
            "version": existing.get("version", ""),
        }

    spawn_detached_server(port, idle_timeout)

    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        ready = probe_health(port, timeout=0.5)
        if ready:
            return {
                "ok": True,
                "started": True,
                "port": port,
                "version": ready.get("version", ""),
            }
        time.sleep(0.1)

    return {"ok": False, "error": "O servidor local não respondeu a tempo."}


def handle_shutdown_server(msg: dict[str, Any]) -> dict[str, Any]:
    port = int(msg.get("port") or DEFAULT_PORT)
    url = f"http://127.0.0.1:{port}/api/shutdown"
    try:
        req = urllib.request.Request(
            url,
            data=b"{}",
            method="POST",
            headers={"Content-Type": "application/json", "X-Captur-Client": "extension"},
        )
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            return {"ok": resp.status == 200}
    except urllib.error.URLError:
        return {"ok": True, "already_stopped": True}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def main() -> None:
    msg = read_message()
    if not msg:
        return

    action = str(msg.get("action") or "ping").strip()
    if action == "ping":
        send_message({"ok": True, "host_version": HOST_VERSION})
        return
    if action == "ensure_server":
        send_message(handle_ensure_server(msg))
        return
    if action == "shutdown_server":
        send_message(handle_shutdown_server(msg))
        return

    send_message({"ok": False, "error": f"Ação desconhecida: {action}"})


if __name__ == "__main__":
    main()
