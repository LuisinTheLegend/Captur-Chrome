/* Captur Content Script: scans HTML5 media elements and captures video frames */

(() => {
  if (window.__capturContentLoaded) return;
  window.__capturContentLoaded = true;

  function getMetaContent(selectors) {
    for (const sel of selectors) {
      const el = document.querySelector(sel);
      if (el) {
        const val = el.getAttribute("content") || el.getAttribute("href");
        if (val && val.trim()) return val.trim();
      }
    }
    return "";
  }

  function scanPage() {
    const mediaElements = Array.from(document.querySelectorAll("video, audio"));
    const items = [];

    mediaElements.forEach((el, index) => {
      const tag = el.tagName.toLowerCase();
      const sources = [];
      const current = el.currentSrc || el.getAttribute("src") || "";
      if (current) sources.push(current);

      el.querySelectorAll("source").forEach((srcEl) => {
        const s = srcEl.getAttribute("src");
        if (s && !sources.includes(s)) sources.push(s);
      });

      const resolvedSources = sources
        .map((s) => {
          try {
            return new URL(s, location.href).href;
          } catch {
            return s;
          }
        })
        .filter(Boolean);

      const primarySrc = resolvedSources[0] || "";
      const isBlob = primarySrc.startsWith("blob:");
      const width = tag === "video" ? el.videoWidth || 0 : 0;
      const height = tag === "video" ? el.videoHeight || 0 : 0;

      // Skip hidden empty placeholders
      if (!primarySrc && width === 0 && height === 0) return;

      let poster = "";
      if (tag === "video" && el.poster) {
        try {
          poster = new URL(el.poster, location.href).href;
        } catch {
          poster = el.poster;
        }
      }

      items.push({
        index,
        tag,
        src: primarySrc,
        sources: resolvedSources,
        isBlob,
        poster,
        duration: Number.isFinite(el.duration) ? el.duration : null,
        currentTime: Number.isFinite(el.currentTime) ? el.currentTime : 0,
        width,
        height,
        paused: Boolean(el.paused),
        readyState: el.readyState || 0,
      });
    });

    const title =
      getMetaContent(['meta[property="og:title"]', 'meta[name="twitter:title"]']) ||
      document.title ||
      "Mídia da página";

    const ogImage = getMetaContent([
      'meta[property="og:image"]',
      'meta[name="twitter:image"]',
      'meta[property="og:image:url"]',
    ]);

    const ogVideo = getMetaContent([
      'meta[property="og:video:secure_url"]',
      'meta[property="og:video"]',
      'meta[property="og:video:url"]',
    ]);

    return {
      ok: true,
      pageUrl: location.href,
      title,
      ogImage,
      ogVideo,
      media: items,
    };
  }

  function pickTargetVideo(preferredIndex) {
    const videos = Array.from(document.querySelectorAll("video"));
    if (
      typeof preferredIndex === "number" &&
      videos[preferredIndex] &&
      videos[preferredIndex].readyState >= 2 &&
      videos[preferredIndex].videoWidth > 0
    ) {
      return videos[preferredIndex];
    }

    const ready = videos.filter((v) => v.readyState >= 2 && v.videoWidth > 0 && v.videoHeight > 0);
    if (!ready.length) return null;

    // Prefer actively playing video, then largest rendered area
    ready.sort((a, b) => {
      if (a.paused !== b.paused) return a.paused ? 1 : -1;
      return b.videoWidth * b.videoHeight - a.videoWidth * a.videoHeight;
    });
    return ready[0];
  }

  function captureFrame(options = {}) {
    const format = (options.format || "png").toLowerCase();
    const video = pickTargetVideo(options.videoIndex);

    if (!video) {
      return {
        ok: false,
        noVideo: true,
        error: "Nenhum vídeo reproduzível encontrado nesta aba.",
      };
    }

    const width = video.videoWidth;
    const height = video.videoHeight;
    const currentTime = Number.isFinite(video.currentTime) ? video.currentTime : 0;
    const src = video.currentSrc || video.src || "";

    const canvas = document.createElement("canvas");
    canvas.width = width;
    canvas.height = height;
    const ctx = canvas.getContext("2d");
    if (!ctx) {
      return { ok: false, tainted: true, currentTime, src, width, height };
    }

    try {
      ctx.drawImage(video, 0, 0, width, height);
      const mime =
        format === "jpg" || format === "jpeg"
          ? "image/jpeg"
          : format === "webp"
            ? "image/webp"
            : "image/png";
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
  }

  chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
    if (!message || typeof message !== "object") return false;
    if (message.type === "SCAN_PAGE") {
      sendResponse(scanPage());
      return false;
    }
    if (message.type === "CAPTURE_FRAME") {
      sendResponse(captureFrame(message));
      return false;
    }
    return false;
  });
})();
