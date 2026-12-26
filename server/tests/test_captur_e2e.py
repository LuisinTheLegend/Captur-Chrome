"""End-to-end verification suite for all 6 Captur modes using real FFmpeg and local HTTP server."""
from __future__ import annotations

import http.server
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

# Ensure loopback traffic bypasses any proxy in test environments
os.environ["NO_PROXY"] = "127.0.0.1,localhost"
os.environ.pop("HTTP_PROXY", None)
os.environ.pop("HTTPS_PROXY", None)

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import downloader  # noqa: E402
import server as captur_server  # noqa: E402
import transcriber  # noqa: E402


def _run_ffmpeg_probe(ffmpeg_path: str, file_path: Path) -> str:
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    proc = subprocess.run(
        [ffmpeg_path, "-hide_banner", "-i", str(file_path)],
        capture_output=True,
        text=True,
        shell=False,
        creationflags=creationflags,
    )
    return (proc.stderr or "") + "\n" + (proc.stdout or "")


def _has_video_stream(probe_out: str) -> bool:
    return bool(re.search(r"Stream #\d+:\d+.*:\s*Video:", probe_out))


def _has_audio_stream(probe_out: str) -> bool:
    return bool(re.search(r"Stream #\d+:\d+.*:\s*Audio:", probe_out))


def _generate_synthetic_fixtures(ffmpeg_path: str, fixtures_dir: Path) -> dict[str, Path]:
    """Generate small real MP4, WebM, and PNG fixtures using FFmpeg."""
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

    # 3s MP4: red frame for [0..1.5s), blue frame for [1.5..3s) + 440Hz audio
    mp4_path = fixtures_dir / "sample.mp4"
    subprocess.run(
        [
            ffmpeg_path,
            "-y",
            "-f", "lavfi", "-i", "color=c=red:s=320x240:d=1.5",
            "-f", "lavfi", "-i", "color=c=blue:s=320x240:d=1.5",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
            "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
            "-map", "[v]", "-map", "2:a",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k",
            str(mp4_path),
        ],
        check=True,
        capture_output=True,
        creationflags=creationflags,
    )

    # 2s WebM (VP9/Opus) single-stream video + audio (also reused for recording chunks)
    webm_path = fixtures_dir / "sample.webm"
    subprocess.run(
        [
            ffmpeg_path,
            "-y",
            "-f", "lavfi", "-i", "color=c=green:s=320x240:d=2",
            "-f", "lavfi", "-i", "sine=frequency=660:duration=2",
            "-c:v", "libvpx", "-b:v", "200k",
            "-c:a", "libopus", "-b:a", "96k",
            str(webm_path),
        ],
        check=True,
        capture_output=True,
        creationflags=creationflags,
    )

    # Real PNG thumbnail
    png_path = fixtures_dir / "thumb.png"
    subprocess.run(
        [
            ffmpeg_path,
            "-y",
            "-f", "lavfi", "-i", "color=c=yellow:s=160x90:d=1",
            "-frames:v", "1",
            str(png_path),
        ],
        check=True,
        capture_output=True,
        creationflags=creationflags,
    )

    return {"mp4": mp4_path, "webm": webm_path, "png": png_path}


class MockOriginAndGemini:
    """Serves synthetic media, subtitles, and a programmable Gemini API mock."""

    def __init__(self, files: dict[str, Path], vtt_text: str, srt_text: str) -> None:
        self.files = files
        self.vtt_text = vtt_text
        self.srt_text = srt_text
        self.gemini_responses: list[str] = []
        self.gemini_requests: list[dict] = []
        self.uploads = 0
        self.deletes = 0
        self._srv = self._start()

    @property
    def base_url(self) -> str:
        host, port = self._srv.server_address
        return f"http://{host}:{port}"

    def reset_gemini(self, responses: list[str]) -> None:
        self.gemini_responses = list(responses)
        self.gemini_requests = []
        self.uploads = 0
        self.deletes = 0

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()

    def _start(self) -> http.server.ThreadingHTTPServer:
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                return

            def do_GET(self):  # noqa: N802
                if self.path == "/sample.mp4":
                    data = parent.files["mp4"].read_bytes()
                    ctype = "video/mp4"
                elif self.path == "/sample.webm":
                    data = parent.files["webm"].read_bytes()
                    ctype = "video/webm"
                elif self.path == "/thumb.png":
                    data = parent.files["png"].read_bytes()
                    ctype = "image/png"
                elif self.path == "/sub.vtt":
                    data = parent.vtt_text.encode("utf-8")
                    ctype = "text/vtt; charset=utf-8"
                elif self.path == "/sub.srt":
                    data = parent.srt_text.encode("utf-8")
                    ctype = "application/x-subrip; charset=utf-8"
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                if self.path.startswith("/upload/v1beta/files"):
                    host, port = self.server.server_address
                    self.send_response(200)
                    self.send_header("X-Goog-Upload-URL", f"http://{host}:{port}/upload_data")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path == "/upload_data":
                    parent.uploads += 1
                    resp = {
                        "file": {
                            "name": f"files/mock_{parent.uploads}",
                            "uri": f"https://mock.local/files/mock_{parent.uploads}",
                            "mimeType": "audio/mpeg",
                            "state": "ACTIVE",
                        }
                    }
                    body = json.dumps(resp).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if ":generateContent" in self.path:
                    payload = json.loads(raw.decode("utf-8"))
                    parent.gemini_requests.append(payload)
                    text = parent.gemini_responses.pop(0)
                    resp = {"candidates": [{"content": {"parts": [{"text": text}]}}]}
                    body = json.dumps(resp).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def do_DELETE(self):  # noqa: N802
                parent.deletes += 1
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv


class TestCapturAllModesE2E(unittest.TestCase):
    """Real FFmpeg + HTTP tests verifying all 6 modes and their options."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.ffmpeg_path = downloader.get_ffmpeg_path()
        if not cls.ffmpeg_path:
            raise unittest.SkipTest("FFmpeg não disponível para testes E2E.")
        cls._tmp_root = tempfile.TemporaryDirectory(prefix="captur_e2e_")
        cls.root = Path(cls._tmp_root.name)
        cls.fixtures_dir = cls.root / "fixtures"
        cls.fixtures_dir.mkdir(parents=True, exist_ok=True)
        cls.fixtures = _generate_synthetic_fixtures(cls.ffmpeg_path, cls.fixtures_dir)

        vtt = """WEBVTT
Kind: captions
Language: pt

00:00:01.000 --> 00:00:04.500
Olá pessoal &amp; bem-vindos à aula.

00:00:04.500 --> 00:00:08.000
Hoje vamos revisar <c>todos os modos</c> do Captur.

00:00:55.000 --> 00:01:02.000
Agora passamos para o segundo tópico.

01:05:12.400 --> 01:05:18.000
Conclusão final da aula.
"""
        srt = """1
00:00:00,000 --> 00:00:05,000
primeira frase sem pontuacao

2
00:00:50,000 --> 00:00:55,000
segunda frase depois de cinquenta segundos
"""
        cls.mock_origin = MockOriginAndGemini(cls.fixtures, vtt, srt)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.mock_origin.close()
        cls._tmp_root.cleanup()

    def setUp(self) -> None:
        self.out_dir = self.root / f"out_{self._testMethodName}"
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.cfg_path = self.root / f"cfg_{self._testMethodName}.json"
        self.cfg_path.write_text(
            json.dumps({
                "download_dir": str(self.out_dir),
                "gemini_api_key": "test-fake-key",
                "gemini_model": "gemini-2.5-flash",
            }),
            encoding="utf-8",
        )
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "CAPTUR_CONFIG_PATH": str(self.cfg_path),
                "CAPTUR_GEMINI_BASE_URL": self.mock_origin.base_url,
                "CAPTUR_GEMINI_RETRY_DELAYS": "0",
            },
        )
        self.env_patch.start()
        self.mgr = downloader.DownloadManager()

    def tearDown(self) -> None:
        self.mgr.cleanup_all_temp()
        self.env_patch.stop()

    # ------------------------------------------------------------------
    # Mode 1: Video + Audio
    # ------------------------------------------------------------------
    def test_mode_video_audio_formats_and_custom_filename(self) -> None:
        # Single-stream MP4 requested as MKV -> MUST remux to .mkv
        mkv_path = self.mgr._download_video_audio(
            "va_mkv",
            {
                "url": f"{self.mock_origin.base_url}/sample.mp4",
                "mode": "video_audio",
                "quality": "best",
                "format": "mkv",
                "custom_filename": "meu_video.mp4",
            },
            self.out_dir,
            self.ffmpeg_path,
            {},
            threading.Event(),
        )
        self.assertEqual(mkv_path.name, "meu_video.mkv")
        probe_mkv = _run_ffmpeg_probe(self.ffmpeg_path, mkv_path)
        self.assertTrue(_has_video_stream(probe_mkv))
        self.assertTrue(_has_audio_stream(probe_mkv))
        self.assertIn("matroska", probe_mkv.lower())

        # Single-stream WebM requested as MP4 -> MUST convert to .mp4 (H.264/AAC)
        mp4_path = self.mgr._download_video_audio(
            "va_mp4",
            {
                "url": f"{self.mock_origin.base_url}/sample.webm",
                "mode": "video_audio",
                "quality": "720",
                "format": "mp4",
                "custom_filename": "convertido_mp4",
            },
            self.out_dir,
            self.ffmpeg_path,
            {},
            threading.Event(),
        )
        self.assertEqual(mp4_path.name, "convertido_mp4.mp4")
        probe_mp4 = _run_ffmpeg_probe(self.ffmpeg_path, mp4_path)
        self.assertTrue(_has_video_stream(probe_mp4))
        self.assertTrue(_has_audio_stream(probe_mp4))
        self.assertIn("h264", probe_mp4.lower())
        self.assertIn("aac", probe_mp4.lower())

    # ------------------------------------------------------------------
    # Mode 2: Audio Only
    # ------------------------------------------------------------------
    def test_mode_audio_only_all_formats_and_bitrates(self) -> None:
        mp3_128 = self.mgr._download_audio(
            "aud_mp3_128",
            {
                "url": f"{self.mock_origin.base_url}/sample.mp4",
                "mode": "audio",
                "format": "mp3",
                "bitrate": "128",
                "custom_filename": "som_128",
            },
            self.out_dir,
            self.ffmpeg_path,
            {},
            threading.Event(),
        )
        mp3_320 = self.mgr._download_audio(
            "aud_mp3_320",
            {
                "url": f"{self.mock_origin.base_url}/sample.mp4",
                "mode": "audio",
                "format": "mp3",
                "bitrate": "320",
                "custom_filename": "som_320",
            },
            self.out_dir,
            self.ffmpeg_path,
            {},
            threading.Event(),
        )
        self.assertEqual(mp3_128.suffix, ".mp3")
        self.assertEqual(mp3_320.suffix, ".mp3")
        self.assertGreater(mp3_320.stat().st_size, mp3_128.stat().st_size)
        p_mp3 = _run_ffmpeg_probe(self.ffmpeg_path, mp3_320)
        self.assertFalse(_has_video_stream(p_mp3))
        self.assertTrue(_has_audio_stream(p_mp3))
        self.assertIn("mp3", p_mp3.lower())

        for fmt, expected_codec in (("m4a", "aac"), ("wav", "pcm_"), ("opus", "opus")):
            out = self.mgr._download_audio(
                f"aud_{fmt}",
                {
                    "url": f"{self.mock_origin.base_url}/sample.mp4",
                    "mode": "audio",
                    "format": fmt,
                    "bitrate": "192",
                    "custom_filename": f"audio_{fmt}",
                },
                self.out_dir,
                self.ffmpeg_path,
                {},
                threading.Event(),
            )
            self.assertEqual(out.suffix, f".{fmt}")
            probe = _run_ffmpeg_probe(self.ffmpeg_path, out)
            self.assertFalse(_has_video_stream(probe))
            self.assertTrue(_has_audio_stream(probe))
            self.assertIn(expected_codec, probe.lower())

    # ------------------------------------------------------------------
    # Mode 3: Video Only (Muted)
    # ------------------------------------------------------------------
    def test_mode_video_only_strips_audio_for_mp4_and_webm(self) -> None:
        vo_mp4 = self.mgr._download_video_only(
            "vo_mp4",
            {
                "url": f"{self.mock_origin.base_url}/sample.mp4",
                "mode": "video_only",
                "quality": "1080",
                "format": "mp4",
            },
            self.out_dir,
            self.ffmpeg_path,
            {},
            threading.Event(),
        )
        self.assertEqual(vo_mp4.suffix, ".mp4")
        self.assertIn("_sem-audio", vo_mp4.stem)
        p_mp4 = _run_ffmpeg_probe(self.ffmpeg_path, vo_mp4)
        self.assertTrue(_has_video_stream(p_mp4))
        self.assertFalse(_has_audio_stream(p_mp4))

        vo_webm = self.mgr._download_video_only(
            "vo_webm",
            {
                "url": f"{self.mock_origin.base_url}/sample.webm",
                "mode": "video_only",
                "quality": "best",
                "format": "webm",
                "custom_filename": "mudo_webm",
            },
            self.out_dir,
            self.ffmpeg_path,
            {},
            threading.Event(),
        )
        self.assertEqual(vo_webm.name, "mudo_webm.webm")
        p_webm = _run_ffmpeg_probe(self.ffmpeg_path, vo_webm)
        self.assertTrue(_has_video_stream(p_webm))
        self.assertFalse(_has_audio_stream(p_webm))

    # ------------------------------------------------------------------
    # Mode 4: Image (Frame at Timestamp + Thumbnail Conversion)
    # ------------------------------------------------------------------
    def test_mode_image_frame_timestamp_and_formats(self) -> None:
        # Frame at 0.3s (red) vs 2.2s (blue) in PNG -> must produce different valid PNGs
        f_red = self.mgr._capture_frame(
            "fr_red",
            {
                "url": f"{self.mock_origin.base_url}/sample.mp4",
                "mode": "frame",
                "format": "png",
                "timestamp": 0.3,
                "custom_filename": "frame_red",
            },
            self.out_dir,
            self.ffmpeg_path,
            {},
            threading.Event(),
        )
        f_blue = self.mgr._capture_frame(
            "fr_blue",
            {
                "url": f"{self.mock_origin.base_url}/sample.mp4",
                "mode": "frame",
                "format": "png",
                "timestamp": 2.2,
                "custom_filename": "frame_blue",
            },
            self.out_dir,
            self.ffmpeg_path,
            {},
            threading.Event(),
        )
        red_bytes = f_red.read_bytes()
        blue_bytes = f_blue.read_bytes()
        self.assertTrue(red_bytes.startswith(b"\x89PNG"))
        self.assertTrue(blue_bytes.startswith(b"\x89PNG"))
        self.assertNotEqual(red_bytes, blue_bytes)

        # JPG and WebP frame formats
        f_jpg = self.mgr._capture_frame(
            "fr_jpg",
            {
                "url": f"{self.mock_origin.base_url}/sample.mp4",
                "mode": "frame",
                "format": "jpg",
                "timestamp": 1.0,
            },
            self.out_dir,
            self.ffmpeg_path,
            {},
            threading.Event(),
        )
        self.assertEqual(f_jpg.suffix, ".jpg")
        self.assertTrue(f_jpg.read_bytes().startswith(b"\xff\xd8\xff"))

        f_webp = self.mgr._capture_frame(
            "fr_webp",
            {
                "url": f"{self.mock_origin.base_url}/sample.mp4",
                "mode": "frame",
                "format": "webp",
                "timestamp": 1.0,
            },
            self.out_dir,
            self.ffmpeg_path,
            {},
            threading.Event(),
        )
        self.assertEqual(f_webp.suffix, ".webp")
        wb = f_webp.read_bytes()
        self.assertTrue(wb.startswith(b"RIFF") and wb[8:12] == b"WEBP")

    def test_mode_image_thumbnail_formats(self) -> None:
        thumb_url = f"{self.mock_origin.base_url}/thumb.png"
        for fmt, sig_check in (
            ("png", lambda b: b.startswith(b"\x89PNG")),
            ("jpg", lambda b: b.startswith(b"\xff\xd8\xff")),
            ("webp", lambda b: b.startswith(b"RIFF") and b[8:12] == b"WEBP"),
        ):
            out = self.mgr._download_thumbnail(
                f"th_{fmt}",
                {
                    "url": f"{self.mock_origin.base_url}/sample.mp4",
                    "mode": "thumbnail",
                    "format": fmt,
                    "thumbnail_url": thumb_url,
                    "custom_filename": f"capa_{fmt}",
                },
                self.out_dir,
                self.ffmpeg_path,
                {},
                threading.Event(),
            )
            self.assertEqual(out.name, f"capa_{fmt}.{fmt}")
            self.assertTrue(sig_check(out.read_bytes()))

    # ------------------------------------------------------------------
    # Mode 5: Transcription (Subtitles + Gemini + Timestamps + Summary + Retry)
    # ------------------------------------------------------------------
    def test_mode_transcribe_subtitles_clean_timestamps_and_summary(self) -> None:
        sub_vtt = f"{self.mock_origin.base_url}/sub.vtt"

        # 1. Clean + .txt
        p_clean = self.mgr._transcribe_media(
            "tr_sub_clean",
            {
                "url": f"{self.mock_origin.base_url}/sample.mp4",
                "mode": "transcribe",
                "format": "txt",
                "style": "clean",
                "language": "pt-BR",
                "prefer_subtitles": True,
                "subtitle_url": sub_vtt,
                "custom_filename": "aula_limpa",
            },
            self.out_dir,
            self.ffmpeg_path,
            {},
            threading.Event(),
        )
        txt_clean = p_clean.read_text(encoding="utf-8")
        self.assertEqual(p_clean.name, "aula_limpa.txt")
        self.assertNotIn("[00:01]", txt_clean)
        self.assertIn("Olá pessoal & bem-vindos à aula.", txt_clean)

        # 2. Timestamps + .md
        p_ts = self.mgr._transcribe_media(
            "tr_sub_ts",
            {
                "url": f"{self.mock_origin.base_url}/sample.mp4",
                "mode": "transcribe",
                "format": "md",
                "style": "timestamps",
                "language": "pt-BR",
                "prefer_subtitles": True,
                "subtitle_url": sub_vtt,
                "custom_filename": "aula_ts",
            },
            self.out_dir,
            self.ffmpeg_path,
            {},
            threading.Event(),
        )
        txt_ts = p_ts.read_text(encoding="utf-8")
        self.assertEqual(p_ts.name, "aula_ts.md")
        self.assertTrue(txt_ts.startswith("# aula_ts"))
        self.assertIn("[00:01] Olá pessoal & bem-vindos à aula.", txt_ts)
        self.assertIn("[00:55] Agora passamos para o segundo tópico.", txt_ts)
        self.assertIn("[01:05:12] Conclusão final da aula.", txt_ts)

        # 3. Summary + ready subtitles -> calls Gemini text-only summary without audio upload
        self.mock_origin.reset_gemini([
            "--- RESUMO E CONCEITOS-CHAVE ---\n\n- Revisão completa de todos os modos do Captur."
        ])
        p_sum = self.mgr._transcribe_media(
            "tr_sub_sum",
            {
                "url": f"{self.mock_origin.base_url}/sample.mp4",
                "mode": "transcribe",
                "format": "md",
                "style": "summary",
                "language": "pt-BR",
                "prefer_subtitles": True,
                "subtitle_url": sub_vtt,
                "custom_filename": "aula_resumo",
            },
            self.out_dir,
            self.ffmpeg_path,
            {},
            threading.Event(),
        )
        txt_sum = p_sum.read_text(encoding="utf-8")
        self.assertEqual(self.mock_origin.uploads, 0)
        self.assertEqual(len(self.mock_origin.gemini_requests), 1)
        self.assertIn("Olá pessoal & bem-vindos à aula.", txt_sum)
        self.assertIn("--- RESUMO E CONCEITOS-CHAVE ---", txt_sum)
        self.assertIn("Revisão completa de todos os modos", txt_sum)

    def test_mode_transcribe_gemini_timestamps_fallback_and_multichunk_offset(self) -> None:
        # 1. Real MP4 audio -> Gemini omits timestamps on first attempt -> structured JSON fallback recovers them
        self.mock_origin.reset_gemini([
            "Texto corrido sem nenhum marcador de tempo.",
            json.dumps({
                "segments": [
                    {"timestamp": "00:00", "text": "Primeira parte falada."},
                    {"timestamp": "00:02", "text": "Segunda parte falada."},
                ]
            }),
        ])
        out_ts = self.mgr._transcribe_media(
            "tr_gem_ts",
            {
                "url": f"{self.mock_origin.base_url}/sample.mp4",
                "mode": "transcribe",
                "format": "txt",
                "style": "timestamps",
                "language": "en",
                "model": "gemini-2.5-flash",
                "custom_filename": "gemini_timestamps",
            },
            self.out_dir,
            self.ffmpeg_path,
            {},
            threading.Event(),
        )
        content = out_ts.read_text(encoding="utf-8")
        self.assertEqual(self.mock_origin.uploads, 1)
        self.assertEqual(self.mock_origin.deletes, 1)
        self.assertEqual(len(self.mock_origin.gemini_requests), 2)
        self.assertIn("inglês", self.mock_origin.gemini_requests[0]["contents"][0]["parts"][1]["text"])
        self.assertNotIn("systemInstruction", self.mock_origin.gemini_requests[0])
        self.assertNotIn("systemInstruction", self.mock_origin.gemini_requests[1])
        self.assertIn("[MM:SS]", self.mock_origin.gemini_requests[0]["contents"][0]["parts"][1]["text"])
        self.assertIn("DEVE iniciar TODOS os parágrafos", self.mock_origin.gemini_requests[0]["contents"][0]["parts"][1]["text"])
        self.assertEqual(
            self.mock_origin.gemini_requests[1]["generationConfig"]["responseMimeType"],
            "application/json",
        )
        self.assertNotIn("maxOutputTokens", self.mock_origin.gemini_requests[0]["generationConfig"])
        self.assertNotIn("maxOutputTokens", self.mock_origin.gemini_requests[1]["generationConfig"])
        self.assertIn("[00:00] Primeira parte falada.", content)
        self.assertIn("[00:02] Segunda parte falada.", content)

        # 2. Multi-chunk offset (>30m simulation via existing_chunks)
        self.mock_origin.reset_gemini([
            "[00:00] Parte 1 início.\n\n[15:00] Parte 1 meio.",
            "[00:00] Parte 2 início.\n\n[03:20] Parte 2 fim.",
        ])
        c1 = self.out_dir / "c1.mp3"
        c2 = self.out_dir / "c2.mp3"
        c1.write_bytes(b"mp3_chunk_1")
        c2.write_bytes(b"mp3_chunk_2")
        with mock.patch.object(transcriber, "_probe_duration_seconds", side_effect=[1800.0, 900.0]):
            multi = transcriber.transcribe_audio_with_gemini(
                audio_path=c1,
                ffmpeg_path=self.ffmpeg_path,
                tmp_dir=self.out_dir,
                api_key="test-fake-key",
                model="gemini-2.5-flash",
                style="timestamps",
                language="pt-BR",
                existing_chunks=[c1, c2],
                retry_delays=(0.0,),
            )
        self.assertIn("[00:00] Parte 1 início.", multi)
        self.assertIn("[30:00] Parte 2 início.", multi)
        self.assertIn("[33:20] Parte 2 fim.", multi)

    def test_gemini_compatibility_and_error_translation(self) -> None:
        import io

        # 1. HTTP 400 mentioning "key" in a non-API-key error must surface the real message
        err_schema = urllib.error.HTTPError(
            url="https://mock.local/v1beta/models/x:generateContent",
            code=400,
            msg="Bad Request",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(json.dumps({
                "error": {"message": "Unknown key 'responseSchema' in generationConfig"}
            }).encode("utf-8")),
        )
        try:
            msg_schema = transcriber._translate_gemini_http_error(err_schema)
        finally:
            err_schema.close()
        self.assertIn("Unknown key 'responseSchema'", msg_schema)
        self.assertNotIn("Chave da API do Gemini inválida", msg_schema)

        err_api_key = urllib.error.HTTPError(
            url="https://mock.local/v1beta/models/x:generateContent",
            code=400,
            msg="Bad Request",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(json.dumps({
                "error": {"message": "API key not valid. Please pass a valid API key."}
            }).encode("utf-8")),
        )
        try:
            msg_key = transcriber._translate_gemini_http_error(err_api_key)
        finally:
            err_api_key.close()
        self.assertIn("Chave da API do Gemini inválida", msg_key)

        # 2. list_gemini_models filters incompatible legacy/special models
        fake_models_payload = {
            "models": [
                {"name": "models/gemini-pro", "displayName": "Gemini Pro", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-1.0-pro", "displayName": "Gemini 1.0 Pro", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-deep-research-preview", "displayName": "Deep Research", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-2.5-flash-customtools", "displayName": "Custom Tools", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-2.0-flash-tts", "displayName": "TTS", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-2.5-flash", "displayName": "Gemini 2.5 Flash", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-3-flash-preview", "displayName": "Gemini 3 Flash Preview", "supportedGenerationMethods": ["generateContent"]},
            ]
        }

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self) -> bytes:
                return json.dumps(fake_models_payload).encode("utf-8")

        with mock.patch("urllib.request.urlopen", return_value=_FakeResp()):
            models = transcriber.list_gemini_models("test-fake-key")
        ids = [m["id"] for m in models]
        self.assertIn("gemini-2.5-flash", ids)
        self.assertIn("gemini-3-flash-preview", ids)
        for excluded in (
            "gemini-pro",
            "gemini-1.0-pro",
            "gemini-deep-research-preview",
            "gemini-2.5-flash-customtools",
            "gemini-2.0-flash-tts",
        ):
            self.assertNotIn(excluded, ids)

        # 3. If structured JSON fallback returns HTTP 400 (model rejects responseSchema), plain-text retry recovers timestamps
        c1 = self.out_dir / "fallback_plain.mp3"
        c1.write_bytes(b"mp3_chunk")
        fake_uploaded = {"name": "files/fb_1", "uri": "https://mock.local/files/fb_1", "mimeType": "audio/mpeg"}
        with mock.patch.object(transcriber, "_upload_file_to_gemini", return_value=fake_uploaded), \
                mock.patch.object(transcriber, "_delete_gemini_file"), \
                mock.patch.object(transcriber, "_probe_duration_seconds", return_value=180.0), \
                mock.patch.object(
                    transcriber,
                    "_call_gemini_generate_content",
                    side_effect=[
                        "Texto corrido sem nenhum timestamp.",
                        transcriber.GeminiAPIError("responseSchema not supported", status_code=400, retryable=False),
                        "[00:00] Primeiro parágrafo recuperado.\n\n[01:15] Segundo parágrafo recuperado.",
                    ],
                ) as mock_gen:
            recovered = transcriber.transcribe_audio_with_gemini(
                audio_path=c1,
                ffmpeg_path=self.ffmpeg_path,
                tmp_dir=self.out_dir,
                api_key="test-fake-key",
                model="gemini-2.5-flash",
                style="timestamps",
                language="pt-BR",
                existing_chunks=[c1],
                retry_delays=(0.0,),
            )
        self.assertEqual(mock_gen.call_count, 3)
        self.assertIn("[00:00] Primeiro parágrafo recuperado.", recovered)
        self.assertIn("[01:15] Segundo parágrafo recuperado.", recovered)

    # ------------------------------------------------------------------
    # Mode 6: Screen Recording + Full HTTP Server Security & Lifecycle
    # ------------------------------------------------------------------
    def test_mode_recording_http_api_mp4_webm_and_security(self) -> None:
        srv = captur_server.create_server("127.0.0.1", 0, idle_timeout=0)
        srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
        srv_thread.start()
        host, port = srv.server_address
        api_base = f"http://{host}:{port}"
        ext_headers = {
            "Origin": "chrome-extension://gbfkjdjcamgkdndikamgomhlgapmmiib",
            "X-Captur-Client": "extension",
        }

        def req_json(method: str, path: str, body: dict | None = None, headers: dict | None = None):
            h = dict(headers if headers is not None else ext_headers)
            data = None
            if body is not None:
                data = json.dumps(body).encode("utf-8")
                h["Content-Type"] = "application/json"
            r = urllib.request.Request(f"{api_base}{path}", data=data, method=method, headers=h)
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))

        try:
            # 1. Security guard: reject unauthorized web Origin
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                req_json("GET", "/api/health", headers={"Origin": "https://evil.example"})
            self.assertEqual(ctx.exception.code, 403)

            # 2. Health endpoint
            code, health = req_json("GET", "/api/health")
            self.assertEqual(code, 200)
            self.assertTrue(health["ok"])
            self.assertTrue(health["ffmpeg_available"])

            # 3. Recording lifecycle -> MP4 and WebM with real WebM bytes
            webm_bytes = self.fixtures["webm"].read_bytes()
            for fmt in ("mp4", "webm"):
                code, start_data = req_json(
                    "POST",
                    "/api/recordings/start",
                    {"title": f"grav_teste_{fmt}", "format": fmt, "has_audio": True},
                )
                self.assertEqual(code, 201)
                rec_id = start_data["recording_id"]

                # Send in 2 sequential binary chunks
                mid = len(webm_bytes) // 2
                for part in (webm_bytes[:mid], webm_bytes[mid:]):
                    chunk_req = urllib.request.Request(
                        f"{api_base}/api/recordings/{rec_id}/chunk",
                        data=part,
                        method="POST",
                        headers={**ext_headers, "Content-Type": "application/octet-stream"},
                    )
                    with urllib.request.urlopen(chunk_req, timeout=10) as resp:
                        self.assertEqual(resp.status, 200)

                code, fin = req_json(
                    "POST",
                    f"/api/recordings/{rec_id}/finish",
                    {"title": f"grav_teste_{fmt}", "format": fmt, "has_audio": True},
                )
                self.assertEqual(code, 202)
                job_id = fin["job_id"]

                # Wait for async FFmpeg finalization
                deadline = time.monotonic() + 30.0
                job_state = None
                while time.monotonic() < deadline:
                    _, jresp = req_json("GET", f"/api/jobs/{job_id}")
                    job_state = jresp["job"]
                    if job_state["status"] in ("done", "error", "cancelled"):
                        break
                    time.sleep(0.15)
                self.assertIsNotNone(job_state)
                self.assertEqual(job_state["status"], "done", msg=f"Recording error: {job_state}")
                out_file = Path(job_state["filepath"])
                self.assertTrue(out_file.exists())
                self.assertEqual(out_file.suffix, f".{fmt}")
                probe = _run_ffmpeg_probe(self.ffmpeg_path, out_file)
                self.assertTrue(_has_video_stream(probe))
                self.assertTrue(_has_audio_stream(probe))

            # 4. Clear finished jobs
            code, cleared = req_json("DELETE", "/api/jobs")
            self.assertEqual(code, 200)
            self.assertGreaterEqual(cleared["removed"], 2)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
