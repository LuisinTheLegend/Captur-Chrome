/* Captur Popup Controller */

const SERVER_URL = "http://127.0.0.1:9847";
const KNOWN_PUBLIC_HOSTS_RE =
  /(^|\.)(youtube\.com|youtu\.be|instagram\.com|tiktok\.com|x\.com|twitter\.com|reddit\.com|vimeo\.com|twitch\.tv|dailymotion\.com|facebook\.com|fb\.watch|kwai\.com|pinterest\.com)$/i;

const MODE_LABELS = {
  video_audio: "Vídeo+Áudio",
  audio: "Só Áudio",
  video_only: "Só Vídeo",
  thumbnail: "Thumbnail",
  frame: "Frame",
  transcribe: "Transcrição",
  recording: "Gravação",
};

const state = {
  serverOnline: false,
  activeTabId: null,
  activeTabUrl: "",
  activeTabTitle: "",
  pageScan: null,
  sniffedMedia: [],
  tabSubtitles: [],
  analyzedInfo: null,
  selectedSourceUrl: "",
  selectedSourceKind: "page",
  userSelectedSource: false,
  sourceMetaByUrl: new Map(),
  pollTimer: null,
  saveAsDirect: false,
  geminiConfigured: false,
  geminiModel: "",
  loadedLocalGeminiModel: false,
  userChangedGeminiModel: false,
  userChangedTranscribeStyle: false,
  userChangedTranscribeFormat: false,
  userChangedTranscribeLanguage: false,
  lastWakeError: "",
  recordingState: { active: false, status: "idle" },
  recTimerId: null,
  autoFilename: "",
  userEditedFilename: false,
  autoFrameTimestamp: "00:00",
  userEditedFrameTimestamp: false,
};

const DEFAULT_OFFLINE_TEXT =
  "Downloads diretos HTML5, thumbnails e captura de frame funcionam agora. Para iniciar automaticamente sob demanda em qualquer site, execute <code>server\\install-native-host.bat</code> (1 vez) ou abra <code>server\\start-server.bat</code>.";

const $ = (id) => document.getElementById(id);

function isKnownPublicHost(url) {
  try {
    const host = new URL(url).hostname;
    return KNOWN_PUBLIC_HOSTS_RE.test(host);
  } catch {
    return false;
  }
}

function normalizeCandidateUrl(rawUrl) {
  const wistiaMatch = String(rawUrl || "").match(
    /^https?:\/\/fast\.wistia\.(net|com)\/embed\/medias\/([a-zA-Z0-9]+)/i
  );
  if (wistiaMatch) {
    return `https://fast.wistia.net/embed/iframe/${wistiaMatch[2]}`;
  }
  return rawUrl;
}

const PREVIEW_HINT_RE =
  /(^|[\/_\-.?&=])(preview|smart[_-]?autoplay|autoplay|teaser|trailer|thumb(nail)?s?|storyboard|sprite|sample|bumper|preroll|pre[_-]?roll|loop|clip|short)([\/_\-.?&=]|$)/i;

function formatSourceShortName(rawUrl) {
  try {
    const parsed = new URL(rawUrl);
    const parts = parsed.pathname.split("/").filter(Boolean);
    const host = parsed.hostname.length > 22 ? `${parsed.hostname.slice(0, 20)}…` : parsed.hostname;
    if (parts.length) {
      const last = decodeURIComponent(parts[parts.length - 1]).slice(0, 28);
      const prev = parts.length >= 2 ? decodeURIComponent(parts[parts.length - 2]) : "";
      const tail = prev && prev.length <= 20 ? `${prev}/${last}` : last;
      return `${tail} · ${host}`;
    }
    return host;
  } catch {
    return String(rawUrl || "").slice(0, 40);
  }
}

function classifyPerfUrl(rawUrl) {
  const url = normalizeCandidateUrl(rawUrl);
  if (/\.m3u8(\?|#|\/|$)/i.test(url) || (/(\/hls\/|manifest)/i.test(url) && /m3u8/i.test(url))) {
    if (PREVIEW_HINT_RE.test(url)) {
      return { url, kind: "stream", priority: 35, label: "Preview / Autoplay (.m3u8)" };
    }
    if (/(^|[\/_\-.])(audio|a\d+|_a)(\.|[\/_\-]|$)|\/audio\//i.test(url)) {
      return { url, kind: "stream", priority: 55, label: "Stream HLS Áudio (.m3u8)" };
    }
    if (
      /(^|[\/_\-.])(2160|1440|1080|720|540|480|360|240|144)p?([\/_\-.]|$)|chunklist|video[_-]?\d|variant|rendition|media[_-]?\d/i.test(
        url
      ) ||
      /(^|[\/_\-.])video\.m3u8(\?|#|$)/i.test(url)
    ) {
      return { url, kind: "stream", priority: 95, label: "Stream HLS Variante (.m3u8)" };
    }
    if (/(master|manifest|main|abr)(\.|[\/_\-]|$)/i.test(url)) {
      return { url, kind: "stream", priority: 115, label: "Stream HLS Principal (.m3u8)" };
    }
    if (/(playlist|index|hls)(\.|[\/_\-]|$)/i.test(url)) {
      return { url, kind: "stream", priority: 110, label: "Stream HLS Principal (.m3u8)" };
    }
    return { url, kind: "stream", priority: 100, label: "Stream HLS (.m3u8)" };
  }
  if (/\.mpd(\?|#|\/|$)/i.test(url)) {
    if (PREVIEW_HINT_RE.test(url)) {
      return { url, kind: "stream", priority: 35, label: "Preview / Autoplay (.mpd)" };
    }
    return { url, kind: "stream", priority: 105, label: "Stream DASH (.mpd)" };
  }
  if (
    /(player[-a-z0-9]*\.tv\.pandavideo\.com\.br\/embed|player\.vimeo\.com\/video\/|fast\.wistia\.(net|com)\/embed\/|iframe\.mediadelivery\.net\/embed\/|iframe\.videodelivery\.net\/|cloudflarestream\.com\/.*\/iframe|stream\.mux\.com|youtube(-nocookie)?\.com\/embed\/)/i.test(
      url
    )
  ) {
    return { url, kind: "embed", priority: 60, label: "Player/Stream incorporado" };
  }
  if (/\.(mp4|webm|mov|m4v|bin)(\?|#|\/|$)/i.test(url)) {
    if (PREVIEW_HINT_RE.test(url)) {
      return { url, kind: "direct_video", priority: 35, label: "Preview direto" };
    }
    const isWistiaBin = /embed-ssl\.wistia\.com\/deliveries\/[a-zA-Z0-9]+\.bin/i.test(url);
    return {
      url,
      kind: "direct_video",
      priority: isWistiaBin ? 92 : 88,
      label: isWistiaBin ? "Vídeo Wistia (.bin)" : "Vídeo direto",
    };
  }
  return null;
}

function formatDuration(seconds) {
  if (!Number.isFinite(seconds) || seconds <= 0) return "";
  const total = Math.floor(seconds);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h > 0) {
    return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  }
  return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

function parseTimestampToSeconds(raw) {
  const val = String(raw || "").trim();
  if (!val) return 0;
  if (/^\d+(\.\d+)?$/.test(val)) {
    return Math.max(0, parseFloat(val));
  }
  const parts = val.split(":").map((p) => Number(p.trim()));
  if (parts.some((n) => !Number.isFinite(n) || n < 0)) return 0;
  if (parts.length === 2) return parts[0] * 60 + parts[1];
  if (parts.length === 3) return parts[0] * 3600 + parts[1] * 60 + parts[2];
  return 0;
}

function sanitizeFileBase(name) {
  return (
    (name || "captur_midia")
      .replace(/[<>:"/\\|?*\x00-\x1f]+/g, "_")
      .replace(/\s+/g, " ")
      .trim()
      .slice(0, 90) || "captur_midia"
  );
}

const KNOWN_MEDIA_EXT_RE = /\.(mp4|webm|mkv|mov|m4v|m4a|mp3|wav|ogg|opus|aac|flac|m3u8|mpd|bin|ts)$/i;

function stripMatchingExt(name, ext) {
  let text = String(name || "").trim();
  const cleanExt = String(ext || "").trim().replace(/^\./, "").toLowerCase();
  if (!text) return text;
  for (let i = 0; i < 3; i += 1) {
    let stripped = false;
    if (cleanExt) {
      const suffix = `.${cleanExt}`;
      if (text.toLowerCase().endsWith(suffix) && text.length > suffix.length) {
        const trimmed = text.slice(0, -suffix.length).trim();
        if (trimmed) {
          text = trimmed;
          stripped = true;
        }
      }
    }
    if (!stripped && KNOWN_MEDIA_EXT_RE.test(text)) {
      const trimmed = text.replace(KNOWN_MEDIA_EXT_RE, "").trim();
      if (trimmed) {
        text = trimmed;
        stripped = true;
      }
    }
    if (!stripped) break;
  }
  return text;
}

const PLACEHOLDER_TITLES = new Set([
  "carregando informações da aba...",
  "cole um link acima para baixar",
  "cole um link ou acesse uma página com vídeo",
  "mídia da página",
]);

function setAutoFilename(rawTitle) {
  const cleanRaw = String(rawTitle || "").trim();
  if (!cleanRaw || PLACEHOLDER_TITLES.has(cleanRaw.toLowerCase())) return;
  const safe = sanitizeFileBase(stripMatchingExt(cleanRaw, ""));
  state.autoFilename = safe;
  const input = $("input-filename");
  if (input && !state.userEditedFilename) {
    input.value = safe;
  }
}

function getCustomFilename() {
  const input = $("input-filename");
  if (!input || !state.userEditedFilename) return "";
  return input.value.trim();
}

function resetFilenameOverride() {
  state.userEditedFilename = false;
  const input = $("input-filename");
  if (input) input.value = state.autoFilename || "";
  const resetBtn = $("btn-reset-filename");
  if (resetBtn) resetBtn.classList.add("hidden");
}

function setFeedback(text, kind = "info") {
  const bar = $("feedback-bar");
  if (!text) {
    bar.classList.add("hidden");
    bar.textContent = "";
    bar.classList.remove("error", "success");
    return;
  }
  bar.textContent = text;
  bar.classList.remove("hidden", "error", "success");
  if (kind === "error") bar.classList.add("error");
  if (kind === "success") bar.classList.add("success");
}

async function apiFetch(path, options = {}) {
  const headers = {
    "X-Captur-Client": "extension",
    ...(options.body ? { "Content-Type": "application/json" } : {}),
    ...(options.headers || {}),
  };
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), options.timeoutMs || 25000);
  try {
    const resp = await fetch(`${SERVER_URL}${path}`, {
      ...options,
      headers,
      signal: controller.signal,
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || data.ok === false) {
      throw new Error(data.error || `Erro HTTP ${resp.status}`);
    }
    return data;
  } finally {
    clearTimeout(timer);
  }
}

function ensureSelectHasOption(sel, modelId) {
  if (!modelId) return;
  const exists = Array.from(sel.options).some((o) => o.value === modelId);
  if (!exists) {
    const opt = document.createElement("option");
    opt.value = modelId;
    opt.textContent = modelId;
    sel.appendChild(opt);
  }
  sel.value = modelId;
}

function persistSelectedGeminiModel(modelId, syncServer = true) {
  const clean = String(modelId || "").trim();
  if (!clean) return Promise.resolve();
  state.geminiModel = clean;
  state.loadedLocalGeminiModel = true;
  ensureSelectHasOption($("select-default-gemini-model"), clean);
  ensureSelectHasOption($("tr-model"), clean);
  chrome.storage.local.set({ lastGeminiModel: clean }).catch(() => {});
  if (syncServer && state.serverOnline) {
    return apiFetch("/api/settings", {
      method: "POST",
      body: JSON.stringify({ gemini_model: clean }),
    }).catch(() => {});
  }
  return Promise.resolve();
}

function populateGeminiModelSelects(models, preferredId) {
  if (!Array.isArray(models) || !models.length) return;
  const selects = [$("select-default-gemini-model"), $("tr-model")];
  for (const sel of selects) {
    sel.innerHTML = "";
    for (const m of models) {
      const opt = document.createElement("option");
      opt.value = m.id;
      opt.textContent = m.display_name && m.display_name !== m.id ? `${m.display_name} (${m.id})` : m.id;
      sel.appendChild(opt);
    }
  }

  const target = state.userChangedGeminiModel ? state.geminiModel : (preferredId || state.geminiModel);
  const chosen = models.some((m) => m.id === target) ? target : models[0].id;
  state.geminiModel = chosen;
  $("select-default-gemini-model").value = chosen;
  $("tr-model").value = chosen;
  chrome.storage.local.set({ lastGeminiModel: chosen }).catch(() => {});

  if (preferredId && chosen !== preferredId && state.serverOnline) {
    apiFetch("/api/settings", {
      method: "POST",
      body: JSON.stringify({ gemini_model: chosen }),
    }).catch(() => {});
  }
}

async function loadLiveGeminiModels(silent = true) {
  if (!state.serverOnline || !state.geminiConfigured) return;
  const btn = $("btn-refresh-models");
  if (btn && !silent) btn.textContent = "Buscando...";
  try {
    const res = await apiFetch("/api/gemini-models", { timeoutMs: 15000 });
    if (res && Array.isArray(res.models) && res.models.length) {
      const preferred = state.userChangedGeminiModel
        ? state.geminiModel
        : (state.geminiModel || res.selected);
      populateGeminiModelSelects(res.models, preferred);
      if (!silent) {
        setFeedback(`${res.models.length} modelos disponíveis carregados da sua conta.`, "success");
      }
    } else if (!silent) {
      setFeedback("Nenhum modelo compatível retornado pela API.", "error");
    }
  } catch (err) {
    if (!silent) setFeedback(err.message, "error");
  } finally {
    if (btn) btn.textContent = "Atualizar";
  }
}

function applyGeminiSettingsUI(data) {
  const configured = Boolean(data.gemini_api_key_set ?? data.gemini_configured);
  state.geminiConfigured = configured;
  if (!state.userChangedGeminiModel && data.gemini_model) {
    if (state.loadedLocalGeminiModel && state.geminiModel && state.geminiModel !== data.gemini_model) {
      ensureSelectHasOption($("select-default-gemini-model"), state.geminiModel);
      ensureSelectHasOption($("tr-model"), state.geminiModel);
      if (state.serverOnline) {
        apiFetch("/api/settings", {
          method: "POST",
          body: JSON.stringify({ gemini_model: state.geminiModel }),
        }).catch(() => {});
      }
    } else {
      state.geminiModel = data.gemini_model;
      ensureSelectHasOption($("select-default-gemini-model"), data.gemini_model);
      ensureSelectHasOption($("tr-model"), data.gemini_model);
      chrome.storage.local.set({ lastGeminiModel: data.gemini_model }).catch(() => {});
    }
  }

  const badge = $("gemini-key-badge");
  if (configured) {
    badge.textContent = data.gemini_api_key_masked
      ? `Configurada (${data.gemini_api_key_masked})`
      : "Configurada";
    badge.classList.add("set");
  } else {
    badge.textContent = "Não configurada";
    badge.classList.remove("set");
  }
  $("tr-key-alert").classList.toggle("hidden", configured);
}

function applyServerOnlineUI(data) {
  const pill = $("server-status");
  const statusText = $("status-text");
  const banner = $("offline-banner");
  const stopBtn = $("btn-stop-server");

  state.serverOnline = true;
  pill.classList.add("online");
  pill.classList.remove("direct");
  statusText.textContent = data.on_demand ? "Sob demanda" : "Servidor ativo";
  pill.title = data.on_demand
    ? "Iniciado sob demanda — desliga após 10 min sem uso"
    : "Servidor local conectado";
  banner.classList.add("hidden");
  stopBtn.classList.remove("hidden");
  if (data.download_dir) {
    $("input-download-dir").value = data.download_dir;
  }
  applyGeminiSettingsUI(data);
}

function applyServerOfflineUI(reason = "") {
  const pill = $("server-status");
  const statusText = $("status-text");
  const banner = $("offline-banner");
  const infoText = banner.querySelector(".offline-info p");
  const stopBtn = $("btn-stop-server");

  state.serverOnline = false;
  pill.classList.remove("online");
  pill.classList.add("direct");
  statusText.textContent = "Modo direto";
  pill.title = reason ? `Servidor local desligado — ${reason}` : "Servidor local desligado";
  if (infoText) {
    infoText.innerHTML = DEFAULT_OFFLINE_TEXT;
    if (reason) {
      const diag = document.createElement("span");
      diag.style.display = "block";
      diag.style.marginTop = "4px";
      diag.style.color = "#ffb8b8";
      diag.textContent = `Detalhe: ${reason}`;
      infoText.appendChild(diag);
    }
  }
  banner.classList.remove("hidden");
  stopBtn.classList.add("hidden");
}

async function checkServerHealth(autoWake = true) {
  const pill = $("server-status");
  const statusText = $("status-text");

  try {
    const data = await apiFetch("/api/health", { timeoutMs: 800 });
    if (data && data.ok) {
      state.lastWakeError = "";
      applyServerOnlineUI(data);
      return true;
    }
  } catch {
    // Server not listening yet
  }

  let wakeError = "";
  if (autoWake) {
    pill.classList.remove("online", "direct");
    statusText.textContent = "Iniciando...";
    try {
      const wake = await chrome.runtime.sendMessage({ type: "ENSURE_SERVER" });
      if (wake && wake.ok) {
        for (let attempt = 0; attempt < 2; attempt += 1) {
          try {
            const data = await apiFetch("/api/health", { timeoutMs: 2500 });
            if (data && data.ok) {
              state.lastWakeError = "";
              applyServerOnlineUI(data);
              return true;
            }
          } catch {
            if (attempt === 0) {
              await new Promise((r) => setTimeout(r, 300));
            }
          }
        }
        wakeError = "Host nativo respondeu OK, mas /api/health não ficou acessível.";
      } else if (wake && wake.error) {
        wakeError = wake.error;
      }
    } catch (err) {
      wakeError = (err && err.message) || "Falha ao chamar Native Messaging Host.";
    }
  }

  state.lastWakeError = wakeError;
  applyServerOfflineUI(wakeError);
  return false;
}

async function ensureServerBeforeAction() {
  if (state.serverOnline) return true;
  return checkServerHealth(true);
}

function updatePreviewCard({ title, thumbnail, duration, site, maxRes }) {
  $("preview-title").textContent = title || "Cole um link ou acesse uma página com vídeo";
  $("preview-site").textContent = site || "Web";
  setAutoFilename(title);

  const thumbImg = $("preview-thumb");
  const placeholder = $("thumb-placeholder");
  if (thumbnail) {
    thumbImg.src = thumbnail;
    thumbImg.classList.remove("hidden");
    placeholder.classList.add("hidden");
    thumbImg.onerror = () => {
      thumbImg.classList.add("hidden");
      placeholder.classList.remove("hidden");
    };
  } else {
    thumbImg.classList.add("hidden");
    placeholder.classList.remove("hidden");
  }

  const durBadge = $("badge-duration");
  const durStr = formatDuration(duration);
  if (durStr) {
    durBadge.textContent = durStr;
    durBadge.classList.remove("hidden");
  } else {
    durBadge.classList.add("hidden");
  }

  const resBadge = $("preview-max-res");
  if (maxRes) {
    resBadge.textContent = `${maxRes}p`;
    resBadge.classList.remove("hidden");
  } else {
    resBadge.classList.add("hidden");
  }
}

function populateQualityDropdowns(resolutions) {
  const ids = ["va-quality", "vo-quality"];
  const defaults = [2160, 1440, 1080, 720, 480, 360];
  const list = Array.isArray(resolutions) && resolutions.length ? resolutions : defaults;

  for (const id of ids) {
    const sel = $(id);
    const prev = sel.value;
    sel.innerHTML = "";
    const bestOpt = document.createElement("option");
    bestOpt.value = "best";
    bestOpt.textContent = "Melhor disponível";
    sel.appendChild(bestOpt);

    for (const h of list) {
      const opt = document.createElement("option");
      opt.value = String(h);
      opt.textContent =
        h >= 2160 ? `${h}p (4K)` : h === 1080 ? "1080p (Full HD)" : h === 720 ? "720p (HD)" : `${h}p`;
      sel.appendChild(opt);
    }

    if (Array.from(sel.options).some((o) => o.value === prev)) {
      sel.value = prev;
    }
  }
}

function updateDiagnosticsBox() {
  const box = $("diag-box");
  const diag = state.pageScan?.diag;
  const lines = [];
  if (diag) {
    lines.push(
      `Frames: ${diag.frameCount} | <video>: ${diag.videoCount} (blob: ${diag.blobVideoCount})`
    );
    lines.push(
      `Iframes player: ${diag.iframeHosts.length ? diag.iframeHosts.join(", ") : "nenhum"}`
    );
    lines.push(`Recursos performance: ${diag.perfHitsCount} | Rede capturada: ${state.sniffedMedia.length}`);
  } else {
    lines.push(`Rede capturada: ${state.sniffedMedia.length} | Varredura de aba indisponível`);
  }
  const detectedUrls = Array.from(state.sourceMetaByUrl.values())
    .filter((m) => m.kind !== "page")
    .slice(0, 6);
  if (detectedUrls.length) {
    lines.push("Fontes:");
    for (const m of detectedUrls) {
      lines.push(`- [${m.priority ?? 0}] ${formatSourceShortName(m.url)}`);
    }
  }
  box.textContent = lines.join("\n");
}

function refreshSourcesStrip() {
  const strip = $("sources-strip");
  const select = $("select-source");
  const hint = $("stream-hint");

  const pageUrl = $("input-url").value.trim() || state.activeTabUrl;
  const detectedOptions = [];
  const byUrl = new Map();

  const pushUnique = (item) => {
    if (!item.url) return;
    const existing = byUrl.get(item.url);
    if (existing) {
      if ((item.priority || 0) > (existing.priority || 0)) {
        existing.priority = item.priority;
        existing.kind = item.kind;
        existing.label = item.label;
      }
      if (!existing.headers && item.headers) {
        existing.headers = item.headers;
      }
      return;
    }
    byUrl.set(item.url, item);
    detectedOptions.push(item);
  };

  const framesWithVideo = new Set(
    ((state.pageScan && state.pageScan.media) || [])
      .filter((m) => m.tag === "video" && m.frameUrl)
      .map((m) => m.frameUrl)
  );

  // 1. Sniffed network streams (HLS/DASH/embeds/MP4/audio sorted by priority)
  for (const item of state.sniffedMedia) {
    const kind =
      item.kind === "audio"
        ? "direct_audio"
        : item.kind === "video"
          ? "direct_video"
          : item.kind === "embed"
            ? "embed"
            : "stream";
    const defaultPriority =
      kind === "stream" ? 100 : kind === "direct_video" ? 88 : kind === "embed" ? 60 : 40;
    pushUnique({
      url: item.url,
      kind,
      priority: Number.isFinite(item.priority) ? item.priority : defaultPriority,
      headers: item.headers || undefined,
      label: `[Detectado] ${item.label} — ${item.shortName}`,
    });
  }

  // 2. Performance resources already loaded before popup opened
  if (state.pageScan && Array.isArray(state.pageScan.perfMedia)) {
    for (const pm of state.pageScan.perfMedia) {
      const classified = classifyPerfUrl(pm.url);
      if (!classified) continue;
      pushUnique({
        url: classified.url,
        kind: classified.kind,
        priority: classified.priority,
        headers: pm.frameUrl ? { Referer: pm.frameUrl } : undefined,
        label: `[Detectado] ${classified.label} — ${formatSourceShortName(classified.url)}`,
      });
    }
  }

  // 3. Embedded player iframes found across all frames (incl. Shadow DOM)
  if (state.pageScan && Array.isArray(state.pageScan.embeds)) {
    for (const emb of state.pageScan.embeds) {
      const url = normalizeCandidateUrl(emb.url);
      if (url && /^https?:\/\//i.test(url)) {
        let host = url;
        try {
          host = new URL(url).hostname;
        } catch {
          // keep raw
        }
        pushUnique({
          url,
          kind: "embed",
          priority: framesWithVideo.has(url) ? 70 : 60,
          headers: emb.referer ? { Referer: emb.referer } : state.activeTabUrl ? { Referer: state.activeTabUrl } : undefined,
          label: `[Detectado] Player incorporado (${host})`,
        });
      }
    }
  }

  // 4. Direct <video> / <audio> elements found across all frames
  if (state.pageScan && Array.isArray(state.pageScan.media)) {
    for (const item of state.pageScan.media) {
      if (item.src && !item.isBlob && /^https?:\/\//i.test(item.src)) {
        const resLabel = item.height ? ` (${item.width}x${item.height})` : "";
        const isAudio = item.tag === "audio";
        pushUnique({
          url: item.src,
          kind: isAudio ? "direct_audio" : "direct_video",
          priority: isAudio ? 40 : 88,
          headers: item.frameUrl ? { Referer: item.frameUrl } : undefined,
          label: `[Detectado] Elemento <${item.tag}>${resLabel}`,
        });
      }
    }
  }

  // Always rank real streams (.m3u8/.mpd/.mp4) above passive iframe embeds
  detectedOptions.sort((a, b) => (b.priority || 0) - (a.priority || 0));

  const pageOption =
    pageUrl && /^https?:\/\//i.test(pageUrl)
      ? {
          url: pageUrl,
          kind: "page",
          priority: 0,
          headers: undefined,
          label: "Página principal (com sessão/cookies do navegador)",
        }
      : null;

  const isPublic = isKnownPublicHost(pageUrl);
  const hasRealStream = detectedOptions.some((o) =>
    ["stream", "direct_video"].includes(o.kind)
  );
  const hasPlayableDetected = detectedOptions.some((o) =>
    ["stream", "embed", "direct_video"].includes(o.kind)
  );

  // On private/course sites (not YouTube/IG/etc.), prioritize detected stream/embed over page URL
  const orderedOptions = [];
  if (!isPublic && hasPlayableDetected) {
    orderedOptions.push(...detectedOptions);
    if (pageOption && !byUrl.has(pageOption.url)) orderedOptions.push(pageOption);
  } else {
    if (pageOption) orderedOptions.push(pageOption);
    orderedOptions.push(...detectedOptions);
  }

  state.sourceMetaByUrl.clear();
  select.innerHTML = "";
  for (const optData of orderedOptions) {
    state.sourceMetaByUrl.set(optData.url, optData);
    const opt = document.createElement("option");
    opt.value = optData.url;
    opt.dataset.kind = optData.kind;
    opt.textContent = optData.label;
    select.appendChild(opt);
  }

  updateDiagnosticsBox();

  if (orderedOptions.length === 0) {
    strip.classList.add("hidden");
    hint.classList.add("hidden");
    state.selectedSourceUrl = pageUrl;
    state.selectedSourceKind = "page";
    return;
  }

  const shouldShowStrip = orderedOptions.length > 1 || (!isPublic && /^https?:\/\//i.test(pageUrl));
  strip.classList.toggle("hidden", !shouldShowStrip);
  hint.classList.toggle("hidden", isPublic || hasRealStream || !/^https?:\/\//i.test(pageUrl));

  const chosen =
    state.userSelectedSource && state.sourceMetaByUrl.has(state.selectedSourceUrl)
      ? state.sourceMetaByUrl.get(state.selectedSourceUrl)
      : orderedOptions[0];
  state.selectedSourceUrl = chosen.url;
  state.selectedSourceKind = chosen.kind;
  select.value = chosen.url;
}

async function fetchTabMediaAndFrames() {
  if (!state.activeTabId) return;

  try {
    const bgResp = await chrome.runtime.sendMessage({
      type: "GET_TAB_MEDIA",
      tabId: state.activeTabId,
    });
    if (bgResp && Array.isArray(bgResp.items)) {
      state.sniffedMedia = bgResp.items;
    }
  } catch {
    state.sniffedMedia = [];
  }

  try {
    const subResp = await chrome.runtime.sendMessage({
      type: "GET_TAB_SUBTITLES",
      tabId: state.activeTabId,
    });
    state.tabSubtitles = subResp && Array.isArray(subResp.items) ? subResp.items : [];
  } catch {
    state.tabSubtitles = [];
  }
  const subBadge = $("tr-sub-badge");
  if (subBadge) {
    subBadge.textContent = state.tabSubtitles.length ? `(${state.tabSubtitles.length} detectada)` : "";
  }

  if (/^https?:\/\//i.test(state.activeTabUrl)) {
    let scan = null;
    try {
      scan = await chrome.runtime.sendMessage({
        type: "SCAN_ALL_FRAMES",
        tabId: state.activeTabId,
      });
    } catch {
      scan = null;
    }
    if (!scan || !scan.ok) {
      try {
        scan = await chrome.tabs.sendMessage(state.activeTabId, { type: "SCAN_PAGE" });
      } catch {
        scan = null;
      }
    }
    if (scan && scan.ok) {
      state.pageScan = scan;
      const firstVid = (scan.media || []).find((m) => m.tag === "video") || scan.media?.[0];
      if (firstVid && Number.isFinite(firstVid.currentTime) && firstVid.currentTime > 0) {
        const formattedTs = formatDuration(firstVid.currentTime) || "00:00";
        state.autoFrameTimestamp = formattedTs;
        if (!state.userEditedFrameTimestamp) {
          $("img-timestamp").value = formattedTs;
        }
      }
      updatePreviewCard({
        title: scan.title || state.activeTabTitle,
        thumbnail: (firstVid && firstVid.poster) || scan.ogImage || "",
        duration: firstVid ? firstVid.duration : null,
        site: new URL(state.activeTabUrl).hostname.replace(/^www\./, ""),
        maxRes: firstVid && firstVid.height ? firstVid.height : null,
      });
    }
  }

  refreshSourcesStrip();
}

async function scanActiveTab() {
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (!tab) return;
    state.activeTabId = tab.id;
    state.activeTabUrl = tab.url || "";
    state.activeTabTitle = tab.title || "";

    if (/^https?:\/\//i.test(state.activeTabUrl)) {
      $("input-url").value = state.activeTabUrl;
      updatePreviewCard({
        title: state.activeTabTitle || state.activeTabUrl,
        site: new URL(state.activeTabUrl).hostname.replace(/^www\./, ""),
      });
    } else {
      updatePreviewCard({
        title: "Cole um link acima para baixar",
        site: "Aba interna",
      });
    }

    await fetchTabMediaAndFrames();
  } catch (err) {
    setFeedback(`Não foi possível ler a aba atual: ${err.message}`, "error");
  }
}

function getEffectiveTarget() {
  const strip = $("sources-strip");
  const url =
    !strip.classList.contains("hidden") && $("select-source").value
      ? $("select-source").value
      : $("input-url").value.trim();
  const meta = state.sourceMetaByUrl.get(url);
  return {
    url,
    kind: (meta && meta.kind) || "page",
    headers: meta && meta.headers ? meta.headers : undefined,
  };
}

async function getScopedCookiesForRequest(targetUrl, extraReferer) {
  try {
    const urls = [targetUrl, state.activeTabUrl, extraReferer].filter(
      (u) => typeof u === "string" && /^https?:\/\//i.test(u)
    );
    const resp = await chrome.runtime.sendMessage({
      type: "GET_COOKIES_FOR_URLS",
      urls,
    });
    return resp && Array.isArray(resp.cookies) ? resp.cookies : undefined;
  } catch {
    return undefined;
  }
}

async function fetchAnalyzeInfo(url, targetHeaders) {
  const cookies = await getScopedCookiesForRequest(url, targetHeaders?.Referer);
  const res = await apiFetch("/api/analyze", {
    method: "POST",
    body: JSON.stringify({
      url,
      referer: state.activeTabUrl || undefined,
      user_agent: navigator.userAgent,
      headers: targetHeaders,
      cookies,
    }),
  });
  return res.info;
}

async function analyzeCurrentUrl(silent = false, allowStreamFallback = true, triedUrls = null) {
  const target = getEffectiveTarget();
  const url = target.url || $("input-url").value.trim();
  if (!/^https?:\/\//i.test(url)) {
    if (!silent) setFeedback("Informe um link válido começando com http:// ou https://.", "error");
    return;
  }
  if (!(await ensureServerBeforeAction())) {
    if (!silent) {
      setFeedback(
        "Servidor local offline. Execute server\\install-native-host.bat (1 vez) ou server\\start-server.bat.",
        "error"
      );
    }
    return;
  }

  const tried = triedUrls instanceof Set ? triedUrls : new Set();
  tried.add(url);

  const btn = $("btn-analyze");
  btn.disabled = true;
  btn.textContent = "Analisando...";
  if (!silent) setFeedback("");

  try {
    let info = await fetchAnalyzeInfo(url, target.headers);

    // If the auto-selected stream looks like a short preview/autoplay loop (e.g. 6s teaser on Panda Video),
    // automatically probe up to 2 other stream candidates and switch to the full-length video.
    if (allowStreamFallback && !state.userSelectedSource && target.kind === "stream") {
      const dur = Number(info.duration) || 0;
      const pageDurations = ((state.pageScan && state.pageScan.media) || [])
        .filter((m) => m.tag === "video" && Number.isFinite(m.duration) && m.duration > 0)
        .map((m) => m.duration);
      const pageVideoDuration = pageDurations.length ? Math.max(...pageDurations) : 0;
      const noResolutions = !Array.isArray(info.resolutions) || info.resolutions.length === 0;
      const looksLikeShortPreview =
        dur > 0 &&
        dur <= 15 &&
        ((pageVideoDuration >= 30 && dur < pageVideoDuration * 0.35) || noResolutions);

      if (looksLikeShortPreview) {
        const altCandidates = Array.from(state.sourceMetaByUrl.values())
          .filter((m) => !tried.has(m.url) && ["stream", "direct_video"].includes(m.kind))
          .slice(0, 2);
        for (const alt of altCandidates) {
          tried.add(alt.url);
          try {
            const altInfo = await fetchAnalyzeInfo(alt.url, alt.headers);
            const altDur = Number(altInfo.duration) || 0;
            if (altDur >= 20 && altDur > dur * 2) {
              info = altInfo;
              $("select-source").value = alt.url;
              state.selectedSourceUrl = alt.url;
              state.selectedSourceKind = alt.kind;
              break;
            }
          } catch {
            // Try next candidate
          }
        }
      }
    }

    state.analyzedInfo = info;
    populateQualityDropdowns(info.resolutions);
    const preferredTitle = state.pageScan?.title || state.activeTabTitle || info.title;
    const isGeneric = /^(master|playlist|index|manifest|video|stream|chunklist)$/i.test(
      (info.title || "").trim()
    );
    const videoPoster =
      state.pageScan?.media?.find((m) => m.tag === "video" && m.poster)?.poster || "";
    updatePreviewCard({
      title: isGeneric && preferredTitle ? preferredTitle : info.title,
      thumbnail: info.thumbnail || videoPoster || state.pageScan?.ogImage || "",
      duration: info.duration,
      site: info.site,
      maxRes: info.resolutions && info.resolutions.length ? info.resolutions[0] : null,
    });
    if (!silent) {
      setFeedback("Mídia analisada e pronta para download.", "success");
    }
  } catch (err) {
    if (allowStreamFallback && (target.kind === "page" || target.kind === "embed")) {
      const alt = Array.from(state.sourceMetaByUrl.values()).find(
        (m) => !tried.has(m.url) && ["stream", "direct_video"].includes(m.kind)
      );
      if (alt) {
        $("select-source").value = alt.url;
        state.selectedSourceUrl = alt.url;
        state.selectedSourceKind = alt.kind;
        btn.disabled = false;
        btn.textContent = "Analisar";
        await analyzeCurrentUrl(silent, false, tried);
        return;
      }
    }
    if (!silent) {
      setFeedback(err.message, "error");
    }
  } finally {
    btn.disabled = false;
    btn.textContent = "Analisar";
  }
}

async function triggerDirectDownload(url, filename) {
  const resp = await chrome.runtime.sendMessage({
    type: "DOWNLOAD_DIRECT",
    url,
    filename,
    saveAs: state.saveAsDirect,
  });
  if (!resp || !resp.ok) {
    throw new Error((resp && resp.error) || "Falha ao iniciar download direto.");
  }
}

async function startServerDownload(payload) {
  const target = getEffectiveTarget();
  const effectiveUrl = payload.url || target.url;
  const effectiveHeaders = payload.headers || target.headers;
  const cookieUrls = [effectiveUrl, state.activeTabUrl, effectiveHeaders?.Referer].filter(
    (u) => typeof u === "string" && /^https?:\/\//i.test(u)
  );

  const resp = await chrome.runtime.sendMessage({
    type: "START_SERVER_DOWNLOAD",
    cookieUrls,
    payload: {
      ...payload,
      referer: state.activeTabUrl || undefined,
      user_agent: navigator.userAgent,
      headers: effectiveHeaders,
      custom_filename: getCustomFilename() || undefined,
      title:
        (state.pageScan && state.pageScan.title) ||
        state.activeTabTitle ||
        (state.analyzedInfo && state.analyzedInfo.title) ||
        undefined,
    },
  });
  if (!resp || !resp.ok) {
    throw new Error((resp && resp.error) || "Falha ao adicionar download à fila.");
  }
  setFeedback("Download adicionado à fila.", "success");
  await refreshJobs();
  ensurePolling();
  return resp.data;
}

async function handleVideoAudioDownload() {
  const target = getEffectiveTarget();
  if (!/^https?:\/\//i.test(target.url)) {
    setFeedback("Informe uma URL válida para baixar.", "error");
    return;
  }
  setFeedback("");

  if (await ensureServerBeforeAction()) {
    try {
      await startServerDownload({
        url: target.url,
        headers: target.headers,
        mode: "video_audio",
        quality: $("va-quality").value,
        format: $("va-format").value,
      });
    } catch (err) {
      setFeedback(err.message, "error");
    }
    return;
  }

  const directVideo =
    target.kind === "direct_video"
      ? target.url
      : state.sniffedMedia.find((m) => m.kind === "video")?.url ||
        state.pageScan?.media?.find((m) => m.tag === "video" && !m.isBlob)?.src;

  if (!directVideo) {
    setFeedback(
      "Este site precisa do servidor local (server\\start-server.bat) para baixar vídeo + áudio.",
      "error"
    );
    return;
  }

  try {
    const ext = /\.(webm)(\?|$)/i.test(directVideo) ? "webm" : "mp4";
    const custom = getCustomFilename();
    const base = custom ? stripMatchingExt(custom, ext) : $("preview-title").textContent;
    const name = `${sanitizeFileBase(base)}.${ext}`;
    await triggerDirectDownload(directVideo, name);
    setFeedback("Download direto iniciado pelo navegador.", "success");
  } catch (err) {
    setFeedback(err.message, "error");
  }
}

async function handleAudioDownload() {
  const target = getEffectiveTarget();
  if (!/^https?:\/\//i.test(target.url)) {
    setFeedback("Informe uma URL válida para baixar o áudio.", "error");
    return;
  }
  setFeedback("");

  if (!(await ensureServerBeforeAction())) {
    const directAudio =
      target.kind === "direct_audio"
        ? target.url
        : state.sniffedMedia.find((m) => m.kind === "audio")?.url ||
          state.pageScan?.media?.find((m) => m.tag === "audio" && !m.isBlob)?.src;
    if (directAudio) {
      try {
        const extMatch = directAudio.match(/\.(m4a|mp3|wav|ogg|opus|aac|flac)(?:[?#]|$)/i);
        const ext = extMatch ? extMatch[1].toLowerCase() : "mp3";
        const custom = getCustomFilename();
        const base = custom ? stripMatchingExt(custom, ext) : $("preview-title").textContent;
        const name = `${sanitizeFileBase(base)}.${ext}`;
        await triggerDirectDownload(directAudio, name);
        setFeedback("Áudio direto iniciado pelo navegador.", "success");
      } catch (err) {
        setFeedback(err.message, "error");
      }
      return;
    }
    setFeedback(
      "Para extrair e converter só áudio, inicie o servidor local (server\\start-server.bat).",
      "error"
    );
    return;
  }

  try {
    await startServerDownload({
      url: target.url,
      headers: target.headers,
      mode: "audio",
      format: $("audio-format").value,
      bitrate: $("audio-bitrate").value,
    });
  } catch (err) {
    setFeedback(err.message, "error");
  }
}

async function handleVideoOnlyDownload() {
  const target = getEffectiveTarget();
  if (!/^https?:\/\//i.test(target.url)) {
    setFeedback("Informe uma URL válida para baixar.", "error");
    return;
  }
  setFeedback("");

  if (!(await ensureServerBeforeAction())) {
    setFeedback(
      "Para remover a trilha de áudio do vídeo, execute server\\install-native-host.bat (1 vez) ou server\\start-server.bat.",
      "error"
    );
    return;
  }

  try {
    await startServerDownload({
      url: target.url,
      headers: target.headers,
      mode: "video_only",
      quality: $("vo-quality").value,
      format: $("vo-format").value,
    });
  } catch (err) {
    setFeedback(err.message, "error");
  }
}

async function handleCaptureFrame() {
  setFeedback("");
  const imgFmt = $("img-format").value;
  const frameFmt = ["png", "jpg", "webp"].includes(imgFmt) ? imgFmt : "png";
  const inputUrl = $("input-url").value.trim();
  const isSameAsActiveTab =
    state.activeTabId && inputUrl && state.activeTabUrl && inputUrl === state.activeTabUrl;
  const requestedTimestamp = parseTimestampToSeconds($("img-timestamp").value);

  if (isSameAsActiveTab && !state.userEditedFrameTimestamp) {
    try {
      let cap = await chrome.runtime.sendMessage({
        type: "CAPTURE_FRAME_ALL_FRAMES",
        tabId: state.activeTabId,
        format: imgFmt,
      });
      if (!cap || cap.noVideo) {
        cap = await chrome.tabs
          .sendMessage(state.activeTabId, { type: "CAPTURE_FRAME", format: imgFmt })
          .catch(() => null);
      }
      if (cap && cap.ok && cap.dataUrl) {
        const tsLabel = `${Math.floor(cap.currentTime || 0)}s`;
        const custom = getCustomFilename();
        const filename = custom
          ? `${sanitizeFileBase(stripMatchingExt(custom, cap.format))}.${cap.format}`
          : `${sanitizeFileBase(cap.title)}_frame_${tsLabel}.${cap.format}`;
        await triggerDirectDownload(cap.dataUrl, filename);
        setFeedback(`Frame capturado (${cap.width}x${cap.height}) e salvo!`, "success");
        return;
      }
      if (cap && cap.tainted) {
        if (!(await ensureServerBeforeAction())) {
          setFeedback(
            "O player bloqueia leitura direta (CORS). Execute server\\install-native-host.bat ou start-server.bat.",
            "error"
          );
          return;
        }
        const target = getEffectiveTarget();
        await startServerDownload({
          url: target.url,
          headers: target.headers,
          mode: "frame",
          format: frameFmt,
          timestamp: cap.currentTime || requestedTimestamp,
        });
        return;
      }
    } catch {
      // Fall through to server frame capture
    }
  }

  if (!(await ensureServerBeforeAction())) {
    setFeedback(
      state.userEditedFrameTimestamp
        ? "Para capturar um tempo específico (mm:ss), inicie o servidor local (server\\install-native-host.bat ou start-server.bat)."
        : "Nenhum vídeo acessível na aba. Execute server\\install-native-host.bat ou start-server.bat.",
      "error"
    );
    return;
  }

  try {
    const target = getEffectiveTarget();
    await startServerDownload({
      url: target.url,
      headers: target.headers,
      mode: "frame",
      format: frameFmt,
      timestamp: requestedTimestamp,
    });
  } catch (err) {
    setFeedback(err.message, "error");
  }
}

async function handleThumbnailDownload() {
  setFeedback("");
  const imgFmt = $("img-format").value;
  const target = getEffectiveTarget();
  const knownThumb =
    (state.analyzedInfo && state.analyzedInfo.thumbnail) ||
    state.pageScan?.media?.find((m) => m.poster)?.poster ||
    state.pageScan?.ogImage ||
    "";

  if ((await ensureServerBeforeAction()) && /^https?:\/\//i.test(target.url)) {
    try {
      await startServerDownload({
        url: target.url,
        headers: target.headers,
        mode: "thumbnail",
        format: imgFmt,
        thumbnail_url: knownThumb || undefined,
      });
      return;
    } catch (err) {
      setFeedback(err.message, "error");
      return;
    }
  }

  if (knownThumb) {
    try {
      const extMatch = knownThumb.match(/\.(png|webp|jpe?g)(?:[?#]|$)/i);
      const ext = extMatch ? extMatch[1].toLowerCase().replace("jpeg", "jpg") : "jpg";
      const custom = getCustomFilename();
      const name = custom
        ? `${sanitizeFileBase(stripMatchingExt(custom, ext))}.${ext}`
        : `${sanitizeFileBase($("preview-title").textContent)}_thumb.${ext}`;
      await triggerDirectDownload(knownThumb, name);
      setFeedback("Thumbnail baixada pelo navegador.", "success");
    } catch (err) {
      setFeedback(err.message, "error");
    }
    return;
  }

  setFeedback(
    "Nenhuma thumbnail encontrada diretamente. Inicie server\\start-server.bat para extrair.",
    "error"
  );
}

async function handleTranscribe() {
  const target = getEffectiveTarget();
  if (!/^https?:\/\//i.test(target.url)) {
    setFeedback("Informe uma URL válida para transcrever.", "error");
    return;
  }
  setFeedback("");

  if (!(await ensureServerBeforeAction())) {
    setFeedback(
      "Para transcrever com o Gemini, execute server\\install-native-host.bat (1 vez) ou server\\start-server.bat.",
      "error"
    );
    return;
  }

  const useSubtitles = $("chk-tr-subtitles").checked;
  const firstSub = state.tabSubtitles[0];
  const needsGemini = !useSubtitles || !firstSub || $("tr-style").value === "summary";
  if (!state.geminiConfigured && needsGemini) {
    $("tr-key-alert").classList.remove("hidden");
    $("settings-panel").classList.remove("hidden");
    $("input-gemini-key").focus();
    setFeedback("Configure sua chave da API do Gemini nas configurações acima.", "error");
    return;
  }

  try {
    const chosenModel = $("tr-model").value;
    if (chosenModel) {
      persistSelectedGeminiModel(chosenModel, false);
    }
    saveTranscribePrefs();
    await startServerDownload({
      url: target.url,
      headers: target.headers,
      mode: "transcribe",
      format: $("tr-format").value,
      style: $("tr-style").value,
      model: chosenModel,
      language: $("tr-language").value,
      prefer_subtitles: useSubtitles,
      subtitle_url: firstSub ? firstSub.url : undefined,
      subtitle_headers: firstSub ? firstSub.headers : undefined,
    });
  } catch (err) {
    setFeedback(err.message, "error");
  }
}

function renderJobs(jobs) {
  const section = $("jobs-section");
  const list = $("jobs-list");
  if (!jobs || !jobs.length) {
    section.classList.add("hidden");
    list.innerHTML = "";
    return;
  }
  section.classList.remove("hidden");
  list.innerHTML = "";

  for (const job of jobs) {
    const li = document.createElement("li");
    li.className = "job-item";

    const top = document.createElement("div");
    top.className = "job-top";

    const name = document.createElement("span");
    name.className = "job-name";
    name.textContent = job.filename || job.title || "Download";
    name.title = job.filepath || job.title || "";

    const modeBadge = document.createElement("span");
    modeBadge.className = "job-mode";
    modeBadge.textContent = MODE_LABELS[job.mode] || job.mode;

    top.appendChild(name);
    top.appendChild(modeBadge);

    const track = document.createElement("div");
    track.className = "job-progress-track";
    const fill = document.createElement("div");
    fill.className = "job-progress-fill";
    if (job.status === "done") fill.classList.add("done");
    if (job.status === "error" || job.status === "cancelled") fill.classList.add("error");
    const pct = job.status === "done" ? 100 : job.percent || 0;
    fill.style.width = `${pct}%`;
    track.appendChild(fill);

    const bottom = document.createElement("div");
    bottom.className = "job-bottom";

    const statusSpan = document.createElement("span");
    statusSpan.className = "mono";
    if (job.status === "done") {
      statusSpan.textContent = "Concluído";
    } else if (job.status === "error") {
      const baseErr = job.error || "Erro";
      const extra =
        job.can_retry && job.chunks_total > 1 && job.chunks_done > 0
          ? ` (${job.chunks_done}/${job.chunks_total} partes salvas)`
          : "";
      statusSpan.textContent = `${baseErr}${extra}`;
      statusSpan.title = baseErr;
      statusSpan.style.color = "#ffb8b8";
    } else if (job.status === "cancelled") {
      statusSpan.textContent = "Cancelado";
    } else if (job.status === "processing") {
      statusSpan.textContent = job.stage || "Processando mídia...";
    } else if (job.status === "queued") {
      statusSpan.textContent = "Na fila...";
    } else {
      const parts = [`${pct.toFixed(0)}%`];
      if (job.speed) parts.push(job.speed);
      if (job.eta) parts.push(`ETA ${job.eta}`);
      statusSpan.textContent = parts.join(" · ");
    }

    const actions = document.createElement("div");
    actions.className = "job-actions";

    if (job.status === "done") {
      const openBtn = document.createElement("button");
      openBtn.type = "button";
      openBtn.className = "btn-text";
      openBtn.textContent = "Abrir pasta";
      openBtn.addEventListener("click", async () => {
        try {
          await apiFetch(`/api/open-folder/${job.id}`, { method: "POST" });
        } catch (err) {
          setFeedback(err.message, "error");
        }
      });
      actions.appendChild(openBtn);
    }

    if (job.status === "queued" || job.status === "downloading" || job.status === "processing") {
      const cancelBtn = document.createElement("button");
      cancelBtn.type = "button";
      cancelBtn.className = "btn-text";
      cancelBtn.textContent = "Cancelar";
      cancelBtn.addEventListener("click", async () => {
        await apiFetch(`/api/jobs/${job.id}`, { method: "DELETE" }).catch(() => {});
        refreshJobs();
      });
      actions.appendChild(cancelBtn);
    } else {
      if (job.status === "error" && job.can_retry) {
        const retryBtn = document.createElement("button");
        retryBtn.type = "button";
        retryBtn.className = "btn-text";
        retryBtn.textContent = "Tentar novamente";
        retryBtn.title = "Retoma a transcrição sem baixar o vídeo novamente";
        retryBtn.addEventListener("click", async () => {
          try {
            const payload = {};
            const selModel = $("tr-model").value;
            if (selModel) payload.model = selModel;
            if (state.userChangedTranscribeStyle) payload.style = $("tr-style").value;
            if (state.userChangedTranscribeFormat) payload.format = $("tr-format").value;
            if (state.userChangedTranscribeLanguage) payload.language = $("tr-language").value;
            await apiFetch(`/api/jobs/${job.id}/retry`, {
              method: "POST",
              body: JSON.stringify(payload),
            });
            setFeedback("Retomando transcrição sem baixar o vídeo novamente...", "info");
            await refreshJobs();
            ensurePolling();
          } catch (err) {
            setFeedback(err.message, "error");
          }
        });
        actions.appendChild(retryBtn);
      }
      const removeBtn = document.createElement("button");
      removeBtn.type = "button";
      removeBtn.className = "btn-text";
      removeBtn.textContent = "Limpar";
      removeBtn.addEventListener("click", async () => {
        await apiFetch(`/api/jobs/${job.id}`, { method: "DELETE" }).catch(() => {});
        refreshJobs();
      });
      actions.appendChild(removeBtn);
    }

    bottom.appendChild(statusSpan);
    bottom.appendChild(actions);

    li.appendChild(top);
    li.appendChild(track);
    li.appendChild(bottom);
    list.appendChild(li);
  }
}

async function refreshJobs() {
  if (!state.serverOnline) return;
  try {
    const res = await apiFetch("/api/jobs", { timeoutMs: 3000 });
    const jobs = res.jobs || [];
    renderJobs(jobs);
    const hasActive = jobs.some((j) =>
      ["queued", "downloading", "processing"].includes(j.status)
    );
    if (!hasActive && state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
  } catch {
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
  }
}

function ensurePolling() {
  if (state.pollTimer) return;
  state.pollTimer = setInterval(refreshJobs, 800);
}

function stopRecTimer() {
  if (state.recTimerId) {
    clearInterval(state.recTimerId);
    state.recTimerId = null;
  }
}

function updateRecTimerText() {
  const rs = state.recordingState;
  if (!rs || !rs.active) {
    $("rec-timer").textContent = "00:00";
    return;
  }
  const now = Date.now();
  const pausedExtra = rs.status === "paused" && rs.pausedAt ? now - rs.pausedAt : 0;
  const elapsedSec = Math.max(0, Math.floor((now - rs.startedAt - (rs.totalPausedMs || 0) - pausedExtra) / 1000));
  $("rec-timer").textContent = formatDuration(elapsedSec) || "00:00";
}

function renderRecordingUI(recState) {
  state.recordingState = recState || { active: false, status: "idle" };
  const idleBox = $("rec-idle-controls");
  const activeBox = $("rec-active-controls");
  if (!idleBox || !activeBox) return;

  if (state.recordingState.active) {
    idleBox.classList.add("hidden");
    idleBox.classList.remove("active");
    activeBox.classList.remove("hidden");
    activeBox.classList.add("active");

    const isPaused = state.recordingState.status === "paused";
    $("rec-status-card").classList.toggle("paused", isPaused);
    $("rec-status-label").textContent = isPaused ? "Pausado" : "Gravando...";
    $("btn-rec-pause").textContent = isPaused ? "Retomar" : "Pausar";

    const parts = [];
    parts.push(state.recordingState.sourceMode === "current_tab" ? "Aba atual" : "Tela / Janela / Aba");
    parts.push((state.recordingState.format || "mp4").toUpperCase());
    if (state.recordingState.hasSystemAudio) parts.push("Áudio");
    if (state.recordingState.hasMic) parts.push("Mic");
    $("rec-meta").textContent = parts.join(" · ");

    updateRecTimerText();
    if (!state.recTimerId) {
      state.recTimerId = setInterval(updateRecTimerText, 500);
    }
  } else {
    stopRecTimer();
    idleBox.classList.remove("hidden");
    idleBox.classList.add("active");
    activeBox.classList.add("hidden");
    activeBox.classList.remove("active");
  }
}

function activateModeTab(mode) {
  const tabs = document.querySelectorAll(".mode-tab");
  const panels = document.querySelectorAll(".mode-panel[id^='panel-']");
  tabs.forEach((t) => {
    const active = t.dataset.mode === mode;
    t.classList.toggle("active", active);
    t.setAttribute("aria-selected", String(active));
  });
  panels.forEach((p) => {
    p.classList.toggle("active", p.id === `panel-${mode}`);
  });
}

async function saveRecPrefs() {
  const recPrefs = {
    sourceMode: $("rec-source").value,
    format: $("rec-format").value,
    resolution: $("rec-resolution").value,
    fps: Number($("rec-fps").value) === 60 ? 60 : 30,
    includeSystemAudio: $("rec-system-audio").checked,
    includeMic: $("rec-mic").checked,
  };
  await chrome.storage.local.set({ recPrefs }).catch(() => {});
  return recPrefs;
}

async function checkMicPermissionInteractive() {
  if (!navigator.permissions || !navigator.permissions.query) return "granted";
  try {
    const status = await navigator.permissions.query({ name: "microphone" });
    if (status.state === "prompt") {
      chrome.tabs.create({ url: chrome.runtime.getURL("recorder/mic-permission.html") });
      setFeedback("Autorize o microfone na nova aba aberta e depois clique em Iniciar gravação.", "info");
      return "prompt";
    }
    if (status.state === "denied") {
      setFeedback(
        "Acesso ao microfone bloqueado no Chrome. Libere em chrome://settings/content/microphone.",
        "error"
      );
      return "denied";
    }
    return "granted";
  } catch {
    return "granted";
  }
}

async function setupRecorderControls() {
  try {
    const stored = await chrome.storage.local.get(["recPrefs"]);
    const prefs = stored.recPrefs;
    if (prefs && typeof prefs === "object") {
      if (prefs.sourceMode) $("rec-source").value = prefs.sourceMode;
      if (prefs.format) $("rec-format").value = prefs.format;
      if (prefs.resolution) $("rec-resolution").value = prefs.resolution;
      if (prefs.fps) $("rec-fps").value = String(prefs.fps);
      if (typeof prefs.includeSystemAudio === "boolean") {
        $("rec-system-audio").checked = prefs.includeSystemAudio;
      }
      if (typeof prefs.includeMic === "boolean") {
        $("rec-mic").checked = prefs.includeMic;
      }
    }
  } catch {
    // ignore
  }

  for (const id of ["rec-source", "rec-format", "rec-resolution", "rec-fps", "rec-system-audio"]) {
    $(id).addEventListener("change", () => saveRecPrefs());
  }

  $("rec-mic").addEventListener("change", async (e) => {
    saveRecPrefs();
    if (e.target.checked) {
      await checkMicPermissionInteractive();
    }
  });

  $("btn-rec-start").addEventListener("click", async () => {
    const prefs = await saveRecPrefs();
    setFeedback("");
    if (prefs.includeMic) {
      const perm = await checkMicPermissionInteractive();
      if (perm !== "granted") return;
    }

    const btn = $("btn-rec-start");
    btn.disabled = true;
    btn.textContent = "Iniciando...";
    try {
      const res = await chrome.runtime.sendMessage({
        type: "START_RECORDING",
        options: {
          ...prefs,
          title:
            getCustomFilename() ||
            (state.activeTabTitle ? `Gravacao - ${state.activeTabTitle}` : ""),
        },
      });
      if (res && res.cancelled) {
        setFeedback("Gravação cancelada.", "info");
        return;
      }
      if (!res || !res.ok) {
        setFeedback((res && res.error) || "Não foi possível iniciar a gravação.", "error");
        return;
      }
      renderRecordingUI(res.state);
      if (res.warning) {
        setFeedback(res.warning, "info");
      } else {
        setFeedback("Gravação iniciada! Pode fechar este popup — o ícone mostrará REC.", "success");
      }
    } catch (err) {
      setFeedback(err.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "Iniciar gravação";
    }
  });

  $("btn-rec-pause").addEventListener("click", async () => {
    const isPaused = state.recordingState && state.recordingState.status === "paused";
    const res = await chrome.runtime.sendMessage({
      type: isPaused ? "RESUME_RECORDING" : "PAUSE_RECORDING",
    });
    if (res && res.ok && res.state) {
      renderRecordingUI(res.state);
    } else if (res && res.error) {
      setFeedback(res.error, "error");
    }
  });

  $("btn-rec-stop").addEventListener("click", async () => {
    const btn = $("btn-rec-stop");
    btn.disabled = true;
    btn.textContent = "Salvando...";
    try {
      const res = await chrome.runtime.sendMessage({ type: "STOP_RECORDING" });
      if (!res || !res.ok) {
        setFeedback((res && res.error) || "Falha ao finalizar gravação.", "error");
        return;
      }
      renderRecordingUI({ active: false, status: "idle" });
      setFeedback("Gravação finalizada! Acompanhe na fila de Downloads abaixo.", "success");
      await refreshJobs();
      ensurePolling();
    } catch (err) {
      setFeedback(err.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "Parar e salvar";
    }
  });

  $("btn-rec-cancel").addEventListener("click", async () => {
    await chrome.runtime.sendMessage({ type: "CANCEL_RECORDING" }).catch(() => {});
    renderRecordingUI({ active: false, status: "idle" });
    setFeedback("Gravação descartada.", "info");
  });

  try {
    const live = await chrome.runtime.sendMessage({ type: "GET_RECORDING_STATE" });
    if (live && live.ok && live.state && live.state.active) {
      renderRecordingUI(live.state);
      activateModeTab("record");
    }
  } catch {
    // ignore
  }
}

function updateAudioBitrateState() {
  const isWav = $("audio-format").value === "wav";
  $("audio-bitrate").disabled = isWav;
  $("audio-bitrate-group").style.opacity = isWav ? "0.5" : "1";
}

function saveModePrefs() {
  const modePrefs = {
    vaQuality: $("va-quality").value,
    vaFormat: $("va-format").value,
    audioFormat: $("audio-format").value,
    audioBitrate: $("audio-bitrate").value,
    voQuality: $("vo-quality").value,
    voFormat: $("vo-format").value,
    imgFormat: $("img-format").value,
  };
  chrome.storage.local.set({ modePrefs }).catch(() => {});
  return modePrefs;
}

function setupModeTabs() {
  const tabs = document.querySelectorAll(".mode-tab");

  tabs.forEach((tab) => {
    tab.addEventListener("click", () => {
      activateModeTab(tab.dataset.mode);
      setFeedback("");
    });
  });

  $("audio-format").addEventListener("change", () => {
    updateAudioBitrateState();
    saveModePrefs();
  });

  for (const id of ["va-quality", "va-format", "audio-bitrate", "vo-quality", "vo-format", "img-format"]) {
    $(id).addEventListener("change", () => saveModePrefs());
  }

  $("img-timestamp").addEventListener("input", (e) => {
    const val = e.target.value.trim();
    state.userEditedFrameTimestamp = Boolean(val) && val !== state.autoFrameTimestamp;
  });

  $("tr-format").addEventListener("change", () => {
    state.userChangedTranscribeFormat = true;
    updateTranscribeButtonLabel();
    saveTranscribePrefs();
  });
}

function updateTranscribeButtonLabel() {
  const ext = $("tr-format").value === "md" ? ".MD" : ".TXT";
  $("btn-dl-transcribe").textContent = `Transcrever para ${ext}`;
}

function saveTranscribePrefs() {
  const trPrefs = {
    style: $("tr-style").value,
    format: $("tr-format").value,
    language: $("tr-language").value,
    preferSubtitles: $("chk-tr-subtitles").checked,
  };
  chrome.storage.local.set({ trPrefs }).catch(() => {});
  return trPrefs;
}

async function loadSettings() {
  try {
    const stored = await chrome.storage.local.get(["saveAsDirect", "lastGeminiModel", "trPrefs", "modePrefs"]);
    state.saveAsDirect = Boolean(stored.saveAsDirect);
    $("chk-save-as").checked = state.saveAsDirect;
    if (typeof stored.lastGeminiModel === "string" && stored.lastGeminiModel.trim()) {
      const savedModel = stored.lastGeminiModel.trim();
      state.geminiModel = savedModel;
      state.loadedLocalGeminiModel = true;
      ensureSelectHasOption($("select-default-gemini-model"), savedModel);
      ensureSelectHasOption($("tr-model"), savedModel);
    }
    const modePrefs = stored.modePrefs;
    if (modePrefs && typeof modePrefs === "object") {
      const applyIfOption = (id, val) => {
        const sel = $(id);
        if (sel && typeof val === "string" && Array.from(sel.options).some((o) => o.value === val)) {
          sel.value = val;
        }
      };
      applyIfOption("va-quality", modePrefs.vaQuality);
      applyIfOption("va-format", modePrefs.vaFormat);
      applyIfOption("audio-format", modePrefs.audioFormat);
      applyIfOption("audio-bitrate", modePrefs.audioBitrate);
      applyIfOption("vo-quality", modePrefs.voQuality);
      applyIfOption("vo-format", modePrefs.voFormat);
      applyIfOption("img-format", modePrefs.imgFormat);
      updateAudioBitrateState();
    }
    const trPrefs = stored.trPrefs;
    if (trPrefs && typeof trPrefs === "object") {
      if (["clean", "timestamps", "summary"].includes(trPrefs.style)) {
        $("tr-style").value = trPrefs.style;
      }
      if (["txt", "md"].includes(trPrefs.format)) {
        $("tr-format").value = trPrefs.format;
      }
      if (["pt-BR", "auto", "en"].includes(trPrefs.language)) {
        $("tr-language").value = trPrefs.language;
      }
      if (typeof trPrefs.preferSubtitles === "boolean") {
        $("chk-tr-subtitles").checked = trPrefs.preferSubtitles;
      }
      updateTranscribeButtonLabel();
    }
  } catch {
    // Ignore storage errors
  }

  $("tr-style").addEventListener("change", () => {
    state.userChangedTranscribeStyle = true;
    saveTranscribePrefs();
  });
  $("tr-language").addEventListener("change", () => {
    state.userChangedTranscribeLanguage = true;
    saveTranscribePrefs();
  });
  $("chk-tr-subtitles").addEventListener("change", () => {
    saveTranscribePrefs();
  });

  $("btn-settings").addEventListener("click", () => {
    $("settings-panel").classList.toggle("hidden");
    $("settings-msg").textContent = "";
  });

  $("chk-save-as").addEventListener("change", (e) => {
    state.saveAsDirect = e.target.checked;
    chrome.storage.local.set({ saveAsDirect: state.saveAsDirect }).catch(() => {});
  });

  $("btn-save-dir").addEventListener("click", async () => {
    const dir = $("input-download-dir").value.trim();
    if (!state.serverOnline) {
      $("settings-msg").textContent = "Servidor offline.";
      return;
    }
    try {
      const res = await apiFetch("/api/settings", {
        method: "POST",
        body: JSON.stringify({ download_dir: dir }),
      });
      $("input-download-dir").value = res.download_dir;
      $("settings-msg").textContent = "Pasta salva!";
    } catch (err) {
      $("settings-msg").textContent = err.message;
    }
  });

  $("btn-save-gemini-key").addEventListener("click", async () => {
    if (!(await ensureServerBeforeAction())) {
      $("settings-msg").textContent = "Servidor offline.";
      return;
    }
    const keyVal = $("input-gemini-key").value.trim();
    const modelVal =
      state.geminiModel || $("tr-model").value || $("select-default-gemini-model").value;
    const payload = { gemini_api_key: keyVal };
    if (modelVal) {
      payload.gemini_model = modelVal;
    }
    try {
      const res = await apiFetch("/api/settings", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      applyGeminiSettingsUI(res);
      $("input-gemini-key").value = "";
      $("settings-msg").textContent = res.gemini_api_key_set ? "Chave salva!" : "Chave removida.";
      if (res.gemini_api_key_set) {
        loadLiveGeminiModels(true);
      }
    } catch (err) {
      $("settings-msg").textContent = err.message;
    }
  });

  $("tr-model").addEventListener("change", async (e) => {
    state.userChangedGeminiModel = true;
    await persistSelectedGeminiModel(e.target.value, true);
  });

  $("select-default-gemini-model").addEventListener("change", async (e) => {
    state.userChangedGeminiModel = true;
    persistSelectedGeminiModel(e.target.value, false);
    if (!state.serverOnline) return;
    try {
      const res = await apiFetch("/api/settings", {
        method: "POST",
        body: JSON.stringify({ gemini_model: e.target.value }),
      });
      applyGeminiSettingsUI(res);
      $("settings-msg").textContent = "Modelo salvo!";
    } catch (err) {
      $("settings-msg").textContent = err.message;
    }
  });

  $("btn-open-gemini-settings").addEventListener("click", () => {
    $("settings-panel").classList.remove("hidden");
    $("input-gemini-key").focus();
  });

  $("btn-refresh-models").addEventListener("click", async () => {
    if (!(await ensureServerBeforeAction())) {
      setFeedback("Servidor local offline.", "error");
      return;
    }
    loadLiveGeminiModels(false);
  });

  $("btn-open-base-folder").addEventListener("click", () => {
    if (state.serverOnline) {
      apiFetch("/api/open-folder", { method: "POST" }).catch(() => {});
    }
  });

  $("btn-stop-server").addEventListener("click", async () => {
    try {
      await apiFetch("/api/shutdown", { method: "POST" });
      applyServerOfflineUI();
      $("settings-msg").textContent = "Servidor encerrado.";
    } catch (err) {
      $("settings-msg").textContent = err.message;
    }
  });

  $("btn-clear-jobs").addEventListener("click", async () => {
    if (!state.serverOnline) return;
    try {
      const res = await apiFetch("/api/jobs", { method: "DELETE" });
      await refreshJobs();
      if (res.removed === 0 && res.remaining > 0) {
        setFeedback(
          "Downloads em andamento foram mantidos; cancele-os individualmente se desejar.",
          "info"
        );
      }
    } catch (err) {
      setFeedback(err.message, "error");
    }
  });

  $("btn-open-folder-head").addEventListener("click", () => {
    if (state.serverOnline) {
      apiFetch("/api/open-folder", { method: "POST" }).catch(() => {});
    }
  });
}

document.addEventListener("DOMContentLoaded", async () => {
  setupModeTabs();
  await loadSettings();
  await setupRecorderControls();
  await Promise.all([checkServerHealth(), scanActiveTab()]);

  $("select-source").addEventListener("change", (e) => {
    const opt = e.target.selectedOptions[0];
    state.selectedSourceUrl = e.target.value;
    state.selectedSourceKind = (opt && opt.dataset.kind) || "page";
    state.userSelectedSource = true;
    if (state.serverOnline) {
      analyzeCurrentUrl(true);
    }
  });

  $("btn-toggle-diag").addEventListener("click", () => {
    $("diag-box").classList.toggle("hidden");
  });

  $("btn-refresh-sources").addEventListener("click", async () => {
    const btn = $("btn-refresh-sources");
    btn.textContent = "Buscando...";
    await fetchTabMediaAndFrames();
    btn.textContent = "Atualizar";
    if (state.serverOnline && getEffectiveTarget().kind !== "page") {
      analyzeCurrentUrl(true);
    }
  });

  $("btn-analyze").addEventListener("click", () => {
    const curUrl = $("input-url").value.trim();
    if (curUrl && curUrl !== state.activeTabUrl) {
      resetFilenameOverride();
    }
    analyzeCurrentUrl(false);
  });
  $("input-url").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      state.userSelectedSource = false;
      resetFilenameOverride();
      refreshSourcesStrip();
      analyzeCurrentUrl(false);
    }
  });
  $("input-url").addEventListener("change", () => {
    state.userSelectedSource = false;
    resetFilenameOverride();
  });

  $("input-filename").addEventListener("input", (e) => {
    const val = e.target.value.trim();
    const isCustom = Boolean(val) && val !== state.autoFilename;
    state.userEditedFilename = isCustom;
    $("btn-reset-filename").classList.toggle("hidden", !isCustom);
  });
  $("btn-reset-filename").addEventListener("click", () => {
    resetFilenameOverride();
    $("input-filename").focus();
  });

  $("btn-reconnect").addEventListener("click", async () => {
    await checkServerHealth(true);
    if (state.serverOnline) {
      await refreshJobs();
      analyzeCurrentUrl(true);
    }
  });

  $("btn-dl-va").addEventListener("click", handleVideoAudioDownload);
  $("btn-dl-audio").addEventListener("click", handleAudioDownload);
  $("btn-dl-vo").addEventListener("click", handleVideoOnlyDownload);
  $("btn-capture-frame").addEventListener("click", handleCaptureFrame);
  $("btn-dl-thumb").addEventListener("click", handleThumbnailDownload);
  $("btn-dl-transcribe").addEventListener("click", handleTranscribe);

  if (state.serverOnline) {
    try {
      const cfg = await apiFetch("/api/settings", { timeoutMs: 2500 });
      applyGeminiSettingsUI(cfg);
      if (state.geminiConfigured) {
        loadLiveGeminiModels(true);
      }
    } catch {
      // ignore
    }
    await refreshJobs();
    const jobsRes = await apiFetch("/api/jobs").catch(() => ({ jobs: [] }));
    if ((jobsRes.jobs || []).some((j) => ["queued", "downloading", "processing"].includes(j.status))) {
      ensurePolling();
    }
    if (/^https?:\/\//i.test($("input-url").value.trim())) {
      analyzeCurrentUrl(true);
    }
  }
});
