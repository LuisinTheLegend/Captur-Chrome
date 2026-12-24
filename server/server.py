"""Local HTTP companion server for the Captur browser extension."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
import urllib.request
from urllib.parse import urlparse

from downloader import (
    DownloadManager,
    analyze_url,
    get_download_dir,
    get_ffmpeg_path,
    get_gemini_api_key,
    get_gemini_model,
    get_settings_public,
    get_ytdlp_version,
    list_available_gemini_models,
    update_settings,
)

VERSION = "1.5.0"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9847

manager = DownloadManager()


class CapturHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with activity tracking and idle-timeout support."""

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        idle_timeout: int = 0,
        log_file: str | None = None,
    ) -> None:
        self.idle_timeout = max(0, int(idle_timeout))
        self.log_file = Path(log_file) if log_file else None
        self._activity_lock = threading.Lock()
        self.last_activity = time.monotonic()
        super().__init__(server_address, handler_cls)

    def touch_activity(self) -> None:
        with self._activity_lock:
            self.last_activity = time.monotonic()

    def get_idle_seconds(self) -> float:
        with self._activity_lock:
            return time.monotonic() - self.last_activity

    def log(self, msg: str) -> None:
        line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
        if self.log_file:
            try:
                self.log_file.parent.mkdir(parents=True, exist_ok=True)
                with self.log_file.open("a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError:
                pass
        if sys.stdout is not None:
            try:
                print(msg)
            except Exception:
                pass


class CapturHandler(BaseHTTPRequestHandler):
    """Handles JSON API requests from the Captur extension."""

    protocol_version = "HTTP/1.1"
    server: CapturHTTPServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _touch(self) -> None:
        if hasattr(self.server, "touch_activity"):
            self.server.touch_activity()

    def _is_origin_allowed(self) -> tuple[bool, str | None]:
        origin = self.headers.get("Origin")
        if not origin:
            return True, None
        if origin.startswith("chrome-extension://") or origin.startswith("moz-extension://"):
            return True, origin
        return False, origin

    def _send_cors_headers(self, origin: str | None) -> None:
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Captur-Client")

    def _send_json(self, status: int, payload: dict[str, Any], origin: str | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_cors_headers(origin)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        if not raw_len:
            return {}
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValueError("Content-Length inválido.") from exc
        if length <= 0:
            return {}
        if length > 1024 * 1024:
            raise ValueError("Corpo da requisição muito grande.")
        data = self.rfile.read(length)
        parsed = json.loads(data.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("JSON deve ser um objeto.")
        return parsed

    def _require_extension_guard(self, origin: str | None) -> bool:
        if origin:
            client = self.headers.get("X-Captur-Client", "")
            if client != "extension":
                self._send_json(403, {"ok": False, "error": "Cabeçalho de cliente ausente."}, origin)
                return False
        return True

    def do_OPTIONS(self) -> None:  # noqa: N802
        allowed, origin = self._is_origin_allowed()
        if not allowed:
            self._send_json(403, {"ok": False, "error": "Origem não autorizada."})
            return
        self.send_response(204)
        self._send_cors_headers(origin)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        self._touch()
        allowed, origin = self._is_origin_allowed()
        if not allowed:
            self._send_json(403, {"ok": False, "error": "Origem não autorizada."})
            return

        path = urlparse(self.path).path.rstrip("/") or "/"
        if path == "/api/health":
            ffmpeg_path = get_ffmpeg_path()
            idle_t = getattr(self.server, "idle_timeout", 0)
            self._send_json(
                200,
                {
                    "ok": True,
                    "version": VERSION,
                    "ytdlp_version": get_ytdlp_version(),
                    "ffmpeg_available": bool(ffmpeg_path),
                    "ffmpeg_path": ffmpeg_path or "",
                    "download_dir": str(get_download_dir()),
                    "idle_timeout": idle_t,
                    "on_demand": idle_t > 0,
                    "gemini_configured": bool(get_gemini_api_key()),
                    "gemini_model": get_gemini_model(),
                },
                origin,
            )
            return

        if path == "/api/jobs":
            self._send_json(200, {"ok": True, "jobs": manager.list_jobs()}, origin)
            return

        if path.startswith("/api/jobs/"):
            job_id = path.split("/api/jobs/", 1)[1]
            job = manager.get_job(job_id)
            if not job:
                self._send_json(404, {"ok": False, "error": "Download não encontrado."}, origin)
                return
            self._send_json(200, {"ok": True, "job": job}, origin)
            return

        if path == "/api/settings":
            self._send_json(200, {"ok": True, **get_settings_public()}, origin)
            return

        if path == "/api/gemini-models":
            try:
                models = list_available_gemini_models()
                self._send_json(
                    200,
                    {"ok": True, "models": models, "selected": get_gemini_model()},
                    origin,
                )
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)}, origin)
            except Exception as exc:
                self._send_json(422, {"ok": False, "error": str(exc)}, origin)
            return

        self._send_json(404, {"ok": False, "error": "Rota não encontrada."}, origin)

    def do_POST(self) -> None:  # noqa: N802
        self._touch()
        allowed, origin = self._is_origin_allowed()
        if not allowed:
            self._send_json(403, {"ok": False, "error": "Origem não autorizada."})
            return
        if not self._require_extension_guard(origin):
            return

        path = urlparse(self.path).path.rstrip("/") or "/"
        if path.startswith("/api/recordings/") and path.endswith("/chunk"):
            rec_id = path[len("/api/recordings/") : -len("/chunk")].strip("/")
            raw_len = self.headers.get("Content-Length")
            try:
                length = int(raw_len or 0)
            except ValueError:
                self._send_json(400, {"ok": False, "error": "Content-Length inválido."}, origin)
                return
            if length <= 0 or length > 64 * 1024 * 1024:
                self._send_json(400, {"ok": False, "error": "Tamanho de chunk inválido."}, origin)
                return
            chunk = self.rfile.read(length)
            if len(chunk) != length:
                self._send_json(400, {"ok": False, "error": "Chunk incompleto."}, origin)
                return
            try:
                total = manager.append_recording_chunk(rec_id, chunk)
                self._send_json(200, {"ok": True, "bytes_written": total}, origin)
            except KeyError as exc:
                self._send_json(404, {"ok": False, "error": str(exc).strip("'")}, origin)
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)}, origin)
            return

        try:
            body = self._read_json_body()
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": str(exc)}, origin)
            return

        if path == "/api/recordings/start":
            try:
                session = manager.start_recording_session(body)
                self._send_json(201, {"ok": True, **session}, origin)
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)}, origin)
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)}, origin)
            return

        if path.startswith("/api/recordings/") and path.endswith("/finish"):
            rec_id = path[len("/api/recordings/") : -len("/finish")].strip("/")
            try:
                job = manager.finish_recording_session(rec_id, body)
                self._send_json(202, {"ok": True, "job_id": job["id"], "job": job}, origin)
            except KeyError as exc:
                self._send_json(404, {"ok": False, "error": str(exc).strip("'")}, origin)
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)}, origin)
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)}, origin)
            return

        if path == "/api/analyze":
            try:
                info = analyze_url(
                    str(body.get("url") or ""),
                    referer=body.get("referer"),
                    user_agent=body.get("user_agent"),
                    headers=body.get("headers"),
                    cookies=body.get("cookies"),
                )
                self._send_json(200, {"ok": True, "info": info}, origin)
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)}, origin)
            except Exception as exc:
                self._send_json(422, {"ok": False, "error": str(exc)}, origin)
            return

        if path == "/api/download":
            try:
                job = manager.start_job(body)
                self._send_json(202, {"ok": True, "job_id": job["id"], "job": job}, origin)
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)}, origin)
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)}, origin)
            return

        if path.startswith("/api/jobs/") and path.endswith("/retry"):
            job_id = path[len("/api/jobs/") : -len("/retry")].strip("/")
            try:
                job = manager.retry_job(job_id, body)
                self._send_json(202, {"ok": True, "job": job}, origin)
            except KeyError as exc:
                self._send_json(404, {"ok": False, "error": str(exc).strip("'")}, origin)
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)}, origin)
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)}, origin)
            return

        if path == "/api/settings":
            try:
                updated = update_settings(body)
                self._send_json(200, {"ok": True, **updated}, origin)
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)}, origin)
            return

        if path == "/api/open-folder" or path.startswith("/api/open-folder/"):
            job_id = path.split("/api/open-folder/", 1)[1] if "/api/open-folder/" in path else ""
            target_dir = get_download_dir()
            try:
                if job_id:
                    job = manager.get_job(job_id)
                    if job and job.get("filepath") and Path(job["filepath"]).exists():
                        if os.name == "nt":
                            subprocess.Popen(["explorer", "/select,", job["filepath"]])
                        else:
                            subprocess.Popen(["xdg-open", str(Path(job["filepath"]).parent)])
                        self._send_json(200, {"ok": True}, origin)
                        return
                if os.name == "nt":
                    subprocess.Popen(["explorer", str(target_dir)])
                else:
                    subprocess.Popen(["xdg-open", str(target_dir)])
                self._send_json(200, {"ok": True}, origin)
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)}, origin)
            return

        if path == "/api/shutdown":
            self._send_json(200, {"ok": True}, origin)
            self.server.log("Encerramento solicitado via /api/shutdown.")
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return

        self._send_json(404, {"ok": False, "error": "Rota não encontrada."}, origin)

    def do_DELETE(self) -> None:  # noqa: N802
        self._touch()
        allowed, origin = self._is_origin_allowed()
        if not allowed:
            self._send_json(403, {"ok": False, "error": "Origem não autorizada."})
            return
        if not self._require_extension_guard(origin):
            return

        path = urlparse(self.path).path.rstrip("/") or "/"
        if path.startswith("/api/recordings/"):
            rec_id = path.split("/api/recordings/", 1)[1].strip("/")
            if manager.cancel_recording_session(rec_id):
                self._send_json(200, {"ok": True}, origin)
            else:
                self._send_json(404, {"ok": False, "error": "Gravação não encontrada."}, origin)
            return

        if path == "/api/jobs":
            result = manager.clear_finished_jobs()
            self._send_json(200, {"ok": True, **result}, origin)
            return

        if path.startswith("/api/jobs/"):
            job_id = path.split("/api/jobs/", 1)[1]
            if manager.cancel_or_remove_job(job_id):
                self._send_json(200, {"ok": True}, origin)
            else:
                self._send_json(404, {"ok": False, "error": "Download não encontrado."}, origin)
            return

        self._send_json(404, {"ok": False, "error": "Rota não encontrada."}, origin)


def _start_idle_watchdog(srv: CapturHTTPServer) -> None:
    if srv.idle_timeout <= 0:
        return
    poll_interval = min(5.0, max(0.5, srv.idle_timeout / 4.0))

    def watchdog() -> None:
        last_tick = time.monotonic()
        while True:
            time.sleep(poll_interval)
            now = time.monotonic()
            elapsed_since_tick = now - last_tick
            last_tick = now
            if elapsed_since_tick > poll_interval + 30.0:
                srv.log("Sistema retornou da suspensão; reiniciando temporizador de inatividade.")
                srv.touch_activity()
                continue
            if manager.has_active_jobs():
                srv.touch_activity()
                continue
            if srv.get_idle_seconds() >= srv.idle_timeout:
                srv.log(f"Inativo por {srv.idle_timeout}s. Encerrando servidor sob demanda.")
                srv.shutdown()
                return

    threading.Thread(target=watchdog, daemon=True).start()


def create_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    idle_timeout: int = 0,
    log_file: str | None = None,
) -> CapturHTTPServer:
    srv = CapturHTTPServer((host, port), CapturHandler, idle_timeout=idle_timeout, log_file=log_file)
    manager.set_logger(srv.log)
    _start_idle_watchdog(srv)
    return srv


def main() -> None:
    parser = argparse.ArgumentParser(description="Servidor local da extensão Captur")
    parser.add_argument("--port", type=int, default=int(os.environ.get("CAPTUR_PORT", DEFAULT_PORT)))
    parser.add_argument("--idle-timeout", type=int, default=0)
    parser.add_argument("--log-file", type=str, default=None)
    args = parser.parse_args()

    ffmpeg_path = get_ffmpeg_path()
    dl_dir = get_download_dir()

    try:
        srv = create_server(DEFAULT_HOST, args.port, idle_timeout=args.idle_timeout, log_file=args.log_file)
    except OSError:
        try:
            with urllib.request.urlopen(f"http://{DEFAULT_HOST}:{args.port}/api/health", timeout=1.0) as resp:
                if resp.status == 200:
                    msg = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] Servidor Captur já está em execução nesta porta."
                    if args.log_file:
                        try:
                            lp = Path(args.log_file)
                            lp.parent.mkdir(parents=True, exist_ok=True)
                            with lp.open("a", encoding="utf-8") as f:
                                f.write(msg + "\n")
                        except OSError:
                            pass
                    if sys.stdout is not None:
                        try:
                            print("Servidor Captur já está em execução nesta porta.")
                        except Exception:
                            pass
                    return
        except Exception:
            pass
        raise

    srv.log("=" * 56)
    srv.log(f"  Captur Companion Server v{VERSION}")
    srv.log(f"  Endereço      : http://{DEFAULT_HOST}:{args.port}")
    srv.log(f"  Pasta destino : {dl_dir}")
    srv.log(f"  yt-dlp        : {get_ytdlp_version()}")
    srv.log(f"  FFmpeg        : {'OK (' + ffmpeg_path + ')' if ffmpeg_path else 'NÃO ENCONTRADO'}")
    if args.idle_timeout > 0:
        srv.log(f"  Modo          : Sob demanda (auto-desliga após {args.idle_timeout}s sem uso)")
    else:
        srv.log("  Mantenha esta janela aberta enquanto usa a extensão.")
    srv.log("=" * 56)

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.log("\nServidor Captur encerrado.")
    finally:
        srv.server_close()
        manager.cleanup_all_temp()


if __name__ == "__main__":
    main()
