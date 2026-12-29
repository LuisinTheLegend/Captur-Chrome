/* Captur MV3 Background Service Worker: network media, headers, cookies & multi-frame scan */

const MEDIA_EXT_RE = /\.(m3u8|mpd|mp4|webm|mov|m4v|mp3|m4a|wav|ogg|opus)(\?|#|\/|$)/i;
const SUBTITLE_EXT_RE = /\.(vtt|srt)(\?|#|$)/i;
const STATIC_IGNORE_RE =
  /\.(js|mjs|css|svg|png|jpg|jpeg|webp|gif|woff2?|ttf|eot|ico|vtt|srt|ts|m4s|key)(\?|#|$)/i;
const EMBED_URL_RE =
  /(player\.vimeo\.com\/video\/\d+|fast\.wistia\.(net|com)\/embed\/(iframe|medias)\/[a-zA-Z0-9]+|player[-a-z0-9]*\.tv\.pandavideo\.com\.br\/embed\/?|iframe\.mediadelivery\.net\/embed\/|iframe\.videodelivery\.net\/|customer-[a-z0-9]+\.cloudflarestream\.com\/.*\/iframe|youtube(-nocookie)?\.com\/embed\/|loom\.com\/embed\/|players\.brightcove\.net\/|play\.vidyard\.com\/|video\.gumlet\.io\/embed\/)/i;
const PREVIEW_HINT_RE =
  /(^|[\/_\-.?&=])(preview|smart[_-]?autoplay|autoplay|teaser|trailer|thumb(nail)?s?|storyboard|sprite|sample|bumper|preroll|pre[_-]?roll|loop|clip|short)([\/_\-.?&=]|$)/i;
const KNOWN_STREAM_HOST_RE =
  /(vimeo|vimeocdn|wistia|mediadelivery|cloudflarestream|videodelivery|mux\.com|b-cdn\.net|pandavideo|brightcove|vidyard|gumlet|jwplayer|cloudfront|akamai|fastly|learnworlds)/i;
const ALLOWED_HEADERS = {
  referer: "Referer",
  origin: "Origin",
  cookie: "Cookie",
  authorization: "Authorization",
  "user-agent": "User-Agent",
};

const MAX_ITEMS_PER_TAB = 35;
const MAX_REQ_CACHE = 500;

const tabMediaCache = new Map();
const tabSubtitlesCache = new Map();
const requestHeadersCache = new Map();

function subSessionKey(tabId) {
  return `tabSubtitles_${tabId}`;
}

async function getTabSubtitles(tabId) {
  if (tabSubtitlesCache.has(tabId)) {
    return tabSubtitlesCache.get(tabId);
  }
  try {
    const res = await chrome.storage.session.get(subSessionKey(tabId));
    const list = Array.isArray(res[subSessionKey(tabId)]) ? res[subSessionKey(tabId)] : [];
    tabSubtitlesCache.set(tabId, list);
    return list;
  } catch {
    return [];
  }
}

async function recordSubtitle(tabId, url, reqHeaders) {
  if (tabId < 0 || !url || !/^https?:\/\//i.test(url)) return;
  const list = await getTabSubtitles(tabId);
  if (list.some((item) => item.url === url)) return;
  const next = [{ url, headers: reqHeaders || undefined, detectedAt: Date.now() }, ...list].slice(0, 10);
  tabSubtitlesCache.set(tabId, next);
  try {
    await chrome.storage.session.set({ [subSessionKey(tabId)]: next });
  } catch {
    // Ignore session storage errors
  }
}

function sessionKey(tabId) {
  return `tabMedia_${tabId}`;
}

async function getTabMedia(tabId) {
  if (tabMediaCache.has(tabId)) {
    return tabMediaCache.get(tabId);
  }
  try {
    const res = await chrome.storage.session.get(sessionKey(tabId));
    const list = Array.isArray(res[sessionKey(tabId)]) ? res[sessionKey(tabId)] : [];
    tabMediaCache.set(tabId, list);
    return list;
  } catch {
    return [];
  }
}

async function saveTabMedia(tabId, list) {
  tabMediaCache.set(tabId, list);
  try {
    await chrome.storage.session.set({ [sessionKey(tabId)]: list });
  } catch {
    // Ignore session storage errors
  }
  updateBadge(tabId, list.length);
}

const REC_SESSION_KEY = "capturRecordingState";
let recordingStateCache = null;

async function getRecordingState() {
  if (recordingStateCache !== null) return recordingStateCache;
  try {
    const res = await chrome.storage.session.get(REC_SESSION_KEY);
    recordingStateCache = res[REC_SESSION_KEY] || { active: false, status: "idle" };
    return recordingStateCache;
  } catch {
    return { active: false, status: "idle" };
  }
}

async function setRecordingState(next) {
  recordingStateCache = next || { active: false, status: "idle" };
  try {
    await chrome.storage.session.set({ [REC_SESSION_KEY]: recordingStateCache });
  } catch {
    // ignore
  }
  await setRecordingBadge(recordingStateCache.active ? recordingStateCache.status : "idle");
}

async function setRecordingBadge(status) {
  if (status === "recording") {
    await chrome.action.setBadgeText({ text: "REC" }).catch(() => {});
    await chrome.action.setBadgeBackgroundColor({ color: "#e25555" }).catch(() => {});
  } else if (status === "paused") {
    await chrome.action.setBadgeText({ text: "PAU" }).catch(() => {});
    await chrome.action.setBadgeBackgroundColor({ color: "#e89b2d" }).catch(() => {});
  } else {
    await chrome.action.setBadgeText({ text: "" }).catch(() => {});
  }
}

function updateBadge(tabId, count) {
  if (tabId < 0) return;
  if (recordingStateCache && recordingStateCache.active) return;
  const text = count > 0 ? String(Math.min(count, 99)) : "";
  chrome.action.setBadgeText({ tabId, text }).catch(() => {});
  if (count > 0) {
    chrome.action.setBadgeBackgroundColor({ tabId, color: "#2F7CF6" }).catch(() => {});
  }
}

function normalizeDetectedUrl(rawUrl) {
  const wistiaMatch = String(rawUrl || "").match(
    /^https?:\/\/fast\.wistia\.(net|com)\/embed\/medias\/([a-zA-Z0-9]+)/i
  );
  if (wistiaMatch) {
    return `https://fast.wistia.net/embed/iframe/${wistiaMatch[2]}`;
  }
  return rawUrl;
}

function shouldIgnoreUrl(url, resourceType = "") {
  if (!url || !/^https?:\/\//i.test(url)) return true;
  if (url.startsWith("http://127.0.0.1:9847")) return true;
  if (resourceType !== "sub_frame" && STATIC_IGNORE_RE.test(url)) return true;
  if (/googlevideo\.com\/videoplayback/i.test(url)) return true;
  if (/[?&](range|sq|rn)=/i.test(url) && /segment|chunk|frag/i.test(url)) return true;
  return false;
}

function classifyMedia(url, contentType, resourceType = "") {
  const ct = (contentType || "").toLowerCase();
  const normalizedUrl = normalizeDetectedUrl(url);

  if (
    /\.m3u8(\?|#|\/|$)/i.test(normalizedUrl) ||
    (/(\/hls\/|manifest)/i.test(normalizedUrl) && /m3u8/i.test(normalizedUrl)) ||
    ct.includes("mpegurl")
  ) {
    if (PREVIEW_HINT_RE.test(normalizedUrl)) {
      return {
        url: normalizedUrl,
        kind: "hls",
        priority: 35,
        label: "Preview / Autoplay (.m3u8)",
      };
    }
    const isAudioOnly = /(^|[\/_\-.])(audio|a\d+|_a)(\.|[\/_\-]|$)|\/audio\//i.test(normalizedUrl);
    if (isAudioOnly) {
      return {
        url: normalizedUrl,
        kind: "hls",
        priority: 55,
        label: "Stream HLS Áudio (.m3u8)",
      };
    }
    const isVariant =
      /(^|[\/_\-.])(2160|1440|1080|720|540|480|360|240|144)p?([\/_\-.]|$)|chunklist|video[_-]?\d|variant|rendition|media[_-]?\d/i.test(
        normalizedUrl
      ) || /(^|[\/_\-.])video\.m3u8(\?|#|$)/i.test(normalizedUrl);
    if (isVariant) {
      return {
        url: normalizedUrl,
        kind: "hls",
        priority: 95,
        label: "Stream HLS Variante (.m3u8)",
      };
    }
    if (/(master|manifest|main|abr)(\.|[\/_\-]|$)/i.test(normalizedUrl)) {
      return {
        url: normalizedUrl,
        kind: "hls",
        priority: 115,
        label: "Stream HLS Principal (.m3u8)",
      };
    }
    if (/(playlist|index|hls)(\.|[\/_\-]|$)/i.test(normalizedUrl)) {
      return {
        url: normalizedUrl,
        kind: "hls",
        priority: 110,
        label: "Stream HLS Principal (.m3u8)",
      };
    }
    return {
      url: normalizedUrl,
      kind: "hls",
      priority: 100,
      label: "Stream HLS (.m3u8)",
    };
  }
  if (/\.mpd(\?|#|\/|$)/i.test(normalizedUrl) || ct.includes("dash+xml")) {
    if (PREVIEW_HINT_RE.test(normalizedUrl)) {
      return { url: normalizedUrl, kind: "dash", priority: 35, label: "Preview / Autoplay (.mpd)" };
    }
    return { url: normalizedUrl, kind: "dash", priority: 105, label: "Stream DASH (.mpd)" };
  }
  if (
    EMBED_URL_RE.test(normalizedUrl) ||
    (resourceType === "sub_frame" && KNOWN_STREAM_HOST_RE.test(normalizedUrl) && /embed|player|video/i.test(normalizedUrl))
  ) {
    return { url: normalizedUrl, kind: "embed", priority: 60, label: "Player incorporado" };
  }
  if (/embed-ssl\.wistia\.com\/deliveries\/[a-zA-Z0-9]+\.bin/i.test(normalizedUrl)) {
    return { url: normalizedUrl, kind: "video", priority: 92, label: "Vídeo Wistia (.bin)" };
  }
  if (ct.startsWith("video/") || /\.(mp4|webm|mov|m4v)(\?|#|\/|$)/i.test(normalizedUrl)) {
    if (PREVIEW_HINT_RE.test(normalizedUrl)) {
      return { url: normalizedUrl, kind: "video", priority: 35, label: "Preview direto" };
    }
    return { url: normalizedUrl, kind: "video", priority: 88, label: "Vídeo direto" };
  }
  if (ct.startsWith("audio/") || /\.(mp3|m4a|wav|ogg|opus)(\?|#|\/|$)/i.test(normalizedUrl)) {
    return { url: normalizedUrl, kind: "audio", priority: 40, label: "Áudio direto" };
  }
  return null;
}

function pruneReqCache() {
  if (requestHeadersCache.size <= MAX_REQ_CACHE) return;
  const entries = Array.from(requestHeadersCache.entries()).sort((a, b) => a[1].ts - b[1].ts);
  const dropCount = entries.length - MAX_REQ_CACHE + 100;
  for (let i = 0; i < dropCount; i += 1) {
    requestHeadersCache.delete(entries[i][0]);
  }
}

async function recordMedia(tabId, rawUrl, contentType, contentLength, resourceType, reqHeaders) {
  if (tabId < 0 || shouldIgnoreUrl(rawUrl, resourceType)) return;
  const info = classifyMedia(rawUrl, contentType, resourceType);
  if (!info) return;
  const url = info.url;

  const list = await getTabMedia(tabId);
  const existingIdx = list.findIndex((item) => item.url === url);
  const sizeBytes = contentLength ? parseInt(contentLength, 10) : 0;

  if (existingIdx >= 0) {
    let changed = false;
    if (sizeBytes > 0 && !list[existingIdx].sizeBytes) {
      list[existingIdx].sizeBytes = sizeBytes;
      changed = true;
    }
    if (reqHeaders && Object.keys(reqHeaders).length > 0 && !list[existingIdx].headers) {
      list[existingIdx].headers = reqHeaders;
      changed = true;
    }
    if (changed) {
      await saveTabMedia(tabId, list);
    }
    return;
  }

  let shortName = info.label;
  try {
    const parsed = new URL(url);
    const parts = parsed.pathname.split("/").filter(Boolean);
    const host = parsed.hostname.length > 22 ? `${parsed.hostname.slice(0, 20)}…` : parsed.hostname;
    if (parts.length) {
      const last = decodeURIComponent(parts[parts.length - 1]).slice(0, 28);
      const prev = parts.length >= 2 ? decodeURIComponent(parts[parts.length - 2]) : "";
      const tail = prev && prev.length <= 20 ? `${prev}/${last}` : last;
      shortName = `${tail} · ${host}`;
    } else {
      shortName = host;
    }
  } catch {
    shortName = info.label;
  }

  const next = [
    {
      url,
      kind: info.kind,
      priority: info.priority,
      label: info.label,
      shortName,
      contentType: contentType || "",
      sizeBytes: Number.isFinite(sizeBytes) ? sizeBytes : 0,
      headers: reqHeaders || undefined,
      detectedAt: Date.now(),
    },
    ...list,
  ]
    .sort((a, b) => {
      if ((b.priority || 0) !== (a.priority || 0)) return (b.priority || 0) - (a.priority || 0);
      if ((b.sizeBytes || 0) !== (a.sizeBytes || 0)) return (b.sizeBytes || 0) - (a.sizeBytes || 0);
      return (b.detectedAt || 0) - (a.detectedAt || 0);
    })
    .slice(0, MAX_ITEMS_PER_TAB);

  await saveTabMedia(tabId, next);
}

chrome.webRequest.onSendHeaders.addListener(
  (details) => {
    if (details.tabId < 0 || !details.requestHeaders) return;
    if (shouldIgnoreUrl(details.url, details.type)) return;

    const interesting =
      MEDIA_EXT_RE.test(details.url) ||
      SUBTITLE_EXT_RE.test(details.url) ||
      EMBED_URL_RE.test(details.url) ||
      KNOWN_STREAM_HOST_RE.test(details.url) ||
      details.type === "xmlhttprequest" ||
      details.type === "media" ||
      details.type === "sub_frame";
    if (!interesting) return;

    const captured = {};
    for (const h of details.requestHeaders) {
      const canon = ALLOWED_HEADERS[(h.name || "").toLowerCase()];
      if (canon && h.value) {
        captured[canon] = h.value;
      }
    }
    if (Object.keys(captured).length > 0) {
      requestHeadersCache.set(details.requestId, { headers: captured, ts: Date.now() });
      pruneReqCache();
      // Attach headers retroactively if onBeforeRequest recorded the media before onSendHeaders fired
      const cachedList = tabMediaCache.get(details.tabId);
      if (cachedList && cachedList.length) {
        const normalizedUrl = normalizeDetectedUrl(details.url);
        const existing = cachedList.find((item) => item.url === normalizedUrl && !item.headers);
        if (existing) {
          existing.headers = captured;
          saveTabMedia(details.tabId, cachedList);
        }
      }
    }
  },
  { urls: ["<all_urls>"] },
  ["requestHeaders", "extraHeaders"]
);

chrome.webRequest.onBeforeRequest.addListener(
  (details) => {
    if (details.tabId < 0) return;
    if (SUBTITLE_EXT_RE.test(details.url)) {
      const cached = requestHeadersCache.get(details.requestId);
      recordSubtitle(details.tabId, details.url, cached ? cached.headers : undefined);
      return;
    }
    if (
      MEDIA_EXT_RE.test(details.url) ||
      EMBED_URL_RE.test(details.url) ||
      (details.type === "sub_frame" && KNOWN_STREAM_HOST_RE.test(details.url))
    ) {
      const cached = requestHeadersCache.get(details.requestId);
      recordMedia(details.tabId, details.url, "", 0, details.type, cached ? cached.headers : undefined);
    }
  },
  { urls: ["<all_urls>"] }
);

chrome.webRequest.onHeadersReceived.addListener(
  (details) => {
    if (details.tabId < 0 || !details.responseHeaders) return;
    let contentType = "";
    let contentLength = "";
    for (const h of details.responseHeaders) {
      const name = h.name.toLowerCase();
      if (name === "content-type") contentType = h.value || "";
      else if (name === "content-length") contentLength = h.value || "";
    }
    if (SUBTITLE_EXT_RE.test(details.url) || /text\/vtt|application\/x-subrip/i.test(contentType)) {
      const cached = requestHeadersCache.get(details.requestId);
      requestHeadersCache.delete(details.requestId);
      recordSubtitle(details.tabId, details.url, cached ? cached.headers : undefined);
      return;
    }
    if (
      /^(video|audio)\//i.test(contentType) ||
      /mpegurl|dash\+xml/i.test(contentType) ||
      MEDIA_EXT_RE.test(details.url) ||
      EMBED_URL_RE.test(details.url) ||
      (details.type === "sub_frame" && KNOWN_STREAM_HOST_RE.test(details.url))
    ) {
      const cached = requestHeadersCache.get(details.requestId);
      requestHeadersCache.delete(details.requestId);
      recordMedia(
        details.tabId,
        details.url,
        contentType,
        contentLength,
        details.type,
        cached ? cached.headers : undefined
      );
    }
  },
  { urls: ["<all_urls>"] },
  ["responseHeaders"]
);

chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
  if (changeInfo.status === "loading" && changeInfo.url) {
    tabMediaCache.delete(tabId);
    tabSubtitlesCache.delete(tabId);
    chrome.storage.session.remove([sessionKey(tabId), subSessionKey(tabId)]).catch(() => {});
    updateBadge(tabId, 0);
  }
});

chrome.tabs.onRemoved.addListener((tabId) => {
  tabMediaCache.delete(tabId);
  tabSubtitlesCache.delete(tabId);
  chrome.storage.session.remove([sessionKey(tabId), subSessionKey(tabId)]).catch(() => {});
});

async function scanAllFrames(tabId) {
  const results = await chrome.scripting.executeScript({
    target: { tabId, allFrames: true },
    func: () => {
      const queryAllDeep = (root, selector) => {
        const out = [];
        const walk = (node) => {
          if (!node || !node.querySelectorAll) return;
          node.querySelectorAll(selector).forEach((el) => out.push(el));
          node.querySelectorAll("*").forEach((el) => {
            if (el.shadowRoot) walk(el.shadowRoot);
          });
        };
        walk(root);
        return out;
      };

      const getMeta = (selectors) => {
        for (const sel of selectors) {
          const el = document.querySelector(sel);
          if (el) {
            const val = el.getAttribute("content") || el.getAttribute("href");
            if (val && val.trim()) return val.trim();
          }
        }
        return "";
      };

      const media = [];
      queryAllDeep(document, "video, audio").forEach((el, index) => {
        const tag = el.tagName.toLowerCase();
        const sources = [];
        const cur = el.currentSrc || el.getAttribute("src") || "";
        if (cur) sources.push(cur);
        el.querySelectorAll("source").forEach((s) => {
          const v = s.getAttribute("src");
          if (v && !sources.includes(v)) sources.push(v);
        });
        const resolved = sources
          .map((s) => {
            try {
              return new URL(s, location.href).href;
            } catch {
              return s;
            }
          })
          .filter(Boolean);
        const primary = resolved[0] || "";
        const width = tag === "video" ? el.videoWidth || 0 : 0;
        const height = tag === "video" ? el.videoHeight || 0 : 0;
        if (!primary && width === 0 && height === 0) return;

        let poster = "";
        if (tag === "video" && el.poster) {
          try {
            poster = new URL(el.poster, location.href).href;
          } catch {
            poster = el.poster;
          }
        }
        media.push({
          index,
          tag,
          src: primary,
          sources: resolved,
          isBlob: primary.startsWith("blob:"),
          poster,
          duration: Number.isFinite(el.duration) ? el.duration : null,
          currentTime: Number.isFinite(el.currentTime) ? el.currentTime : 0,
          width,
          height,
          paused: Boolean(el.paused),
          readyState: el.readyState || 0,
          frameUrl: location.href,
        });
      });

      const embeds = [];
      const playerHostRe =
        /vimeo|wistia|cloudflarestream|videodelivery|mediadelivery|mux|brightcove|vidyard|gumlet|pandavideo|loom|youtube|jwplayer|learnworlds/i;
      queryAllDeep(document, "iframe[src]").forEach((iframe) => {
        const rawSrc = iframe.getAttribute("src");
        if (!rawSrc) return;
        try {
          const abs = new URL(rawSrc, location.href).href;
          if (/^https?:\/\//i.test(abs) && (playerHostRe.test(abs) || /player|video|embed/i.test(abs))) {
            embeds.push({ url: abs, title: iframe.getAttribute("title") || "", referer: location.href });
          }
        } catch {
          // Ignore malformed iframe URLs
        }
      });

      if (window.top !== window && /^https?:\/\//i.test(location.href)) {
        if (media.some((m) => m.tag === "video") || playerHostRe.test(location.href)) {
          embeds.push({
            url: location.href,
            title: document.title || "",
            referer: document.referrer || location.href,
          });
        }
      }

      const perfMedia = [];
      const perfRe =
        /\.(m3u8|mpd|mp4|webm|mov|m4v)(\?|#|\/|$)|embed\/medias\/[a-zA-Z0-9]+|deliveries\/[a-zA-Z0-9]+\.bin|vimeocdn\.com\/.*\/(master|playlist)\.json|(cloudflarestream|videodelivery|mediadelivery|stream\.mux\.com|player[-a-z0-9]*\.tv\.pandavideo\.com\.br\/embed)/i;
      const staticRe = /\.(js|mjs|css|svg|png|jpg|jpeg|webp|gif|woff2?|ico|vtt|srt|ts|m4s|key)(\?|#|$)/i;
      try {
        const entries = performance.getEntriesByType("resource") || [];
        for (const ent of entries) {
          const u = ent && ent.name ? ent.name : "";
          if (!/^https?:\/\//i.test(u) || staticRe.test(u)) continue;
          if (perfRe.test(u)) {
            perfMedia.push({ url: u, frameUrl: location.href });
          }
        }
      } catch {
        // Ignore performance timing errors
      }

      const title =
        getMeta(['meta[property="og:title"]', 'meta[name="twitter:title"]']) ||
        document.title ||
        "";
      const ogImage = getMeta([
        'meta[property="og:image"]',
        'meta[name="twitter:image"]',
        'meta[property="og:image:url"]',
      ]);

      return {
        isTop: window.top === window,
        frameUrl: location.href,
        title,
        ogImage,
        media,
        embeds,
        perfMedia,
      };
    },
  });

  const combined = {
    ok: true,
    title: "",
    ogImage: "",
    media: [],
    embeds: [],
    perfMedia: [],
    diag: {
      frameCount: 0,
      videoCount: 0,
      blobVideoCount: 0,
      iframeHosts: [],
      perfHitsCount: 0,
    },
  };

  const iframeHosts = new Set();
  for (const r of results || []) {
    const val = r && r.result;
    if (!val) continue;
    combined.diag.frameCount += 1;
    if (val.isTop) {
      combined.title = val.title || combined.title;
      combined.ogImage = val.ogImage || combined.ogImage;
    }
    if (Array.isArray(val.media)) {
      combined.media.push(...val.media);
      for (const m of val.media) {
        if (m.tag === "video") {
          combined.diag.videoCount += 1;
          if (m.isBlob) combined.diag.blobVideoCount += 1;
        }
      }
    }
    if (Array.isArray(val.embeds)) {
      combined.embeds.push(...val.embeds);
      for (const emb of val.embeds) {
        try {
          iframeHosts.add(new URL(emb.url).hostname);
        } catch {
          // ignore
        }
      }
    }
    if (Array.isArray(val.perfMedia)) {
      combined.perfMedia.push(...val.perfMedia);
    }
  }
  combined.diag.iframeHosts = Array.from(iframeHosts);
  combined.diag.perfHitsCount = combined.perfMedia.length;
  return combined;
}

async function captureFrameAllFrames(tabId, format = "png") {
  const results = await chrome.scripting.executeScript({
    target: { tabId, allFrames: true },
    args: [format],
    func: (fmt) => {
      const queryAllDeep = (root, selector) => {
        const out = [];
        const walk = (node) => {
          if (!node || !node.querySelectorAll) return;
          node.querySelectorAll(selector).forEach((el) => out.push(el));
          node.querySelectorAll("*").forEach((el) => {
            if (el.shadowRoot) walk(el.shadowRoot);
          });
        };
        walk(root);
        return out;
      };

      const videos = queryAllDeep(document, "video").filter(
        (v) => v.readyState >= 2 && v.videoWidth > 0 && v.videoHeight > 0
      );
      if (!videos.length) return null;

      videos.sort((a, b) => {
        if (a.paused !== b.paused) return a.paused ? 1 : -1;
        return b.videoWidth * b.videoHeight - a.videoWidth * a.videoHeight;
      });
      const video = videos[0];
      const width = video.videoWidth;
      const height = video.videoHeight;
      const currentTime = Number.isFinite(video.currentTime) ? video.currentTime : 0;
      const src = video.currentSrc || video.src || "";
      const canvas = document.createElement("canvas");
      canvas.width = width;
      canvas.height = height;
      const ctx = canvas.getContext("2d");
      if (!ctx) return { ok: false, tainted: true, currentTime, src, width, height };

      try {
        ctx.drawImage(video, 0, 0, width, height);
        const f = String(fmt || "png").toLowerCase();
        const mime =
          f === "jpg" || f === "jpeg" ? "image/jpeg" : f === "webp" ? "image/webp" : "image/png";
        const dataUrl = canvas.toDataURL(mime, 0.92);
        return {
          ok: true,
          dataUrl,
          format: mime === "image/jpeg" ? "jpg" : mime === "image/webp" ? "webp" : "png",
          width,
          height,
          currentTime,
          title: document.title || "frame",
        };
      } catch (err) {
        return {
          ok: false,
          tainted: true,
          currentTime,
          src,
          width,
          height,
          error: err && err.name ? err.name : "SecurityError",
        };
      }
    },
  });

  const frameResults = (results || []).map((r) => r && r.result).filter(Boolean);
  const okResult = frameResults.find((r) => r.ok);
  if (okResult) return okResult;
  const taintedResult = frameResults.find((r) => r.tainted);
  if (taintedResult) return taintedResult;
  return { ok: false, noVideo: true, error: "Nenhum vídeo reproduzível encontrado nesta aba." };
}

async function getCookiesForUrls(urls) {
  const uniqueUrls = Array.from(
    new Set((Array.isArray(urls) ? urls : []).filter((u) => typeof u === "string" && /^https?:\/\//i.test(u)))
  ).slice(0, 4);

  const seen = new Set();
  const cookies = [];
  for (const url of uniqueUrls) {
    try {
      const found = await chrome.cookies.getAll({ url });
      for (const c of found || []) {
        const key = `${c.domain}|${c.path}|${c.name}`;
        if (seen.has(key)) continue;
        seen.add(key);
        cookies.push({
          domain: c.domain,
          path: c.path,
          secure: Boolean(c.secure),
          expirationDate: c.expirationDate || 0,
          name: c.name,
          value: c.value,
        });
      }
    } catch {
      // Ignore cookie errors for restricted URLs
    }
  }
  return cookies;
}

const NATIVE_HOST_NAME = "com.captur.host";
const SERVER_URL = "http://127.0.0.1:9847";
let ensureServerInflight = null;

function sendNative(payload) {
  return new Promise((resolve) => {
    try {
      chrome.runtime.sendNativeMessage(NATIVE_HOST_NAME, payload, (resp) => {
        if (chrome.runtime.lastError) {
          resolve({ ok: false, error: chrome.runtime.lastError.message });
        } else {
          resolve(resp || { ok: false, error: "Resposta vazia do host nativo." });
        }
      });
    } catch (err) {
      resolve({ ok: false, error: err && err.message ? err.message : "Erro ao chamar host nativo." });
    }
  });
}

function ensureServerOnDemand() {
  if (!ensureServerInflight) {
    ensureServerInflight = sendNative({
      action: "ensure_server",
      port: 9847,
      idle_timeout: 600,
    }).finally(() => {
      ensureServerInflight = null;
    });
  }
  return ensureServerInflight;
}

const OFFSCREEN_URL = "offscreen/offscreen.html";

async function hasOffscreenDocument() {
  if (typeof chrome.runtime.getContexts === "function") {
    try {
      const contexts = await chrome.runtime.getContexts({
        contextTypes: ["OFFSCREEN_DOCUMENT"],
        documentUrls: [chrome.runtime.getURL(OFFSCREEN_URL)],
      });
      return contexts.length > 0;
    } catch {
      // fall through
    }
  }
  if (chrome.offscreen && typeof chrome.offscreen.hasDocument === "function") {
    try {
      return await chrome.offscreen.hasDocument();
    } catch {
      return false;
    }
  }
  return false;
}

async function ensureOffscreenDocument() {
  if (await hasOffscreenDocument()) return;
  await chrome.offscreen.createDocument({
    url: OFFSCREEN_URL,
    reasons: ["USER_MEDIA", "DISPLAY_MEDIA", "AUDIO_PLAYBACK"],
    justification: "Gravação de tela/aba com áudio em segundo plano no Captur.",
  });
}

async function closeOffscreenDocument() {
  if (!(await hasOffscreenDocument())) return;
  try {
    await chrome.offscreen.closeDocument();
  } catch {
    // ignore
  }
}

async function isServerHealthy() {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 1200);
  try {
    const resp = await fetch(`${SERVER_URL}/api/health`, { signal: controller.signal });
    return resp.ok;
  } catch {
    return false;
  } finally {
    clearTimeout(timer);
  }
}

function chooseDesktopMediaAsync(sources, tab) {
  return new Promise((resolve) => {
    const cb = (streamId, options) => {
      resolve({
        streamId: streamId || "",
        canRequestAudioTrack:
          options && typeof options.canRequestAudioTrack === "boolean"
            ? options.canRequestAudioTrack
            : true,
      });
    };
    if (tab && typeof tab.id === "number") {
      chrome.desktopCapture.chooseDesktopMedia(sources, tab, cb);
    } else {
      chrome.desktopCapture.chooseDesktopMedia(sources, cb);
    }
  });
}

function getTabStreamIdAsync(tabId) {
  return new Promise((resolve, reject) => {
    chrome.tabCapture.getMediaStreamId({ targetTabId: tabId }, (streamId) => {
      if (chrome.runtime.lastError || !streamId) {
        reject(new Error((chrome.runtime.lastError && chrome.runtime.lastError.message) || "Falha ao capturar aba."));
      } else {
        resolve(streamId);
      }
    });
  });
}

async function handleStartRecording(opts = {}) {
  const cur = await getRecordingState();
  if (cur && cur.active) {
    return { ok: false, error: "Já existe uma gravação em andamento." };
  }

  const [activeTab] = await chrome.tabs.query({ active: true, currentWindow: true });
  const sourceMode = opts.sourceMode === "current_tab" ? "current_tab" : "picker";
  const includeSystemAudio = opts.includeSystemAudio !== false;
  const includeMic = Boolean(opts.includeMic);
  const format = opts.format === "webm" ? "webm" : "mp4";
  const resolution = String(opts.resolution || "native");
  const fps = Number(opts.fps) === 60 ? 60 : 30;
  const title =
    String(opts.title || "").trim() ||
    (activeTab && activeTab.title ? `Gravacao - ${activeTab.title}` : "") ||
    `Gravacao_${new Date().toISOString().slice(0, 19).replace(/[T:]/g, "-")}`;

  let streamId = "";
  let canRequestAudioTrack = includeSystemAudio;

  if (sourceMode === "current_tab") {
    if (!activeTab || typeof activeTab.id !== "number") {
      return { ok: false, error: "Nenhuma aba ativa disponível para gravação." };
    }
    try {
      streamId = await getTabStreamIdAsync(activeTab.id);
    } catch (err) {
      return { ok: false, error: err.message };
    }
  } else {
    const sources = includeSystemAudio
      ? ["screen", "window", "tab", "audio"]
      : ["screen", "window", "tab"];
    const picked = await chooseDesktopMediaAsync(sources, activeTab);
    if (!picked.streamId) {
      return { ok: false, cancelled: true };
    }
    streamId = picked.streamId;
    canRequestAudioTrack = includeSystemAudio && picked.canRequestAudioTrack;
  }

  let serverOnline = await isServerHealthy();
  if (!serverOnline) {
    const wake = await ensureServerOnDemand();
    if (wake && wake.ok) {
      serverOnline = await isServerHealthy();
    }
  }

  let recordingId = "";
  if (serverOnline) {
    try {
      const resp = await fetch(`${SERVER_URL}/api/recordings/start`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Captur-Client": "extension",
        },
        body: JSON.stringify({
          title,
          format,
          has_audio: Boolean(canRequestAudioTrack || includeMic),
        }),
      });
      const data = await resp.json().catch(() => ({}));
      if (resp.ok && data.ok && data.recording_id) {
        recordingId = data.recording_id;
      } else {
        serverOnline = false;
      }
    } catch {
      serverOnline = false;
    }
  }

  try {
    await ensureOffscreenDocument();
    const res = await chrome.runtime.sendMessage({
      target: "offscreen",
      type: "OFFSCREEN_START_RECORDING",
      options: {
        streamId,
        sourceMode,
        includeSystemAudio,
        canRequestAudioTrack,
        includeMic,
        resolution,
        fps,
        format,
        title,
        serverOnline,
        recordingId,
      },
    });
    if (!res || !res.ok) {
      if (recordingId) {
        fetch(`${SERVER_URL}/api/recordings/${recordingId}`, {
          method: "DELETE",
          headers: { "X-Captur-Client": "extension" },
        }).catch(() => {});
      }
      await closeOffscreenDocument();
      return { ok: false, error: (res && res.error) || "Não foi possível iniciar a gravação." };
    }
    await setRecordingState(res.state);
    return { ok: true, state: res.state, warning: res.warning || "" };
  } catch (err) {
    if (recordingId) {
      fetch(`${SERVER_URL}/api/recordings/${recordingId}`, {
        method: "DELETE",
        headers: { "X-Captur-Client": "extension" },
      }).catch(() => {});
    }
    await closeOffscreenDocument();
    return { ok: false, error: (err && err.message) || "Erro ao iniciar gravador em segundo plano." };
  }
}

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  if (!message || typeof message !== "object") return false;
  if (message.target === "offscreen") return false;

  if (message.from === "offscreen") {
    if (message.type === "RECORDING_STATE_CHANGED" && message.state) {
      setRecordingState(message.state);
      return false;
    }
    if (message.type === "RECORDING_FINISHED_DIRECT" && message.url) {
      chrome.downloads.download(
        {
          url: message.url,
          filename: message.filename || "Captur_gravacao.webm",
          saveAs: false,
        },
        () => {
          setRecordingState({ active: false, status: "idle" });
          closeOffscreenDocument();
        }
      );
      return false;
    }
    if (
      message.type === "RECORDING_FINISHED_SERVER" ||
      message.type === "RECORDING_CANCELLED" ||
      message.type === "RECORDING_ERROR"
    ) {
      setRecordingState({
        active: false,
        status: "idle",
        lastError: message.error || "",
        lastJobId: message.job_id || "",
      });
      closeOffscreenDocument();
      return false;
    }
    return false;
  }

  if (message.type === "GET_RECORDING_STATE") {
    (async () => {
      const stored = await getRecordingState();
      if (stored && stored.active) {
        if (await hasOffscreenDocument()) {
          try {
            const live = await chrome.runtime.sendMessage({
              target: "offscreen",
              type: "OFFSCREEN_GET_STATE",
            });
            if (live && live.ok && live.state) {
              await setRecordingState(live.state);
              sendResponse({ ok: true, state: live.state });
              return;
            }
          } catch {
            // fall through to self-heal
          }
        }
        const cleared = { active: false, status: "idle" };
        await setRecordingState(cleared);
        sendResponse({ ok: true, state: cleared });
        return;
      }
      sendResponse({ ok: true, state: stored });
    })();
    return true;
  }

  if (message.type === "START_RECORDING") {
    handleStartRecording(message.options || {}).then((res) => sendResponse(res));
    return true;
  }

  if (message.type === "PAUSE_RECORDING") {
    chrome.runtime
      .sendMessage({ target: "offscreen", type: "OFFSCREEN_PAUSE_RECORDING" })
      .then((res) => {
        if (res && res.ok && res.state) setRecordingState(res.state);
        sendResponse(res || { ok: false });
      })
      .catch((err) => sendResponse({ ok: false, error: err.message }));
    return true;
  }

  if (message.type === "RESUME_RECORDING") {
    chrome.runtime
      .sendMessage({ target: "offscreen", type: "OFFSCREEN_RESUME_RECORDING" })
      .then((res) => {
        if (res && res.ok && res.state) setRecordingState(res.state);
        sendResponse(res || { ok: false });
      })
      .catch((err) => sendResponse({ ok: false, error: err.message }));
    return true;
  }

  if (message.type === "STOP_RECORDING") {
    chrome.runtime
      .sendMessage({ target: "offscreen", type: "OFFSCREEN_STOP_RECORDING" })
      .then((res) => sendResponse(res || { ok: false }))
      .catch((err) => sendResponse({ ok: false, error: err.message }));
    return true;
  }

  if (message.type === "CANCEL_RECORDING") {
    chrome.runtime
      .sendMessage({ target: "offscreen", type: "OFFSCREEN_CANCEL_RECORDING" })
      .then((res) => sendResponse(res || { ok: false }))
      .catch((err) => sendResponse({ ok: false, error: err.message }));
    return true;
  }

  if (message.type === "ENSURE_SERVER") {
    ensureServerOnDemand().then((res) => sendResponse(res));
    return true;
  }

  if (message.type === "STOP_SERVER") {
    sendNative({ action: "shutdown_server", port: 9847 }).then((res) => sendResponse(res));
    return true;
  }

  if (message.type === "GET_TAB_MEDIA") {
    getTabMedia(message.tabId).then((items) => {
      sendResponse({ ok: true, items });
    });
    return true;
  }

  if (message.type === "GET_TAB_SUBTITLES") {
    getTabSubtitles(message.tabId).then((items) => {
      sendResponse({ ok: true, items });
    });
    return true;
  }

  if (message.type === "SCAN_ALL_FRAMES") {
    scanAllFrames(message.tabId)
      .then((data) => sendResponse(data))
      .catch((err) => sendResponse({ ok: false, error: err.message }));
    return true;
  }

  if (message.type === "CAPTURE_FRAME_ALL_FRAMES") {
    captureFrameAllFrames(message.tabId, message.format)
      .then((data) => sendResponse(data))
      .catch((err) => sendResponse({ ok: false, error: err.message }));
    return true;
  }

  if (message.type === "GET_COOKIES_FOR_URLS") {
    getCookiesForUrls(message.urls)
      .then((cookies) => sendResponse({ ok: true, cookies }))
      .catch(() => sendResponse({ ok: true, cookies: [] }));
    return true;
  }

  if (message.type === "START_SERVER_DOWNLOAD") {
    (async () => {
      try {
        const cookieUrls = Array.isArray(message.cookieUrls) ? message.cookieUrls : [];
        const cookies = await getCookiesForUrls(cookieUrls);
        const body = {
          ...(message.payload || {}),
          cookies: cookies.length ? cookies : undefined,
        };
        const resp = await fetch(`${SERVER_URL}/api/download`, {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-Captur-Client": "extension",
          },
          body: JSON.stringify(body),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || data.ok === false) {
          sendResponse({ ok: false, error: data.error || `Erro HTTP ${resp.status}` });
          return;
        }
        sendResponse({ ok: true, data });
      } catch (err) {
        sendResponse({
          ok: false,
          error: (err && err.message) || "Falha ao enviar download para o servidor local.",
        });
      }
    })();
    return true;
  }

  if (message.type === "DOWNLOAD_DIRECT") {
    const opts = {
      url: message.url,
      saveAs: Boolean(message.saveAs),
    };
    if (message.filename) {
      opts.filename = message.filename;
    }
    chrome.downloads.download(opts, (downloadId) => {
      if (chrome.runtime.lastError) {
        sendResponse({ ok: false, error: chrome.runtime.lastError.message });
      } else {
        sendResponse({ ok: true, downloadId });
      }
    });
    return true;
  }

  return false;
});
