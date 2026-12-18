// Streaming LAN Cast: media sniffer.
// Watches the network for HLS/DASH/direct-video sources so the popup can cast streams from
// sites streamlink can't resolve from the page URL. Captures the request headers the browser
// used (Referer/Origin/User-Agent/Cookie) so the helper can replay them.
// Gated behind the OPTIONAL webRequest + <all_urls> permission (enabled from the popup).

// In Chrome the background is a service worker (no <script> tags), so the polyfill is loaded here
// for browser.* and promise-returning onMessage. In Firefox it is an event page and the polyfill is
// already loaded via the manifest's background.scripts, so importScripts is absent and this is skipped.
if (typeof importScripts === "function") importScripts("browser-polyfill.js", "picker.js");

// Headers the sniffer captures to replay. Keep in sync with the helper's _REPLAY_HEADERS
// (helper/streaming-lan-cast-helper.py). That set is the security boundary; this must be a subset.
const WANT = ["referer", "origin", "user-agent", "cookie"];

const perTab = new Map();    // tabId -> Map(url -> {url, type, headers, ts, pageUrl})
const tabUrl = new Map();    // tabId -> canonical page URL (with ?v=<id> on YouTube)
const spaLadderTimer = new Map(); // tabId -> debounce timer for SPA route ladder scan

function extractYouTubeId(u) {
  if (!u || typeof u !== "string") return "";
  try {
    const p = new URL(u);
    const h = p.hostname.toLowerCase();
    if (/(?:^|\.)youtu\.be$/.test(h)) {
      const seg = p.pathname.replace(/^\/+/, "").split("/")[0];
      return /^[A-Za-z0-9_-]+$/.test(seg) ? seg : "";
    }
    if (/(?:^|\.)youtube(?:-nocookie)?\.com$/.test(h)) {
      if (p.pathname === "/watch" || p.pathname === "/watch/") {
        const v = p.searchParams.get("v") || "";
        return /^[A-Za-z0-9_-]+$/.test(v) ? v : "";
      }
      const m = p.pathname.match(/^\/(?:shorts|live|embed)\/([A-Za-z0-9_-]+)(?:\/|$)/);
      if (m) return m[1];
    }
  } catch {}
  return "";
}

function canonicalPageKey(u) {
  if (!u || typeof u !== "string") return "";
  try {
    const p = new URL(u);
    if (p.protocol !== "http:" && p.protocol !== "https:") return "";
    const ytId = extractYouTubeId(u);
    if (ytId) return `https://www.youtube.com/watch?v=${ytId}`;
    const path = p.pathname.replace(/\/+$/, "") || "/";
    return `${p.protocol}//${p.hostname.toLowerCase()}${p.port ? ":" + p.port : ""}${path}`;
  } catch {
    return "";
  }
}

function normalizePageUrl(u) {
  return canonicalPageKey(u);
}
const hdrStash = new Map();  // requestId -> {Referer, Origin, User-Agent, Cookie}
const dirTab = new Map();    // stream directory -> owning tabId, learned from tab-attributed requests
const orphanSrc = [];        // sources seen with no tabId (Worker context), held until their tab is known
let installed = false;
let activeTabId = -1;        // the focused tab; quality precompute is limited to it (avoid scanning background tabs)

// The popup computes the quality list on open (read the page's inlined ladder + ask the helper). To make
// it appear instantly (like the already-warm device list) precompute it here in the background as the
// user watches, and hand the popup the cached answer. Keyed by tab; dropped on navigation / tab close.
const qualCache = new Map(); // tabId -> {qualities, matrix, ts}
// Which of a tab's sniffed playlists is the recording of the broadcast it plays, resolved here while
// the page runs so a cast can offer to jump back through it without a wait at cast time.
const recCache = new Map();  // tabId -> {rec, ts}
const recLast = new Map();   // tabId -> last resolve time (a running stream keeps minting playlists)
const qualTimer = new Map(); // tabId -> debounce timer id
const qualLast = new Map();  // tabId -> last precompute time (rate-limit a busy live stream)
// Loopback control server + auth header (mirrors constants.js, which the popup loads; keep in sync).
const HELPER_CTRL = "http://127.0.0.1:9988";
const HELPER_TOKEN_HEADER = "X-LanCast-Token";

// The MV3 background is a non-persistent event page: it's suspended when idle, dropping perTab.
// Mirror detected sources into storage.session so the popup can still read them after a suspend
// (and a cast doesn't silently replay without the captured Cookie). storage.session is in-memory,
// extension-scoped, survives event-page suspension, and is cleared on browser restart.
async function persistTab(tabId) {
  try {
    const cur = (await browser.storage.session.get("sniffed")).sniffed || {};
    const m = perTab.get(tabId);
    if (m && m.size) cur[tabId] = [...m.values()];
    else delete cur[tabId];
    await browser.storage.session.set({ sniffed: cur });
  } catch {}
}
async function rehydrate() {
  try {
    const sniffed = (await browser.storage.session.get("sniffed")).sniffed || {};
    for (const [tabId, arr] of Object.entries(sniffed)) {
      const m = new Map();
      for (const s of arr) m.set(s.url.split("?")[0], s);   // same query-less key as record()
      perTab.set(Number(tabId), m);
    }
  } catch {}
}

// ---- detected videos, kept past the tab ----
// Every page whose streams were detected is kept (newest first, LIB_MAX pages) so the popup or side
// panel can cast it later without going back to the tab, even after the tab moved on or closed.
// Kept in storage.session: in memory for this browser session only, never on disk, because the
// sources carry the page's request headers (Cookie, Referer). Signed media URLs expire, so an old
// entry may no longer cast; the list shows each one's age.
const LIB_MAX = 30;
const libWriteAt = new Map();          // page -> when it was last written (live streams refresh constantly)

function normPageUrl(u) {
  if (!u) return "";
  const ck = canonicalPageKey(u);
  if (ck) return ck;
  return String(u).split("?")[0].split("#")[0].replace(/\/+$/, "");
}

function siteOfPage(u) {
  try { return new URL(u).hostname.replace(/^www\./, ""); } catch { return ""; }
}

function inferResBadgeBg(h, w, url) {
  h = Number(h) || 0; w = Number(w) || 0;
  if (h >= 3840 || w >= 7000) return "8K";
  if (h >= 3000 || w >= 5500) return "6K";
  if (h >= 2500 || w >= 4800) return "5K";
  if (h >= 2000 || w >= 3500) return "4K";
  if (h >= 1400 || w >= 2400) return "2K";
  if (h >= 1000 || w >= 1800) return "1080p";
  if (h >= 700 || w >= 1200) return "720p";
  if (h >= 450) return "480p";
  if (h > 0) return `${h}p`;
  if (url) {
    const clean = String(url).split("?")[0];
    const fn = clean.split("/").pop() || clean;
    for (const target of [fn, clean]) {
      const m = target.match(/(?:[_\W]|^)(8k|6k|5k|4k|2k|uhd|fhd|hd|sd|4320p?|3160p?|2880p?|2160p?|2048p?|1440p?|1080p?|720p?|480p?|360p?|240p?)(?:[_\W]|$)/i);
      if (m) {
        const k = m[1].toUpperCase();
        if (k === "8K" || k.startsWith("4320")) return "8K";
        if (k === "6K" || k.startsWith("3160")) return "6K";
        if (k === "5K" || k.startsWith("2880")) return "5K";
        if (k === "4K" || k === "UHD" || k.startsWith("2160") || k.startsWith("2048")) return "4K";
        if (k === "2K" || k === "QHD" || k.startsWith("1440")) return "2K";
        if (k === "FHD" || k.startsWith("1080")) return "1080p";
        if (k === "HD" || k.startsWith("720")) return "720p";
        if (k === "SD" || k.startsWith("480")) return "480p";
        if (k.startsWith("360")) return "360p";
        if (k.startsWith("240")) return "240p";
      }
      const dm = target.match(/(?:[_\W]|^)(\d{3,4})x(\d{3,4})(?:[_\W]|$)/i);
      if (dm) {
        const minH = Math.min(parseInt(dm[1], 10), parseInt(dm[2], 10));
        const maxW = Math.max(parseInt(dm[1], 10), parseInt(dm[2], 10));
        if (minH >= 3840 || maxW >= 7000) return "8K";
        if (minH >= 3000 || maxW >= 5500) return "6K";
        if (minH >= 2500 || maxW >= 4800) return "5K";
        if (minH >= 2000 || maxW >= 3500) return "4K";
        if (minH >= 1400 || maxW >= 2400) return "2K";
        if (minH >= 1000 || maxW >= 1800) return "1080p";
        if (minH >= 700 || maxW >= 1200) return "720p";
        if (minH >= 450) return "480p";
      }
    }
  }
  return "";
}

async function readTabVideoMeta(tabId) {
  if (!browser.scripting || !browser.scripting.executeScript || tabId < 0) return null;
  try {
    const res = await browser.scripting.executeScript({
      target: { tabId },
      func: () => {
        let bestDur = 0, bestW = 0, bestH = 0, currentSrc = "";
        for (const v of document.querySelectorAll("video")) {
          const d = Number(v.duration);
          if (d && isFinite(d) && d > bestDur) { bestDur = d; currentSrc = v.currentSrc || ""; }
          if (v.videoHeight > bestH) {
            bestH = v.videoHeight;
            bestW = v.videoWidth;
          }
        }
        if (!bestDur) {
          for (const m of document.querySelectorAll('meta[property*="duration"], meta[name*="duration"]')) {
            const val = parseFloat(m.content);
            if (val && isFinite(val) && val > bestDur) bestDur = val;
          }
        }
        if (!bestDur) {
          for (const s of document.querySelectorAll('script[type="application/ld+json"]')) {
            try {
              const j = JSON.parse(s.textContent);
              const items = Array.isArray(j) ? j : [j];
              for (const it of items) {
                const durStr = it.duration || (it.video && it.video.duration);
                if (typeof durStr === "string") {
                  const m = durStr.match(/PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?/i);
                  if (m) {
                    const sec = (parseInt(m[1] || 0, 10) * 3600) + (parseInt(m[2] || 0, 10) * 60) + parseInt(m[3] || 0, 10);
                    if (sec > bestDur) bestDur = sec;
                  }
                }
              }
            } catch {}
          }
        }
        return { duration: bestDur, videoWidth: bestW, videoHeight: bestH, currentSrc };
      }
    });
    return res && res[0] && res[0].result ? res[0].result : null;
  } catch {
    return null;
  }
}

function qualityRankBg(str) {
  const s = String(str || "").toLowerCase();
  if (/(?:[_\W]|^)(?:8k|4320p?)(?:[_\W]|$)/.test(s) || s.startsWith("8k") || s.includes("4320")) return 4320;
  if (/(?:[_\W]|^)(?:6k|3160p?|3200p?)(?:[_\W]|$)/.test(s) || s.startsWith("6k") || s.includes("3160") || s.includes("3200")) return 3160;
  if (/(?:[_\W]|^)(?:5k|2880p?)(?:[_\W]|$)/.test(s) || s.startsWith("5k") || s.includes("2880")) return 2880;
  if (/(?:[_\W]|^)(?:4k|2160p?|uhd)(?:[_\W]|$)/.test(s) || s.startsWith("4k") || s.includes("2160") || s === "uhd") return 2160;
  if (/(?:[_\W]|^)(?:2k|1440p?|qhd)(?:[_\W]|$)/.test(s) || s.startsWith("2k") || s.includes("1440") || s === "qhd") return 1440;
  if (/(?:[_\W]|^)(?:1080p?|fhd)(?:[_\W]|$)/.test(s) || s.startsWith("1080") || s === "fhd") return 1080;
  if (/(?:[_\W]|^)(?:720p?|hd)(?:[_\W]|$)/.test(s) || s.startsWith("720") || s === "hd") return 720;
  if (/(?:[_\W]|^)480p?(?:[_\W]|$)/.test(s) || s.startsWith("480") || s === "sd") return 480;
  if (/(?:[_\W]|^)360p?(?:[_\W]|$)/.test(s) || s.startsWith("360")) return 360;
  if (/(?:[_\W]|^)240p?(?:[_\W]|$)/.test(s) || s.startsWith("240")) return 240;
  const m = s.match(/(\d{3,4})p?/);
  return m ? parseInt(m[1], 10) : 0;
}

const DEFAULT_PREF_ORDER_BG = ["6K", "5K", "4K", "1080p", "720p", "8K", "1440p", "480p", "360p", "240p"];

function normalizeQualityTagBg(str) {
  const s = String(str || "").trim().toLowerCase();
  if (/(?:[_\W]|^)(?:8k|4320p?)(?:[_\W]|$)/.test(s) || s.startsWith("8k") || s.includes("4320")) return "8K";
  if (/(?:[_\W]|^)(?:6k|3160p?|3200p?)(?:[_\W]|$)/.test(s) || s.startsWith("6k") || s.includes("3160") || s.includes("3200")) return "6K";
  if (/(?:[_\W]|^)(?:5k|2880p?)(?:[_\W]|$)/.test(s) || s.startsWith("5k") || s.includes("2880")) return "5K";
  if (/(?:[_\W]|^)(?:4k|2160p?|uhd)(?:[_\W]|$)/.test(s) || s.startsWith("4k") || s.includes("2160") || s === "uhd") return "4K";
  if (/(?:[_\W]|^)(?:2k|1440p?|qhd)(?:[_\W]|$)/.test(s) || s.startsWith("2k") || s.includes("1440") || s === "qhd") return "1440p";
  if (/(?:[_\W]|^)(?:1080p?|fhd)(?:[_\W]|$)/.test(s) || s.startsWith("1080") || s === "fhd") return "1080p";
  if (/(?:[_\W]|^)(?:720p?|hd)(?:[_\W]|$)/.test(s) || s.startsWith("720") || s === "hd") return "720p";
  if (/(?:[_\W]|^)480p?(?:[_\W]|$)/.test(s) || s.startsWith("480") || s === "sd") return "480p";
  if (/(?:[_\W]|^)360p?(?:[_\W]|$)/.test(s) || s.startsWith("360")) return "360p";
  if (/(?:[_\W]|^)240p?(?:[_\W]|$)/.test(s) || s.startsWith("240")) return "240p";
  const m = s.match(/(\d{3,4})p?/);
  return m ? `${m[1]}p` : (str ? String(str).trim() : "");
}

function parsePrefOrderBg(strOrArr) {
  if (Array.isArray(strOrArr)) return strOrArr.map(normalizeQualityTagBg).filter(Boolean);
  if (typeof strOrArr === "string" && strOrArr.trim()) {
    return strOrArr.split(/[,>|]/).map(s => normalizeQualityTagBg(s.trim())).filter(Boolean);
  }
  return DEFAULT_PREF_ORDER_BG;
}

async function getEffectiveQualityPreferencesBg(url) {
  try {
    const st = await browser.storage.local.get(["qualityPrefGlobal", "qualityPrefSites"]);
    const siteMap = st.qualityPrefSites || {};
    let siteOrder = null;
    if (url) {
      try {
        const host = new URL(url).hostname.toLowerCase().replace(/^www\./, "");
        if (siteMap[host]) siteOrder = siteMap[host];
        else {
          for (const k in siteMap) {
            if (host.endsWith("." + k) || host === k) { siteOrder = siteMap[k]; break; }
          }
        }
      } catch {}
    }
    if (siteOrder && siteOrder !== "global") {
      if (siteOrder === "6k_vr") return parsePrefOrderBg("6K, 5K, 4K, 1080p, 720p, 8K, 1440p, 480p, 360p, 240p");
      if (siteOrder === "max_res") return parsePrefOrderBg("8K, 6K, 5K, 4K, 1440p, 1080p, 720p, 480p, 360p, 240p");
      if (siteOrder === "1080p_first") return parsePrefOrderBg("1080p, 720p, 1440p, 4K, 480p, 6K, 5K, 8K, 360p, 240p");
      return parsePrefOrderBg(siteOrder);
    }
    if (st.qualityPrefGlobal) return parsePrefOrderBg(st.qualityPrefGlobal);
  } catch {}
  return DEFAULT_PREF_ORDER_BG;
}

function qualityScoreBg(str, prefOrder) {
  const norm = normalizeQualityTagBg(str);
  const order = prefOrder && prefOrder.length ? prefOrder : DEFAULT_PREF_ORDER_BG;
  const idx = order.indexOf(norm);
  if (idx !== -1) {
    return 1000000 - (idx * 10000);
  }
  return qualityRankBg(str);
}

// A list entry that holds the full video is not overwritten by what the same page shows later when
// that is only a preview, or far shorter (an ad, a hover clip, the link having run out).
function keepsFull(prev, page, next) {
  if (!prev || !prev.main || prev.trailerOnly || prev.page !== page) return false;
  return !!(next.trailerOnly || (prev.dur >= 180 && next.dur && next.dur < prev.dur * 0.5));
}

async function snapshotPage(tabId, force) {
  const m = perTab.get(tabId);
  if (!m || !m.size) return;
  let tab;
  try { tab = await browser.tabs.get(tabId); } catch { return; }
  const page = (tab.url || "").split("#")[0];
  if (!/^https?:/i.test(page)) return;
  const normP = normPageUrl(page);
  const now = Date.now();
  if (!force && now - (libWriteAt.get(normP) || 0) < 10000) return;
  libWriteAt.set(normP, now);
  try {
    const meta = await readTabVideoMeta(tabId).catch(() => null);
    const durFromTab = meta && meta.duration ? meta.duration : 0;
    const wFromTab = meta && meta.videoWidth ? meta.videoWidth : 0;
    const hFromTab = meta && meta.videoHeight ? meta.videoHeight : 0;

    const prefOrder = await getEffectiveQualityPreferencesBg(page);
    const lib = (await browser.storage.session.get("library")).library || [];
    let prev = null;
    const filteredLib = [];
    for (const e of lib) {
      const ytA = extractYouTubeId(e.page), ytB = extractYouTubeId(page);
      const sameYtConflict = !!(ytA && ytB && ytA !== ytB);
      const isSame = !sameYtConflict && ((normPageUrl(e.page) === normP) || (e.title && tab.title && e.title.trim() === tab.title.trim() && siteOfPage(e.page) === siteOfPage(page)));
      if (isSame) {
        if (!prev) prev = e;
        else {
          if (e.dur && (!prev.dur || e.dur > prev.dur)) prev.dur = e.dur;
          if (e.res && (!prev.res || qualityScoreBg(e.res, prefOrder) > qualityScoreBg(prev.res, prefOrder))) prev.res = e.res;
        }
      } else {
        filteredLib.push(e);
      }
    }

    const lr = await readPageLadderBg(tabId).catch(() => ({ ladder: {} }));
    const lad = usableLadder(lr);
    const pick = pickVideo({
      sources: mergePlayerSources([...m.values()].slice(-12), lr, page), ladder: lad, lr,
      pm: meta ? { d: durFromTab, currentSrc: meta.currentSrc } : null,
      score: (q) => qualityScoreBg(q, prefOrder),
    });
    const sources = pick.sources;
    const main = pick.url ? { url: pick.url, type: pick.type, headers: pick.headers } : null;
    const finalDur = pick.duration || (prev && prev.dur) || 0;

    // Compute best resolution badge matching user priority
    let finalRes = inferResBadgeBg(hFromTab, wFromTab, null);
    for (const s of sources) {
      const r = s.res || inferResBadgeBg(0, 0, s.url);
      if (r && (!finalRes || qualityScoreBg(r, prefOrder) > qualityScoreBg(finalRes, prefOrder))) {
        finalRes = r;
      }
    }
    if (main && main.url) {
      const mr = inferResBadgeBg(0, 0, main.url);
      if (mr && (!finalRes || qualityScoreBg(mr, prefOrder) > qualityScoreBg(finalRes, prefOrder))) finalRes = mr;
    }
    if (!finalRes && prev && prev.res) finalRes = prev.res;

    const finalSize = (prev && prev.size) || 0;

    const entry = {
      page,
      title: tab.title || (prev && prev.title) || page,
      tabId,
      ts: now,
      first: prev ? prev.first : now,
      sources,
      ladder: lad,
      dur: finalDur,
      res: finalRes,
      size: finalSize,
      kind: (prev && prev.kind) || "",
      durUrl: main ? main.url.split("?")[0] : "",
      main,
      trailerOnly: pick.trailerOnly
    };
    filteredLib.unshift(keepsFull(prev, page, entry) ? Object.assign({}, prev, { tabId, ts: now }) : entry);
    if (filteredLib.length > LIB_MAX) filteredLib.length = LIB_MAX;
    await browser.storage.session.set({ library: filteredLib });
    if (main && (!finalDur || !finalSize)) describeEntry(page, main);
  } catch {}
  queueRenew(tabId);
}

// Ask the helper for the entry's length (once per page and stream), so a trailer tells itself apart
// from the full video in the list.
const describing = new Set();
async function describeEntry(page, src) {
  const key = page + "|" + src.url.split("?")[0];
  if (describing.has(key)) return;
  describing.add(key);
  try {
    const hs = {};
    for (const k of ["Referer", "Origin", "User-Agent"]) { const v = pickHeaderCI(src.headers, k); if (v) hs[k] = v; }
    let token = "";
    try { token = (await browser.storage.local.get("token")).token || ""; } catch {}
    const headers = { "Content-Type": "application/x-www-form-urlencoded" };
    if (token) headers[HELPER_TOKEN_HEADER] = token;
    const r = await fetch(HELPER_CTRL + "/describe", { method: "POST", cache: "no-store", headers,
      body: "url=" + encodeURIComponent(src.url) + "&h=" + encodeURIComponent(JSON.stringify(hs)) });
    const j = await r.json().catch(() => null);
    if (!(j && j.ok)) return;
    const lib = (await browser.storage.session.get("library")).library || [];
    const normP = normPageUrl(page);
    const e = lib.find(x => normPageUrl(x.page) === normP);
    if (!e) return;
    if (j.duration && (!e.dur || j.duration > e.dur)) e.dur = j.duration;
    if (j.size && (!e.size || j.size > e.size)) e.size = j.size;
    if (j.res && (!e.res || qualityRankBg(j.res) > qualityRankBg(e.res))) e.res = j.res;
    if (j.kind && !e.kind) e.kind = j.kind;
    e.durUrl = src.url.split("?")[0];
    await browser.storage.session.set({ library: lib });
  } catch {} finally { describing.delete(key); }
}
async function libraryRetitle(tabId, title) {
  try {
    const lib = (await browser.storage.session.get("library")).library || [];
    let hit = false;
    for (const e of lib) if (e.tabId === tabId && title && e.title !== title) { e.title = title; hit = true; }
    if (hit) await browser.storage.session.set({ library: lib });
  } catch {}
}

function pickHeaders(list) {
  const h = {};
  for (const x of (list || [])) {
    if (WANT.includes(x.name.toLowerCase())) h[x.name] = x.value;
  }
  return h;
}
function ctOf(headers) {
  for (const h of (headers || [])) if (h.name.toLowerCase() === "content-type") return h.value || "";
  return "";
}
// classify ONLY manifests + standalone files; segments (.ts/.m4s, video/mp2t) are deliberately ignored.
function classify(url, ct) {
  const u = (url || "").toLowerCase();
  ct = (ct || "").toLowerCase();
  if (/\.m3u8(\?|#|$)/.test(u) || ct.includes("mpegurl")) return "hls";
  if (/\.mpd(\?|#|$)/.test(u) || ct.includes("dash+xml")) return "dash";
  // A direct media file: a container extension (mp4/m4v/mov/webm), even when the host serves it as
  // application/octet-stream or sends no type (common on direct-download hosts). Only a text/* type
  // rules it out (an HTML page at a .mp4 URL). Segments (.ts/.m4s, video/mp2t) have no container
  // extension, so they stay ignored.
  if (/\.(mp4|m4v|mov|webm)(\?|#|$)/.test(u) && !ct.startsWith("text/")) return notTheVideo(u) ? null : "file";
  return null;
}
// Files a page loads that are never the video to cast: a stream's init fragment (init-v1-a1.mp4, whose
// playlist the page fetched before detection started), and preview clips, thumbnails and sprites
// (faphouse's fh_heatmap_preview_*.mp4 is a 15 s clip over the progress bar). Matched on the file name.
const NOT_THE_VIDEO_RE = /(^|[_.-])(init|preview|previews|heatmap|thumb|thumbs|thumbnail|sprite|sprites|teaser|hover|poster)([_.-]|\d|$)/i;
function notTheVideo(u) {
  const name = (u.split(/[?#]/)[0].split("/").pop() || "");
  return NOT_THE_VIDEO_RE.test(name);
}
// Segment-level playlists whose filenames carry a rolling stream/segment id (live low-latency chunklists).
// A running stream keeps minting new ones, so their path-keys accumulate; without protecting the master
// they would push the one-shot multi-quality master out of the bounded buffer before the popup reads it.
// Both patterns match the FILENAME only (not the whole path), so a master under a numbered/track-named
// directory isn't mistaken for a chunklist; a conventional master filename is never an eviction victim.
const MASTER_NAME_RE = /(^|[_-])(master|index|playlist|manifest)\.m3u8$/i;
const SEGMENT_PLAYLIST_RE = /^chunklist|(^|[_-])(seg|segment|frag|part)[_-]?\d|[_-]\d+[_-](video|audio)[_-]/i;
function baseName(k) { return k.split("/").pop() || k; }
function record(tabId, src) {
  if (tabId < 0) return;
  if (src && !src.pageUrl) {
    const ref = pickHeaderCI(src.headers, "Referer");
    src.pageUrl = tabUrl.get(tabId) || normalizePageUrl(ref);
  }
  let m = perTab.get(tabId);
  if (!m) { m = new Map(); perTab.set(tabId, m); }
  // Key by URL without its query string: a low-latency playlist is re-fetched constantly with a changing
  // ?_HLS_msn=... , and keying by the full URL would let those refills evict the one-shot master playlist
  // (which the helper needs to read the stream's qualities and audio).
  const key = src.url.split("?")[0];
  const fresh = !m.has(key);                             // a genuinely new playlist, not a chunklist refresh
  if (!fresh) m.delete(key);                             // fetched again: it counts as recent from here
  m.set(key, src);
  while (m.size > 40) {                                  // bound memory
    let victim = null;
    for (const [k, s] of m) {                            // 1st choice: the oldest standalone file
      if (s.type === "file") { victim = k; break; }
    }
    if (victim == null) for (const k of m.keys()) {      // 2nd: oldest rolling chunklist that isn't a master
      const b = baseName(k);
      if (!MASTER_NAME_RE.test(b) && SEGMENT_PLAYLIST_RE.test(b)) { victim = k; break; }
    }
    if (victim == null) for (const [k, s] of m) {        // 3rd: oldest non-master playlist; a DASH manifest
      if (s.type !== "dash" && !MASTER_NAME_RE.test(baseName(k))) { victim = k; break; }   // is one too
    }
    m.delete(victim != null ? victim : m.keys().next().value);   // all masters -> drop oldest
  }
  persistTab(tabId);                                     // survive event-page suspension
  snapshotPage(tabId, fresh);                            // the detected-videos list keeps it past the tab
  // A newly-seen HLS playlist on the focused tab -> warm the quality list so the popup opens instantly.
  // A running live stream re-fetches its chunklists under the same query-less key (not "fresh"), so it
  // doesn't re-trigger this; only a genuinely new playlist (the master, a new rendition) does.
  if (fresh && (src.type === "hls" || src.type === "dash") && tabId === activeTabId) {
    scheduleQualPrecompute(tabId);
    resolveRecording(tabId);
  }
}

function pickHeaderCI(headers, name) {   // sniffed headers keep original casing; match case-insensitively
  if (!headers) return "";
  const ln = name.toLowerCase();
  for (const k in headers) if (k.toLowerCase() === ln) return headers[k];
  return "";
}

// Read the page's inlined {quality,url} rendition list from its MAIN world (the isolated world can't see
// inline <script> globals). Mirrors popup.js readPageLadder. Keep the injected scan in sync with it.
async function readPageLadderBg(tabId) {
  if (!(browser.scripting && browser.scripting.executeScript)) return { ladder: {} };
  try {
    const res = await browser.scripting.executeScript({
      target: { tabId },
      world: "MAIN",
      func: async () => {
        const out = {}, d = { htmlLen: 0, hits: 0, title: '', poster: '', duration: 0, mainUrl: '' };

        const parseLocalDur = (val) => {
          if (val == null) return 0;
          if (typeof val === "number") return (isFinite(val) && val > 0 && val < 1e7) ? val : 0;
          const str = String(val).trim();
          if (!str) return 0;
          if (/^\d+(?:\.\d+)?$/.test(str)) {
            const n = parseFloat(str);
            return (isFinite(n) && n > 0 && n < 1e7) ? n : 0;
          }
          const iso = str.match(/P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?/i);
          if (iso && (iso[1] || iso[2] || iso[3] || iso[4])) {
            const total = parseFloat(iso[1] || 0) * 86400 + parseFloat(iso[2] || 0) * 3600 + parseFloat(iso[3] || 0) * 60 + parseFloat(iso[4] || 0);
            return (total > 0 && total < 1e7) ? total : 0;
          }
          const clock = str.match(/^(?:(\d+):)?(\d{1,2}):(\d{2})$/);
          if (clock) {
            const ch = clock[1] ? parseInt(clock[1], 10) : 0;
            const cm = parseInt(clock[2], 10);
            const cs = parseInt(clock[3], 10);
            const total = ch * 3600 + cm * 60 + cs;
            return (total > 0 && total < 1e7) ? total : 0;
          }
          return 0;
        };

        let mainId = "";

        const assets = new Map();
        const playerUrls = [];
        const addPlayerUrl = (u) => {
          if (u && typeof u === "string" && /^https?:\/\//i.test(u) && !playerUrls.includes(u)) {
            playerUrls.push(u);
          }
        };
        const _SLUG_STOP = new Set([
          "video", "videos", "watch", "embed", "movie", "film", "original",
          "free", "porn", "full", "with", "from", "this", "that",
        ]);
        const slugWords = (location.pathname || "")
          .toLowerCase()
          .split(/[^a-z0-9]+/)
          .filter(w => w.length >= 4 && !_SLUG_STOP.has(w));
        const assetKeyOf = (cleanUrl) => {
          const uuidM = cleanUrl.match(/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/i);
          if (uuidM) return "uuid:" + uuidM[1].toLowerCase();
          let p = cleanUrl;
          try { p = new URL(cleanUrl).pathname; } catch { p = cleanUrl.split("?")[0]; }
          const codecTag = /(?:^|[._-])av1(?=[._-]|$)/i.test(p) ? ":av1" : "";
          p = p.toLowerCase()
            .replace(/\.(?:mp4|m3u8|webm|mpd|ts|m4s)$/i, "")
            .replace(/\.(?:av1|h264|hevc|vp9)$/i, "")
            .replace(/(?:^|[\/_-])(?:8k|6k|5k|4k|2k|uhd|fhd|hd|sd|4320p?|3160p?|3200p?|2880p?|2160p?|1440p?|1080p?|720p?|480p?|360p?|250p?|240p?|original|np|p)(?=$|[\/_-])/gi, "")
            .replace(/[\/_-]+$/g, "");
          return (p || cleanUrl.split("?")[0]) + codecTag;
        };

        const push = (q, u, isCan = false, isPlayer = false, isDownload = false) => {
          if (!u || typeof u !== "string") return;
          let clean = u.replace(/\\\/+/g, "/").replace(/\\"/g, "").replace(/&amp;/g, "&").trim();
          if (/^(?:blob|data|mediasource):/i.test(clean)) return;
          clean = clean.replace(/\/+$/, ""); // Strip trailing slash (e.g. porntrex /.../3297971.mp4/)
          if (!/\.(?:mp4|m3u8|webm|mpd)(?:\?|\/|$)/i.test(clean)) return;
          const uuidInClean = clean.match(/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/i);
          if (mainId && uuidInClean && uuidInClean[1] !== mainId) return;

          const isPreview = /(?:preview|trailer|teaser|sample|short|heatmap|\bfree_)/i.test(clean);
          const effPlayer = isPlayer && !isPreview;
          const isAv1 = /(?:^|[._-])av1(?=[._-]|$)/i.test(clean.split("?")[0]);
          const lowClean = clean.toLowerCase();
          const slugHit = slugWords.length > 0 && slugWords.some(w => lowClean.includes(w));

          const multiHeightMatches = clean.match(/\b(?:4320|3160|2880|2160|1440|1080|720|480|360|240)p?\b/gi) || [];
          const isMasterManifest = /\.(?:m3u8|mpd)(?:\?|$)/i.test(clean) && (
            multiHeightMatches.length > 1 ||
            /(?:master|playlist|index)\.(?:m3u8|mpd)/i.test(clean) ||
            (!q && multiHeightMatches.length === 0)
          );
          if (isMasterManifest) {
            if (!isPreview && (effPlayer || (!isAv1 && (slugHit || !slugWords.length)))) {
              addPlayerUrl(clean);
              if (!d.mainUrl || /(?:preview|trailer|teaser|sample|short|heatmap|\bfree_)/i.test(d.mainUrl)) {
                d.mainUrl = clean;
              }
            }
            return;
          }
          if (effPlayer) addPlayerUrl(clean);

          let h = null;
          if (typeof q === "number") h = q;
          else if (typeof q === "string" && !/^https?:\/\//i.test(q.trim())) {
            const s = q.trim().toLowerCase();
            if (s === "8k") h = 4320;
            else if (s === "6k") h = 3160;
            else if (s === "5k") h = 2880;
            else if (s === "4k" || s === "uhd") h = 2160;
            else if (s === "2k" || s === "qhd") h = 1440;
            else if (s === "fhd") h = 1080;
            else if (s === "hd") h = 720;
            else if (s === "sd") h = 480;
            else {
              const pm = s.match(/(\d{3,4})x(\d{3,4})/);
              if (pm) h = Math.min(parseInt(pm[1], 10), parseInt(pm[2], 10));
              else {
                const m = s.match(/(\d{3,4})p?\b/i);
                if (m) {
                  const candH = parseInt(m[1], 10);
                  if (candH >= 240 || /p$/i.test(m[0])) h = candH;
                }
              }
            }
          }
          if (!h || h < 240 || h > 4320) {
            const um = clean.match(/(?:[_\W]|^)(8k|6k|5k|4k|2k|uhd|fhd|hd|sd|4320p?|3160p?|2880p?|2160p?|1440p?|1080p?|720p?|480p?|360p?|240p?)(?:[_\W]|$)/i);
            if (um) {
              const k = um[1].toLowerCase();
              if (k === "8k" || k.startsWith("4320")) h = 4320;
              else if (k === "6k" || k.startsWith("3160")) h = 3160;
              else if (k === "5k" || k.startsWith("2880")) h = 2880;
              else if (k === "4k" || k === "uhd" || k.startsWith("2160")) h = 2160;
              else if (k === "2k" || k === "qhd" || k.startsWith("1440")) h = 1440;
              else if (k === "fhd" || k.startsWith("1080")) h = 1080;
              else if (k === "hd" || k.startsWith("720")) h = 720;
              else if (k === "sd" || k.startsWith("480")) h = 480;
              else if (k.startsWith("360")) h = 360;
              else if (k.startsWith("240")) h = 240;
            }
          }
          if (!h && /preview|trailer|sample|teaser/i.test(clean)) {
            const pm2 = clean.match(/preview_(\d+)p/i);
            if (pm2) h = parseInt(pm2[1], 10);
          }
          if (h && h >= 100 && h <= 4320) {
            d.hits++;
            const isSample = /_np_(?=[a-z0-9])/i.test(clean);
            const isFull = (/full/i.test(clean) || /_p_(?=[a-z0-9])/i.test(clean)) && !isPreview && !isSample;
            const beats = (cand, existing) => {
              if (!existing) return true;
              const exUrl = typeof existing === "string" ? existing : existing.url;
              const exPreview = typeof existing === "object" && "isPreview" in existing
                ? !!existing.isPreview
                : /(?:preview|trailer|teaser|sample|short|heatmap|\bfree_)/i.test(exUrl);
              const exPlayer = typeof existing === "object" && !!existing.isPlayer;
              const exDownload = typeof existing === "object" && !!existing.isDownload;
              const exFull = typeof existing === "object" ? !!existing.isFull : ((/full/i.test(exUrl) || /_p_(?=[a-z0-9])/i.test(exUrl)) && !exPreview && !/_np_(?=[a-z0-9])/i.test(exUrl));
              const exSample = /_np_(?=[a-z0-9])/i.test(exUrl);
              const exAv1 = /(?:^|[._-])av1(?=[._-]|$)/i.test(exUrl.split("?")[0]);
              if (!isPreview && exPreview) return true;
              if (isPreview && !exPreview) return false;
              if (effPlayer && !exPlayer) return true;
              if (!effPlayer && exPlayer) return false;
              if (!isDownload && exDownload) return true;
              if (isDownload && !exDownload) return false;
              if (!isSample && exSample) return true;
              if (isSample && !exSample) return false;
              if (isFull && !exFull) return true;
              if (exAv1 && !isAv1) return true;
              if (!exAv1 && isAv1) return false;
              return false;
            };
            if (beats(clean, out[h])) {
              out[h] = clean;
            }
            const aKey = assetKeyOf(clean);
            let grp = assets.get(aKey);
            if (!grp) {
              grp = { rungs: {}, rungMeta: {}, isPreview: false, isCanonical: false, isPlayer: false, isDownload: !!isDownload, hasNonAv1: false, matchesSlug: false };
              assets.set(aKey, grp);
            }
            if (isPreview) grp.isPreview = true;
            if (isCan) grp.isCanonical = true;
            if (effPlayer) grp.isPlayer = true;
            if (!isDownload) grp.isDownload = false;
            if (!isAv1) grp.hasNonAv1 = true;
            if (slugHit) grp.matchesSlug = true;
            if (beats(clean, grp.rungMeta[h])) {
              grp.rungs[h] = clean;
              grp.rungMeta[h] = { url: clean, isPlayer: effPlayer, isFull, isDownload, isPreview };
            }
          }
        };

        // 1. JSON-LD Schema
        for (const s of document.querySelectorAll('script[type="application/ld+json"]')) {
          try {
            const data = JSON.parse(s.textContent);
            const walk = (obj) => {
              if (!obj || typeof obj !== 'object') return;
              if (obj['@type'] === 'VideoObject') {
                if (obj.name && !d.title) d.title = String(obj.name).trim();
                if (obj.thumbnailUrl && !d.poster) d.poster = Array.isArray(obj.thumbnailUrl) ? obj.thumbnailUrl[0] : String(obj.thumbnailUrl).trim();
                if (obj.contentUrl && !d.mainUrl) d.mainUrl = String(obj.contentUrl).trim();
                if (obj.duration && !d.duration) d.duration = parseLocalDur(obj.duration);
                if (obj.contentUrl) {
                  let qH = obj.height ? parseInt(obj.height, 10) : null;
                  push(qH, String(obj.contentUrl));
                }
              }
              for (const k in obj) walk(obj[k]);
            };
            walk(data);
          } catch(e) {}
        }

        if (d.mainUrl) {
          const m = d.mainUrl.match(/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/i);
          if (m) mainId = m[1];
        }
        if (!mainId) {
          const pm = window.location.pathname.match(/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/i);
          if (pm) mainId = pm[1];
        }

        // 2. Custom Player Elements (<dl8-video>) & HTML5 <video><source>
        const dl8 = document.querySelector('dl8-video');
        if (dl8) {
          if (dl8.getAttribute('poster') && !d.poster) d.poster = dl8.getAttribute('poster');
          if (dl8.getAttribute('title') && !d.title) d.title = dl8.getAttribute('title');
          const dl8Src = dl8.getAttribute('src');
          if (dl8Src) push(null, dl8Src, false, true);
          for (const child of dl8.querySelectorAll('dl8-source, source')) {
            const cs = child.src || child.getAttribute('src');
            const cq = child.getAttribute('quality') || child.getAttribute('label') || child.getAttribute('res');
            if (cs) push(cq, cs, false, true);
          }
        }
        const hasLongVideo = Array.from(document.querySelectorAll('video')).some(v => isFinite(v.duration) && v.duration >= 60);
        for (const child of document.querySelectorAll('video source')) {
          const pv = child.closest('video');
          const vDur = pv && isFinite(pv.duration) && pv.duration > 0 ? pv.duration : 0;
          const shortCard = !!(pv && (pv.closest('a') || (hasLongVideo && vDur > 0 && vDur < 45)));
          const cs = child.src || child.getAttribute('src');
          const cq = child.getAttribute('quality') || child.getAttribute('label') || child.getAttribute('res');
          if (cs) push(cq, cs, false, !shortCard, false);
        }

        // 2b. Active JS Player instances (video.js, jwplayer)
        try {
          if (window.videojs && window.videojs.players && typeof window.videojs.players === "object") {
            for (const p of Object.values(window.videojs.players)) {
              if (!p) continue;
              try {
                const pd = typeof p.duration === "function" ? p.duration() : 0;
                if (isFinite(pd) && pd > 0 && pd < 1e7 && !d.duration) d.duration = pd;
              } catch {}
              const candSrcs = [];
              try {
                const cs = typeof p.currentSources === "function" ? p.currentSources() : null;
                if (Array.isArray(cs)) candSrcs.push(...cs);
              } catch {}
              try {
                const cur = typeof p.currentSrc === "function" ? p.currentSrc() : p.currentSrc;
                if (cur) candSrcs.push({ src: cur });
              } catch {}
              try {
                const rawS = typeof p.src === "function" ? p.src() : p.src;
                if (rawS) candSrcs.push(typeof rawS === "string" ? { src: rawS } : rawS);
              } catch {}
              for (const s of candSrcs) {
                if (!s) continue;
                const su = typeof s === "string" ? s : (s.src || s.url || s.file);
                if (!su || /^(?:blob|data|mediasource):/i.test(String(su).trim())) continue;
                let fullU = String(su).trim();
                try { fullU = new URL(fullU, window.location.href).href; } catch {}
                const sq = (typeof s === "object") ? (s.res || s.label || s.height || s.quality || "") : "";
                push(sq, fullU, false, true, false);
                addPlayerUrl(fullU);
              }
            }
          }
        } catch {}
        try {
          if (typeof window.jwplayer === "function") {
            const jw = window.jwplayer();
            if (jw) {
              try {
                const jd = typeof jw.getDuration === "function" ? jw.getDuration() : 0;
                if (isFinite(jd) && jd > 0 && jd < 1e7 && !d.duration) d.duration = jd;
              } catch {}
              const item = typeof jw.getPlaylistItem === "function" ? jw.getPlaylistItem() : null;
              const jwSrcs = [];
              if (item) {
                if (Array.isArray(item.sources)) jwSrcs.push(...item.sources);
                if (Array.isArray(item.allSources)) jwSrcs.push(...item.allSources);
                if (item.file) jwSrcs.push({ file: item.file, label: item.label || "" });
              }
              for (const s of jwSrcs) {
                if (!s) continue;
                const su = s.file || s.src || s.url;
                if (!su || /^(?:blob|data|mediasource):/i.test(String(su).trim())) continue;
                let fullU = String(su).trim();
                try { fullU = new URL(fullU, window.location.href).href; } catch {}
                push(s.label || s.res || s.height || "", fullU, false, true, false);
                addPlayerUrl(fullU);
              }
            }
          }
        } catch {}

        // 3. KVS Player flashvars (porntrex, etc.)
        const fv = window.flashvars || (window.player_obj && window.player_obj.flashvars) || (window.kvs_player && window.kvs_player.flashvars);
        if (fv && typeof fv === "object") {
          if (fv.video_title && !d.title) d.title = String(fv.video_title).trim();
          if (fv.preview_url && !d.poster) d.poster = String(fv.preview_url).trim();
          if (fv.timeline_screens_interval && fv.timeline_screens_count && !d.duration) {
            const calcDur = parseFloat(fv.timeline_screens_interval) * parseFloat(fv.timeline_screens_count);
            if (calcDur > 0) d.duration = calcDur;
          }
          for (const k in fv) {
            if (/^video(?:_alt)?_url\d*$/i.test(k) && typeof fv[k] === "string") {
              const qText = fv[k + "_text"] || fv[k + "_hd"] || "";
              push(qText, fv[k], false, true, false);
            }
          }
        }

        // 4. Download Links (#dload a, eporner, etc.) - marked download-only so direct streams outrank them
        for (const a of document.querySelectorAll('#dload a, a[href*="/dload/"], a[href*="/download/"], a[data-quality], a[data-res]')) {
          const rawHref = a.getAttribute('href') || a.href;
          if (!rawHref) continue;
          let fullHref = rawHref;
          try { fullHref = new URL(rawHref, window.location.href).href; } catch {}
          const qAttr = a.getAttribute('data-quality') || a.getAttribute('data-res') || a.getAttribute('title') || a.innerText;
          push(qAttr, fullHref, false, false, true);
        }

        // 5. <video> & <source> tags
        for (const v of document.querySelectorAll('video, source')) {
          const pv = v.closest('video') || v;
          const vDur = pv && isFinite(pv.duration) && pv.duration > 0 ? pv.duration : 0;
          const shortCard = !!(pv && (pv.closest('a') || (hasLongVideo && vDur > 0 && vDur < 45)));
          const s = v.currentSrc || v.src || v.getAttribute('src') || v.getAttribute('data-src') || v.getAttribute('data-url');
          const q = v.getAttribute('quality') || v.getAttribute('label') || v.getAttribute('res');
          if (s) push(q, s, false, !shortCard, false);
        }

        // 5b. Performance resource timing entries (recover active HLS/MP4/DASH URLs after SW restart or without webRequest)
        try {
          if (typeof performance !== "undefined" && typeof performance.getEntriesByType === "function") {
            for (const entry of performance.getEntriesByType("resource")) {
              const nm = entry && entry.name;
              if (!nm || !/\.(?:m3u8|mp4|webm|mpd)(?:\?|$)/i.test(nm)) continue;
              if (/(?:preview|trailer|teaser|sample|short|heatmap|\bfree_|thumb)/i.test(nm)) continue;
              const isManifest = /\.(?:m3u8|mpd)(?:\?|$)/i.test(nm);
              push(null, nm, false, isManifest, false);
            }
          }
        } catch {}

        // 6. Nuxt 3 Data
        const nuxt = document.querySelector('#__NUXT_DATA__');
        if (nuxt) {
          try {
            const arr = JSON.parse(nuxt.textContent);
            for (const item of arr) {
              if (typeof item === 'string') push(null, item);
            }
          } catch(e) {}
        }

        // 7. Next.js Data
        const next = document.querySelector('#__NEXT_DATA__');
        if (next) {
          try {
            const obj = JSON.parse(next.textContent);
            const walk = (o) => {
              if (!o || typeof o !== 'object') return;
              for (const k in o) {
                const v = o[k];
                if (typeof v === 'string') push(k, v);
                else walk(v);
              }
            };
            walk(obj);
          } catch(e) {}
        }

        // 6. Inline script / HTML attribute JSON scan (decode HTML entities like &quot;)
        try {
          const html = document.documentElement.outerHTML;
          d.htmlLen = html.length;
          const decodedHtml = html.replace(/&quot;/g, '"').replace(/&#0?39;/g, "'");
          const urlRe = /"(videoUrl|url|src|file|manifest|contentUrl|4320p?|3160p?|2880p?|2160p?|1440p?|1080p?|720p?|480p?|360p?|240p?|8k|6k|5k|4k|2k|uhd|fhd|hd|sd)"\s*:\s*"([^"]*(?:\.m3u8|\.mp4|\.webm|\.mpd)[^"]*)"/gi;
          let m;
          while ((m = urlRe.exec(decodedHtml))) {
            const keyName = (m[1] || "").toLowerCase();
            let qVal = /^(?:videoUrl|url|src|file|manifest|contentUrl)$/i.test(keyName) ? null : keyName;
            if (!qVal) {
              let a = m.index; const lo = Math.max(0, m.index - 2000);
              while (a > lo && decodedHtml[a] !== "{") a--;
              let b = m.index; const hi = Math.min(decodedHtml.length, m.index + 2000);
              while (b < hi && decodedHtml[b] !== "}") b++;
              const o = decodedHtml.slice(a, b + 1);
              const q = o.match(/"(?:quality|label|res|resolution|height|format)"\s*:\s*"?([^",}]+)"?/i);
              if (q) qVal = q[1];
            }
            try { push(qVal, JSON.parse('"' + m[2] + '"')); } catch { push(qVal, m[2].replace(/\\\/+/g, "/")); }
          }

          // Generic URL scan for main video (decode &quot; boundaries first so JSON strings never glue together)
          const genericRe = /(https?:[^"'\s<>]+\.(?:mp4|m3u8|webm|mpd)(?:\?[^"'\s<>]*)?)/gi;
          let gm;
          while ((gm = genericRe.exec(decodedHtml))) {
            push(null, gm[1]);
          }

          // Remote endpoint fallback
          if (!Object.keys(out).length) {
            const rm = html.match(/"videoUrl"\s*:\s*"([^"]*?\\?\/media\\?\/hls\\?\/[^"]*?)"/);
            if (rm) {
              let ru; try { ru = JSON.parse('"' + rm[1] + '"'); } catch { ru = rm[1].replace(/\\\/+/g, "/"); }
              try {
                const resp = await fetch(ru, { credentials: "include" });
                const arr = await resp.json();
                for (const it of (Array.isArray(arr) ? arr : [])) {
                  push(it && (it.quality || it.label || it.res || it.height), it && it.videoUrl);
                }
                d.resolved = Object.keys(out).length;
              } catch (e) { d.rerr = String(e).slice(0, 50); }
            }
          }

          if (!d.duration) {
            const durMatch = html.match(/"(?:video_duration|duration|length_seconds|videoDuration)"\s*:\s*"?(\d+(?:\.\d+)?|PT[^",\s]+)"?/i);
            if (durMatch) d.duration = parseLocalDur(durMatch[1]);
          }
        } catch (e) { d.err = String(e).slice(0, 60); }

        // Canonical metadata: JSON-LD VideoObject (contentUrl/embedUrl) and og:video
        let canonical = false;
        try {
          const ldScripts = document.querySelectorAll('script[type="application/ld+json"]');
          for (const sc of ldScripts) {
            let parsed;
            try { parsed = JSON.parse(sc.textContent); } catch { continue; }
            const nodes = [];
            const walk = (v) => {
              if (!v || typeof v !== "object") return;
              if (Array.isArray(v)) { v.forEach(walk); return; }
              nodes.push(v);
              if (Array.isArray(v["@graph"])) v["@graph"].forEach(walk);
            };
            walk(parsed);
            for (const n of nodes) {
              const t = n["@type"];
              const isVideo = t === "VideoObject" || (Array.isArray(t) && t.includes("VideoObject"));
              if (!isVideo) continue;
              if (!d.duration && n.duration) d.duration = parseLocalDur(n.duration);
              if (!d.title && typeof n.name === "string") d.title = n.name;
              if (!d.poster && typeof n.thumbnailUrl === "string") d.poster = n.thumbnailUrl;
              const candUrl = n.contentUrl || n.embedUrl;
              if (typeof candUrl === "string" && /\.(?:mp4|m3u8|webm|mpd)(?:\?|\/|$)/i.test(candUrl)) {
                push(n.height || candUrl, candUrl, true);
                canonical = true;
              }
            }
          }
        } catch {}
        try {
          const ogVideo = document.querySelector('meta[property="og:video:secure_url"], meta[property="og:video:url"], meta[property="og:video"]');
          const ogUrl = ogVideo && ogVideo.getAttribute("content");
          if (ogUrl && /\.(?:mp4|m3u8|webm|mpd)(?:\?|\/|$)/i.test(ogUrl)) {
            push(null, ogUrl, true);
            canonical = true;
          }
        } catch {}
        d.canonical = canonical;

        // Select Primary Asset group (exclude previews and deprioritize download-only anchors)
        let selectedOut = out;
        let winningGrp = null;
        if (assets.size > 0) {
          const allGrps = [...assets.values()];
          const nonPreview = allGrps.filter(g => !g.isPreview);
          const nonPrevNonDl = nonPreview.filter(g => !g.isDownload);
          const pool = nonPrevNonDl.length ? nonPrevNonDl : (nonPreview.length ? nonPreview : allGrps);
          pool.sort((a, b) => {
            const score = (g) => {
              const hs = Object.keys(g.rungs).map(Number);
              const maxH = hs.length ? Math.max(...hs) : 0;
              return (g.hasNonAv1 ? 8000 : 0) + (g.isPlayer ? 20000 : 0) + (g.isCanonical ? 10000 : 0) + (g.isDownload ? -15000 : 5000) + (g.matchesSlug ? 5000 : 0) + (hs.length * 100) + (maxH / 100);
            };
            return score(b) - score(a);
          });
          winningGrp = pool[0];
          selectedOut = { ...winningGrp.rungs };
          if (winningGrp.matchesSlug && !winningGrp.isPreview && !winningGrp.isDownload) {
            for (let i = 1; i < pool.length; i++) {
              const g = pool[i];
              if (g.isPreview || g.isDownload || !g.matchesSlug) continue;
              for (const [rh, ru] of Object.entries(g.rungs)) {
                if (!selectedOut[rh]) selectedOut[rh] = ru;
              }
            }
          }
        }

        const heights = Object.keys(selectedOut).map(Number).sort((a, b) => b - a);
        if (heights.length && (!d.mainUrl || /(?:preview|trailer|teaser|sample|short|heatmap|\bfree_)/i.test(d.mainUrl) || (winningGrp && !winningGrp.isPreview))) {
          d.mainUrl = selectedOut[heights[0]];
        }
        d.playerUrls = playerUrls;
        d.downloadOnly = !!(winningGrp && winningGrp.isDownload);
        d.previewOnly = !!(winningGrp && winningGrp.isPreview);

        return { out: selectedOut, d };
      },
    });
    const r = (res && res[0] && res[0].result) || {};
    return {
      ladder: r.out || {},
      diag: r.d || {},
      duration: (r.d && r.d.duration) || 0,
      title: (r.d && r.d.title) || "",
      poster: (r.d && r.d.poster) || "",
      mainUrl: (r.d && r.d.mainUrl) || "",
      playerUrls: (r.d && r.d.playerUrls) || [],
      downloadOnly: !!(r.d && r.d.downloadOnly),
      canonical: !!(r.d && r.d.canonical)
    };
  } catch (e) { return { ladder: {} }; }
}

function scheduleQualPrecompute(tabId) {
  clearTimeout(qualTimer.get(tabId));
  qualTimer.set(tabId, setTimeout(() => precomputeQualities(tabId), 800));   // coalesce the startup burst
}

// Compute the quality list the popup would, and cache it. Same inputs as popup.loadQualities: the sniffed
// manifest sources' replay headers + the page's inlined ladder, POSTed to the helper (which short-circuits
// on the ladder when present). The Cookie never rides in a URL; it goes in the POST body via the page headers.
async function precomputeQualities(tabId) {
  const last = qualLast.get(tabId) || 0;
  if (Date.now() - last < 5000) { scheduleQualPrecompute(tabId); return; }   // rate-limit; retry later
  qualLast.set(tabId, Date.now());
  try {
    const m = perTab.get(tabId);
    const lr = await readPageLadderBg(tabId);
    const pUrls = (lr && lr.playerUrls) || [];
    const srcs = m ? [...m.values()].filter(s => s.type === "hls" || s.type === "dash") : [];
    const allUrls = [...new Set([...srcs.map(s => s.url), ...pUrls, ...Object.values((lr && lr.ladder) || {})])].filter(Boolean);
    if (!allUrls.length && !Object.keys((lr && lr.ladder) || {}).length) return;
    const hs = {};   // Referer/Origin/UA the host needs to serve the master (never the Cookie, in a URL)
    if (srcs[0]) {
      for (const k of ["Referer", "Origin", "User-Agent"]) { const v = pickHeaderCI(srcs[0].headers, k); if (v) hs[k] = v; }
    }
    const pageU = tabUrl.get(tabId) || "";
    if (!hs.Referer && pageU) hs.Referer = pageU;
    if (!hs.Origin && pageU) { try { hs.Origin = new URL(pageU).origin; } catch {} }
    const primaryUrl = (srcs[0] && srcs[0].url) || pUrls[0] || allUrls[0] || pageU;
    const body = "url=" + encodeURIComponent(primaryUrl)
      + "&page_url=" + encodeURIComponent(pageU)
      + "&urls=" + encodeURIComponent(JSON.stringify(allUrls))
      + "&h=" + encodeURIComponent(JSON.stringify(hs))
      + "&ladder=" + encodeURIComponent(JSON.stringify(lr.ladder || {}))
      + "&ladder_download=" + (lr.downloadOnly ? "1" : "0")
      + "&has_video=1";
    let token = "";
    try { token = (await browser.storage.local.get("token")).token || ""; } catch {}
    const headers = { "Content-Type": "application/x-www-form-urlencoded" };
    if (token) headers[HELPER_TOKEN_HEADER] = token;
    const r = await fetch(HELPER_CTRL + "/qualities", { method: "POST", cache: "no-store", headers, body });
    const j = await r.json().catch(() => null);
    if (j && j.ok && (!pageU || !tabUrl.get(tabId) || tabUrl.get(tabId) === pageU)) {
      qualCache.set(tabId, {
        pageKey: pageU,
        qualities: j.qualities || [],
        matrix: j.matrix || [],
        renditions: j.renditions || [],
        ladder: j.ladder || {},
        ts: Date.now()
      });
    }
  } catch {}
}

// Ask the helper which sniffed playlist is the recording. Cheap to repeat: the helper caches its
// answer per candidate set, and a page that exposes no recording answers with nothing.
async function resolveRecording(tabId) {
  const last = recLast.get(tabId) || 0;
  if (Date.now() - last < 8000) return;
  recLast.set(tabId, Date.now());
  try {
    const m = perTab.get(tabId);
    const srcs = m ? [...m.values()].filter(s => s.type === "hls") : [];
    if (!srcs.length) return;
    const hs = {};
    for (const k of ["Referer", "Origin", "User-Agent"]) { const v = pickHeaderCI(srcs[0].headers, k); if (v) hs[k] = v; }
    const body = "urls=" + encodeURIComponent(JSON.stringify(srcs.map(s => s.url).slice(0, 6)))
      + "&h=" + encodeURIComponent(JSON.stringify(hs));
    let token = "";
    try { token = (await browser.storage.local.get("token")).token || ""; } catch {}
    const headers = { "Content-Type": "application/x-www-form-urlencoded" };
    if (token) headers[HELPER_TOKEN_HEADER] = token;
    const r = await fetch(HELPER_CTRL + "/recording", { method: "POST", cache: "no-store", headers, body });
    const j = await r.json().catch(() => null);
    if (j && j.ok && j.rec) recCache.set(tabId, { rec: j.rec, ts: Date.now() });
  } catch {}
}

function clearTabDirs(tabId) {   // drop this tab's stream-directory ownerships so they can't outlive its stream
  for (const [dir, t] of dirTab) if (t === tabId) dirTab.delete(dir);
}
function onBeforeRequest(d) {
  if (d.type === "main_frame") {                         // navigation -> reset this tab
    perTab.delete(d.tabId); clearTabDirs(d.tabId); qualCache.delete(d.tabId); recCache.delete(d.tabId); recLast.delete(d.tabId);
    clearTimeout(qualTimer.get(d.tabId)); qualTimer.delete(d.tabId);
    persistTab(d.tabId);
  }
}
function onBeforeSendHeaders(d) {
  const h = pickHeaders(d.requestHeaders);
  if (Object.keys(h).length) {
    hdrStash.set(d.requestId, h);
    while (hdrStash.size > 64) hdrStash.delete(hdrStash.keys().next().value);   // bound: drop stale cookie-bearing entries
  }
}
// The stream directory (host + path without the filename) is shared by a master and its own chunklists
// but is unique per stream, so it attributes a no-tab source to the exact tab playing that stream.
function dirOf(u) { try { const x = new URL(u); return x.host + x.pathname.replace(/\/[^/]*$/, ""); } catch { return ""; } }
// A player can fetch its one-shot MASTER playlist from a Web Worker, which webRequest reports with no
// tabId (-1); the continuous chunklists come from the page with a real tabId. Attribute a no-tab source
// to the tab that owns the same stream directory, holding it until a tab-attributed request reveals that
// tab (the master usually arrives first). Matching on the directory (not the host) keeps concurrent
// streams on a shared CDN host from cross-wiring, which would cast a different stream than the one chosen.
function attachOrphans(dir, tabId) {
  for (let i = orphanSrc.length - 1; i >= 0; i--) {
    if (orphanSrc[i].dir === dir) { record(tabId, orphanSrc[i].src); orphanSrc.splice(i, 1); }
  }
}
function onHeadersReceived(d) {
  const ct = ctOf(d.responseHeaders);
  const type = classify(d.url, ct);
  if (!type) {
    // A media segment (.ts/.m4s / video/mp2t) shares its playlist's stream directory but, unlike a
    // worker-fetched one-shot playlist, carries the real tabId. Use it to reveal the tab for an orphan
    // playlist parked from a tabId-less (Web Worker) request, without recording the segment itself.
    if (d.tabId >= 0 && (/\.(ts|m4s)(\?|#|$)/i.test(d.url) || ct.toLowerCase().includes("mp2t"))) {
      const sdir = dirOf(d.url);
      if (sdir && !dirTab.has(sdir)) { dirTab.set(sdir, d.tabId); attachOrphans(sdir, d.tabId); }
    }
    return;
  }
  const odir = dirOf(d.url);
  const owner = d.tabId >= 0 ? d.tabId : (dirTab.has(odir) ? dirTab.get(odir) : -1);
  if (type === "file" && owner >= 0 && underManifest(owner, d.url)) return;
  const src = { url: d.url, type, headers: hdrStash.get(d.requestId) || {}, ts: Date.now() };
  const dir = dirOf(d.url);
  if (d.tabId >= 0) {
    if (dir) {
      dirTab.set(dir, d.tabId); attachOrphans(dir, d.tabId);
      while (dirTab.size > 128) dirTab.delete(dirTab.keys().next().value);   // bound (also cleared on nav/close)
    }
    record(d.tabId, src);
  } else if (dir && dirTab.has(dir)) {
    record(dirTab.get(dir), src);
  } else if (dir) {
    orphanSrc.push({ dir, src });
    while (orphanSrc.length > 32) orphanSrc.shift();
  }
}
function cleanup(d) { hdrStash.delete(d.requestId); }

// A media file in the directory of a playlist or manifest the tab has loaded, or below it, is one of
// that stream's segments (some hosts name their DASH fragments .mp4), not a file to cast on its own.
function underManifest(tabId, url) {
  const m = perTab.get(tabId);
  const d = dirOf(url);
  if (!m || !d) return false;
  for (const s of m.values()) {
    if (s.type !== "hls" && s.type !== "dash") continue;
    const md = dirOf(s.url);
    if (md && (d === md || d.startsWith(md + "/"))) return true;
  }
  return false;
}

function installListeners() {
  if (installed || !browser.webRequest) return;
  const f = { urls: ["<all_urls>"] };
  // Chrome hides Cookie/Referer/Origin/User-Agent from webRequest unless "extraHeaders" is requested;
  // Firefox exposes them with "requestHeaders" alone and has no such option. Add it only where it
  // exists so the same code captures the replay headers in both browsers.
  const reqSpec = ["requestHeaders"];
  const obsh = browser.webRequest.OnBeforeSendHeadersOptions;
  if (obsh && obsh.EXTRA_HEADERS) reqSpec.push("extraHeaders");
  browser.webRequest.onBeforeRequest.addListener(onBeforeRequest, f);
  browser.webRequest.onBeforeSendHeaders.addListener(onBeforeSendHeaders, f, reqSpec);
  browser.webRequest.onHeadersReceived.addListener(onHeadersReceived, f, ["responseHeaders"]);
  browser.webRequest.onCompleted.addListener(cleanup, f);
  browser.webRequest.onErrorOccurred.addListener(cleanup, f);
  installed = true;
}
function removeListeners() {
  if (!installed) return;
  try {
    browser.webRequest.onBeforeRequest.removeListener(onBeforeRequest);
    browser.webRequest.onBeforeSendHeaders.removeListener(onBeforeSendHeaders);
    browser.webRequest.onHeadersReceived.removeListener(onHeadersReceived);
    browser.webRequest.onCompleted.removeListener(cleanup);
    browser.webRequest.onErrorOccurred.removeListener(cleanup);
  } catch {}   // browser.webRequest may already be gone once the permission is revoked
  installed = false;
}

// Register webRequest listeners SYNCHRONOUSLY at top-level eval (browser.webRequest exists iff the
// optional "webRequest" permission is granted). A non-persistent MV3 event page is only woken for
// events whose listeners were added during top-level evaluation. Adding them later from a Promise
// means a navigation after a suspend wouldn't wake the sniffer and sources would be silently missed.
rehydrate();
if (browser.webRequest) installListeners();
browser.permissions.onAdded.addListener(() => { if (browser.webRequest) installListeners(); });
browser.permissions.onRemoved.addListener(() => { if (!browser.webRequest) removeListeners(); });
browser.tabs.onRemoved.addListener((tabId) => {
  perTab.delete(tabId); tabUrl.delete(tabId); clearTabDirs(tabId);
  clearTimeout(spaLadderTimer.get(tabId)); spaLadderTimer.delete(tabId);
  qualCache.delete(tabId); clearTimeout(qualTimer.get(tabId)); qualTimer.delete(tabId); qualLast.delete(tabId);
  recCache.delete(tabId); recLast.delete(tabId);
  persistTab(tabId);
  if (typeof handleScreenTabRemoved === "function") handleScreenTabRemoved(tabId);
});
// Track the focused tab so quality precompute only ever scans the page the user is actually on.
browser.tabs.onActivated.addListener(async (info) => {
  activeTabId = info.tabId;
  const m = perTab.get(info.tabId);
  if (!m || m.size === 0) {
    try {
      const tab = await browser.tabs.get(info.tabId);
      if (tab && tab.url && /^https?:\/\//i.test(tab.url)) {
        const lr = await readPageLadderBg(info.tabId);
        const lad = (lr && lr.ladder) || {};
        const hs = Object.keys(lad).map(Number).sort((a, b) => b - a);
        if (hs.length) {
          const topH = hs[0];
          const topUrl = lad[topH];
          let res = "";
          if (topH >= 3840) res = "8K";
          else if (topH >= 3000) res = "6K";
          else if (topH >= 2500) res = "5K";
          else if (topH >= 2000) res = "4K";
          else if (topH >= 1400) res = "2K";
          else if (topH >= 1000) res = "1080p";
          else if (topH >= 700) res = "720p";
          else if (topH > 0) res = `${topH}p`;

          let mm = perTab.get(info.tabId);
          if (!mm) { mm = new Map(); perTab.set(info.tabId, mm); }
          let origin = "";
          try { origin = new URL(tab.url).origin; } catch {}
          mm.set(topUrl.split("?")[0], {
            type: /\.m3u8/i.test(topUrl) ? "hls" : (/\.mpd/i.test(topUrl) ? "dash" : "file"),
            url: topUrl,
            headers: { Referer: tab.url, Origin: origin },
            ts: Date.now(),
            duration: (lr && lr.duration) || 0,
            res: res
          });
          snapshotPage(info.tabId, true);
          scheduleQualPrecompute(info.tabId);
        }
      }
    } catch {}
  }
});
if (browser.windows && browser.windows.onFocusChanged) {
  browser.windows.onFocusChanged.addListener((wid) => {
    if (wid < 0) return;   // all windows blurred
    browser.tabs.query({ active: true, windowId: wid }).then((t) => { if (t[0]) activeTabId = t[0].id; }).catch(() => {});
  });
}
browser.tabs.query({ active: true, currentWindow: true }).then((t) => { if (t[0]) activeTabId = t[0].id; }).catch(() => {});

browser.tabs.onUpdated.addListener((tabId, info, tab) => {
  if (info.title) libraryRetitle(tabId, info.title);
  if (info.url) {
    const nextNorm = normalizePageUrl(info.url);
    const prevNorm = tabUrl.get(tabId) || "";
    if (nextNorm && nextNorm !== prevNorm) {
      tabUrl.set(tabId, nextNorm);
      perTab.delete(tabId);
      clearTabDirs(tabId);
      qualCache.delete(tabId);
      recCache.delete(tabId);
      recLast.delete(tabId);
      qualLast.delete(tabId);
      clearTimeout(qualTimer.get(tabId));
      qualTimer.delete(tabId);
      persistTab(tabId);
      clearTimeout(spaLadderTimer.get(tabId));
      spaLadderTimer.set(tabId, setTimeout(() => {
        spaLadderTimer.delete(tabId);
        readPageLadderBg(tabId).then(async (lr) => {
          const lad = (lr && lr.ladder) || {};
          const pUrls = (lr && lr.playerUrls) || [];
          const hs = Object.keys(lad).map(Number);
          if (!hs.length && !pUrls.length) return;
          let mm = perTab.get(tabId);
          if (!mm) { mm = new Map(); perTab.set(tabId, mm); }
          let origin = "";
          try { origin = new URL(info.url).origin; } catch {}
          for (const pu of pUrls) {
            mm.set(pu.split("?")[0], {
              type: /\.m3u8/i.test(pu) ? "hls" : (/\.mpd/i.test(pu) ? "dash" : "file"),
              url: pu,
              headers: { Referer: info.url, Origin: origin },
              ts: Date.now(),
              duration: (lr && lr.duration) || 0,
              pageUrl: nextNorm,
              canonical: true
            });
          }
          if (hs.length && (!lr.downloadOnly || !pUrls.length)) {
            const prefOrder = await getEffectiveQualityPreferencesBg(info.url);
            hs.sort((a, b) => qualityScoreBg(b, prefOrder) - qualityScoreBg(a, prefOrder));
            const topH = hs[0];
            const topUrl = lad[topH];
            mm.set(topUrl.split("?")[0], {
              type: /\.m3u8/i.test(topUrl) ? "hls" : (/\.mpd/i.test(topUrl) ? "dash" : "file"),
              url: topUrl,
              headers: { Referer: info.url, Origin: origin },
              ts: Date.now(),
              duration: (lr && lr.duration) || 0,
              pageUrl: nextNorm,
              canonical: !!(lr && lr.canonical)
            });
          }
          snapshotPage(tabId, true);
          scheduleQualPrecompute(tabId);
        }).catch(() => {});
      }, 600));
    }
  }
  if (info.status === "complete" && tab && tab.url && /^https?:\/\//i.test(tab.url)) {
    readPageLadderBg(tabId).then(async (lr) => {
      const lad = (lr && lr.ladder) || {};
      const pUrls = (lr && lr.playerUrls) || [];
      const hs = Object.keys(lad).map(Number);
      if (hs.length || pUrls.length) {
        let m = perTab.get(tabId);
        if (!m) { m = new Map(); perTab.set(tabId, m); }
        let origin = "";
        try { origin = new URL(tab.url).origin; } catch {}
        for (const pu of pUrls) {
          m.set(pu.split("?")[0], {
            type: /\.m3u8/i.test(pu) ? "hls" : (/\.mpd/i.test(pu) ? "dash" : "file"),
            url: pu,
            headers: { Referer: tab.url, Origin: origin },
            ts: Date.now(),
            duration: (lr && lr.duration) || 0,
            canonical: true
          });
        }
        if (hs.length && (!lr.downloadOnly || !pUrls.length)) {
          const prefOrder = await getEffectiveQualityPreferencesBg(tab.url);
          hs.sort((a, b) => qualityScoreBg(b, prefOrder) - qualityScoreBg(a, prefOrder));
          const topH = hs[0];
          const topUrl = lad[topH];
          let res = "";
          if (topH >= 3840) res = "8K";
          else if (topH >= 3000) res = "6K";
          else if (topH >= 2500) res = "5K";
          else if (topH >= 2000) res = "4K";
          else if (topH >= 1400) res = "2K";
          else if (topH >= 1000) res = "1080p";
          else if (topH >= 700) res = "720p";
          else if (topH > 0) res = `${topH}p`;
          m.set(topUrl.split("?")[0], {
            type: /\.m3u8/i.test(topUrl) ? "hls" : (/\.mpd/i.test(topUrl) ? "dash" : "file"),
            url: topUrl,
            headers: { Referer: tab.url, Origin: origin },
            ts: Date.now(),
            duration: (lr && lr.duration) || 0,
            res: res
          });
        }
        snapshotPage(tabId, true);
        scheduleQualPrecompute(tabId);
      }
    }).catch(() => {});
  }
});

browser.runtime.onMessage.addListener((msg, sender) => {
  if (!msg) return;
  // fail CLOSED: serve ONLY our own privileged extension pages (popup/options). Reject a missing
  // sender, a foreign extension id, and any content-script. This protects the
  // captured Cookie/header data from being read by a web page or another extension.
  if (!sender || sender.id !== browser.runtime.id) return;
  const extOriginPrefix = browser.runtime.getURL("");
  if (sender.tab && sender.url && !sender.url.startsWith(extOriginPrefix)) return;
  if (msg.action && typeof handleScreenAction === "function") {
    return handleScreenAction(msg);
  }
  if (msg.cmd === "getLibrary") {
    return browser.storage.session.get("library").then(r => r.library || []).catch(() => []);
  }
  if (msg.cmd === "registerDiscoveredMedia") {
    return (async () => {
      const tabId = msg.tabId;
      const page = msg.page || "";
      if (!page || tabId == null) return { ok: false };
      const now = Date.now();
      let m = perTab.get(tabId);
      if (!m) { m = new Map(); perTab.set(tabId, m); }
      const mediaUrl = msg.url || "";
      if (mediaUrl) {
        const key = mediaUrl.split("?")[0];
        let origin = "";
        try { origin = new URL(page).origin; } catch {}
        const srcObj = {
          type: msg.type || "file",
          url: mediaUrl,
          // keep the headers caught on the wire (Cookie) over the card's plainer ones
          headers: (m.get(key) && m.get(key).headers) || msg.headers || { Referer: page, Origin: origin },
          ts: now,
          duration: msg.dur || 0,
          res: msg.res || ""
        };
        m.set(key, srcObj);
        persistTab(tabId);
      }
      try {
        const lib = (await browser.storage.session.get("library")).library || [];
        const normP = normPageUrl(page);
        const prefOrder = await getEffectiveQualityPreferencesBg(page);
        let prev = null;
        const filteredLib = [];
        for (const e of lib) {
          const ytA = extractYouTubeId(e.page), ytB = extractYouTubeId(page);
          const sameYtConflict = !!(ytA && ytB && ytA !== ytB);
          const isSame = !sameYtConflict && ((normPageUrl(e.page) === normP) || (e.title && msg.title && e.title.trim() === msg.title.trim() && siteOfPage(e.page) === siteOfPage(page)));
          if (isSame) {
            if (!prev) prev = e;
            else {
              if (e.dur && (!prev.dur || e.dur > prev.dur)) prev.dur = e.dur;
              if (e.res && (!prev.res || qualityScoreBg(e.res, prefOrder) > qualityScoreBg(prev.res, prefOrder))) prev.res = e.res;
            }
          } else {
            filteredLib.push(e);
          }
        }
        const sources = [...m.values()].slice(-12);
        const mergedLadder = (msg.ladder && typeof msg.ladder === "object" && Object.keys(msg.ladder).length)
          ? Object.assign({}, msg.ladder)
          : ((prev && prev.ladder && typeof prev.ladder === "object") ? prev.ladder : {});

        let finalDur = msg.dur || 0;
        if (!finalDur) {
          for (const s of sources) {
            if (s.duration && s.duration > finalDur) finalDur = s.duration;
          }
        }
        if (!finalDur && prev && prev.dur) finalDur = prev.dur;

        let finalRes = msg.res || "";
        for (const s of sources) {
          const r = s.res || inferResBadgeBg(0, 0, s.url);
          if (r && (!finalRes || qualityScoreBg(r, prefOrder) > qualityScoreBg(finalRes, prefOrder))) finalRes = r;
        }
        const ladHeights = Object.keys(mergedLadder).map(Number).sort((a, b) => qualityScoreBg(b, prefOrder) - qualityScoreBg(a, prefOrder));
        if (ladHeights.length) {
          const topH = ladHeights[0];
          const ladRes = topH >= 3840 ? "8K" : topH >= 3000 ? "6K" : topH >= 2500 ? "5K" : topH >= 2000 ? "4K" : topH >= 1400 ? "2K" : `${topH}p`;
          if (!finalRes || qualityScoreBg(ladRes, prefOrder) > qualityScoreBg(finalRes, prefOrder)) {
            finalRes = ladRes;
          }
        }
        if (!finalRes && prev && prev.res) finalRes = prev.res;

        const finalTitle = msg.title || (prev && prev.title) || page;
        const saved = mediaUrl ? m.get(mediaUrl.split("?")[0]) : null;
        const entry = {
          page,
          title: finalTitle,
          tabId,
          ts: now,
          first: prev ? prev.first : now,
          sources,
          ladder: Object.keys(mergedLadder).length ? mergedLadder : undefined,
          dur: finalDur,
          res: finalRes,
          size: (prev && prev.size) || 0,
          kind: (prev && prev.kind) || "",
          durUrl: mediaUrl ? mediaUrl.split("?")[0] : "",
          main: saved ? { url: mediaUrl, type: saved.type, headers: saved.headers } : (prev && prev.main) || null,
          trailerOnly: !!msg.trailerOnly
        };
        filteredLib.unshift(keepsFull(prev, page, entry) ? Object.assign({}, prev, { tabId, ts: now }) : entry);
        if (filteredLib.length > LIB_MAX) filteredLib.length = LIB_MAX;
        await browser.storage.session.set({ library: filteredLib });
      } catch {}
      return { ok: true };
    })();
  }
  if (msg.cmd === "openPages") {
    return (async () => {
      for (const url of (msg.urls || []).filter(u => /^https?:/i.test(u))) {
        await browser.tabs.create({ url, active: false }).catch(() => {});
        await new Promise(r => setTimeout(r, 800));
      }
      return { ok: true };
    })();
  }
  if (msg.cmd === "forgetLibrary") {
    return (async () => {
      const lib = (await browser.storage.session.get("library")).library || [];
      const out = msg.page ? lib.filter(e => e.page !== msg.page) : [];
      await browser.storage.session.set({ library: out });
      return out;
    })();
  }
  if (msg.cmd === "readPageLadder") {
    return readPageLadderBg(msg.tabId);
  }
  if (msg.cmd === "updateLibraryLadder") {
    return (async () => {
      try {
        const lib = (await browser.storage.session.get("library")).library || [];
        const normP = msg.page ? normPageUrl(msg.page) : "";
        const lad = (msg.ladder && typeof msg.ladder === "object") ? msg.ladder : {};
        if (!Object.keys(lad).length) return { ok: false };
        let updated = false;
        const prefOrder = await getEffectiveQualityPreferencesBg(msg.page || "");
        for (const e of lib) {
          const samePage = normP && e.page && normPageUrl(e.page) === normP;
          const sameTab = !normP && msg.tabId != null && e.tabId === msg.tabId;
          if (samePage || sameTab) {
            e.ladder = Object.assign({}, lad);
            const hs = Object.keys(e.ladder).map(Number).sort((a, b) => qualityScoreBg(b, prefOrder) - qualityScoreBg(a, prefOrder));
            if (hs.length) {
              const bestH = hs[0];
              e.res = bestH >= 3840 ? "8K" : bestH >= 3000 ? "6K" : bestH >= 2500 ? "5K" : bestH >= 2000 ? "4K" : bestH >= 1400 ? "2K" : `${bestH}p`;
              e.url = e.ladder[bestH];
              e.fmt = /\.m3u8/i.test(e.url) ? "HLS" : "MP4";
            }
            updated = true;
            break;
          }
        }
        if (updated) {
          await browser.storage.session.set({ library: lib });
        }
        return { ok: updated };
      } catch {
        return { ok: false };
      }
    })();
  }
  if (msg.cmd === "getDetected") {
    return (async () => {
      const m = perTab.get(msg.tabId);
      let arr = m ? [...m.values()] : [];
      if (!arr.length) {
        // the event page may have been suspended since the sniff -> read the persisted copy
        try {
          const sniffed = (await browser.storage.session.get("sniffed")).sniffed || {};
          arr = sniffed[msg.tabId] || [];
        } catch {}
      }
      const curNorm = tabUrl.get(msg.tabId) || "";
      if (curNorm) {
        arr = arr.filter(s => !s.pageUrl || s.pageUrl === curNorm);
      }
      const rank = (t) => (t === "hls" ? 0 : t === "dash" ? 1 : 2);
      arr = [...arr].sort((a, b) => rank(a.type) - rank(b.type) || b.ts - a.ts);
      const qHit = qualCache.get(msg.tabId) || null;
      const validQ = (qHit && (!curNorm || !qHit.pageKey || qHit.pageKey === curNorm)) ? qHit : null;
      return { sources: arr, qualities: validQ,
               rec: (recCache.get(msg.tabId) || {}).rec || "" };
    })();
  }
});

// The docked panel is the popup page with ?panel=1 (it then follows tab switches). Chrome: the side
// panel; Firefox: the sidebar. Set at runtime so the manifest keeps plain paths.
try {
  const cr = globalThis.chrome;
  if (cr && cr.sidePanel && cr.sidePanel.setOptions) cr.sidePanel.setOptions({ path: "popup.html?panel=1", enabled: true });
} catch {}
try {
  if (browser.sidebarAction && browser.sidebarAction.setPanel) browser.sidebarAction.setPanel({ panel: browser.runtime.getURL("popup.html?panel=1") });
} catch {}

// ---- Playlist: auto-save and link renewal ----
// Both live here so they work with the popup closed. One chain, so two writes never overlap.
let queueChain = Promise.resolve();
const inQueueChain = (job) => { queueChain = queueChain.then(job).catch(() => {}); };

async function helperJson(path, opts = {}) {
  const token = (await browser.storage.local.get("token")).token || "";
  const headers = Object.assign({}, opts.headers, token ? { [HELPER_TOKEN_HEADER]: token } : {});
  const r = await fetch(HELPER_CTRL + path, Object.assign({ cache: "no-store" }, opts, { headers }));
  return r.json();
}

// The queue is kept as a saved playlist as it changes: the one it was loaded from or saved as, else a
// new "Auto-saved" one. An emptied queue never wipes a saved playlist.
async function autoSavePlaylist() {
  const st = await browser.storage.local.get(["castQueue", "queueAppendMode", "queuePlaylistId"]);
  const items = st.castQueue || [];
  if (!items.length) return;
  const mode = st.queueAppendMode === false ? "playlist" : "append";
  const res = await helperJson("/playlists");
  if (!res || !res.ok) return;
  const ids = (list) => (list || []).map(it => it.id).join();
  const pl = res.playlists.find(p => p.id === st.queuePlaylistId)
    || (!st.queuePlaylistId && res.playlists.find(p => ids(p.items) === ids(items)));
  const sig = (list, m) => JSON.stringify([m, (list || []).map(it => [it.id, it.media, it.quality || "best"])]);
  if (pl && sig(pl.items, pl.mode) === sig(items, mode)) {
    if (pl.id !== st.queuePlaylistId) await browser.storage.local.set({ queuePlaylistId: pl.id });
    return;
  }
  const saved = await helperJson("/playlists", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      id: pl ? pl.id : undefined, name: pl ? pl.name : `Auto-saved ${new Date().toLocaleString()}`,
      mode, items, overwrite: !!pl,
    }),
  });
  if (saved && saved.ok && saved.playlist) {
    await browser.storage.local.set({ queuePlaylistId: saved.playlist.id, playlistsStamp: Date.now() });
  }
}

let autoSaveTimer = 0;
browser.storage.onChanged.addListener((ch, area) => {
  if (area !== "local" || !(ch.castQueue || ch.queueAppendMode)) return;
  clearTimeout(autoSaveTimer);
  autoSaveTimer = setTimeout(() => inQueueChain(autoSavePlaylist), 1200);
});

// The page's video elements, for a page that has loaded its player but fetched nothing yet.
async function pageElementUrls(tabId) {
  try {
    const res = await browser.scripting.executeScript({
      target: { tabId, allFrames: true },
      func: () => [...document.querySelectorAll("video, video source, dl8-video, dl8-video source, dl8-source")]
        .map(el => el.currentSrc || el.getAttribute("src") || "").filter(u => /^https?:\/\//i.test(u)),
    });
    return (res || []).flatMap(f => (f && f.result) || []);
  } catch { return []; }
}

async function renewFromTab(tabId) {
  const queued = (await browser.storage.local.get("castQueue")).castQueue || [];
  if (!queued.length) return;
  const tab = await browser.tabs.get(tabId);
  const page = (tab && tab.url) || "";
  if (!queued.some(it => pageOf(it.url) === pageOf(page))) return;
  const [lr, elements] = await Promise.all([readPageLadderBg(tabId), pageElementUrls(tabId)]);
  const caught = perTab.has(tabId) ? [...perTab.get(tabId).values()].slice(-12) : [];
  const ladder = usableLadder(lr);
  const pick = pickVideo({ sources: mergePlayerSources(caught, lr, page), ladder, lr });
  const st = await browser.storage.local.get(["castQueue", "queueAppendMode"]);
  const queue = st.castQueue || [];
  let origin = "";
  try { origin = new URL(page).origin; } catch {}
  const headersFor = (url) => {
    const hit = pick.sources.find(s => normalizeMediaUrl(s.url) === url);
    return (hit && hit.headers) || { Referer: page, Origin: origin };
  };
  const urls = [pick.url, ...Object.values(ladder), ...pick.sources.map(s => s.url), ...elements];
  if (!renewQueueItems(queue, page, urls, pick.duration, headersFor)) return;
  await browser.storage.local.set({ castQueue: queue });
  const mode = st.queueAppendMode === false ? "&mode=playlist" : "&mode=append&append_mode=1";
  await helperJson("/queue", {
    method: "POST", headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: "items=" + encodeURIComponent(JSON.stringify(queue)) + mode,
  });
}
function queueRenew(tabId) { inQueueChain(() => renewFromTab(tabId)); }

// A reopened page may build its player after it has loaded, so look a few times.
browser.tabs.onUpdated.addListener((tabId, info) => {
  if (info.status !== "complete") return;
  for (const wait of [500, 5000, 15000]) setTimeout(() => queueRenew(tabId), wait);
});

// ---- Tab / Screen Cast relay & Surgical Full-Viewport Stage ----
const screenState = {
  sid: "",
  sids: [],
  pullUrl: "",
  pageUrl: "",
  title: "",
  width: 0,
  height: 0,
  videoBoxW: 0,
  videoBoxH: 0,
  surgical: false,
  captureTabId: null,
  captureWindowId: null,
  sourceWindowId: null,
  targetTabId: null,
  frameId: 0,
  mutedByUs: false,
  castActive: false,
  previewActive: false,
  chunksSent: 0,
  bytesSent: 0,
  stopped: false,
  lastError: "",
  chunkChain: Promise.resolve(),
};

async function getScreenToken() {
  try { return (await browser.storage.local.get("token")).token || ""; } catch { return ""; }
}

async function screenHelperReq(path, opts = {}) {
  const token = await getScreenToken();
  const headers = Object.assign({}, opts.headers || {});
  if (token) headers[HELPER_TOKEN_HEADER] = token;
  return fetch(HELPER_CTRL + path, Object.assign({ cache: "no-store" }, opts, { headers }));
}

function b64ToUint8(b64) {
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

function enqueueScreenChunk(sid, u8, port) {
  screenState.chunkChain = screenState.chunkChain.then(async () => {
    if (!sid || screenState.stopped) return;
    const r = await screenHelperReq(`/screen/chunk?sid=${encodeURIComponent(sid)}`, {
      method: "POST",
      headers: { "Content-Type": "application/octet-stream" },
      body: u8,
    });
    if (r.status === 404 || r.status === 409) {
      screenState.stopped = true;
      try { port && port.postMessage({ type: "closed" }); } catch {}
      return;
    }
    if (r.ok && screenState.sid === sid) {
      screenState.chunksSent += 1;
      screenState.bytesSent += u8.byteLength;
    }
  }).catch((e) => {
    screenState.lastError = e && e.message ? e.message : "chunk upload failed";
  });
}

async function probeCaptureTab(tabId) {
  if (tabId == null) return { found: false, permitted: false };
  try {
    const res = await browser.scripting.executeScript({
      target: { tabId, allFrames: true },
      func: () => {
        const best = [...document.querySelectorAll("video")].reduce((pick, v) => {
          const vw = v.videoWidth || 0;
          const vh = v.videoHeight || 0;
          const r = v.getBoundingClientRect();
          const area = vw && vh ? vw * vh : Math.round(r.width * r.height);
          const playing = !v.paused && !v.ended && v.readyState >= 2;
          const score = (playing ? 1e12 : 0) + area + (v.currentSrc || v.src ? 1e6 : 0);
          return (!pick || score > pick.score) ? { v, vw, vh, r, score } : pick;
        }, null);
        if (!best || (best.vw === 0 && best.vh === 0 && best.r.width < 10)) return null;
        return {
          found: true,
          vw: best.vw,
          vh: best.vh,
          rw: Math.round(best.r.width),
          rh: Math.round(best.r.height),
          paused: !!best.v.paused,
          drm: Boolean(best.v.mediaKeys),
          hasAudio: true,
        };
      },
    });
    let top = null;
    for (const item of res || []) {
      const val = item && item.result;
      if (!val || !val.found) continue;
      const candScore = (val.paused ? 0 : 1e12) + ((val.vw || 0) * (val.vh || 0));
      if (!top || candScore > top._score) {
        top = Object.assign({}, val, { frameId: item.frameId || 0, permitted: true, _score: candScore });
      }
    }
    if (top) {
      delete top._score;
      return top;
    }
    return { found: false, permitted: true };
  } catch (e) {
    return { found: false, permitted: false, error: e && e.message ? e.message : "no permission" };
  }
}

async function applySurgicalStage(tabId, frameId, enable, opts = {}) {
  if (tabId == null) return false;
  const hideCursor = opts.hideCursor !== false;
  try {
    await browser.scripting.executeScript({
      target: { tabId, allFrames: true },
      func: () => {
        const st = document.getElementById("slc-surgical-stage-style");
        if (st) st.remove();
        document.documentElement.classList.remove("slc-surgical-doc", "slc-surgical-nocursor");
        for (const el of document.querySelectorAll(".slc-surgical-stage, .slc-surgical-ancestor")) {
          el.classList.remove("slc-surgical-stage", "slc-surgical-ancestor");
        }
      },
    });
  } catch {}
  if (!enable) return true;

  const targetFrame = Number.isFinite(frameId) ? frameId : 0;
  const stageCss =
    "html.slc-surgical-doc, html.slc-surgical-doc body { overflow:hidden !important; background:#000 !important; margin:0 !important; padding:0 !important; } " +
    "html.slc-surgical-doc body * { visibility:hidden !important; } " +
    "html.slc-surgical-doc .slc-surgical-ancestor { visibility:visible !important; transform:none !important; filter:none !important; perspective:none !important; contain:none !important; clip-path:none !important; mask:none !important; will-change:auto !important; overflow:visible !important; } " +
    "html.slc-surgical-doc .slc-surgical-stage { visibility:visible !important; position:fixed !important; inset:0 !important; width:100vw !important; " +
    "height:100vh !important; max-width:none !important; max-height:none !important; " +
    "min-width:100vw !important; min-height:100vh !important; object-fit:contain !important; " +
    "background:#000 !important; z-index:2147483647 !important; margin:0 !important; " +
    "padding:0 !important; border:none !important; transform:none !important; opacity:1 !important; } " +
    "html.slc-surgical-nocursor, html.slc-surgical-nocursor * { cursor:none !important; }";

  try {
    const rMain = await browser.scripting.executeScript({
      target: { tabId, frameIds: [targetFrame] },
      args: [stageCss, hideCursor],
      func: (cssText, noCursor) => {
        const best = [...document.querySelectorAll("video")].reduce((pick, v) => {
          const vw = v.videoWidth || 0;
          const vh = v.videoHeight || 0;
          const r = v.getBoundingClientRect();
          const area = vw && vh ? vw * vh : Math.round(r.width * r.height);
          const playing = !v.paused && !v.ended && v.readyState >= 2;
          const score = (playing ? 1e12 : 0) + area;
          return (!pick || score > pick.score) ? { v, score } : pick;
        }, null);
        if (!best || !best.v) return null;
        const st = document.createElement("style");
        st.id = "slc-surgical-stage-style";
        st.textContent = cssText;
        (document.head || document.documentElement).appendChild(st);
        document.documentElement.classList.add("slc-surgical-doc");
        if (noCursor) document.documentElement.classList.add("slc-surgical-nocursor");
        let cur = best.v.parentElement;
        while (cur && cur !== document.documentElement) {
          cur.classList.add("slc-surgical-ancestor");
          cur = cur.parentElement;
        }
        best.v.classList.add("slc-surgical-stage");
        const r = best.v.getBoundingClientRect();
        const vw = best.v.videoWidth || r.width || 0;
        const vh = best.v.videoHeight || r.height || 0;
        let rw = Math.round(r.width || 0), rh = Math.round(r.height || 0);
        if (vw > 0 && vh > 0 && rw > 0 && rh > 0) {
          const scale = Math.min(rw / vw, rh / vh);
          rw = Math.round(vw * scale);
          rh = Math.round(vh * scale);
        }
        return { rw, rh, iw: window.innerWidth, ih: window.innerHeight };
      },
    });
    if (targetFrame !== 0) {
      await browser.scripting.executeScript({
        target: { tabId, frameIds: [0] },
        args: [stageCss, hideCursor],
        func: (cssText, noCursor) => {
          const frames = [...document.querySelectorAll("iframe")].map((f) => {
            const r = f.getBoundingClientRect();
            return { f, area: Math.round(r.width * r.height), w: r.width, h: r.height };
          }).filter((x) => x.w >= 200 && x.h >= 120).sort((a, b) => b.area - a.area);
          if (!frames.length) return false;
          const st = document.createElement("style");
          st.id = "slc-surgical-stage-style";
          st.textContent = cssText;
          (document.head || document.documentElement).appendChild(st);
          document.documentElement.classList.add("slc-surgical-doc");
          if (noCursor) document.documentElement.classList.add("slc-surgical-nocursor");
          let cur = frames[0].f.parentElement;
          while (cur && cur !== document.documentElement) {
            cur.classList.add("slc-surgical-ancestor");
            cur = cur.parentElement;
          }
          frames[0].f.classList.add("slc-surgical-stage");
          return true;
        },
      }).catch(() => {});
    }
    const stageRes = rMain && rMain[0] && rMain[0].result;
    return stageRes ? Object.assign({ ok: true }, stageRes) : { ok: true };
  } catch {
    return { ok: false };
  }
}

async function startDirectVideoCapture(msg) {
  const { tabId, frameId = 0, sid, mimeType = "video/webm", fps = 30 } = msg;
  screenState.sid = sid;
  screenState.targetTabId = tabId;
  screenState.chunksSent = 0;
  screenState.bytesSent = 0;
  screenState.stopped = false;
  screenState.lastError = "";
  screenState.chunkChain = Promise.resolve();

  try {
    const res = await browser.scripting.executeScript({
      target: { tabId, frameIds: [frameId] },
      args: [sid, mimeType, fps],
      func: (sessionId, mime, capFps) => {
        try { if (typeof window.__slcStopDirectCapture === "function") window.__slcStopDirectCapture(); } catch {}
        const best = [...document.querySelectorAll("video")].reduce((pick, v) => {
          const vw = v.videoWidth || 0;
          const vh = v.videoHeight || 0;
          const r = v.getBoundingClientRect();
          const area = vw && vh ? vw * vh : Math.round(r.width * r.height);
          const playing = !v.paused && !v.ended && v.readyState >= 2;
          const score = (playing ? 1e12 : 0) + area + (v.currentSrc || v.src ? 1e6 : 0);
          return (!pick || score > pick.score) ? { v, vw, vh, score } : pick;
        }, null);
        if (!best || !best.v) return { ok: false, reason: "no-video" };
        if (best.v.mediaKeys) return { ok: false, reason: "drm" };

        let stream = null;
        try {
          stream = best.v.captureStream
            ? best.v.captureStream(capFps)
            : (best.v.mozCaptureStream ? best.v.mozCaptureStream(capFps) : null);
        } catch (err) {
          return { ok: false, reason: "tainted", error: err && err.message ? err.message : "captureStream blocked" };
        }
        if (!stream || !stream.getVideoTracks || stream.getVideoTracks().length === 0) {
          return { ok: false, reason: "no-tracks" };
        }

        const vw = best.vw || 1280;
        const vh = best.vh || 720;
        const bps = vh >= 2160 ? 16000000 : (vh >= 1440 ? 12000000 : (vh >= 1080 ? 8000000 : (vh >= 720 ? 5000000 : 3500000)));
        const rt = (typeof browser !== "undefined" && browser.runtime && browser.runtime.connect)
          ? browser.runtime
          : chrome.runtime;
        const port = rt.connect({ name: "slcScreenPort" });

        let rec = null;
        try {
          rec = new MediaRecorder(stream, { mimeType: mime, videoBitsPerSecond: bps });
        } catch {
          rec = new MediaRecorder(stream);
        }

        let stopped = false;
        let encodeChain = Promise.resolve();
        const onVidPause = () => { try { if (!stopped && rec && rec.state === "recording") rec.pause(); } catch {} };
        const onVidPlay = () => { try { if (!stopped && rec && rec.state === "paused") rec.resume(); } catch {} };
        const onVidEnded = () => { cleanup(); };
        best.v.addEventListener("pause", onVidPause);
        best.v.addEventListener("play", onVidPlay);
        best.v.addEventListener("ended", onVidEnded);
        const cleanup = () => {
          if (stopped) return;
          stopped = true;
          best.v.removeEventListener("pause", onVidPause);
          best.v.removeEventListener("play", onVidPlay);
          best.v.removeEventListener("ended", onVidEnded);
          try { if (rec && rec.state !== "inactive") rec.stop(); } catch {}
          try { stream.getTracks().forEach((t) => { try { t.stop(); } catch {} }); } catch {}
          try { port.disconnect(); } catch {}
        };
        window.__slcStopDirectCapture = cleanup;
        port.onMessage.addListener((m) => { if (m && m.type === "closed") cleanup(); });
        port.onDisconnect.addListener(cleanup);

        rec.ondataavailable = (ev) => {
          if (!ev.data || ev.data.size === 0 || stopped) return;
          encodeChain = encodeChain.then(async () => {
            if (stopped) return;
            const buf = await ev.data.arrayBuffer();
            const u8 = new Uint8Array(buf);
            let bin = "";
            for (let i = 0; i < u8.length; i += 0x8000) {
              bin += String.fromCharCode.apply(null, u8.subarray(i, i + 0x8000));
            }
            port.postMessage({ type: "chunk", sid: sessionId, b64: btoa(bin) });
          }).catch(cleanup);
        };
        rec.start(400);
        return { ok: true, vw, vh };
      },
    });
    return (res && res[0] && res[0].result) || { ok: false, reason: "no-result" };
  } catch (e) {
    return { ok: false, reason: "script-error", error: e && e.message ? e.message : "executeScript failed" };
  }
}

async function controlCaptureVideo(tabId, frameId, op, time = 0, muteTab = null, startAt = null) {
  const tid = tabId != null ? Number(tabId) : screenState.targetTabId;
  if (tid == null || Number.isNaN(tid)) return { ok: false, error: "no targetTabId" };
  const fid = Number.isFinite(Number(frameId)) ? Number(frameId) : (screenState.frameId || 0);
  if (muteTab === true) {
    try {
      const tb = await browser.tabs.get(tid);
      if (tb && (!tb.mutedInfo || !tb.mutedInfo.muted)) {
        await browser.tabs.update(tid, { muted: true });
        screenState.mutedByUs = true;
      }
    } catch {}
  } else if (muteTab === false && screenState.mutedByUs) {
    try { await browser.tabs.update(tid, { muted: false }); } catch {}
    screenState.mutedByUs = false;
  }
  try {
    const startVal = (startAt !== null && startAt !== undefined && Number.isFinite(Number(startAt))) ? Number(startAt) : -1;
    const res = await browser.scripting.executeScript({
      target: { tabId: tid, frameIds: [fid] },
      args: [op, Number(time) || 0, startVal],
      func: async (action, seekTime, initSeek) => {
        const best = [...document.querySelectorAll("video")].reduce((pick, v) => {
          const vw = v.videoWidth || 0;
          const vh = v.videoHeight || 0;
          const r = v.getBoundingClientRect();
          const area = vw && vh ? vw * vh : Math.round(r.width * r.height);
          const playing = !v.paused && !v.ended && v.readyState >= 2;
          const score = (playing ? 1e12 : 0) + area + (v.currentSrc || v.src ? 1e6 : 0);
          return (!pick || score > pick.score) ? { v, score } : pick;
        }, null);
        if (!best || !best.v) return { ok: false, error: "no-video" };
        const v = best.v;
        let playErr = "";
        let mutedAutoplay = false;
        const waitReady = (timeoutMs) => new Promise((resolve) => {
          let done = false;
          const finish = () => {
            if (done) return;
            done = true;
            v.removeEventListener("playing", finish);
            v.removeEventListener("canplay", finish);
            v.removeEventListener("seeked", finish);
            clearTimeout(timer);
            resolve();
          };
          const timer = setTimeout(finish, timeoutMs);
          v.addEventListener("playing", finish);
          v.addEventListener("canplay", finish);
          v.addEventListener("seeked", finish);
          if (!v.paused && v.readyState >= 2) finish();
        });
        const seekPlayer = async (targetSec) => {
          const dur = Number.isFinite(v.duration) && v.duration > 0 ? v.duration : 0;
          const clamped = dur > 0 ? Math.max(0, Math.min(dur - 0.5, targetSec)) : Math.max(0, targetSec);
          const ui = document.querySelector(".bmpui-ui-uicontainer");
          if (ui) {
            ui.dispatchEvent(new MouseEvent("mousemove", { bubbles: true, cancelable: true, clientX: 200, clientY: 200 }));
            await new Promise((r) => setTimeout(r, 120));
          }
          const bmpSb = document.querySelector(".bmpui-ui-seekbar");
          if (bmpSb && dur > 0) {
            const r = bmpSb.getBoundingClientRect();
            if (r.width > 10) {
              const ratio = Math.max(0, Math.min(1, clamped / dur));
              const x = r.left + (clamped <= 2 ? 2 : Math.max(2, r.width * ratio));
              const y = r.top + Math.max(1, r.height / 2);
              const hitEl = document.querySelector(".bmpui-ui-seekbar .bmpui-seekbar-markers") || document.elementFromPoint(x, y) || bmpSb;
              for (const evType of ["mousedown", "mousemove", "mouseup", "click"]) {
                hitEl.dispatchEvent(new MouseEvent(evType, {
                  bubbles: true, cancelable: true, view: window,
                  clientX: x, clientY: y, button: 0,
                }));
              }
              return;
            }
          }
          v.currentTime = clamped;
        };
        try {
          if (action === "play") {
            if (v.paused) {
              try {
                await v.play();
              } catch (e) {
                playErr = (e && e.message) || "play() blocked";
                const bmpPlay = document.querySelector(".bmpui-ui-hugeplaybacktogglebutton, .bmpui-ui-playbacktogglebutton");
                try { (bmpPlay || v).click(); } catch {}
                if (v.paused) {
                  try {
                    v.muted = true;
                    await v.play();
                    mutedAutoplay = true;
                    playErr = "";
                  } catch (e2) {
                    playErr = (e2 && e2.message) || playErr;
                  }
                }
              }
            }
            if (v.paused || v.readyState < 2) {
              await waitReady(4000);
            }
            if (initSeek >= 0 && !v.paused) {
              const dur = Number.isFinite(v.duration) && v.duration > 0 ? v.duration : 0;
              const target = dur > 0 ? Math.max(0, Math.min(dur - 0.5, initSeek)) : Math.max(0, initSeek);
              if (Math.abs((v.currentTime || 0) - target) > 2.0) {
                await seekPlayer(target);
                await waitReady(4000);
              }
            }
          } else if (action === "pause") {
            v.pause();
          } else if (action === "seek") {
            await seekPlayer(seekTime);
          }
        } catch {}
        const isPlaying = !v.paused && !v.ended && v.readyState >= 2;
        return {
          ok: action === "play" ? isPlaying : true,
          playing: isPlaying,
          paused: !!v.paused,
          ended: !!v.ended,
          mutedAutoplay,
          readyState: v.readyState || 0,
          currentTime: Number.isFinite(v.currentTime) ? v.currentTime : 0,
          duration: Number.isFinite(v.duration) ? v.duration : 0,
          error: (!isPlaying && playErr) ? playErr : "",
        };
      },
    });
    return (res && res[0] && res[0].result) || { ok: false, error: "no-result" };
  } catch (e) {
    return { ok: false, error: (e && e.message) || "script failed" };
  }
}

async function stopScreenCastBg(opts = {}) {
  const { sid, targetTabId, stopHelper = false } = opts;
  const activeSid = sid || screenState.sid;
  const tid = targetTabId != null ? targetTabId : screenState.targetTabId;
  const shouldStopHelper = Boolean(stopHelper && screenState.castActive);

  screenState.stopped = true;
  if (tid != null) {
    try {
      await browser.scripting.executeScript({
        target: { tabId: tid, allFrames: true },
        func: () => { try { if (typeof window.__slcStopDirectCapture === "function") window.__slcStopDirectCapture(); } catch {} },
      });
    } catch {}
    await applySurgicalStage(tid, 0, false).catch(() => {});
    if (screenState.mutedByUs) {
      try { await browser.tabs.update(tid, { muted: false }); } catch {}
      screenState.mutedByUs = false;
    }
  }
  if (activeSid) {
    await screenHelperReq("/screen/stop", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ sid: activeSid, reason: "stopped" }),
    }).catch(() => {});
  }
  if (shouldStopHelper) {
    await screenHelperReq("/stop", { method: "POST" }).catch(() => {});
  }
  screenState.sid = "";
  screenState.sids = [];
  screenState.pullUrl = "";
  screenState.title = "";
  screenState.width = 0;
  screenState.height = 0;
  screenState.castActive = false;
  screenState.previewActive = false;
  return { ok: true };
}

browser.runtime.onConnect.addListener((port) => {
  if (!port || port.name !== "slcScreenPort") return;
  port.onMessage.addListener((msg) => {
    if (msg && msg.type === "chunk" && msg.sid && msg.b64) {
      enqueueScreenChunk(msg.sid, b64ToUint8(msg.b64), port);
    }
  });
});

function handleScreenTabRemoved(tabId) {
  if (screenState.captureTabId != null && tabId === screenState.captureTabId) {
    screenState.captureTabId = null;
    screenState.captureWindowId = null;
    stopScreenCastBg({ stopHelper: true }).catch(() => {});
  } else if (screenState.targetTabId != null && tabId === screenState.targetTabId) {
    browser.scripting.executeScript({
      target: { tabId, allFrames: true },
      func: () => { try { if (typeof window.__slcStopDirectCapture === "function") window.__slcStopDirectCapture(); } catch {} },
    }).catch(() => {});
  }
}

function handleScreenAction(msg) {
  if (msg.action === "getScreenConfig") {
    return getScreenToken().then((token) => ({
      controlUrl: HELPER_CTRL,
      token,
      targetTabId: screenState.targetTabId,
    }));
  }
  if (msg.action === "probeCaptureTab") {
    return probeCaptureTab(msg.tabId);
  }
  if (msg.action === "setSurgicalStage") {
    if (msg.frameId != null) screenState.frameId = Number(msg.frameId) || 0;
    return applySurgicalStage(msg.tabId, msg.frameId || 0, !!msg.enable, {
      hideCursor: msg.hideCursor !== false,
    }).then((res) => (typeof res === "object" && res ? res : { ok: !!res }));
  }
  if (msg.action === "controlCaptureVideo") {
    return controlCaptureVideo(msg.tabId, msg.frameId, msg.op || "status", msg.time, msg.muteTab, msg.startAt);
  }
  if (msg.action === "getTabCaptureStreamId") {
    return new Promise((resolve) => {
      const cr = globalThis.chrome;
      if (!cr || !cr.tabCapture || typeof cr.tabCapture.getMediaStreamId !== "function") {
        resolve({ ok: false, error: "tabCapture unavailable" });
        return;
      }
      const tid = msg.tabId != null ? Number(msg.tabId) : screenState.targetTabId;
      if (!tid) {
        resolve({ ok: false, error: "no targetTabId" });
        return;
      }
      cr.tabCapture.getMediaStreamId({ targetTabId: tid }, (streamId) => {
        const err = cr.runtime && cr.runtime.lastError;
        if (err || !streamId) {
          resolve({ ok: false, error: (err && err.message) || "getMediaStreamId failed" });
        } else {
          resolve({ ok: true, streamId });
        }
      });
    });
  }
  if (msg.action === "startDirectCapture") {
    return startDirectVideoCapture(msg);
  }
  if (msg.action === "registerScreenSession") {
    screenState.sid = msg.sid || "";
    if (Array.isArray(msg.sids)) screenState.sids = msg.sids.slice();
    if (msg.pullUrl != null) screenState.pullUrl = msg.pullUrl;
    if (msg.pageUrl != null) screenState.pageUrl = msg.pageUrl;
    if (msg.title != null) screenState.title = msg.title;
    if (msg.width != null) screenState.width = msg.width;
    if (msg.height != null) screenState.height = msg.height;
    if (msg.videoBoxW != null) screenState.videoBoxW = msg.videoBoxW;
    if (msg.videoBoxH != null) screenState.videoBoxH = msg.videoBoxH;
    if (msg.surgical != null) screenState.surgical = !!msg.surgical;
    if (msg.targetTabId != null) screenState.targetTabId = msg.targetTabId;
    screenState.stopped = false;
    return Promise.resolve({ ok: true });
  }
  if (msg.action === "playScreenInExtension") {
    if (msg.sid) screenState.sid = msg.sid;
    if (Array.isArray(msg.sids)) screenState.sids = msg.sids.slice();
    if (msg.pullUrl) screenState.pullUrl = msg.pullUrl;
    if (msg.pageUrl != null) screenState.pageUrl = msg.pageUrl;
    if (msg.title) screenState.title = msg.title;
    if (msg.width) screenState.width = msg.width;
    if (msg.height) screenState.height = msg.height;
    if (msg.videoBoxW != null) screenState.videoBoxW = msg.videoBoxW;
    if (msg.videoBoxH != null) screenState.videoBoxH = msg.videoBoxH;
    if (msg.surgical != null) screenState.surgical = !!msg.surgical;
    screenState.previewActive = true;
    const payload = {
      action: "playScreenInExtension",
      sid: screenState.sid,
      sids: screenState.sids,
      pullUrl: screenState.pullUrl,
      pageUrl: screenState.pageUrl,
      title: screenState.title,
      width: screenState.width,
      height: screenState.height,
      videoBoxW: screenState.videoBoxW,
      videoBoxH: screenState.videoBoxH,
      surgical: screenState.surgical,
      targetTabId: screenState.targetTabId,
      frameId: screenState.frameId,
    };
    return (async () => {
      browser.runtime.sendMessage(payload).catch(() => {});
      return { ok: true };
    })();
  }
  if (msg.action === "markScreenCastActive") {
    if (msg.sid) screenState.sid = msg.sid;
    if (msg.targetTabId != null) screenState.targetTabId = msg.targetTabId;
    screenState.castActive = true;
    return Promise.resolve({ ok: true });
  }
  if (msg.action === "getScreenRelayStatus") {
    return Promise.resolve({
      sid: screenState.sid,
      sids: screenState.sids,
      pullUrl: screenState.pullUrl,
      pageUrl: screenState.pageUrl,
      title: screenState.title,
      width: screenState.width,
      height: screenState.height,
      videoBoxW: screenState.videoBoxW,
      videoBoxH: screenState.videoBoxH,
      surgical: screenState.surgical,
      targetTabId: screenState.targetTabId,
      frameId: screenState.frameId,
      castActive: screenState.castActive,
      previewActive: screenState.previewActive,
      chunksSent: screenState.chunksSent,
      bytesSent: screenState.bytesSent,
      stopped: screenState.stopped,
      lastError: screenState.lastError,
    });
  }
  if (msg.action === "stopScreenCast") {
    return stopScreenCastBg(msg);
  }
  if (msg.action === "openScreenCaptureWindow") {
    return (async () => {
      if (screenState.captureWindowId != null) {
        try { await browser.windows.remove(screenState.captureWindowId); } catch {}
        screenState.captureWindowId = null;
        screenState.captureTabId = null;
      }
      const p = msg.params || {};
      let srcWinId = p.sourceWindowId != null && p.sourceWindowId !== "" ? parseInt(p.sourceWindowId, 10) : null;
      if (srcWinId == null) {
        try {
          const fw = await browser.windows.getLastFocused();
          if (fw && fw.id != null) srcWinId = fw.id;
        } catch {}
      }
      const qs = new URLSearchParams();
      for (const [k, v] of Object.entries(p)) {
        if (v !== undefined && v !== null && v !== "") qs.set(k, String(v));
      }
      const url = browser.runtime.getURL("capture.html?" + qs.toString());
      const win = await browser.windows.create({ url, type: "popup", width: 470, height: 580 });
      screenState.captureWindowId = win && win.id != null ? win.id : null;
      screenState.captureTabId = (win && win.tabs && win.tabs[0] && win.tabs[0].id != null) ? win.tabs[0].id : null;
      screenState.sourceWindowId = srcWinId;
      screenState.targetTabId = p.tabId != null && p.tabId !== "" ? parseInt(p.tabId, 10) : null;
      screenState.pullUrl = "";
      screenState.pageUrl = p.pageUrl || "";
      screenState.title = p.title || "";
      screenState.width = 0;
      screenState.height = 0;
      screenState.castActive = false;
      screenState.previewActive = false;
      screenState.stopped = false;
      return { ok: true, windowId: screenState.captureWindowId };
    })();
  }
}
