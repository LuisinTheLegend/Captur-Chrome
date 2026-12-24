"""Audio transcription (Gemini Files + generateContent) and subtitle cleaner for Captur."""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable


DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
TRANSIENT_HTTP_CODES = {429, 500, 502, 503, 504}
RETRY_BACKOFF_SECONDS = (3.0, 8.0)


class GeminiAPIError(RuntimeError):
    """Gemini API error carrying HTTP status and retryability metadata."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retryable: bool = False,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable
        self.retry_after = retry_after


def _get_retry_delays(override: tuple[float, ...] | list[float] | None = None) -> tuple[float, ...]:
    if override is not None:
        return tuple(max(0.0, float(x)) for x in override)
    raw = os.environ.get("CAPTUR_GEMINI_RETRY_DELAYS", "").strip()
    if raw:
        parsed: list[float] = []
        for tok in raw.split(","):
            try:
                parsed.append(max(0.0, float(tok.strip())))
            except ValueError:
                pass
        if parsed:
            return tuple(parsed)
    return RETRY_BACKOFF_SECONDS


def _parse_retry_after(err: urllib.error.HTTPError) -> float | None:
    try:
        raw = err.headers.get("Retry-After") if err.headers else None
        if not raw:
            return None
        val = float(str(raw).strip())
        return max(1.0, min(30.0, val))
    except (TypeError, ValueError):
        return None


def _sleep_with_cancel(seconds: float, cancel_check: Callable[[], None] | None) -> None:
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        if cancel_check:
            cancel_check()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(0.2, remaining))


def _retry_gemini_call(
    fn: Callable[[], Any],
    *,
    progress_cb: Callable[[float, str], None] | None = None,
    cancel_check: Callable[[], None] | None = None,
    base_pct: float = 50.0,
    step_label: str = "Gemini",
    retry_delays: tuple[float, ...] | list[float] | None = None,
) -> Any:
    delays = _get_retry_delays(retry_delays)
    total_attempts = 1 + len(delays)
    for attempt in range(1, total_attempts + 1):
        if cancel_check:
            cancel_check()
        try:
            return fn()
        except GeminiAPIError as err:
            if not err.retryable or attempt >= total_attempts:
                raise
            wait = err.retry_after if err.retry_after is not None else delays[attempt - 1]
            reason = str(err.status_code) if err.status_code else "rede"
            if progress_cb:
                progress_cb(
                    base_pct,
                    f"API Gemini ocupada ({reason}). Tentando novamente em {int(round(wait))}s ({attempt}/{total_attempts})...",
                )
            _sleep_with_cancel(wait, cancel_check)
    raise RuntimeError(f"Falha ao executar {step_label} no Gemini.")
EXCLUDE_MODEL_TOKENS = (
    "tts",
    "image",
    "imagen",
    "embedding",
    "aqa",
    "veo",
    "lyria",
    "robotics",
    "computer-use",
    "audio-dialog",
    "native-audio",
    "live",
)


def is_valid_model_id(model: str) -> bool:
    return bool(model and re.fullmatch(r"[a-zA-Z0-9._-]{3,100}", model.strip()))


def list_gemini_models(api_key: str) -> list[dict[str, str]]:
    """Fetch audio/multimodal-capable Gemini models available for the given API key."""
    if not api_key or not api_key.strip():
        raise ValueError("Configure sua chave da API do Gemini em Configurações (⚙) primeiro.")

    base = get_gemini_base_url()
    encoded_key = urllib.parse.quote(api_key.strip(), safe="")
    url = f"{base}/v1beta/models?pageSize=200&key={encoded_key}"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        raise RuntimeError(_translate_gemini_http_error(err)) from err

    items: list[dict[str, Any]] = []
    for raw in data.get("models") or []:
        if not isinstance(raw, dict):
            continue
        raw_name = str(raw.get("name") or "").strip()
        model_id = raw_name.split("models/", 1)[1] if raw_name.startswith("models/") else raw_name
        methods = raw.get("supportedGenerationMethods") or []
        if "generateContent" not in methods:
            continue
        low = model_id.lower()
        if not low.startswith("gemini-"):
            continue
        if any(tok in low for tok in EXCLUDE_MODEL_TOKENS):
            continue

        ver_match = re.search(r"gemini-(\d+)(?:\.(\d+))?", low)
        major = int(ver_match.group(1)) if ver_match else 0
        minor = int(ver_match.group(2)) if ver_match and ver_match.group(2) else 0
        is_flash = 1 if ("flash" in low and "lite" not in low) else 0
        is_pro = 1 if "pro" in low else 0
        is_stable = 1 if ("preview" not in low and "exp" not in low) else 0
        not_latest = 0 if low.endswith("-latest") else 1

        items.append(
            {
                "id": model_id,
                "display_name": str(raw.get("displayName") or model_id).strip(),
                "_sort": (major, minor, is_flash, is_pro, is_stable, not_latest, model_id),
            }
        )

    items.sort(key=lambda x: x["_sort"], reverse=True)
    return [{"id": x["id"], "display_name": x["display_name"]} for x in items]


def get_gemini_base_url() -> str:
    return os.environ.get(
        "CAPTUR_GEMINI_BASE_URL",
        "https://generativelanguage.googleapis.com",
    ).rstrip("/")


def _run_ffmpeg(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        shell=False,
        creationflags=creationflags,
    )


def _probe_duration_seconds(ffmpeg_path: str, media_path: Path) -> float:
    proc = _run_ffmpeg([ffmpeg_path, "-hide_banner", "-i", str(media_path)])
    output = (proc.stderr or "") + "\n" + (proc.stdout or "")
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", output)
    if not m:
        return 0.0
    hours, minutes, seconds = int(m.group(1)), int(m.group(2)), float(m.group(3))
    return hours * 3600.0 + minutes * 60.0 + seconds


def prepare_speech_chunks(
    audio_path: Path,
    ffmpeg_path: str,
    tmp_dir: Path,
    chunk_seconds: int = 1800,
) -> list[Path]:
    """Convert audio to compact 16kHz mono speech MP3 and split long lessons into chunks."""
    compact_mp3 = tmp_dir / "speech_compact.mp3"
    res = _run_ffmpeg(
        [
            ffmpeg_path,
            "-y",
            "-i",
            str(audio_path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-b:a",
            "48k",
            str(compact_mp3),
        ]
    )
    if res.returncode != 0 or not compact_mp3.exists() or compact_mp3.stat().st_size == 0:
        raise RuntimeError(f"Falha ao preparar áudio para transcrição: {res.stderr[-300:]}")

    duration = _probe_duration_seconds(ffmpeg_path, compact_mp3)
    if duration <= chunk_seconds:
        return [compact_mp3]

    pattern = tmp_dir / "chunk_%03d.mp3"
    split_res = _run_ffmpeg(
        [
            ffmpeg_path,
            "-y",
            "-i",
            str(compact_mp3),
            "-f",
            "segment",
            "-segment_time",
            str(chunk_seconds),
            "-c",
            "copy",
            str(pattern),
        ]
    )
    chunks = sorted(tmp_dir.glob("chunk_*.mp3"))
    if split_res.returncode == 0 and chunks:
        return chunks
    return [compact_mp3]


def _translate_gemini_http_error(err: urllib.error.HTTPError) -> str:
    body = ""
    try:
        body = err.read().decode("utf-8", errors="replace")
    except Exception:
        body = ""

    low = body.lower()
    if err.code in (400, 401, 403) and ("api key" in low or "permission" in low or "key" in low):
        return "Chave da API do Gemini inválida ou sem permissão. Verifique em Configurações (⚙)."
    if err.code == 429:
        return "Limite de requisições ou cota da API do Gemini atingido. Aguarde um momento e tente novamente."
    if err.code == 404:
        return "Modelo Gemini selecionado não foi encontrado. Tente outro modelo (ex.: gemini-2.5-flash)."

    try:
        parsed = json.loads(body)
        msg = parsed.get("error", {}).get("message")
        if msg:
            return f"Erro na API do Gemini ({err.code}): {msg}"
    except Exception:
        pass
    return f"Erro na API do Gemini (HTTP {err.code})."


def _upload_file_to_gemini(file_path: Path, api_key: str, mime_type: str = "audio/mpeg") -> dict[str, Any]:
    base = get_gemini_base_url()
    file_bytes = file_path.read_bytes()
    size = len(file_bytes)
    encoded_key = urllib.parse.quote(api_key, safe="")

    start_url = f"{base}/upload/v1beta/files?key={encoded_key}"
    start_body = json.dumps({"file": {"display_name": file_path.name}}).encode("utf-8")
    start_req = urllib.request.Request(
        start_url,
        data=start_body,
        method="POST",
        headers={
            "X-Goog-Upload-Protocol": "resumable",
            "X-Goog-Upload-Command": "start",
            "X-Goog-Upload-Header-Content-Length": str(size),
            "X-Goog-Upload-Header-Content-Type": mime_type,
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(start_req, timeout=60) as resp:
            upload_url = resp.headers.get("X-Goog-Upload-URL") or resp.headers.get("x-goog-upload-url")
    except urllib.error.HTTPError as err:
        raise GeminiAPIError(
            _translate_gemini_http_error(err),
            status_code=err.code,
            retryable=err.code in TRANSIENT_HTTP_CODES,
            retry_after=_parse_retry_after(err),
        ) from err
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as err:
        raise GeminiAPIError(
            f"Falha temporária de conexão com a API do Gemini: {err}",
            retryable=True,
        ) from err

    if not upload_url:
        raise GeminiAPIError("A API do Gemini não retornou a URL de upload resumível.", retryable=True)

    up_req = urllib.request.Request(
        upload_url,
        data=file_bytes,
        method="POST",
        headers={
            "X-Goog-Upload-Offset": "0",
            "X-Goog-Upload-Command": "upload, finalize",
            "Content-Length": str(size),
        },
    )
    try:
        with urllib.request.urlopen(up_req, timeout=180) as resp:
            up_data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        raise GeminiAPIError(
            _translate_gemini_http_error(err),
            status_code=err.code,
            retryable=err.code in TRANSIENT_HTTP_CODES,
            retry_after=_parse_retry_after(err),
        ) from err
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as err:
        raise GeminiAPIError(
            f"Falha temporária de conexão com a API do Gemini: {err}",
            retryable=True,
        ) from err

    file_obj = up_data.get("file") if isinstance(up_data, dict) and "file" in up_data else up_data
    if not isinstance(file_obj, dict) or not file_obj.get("uri"):
        raise GeminiAPIError("Resposta inválida da API de arquivos do Gemini.", retryable=True)

    file_name = str(file_obj.get("name") or "")
    state = str(file_obj.get("state") or "ACTIVE").upper()
    deadline = time.monotonic() + 60.0
    while state == "PROCESSING" and file_name and time.monotonic() < deadline:
        time.sleep(1.0)
        poll_req = urllib.request.Request(
            f"{base}/v1beta/{file_name.lstrip('/')}?key={encoded_key}",
            method="GET",
        )
        try:
            with urllib.request.urlopen(poll_req, timeout=30) as resp:
                poll_data = json.loads(resp.read().decode("utf-8"))
            inner = poll_data.get("file") if "file" in poll_data else poll_data
            state = str(inner.get("state") or "ACTIVE").upper()
            if state == "ACTIVE":
                file_obj = inner
                break
            if state == "FAILED":
                raise GeminiAPIError("O Gemini falhou ao processar o arquivo de áudio.", retryable=False)
        except urllib.error.HTTPError as err:
            raise GeminiAPIError(
                _translate_gemini_http_error(err),
                status_code=err.code,
                retryable=err.code in TRANSIENT_HTTP_CODES,
                retry_after=_parse_retry_after(err),
            ) from err
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as err:
            raise GeminiAPIError(
                f"Falha temporária de conexão com a API do Gemini: {err}",
                retryable=True,
            ) from err

    if state != "ACTIVE":
        raise GeminiAPIError("Tempo esgotado aguardando o processamento do áudio no Gemini.", retryable=True)
    return file_obj


def _delete_gemini_file(file_name: str, api_key: str) -> None:
    if not file_name:
        return
    base = get_gemini_base_url()
    encoded_key = urllib.parse.quote(api_key, safe="")
    req = urllib.request.Request(
        f"{base}/v1beta/{file_name.lstrip('/')}?key={encoded_key}",
        method="DELETE",
    )
    try:
        with urllib.request.urlopen(req, timeout=15):
            pass
    except Exception:
        pass


def build_prompt(
    style: str = "clean",
    language: str = "pt-BR",
    chunk_index: int = 1,
    total_chunks: int = 1,
    title: str = "",
) -> str:
    lang_note = (
        "O áudio está em português do Brasil (pt-BR)."
        if language == "pt-BR"
        else "O áudio está em inglês (transcreva no idioma original)."
        if language == "en"
        else "Transcreva no mesmo idioma falado no áudio."
    )
    part_note = (
        f"Esta é a parte {chunk_index} de {total_chunks} da aula '{title}'. "
        "Continue o texto diretamente sem repetir títulos ou introduções."
        if total_chunks > 1
        else f"Aula: '{title}'." if title else ""
    )

    if style == "timestamps":
        style_inst = (
            "Faça a transcrição COMPLETA e fiel de tudo o que é falado, dividida em parágrafos "
            "naturais com marcadores de tempo [MM:SS] no início de cada mudança de tópico ou parágrafo. "
            "Não resuma nem omita explicações, números, fórmulas ou siglas técnicas."
        )
    elif style == "summary":
        style_inst = (
            "Faça primeiro a transcrição COMPLETA e fiel de tudo o que é falado em parágrafos "
            "bem pontuados (sem omitir detalhes, números ou siglas técnicas). "
            + (
                "Ao final, adicione uma seção '--- RESUMO E CONCEITOS-CHAVE ---' com os principais pontos, "
                "conceitos, fórmulas e valores citados."
                if chunk_index == total_chunks
                else ""
            )
        )
    else:
        style_inst = (
            "Faça a transcrição COMPLETA e fiel de tudo o que é falado nesta aula, organizada em "
            "parágrafos claros com pontuação natural. Remova apenas vícios de preenchimento sem "
            "conteúdo ('ééé', 'hãã', 'né' repetido), mas preserve 100% das ideias, exemplos, números, "
            "percentuais, fórmulas, siglas, termos técnicos e nomes próprios. "
            "Não resuma, não invente conteúdo e retorne apenas o texto transcrito."
        )

    return "\n".join(p for p in (lang_note, part_note, style_inst) if p)


def _call_gemini_generate_content(
    file_uri: str,
    mime_type: str,
    prompt: str,
    api_key: str,
    model: str,
) -> str:
    base = get_gemini_base_url()
    encoded_key = urllib.parse.quote(api_key, safe="")
    clean_model = re.sub(r"[^a-zA-Z0-9._-]", "", model or DEFAULT_GEMINI_MODEL) or DEFAULT_GEMINI_MODEL
    url = f"{base}/v1beta/models/{clean_model}:generateContent?key={encoded_key}"

    payload = {
        "contents": [
            {
                "parts": [
                    {"file_data": {"mime_type": mime_type, "file_uri": file_uri}},
                    {"text": prompt},
                ]
            }
        ],
        "generationConfig": {
            "temperature": 0.1,
            "maxOutputTokens": 65536,
        },
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        raise GeminiAPIError(
            _translate_gemini_http_error(err),
            status_code=err.code,
            retryable=err.code in TRANSIENT_HTTP_CODES,
            retry_after=_parse_retry_after(err),
        ) from err
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as err:
        raise GeminiAPIError(
            f"Falha temporária de conexão com a API do Gemini: {err}",
            retryable=True,
        ) from err

    candidates = data.get("candidates") or []
    texts: list[str] = []
    if candidates:
        parts = (candidates[0].get("content") or {}).get("parts") or []
        for part in parts:
            if isinstance(part, dict) and part.get("text"):
                texts.append(str(part["text"]))

    joined = "\n".join(texts).strip()
    if not joined:
        raise RuntimeError("O Gemini retornou uma resposta vazia para este trecho de áudio.")
    return joined


def transcribe_audio_with_gemini(
    audio_path: Path,
    ffmpeg_path: str,
    tmp_dir: Path,
    api_key: str,
    model: str = DEFAULT_GEMINI_MODEL,
    style: str = "clean",
    language: str = "pt-BR",
    title: str = "",
    progress_cb: Callable[[float, str], None] | None = None,
    cancel_check: Callable[[], None] | None = None,
    existing_chunks: list[Path] | None = None,
    completed_chunks: dict[int, str] | None = None,
    on_chunks_ready: Callable[[list[Path]], None] | None = None,
    on_chunk_done: Callable[[int, str], None] | None = None,
    chunk_seconds: int = 1800,
    retry_delays: tuple[float, ...] | list[float] | None = None,
) -> str:
    """Prepare audio chunks, upload each to Gemini Files API, transcribe with auto-retry, and clean up remote files."""
    if not api_key or not api_key.strip():
        raise ValueError("Configure sua chave da API do Gemini em Configurações (⚙) antes de transcrever.")

    if existing_chunks and all(p.exists() and p.stat().st_size > 0 for p in existing_chunks):
        chunks = list(existing_chunks)
    else:
        if progress_cb:
            progress_cb(45.0, "Convertendo áudio...")
        chunks = prepare_speech_chunks(audio_path, ffmpeg_path, tmp_dir, chunk_seconds=chunk_seconds)

    if on_chunks_ready:
        on_chunks_ready(chunks)

    total = len(chunks)
    done_map = dict(completed_chunks or {})
    transcripts: list[str] = []

    for idx, chunk_path in enumerate(chunks, start=1):
        if cancel_check:
            cancel_check()

        base_pct = 50.0 + ((idx - 1) / total) * 45.0
        cached_text = done_map.get(idx)
        if cached_text:
            if progress_cb:
                progress_cb(
                    min(96.0, base_pct + (40.0 / total)),
                    f"Parte {idx}/{total} já transcrita (pulando)...",
                )
            transcripts.append(cached_text)
            continue

        if progress_cb:
            progress_cb(
                base_pct,
                f"Enviando para o Gemini ({idx}/{total})..." if total > 1 else "Enviando para o Gemini...",
            )

        uploaded = _retry_gemini_call(
            lambda cp=chunk_path: _upload_file_to_gemini(cp, api_key.strip(), mime_type="audio/mpeg"),
            progress_cb=progress_cb,
            cancel_check=cancel_check,
            base_pct=base_pct,
            step_label="upload de áudio",
            retry_delays=retry_delays,
        )
        remote_name = str(uploaded.get("name") or "")
        remote_uri = str(uploaded.get("uri") or "")
        remote_mime = str(uploaded.get("mimeType") or "audio/mpeg")

        try:
            if cancel_check:
                cancel_check()
            gen_pct = min(96.0, base_pct + (20.0 / total))
            if progress_cb:
                progress_cb(
                    gen_pct,
                    f"Transcrevendo com Gemini ({idx}/{total})...",
                )
            prompt = build_prompt(
                style=style,
                language=language,
                chunk_index=idx,
                total_chunks=total,
                title=title,
            )
            chunk_text = _retry_gemini_call(
                lambda ru=remote_uri, rm=remote_mime, pr=prompt: _call_gemini_generate_content(
                    file_uri=ru,
                    mime_type=rm,
                    prompt=pr,
                    api_key=api_key.strip(),
                    model=model,
                ),
                progress_cb=progress_cb,
                cancel_check=cancel_check,
                base_pct=gen_pct,
                step_label="transcrição",
                retry_delays=retry_delays,
            )
            if on_chunk_done:
                on_chunk_done(idx, chunk_text)
            transcripts.append(chunk_text)
        finally:
            _delete_gemini_file(remote_name, api_key.strip())

    return "\n\n".join(transcripts).strip()


def clean_subtitle_text(raw_text: str) -> str:
    """Convert raw .vtt or .srt caption text into clean deduplicated paragraphs."""
    lines = raw_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    cleaned: list[str] = []
    skip_block = False
    ts_re = re.compile(r"^\d{1,2}:\d{2}(?::\d{2})?[.,]\d{3}\s*-->\s*\d{1,2}:\d{2}")

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            skip_block = False
            continue
        if line.startswith("WEBVTT") or line.startswith("NOTE") or line.startswith("STYLE"):
            skip_block = line.startswith("STYLE") or line.startswith("NOTE")
            continue
        if skip_block:
            continue
        if line.isdigit() or ts_re.match(line):
            continue
        # Strip VTT/HTML cue tags
        line = re.sub(r"<[^>]+>", "", line).strip()
        if not line:
            continue
        if cleaned and cleaned[-1] == line:
            continue
        cleaned.append(line)

    # Join cues into readable paragraphs (~6 sentences or ~500 chars per paragraph)
    paragraphs: list[str] = []
    buf: list[str] = []
    buf_len = 0
    for item in cleaned:
        buf.append(item)
        buf_len += len(item) + 1
        if buf_len >= 480 and item.endswith((".", "!", "?")):
            paragraphs.append(" ".join(buf))
            buf = []
            buf_len = 0
    if buf:
        paragraphs.append(" ".join(buf))
    return "\n\n".join(paragraphs).strip()


def format_transcript_document(
    title: str,
    source_url: str,
    text: str,
    fmt: str = "txt",
    model_label: str = "Gemini",
) -> str:
    """Format final transcription document in .txt or .md ready for NotebookLM."""
    stamp = time.strftime("%Y-%m-%d %H:%M")
    if fmt == "md":
        return (
            f"# {title}\n\n"
            f"- **Fonte:** {source_url}\n"
            f"- **Gerado por:** {model_label}\n"
            f"- **Data:** {stamp}\n\n"
            f"---\n\n"
            f"{text}\n"
        )
    return (
        f"Título: {title}\n"
        f"Fonte: {source_url}\n"
        f"Gerado por: {model_label}\n"
        f"Data: {stamp}\n"
        f"{'=' * 60}\n\n"
        f"{text}\n"
    )
