"""Core media analysis and download engine for Captur companion server."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

import yt_dlp

from transcriber import (
    DEFAULT_GEMINI_MODEL,
    clean_subtitle_text,
    format_transcript_document,
    is_valid_model_id,
    list_gemini_models,
    transcribe_audio_with_gemini,
)

try:
    import imageio_ffmpeg
except ImportError:  # pragma: no cover
    imageio_ffmpeg = None


SERVER_DIR = Path(__file__).resolve().parent
CONFIG_PATH = SERVER_DIR / "config.json"
BIN_DIR = SERVER_DIR / "bin"
DEFAULT_DOWNLOAD_DIR = Path.home() / "Downloads" / "Captur"
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


ALLOWED_HEADERS = {
    "referer": "Referer",
    "origin": "Origin",
    "cookie": "Cookie",
    "authorization": "Authorization",
    "user-agent": "User-Agent",
}
GENERIC_STREAM_TITLES = {
    "",
    "master",
    "playlist",
    "index",
    "manifest",
    "video",
    "stream",
    "chunklist",
    "captur_midia",
    "preparando...",
    "mídia sem título",
}


class DownloadCancelled(Exception):
    """Raised inside yt-dlp hooks when a user cancels an active job."""


def validate_url(url: str) -> str:
    """Validate that url is an http:// or https:// URL."""
    if not isinstance(url, str):
        raise ValueError("URL inválida.")
    cleaned = url.strip()
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError("Informe uma URL válida começando com http:// ou https://.")
    return cleaned


def sanitize_filename(name: str, fallback: str = "captur_midia") -> str:
    """Make a filename safe for Windows filesystems."""
    if not name:
        return fallback
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", str(name))
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        return fallback
    return cleaned[:120].rstrip(" .")


def unique_filepath(directory: Path, stem: str, ext: str) -> Path:
    """Return a non-colliding file path inside directory."""
    directory.mkdir(parents=True, exist_ok=True)
    clean_ext = ext.lstrip(".").lower()
    candidate = directory / f"{stem}.{clean_ext}"
    if not candidate.exists():
        return candidate
    idx = 1
    while True:
        candidate = directory / f"{stem} ({idx}).{clean_ext}"
        if not candidate.exists():
            return candidate
        idx += 1


def get_user_data_dir() -> Path:
    """Return user-writable data directory for Captur (%LOCALAPPDATA%\\Captur on Windows)."""
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        candidate = base / "Captur"
    else:
        candidate = Path.home() / ".captur"
    if _is_dir_writable(candidate):
        return candidate
    return Path(tempfile.gettempdir()) / "Captur"


def get_config_path() -> Path:
    """Return config.json path (supports CAPTUR_CONFIG_PATH override for isolated tests)."""
    override = os.environ.get("CAPTUR_CONFIG_PATH", "").strip()
    if override:
        return Path(override)
    return get_user_data_dir() / "config.json"


def _is_dir_writable(path: Path) -> bool:
    """Verify a directory exists (or can be created) and allows creating files."""
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / f".captur_probe_{uuid.uuid4().hex[:6]}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def get_ffmpeg_path() -> str | None:
    """Resolve an executable named ffmpeg.exe, copying to user-writable dir if needed."""
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg

    exe_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    local_ffmpeg = BIN_DIR / exe_name
    if local_ffmpeg.exists():
        return str(local_ffmpeg)

    user_ffmpeg = get_user_data_dir() / "bin" / exe_name
    if user_ffmpeg.exists():
        return str(user_ffmpeg)

    if imageio_ffmpeg is not None:
        try:
            bundled = Path(imageio_ffmpeg.get_ffmpeg_exe())
            if bundled.exists():
                target = local_ffmpeg if _is_dir_writable(BIN_DIR) else user_ffmpeg
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(bundled, target)
                return str(target)
        except Exception:
            pass
    return None


def load_config() -> dict[str, Any]:
    """Load persisted server settings (migrating seamlessly from legacy server/config.json)."""
    for path in (get_config_path(), CONFIG_PATH):
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
    return {}


def save_config(cfg: dict[str, Any]) -> None:
    """Persist server settings to user-writable config.json."""
    cfg_path = get_config_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")


def get_download_dir() -> Path:
    """Return a genuinely writable download directory, falling back if Downloads is locked."""
    cfg = load_config()
    raw = cfg.get("download_dir")
    candidates: list[Path] = []
    if raw:
        candidates.append(Path(raw).expanduser())
    candidates.extend([
        DEFAULT_DOWNLOAD_DIR,
        Path.home() / "Videos" / "Captur",
        Path.home() / "Documents" / "Captur",
        get_user_data_dir() / "downloads",
        SERVER_DIR / "downloads",
    ])
    for path in candidates:
        if _is_dir_writable(path):
            return path
    raise PermissionError("Não foi possível encontrar uma pasta com permissão de escrita.")


def set_download_dir(new_dir: str) -> Path:
    """Validate, verify writability, create, and persist a new download directory."""
    if not new_dir or not str(new_dir).strip():
        raise ValueError("Informe um caminho de pasta válido.")
    path = Path(str(new_dir).strip()).expanduser().resolve()
    if not _is_dir_writable(path):
        raise PermissionError(
            "Sem permissão de escrita nesta pasta. Escolha outra pasta (ex.: Vídeos\\Captur ou Documentos\\Captur)."
        )
    cfg = load_config()
    cfg["download_dir"] = str(path)
    save_config(cfg)
    return path


def get_gemini_api_key() -> str:
    """Return configured Gemini API key from config.json or GEMINI_API_KEY env var."""
    cfg = load_config()
    key = str(cfg.get("gemini_api_key") or "").strip()
    if key:
        return key
    return os.environ.get("GEMINI_API_KEY", "").strip()


def get_gemini_model() -> str:
    cfg = load_config()
    model = str(cfg.get("gemini_model") or "").strip()
    return model if is_valid_model_id(model) else DEFAULT_GEMINI_MODEL


def list_available_gemini_models() -> list[dict[str, str]]:
    """Query live Gemini models for the configured API key."""
    return list_gemini_models(get_gemini_api_key())


def _mask_api_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "****"
    return f"{key[:4]}...{key[-4:]}"


def get_settings_public() -> dict[str, Any]:
    """Return public server settings without exposing the raw Gemini API key."""
    key = get_gemini_api_key()
    return {
        "download_dir": str(get_download_dir()),
        "gemini_model": get_gemini_model(),
        "gemini_api_key_set": bool(key),
        "gemini_api_key_masked": _mask_api_key(key),
    }


def update_settings(data: dict[str, Any]) -> dict[str, Any]:
    """Update persisted server settings safely."""
    if "download_dir" in data and str(data.get("download_dir") or "").strip():
        set_download_dir(str(data["download_dir"]))

    cfg = load_config()
    if "gemini_api_key" in data:
        raw_key = str(data.get("gemini_api_key") or "").strip()
        if raw_key:
            cfg["gemini_api_key"] = raw_key
        else:
            cfg.pop("gemini_api_key", None)

    if "gemini_model" in data:
        raw_model = str(data.get("gemini_model") or "").strip()
        if is_valid_model_id(raw_model):
            cfg["gemini_model"] = raw_model

    save_config(cfg)
    return get_settings_public()


def _sanitize_headers(
    headers_dict: Any = None,
    referer: str | None = None,
    user_agent: str | None = None,
) -> dict[str, str]:
    """Sanitize allowlisted HTTP headers for yt-dlp and ffmpeg."""
    headers: dict[str, str] = {}
    if isinstance(headers_dict, dict):
        for raw_k, raw_v in headers_dict.items():
            if not isinstance(raw_k, str) or raw_v is None:
                continue
            canon = ALLOWED_HEADERS.get(raw_k.strip().lower())
            if not canon:
                continue
            cleaned_v = re.sub(r"[\r\n]+", " ", str(raw_v)).strip()
            if cleaned_v:
                headers[canon] = cleaned_v

    if "User-Agent" not in headers:
        ua = re.sub(r"[\r\n]+", " ", str(user_agent or DEFAULT_UA)).strip()
        headers["User-Agent"] = ua or DEFAULT_UA

    if "Referer" not in headers and referer:
        try:
            headers["Referer"] = validate_url(referer)
        except ValueError:
            pass
    return headers


def _resolve_title(info_title: str | None, payload_title: Any, fallback: str = "captur_midia") -> str:
    raw_info = str(info_title or "").strip()
    raw_payload = str(payload_title or "").strip()
    if raw_info.lower() in GENERIC_STREAM_TITLES and raw_payload and raw_payload.lower() not in GENERIC_STREAM_TITLES:
        return raw_payload
    if raw_info:
        return raw_info
    if raw_payload and raw_payload.lower() not in GENERIC_STREAM_TITLES:
        return raw_payload
    return fallback


def _write_cookiefile(cookies_list: Any, target_dir: Path) -> Path | None:
    """Write scoped browser cookies to a temporary Netscape cookiefile."""
    if not isinstance(cookies_list, list) or not cookies_list:
        return None
    lines = ["# Netscape HTTP Cookie File\n"]
    default_exp = int(time.time()) + 86400
    count = 0
    for item in cookies_list:
        if not isinstance(item, dict):
            continue
        domain = re.sub(r"[\t\r\n]+", "", str(item.get("domain") or "")).strip()
        name = re.sub(r"[\t\r\n]+", "", str(item.get("name") or "")).strip()
        value = re.sub(r"[\t\r\n]+", "", str(item.get("value") or ""))
        if not domain or not name:
            continue
        flag = "TRUE" if domain.startswith(".") else "FALSE"
        path = re.sub(r"[\t\r\n]+", "", str(item.get("path") or "/")).strip() or "/"
        secure = "TRUE" if item.get("secure") else "FALSE"
        raw_exp = item.get("expirationDate")
        if isinstance(raw_exp, (int, float)) and raw_exp > 0:
            exp = int(raw_exp)
        else:
            exp = default_exp
        lines.append(f"{domain}\t{flag}\t{path}\t{secure}\t{exp}\t{name}\t{value}\n")
        count += 1
    if count == 0:
        return None
    target_dir.mkdir(parents=True, exist_ok=True)
    cookie_path = target_dir / "cookies.txt"
    cookie_path.write_text("".join(lines), encoding="utf-8")
    return cookie_path


def _cookies_to_header_for_url(cookies_list: Any, url: str) -> str:
    """Build a Cookie header string filtered to the given URL's host and path."""
    if not isinstance(cookies_list, list) or not cookies_list:
        return ""
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    req_path = parsed.path or "/"
    pairs: list[str] = []
    for item in cookies_list:
        if not isinstance(item, dict):
            continue
        domain = str(item.get("domain") or "").strip().lower()
        name = re.sub(r"[\r\n;]+", "", str(item.get("name") or "")).strip()
        value = re.sub(r"[\r\n]+", "", str(item.get("value") or ""))
        if not domain or not name:
            continue
        if domain.startswith("."):
            bare = domain[1:]
            host_match = host == bare or host.endswith(domain)
        else:
            host_match = host == domain
        if not host_match:
            continue
        cpath = str(item.get("path") or "/")
        if not req_path.startswith(cpath):
            continue
        pairs.append(f"{name}={value}")
    return "; ".join(pairs)


def _headers_without_cookie(headers: dict[str, str], has_cookiefile: bool) -> dict[str, str]:
    if not has_cookiefile:
        return headers
    return {k: v for k, v in headers.items() if k != "Cookie"}


def _build_ffmpeg_header_args(headers: dict[str, str]) -> list[str]:
    args: list[str] = []
    other_lines: list[str] = []
    for k, v in headers.items():
        if k.lower() == "user-agent":
            args.extend(["-user_agent", v])
        else:
            other_lines.append(f"{k}: {v}\r\n")
    if other_lines:
        args.extend(["-headers", "".join(other_lines)])
    return args


def _translate_error(err: Exception) -> str:
    msg = str(err)
    low = msg.lower()
    if "drm" in low:
        return "Este vídeo possui proteção DRM e não pode ser baixado."
    if "unsupported url" in low and any(
        token in low for token in ("openid-connect", "sso.", "/login", "/auth", "callback")
    ):
        return (
            "Esta página redirecionou para login (SSO). Dê play no vídeo por 1 segundo, "
            "clique em 'Atualizar' e selecione o stream detectado (HLS/MP4) em 'Fonte detectada'."
        )
    if "private video" in low or "sign in" in low or "login" in low:
        return "Este conteúdo exige login ou é privado e não pôde ser acessado."
    if "unsupported url" in low:
        return "Este link não é suportado diretamente ou não contém mídia detectável."
    if "http error 403" in low or "403 forbidden" in low:
        return "Acesso negado (403) pelo site de origem. Dê play no vídeo e clique em 'Atualizar' para capturar os headers."
    if "http error 404" in low or "404 not found" in low:
        return "Mídia não encontrada (404)."
    if "timed out" in low or "timeout" in low:
        return "Tempo limite esgotado ao conectar ao site."
    return msg


def analyze_url(
    url: str,
    referer: str | None = None,
    user_agent: str | None = None,
    headers: dict[str, Any] | None = None,
    cookies: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Extract metadata and available resolutions for a media/page URL."""
    clean_url = validate_url(url)
    clean_headers = _sanitize_headers(headers, referer=referer, user_agent=user_agent)
    with tempfile.TemporaryDirectory(prefix="captur_an_") as tmp_str:
        cookie_path = _write_cookiefile(cookies, Path(tmp_str))
        ydl_opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "skip_download": True,
            "http_headers": _headers_without_cookie(clean_headers, bool(cookie_path)),
            "socket_timeout": 20,
        }
        if cookie_path:
            ydl_opts["cookiefile"] = str(cookie_path)
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(clean_url, download=False)
        except Exception as exc:
            raise RuntimeError(_translate_error(exc)) from exc

    if not info:
        raise RuntimeError("Não foi possível obter informações dessa URL.")

    if "entries" in info and info["entries"]:
        first = next((e for e in info["entries"] if e), None)
        if first:
            info = first

    formats = info.get("formats") or []
    heights: set[int] = set()
    has_video = False
    has_audio = False
    for fmt in formats:
        vcodec = fmt.get("vcodec")
        acodec = fmt.get("acodec")
        if vcodec and vcodec != "none":
            has_video = True
            h = fmt.get("height")
            if isinstance(h, (int, float)) and h > 0:
                heights.add(int(h))
        if acodec and acodec != "none":
            has_audio = True

    # Direct single-file URLs sometimes omit vcodec/acodec metadata
    if not formats and info.get("url"):
        ext = (info.get("ext") or "").lower()
        if ext in ("mp3", "m4a", "wav", "ogg", "opus", "aac", "flac"):
            has_audio = True
        else:
            has_video = True
            has_audio = True

    sorted_heights = sorted(heights, reverse=True)
    return {
        "title": info.get("title") or "Mídia sem título",
        "uploader": info.get("uploader") or info.get("channel") or "",
        "duration": info.get("duration"),
        "thumbnail": info.get("thumbnail") or "",
        "site": info.get("extractor_key") or info.get("extractor") or "Web",
        "webpage_url": info.get("webpage_url") or clean_url,
        "resolutions": sorted_heights,
        "has_video": has_video,
        "has_audio": has_audio,
    }


def _run_ffmpeg(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        shell=False,
        creationflags=creationflags,
    )


class DownloadManager:
    """Manages asynchronous download jobs and progress tracking."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._cancel_events: dict[str, threading.Event] = {}

    def list_jobs(self, limit: int = 25) -> list[dict[str, Any]]:
        with self._lock:
            ordered = sorted(
                self._jobs.values(),
                key=lambda j: j["created_at"],
                reverse=True,
            )
            return [dict(j) for j in ordered[:limit]]

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return dict(job) if job else None

    def has_active_jobs(self) -> bool:
        with self._lock:
            return any(
                j.get("status") in ("queued", "downloading", "processing")
                for j in self._jobs.values()
            )

    def cancel_or_remove_job(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return False
            ev = self._cancel_events.get(job_id)
            if job["status"] in ("queued", "downloading", "processing"):
                if ev:
                    ev.set()
                job["status"] = "cancelled"
                job["error"] = "Cancelado pelo usuário."
                job["updated_at"] = time.time()
            else:
                self._jobs.pop(job_id, None)
                self._cancel_events.pop(job_id, None)
            return True

    def start_job(self, payload: dict[str, Any]) -> dict[str, Any]:
        mode = str(payload.get("mode") or "video_audio").strip()
        if mode not in ("video_audio", "audio", "video_only", "thumbnail", "frame", "transcribe"):
            raise ValueError(f"Modo inválido: {mode}")

        url = validate_url(str(payload.get("url") or ""))
        job_id = uuid.uuid4().hex[:12]
        now = time.time()
        job: dict[str, Any] = {
            "id": job_id,
            "url": url,
            "mode": mode,
            "title": str(payload.get("title") or "").strip() or "Preparando...",
            "status": "queued",
            "stage": "",
            "percent": 0.0,
            "speed": "",
            "eta": "",
            "filename": "",
            "filepath": "",
            "error": "",
            "created_at": now,
            "updated_at": now,
        }
        cancel_event = threading.Event()
        with self._lock:
            self._jobs[job_id] = job
            self._cancel_events[job_id] = cancel_event

        worker = threading.Thread(
            target=self._run_job,
            args=(job_id, payload, cancel_event),
            daemon=True,
        )
        worker.start()
        return dict(job)

    def _update_job(self, job_id: str, **fields: Any) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return
            job.update(fields)
            job["updated_at"] = time.time()

    def _run_job(self, job_id: str, payload: dict[str, Any], cancel_event: threading.Event) -> None:
        mode = str(payload.get("mode") or "video_audio").strip()
        try:
            ffmpeg_path = get_ffmpeg_path()
            if not ffmpeg_path:
                raise RuntimeError(
                    "FFmpeg não encontrado. Execute setup.ps1 para instalar as dependências."
                )

            out_dir = get_download_dir()
            headers = _sanitize_headers(
                payload.get("headers"),
                referer=payload.get("referer"),
                user_agent=payload.get("user_agent"),
            )

            if mode == "video_audio":
                final_path = self._download_video_audio(job_id, payload, out_dir, ffmpeg_path, headers, cancel_event)
            elif mode == "audio":
                final_path = self._download_audio(job_id, payload, out_dir, ffmpeg_path, headers, cancel_event)
            elif mode == "video_only":
                final_path = self._download_video_only(job_id, payload, out_dir, ffmpeg_path, headers, cancel_event)
            elif mode == "thumbnail":
                final_path = self._download_thumbnail(job_id, payload, out_dir, ffmpeg_path, headers, cancel_event)
            elif mode == "transcribe":
                final_path = self._transcribe_media(job_id, payload, out_dir, ffmpeg_path, headers, cancel_event)
            else:
                final_path = self._capture_frame(job_id, payload, out_dir, ffmpeg_path, headers, cancel_event)

            if cancel_event.is_set():
                raise DownloadCancelled()

            self._update_job(
                job_id,
                status="done",
                percent=100.0,
                speed="",
                eta="",
                filename=final_path.name,
                filepath=str(final_path),
            )
        except DownloadCancelled:
            self._update_job(job_id, status="cancelled", error="Cancelado pelo usuário.")
        except Exception as exc:
            if cancel_event.is_set():
                self._update_job(job_id, status="cancelled", error="Cancelado pelo usuário.")
            else:
                self._update_job(job_id, status="error", error=_translate_error(exc))

    def _make_hooks(self, job_id: str, cancel_event: threading.Event):
        recorded_files: list[Path] = []

        def progress_hook(d: dict[str, Any]) -> None:
            if cancel_event.is_set():
                raise DownloadCancelled()
            status = d.get("status")
            if status == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                downloaded = d.get("downloaded_bytes") or 0
                pct = (downloaded / total * 100.0) if total > 0 else 0.0
                spd = d.get("_speed_str") or ""
                eta = d.get("_eta_str") or ""
                info_dict = d.get("info_dict") or {}
                title = info_dict.get("title")
                updates: dict[str, Any] = {
                    "status": "downloading",
                    "percent": round(min(99.0, max(0.0, pct)), 1),
                    "speed": re.sub(r"\x1b\[[0-9;]*m", "", str(spd)).strip(),
                    "eta": re.sub(r"\x1b\[[0-9;]*m", "", str(eta)).strip(),
                }
                if title:
                    updates["title"] = title
                self._update_job(job_id, **updates)
            elif status == "finished":
                fn = d.get("filename")
                if fn:
                    recorded_files.append(Path(fn))
                self._update_job(job_id, status="processing", percent=99.0, speed="", eta="")

        def postprocessor_hook(d: dict[str, Any]) -> None:
            if cancel_event.is_set():
                raise DownloadCancelled()
            if d.get("status") == "finished":
                fp = (d.get("info_dict") or {}).get("filepath")
                if fp:
                    recorded_files.append(Path(fp))

        return progress_hook, postprocessor_hook, recorded_files

    def _extract_title_and_run(
        self,
        url: str,
        ydl_opts: dict[str, Any],
        target_dir: Path,
        recorded_files: list[Path],
    ) -> tuple[str, Path]:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            if "entries" in info and info["entries"]:
                info = next((e for e in info["entries"] if e), info)
            title = info.get("title") or "captur_midia"

            # Find final file reliably
            candidates: list[Path] = []
            for req in info.get("requested_downloads") or []:
                fp = req.get("filepath")
                if fp and Path(fp).exists():
                    candidates.append(Path(fp))
            for fp in reversed(recorded_files):
                if fp.exists():
                    candidates.append(fp)
            if not candidates:
                prepared = Path(ydl.prepare_filename(info))
                if prepared.exists():
                    candidates.append(prepared)
                else:
                    # Scan target_dir for newest file
                    files = [p for p in target_dir.iterdir() if p.is_file()]
                    if files:
                        candidates.append(max(files, key=lambda p: p.stat().st_mtime))

            if not candidates:
                raise RuntimeError("O arquivo baixado não foi localizado após o download.")
            return title, candidates[0]

    def _download_video_audio(
        self,
        job_id: str,
        payload: dict[str, Any],
        out_dir: Path,
        ffmpeg_path: str,
        headers: dict[str, str],
        cancel_event: threading.Event,
    ) -> Path:
        url = validate_url(str(payload["url"]))
        quality = str(payload.get("quality") or "best").strip().lower()
        fmt = str(payload.get("format") or "mp4").strip().lower()
        if fmt not in ("mp4", "mkv"):
            fmt = "mp4"

        if quality != "best" and quality.isdigit():
            q = int(quality)
            fmt_selector = f"bestvideo[height<={q}]+bestaudio/best[height<={q}]/best"
        else:
            fmt_selector = "bestvideo+bestaudio/best"

        tmp_dir = out_dir / f".captur_tmp_{job_id}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        cookie_path = _write_cookiefile(payload.get("cookies"), tmp_dir)
        progress_hook, pp_hook, recorded = self._make_hooks(job_id, cancel_event)

        ydl_opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "format": fmt_selector,
            "merge_output_format": fmt,
            "ffmpeg_location": str(Path(ffmpeg_path).parent),
            "outtmpl": str(tmp_dir / "%(title).100s.%(ext)s"),
            "restrictfilenames": False,
            "windowsfilenames": True,
            "http_headers": _headers_without_cookie(headers, bool(cookie_path)),
            "progress_hooks": [progress_hook],
            "postprocessor_hooks": [pp_hook],
        }
        if cookie_path:
            ydl_opts["cookiefile"] = str(cookie_path)
        if fmt == "mp4":
            ydl_opts["format_sort"] = ["vcodec:h264", "acodec:aac", "ext:mp4:m4a"]

        try:
            title, downloaded_file = self._extract_title_and_run(url, ydl_opts, tmp_dir, recorded)
            resolved_title = _resolve_title(title, payload.get("title"))
            stem = sanitize_filename(resolved_title)
            final_ext = downloaded_file.suffix.lstrip(".") or fmt
            final_path = unique_filepath(out_dir, stem, final_ext)
            shutil.move(str(downloaded_file), str(final_path))
            return final_path
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def _download_audio(
        self,
        job_id: str,
        payload: dict[str, Any],
        out_dir: Path,
        ffmpeg_path: str,
        headers: dict[str, str],
        cancel_event: threading.Event,
    ) -> Path:
        url = validate_url(str(payload["url"]))
        fmt = str(payload.get("format") or "mp3").strip().lower()
        if fmt not in ("mp3", "m4a", "wav", "opus"):
            fmt = "mp3"
        bitrate = str(payload.get("bitrate") or "192").strip()
        if bitrate not in ("320", "192", "128"):
            bitrate = "192"

        tmp_dir = out_dir / f".captur_tmp_{job_id}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        cookie_path = _write_cookiefile(payload.get("cookies"), tmp_dir)
        progress_hook, pp_hook, recorded = self._make_hooks(job_id, cancel_event)

        pp: dict[str, Any] = {
            "key": "FFmpegExtractAudio",
            "preferredcodec": fmt,
        }
        if fmt != "wav":
            pp["preferredquality"] = bitrate

        ydl_opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "format": "bestaudio/best",
            "ffmpeg_location": str(Path(ffmpeg_path).parent),
            "outtmpl": str(tmp_dir / "%(title).100s.%(ext)s"),
            "windowsfilenames": True,
            "http_headers": _headers_without_cookie(headers, bool(cookie_path)),
            "postprocessors": [pp],
            "progress_hooks": [progress_hook],
            "postprocessor_hooks": [pp_hook],
        }
        if cookie_path:
            ydl_opts["cookiefile"] = str(cookie_path)

        try:
            title, downloaded_file = self._extract_title_and_run(url, ydl_opts, tmp_dir, recorded)
            resolved_title = _resolve_title(title, payload.get("title"))
            stem = sanitize_filename(resolved_title)
            final_ext = downloaded_file.suffix.lstrip(".") or fmt
            final_path = unique_filepath(out_dir, stem, final_ext)
            shutil.move(str(downloaded_file), str(final_path))
            return final_path
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def _download_video_only(
        self,
        job_id: str,
        payload: dict[str, Any],
        out_dir: Path,
        ffmpeg_path: str,
        headers: dict[str, str],
        cancel_event: threading.Event,
    ) -> Path:
        url = validate_url(str(payload["url"]))
        quality = str(payload.get("quality") or "best").strip().lower()
        fmt = str(payload.get("format") or "mp4").strip().lower()
        if fmt not in ("mp4", "webm"):
            fmt = "mp4"

        if quality != "best" and quality.isdigit():
            q = int(quality)
            fmt_selector = f"bestvideo[height<={q}]/best[height<={q}]/best"
        else:
            fmt_selector = "bestvideo/best"

        tmp_dir = out_dir / f".captur_tmp_{job_id}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        cookie_path = _write_cookiefile(payload.get("cookies"), tmp_dir)
        progress_hook, pp_hook, recorded = self._make_hooks(job_id, cancel_event)

        ydl_opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "format": fmt_selector,
            "ffmpeg_location": str(Path(ffmpeg_path).parent),
            "outtmpl": str(tmp_dir / "%(title).100s.%(ext)s"),
            "windowsfilenames": True,
            "http_headers": _headers_without_cookie(headers, bool(cookie_path)),
            "progress_hooks": [progress_hook],
            "postprocessor_hooks": [pp_hook],
        }
        if cookie_path:
            ydl_opts["cookiefile"] = str(cookie_path)
        if fmt == "mp4":
            ydl_opts["format_sort"] = ["vcodec:h264", "ext:mp4"]

        try:
            title, downloaded_file = self._extract_title_and_run(url, ydl_opts, tmp_dir, recorded)
            if cancel_event.is_set():
                raise DownloadCancelled()

            resolved_title = _resolve_title(title, payload.get("title"))
            self._update_job(job_id, status="processing", title=resolved_title, percent=99.0)
            stem = sanitize_filename(resolved_title) + "_sem-audio"
            final_path = unique_filepath(out_dir, stem, fmt)

            # First try lossless stream copy with audio stripped (-an)
            res = _run_ffmpeg(
                [ffmpeg_path, "-y", "-i", str(downloaded_file), "-c:v", "copy", "-an", str(final_path)]
            )
            if res.returncode != 0 or not final_path.exists() or final_path.stat().st_size == 0:
                if final_path.exists():
                    final_path.unlink(missing_ok=True)
                if fmt == "webm":
                    cmd = [
                        ffmpeg_path, "-y", "-i", str(downloaded_file),
                        "-c:v", "libvpx-vp9", "-crf", "30", "-b:v", "0", "-an", str(final_path),
                    ]
                else:
                    cmd = [
                        ffmpeg_path, "-y", "-i", str(downloaded_file),
                        "-c:v", "libx264", "-preset", "fast", "-crf", "20", "-an", str(final_path),
                    ]
                res2 = _run_ffmpeg(cmd)
                if res2.returncode != 0 or not final_path.exists():
                    raise RuntimeError(f"Falha ao remover áudio com FFmpeg: {res2.stderr[-300:]}")
            return final_path
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def _download_thumbnail(
        self,
        job_id: str,
        payload: dict[str, Any],
        out_dir: Path,
        ffmpeg_path: str,
        headers: dict[str, str],
        cancel_event: threading.Event,
    ) -> Path:
        url = validate_url(str(payload["url"]))
        fmt = str(payload.get("format") or "jpg").strip().lower()
        if fmt not in ("jpg", "png", "webp"):
            fmt = "jpg"

        thumb_url = str(payload.get("thumbnail_url") or "").strip()
        title = str(payload.get("title") or "").strip()
        cookies = payload.get("cookies")

        tmp_dir = out_dir / f".captur_tmp_{job_id}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        try:
            cookie_path = _write_cookiefile(cookies, tmp_dir)
            self._update_job(job_id, status="downloading", percent=25.0)
            if not thumb_url:
                ydl_opts: dict[str, Any] = {
                    "quiet": True,
                    "no_warnings": True,
                    "noplaylist": True,
                    "skip_download": True,
                    "http_headers": _headers_without_cookie(headers, bool(cookie_path)),
                }
                if cookie_path:
                    ydl_opts["cookiefile"] = str(cookie_path)
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    info = ydl.extract_info(url, download=False)
                if "entries" in info and info["entries"]:
                    info = next((e for e in info["entries"] if e), info)
                thumb_url = info.get("thumbnail") or ""
                if not title or title == "Preparando...":
                    title = info.get("title") or "thumbnail"

            if not thumb_url:
                raise RuntimeError("Nenhuma thumbnail encontrada para este vídeo.")
            thumb_url = validate_url(thumb_url)
            if cancel_event.is_set():
                raise DownloadCancelled()

            thumb_headers = dict(headers)
            if "Cookie" not in thumb_headers and cookies:
                c_str = _cookies_to_header_for_url(cookies, thumb_url)
                if c_str:
                    thumb_headers["Cookie"] = c_str
            req = urllib.request.Request(thumb_url, headers=thumb_headers)
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = resp.read()
            tmp_in = tmp_dir / "thumb_input"
            tmp_in.write_bytes(data)

            self._update_job(job_id, status="processing", title=title or "thumbnail", percent=80.0)
            stem = sanitize_filename(title or "thumbnail") + "_thumb"
            final_path = unique_filepath(out_dir, stem, fmt)

            cmd = [ffmpeg_path, "-y", "-i", str(tmp_in)]
            if fmt == "jpg":
                cmd.extend(["-q:v", "2"])
            cmd.append(str(final_path))
            res = _run_ffmpeg(cmd)
            if res.returncode != 0 or not final_path.exists():
                raise RuntimeError(f"Falha ao converter thumbnail: {res.stderr[-300:]}")
            return final_path
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def _capture_frame(
        self,
        job_id: str,
        payload: dict[str, Any],
        out_dir: Path,
        ffmpeg_path: str,
        headers: dict[str, str],
        cancel_event: threading.Event,
    ) -> Path:
        url = validate_url(str(payload["url"]))
        fmt = str(payload.get("format") or "png").strip().lower()
        if fmt not in ("png", "jpg"):
            fmt = "png"
        try:
            ts = max(0.0, float(payload.get("timestamp") or 0.0))
        except (TypeError, ValueError):
            ts = 0.0

        title = str(payload.get("title") or "").strip()
        cookies = payload.get("cookies")
        self._update_job(job_id, status="downloading", percent=25.0)

        stream_url = url
        stream_headers = dict(headers)
        tmp_dir = out_dir / f".captur_tmp_{job_id}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        try:
            cookie_path = _write_cookiefile(cookies, tmp_dir)
            ydl_opts: dict[str, Any] = {
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "skip_download": True,
                "format": "bestvideo/best",
                "http_headers": _headers_without_cookie(headers, bool(cookie_path)),
            }
            if cookie_path:
                ydl_opts["cookiefile"] = str(cookie_path)
            try:
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    info = ydl.extract_info(url, download=False)
                if "entries" in info and info["entries"]:
                    info = next((e for e in info["entries"] if e), info)
                title = _resolve_title(info.get("title"), payload.get("title"), fallback="frame")
                extracted_url = info.get("url")
                if not extracted_url and info.get("requested_formats"):
                    extracted_url = info["requested_formats"][0].get("url")
                if extracted_url:
                    stream_url = extracted_url
                if info.get("http_headers"):
                    for k, v in info["http_headers"].items():
                        if k not in stream_headers or k.lower() == "user-agent":
                            stream_headers[k] = v
            except Exception:
                if not title or title == "Preparando...":
                    title = "frame"
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        if "Cookie" not in stream_headers and cookies:
            c_str = _cookies_to_header_for_url(cookies, stream_url)
            if c_str:
                stream_headers["Cookie"] = c_str

        if cancel_event.is_set():
            raise DownloadCancelled()

        self._update_job(job_id, status="processing", title=title, percent=70.0)
        ts_label = f"{int(ts)}s"
        stem = sanitize_filename(title) + f"_frame_{ts_label}"
        final_path = unique_filepath(out_dir, stem, fmt)

        cmd = [ffmpeg_path, "-y"]
        cmd.extend(_build_ffmpeg_header_args(stream_headers))
        if ts > 0:
            cmd.extend(["-ss", f"{ts:.3f}"])
        cmd.extend(["-i", stream_url, "-frames:v", "1"])
        if fmt == "jpg":
            cmd.extend(["-q:v", "2"])
        cmd.append(str(final_path))

        res = _run_ffmpeg(cmd)
        if res.returncode != 0 or not final_path.exists() or final_path.stat().st_size == 0:
            raise RuntimeError(f"Falha ao capturar frame do vídeo: {res.stderr[-300:]}")
        return final_path

    def _transcribe_media(
        self,
        job_id: str,
        payload: dict[str, Any],
        out_dir: Path,
        ffmpeg_path: str,
        headers: dict[str, str],
        cancel_event: threading.Event,
    ) -> Path:
        url = validate_url(str(payload["url"]))
        fmt = "md" if str(payload.get("format") or "txt").strip().lower() == "md" else "txt"
        style = str(payload.get("style") or "clean").strip().lower()
        if style not in ("clean", "timestamps", "summary"):
            style = "clean"
        language = str(payload.get("language") or "pt-BR").strip()
        if language not in ("pt-BR", "auto", "en"):
            language = "pt-BR"
        raw_model = str(payload.get("model") or "").strip()
        model = raw_model if is_valid_model_id(raw_model) else get_gemini_model()
        prefer_subtitles = bool(payload.get("prefer_subtitles"))
        subtitle_url = str(payload.get("subtitle_url") or "").strip()
        cookies = payload.get("cookies")

        # Path A: optional ready subtitle (.vtt/.srt) without calling Gemini API
        if prefer_subtitles and subtitle_url:
            try:
                clean_sub_url = validate_url(subtitle_url)
                self._update_job(
                    job_id,
                    status="processing",
                    stage="Baixando legenda pronta...",
                    percent=40.0,
                )
                sub_headers = _sanitize_headers(
                    payload.get("subtitle_headers"),
                    referer=headers.get("Referer"),
                    user_agent=headers.get("User-Agent"),
                )
                if "Cookie" not in sub_headers and cookies:
                    c_str = _cookies_to_header_for_url(cookies, clean_sub_url)
                    if c_str:
                        sub_headers["Cookie"] = c_str
                req = urllib.request.Request(clean_sub_url, headers=sub_headers)
                with urllib.request.urlopen(req, timeout=20) as resp:
                    raw_sub = resp.read().decode("utf-8", errors="replace")
                cleaned_sub = clean_subtitle_text(raw_sub)
                if cleaned_sub:
                    resolved_title = _resolve_title("", payload.get("title"), fallback="transcricao")
                    doc = format_transcript_document(
                        title=resolved_title,
                        source_url=url,
                        text=cleaned_sub,
                        fmt=fmt,
                        model_label="Legenda da página (.vtt/.srt)",
                    )
                    final_path = unique_filepath(out_dir, sanitize_filename(resolved_title), fmt)
                    final_path.write_text(doc, encoding="utf-8")
                    return final_path
            except Exception:
                pass

        # Path B: download audio temporarily -> transcribe with Gemini API -> delete temp audio
        api_key = get_gemini_api_key()
        if not api_key:
            raise ValueError(
                "Configure sua chave da API do Gemini em Configurações (⚙) antes de transcrever."
            )

        tmp_dir = out_dir / f".captur_tmp_{job_id}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        cookie_path = _write_cookiefile(cookies, tmp_dir)
        progress_hook, pp_hook, recorded = self._make_hooks(job_id, cancel_event)

        def scaled_hook(d: dict[str, Any]) -> None:
            progress_hook(d)
            if d.get("status") == "downloading":
                job_now = self.get_job(job_id) or {}
                raw_pct = float(job_now.get("percent") or 0.0)
                self._update_job(
                    job_id,
                    percent=round(min(40.0, raw_pct * 0.4), 1),
                    stage="Baixando áudio temporário...",
                )

        ydl_opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "format": "bestaudio/best",
            "ffmpeg_location": str(Path(ffmpeg_path).parent),
            "outtmpl": str(tmp_dir / "%(title).100s.%(ext)s"),
            "windowsfilenames": True,
            "http_headers": _headers_without_cookie(headers, bool(cookie_path)),
            "progress_hooks": [scaled_hook],
            "postprocessor_hooks": [pp_hook],
        }
        if cookie_path:
            ydl_opts["cookiefile"] = str(cookie_path)

        try:
            self._update_job(job_id, status="downloading", stage="Baixando áudio temporário...", percent=5.0)
            title, downloaded_audio = self._extract_title_and_run(url, ydl_opts, tmp_dir, recorded)
            if cancel_event.is_set():
                raise DownloadCancelled()

            resolved_title = _resolve_title(title, payload.get("title"), fallback="transcricao")
            self._update_job(job_id, status="processing", title=resolved_title, percent=42.0)

            def on_progress(pct: float, stage: str) -> None:
                self._update_job(job_id, status="processing", percent=round(pct, 1), stage=stage)

            def check_cancel() -> None:
                if cancel_event.is_set():
                    raise DownloadCancelled()

            transcript_text = transcribe_audio_with_gemini(
                audio_path=downloaded_audio,
                ffmpeg_path=ffmpeg_path,
                tmp_dir=tmp_dir,
                api_key=api_key,
                model=model,
                style=style,
                language=language,
                title=resolved_title,
                progress_cb=on_progress,
                cancel_check=check_cancel,
            )

            doc = format_transcript_document(
                title=resolved_title,
                source_url=url,
                text=transcript_text,
                fmt=fmt,
                model_label=f"Google Gemini ({model})",
            )
            final_path = unique_filepath(out_dir, sanitize_filename(resolved_title), fmt)
            final_path.write_text(doc, encoding="utf-8")
            return final_path
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
