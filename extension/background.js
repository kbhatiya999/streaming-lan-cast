// Streaming LAN Cast: media sniffer.
// Watches the network for HLS/DASH/direct-video sources so the popup can cast streams from
// sites streamlink can't resolve from the page URL. Captures the request headers the browser
// used (Referer/Origin/User-Agent/Cookie) so the helper can replay them.
// Gated behind the OPTIONAL webRequest + <all_urls> permission (enabled from the popup).

// In Chrome the background is a service worker (no <script> tags), so the polyfill is loaded here
// for browser.* and promise-returning onMessage. In Firefox it is an event page and the polyfill is
// already loaded via the manifest's background.scripts, so importScripts is absent and this is skipped.
if (typeof importScripts === "function") importScripts("browser-polyfill.js");

// Headers the sniffer captures to replay. Keep in sync with the helper's _REPLAY_HEADERS
// (helper/streaming-lan-cast-helper.py). That set is the security boundary; this must be a subset.
const WANT = ["referer", "origin", "user-agent", "cookie"];

const perTab = new Map();    // tabId -> Map(url -> {url, type, headers, ts, pageUrl})
const tabUrl = new Map();    // tabId -> normalized page URL (origin + pathname)
const spaLadderTimer = new Map(); // tabId -> debounce timer for SPA route ladder scan

function normalizePageUrl(u) {
  if (!u || typeof u !== "string") return "";
  try {
    const p = new URL(u);
    if (p.protocol !== "http:" && p.protocol !== "https:") return "";
    return p.origin + p.pathname;
  } catch {
    return "";
  }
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
  try {
    const p = new URL(u);
    const path = p.pathname.replace(/\/+$/, "") || "/";
    return `${p.protocol}//${p.hostname.toLowerCase()}${path}`;
  } catch {
    return String(u).split("?")[0].split("#")[0].replace(/\/+$/, "");
  }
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
        let bestDur = 0, bestW = 0, bestH = 0;
        for (const v of document.querySelectorAll("video")) {
          const d = Number(v.duration);
          if (d && isFinite(d) && d > bestDur) bestDur = d;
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
        return { duration: bestDur, videoWidth: bestW, videoHeight: bestH };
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

function isPreviewOrTrailer(url) {
  return /(?:preview|trailer|teaser|sample|short|heatmap|\bfree_)/i.test(String(url || ""));
}

// The source a list entry casts (what castLibraryEntry picks): prefer full video, top quality, longer duration, HLS master
function libMain(sources, prefOrder) {
  if (!sources || !sources.length) return null;
  return [...sources].sort((a, b) => {
    const aPrev = isPreviewOrTrailer(a.url);
    const bPrev = isPreviewOrTrailer(b.url);
    if (aPrev !== bPrev) return aPrev ? 1 : -1;

    const aQ = qualityScoreBg(a.res || inferResBadgeBg(0, 0, a.url), prefOrder);
    const bQ = qualityScoreBg(b.res || inferResBadgeBg(0, 0, b.url), prefOrder);
    if (aQ !== bQ) return bQ - aQ;

    const aDur = Number(a.duration) || 0;
    const bDur = Number(b.duration) || 0;
    if (aDur !== bDur) return bDur - aDur;

    const typeRank = (t) => (t === "hls" ? 0 : t === "dash" ? 1 : 2);
    const trA = typeRank(a.type), trB = typeRank(b.type);
    if (trA !== trB) return trA - trB;

    return (b.ts || 0) - (a.ts || 0);
  })[0] || null;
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
      const isSame = (normPageUrl(e.page) === normP) || (e.title && tab.title && e.title.trim() === tab.title.trim() && siteOfPage(e.page) === siteOfPage(page));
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

    const rawSources = [...m.values()].slice(-12);
    const isPrevU = (u) => /preview|trailer|teaser|sample|\bfree_/i.test(u || "");
    const nonPrevSources = rawSources.filter(s => s.type !== "file" || !isPrevU(s.url));
    const lr = await readPageLadderBg(tabId).catch(() => ({ ladder: {} }));
    const lad = (lr && lr.ladder) || {};
    const sources = (nonPrevSources.length || Object.keys(lad).length) ? nonPrevSources : rawSources;
    const main = libMain(sources, prefOrder);

    // Compute best duration from tab probe, sources, or previous entry
    let finalDur = durFromTab;
    if (!finalDur) {
      for (const s of sources) {
        if (s.duration && s.duration > finalDur) finalDur = s.duration;
      }
    }
    if (!finalDur && prev && prev.dur) finalDur = prev.dur;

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

    filteredLib.unshift({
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
      durUrl: main ? main.url.split("?")[0] : ""
    });
    if (filteredLib.length > LIB_MAX) filteredLib.length = LIB_MAX;
    await browser.storage.session.set({ library: filteredLib });
    if (main && (!finalDur || !finalSize)) describeEntry(page, main);
  } catch {}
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

        // 5b. Performance resource timing entries (recover active HLS/MP4 URLs after SW restart)
        try {
          if (typeof performance !== "undefined" && typeof performance.getEntriesByType === "function") {
            for (const entry of performance.getEntriesByType("resource")) {
              const nm = entry && entry.name;
              if (!nm || !/\.(?:m3u8|mp4|webm|mpd)(?:\?|$)/i.test(nm)) continue;
              if (/(?:preview|trailer|teaser|sample|short|heatmap|\bfree_|thumb)/i.test(nm)) continue;
              push(null, nm, false, false, false);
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
    if (j && j.ok) {
      qualCache.set(tabId, {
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
            type: /\.m3u8/i.test(topUrl) ? "hls" : "file",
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
              type: /\.m3u8/i.test(topUrl) ? "hls" : "file",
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
            type: /\.m3u8/i.test(topUrl) ? "hls" : "file",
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
  if (sender.tab && sender.url && !sender.url.startsWith("chrome-extension://" + browser.runtime.id)) return;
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
          type: (msg.fmt || "file").toLowerCase(),
          url: mediaUrl,
          headers: { Referer: page, Origin: origin },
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
          const isSame = (normPageUrl(e.page) === normP) || (e.title && msg.title && e.title.trim() === msg.title.trim() && siteOfPage(e.page) === siteOfPage(page));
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
        filteredLib.unshift({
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
          durUrl: mediaUrl ? mediaUrl.split("?")[0] : ""
        });
        if (filteredLib.length > LIB_MAX) filteredLib.length = LIB_MAX;
        await browser.storage.session.set({ library: filteredLib });
      } catch {}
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
      return { sources: arr, qualities: qualCache.get(msg.tabId) || null,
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
