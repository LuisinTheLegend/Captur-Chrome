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
  sourceMetaByUrl: new Map(),
  pollTimer: null,
  saveAsDirect: false,
  geminiConfigured: false,
  geminiModel: "gemini-2.5-flash",
};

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

function classifyPerfUrl(rawUrl) {
  const url = normalizeCandidateUrl(rawUrl);
  if (/\.m3u8(\?|#|\/|$)/i.test(url) || (/(\/hls\/|manifest)/i.test(url) && /m3u8/i.test(url))) {
    return { url, kind: "stream", label: "Stream HLS (.m3u8)" };
  }
  if (/\.mpd(\?|#|\/|$)/i.test(url)) {
    return { url, kind: "stream", label: "Stream DASH (.mpd)" };
  }
  if (/vimeo|wistia|mediadelivery|videodelivery|cloudflarestream|stream\.mux\.com|pandavideo/i.test(url)) {
    return { url, kind: "embed", label: "Player/Stream incorporado" };
  }
  if (/\.(mp4|webm|mov|m4v|bin)(\?|#|\/|$)/i.test(url)) {
    return { url, kind: "direct_video", label: "Vídeo direto" };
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

  const chosen = models.some((m) => m.id === preferredId) ? preferredId : models[0].id;
  state.geminiModel = chosen;
  $("select-default-gemini-model").value = chosen;
  $("tr-model").value = chosen;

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
      populateGeminiModelSelects(res.models, res.selected || state.geminiModel);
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
  if (data.gemini_model) {
    state.geminiModel = data.gemini_model;
    ensureSelectHasOption($("select-default-gemini-model"), data.gemini_model);
    ensureSelectHasOption($("tr-model"), data.gemini_model);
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

function applyServerOfflineUI() {
  const pill = $("server-status");
  const statusText = $("status-text");
  const banner = $("offline-banner");
  const stopBtn = $("btn-stop-server");

  state.serverOnline = false;
  pill.classList.remove("online");
  pill.classList.add("direct");
  statusText.textContent = "Modo direto";
  pill.title = "Servidor local desligado";
  banner.classList.remove("hidden");
  stopBtn.classList.add("hidden");
}

async function checkServerHealth(autoWake = true) {
  const pill = $("server-status");
  const statusText = $("status-text");

  try {
    const data = await apiFetch("/api/health", { timeoutMs: 800 });
    if (data && data.ok) {
      applyServerOnlineUI(data);
      return true;
    }
  } catch {
    // Server not listening yet
  }

  if (autoWake) {
    pill.classList.remove("online", "direct");
    statusText.textContent = "Iniciando...";
    try {
      const wake = await chrome.runtime.sendMessage({ type: "ENSURE_SERVER" });
      if (wake && wake.ok) {
        const data = await apiFetch("/api/health", { timeoutMs: 2500 });
        if (data && data.ok) {
          applyServerOnlineUI(data);
          return true;
        }
      }
    } catch {
      // Native host not installed or failed
    }
  }

  applyServerOfflineUI();
  return false;
}

async function ensureServerBeforeAction() {
  if (state.serverOnline) return true;
  return checkServerHealth(true);
}

function updatePreviewCard({ title, thumbnail, duration, site, maxRes }) {
  $("preview-title").textContent = title || "Cole um link ou acesse uma página com vídeo";
  $("preview-site").textContent = site || "Web";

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
  box.textContent = lines.join("\n");
}

function refreshSourcesStrip() {
  const strip = $("sources-strip");
  const select = $("select-source");
  const hint = $("stream-hint");

  const pageUrl = $("input-url").value.trim() || state.activeTabUrl;
  const detectedOptions = [];
  const seenUrls = new Set();

  const pushUnique = (item) => {
    if (!item.url || seenUrls.has(item.url)) return;
    seenUrls.add(item.url);
    detectedOptions.push(item);
  };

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
    pushUnique({
      url: item.url,
      kind,
      headers: item.headers || undefined,
      label: `[Detectado] ${item.label} — ${item.shortName}`,
    });
  }

  // 2. Performance resources already loaded before popup opened
  if (state.pageScan && Array.isArray(state.pageScan.perfMedia)) {
    for (const pm of state.pageScan.perfMedia) {
      const classified = classifyPerfUrl(pm.url);
      if (!classified) continue;
      let host = classified.url;
      try {
        host = new URL(classified.url).hostname;
      } catch {
        // ignore
      }
      pushUnique({
        url: classified.url,
        kind: classified.kind,
        headers: pm.frameUrl ? { Referer: pm.frameUrl } : undefined,
        label: `[Detectado] ${classified.label} — ${host}`,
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
        pushUnique({
          url: item.src,
          kind: item.tag === "audio" ? "direct_audio" : "direct_video",
          headers: item.frameUrl ? { Referer: item.frameUrl } : undefined,
          label: `[Detectado] Elemento <${item.tag}>${resLabel}`,
        });
      }
    }
  }

  const pageOption =
    pageUrl && /^https?:\/\//i.test(pageUrl)
      ? {
          url: pageUrl,
          kind: "page",
          headers: undefined,
          label: "Página principal (com sessão/cookies do navegador)",
        }
      : null;

  const isPublic = isKnownPublicHost(pageUrl);
  const hasPlayableDetected = detectedOptions.some((o) =>
    ["stream", "embed", "direct_video"].includes(o.kind)
  );

  // On private/course sites (not YouTube/IG/etc.), prioritize detected stream/embed over page URL
  const orderedOptions = [];
  if (!isPublic && hasPlayableDetected) {
    orderedOptions.push(...detectedOptions);
    if (pageOption && !seenUrls.has(pageOption.url)) orderedOptions.push(pageOption);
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
  hint.classList.toggle("hidden", isPublic || hasPlayableDetected || !/^https?:\/\//i.test(pageUrl));

  state.selectedSourceUrl = orderedOptions[0].url;
  state.selectedSourceKind = orderedOptions[0].kind;
  select.value = orderedOptions[0].url;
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
        $("img-timestamp").value = formatDuration(firstVid.currentTime) || "00:00";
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

async function analyzeCurrentUrl(silent = false, allowStreamFallback = true) {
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

  const btn = $("btn-analyze");
  btn.disabled = true;
  btn.textContent = "Analisando...";
  if (!silent) setFeedback("");

  try {
    const cookies = await getScopedCookiesForRequest(url, target.headers?.Referer);
    const res = await apiFetch("/api/analyze", {
      method: "POST",
      body: JSON.stringify({
        url,
        referer: state.activeTabUrl || undefined,
        user_agent: navigator.userAgent,
        headers: target.headers,
        cookies,
      }),
    });
    const info = res.info;
    state.analyzedInfo = info;
    populateQualityDropdowns(info.resolutions);
    const preferredTitle = state.pageScan?.title || state.activeTabTitle || info.title;
    const isGeneric = /^(master|playlist|index|manifest|video|stream|chunklist)$/i.test(
      (info.title || "").trim()
    );
    updatePreviewCard({
      title: isGeneric && preferredTitle ? preferredTitle : info.title,
      thumbnail: info.thumbnail || state.pageScan?.ogImage || "",
      duration: info.duration,
      site: info.site,
      maxRes: info.resolutions && info.resolutions.length ? info.resolutions[0] : null,
    });
    if (!silent) {
      setFeedback("Mídia analisada e pronta para download.", "success");
    }
  } catch (err) {
    if (allowStreamFallback && target.kind === "page") {
      const alt = Array.from(state.sourceMetaByUrl.values()).find((m) =>
        ["stream", "embed", "direct_video"].includes(m.kind)
      );
      if (alt) {
        $("select-source").value = alt.url;
        state.selectedSourceUrl = alt.url;
        state.selectedSourceKind = alt.kind;
        btn.disabled = false;
        btn.textContent = "Analisar";
        await analyzeCurrentUrl(silent, false);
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
  const cookies = await getScopedCookiesForRequest(effectiveUrl, effectiveHeaders?.Referer);

  const res = await apiFetch("/api/download", {
    method: "POST",
    body: JSON.stringify({
      ...payload,
      referer: state.activeTabUrl || undefined,
      user_agent: navigator.userAgent,
      headers: effectiveHeaders,
      cookies,
      title:
        (state.pageScan && state.pageScan.title) ||
        state.activeTabTitle ||
        (state.analyzedInfo && state.analyzedInfo.title) ||
        undefined,
    }),
  });
  setFeedback("Download adicionado à fila.", "success");
  await refreshJobs();
  ensurePolling();
  return res;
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
    const name = `${sanitizeFileBase($("preview-title").textContent)}.${ext}`;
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
        const name = `${sanitizeFileBase($("preview-title").textContent)}.mp3`;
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
  const frameFmt = imgFmt === "jpg" ? "jpg" : "png";
  const inputUrl = $("input-url").value.trim();
  const isSameAsActiveTab =
    state.activeTabId && inputUrl && state.activeTabUrl && inputUrl === state.activeTabUrl;

  if (isSameAsActiveTab) {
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
        const filename = `${sanitizeFileBase(cap.title)}_frame_${tsLabel}.${cap.format}`;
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
          timestamp: cap.currentTime || parseTimestampToSeconds($("img-timestamp").value),
        });
        return;
      }
    } catch {
      // Fall through to server frame capture
    }
  }

  if (!(await ensureServerBeforeAction())) {
    setFeedback(
      "Nenhum vídeo acessível na aba. Execute server\\install-native-host.bat ou start-server.bat.",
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
      timestamp: parseTimestampToSeconds($("img-timestamp").value),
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
      const name = `${sanitizeFileBase($("preview-title").textContent)}_thumb.jpg`;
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
  if (!state.geminiConfigured && !(useSubtitles && firstSub)) {
    $("tr-key-alert").classList.remove("hidden");
    $("settings-panel").classList.remove("hidden");
    $("input-gemini-key").focus();
    setFeedback("Configure sua chave da API do Gemini nas configurações acima.", "error");
    return;
  }

  try {
    await startServerDownload({
      url: target.url,
      headers: target.headers,
      mode: "transcribe",
      format: $("tr-format").value,
      style: $("tr-style").value,
      model: $("tr-model").value,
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
      statusSpan.textContent = job.error || "Erro";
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

function setupModeTabs() {
  const tabs = document.querySelectorAll(".mode-tab");
  const panels = document.querySelectorAll(".mode-panel");

  tabs.forEach((tab) => {
    tab.addEventListener("click", () => {
      const mode = tab.dataset.mode;
      tabs.forEach((t) => {
        const active = t === tab;
        t.classList.toggle("active", active);
        t.setAttribute("aria-selected", String(active));
      });
      panels.forEach((p) => {
        p.classList.toggle("active", p.id === `panel-${mode}`);
      });
      setFeedback("");
    });
  });

  $("audio-format").addEventListener("change", (e) => {
    const isWav = e.target.value === "wav";
    $("audio-bitrate").disabled = isWav;
    $("audio-bitrate-group").style.opacity = isWav ? "0.5" : "1";
  });

  $("tr-format").addEventListener("change", (e) => {
    const ext = e.target.value === "md" ? ".MD" : ".TXT";
    $("btn-dl-transcribe").textContent = `Transcrever para ${ext}`;
  });
}

async function loadSettings() {
  try {
    const stored = await chrome.storage.local.get(["saveAsDirect"]);
    state.saveAsDirect = Boolean(stored.saveAsDirect);
    $("chk-save-as").checked = state.saveAsDirect;
  } catch {
    // Ignore storage errors
  }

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
    try {
      const res = await apiFetch("/api/settings", {
        method: "POST",
        body: JSON.stringify({
          gemini_api_key: keyVal,
          gemini_model: $("select-default-gemini-model").value,
        }),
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

  $("select-default-gemini-model").addEventListener("change", async (e) => {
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

  $("btn-open-folder-head").addEventListener("click", () => {
    if (state.serverOnline) {
      apiFetch("/api/open-folder", { method: "POST" }).catch(() => {});
    }
  });
}

document.addEventListener("DOMContentLoaded", async () => {
  setupModeTabs();
  await loadSettings();
  await Promise.all([checkServerHealth(), scanActiveTab()]);

  $("select-source").addEventListener("change", (e) => {
    const opt = e.target.selectedOptions[0];
    state.selectedSourceUrl = e.target.value;
    state.selectedSourceKind = (opt && opt.dataset.kind) || "page";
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

  $("btn-analyze").addEventListener("click", () => analyzeCurrentUrl(false));
  $("input-url").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      refreshSourcesStrip();
      analyzeCurrentUrl(false);
    }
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
