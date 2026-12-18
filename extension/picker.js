// The one place that decides which video a page has. The popup's current-tab card, casting, the
// preview player, the queue and the detected-videos list (background.js) all ask here, so they
// cannot disagree. Loaded by popup.html and by the background script.
//
// Order: the player's own quality list, then caught requests that are not previews, then the page's
// <video> element. A preview or trailer is chosen only when nothing else exists, and says so.

// Matched on the path only: a signed query string can contain any of these words by chance.
function isPreviewOrTrailer(url) {
  let path = String(url || "");
  try { path = new URL(path).pathname; } catch { path = path.split(/[?#]/)[0]; }
  return /preview|trailer|teaser|sample|heatmap|\bfree_|(^|[\/_.-])shorts?([\/_.-]|$)/i.test(path);
}

function saneDuration(d) {
  d = Number(d);
  return (isFinite(d) && d > 0 && d < 1e7) ? d : 0;
}

// The page's quality list, without previews. A list the page offers only for download is ignored
// when the player names its own streams.
function usableLadder(lr) {
  if (lr && lr.downloadOnly && (lr.playerUrls || []).length) return {};
  const out = {};
  for (const [h, u] of Object.entries((lr && lr.ladder) || {})) {
    if (u && !isPreviewOrTrailer(u)) out[h] = u;
  }
  return out;
}

// The streams the page's player names, ahead of the requests caught on the wire.
function mergePlayerSources(detSources, lr, pageUrl) {
  const out = [...(detSources || [])];
  const seen = new Set(out.map(s => s && s.url).filter(Boolean));
  let origin = "";
  if (pageUrl) { try { origin = new URL(pageUrl).origin; } catch {} }
  const playerHdrs = pageUrl ? { Referer: pageUrl, Origin: origin } : {};
  const added = [];
  for (const pu of ((lr && lr.playerUrls) || [])) {
    if (!pu || typeof pu !== "string" || !/^https?:\/\//i.test(pu) || seen.has(pu)) continue;
    seen.add(pu);
    added.push({
      url: pu,
      type: /\.m3u8/i.test(pu) ? "hls" : (/\.mpd/i.test(pu) ? "dash" : "file"),
      canonical: true,
      headers: playerHdrs,
      duration: (lr && lr.duration) || 0,
    });
  }
  return [...added, ...out];
}

// Best first: the player's own stream, then HLS, DASH, files. Playlists keep the order they were
// caught in (the master comes first); files go by the viewer's quality preference.
function orderSources(sources, score) {
  const rank = (s) => (s.type === "hls" ? 0 : s.type === "dash" ? 1 : 2);
  return [...sources].sort((a, b) =>
    (b.canonical ? 1 : 0) - (a.canonical ? 1 : 0)
    || rank(a) - rank(b)
    || (rank(a) === 2 && score ? score(b.res || b.url) - score(a.res || a.url) : 0));
}

// The length of the chosen video, not of whatever the page happens to be playing (a hover preview or
// an ad is much shorter than what the page says its video runs).
function videoLength(source, lr, pm, sources) {
  const told = saneDuration(source && source.duration) || saneDuration(lr && lr.duration);
  const playing = (pm && !isPreviewOrTrailer(pm.currentSrc)) ? saneDuration(pm.d) : 0;
  if (playing && (!told || playing >= told * 0.8)) return playing;
  if (told) return told;
  return Math.max(0, ...(sources || []).map(s => saneDuration(s && s.duration)));
}

// sources: already merged with mergePlayerSources. ladder: {height: url}. height: the viewer's pick.
// score: ranks a quality name or url by the viewer's preference (higher is better).
function pickVideo({ sources = [], ladder = {}, lr = null, pm = null, height = 0, score = null }) {
  const all = (sources || []).filter(s => s && s.url);
  const pageLen = saneDuration(lr && lr.duration);
  const isShort = (s) => isPreviewOrTrailer(s.url)
    || (pageLen >= 180 && saneDuration(s.duration) && s.duration < pageLen * 0.5);
  const full = orderSources(all.filter(s => !isShort(s)), score);

  const heights = Object.keys(ladder || {}).map(Number)
    .filter(h => ladder[h] && !isPreviewOrTrailer(ladder[h]))
    .sort((a, b) => (score ? score(`${b}p`) - score(`${a}p`) : b - a));
  const rung = (height && ladder[height] && !isPreviewOrTrailer(ladder[height])) ? ladder[height]
    : (heights.length ? ladder[heights[0]] : "");
  const element = [pm && pm.currentSrc, pm && pm.url]
    .find(u => /^https?:\/\//i.test(u || "") && !isPreviewOrTrailer(u)) || "";

  let url = rung || (full[0] && full[0].url) || element;
  let trailerOnly = false;
  const ordered = (full.length || rung || element) ? full : orderSources(all, score);
  if (!url && ordered.length) { url = ordered[0].url; trailerOnly = true; }

  const source = ordered.find(s => s.url === url) || ordered[0] || null;
  let type = "";
  if (url) {
    type = (source && source.url === url && source.type)
      || (/\.m3u8/i.test(url) ? "hls" : /\.mpd/i.test(url) ? "dash" : "file");
  }
  return {
    url, type, source, trailerOnly,
    headers: (source && source.headers) || {},
    duration: videoLength(source && source.url === url ? source : null, lr, pm, ordered),
    sources: ordered,
  };
}

function normalizeMediaUrl(u) {
  if (!u || typeof u !== "string") return u;
  let clean = u.replace(/&amp;/g, "&").trim();
  return clean.replace(/([?&]token=)(\d{10})(-[A-Za-z0-9%_\-]+)/i, (match, prefix, ts, rest) => {
    const nowSec = Math.floor(Date.now() / 1000);
    const nowStr = String(nowSec);
    const nowP2 = nowStr.slice(0, 2);
    const nowP3 = nowStr.slice(0, 3);
    let fixed = ts;
    if (ts.startsWith("71") && nowP2 === "17") {
      fixed = "17" + ts.slice(2);
    } else if (ts.startsWith("197") && nowP3 === "179") {
      fixed = "179" + ts.slice(3);
    }
    return `${prefix}${fixed}${rest}`;
  });
}

const pageOf = (u) => String(u || "").split("#")[0];
const fileOf = (u) => String(u || "").split("?")[0].split("/").pop();

// Playlist links expire. What the video's own page offers now replaces an entry's link, but only for
// the same file name at the same length, so an entry never turns into a trailer or another video.
// headersFor(url) gives the headers that go with a link. Returns whether anything changed.
function renewQueueItems(queue, pageUrl, urls, duration, headersFor) {
  const offered = (urls || []).filter(u => /^https?:\/\//i.test(u || "")).map(normalizeMediaUrl);
  let changed = false;
  for (const it of queue || []) {
    if (pageOf(it.url) !== pageOf(pageUrl)) continue;
    const want = saneDuration(it.duration), got = saneDuration(duration);
    if (want && got && Math.abs(got - want) > Math.max(5, want * 0.02)) continue;
    const name = fileOf(it.media);
    // without both lengths a generic playlist name proves nothing
    if (!(want && got) && (!name || /^(master|index|playlist|manifest)\b/i.test(name))) continue;
    const fresh = offered.find(u => fileOf(u) === name && (!isPreviewOrTrailer(u) || isPreviewOrTrailer(it.media)));
    if (!fresh) continue;
    if (Date.now() - (it.renewedAt || 0) > 60000) { it.renewedAt = Date.now(); changed = true; }
    if (fresh === it.media) continue;
    it.media = fresh;
    it.medias = [...new Set([fresh, ...offered])].slice(0, 10);
    delete it.ladder;
    const headers = headersFor && headersFor(fresh);
    if (headers && Object.keys(headers).length) it.headers = headers;
    it.renewedAt = Date.now();
    changed = true;
  }
  return changed;
}
