"""Core media analysis and download engine for Captur companion server."""
from __future__ import annotations

import importlib.metadata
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

_yt_dlp_mod: Any = None


def _get_yt_dlp() -> Any:
    """Import yt_dlp lazily so the HTTP companion server boots in <0.3s."""
    global _yt_dlp_mod
    if _yt_dlp_mod is None:
        import yt_dlp as _mod

        _yt_dlp_mod = _mod
    return _yt_dlp_mod


def get_ytdlp_version() -> str:
    """Return installed yt-dlp version without forcing a full module import."""
    try:
        return importlib.metadata.version("yt-dlp")
    except Exception:
        if _yt_dlp_mod is not None:
            return str(_yt_dlp_mod.version.__version__)
        return "installed"

from transcriber import (
    DEFAULT_GEMINI_MODEL,
    clean_subtitle_text,
    format_transcript_document,
    is_valid_model_id,
    list_gemini_models,
    summarize_transcript_with_gemini,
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


def set_gemini_model(model: str) -> str:
    """Persist the last selected/used Gemini model when valid."""
    clean = str(model or "").strip()
    if not is_valid_model_id(clean):
        return get_gemini_model()
    cfg = load_config()
    if cfg.get("gemini_model") != clean:
        cfg["gemini_model"] = clean
        try:
            save_config(cfg)
        except OSError:
            pass
    return clean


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


KNOWN_MEDIA_EXTS = {
    "mp4", "webm", "mkv", "mov", "m4v", "m4a", "mp3", "wav",
    "ogg", "opus", "aac", "flac", "m3u8", "mpd", "bin", "ts",
}


def _strip_matching_ext(name: str, ext: str) -> str:
    """Strip trailing matching or known media extensions (e.g. .mp4.txt -> stem)."""
    text = str(name or "").strip()
    clean_ext = str(ext or "").strip().lstrip(".").lower()
    if not text:
        return text
    for _ in range(3):
        dot = text.rfind(".")
        if dot <= 0:
            break
        tail = text[dot + 1 :].strip().lower()
        if (clean_ext and tail == clean_ext) or tail in KNOWN_MEDIA_EXTS:
            trimmed = text[:dot].strip()
            if not trimmed:
                break
            text = trimmed
        else:
            break
    return text


def _resolve_title(
    info_title: str | None,
    payload_title: Any,
    fallback: str = "captur_midia",
    custom_filename: Any = None,
) -> str:
    raw_custom = str(custom_filename or "").strip()
    if raw_custom:
        return raw_custom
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
            with _get_yt_dlp().YoutubeDL(ydl_opts) as ydl:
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
        self._retry_states: dict[str, dict[str, Any]] = {}
        self._recordings: dict[str, dict[str, Any]] = {}
        self._logger: Any = None

    def set_logger(self, logger: Any) -> None:
        """Attach a logger callable (e.g. CapturHTTPServer.log) for job error diagnostics."""
        self._logger = logger

    def _log(self, msg: str) -> None:
        logger = self._logger
        if callable(logger):
            try:
                logger(msg)
            except Exception:
                pass

    def _cleanup_retry_state(self, job_id: str) -> None:
        with self._lock:
            state = self._retry_states.pop(job_id, None)
        tmp_dir = state.get("tmp_dir") if isinstance(state, dict) else None
        if tmp_dir:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def cleanup_all_temp(self) -> None:
        """Delete all preserved temporary retry and recording directories on server shutdown."""
        with self._lock:
            retry_states = list(self._retry_states.values())
            self._retry_states.clear()
            rec_states = list(self._recordings.values())
            self._recordings.clear()
        for state in retry_states + rec_states:
            tmp_dir = state.get("tmp_dir") if isinstance(state, dict) else None
            if tmp_dir:
                shutil.rmtree(tmp_dir, ignore_errors=True)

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
            if self._recordings:
                return True
            return any(
                j.get("status") in ("queued", "downloading", "processing")
                for j in self._jobs.values()
            )

    def cancel_or_remove_job(self, job_id: str) -> bool:
        tmp_to_delete: Path | None = None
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
                job["can_retry"] = False
                job["updated_at"] = time.time()
            else:
                self._jobs.pop(job_id, None)
                self._cancel_events.pop(job_id, None)
                state = self._retry_states.pop(job_id, None)
                if state and state.get("tmp_dir"):
                    tmp_to_delete = state["tmp_dir"]
        if tmp_to_delete:
            shutil.rmtree(tmp_to_delete, ignore_errors=True)
        return True

    def clear_finished_jobs(self) -> dict[str, int]:
        """Remove finished, errored, and cancelled jobs while preserving active ones."""
        active_statuses = ("queued", "downloading", "processing")
        dirs_to_delete: list[Path] = []
        with self._lock:
            finished_ids = [
                jid for jid, job in self._jobs.items() if job.get("status") not in active_statuses
            ]
            for jid in finished_ids:
                self._jobs.pop(jid, None)
                self._cancel_events.pop(jid, None)
                state = self._retry_states.pop(jid, None)
                if state and state.get("tmp_dir"):
                    dirs_to_delete.append(state["tmp_dir"])
            result = {"removed": len(finished_ids), "remaining": len(self._jobs)}
        for tmp_dir in dirs_to_delete:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        return result

    def start_job(self, payload: dict[str, Any]) -> dict[str, Any]:
        mode = str(payload.get("mode") or "video_audio").strip()
        if mode not in ("video_audio", "audio", "video_only", "thumbnail", "frame", "transcribe"):
            raise ValueError(f"Modo inválido: {mode}")

        url = validate_url(str(payload.get("url") or ""))
        custom_filename = str(payload.get("custom_filename") or "").strip()
        job_id = uuid.uuid4().hex[:12]
        now = time.time()
        job: dict[str, Any] = {
            "id": job_id,
            "url": url,
            "mode": mode,
            "title": custom_filename or str(payload.get("title") or "").strip() or "Preparando...",
            "status": "queued",
            "stage": "",
            "percent": 0.0,
            "speed": "",
            "eta": "",
            "filename": "",
            "filepath": "",
            "error": "",
            "can_retry": False,
            "chunks_done": 0,
            "chunks_total": 0,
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
            self._update_job(job_id, status="cancelled", can_retry=False, error="Cancelado pelo usuário.")
        except Exception as exc:
            if cancel_event.is_set():
                self._update_job(job_id, status="cancelled", can_retry=False, error="Cancelado pelo usuário.")
            else:
                translated = _translate_error(exc)
                self._log(f"[job {job_id}] ERRO ({mode}): {translated} | raw={exc!r}")
                self._update_job(job_id, status="error", error=translated)

    def _make_hooks(self, job_id: str, cancel_event: threading.Event, lock_title: bool = False):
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
                if title and not lock_title:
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
        with _get_yt_dlp().YoutubeDL(ydl_opts) as ydl:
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

        custom_filename = str(payload.get("custom_filename") or "").strip()
        tmp_dir = out_dir / f".captur_tmp_{job_id}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        cookie_path = _write_cookiefile(payload.get("cookies"), tmp_dir)
        progress_hook, pp_hook, recorded = self._make_hooks(job_id, cancel_event, lock_title=bool(custom_filename))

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
            if cancel_event.is_set():
                raise DownloadCancelled()
            resolved_title = _resolve_title(title, payload.get("title"), custom_filename=custom_filename)
            actual_ext = downloaded_file.suffix.lstrip(".").lower()
            stem = sanitize_filename(_strip_matching_ext(resolved_title, fmt))
            final_path = unique_filepath(out_dir, stem, fmt)

            if actual_ext == fmt:
                shutil.move(str(downloaded_file), str(final_path))
                return final_path

            # Guarantee requested container format even on single-stream downloads (no merge)
            self._update_job(
                job_id,
                status="processing",
                title=resolved_title,
                stage=f"Convertendo para {fmt.upper()}...",
                percent=99.0,
            )
            remux_cmd = [ffmpeg_path, "-y", "-i", str(downloaded_file), "-c", "copy"]
            if fmt == "mp4":
                remux_cmd.extend(["-movflags", "+faststart"])
            remux_cmd.append(str(final_path))
            res = _run_ffmpeg(remux_cmd)
            if res.returncode != 0 or not final_path.exists() or final_path.stat().st_size == 0:
                if final_path.exists():
                    final_path.unlink(missing_ok=True)
                if fmt == "mp4":
                    transcode_cmd = [
                        ffmpeg_path,
                        "-y",
                        "-i",
                        str(downloaded_file),
                        "-c:v",
                        "libx264",
                        "-preset",
                        "fast",
                        "-crf",
                        "20",
                        "-pix_fmt",
                        "yuv420p",
                        "-c:a",
                        "aac",
                        "-b:a",
                        "192k",
                        "-movflags",
                        "+faststart",
                        str(final_path),
                    ]
                    res2 = _run_ffmpeg(transcode_cmd)
                    if res2.returncode != 0 or not final_path.exists() or final_path.stat().st_size == 0:
                        raise RuntimeError(f"Falha ao converter vídeo para MP4: {res2.stderr[-300:]}")
                else:
                    raise RuntimeError(f"Falha ao converter vídeo para MKV: {res.stderr[-300:]}")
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

        custom_filename = str(payload.get("custom_filename") or "").strip()
        tmp_dir = out_dir / f".captur_tmp_{job_id}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        cookie_path = _write_cookiefile(payload.get("cookies"), tmp_dir)
        progress_hook, pp_hook, recorded = self._make_hooks(job_id, cancel_event, lock_title=bool(custom_filename))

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
            if cancel_event.is_set():
                raise DownloadCancelled()
            resolved_title = _resolve_title(title, payload.get("title"), custom_filename=custom_filename)
            actual_ext = downloaded_file.suffix.lstrip(".").lower()
            stem = sanitize_filename(_strip_matching_ext(resolved_title, fmt))
            final_path = unique_filepath(out_dir, stem, fmt)

            if actual_ext == fmt:
                shutil.move(str(downloaded_file), str(final_path))
                return final_path

            # Guarantee requested container format even on single-stream downloads (no merge)
            self._update_job(
                job_id,
                status="processing",
                title=resolved_title,
                stage=f"Convertendo para {fmt.upper()}...",
                percent=99.0,
            )
            remux_cmd = [ffmpeg_path, "-y", "-i", str(downloaded_file), "-c", "copy"]
            if fmt == "mp4":
                remux_cmd.extend(["-movflags", "+faststart"])
            remux_cmd.append(str(final_path))
            res = _run_ffmpeg(remux_cmd)
            if res.returncode != 0 or not final_path.exists() or final_path.stat().st_size == 0:
                if final_path.exists():
                    final_path.unlink(missing_ok=True)
                if fmt == "mp4":
                    transcode_cmd = [
                        ffmpeg_path,
                        "-y",
                        "-i",
                        str(downloaded_file),
                        "-c:v",
                        "libx264",
                        "-preset",
                        "fast",
                        "-crf",
                        "20",
                        "-pix_fmt",
                        "yuv420p",
                        "-c:a",
                        "aac",
                        "-b:a",
                        "192k",
                        "-movflags",
                        "+faststart",
                        str(final_path),
                    ]
                    res2 = _run_ffmpeg(transcode_cmd)
                    if res2.returncode != 0 or not final_path.exists() or final_path.stat().st_size == 0:
                        raise RuntimeError(f"Falha ao converter vídeo para MP4: {res2.stderr[-300:]}")
                else:
                    raise RuntimeError(f"Falha ao converter vídeo para MKV: {res.stderr[-300:]}")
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

        custom_filename = str(payload.get("custom_filename") or "").strip()
        tmp_dir = out_dir / f".captur_tmp_{job_id}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        cookie_path = _write_cookiefile(payload.get("cookies"), tmp_dir)
        progress_hook, pp_hook, recorded = self._make_hooks(job_id, cancel_event, lock_title=bool(custom_filename))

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
        elif fmt == "webm":
            ydl_opts["format_sort"] = ["ext:webm", "vcodec:vp9"]

        try:
            title, downloaded_file = self._extract_title_and_run(url, ydl_opts, tmp_dir, recorded)
            if cancel_event.is_set():
                raise DownloadCancelled()

            resolved_title = _resolve_title(title, payload.get("title"), custom_filename=custom_filename)
            self._update_job(job_id, status="processing", title=resolved_title, percent=99.0)
            if custom_filename:
                stem = sanitize_filename(_strip_matching_ext(custom_filename, fmt))
            else:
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
        custom_filename = str(payload.get("custom_filename") or "").strip()
        title = custom_filename or str(payload.get("title") or "").strip()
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
                with _get_yt_dlp().YoutubeDL(ydl_opts) as ydl:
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
            if custom_filename:
                stem = sanitize_filename(_strip_matching_ext(custom_filename, fmt), fallback="thumbnail")
            else:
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
        if fmt not in ("png", "jpg", "webp"):
            fmt = "png"
        try:
            ts = max(0.0, float(payload.get("timestamp") or 0.0))
        except (TypeError, ValueError):
            ts = 0.0

        custom_filename = str(payload.get("custom_filename") or "").strip()
        title = custom_filename or str(payload.get("title") or "").strip()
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
                with _get_yt_dlp().YoutubeDL(ydl_opts) as ydl:
                    info = ydl.extract_info(url, download=False)
                if "entries" in info and info["entries"]:
                    info = next((e for e in info["entries"] if e), info)
                title = _resolve_title(
                    info.get("title"),
                    payload.get("title"),
                    fallback="frame",
                    custom_filename=custom_filename,
                )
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
        if custom_filename:
            stem = sanitize_filename(_strip_matching_ext(custom_filename, fmt), fallback="frame")
        else:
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
        if is_valid_model_id(raw_model):
            model = set_gemini_model(raw_model)
        else:
            model = get_gemini_model()
        prefer_subtitles = bool(payload.get("prefer_subtitles"))
        subtitle_url = str(payload.get("subtitle_url") or "").strip()
        custom_filename = str(payload.get("custom_filename") or "").strip()
        cookies = payload.get("cookies")
        self._update_job(job_id, style=style)
        self._log(
            f"[job {job_id}] transcribe start: style={style}, format={fmt}, "
            f"model={model}, prefer_subtitles={prefer_subtitles}, has_sub_url={bool(subtitle_url)}"
        )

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
                cleaned_sub = clean_subtitle_text(
                    raw_sub,
                    include_timestamps=(style == "timestamps"),
                )
                if cleaned_sub:
                    resolved_title = _resolve_title(
                        "",
                        payload.get("title"),
                        fallback="transcricao",
                        custom_filename=custom_filename,
                    )
                    final_text = cleaned_sub
                    model_label = "Legenda da página (.vtt/.srt)"
                    if style == "summary":
                        api_key_sub = get_gemini_api_key()
                        if not api_key_sub:
                            raise ValueError(
                                "Para gerar 'Completa + resumo', configure sua chave da API do Gemini em Configurações (⚙)."
                            )

                        def on_sub_progress(pct: float, stage: str) -> None:
                            self._update_job(job_id, status="processing", percent=round(pct, 1), stage=stage)

                        def check_sub_cancel() -> None:
                            if cancel_event.is_set():
                                raise DownloadCancelled()

                        summary_block = summarize_transcript_with_gemini(
                            transcript_text=cleaned_sub,
                            api_key=api_key_sub,
                            model=model,
                            language=language,
                            title=resolved_title,
                            progress_cb=on_sub_progress,
                            cancel_check=check_sub_cancel,
                        )
                        final_text = f"{cleaned_sub}\n\n{summary_block}".strip()
                        model_label = f"Legenda da página (.vtt/.srt) + Google Gemini ({model})"

                    doc = format_transcript_document(
                        title=resolved_title,
                        source_url=url,
                        text=final_text,
                        fmt=fmt,
                        model_label=model_label,
                    )
                    stem = sanitize_filename(_strip_matching_ext(resolved_title, fmt), fallback="transcricao")
                    final_path = unique_filepath(out_dir, stem, fmt)
                    final_path.write_text(doc, encoding="utf-8")
                    return final_path
            except (DownloadCancelled, ValueError):
                raise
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
        progress_hook, pp_hook, recorded = self._make_hooks(job_id, cancel_event, lock_title=bool(custom_filename))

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
            "format": "bestaudio/best[height<=480]/best",
            "ffmpeg_location": str(Path(ffmpeg_path).parent),
            "outtmpl": str(tmp_dir / "%(title).100s.%(ext)s"),
            "windowsfilenames": True,
            "http_headers": _headers_without_cookie(headers, bool(cookie_path)),
            "progress_hooks": [scaled_hook],
            "postprocessor_hooks": [pp_hook],
        }
        if cookie_path:
            ydl_opts["cookiefile"] = str(cookie_path)

        keep_tmp_for_retry = False
        try:
            self._update_job(job_id, status="downloading", stage="Baixando áudio temporário...", percent=5.0)
            title, downloaded_audio = self._extract_title_and_run(url, ydl_opts, tmp_dir, recorded)
            if cookie_path:
                cookie_path.unlink(missing_ok=True)
                cookie_path = None
            if cancel_event.is_set():
                raise DownloadCancelled()

            resolved_title = _resolve_title(
                title,
                payload.get("title"),
                fallback="transcricao",
                custom_filename=custom_filename,
            )
            retry_state: dict[str, Any] = {
                "tmp_dir": tmp_dir,
                "audio_path": downloaded_audio,
                "chunks": [],
                "completed_chunks": {},
                "out_dir": out_dir,
                "url": url,
                "title": resolved_title,
                "format": fmt,
                "style": style,
                "language": language,
                "model": model,
            }
            with self._lock:
                self._retry_states[job_id] = retry_state

            self._update_job(
                job_id,
                status="processing",
                title=resolved_title,
                percent=42.0,
                can_retry=False,
                chunks_done=0,
                chunks_total=0,
            )

            def on_progress(pct: float, stage: str) -> None:
                self._update_job(job_id, status="processing", percent=round(pct, 1), stage=stage)

            def check_cancel() -> None:
                if cancel_event.is_set():
                    raise DownloadCancelled()

            def on_chunks_ready(chunks: list[Path]) -> None:
                with self._lock:
                    retry_state["chunks"] = list(chunks)
                if chunks and all(p.exists() and p.stat().st_size > 0 for p in chunks):
                    try:
                        chunk_resolved = {p.resolve() for p in chunks}
                        if (
                            downloaded_audio.exists()
                            and downloaded_audio.resolve() not in chunk_resolved
                            and downloaded_audio.resolve().parent == tmp_dir.resolve()
                        ):
                            downloaded_audio.unlink(missing_ok=True)
                    except OSError:
                        pass
                self._update_job(job_id, chunks_total=len(chunks))

            def on_chunk_done(idx: int, text: str) -> None:
                with self._lock:
                    retry_state["completed_chunks"][idx] = text
                    done_count = len(retry_state["completed_chunks"])
                self._update_job(job_id, chunks_done=done_count)

            try:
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
                    on_chunks_ready=on_chunks_ready,
                    on_chunk_done=on_chunk_done,
                )
            except DownloadCancelled:
                keep_tmp_for_retry = False
                raise
            except Exception:
                if cancel_event.is_set():
                    keep_tmp_for_retry = False
                    raise DownloadCancelled()
                keep_tmp_for_retry = True
                self._update_job(job_id, can_retry=True)
                raise

            doc = format_transcript_document(
                title=resolved_title,
                source_url=url,
                text=transcript_text,
                fmt=fmt,
                model_label=f"Google Gemini ({model})",
            )
            final_path = unique_filepath(
                out_dir,
                sanitize_filename(_strip_matching_ext(resolved_title, fmt), fallback="transcricao"),
                fmt,
            )
            final_path.write_text(doc, encoding="utf-8")
            self._update_job(job_id, can_retry=False, stage="")
            return final_path
        finally:
            if cookie_path:
                cookie_path.unlink(missing_ok=True)
            if not keep_tmp_for_retry:
                with self._lock:
                    self._retry_states.pop(job_id, None)
                shutil.rmtree(tmp_dir, ignore_errors=True)

    def retry_job(self, job_id: str, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
        """Resume a failed transcription job from preserved audio/chunks without re-downloading."""
        opts = overrides if isinstance(overrides, dict) else {}
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                raise KeyError("Download não encontrado.")
            if job.get("status") != "error":
                raise ValueError("Apenas transcrições com erro podem ser retomadas.")
            retry_state = self._retry_states.get(job_id)
            if not retry_state:
                raise ValueError("Áudio temporário não está mais disponível. Inicie a transcrição novamente.")

            audio_path: Path | None = retry_state.get("audio_path")
            chunks: list[Path] = list(retry_state.get("chunks") or [])
            has_chunks = bool(chunks) and all(p.exists() and p.stat().st_size > 0 for p in chunks)
            has_audio = bool(audio_path and audio_path.exists() and audio_path.stat().st_size > 0)
            if not has_chunks and not has_audio:
                raise ValueError("Áudio temporário não está mais disponível. Inicie a transcrição novamente.")

            raw_model = str(opts.get("model") or "").strip()
            if is_valid_model_id(raw_model):
                retry_state["model"] = set_gemini_model(raw_model)

            raw_fmt = str(opts.get("format") or "").strip().lower()
            if raw_fmt in ("txt", "md"):
                retry_state["format"] = raw_fmt

            raw_style = str(opts.get("style") or "").strip().lower()
            if raw_style in ("clean", "timestamps", "summary") and raw_style != retry_state.get("style"):
                retry_state["style"] = raw_style
                retry_state["completed_chunks"] = {}

            raw_lang = str(opts.get("language") or "").strip()
            if raw_lang in ("pt-BR", "auto", "en") and raw_lang != retry_state.get("language"):
                retry_state["language"] = raw_lang
                retry_state["completed_chunks"] = {}

            cancel_event = threading.Event()
            self._cancel_events[job_id] = cancel_event
            job["status"] = "processing"
            job["stage"] = "Retomando transcrição..."
            job["error"] = ""
            job["can_retry"] = False
            job["percent"] = max(45.0, float(job.get("percent") or 45.0))
            job["chunks_done"] = len(retry_state.get("completed_chunks") or {})
            job["updated_at"] = time.time()
            snapshot = dict(job)

        worker = threading.Thread(
            target=self._run_retry_transcribe,
            args=(job_id, retry_state, cancel_event),
            daemon=True,
        )
        worker.start()
        return snapshot

    def _run_retry_transcribe(
        self,
        job_id: str,
        retry_state: dict[str, Any],
        cancel_event: threading.Event,
    ) -> None:
        keep_tmp_for_retry = False
        tmp_dir: Path = retry_state["tmp_dir"]
        try:
            ffmpeg_path = get_ffmpeg_path()
            if not ffmpeg_path:
                raise RuntimeError("FFmpeg não encontrado. Execute setup.ps1 para instalar as dependências.")
            api_key = get_gemini_api_key()
            if not api_key:
                raise ValueError(
                    "Configure sua chave da API do Gemini em Configurações (⚙) antes de transcrever."
                )

            with self._lock:
                existing_chunks = list(retry_state.get("chunks") or [])
                completed_chunks = dict(retry_state.get("completed_chunks") or {})
                audio_path: Path = retry_state["audio_path"]
                out_dir: Path = retry_state["out_dir"]
                url = str(retry_state["url"])
                resolved_title = str(retry_state["title"])
                fmt = str(retry_state["format"])
                style = str(retry_state["style"])
                language = str(retry_state["language"])
                model = str(retry_state["model"])

            def on_progress(pct: float, stage: str) -> None:
                self._update_job(job_id, status="processing", percent=round(pct, 1), stage=stage)

            def check_cancel() -> None:
                if cancel_event.is_set():
                    raise DownloadCancelled()

            def on_chunks_ready(chunks: list[Path]) -> None:
                with self._lock:
                    retry_state["chunks"] = list(chunks)
                if chunks and all(p.exists() and p.stat().st_size > 0 for p in chunks):
                    try:
                        chunk_resolved = {p.resolve() for p in chunks}
                        if (
                            audio_path.exists()
                            and audio_path.resolve() not in chunk_resolved
                            and audio_path.resolve().parent == tmp_dir.resolve()
                        ):
                            audio_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                self._update_job(job_id, chunks_total=len(chunks))

            def on_chunk_done(idx: int, text: str) -> None:
                with self._lock:
                    retry_state["completed_chunks"][idx] = text
                    done_count = len(retry_state["completed_chunks"])
                self._update_job(job_id, chunks_done=done_count)

            transcript_text = transcribe_audio_with_gemini(
                audio_path=audio_path,
                ffmpeg_path=ffmpeg_path,
                tmp_dir=tmp_dir,
                api_key=api_key,
                model=model,
                style=style,
                language=language,
                title=resolved_title,
                progress_cb=on_progress,
                cancel_check=check_cancel,
                existing_chunks=existing_chunks if existing_chunks else None,
                completed_chunks=completed_chunks,
                on_chunks_ready=on_chunks_ready,
                on_chunk_done=on_chunk_done,
            )

            if cancel_event.is_set():
                raise DownloadCancelled()

            doc = format_transcript_document(
                title=resolved_title,
                source_url=url,
                text=transcript_text,
                fmt=fmt,
                model_label=f"Google Gemini ({model})",
            )
            final_path = unique_filepath(
                out_dir,
                sanitize_filename(_strip_matching_ext(resolved_title, fmt), fallback="transcricao"),
                fmt,
            )
            final_path.write_text(doc, encoding="utf-8")

            self._update_job(
                job_id,
                status="done",
                percent=100.0,
                speed="",
                eta="",
                stage="",
                can_retry=False,
                filename=final_path.name,
                filepath=str(final_path),
            )
        except DownloadCancelled:
            keep_tmp_for_retry = False
            self._update_job(job_id, status="cancelled", can_retry=False, error="Cancelado pelo usuário.")
        except Exception as exc:
            if cancel_event.is_set():
                keep_tmp_for_retry = False
                self._update_job(job_id, status="cancelled", can_retry=False, error="Cancelado pelo usuário.")
            else:
                keep_tmp_for_retry = True
                translated = _translate_error(exc)
                self._log(f"[job {job_id}] ERRO (retry/transcribe): {translated} | raw={exc!r}")
                self._update_job(
                    job_id,
                    status="error",
                    can_retry=True,
                    error=translated,
                )
        finally:
            if not keep_tmp_for_retry:
                with self._lock:
                    self._retry_states.pop(job_id, None)
                shutil.rmtree(tmp_dir, ignore_errors=True)

    def start_recording_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Create a temporary recording session ready to receive sequential binary WebM chunks."""
        fmt = str(payload.get("format") or "mp4").strip().lower()
        if fmt not in ("mp4", "webm"):
            fmt = "mp4"
        default_title = f"Gravacao_{time.strftime('%Y-%m-%d_%H-%M-%S')}"
        title = str(payload.get("title") or "").strip() or default_title
        has_audio = bool(payload.get("has_audio"))

        out_dir = get_download_dir()
        rec_id = uuid.uuid4().hex[:12]
        tmp_dir = out_dir / f".captur_rec_{rec_id}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        raw_path = tmp_dir / "raw.webm"
        raw_path.write_bytes(b"")

        rec: dict[str, Any] = {
            "id": rec_id,
            "tmp_dir": tmp_dir,
            "raw_path": raw_path,
            "out_dir": out_dir,
            "format": fmt,
            "title": title,
            "has_audio": has_audio,
            "bytes_written": 0,
            "created_at": time.time(),
            "lock": threading.Lock(),
        }
        with self._lock:
            self._recordings[rec_id] = rec
        return {"recording_id": rec_id, "format": fmt, "title": title}

    def append_recording_chunk(self, rec_id: str, chunk: bytes) -> int:
        """Append a binary WebM chunk to an active recording session."""
        with self._lock:
            rec = self._recordings.get(rec_id)
        if not rec:
            raise KeyError("Sessão de gravação não encontrada.")
        with rec["lock"]:
            raw_path: Path = rec["raw_path"]
            with raw_path.open("ab") as f:
                f.write(chunk)
            rec["bytes_written"] = int(rec.get("bytes_written") or 0) + len(chunk)
            return rec["bytes_written"]

    def cancel_recording_session(self, rec_id: str) -> bool:
        """Abort an active recording session and remove its temporary files."""
        with self._lock:
            rec = self._recordings.pop(rec_id, None)
        if not rec:
            return False
        with rec["lock"]:
            shutil.rmtree(rec["tmp_dir"], ignore_errors=True)
        return True

    def finish_recording_session(
        self,
        rec_id: str,
        overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Close an active recording session and enqueue FFmpeg finalization to MP4/WebM."""
        with self._lock:
            rec = self._recordings.pop(rec_id, None)
        if not rec:
            raise KeyError("Sessão de gravação não encontrada.")

        opts = overrides if isinstance(overrides, dict) else {}
        with rec["lock"]:
            raw_path: Path = rec["raw_path"]
            if not raw_path.exists() or raw_path.stat().st_size == 0:
                shutil.rmtree(rec["tmp_dir"], ignore_errors=True)
                raise ValueError("Nenhum dado de vídeo foi gravado.")

            raw_fmt = str(opts.get("format") or "").strip().lower()
            if raw_fmt in ("mp4", "webm"):
                rec["format"] = raw_fmt
            raw_title = str(opts.get("title") or "").strip()
            if raw_title:
                rec["title"] = raw_title
            if "has_audio" in opts:
                rec["has_audio"] = bool(opts["has_audio"])

        job_id = uuid.uuid4().hex[:12]
        now = time.time()
        job: dict[str, Any] = {
            "id": job_id,
            "url": "",
            "mode": "recording",
            "title": str(rec["title"]),
            "status": "processing",
            "stage": "Finalizando gravação...",
            "percent": 50.0,
            "speed": "",
            "eta": "",
            "filename": "",
            "filepath": "",
            "error": "",
            "can_retry": False,
            "chunks_done": 0,
            "chunks_total": 0,
            "created_at": now,
            "updated_at": now,
        }
        cancel_event = threading.Event()
        with self._lock:
            self._jobs[job_id] = job
            self._cancel_events[job_id] = cancel_event

        worker = threading.Thread(
            target=self._finalize_recording_job,
            args=(job_id, rec, cancel_event),
            daemon=True,
        )
        worker.start()
        return dict(job)

    def _finalize_recording_job(
        self,
        job_id: str,
        rec: dict[str, Any],
        cancel_event: threading.Event,
    ) -> None:
        tmp_dir: Path = rec["tmp_dir"]
        raw_path: Path = rec["raw_path"]
        out_dir: Path = rec["out_dir"]
        fmt = str(rec.get("format") or "mp4").lower()
        has_audio = bool(rec.get("has_audio"))
        title = str(rec.get("title") or "gravacao")
        try:
            ffmpeg_path = get_ffmpeg_path()
            if not ffmpeg_path:
                raise RuntimeError("FFmpeg não encontrado. Execute setup.ps1 para instalar as dependências.")

            if cancel_event.is_set():
                raise DownloadCancelled()

            stem = sanitize_filename(_strip_matching_ext(title, fmt), fallback="gravacao")
            final_path = unique_filepath(out_dir, stem, fmt)

            if fmt == "mp4":
                self._update_job(job_id, status="processing", stage="Convertendo gravação para MP4...", percent=65.0)
                cmd = [
                    ffmpeg_path,
                    "-y",
                    "-i",
                    str(raw_path),
                    "-c:v",
                    "libx264",
                    "-preset",
                    "fast",
                    "-crf",
                    "21",
                    "-pix_fmt",
                    "yuv420p",
                ]
                if has_audio:
                    cmd.extend(["-c:a", "aac", "-b:a", "192k"])
                else:
                    cmd.append("-an")
                cmd.extend(["-movflags", "+faststart", str(final_path)])
                res = _run_ffmpeg(cmd)
                if (res.returncode != 0 or not final_path.exists() or final_path.stat().st_size == 0) and has_audio:
                    final_path.unlink(missing_ok=True)
                    fallback_cmd = [
                        ffmpeg_path,
                        "-y",
                        "-i",
                        str(raw_path),
                        "-c:v",
                        "libx264",
                        "-preset",
                        "fast",
                        "-crf",
                        "21",
                        "-pix_fmt",
                        "yuv420p",
                        "-an",
                        "-movflags",
                        "+faststart",
                        str(final_path),
                    ]
                    res = _run_ffmpeg(fallback_cmd)
                if res.returncode != 0 or not final_path.exists() or final_path.stat().st_size == 0:
                    raise RuntimeError(f"Falha ao converter gravação para MP4: {res.stderr[-300:]}")
            else:
                self._update_job(job_id, status="processing", stage="Finalizando arquivo WebM...", percent=75.0)
                res = _run_ffmpeg([ffmpeg_path, "-y", "-i", str(raw_path), "-c", "copy", str(final_path)])
                if res.returncode != 0 or not final_path.exists() or final_path.stat().st_size == 0:
                    final_path.unlink(missing_ok=True)
                    shutil.copy2(str(raw_path), str(final_path))

            if cancel_event.is_set():
                final_path.unlink(missing_ok=True)
                raise DownloadCancelled()

            self._update_job(
                job_id,
                status="done",
                percent=100.0,
                speed="",
                eta="",
                stage="",
                filename=final_path.name,
                filepath=str(final_path),
            )
        except DownloadCancelled:
            self._update_job(job_id, status="cancelled", error="Cancelado pelo usuário.")
        except Exception as exc:
            if cancel_event.is_set():
                self._update_job(job_id, status="cancelled", error="Cancelado pelo usuário.")
            else:
                translated = _translate_error(exc)
                self._log(f"[job {job_id}] ERRO (recording): {translated} | raw={exc!r}")
                self._update_job(job_id, status="error", error=translated)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
