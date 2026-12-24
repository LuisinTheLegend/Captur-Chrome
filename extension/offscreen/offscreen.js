/* Captur Offscreen Document: runs MediaRecorder + AudioContext safely in the background */

const SERVER_URL = "http://127.0.0.1:9847";

let activeRec = null;

function sanitizeFileBase(name) {
  return (
    String(name || "Gravacao")
      .replace(/[<>:"/\\|?*\x00-\x1f]+/g, "_")
      .replace(/\s+/g, " ")
      .trim()
      .slice(0, 90) || "Gravacao"
  );
}

function getElapsedMs(rec) {
  if (!rec) return 0;
  const now = Date.now();
  const pausedExtra = rec.status === "paused" && rec.pausedAt ? now - rec.pausedAt : 0;
  return Math.max(0, now - rec.startedAt - rec.totalPausedMs - pausedExtra);
}

function buildPublicState(rec) {
  if (!rec) return { active: false, status: "idle" };
  return {
    active: true,
    status: rec.status,
    startedAt: rec.startedAt,
    pausedAt: rec.pausedAt || 0,
    totalPausedMs: rec.totalPausedMs,
    elapsedMs: getElapsedMs(rec),
    format: rec.format,
    sourceMode: rec.sourceMode,
    hasSystemAudio: rec.hasSystemAudio,
    hasMic: rec.hasMic,
    title: rec.title,
    serverOnline: rec.serverOnline,
    recordingId: rec.recordingId || "",
  };
}

function pickMimeType(hasAudio) {
  const candidates = hasAudio
    ? [
        "video/webm;codecs=vp9,opus",
        "video/webm;codecs=vp8,opus",
        "video/webm;codecs=vp9",
        "video/webm",
      ]
    : ["video/webm;codecs=vp9", "video/webm;codecs=vp8", "video/webm"];
  for (const mime of candidates) {
    if (MediaRecorder.isTypeSupported(mime)) return mime;
  }
  return "";
}

function pickBitrate(resolution, fps) {
  const highFps = Number(fps) >= 50;
  if (String(resolution) === "720") {
    return highFps ? 3_500_000 : 2_500_000;
  }
  return highFps ? 6_000_000 : 4_000_000;
}

function buildVideoConstraints(sourceMode, streamId, resolution, fps) {
  const maxFrameRate = Number(fps) === 60 ? 60 : 30;
  const mandatory = {
    chromeMediaSource: sourceMode === "current_tab" ? "tab" : "desktop",
    chromeMediaSourceId: streamId,
    maxFrameRate,
  };
  if (String(resolution) === "1080") {
    mandatory.maxWidth = 1920;
    mandatory.maxHeight = 1080;
  } else if (String(resolution) === "720") {
    mandatory.maxWidth = 1280;
    mandatory.maxHeight = 720;
  }
  return { mandatory };
}

function stopMediaResources(rec) {
  if (!rec) return;
  for (const stream of [rec.combinedStream, rec.desktopStream, rec.micStream]) {
    if (!stream) continue;
    try {
      stream.getTracks().forEach((t) => {
        t.onended = null;
        t.stop();
      });
    } catch {
      // ignore
    }
  }
  if (rec.audioCtx) {
    rec.audioCtx.close().catch(() => {});
  }
}

function notifyBackground(message) {
  chrome.runtime.sendMessage({ from: "offscreen", ...message }).catch(() => {});
}

async function uploadChunk(rec, blob) {
  if (!blob || blob.size === 0) return;
  if (!rec.serverOnline || !rec.recordingId || rec.uploadFailed) {
    rec.localChunks.push(blob);
    return;
  }
  const buf = await blob.arrayBuffer();
  try {
    const resp = await fetch(`${SERVER_URL}/api/recordings/${rec.recordingId}/chunk`, {
      method: "POST",
      headers: {
        "Content-Type": "application/octet-stream",
        "X-Captur-Client": "extension",
      },
      body: buf,
    });
    if (!resp.ok) {
      throw new Error(`HTTP ${resp.status}`);
    }
  } catch (err) {
    // Keep chunk locally so user does not lose the recording if server drops mid-way
    rec.uploadFailed = true;
    rec.localChunks.push(blob);
    console.warn("Captur recording chunk upload failed; switching to local fallback:", err);
  }
}

async function finalizeStop(rec, cancelled) {
  if (!rec || rec.stopping) return;
  rec.stopping = true;
  rec.cancelled = cancelled;

  try {
    if (rec.mediaRecorder && rec.mediaRecorder.state !== "inactive") {
      await new Promise((resolve) => {
        rec.onRecorderStopped = resolve;
        try {
          rec.mediaRecorder.stop();
        } catch {
          resolve();
        }
      });
    }
  } finally {
    stopMediaResources(rec);
  }

  try {
    await rec.uploadChain;
  } catch {
    // handled inside uploadChunk
  }

  if (activeRec === rec) {
    activeRec = null;
  }

  if (cancelled) {
    if (rec.serverOnline && rec.recordingId) {
      fetch(`${SERVER_URL}/api/recordings/${rec.recordingId}`, {
        method: "DELETE",
        headers: { "X-Captur-Client": "extension" },
      }).catch(() => {});
    }
    rec.localChunks = [];
    notifyBackground({ type: "RECORDING_CANCELLED" });
    return;
  }

  if (rec.serverOnline && rec.recordingId && !rec.uploadFailed) {
    try {
      const resp = await fetch(`${SERVER_URL}/api/recordings/${rec.recordingId}/finish`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Captur-Client": "extension",
        },
        body: JSON.stringify({
          title: rec.title,
          format: rec.format,
          has_audio: rec.hasSystemAudio || rec.hasMic,
        }),
      });
      const data = await resp.json().catch(() => ({}));
      if (resp.ok && data.ok) {
        notifyBackground({
          type: "RECORDING_FINISHED_SERVER",
          job_id: data.job_id,
          job: data.job,
        });
        return;
      }
      throw new Error(data.error || `Erro HTTP ${resp.status}`);
    } catch (err) {
      notifyBackground({
        type: "RECORDING_ERROR",
        error: (err && err.message) || "Falha ao finalizar gravação no servidor local.",
      });
      return;
    }
  }

  if (!rec.localChunks.length) {
    notifyBackground({
      type: "RECORDING_ERROR",
      error: "Nenhum dado de vídeo foi capturado durante a gravação.",
    });
    return;
  }

  const blob = new Blob(rec.localChunks, { type: "video/webm" });
  const objectUrl = URL.createObjectURL(blob);
  const filename = `${sanitizeFileBase(rec.title)}.webm`;
  rec.localChunks = [];

  notifyBackground({
    type: "RECORDING_FINISHED_DIRECT",
    url: objectUrl,
    filename,
  });

  // Keep blob URL alive long enough for chrome.downloads to read it
  setTimeout(() => URL.revokeObjectURL(objectUrl), 10000);
}

async function startRecording(opts) {
  if (activeRec) {
    throw new Error("Já existe uma gravação em andamento.");
  }

  const sourceMode = opts.sourceMode === "current_tab" ? "current_tab" : "picker";
  const wantSystemAudio = Boolean(opts.includeSystemAudio) && opts.canRequestAudioTrack !== false;
  const wantMic = Boolean(opts.includeMic);
  const resolution = String(opts.resolution || "native");
  const fps = Number(opts.fps) === 60 ? 60 : 30;
  const format = opts.format === "webm" ? "webm" : "mp4";
  const title = String(opts.title || "").trim() || "Gravacao";
  const streamId = String(opts.streamId || "");

  if (!streamId) {
    throw new Error("ID de captura não fornecido.");
  }

  const videoConstraints = buildVideoConstraints(sourceMode, streamId, resolution, fps);
  let desktopStream = null;
  if (wantSystemAudio) {
    try {
      desktopStream = await navigator.mediaDevices.getUserMedia({
        video: videoConstraints,
        audio: {
          mandatory: {
            chromeMediaSource: sourceMode === "current_tab" ? "tab" : "desktop",
            chromeMediaSourceId: streamId,
          },
        },
      });
    } catch {
      // Fallback cleanly to video-only if audio track isn't supported for the chosen source
      desktopStream = await navigator.mediaDevices.getUserMedia({
        video: videoConstraints,
        audio: false,
      });
    }
  } else {
    desktopStream = await navigator.mediaDevices.getUserMedia({
      video: videoConstraints,
      audio: false,
    });
  }

  let micStream = null;
  let micWarning = "";
  if (wantMic) {
    try {
      micStream = await navigator.mediaDevices.getUserMedia({
        audio: {
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
        },
        video: false,
      });
    } catch (err) {
      micWarning =
        err && err.name === "NotAllowedError"
          ? "Microfone não autorizado; gravando sem microfone."
          : "Microfone indisponível; gravando sem microfone.";
    }
  }

  const videoTracks = desktopStream.getVideoTracks();
  const sysAudioTracks = desktopStream.getAudioTracks();
  const micAudioTracks = micStream ? micStream.getAudioTracks() : [];

  const hasSystemAudio = sysAudioTracks.length > 0;
  const hasMic = micAudioTracks.length > 0;

  let audioCtx = null;
  let finalAudioTracks = [];

  // Keep tab audio audible to the user while recording the current tab
  if ((sourceMode === "current_tab" && hasSystemAudio) || (hasSystemAudio && hasMic)) {
    audioCtx = new AudioContext();
    if (audioCtx.state === "suspended") {
      await audioCtx.resume().catch(() => {});
    }
    const sysSource = hasSystemAudio ? audioCtx.createMediaStreamSource(new MediaStream(sysAudioTracks)) : null;
    if (sourceMode === "current_tab" && sysSource) {
      sysSource.connect(audioCtx.destination);
    }
    if (hasSystemAudio && hasMic) {
      const dest = audioCtx.createMediaStreamDestination();
      sysSource.connect(dest);
      const micSource = audioCtx.createMediaStreamSource(new MediaStream(micAudioTracks));
      // Do NOT connect micSource to audioCtx.destination (avoids echo/feedback)
      micSource.connect(dest);
      finalAudioTracks = dest.stream.getAudioTracks();
    } else if (hasSystemAudio) {
      finalAudioTracks = sysAudioTracks;
    } else if (hasMic) {
      finalAudioTracks = micAudioTracks;
    }
  } else if (hasSystemAudio) {
    finalAudioTracks = sysAudioTracks;
  } else if (hasMic) {
    finalAudioTracks = micAudioTracks;
  }

  const combinedStream = new MediaStream([...videoTracks, ...finalAudioTracks]);
  const mimeType = pickMimeType(finalAudioTracks.length > 0);
  const recorderOptions = {
    videoBitsPerSecond: pickBitrate(resolution, fps),
  };
  if (mimeType) {
    recorderOptions.mimeType = mimeType;
  }
  if (finalAudioTracks.length > 0) {
    recorderOptions.audioBitsPerSecond = 160_000;
  }

  const mediaRecorder = new MediaRecorder(combinedStream, recorderOptions);
  const rec = {
    mediaRecorder,
    combinedStream,
    desktopStream,
    micStream,
    audioCtx,
    format,
    sourceMode,
    hasSystemAudio,
    hasMic,
    title,
    serverOnline: Boolean(opts.serverOnline),
    recordingId: opts.recordingId || "",
    startedAt: Date.now(),
    pausedAt: 0,
    totalPausedMs: 0,
    status: "recording",
    uploadChain: Promise.resolve(),
    uploadFailed: false,
    localChunks: [],
    stopping: false,
    cancelled: false,
    onRecorderStopped: null,
  };

  mediaRecorder.ondataavailable = (ev) => {
    if (!ev.data || ev.data.size === 0 || rec.cancelled) return;
    rec.uploadChain = rec.uploadChain.then(() => uploadChunk(rec, ev.data));
  };

  mediaRecorder.onstop = () => {
    if (typeof rec.onRecorderStopped === "function") {
      const done = rec.onRecorderStopped;
      rec.onRecorderStopped = null;
      done();
    }
  };

  mediaRecorder.onerror = () => {
    finalizeStop(rec, false);
  };

  if (videoTracks[0]) {
    videoTracks[0].onended = () => {
      finalizeStop(rec, false);
    };
  }

  activeRec = rec;
  mediaRecorder.start(3000);

  const state = buildPublicState(rec);
  notifyBackground({ type: "RECORDING_STATE_CHANGED", state });
  return { ok: true, state, warning: micWarning };
}

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  if (!message || message.target !== "offscreen") return false;

  if (message.type === "OFFSCREEN_GET_STATE") {
    sendResponse({ ok: true, state: buildPublicState(activeRec) });
    return false;
  }

  if (message.type === "OFFSCREEN_START_RECORDING") {
    startRecording(message.options || {})
      .then((res) => sendResponse(res))
      .catch((err) => {
        sendResponse({
          ok: false,
          error: (err && err.message) || "Não foi possível iniciar a gravação.",
        });
      });
    return true;
  }

  if (message.type === "OFFSCREEN_PAUSE_RECORDING") {
    if (!activeRec || activeRec.status !== "recording") {
      sendResponse({ ok: false, error: "Nenhuma gravação ativa." });
      return false;
    }
    try {
      activeRec.mediaRecorder.pause();
      activeRec.status = "paused";
      activeRec.pausedAt = Date.now();
      const state = buildPublicState(activeRec);
      notifyBackground({ type: "RECORDING_STATE_CHANGED", state });
      sendResponse({ ok: true, state });
    } catch (err) {
      sendResponse({ ok: false, error: err.message });
    }
    return false;
  }

  if (message.type === "OFFSCREEN_RESUME_RECORDING") {
    if (!activeRec || activeRec.status !== "paused") {
      sendResponse({ ok: false, error: "A gravação não está pausada." });
      return false;
    }
    try {
      activeRec.mediaRecorder.resume();
      if (activeRec.pausedAt) {
        activeRec.totalPausedMs += Math.max(0, Date.now() - activeRec.pausedAt);
        activeRec.pausedAt = 0;
      }
      activeRec.status = "recording";
      const state = buildPublicState(activeRec);
      notifyBackground({ type: "RECORDING_STATE_CHANGED", state });
      sendResponse({ ok: true, state });
    } catch (err) {
      sendResponse({ ok: false, error: err.message });
    }
    return false;
  }

  if (message.type === "OFFSCREEN_STOP_RECORDING") {
    if (!activeRec) {
      sendResponse({ ok: false, error: "Nenhuma gravação ativa." });
      return false;
    }
    finalizeStop(activeRec, false)
      .then(() => sendResponse({ ok: true }))
      .catch((err) => sendResponse({ ok: false, error: err.message }));
    return true;
  }

  if (message.type === "OFFSCREEN_CANCEL_RECORDING") {
    if (!activeRec) {
      sendResponse({ ok: true });
      return false;
    }
    finalizeStop(activeRec, true)
      .then(() => sendResponse({ ok: true }))
      .catch((err) => sendResponse({ ok: false, error: err.message }));
    return true;
  }

  return false;
});
