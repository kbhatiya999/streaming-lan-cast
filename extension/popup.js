// Streaming LAN Cast popup: loopback fetch to the local helper (127.0.0.1:9988).
// CONTROL / TOKEN_HEADER / DETECT_PERM come from constants.js (loaded first in popup.html).
// Pages the helper resolves itself. Everything else goes through the sniffer, which is the general
// path, so this list routes rather than restricts. Matched on the host: a page that carries another
// address in its query string is not that host and must not be routed as if it were.
let SUPPORTED = ["kick.com", "twitch.tv", "youtube.com", "youtu.be"];
function updateSupported(list) {
  if (Array.isArray(list) && list.length) SUPPORTED = list;
}
function isSupported(u) {
  let h;
  try { h = new URL(u).hostname.toLowerCase(); } catch { return false; }
  return SUPPORTED.some(s => h === s || h.endsWith("." + s));
}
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
function isYouTubeUrl(u) {
  let h;
  try { h = new URL(u).hostname.toLowerCase(); } catch { return false; }
  return /(?:^|\.)youtube(?:-nocookie)?\.com$/.test(h) || /(?:^|\.)youtu\.be$/.test(h);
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
function samePageTarget(a, b) {
  if (!a && !b) return true;
  if (!a || !b) return false;
  if (isYouTubeUrl(a) || isYouTubeUrl(b)) {
    const ka = canonicalPageKey(a), kb = canonicalPageKey(b);
    return !!(ka && kb && ka === kb);
  }
  return a === b;
}
const $ = (id) => document.getElementById(id);

let selectedId = null;
let pickerActive = false;
let scanTimer = null;
let statusTimer = null;
let activeUrl = "";
let themeMode = "auto";
let shownWarn = "";       // the cast warning (/status pwarn) already shown in this popup
let suppressUntil = 0;   // ignore casting:false during a quality re-cast (brief proxy gap)
let recastHold = false;  // the next /cast carries a quality the viewer picked: the helper never steps it down
let autoNote = null;     // the quality step the helper last reported, for the "back up" control
let switchUntil = 0;     // switching the cast to the tab in view: keep the picker, don't bounce back
let lastStatus = {};     // the latest /status, for the switch banner and "go to playing tab"
let lockInfo = null;     // casting locked to one device ({host, name}); the helper enforces it
const IN_PANEL = new URLSearchParams(location.search).has("panel");   // docked: stays open across tabs
let pagePos = 0;         // where the page's own player sits, offered as a starting point
let pageDur = 0;         // its runtime, as the page's own player reports it
let pageLive = false;    // the page says it is showing a broadcast that is still running
let pageLiveKnown = false; // ...and has said so, or the opposite, at least once
let pageYtState = "";    // YouTube canonical state: "" | "vod" | "ended_live" | "live" | "upcoming"
let pageBehind = 0;      // how far behind its edge that broadcast is being watched
let castBehind = 0;      // the distance the next cast should open at, for a replayable live source
let castSeekable = false;  // the running cast carries its own timeline, so it can be asked for a moment
let pageWindow = 0;        // how much of its broadcast the page itself offers to move through
let castReplay = false;    // ...and that timeline is one we built, so moving means anchoring it again
let castBehindNow = 0;     // how far behind its edge the page is, for a replay that follows it
let posTick = 0;         // throttles re-reading that position while the popup stays open
let castFrom = -1;       // a point inside the recording to open the cast at, -1 = the live edge
// quality menu state per trigger: current value ("best" or "itag:NNN") + the /qualities format matrix
const qCtx = { quality: { value: "best", matrix: [], qualities: [], renditions: [] }, castQuality: { value: "best", matrix: [], qualities: [], renditions: [], url: "" } };
// the selected device, so /qualities can say which qualities it can play (and why not)
function qDevParams() {
  const d = deviceMap.get(selectedId) && deviceMap.get(selectedId).device;
  return d ? "&device=" + encodeURIComponent(d.host || "") + "&name=" + encodeURIComponent(d.name || "") : "";
}
// a quality the device's profile says it can't play: still offered (profiles can be wrong), marked ⚠
function qWarn(it, why) {
  if (!why) return;
  it.classList.add("qm-no");
  const w = qmk("span", "qm-hint", "⚠");
  w.title = why;
  it.title = why;
  it.appendChild(w);
}
let authToken = "";           // per-install secret shared with the helper (set in options)
const deviceMap = new Map();

const RECAST_SUPPRESS_MS = 11000;   // ignore casting:false this long after a re-cast (helper relaunch grace)
const RECAST_REENABLE_MS = 4000;    // re-enable the dropdown after this (proxy is up by then)

const ICON = {
  auto: '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="9"/><path d="M12 3a9 9 0 0 1 0 18z" fill="currentColor" stroke="none"/></svg>',
  light: '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>',
  dark: '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg>'
};

// ---- i18n ----
function t(key, subs) { return browser.i18n.getMessage(key, subs) || key; }
// For a string that reaches a screen: a missing catalogue entry falls back to readable text, never the key name.
function tOr(key, fallback) { return browser.i18n.getMessage(key) || fallback; }

// ---- inline notice (replaces native alert(): it renders clipped in this 300px popup) ----
let noticeTimer = 0;
function notify(msg, kind) {       // kind: "" = info, "err" = error
  const el = $("notice");
  el.textContent = msg;
  el.classList.toggle("err", kind === "err");
  el.hidden = false;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => { el.hidden = true; }, 7000);
}
// map a /cast failure to a clear message: a known reason -> localized string,
// otherwise the generic "couldn't cast" plus the helper's detail.
const FAIL_KEY = { drm: "errDrm", unplayable: "errStreamUnavailable" };
function castFailMsg(r) {
  if (r && r.reason === "upcoming") return tOr("errUpcoming", "This YouTube premiere/stream is scheduled and has not started yet.");
  const k = r && FAIL_KEY[r.reason];
  if (k) { const m = t(k); if (m && m !== k) return m; }
  return t("errCantCast") + (r && r.error ? "\n" + r.error : "");
}

// ---- theme (auto by default; sun/moon control cycles auto -> light -> dark) ----
function resolveTheme() {
  return themeMode !== "auto" ? themeMode
    : (matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark");
}
function applyTheme() {
  const eff = resolveTheme();
  document.documentElement.setAttribute("data-theme", eff);
  document.documentElement.style.colorScheme = eff;
  const b = $("themeBtn");
  const icon = new DOMParser().parseFromString(ICON[themeMode], "image/svg+xml");
  b.replaceChildren(document.importNode(icon.documentElement, true));
  b.title = t(themeMode === "auto" ? "themeAuto" : themeMode === "light" ? "themeLight" : "themeDark");
}
async function initTheme() {
  themeMode = (await browser.storage.local.get("theme")).theme || "auto";
  applyTheme();
  matchMedia("(prefers-color-scheme: light)").addEventListener("change", () => { if (themeMode === "auto") applyTheme(); });
  $("themeBtn").addEventListener("click", () => {
    themeMode = themeMode === "auto" ? "light" : themeMode === "light" ? "dark" : "auto";
    browser.storage.local.set({ theme: themeMode });
    applyTheme();
  });
}

async function call(path, opts) {
  const init = { cache: "no-store", headers: authToken ? { [TOKEN_HEADER]: authToken } : {} };
  if (opts && opts.method) init.method = opts.method;
  if (opts && opts.json != null) {
    init.body = JSON.stringify(opts.json);
    init.headers["Content-Type"] = "application/json";
  } else if (opts && opts.body != null) {
    init.body = opts.body;
    init.headers["Content-Type"] = "application/x-www-form-urlencoded";
  }
  // A caller that is holding up the first view can cap the wait: a connection to a port nothing
  // listens on is refused immediately on some systems and left hanging on others, and the popup has
  // nothing to show until this answers.
  let timer;
  if (opts && opts.timeoutMs) {
    const ac = new AbortController();
    init.signal = ac.signal;
    timer = setTimeout(() => ac.abort(), opts.timeoutMs);
  }
  let r;
  try { r = await fetch(CONTROL + path, init); }
  finally { clearTimeout(timer); }
  if (r.status === 401 || r.status === 403) {
    const e = new Error("unauthorized"); e.unauthorized = true; throw e;
  }
  return r.json();
}
function whatOf(s) { return (s.title || "").trim() || (s.url || ""); }
// The recording of what this tab is playing, if it has one. The sniffer resolves it in the background
// while the page runs; when it has not got there yet, ask the helper directly rather than offering
// nothing. A page only fetches its recording once the viewer rewinds, so a lookup that comes up empty
// is worth repeating while the picker is open.
let recUrl = "";            // the recording once known; kept for the life of the popup
let recLive = false;        // ...and whether the broadcast it records is still running
let recTried = 0;           // when the last fruitless lookup ran, so retries stay cheap but keep coming
async function tabRecording(tabId) {
  if (recUrl) return recUrl;
  if (Date.now() - recTried < 4000) return "";
  recTried = Date.now();
  const det = await browser.runtime.sendMessage({ cmd: "getDetected", tabId }).catch(() => null);
  if (det && det.rec) return (recUrl = det.rec);
  const srcs = ((det && det.sources) || []).filter(s => s.type === "hls");
  // The helper can name a Kick page's recording on its own, so that page is asked about even
  // before anything crossed the wire.
  let page = "";
  try { page = ((await activeTab()).url || ""); } catch {}
  const kick = /(^|\.)kick\.com$/.test((() => { try { return new URL(page).hostname; } catch { return ""; } })());
  if (!srcs.length && !kick) return "";
  const hs = {};
  if (srcs.length) for (const k of ["Referer", "Origin", "User-Agent"]) { const v = pickHeader(srcs[0].headers, k); if (v) hs[k] = v; }
  const body = "urls=" + encodeURIComponent(JSON.stringify(srcs.map(s => s.url).slice(0, 6)))
             + "&h=" + encodeURIComponent(JSON.stringify(hs))
             + (kick ? "&page=" + encodeURIComponent(page) : "");
  try {
    const r = await call("/recording", { method: "POST", body });
    recLive = !!(r && r.live);
    return (recUrl = (r && r.rec) || "");
  } catch { return ""; }
}
// A point in a recording, spelled out: 45s, 12m 34s, 1h 13m 13s. Empty units are dropped from the
// front, so a short position stays short.
function hms(sec) {
  sec = Math.max(0, Math.floor(sec));
  const h = Math.floor(sec / 3600), m = Math.floor(sec % 3600 / 60), x = sec % 60;
  return h ? h + "h " + m + "m " + x + "s" : m ? m + "m " + x + "s" : x + "s";
}
function view(name) {
  $("booting").hidden = true;            // a real view is up; the first-paint stand-in is done
  setTimeout(renderLibrary, 0);          // the detected-videos list belongs to the picker and casting views
  setTimeout(renderLock, 0);
  $("noHelper").hidden = name !== "noHelper";
  $("needToken").hidden = name !== "needToken";
  $("pickerView").hidden = name !== "picker";
  $("castingView").hidden = name !== "casting";
  if (name === "picker" || name === "casting") placeTuning(name);
}
function setLive(on) { $("title").classList.toggle("live", on); }
function setSpin(on) { $("spin").classList.toggle("on", on); }
function setQSpin(on) { $("castQSpin").classList.toggle("on", on); }
function setPickQSpin(on) { const e = $("qSpin"); if (e) e.classList.toggle("on", on); }   // picker-view quality trigger
function selectedUnresponsive() {
  const rec = selectedId && deviceMap.get(selectedId);
  return !!(rec && rec.device && rec.device.unresponsive);
}
function castEnabled() {
  const disabled = !selectedId || selectedUnresponsive();
  if ($("castBtn")) $("castBtn").disabled = disabled;
  if ($("castQueueBtn")) $("castQueueBtn").disabled = disabled;
  const sc = $("screenCastBtn");
  if (sc) {
    sc.disabled = selectedUnresponsive();
    sc.title = selectedId ? "Cast this tab, DRM video, window, or screen" : "Select a discovered device above first";
  }
}
async function activeTab() {
  const [tb] = await browser.tabs.query({ active: true, currentWindow: true });
  const selfUrl = (browser.runtime && browser.runtime.getURL) ? browser.runtime.getURL("") : "";
  if (tb && selfUrl && tb.url && tb.url.startsWith(selfUrl)) {
    const all = await browser.tabs.query({ currentWindow: true });
    const normal = all.filter(t => t.url && !t.url.startsWith("chrome-extension://") && !t.url.startsWith("chrome://"));
    if (normal.length) return normal[0];
  }
  return tb || {};
}

async function init() {
  let ping;
  try { ping = await call("/ping", { timeoutMs: 2500 }); }
  catch (e) { stopAll(); setLive(false); return view(e && e.unauthorized ? "needToken" : "noHelper"); }
  checkHelperVersion(ping);
  syncHelperUpdates(ping);
  let status = {};
  try { status = await call("/status"); } catch {}
  lastStatus = status;
  lockInfo = status.lock || null;
  loadQueue();
  loadSavedPlaylists();
  refreshShareStatus();
  if (status.casting) {
    showCasting(status.name || status.device || "", whatOf(status), status.url, status.quality, status.strategy, status.playlist);
    renderSeek(status);
    refreshSwitchBanner(status);
    refreshPosition();                 // the point on offer, before the first status tick
  } else await showPicker({ nudge: !IN_PANEL });
  startStatusPoll();
}

// Prompt when the local helper is behind the latest published version. The helper reports `latest`
// (and `min_ext`, the minimum extension that helper needs) from the release manifest, so a helper-only
// release can nudge without shipping a new extension. Only prompt when this extension can actually drive
// that helper: if the latest helper needs a newer extension than this one, stay quiet until the store
// updates the extension. A helper too old to report `latest` falls back to comparing against this
// extension's own version.
function checkHelperVersion(ping) {
  const mm = (v) => { const p = String(v || "").split("."); return (Number(p[0]) || 0) * 1e6 + (Number(p[1]) || 0) * 1e3 + (Number(p[2]) || 0); };
  const helper = ping && ping.version;
  let behind;
  if (ping && ping.latest) {
    const helperOld = !helper || mm(helper) < mm(ping.latest);
    const extOk = !ping.min_ext || mm(browser.runtime.getManifest().version) >= mm(ping.min_ext);
    behind = helperOld && extOk;
  } else {
    behind = !helper || mm(helper) < mm(browser.runtime.getManifest().version);
  }
  // A helper that installs updates itself needs no nudge, unless an install failed or it cannot.
  if (ping && ping.auto_update === true && !ping.auto_update_off && !ping.update_failed) behind = false;
  helperUpdateReady = (ping && ping.update_ready) || "";
  if (!updatingHelper) $("helperOld").hidden = !behind;
}

// "Update it" asks a helper that can replace itself to install the new version now; the notice then
// waits for the restarted helper to report it. An older helper, or one that cannot, gets the
// download page instead.
let helperUpdateReady = "", updatingHelper = false;
async function updateHelperNow() {
  updatingHelper = true;
  const link = $("updateHelperLink");
  link.textContent = t("updatingHelper");
  const stop = (msg) => {
    updatingHelper = false;
    helperUpdateReady = "";                  // the next click opens the download page
    link.textContent = t("updateHelper");
    if (msg) notify(msg, "err");
  };
  let r = {};
  try { r = await call("/update", { method: "POST", body: "" }); } catch {}
  if (!r.ok) {
    if (r.error === "casting") { updatingHelper = false; link.textContent = t("updateHelper"); notify(t("updateBusyMsg"), "err"); }
    else stop(t("updateFailedMsg"));
    return;
  }
  const until = Date.now() + 180000;
  while (Date.now() < until) {
    await new Promise((res) => setTimeout(res, 2000));
    let p = null;
    try { p = await call("/ping", { timeoutMs: 2000 }); } catch {}
    if (p && p.version === r.version) {
      updatingHelper = false;
      link.textContent = t("updateHelper");
      checkHelperVersion(p);
      syncHelperUpdates(p);
      return;
    }
  }
  stop(t("updateFailedMsg"));
}

// Send the update setting chosen in the options to a helper that reports another one (it was not
// running when the option changed), and say once that the helper updated itself.
async function syncHelperUpdates(ping) {
  if (!ping) return;
  let st = {};
  try { st = await browser.storage.local.get(["autoUpdate", "updateSeen"]); } catch {}
  if (typeof st.autoUpdate === "boolean" && typeof ping.auto_update === "boolean" && st.autoUpdate !== ping.auto_update) {
    call("/settings", { method: "POST", body: "auto_update=" + (st.autoUpdate ? "1" : "0") }).catch(() => {});
  }
  const up = ping.updated;
  if (up && up.to && up.to === ping.version && st.updateSeen !== up.to) {
    notify(t("helperUpdatedMsg", [up.to]), "");
    browser.storage.local.set({ updateSeen: up.to }).catch(() => {});
  }
}
function stopAll() { stopScan(); stopStatusPoll(); }

function startStatusPoll() {
  stopStatusPoll();
  statusTimer = setInterval(async () => {
    let s; try { s = await call("/status"); } catch { return; }
    if (s && s.share) updateShareUI(s.share);
    const inCasting = !$("castingView").hidden;
    if (s.pinned_by === "saved" && (s.result === "failed" || s.perror)) {
      const banner = $("savedFailureBanner");
      const text = $("savedFailureText");
      if (banner && text) {
        text.textContent = (t("savedComboFailed") || "Saved combo failed: ") + (s.evidence || s.perror_msg || "error");
        banner.hidden = false;
      }
    }
    // The casting stream's source failed (a signed url expired / a 4xx): stop it and tell the user to
    // reload the page. suppressUntil bounds it to one notice per cast; gated on inCasting so a lingering
    // flag never disturbs the picker.
    if (s.perror && inCasting && Date.now() >= suppressUntil) {
      suppressUntil = Date.now() + RECAST_SUPPRESS_MS;
      try { await call("/stop"); } catch {}
      try { await browser.storage.session.remove("castQuals"); } catch {}
      notify(s.perror_msg || t("errStreamExpired"), "err");
      return showPicker();
    }
    // A problem the helper spotted while the cast keeps going (e.g. the device's profile says it can't
    // decode this codec). Shown once; the profile may be wrong, so the cast isn't stopped.
    if (s.pwarn && inCasting && s.pwarn !== shownWarn) {
      shownWarn = s.pwarn;
      notify("⚠ " + s.pwarn, "err");
    }
    // Two ways a cast can be moved through. One has a recording of the broadcast to switch onto and
    // an edge to come back to. The other carries its own timeline and is simply asked for another
    // moment of itself, which is every finished video and every live stream being replayed: there is
    // no edge to return to there, so that control stays out of it.
    const dv = !!(s.casting && s.dvr);
    const sk = !!(s.casting && s.seekable && !s.dvr);
    // A window built over a recording reports both: the recording it came from and the window it
    // has become, and the window is what the controls move through.
    const replay = !!(s.casting && s.seekable === "replay");
    $("rewindRow").hidden = !(dv || sk);
    // A cast that opened inside a recording because the broadcast is over has no edge to return to.
    $("backLive").hidden = (sk && s.seekable !== "replay") || !!s.nolive;
    // A replay offers the window the broadcast itself keeps, and the window travels with it, so all
    // three controls are points of one thing: its oldest moment, where the page is, and its edge.
    castReplay = replay;
    if (replay) $("backLive").hidden = false;
    if ((dv || sk) && posTick-- <= 0) {   // the page keeps playing, so refresh the point on offer
      posTick = 2;
      refreshPosition();
    }
    castSeekable = sk;
    lastStatus = s;
    if (inCasting) {
      renderSeek(s);
      const playPauseBtn = $("playPauseBtn");
      if (playPauseBtn) {
        const devState = String(s.state || (s.metrics && s.metrics.state) || "").toUpperCase();
        if (devState.includes("PAUSE")) {
          dlnaPaused = true;
          playPauseBtn.textContent = "▶ Play";
        } else {
          dlnaPaused = false;
          playPauseBtn.textContent = "⏸ Pause";
        }
      }
    }
    if ("lock" in s && JSON.stringify(s.lock) !== JSON.stringify(lockInfo)) { lockInfo = s.lock; renderLock(); }
    if (s.casting && inCasting) refreshSwitchBanner(s);
    if (s.casting && !inCasting && Date.now() < switchUntil) return;   // casting the tab in view instead
    if (s.casting && !inCasting) showCasting(s.name || s.device || "", whatOf(s), s.url, s.quality, s.strategy, s.playlist);
    else if (!s.casting && inCasting) { if (Date.now() < suppressUntil) return; showPicker(); }
    else if (s.casting && inCasting) {
      $("castingName").textContent = s.name || s.device || "";
      $("castingTitle").textContent = (Number(s.playlist_count || 0) > 1 && s.queue_mode !== "append" && s.current_track_title)
        ? s.current_track_title
        : whatOf(s);
      updateStrategyDisplay(s.strategy);
      // recover the quality dropdown if state arrived after the view was shown (e.g. helper restart)
      if (s.url && s.url !== qCtx.castQuality.url) populateCastQuality(s.url, s.quality);
      // the helper may have stepped the quality itself: the trigger names what plays now
      else if (s.quality && s.quality !== qCtx.castQuality.value) { qCtx.castQuality.value = s.quality; qSyncTrig("castQuality"); }
      renderAuto(s);
      renderPlaylistStatus(s.playlist);
    }
  }, 1500);
}
function stopStatusPoll() { if (statusTimer) { clearInterval(statusTimer); statusTimer = null; } }

// A quality step the helper took because the TV pulled less than the quality needs: show the
// measured and needed rates and offer the way back up. Without a lower quality to step to, it only
// reports the shortfall.
function renderAuto(s) {
  const note = s && s.auto;
  const box = $("autoNote");
  if (!note || !note.mbps) { autoNote = null; box.hidden = true; return; }
  const same = autoNote && autoNote.from === note.from && autoNote.to === note.to
               && autoNote.mbps === note.mbps && autoNote.need === note.need;
  autoNote = note;
  if (same && !box.hidden) return;
  if (note.to) {
    $("autoText").textContent = t("autoDownMsg", [note.to, String(note.mbps), note.from, String(note.need)]);
    $("autoUp").textContent = t("autoBackBtn", [note.from]);
    $("autoUp").hidden = false;
  } else {
    $("autoText").textContent = t("autoNoLowerMsg", [String(note.mbps), note.from, String(note.need)]);
    $("autoUp").hidden = true;
  }
  box.hidden = false;
}

async function backUpQuality() {
  if (!autoNote || !autoNote.from) return;
  const target = autoNote.from;
  $("autoNote").hidden = true;
  autoNote = null;
  await changeCastQuality(target);
}

// The point the Position control offers while a cast that can be moved is playing: where the page's
// own player currently sits. On a page showing a running broadcast the point worth naming is how far
// back it is being watched, which its own player answers; its position counts from somewhere else
// entirely. Read when the casting view opens and every few seconds after, since the page keeps playing.
// What the page's player reported, in the shape the helper's log keeps: live or not, how far
// behind the edge, the window, then the frames read, where the answer came from, window, behind,
// position, runtime, whether it sits at the edge, and any error reading it.
function pageNote(pm) {
  const live = !!pm.live, behind = live && !pm.atEdge ? (pm.behind || 0) : 0;
  return `${live ? 1 : 0}/${Math.floor(behind)}/${Math.floor(live ? (pm.dvrWindow || 0) : 0)}`
    + `/f${pm.frames || 0}/${pm.liveSrc || "-"}/w${Math.floor(pm.dvrWindow || 0)}/b${Math.floor(pm.behind || 0)}/t${Math.floor(pm.t || 0)}`
    + `/d${pm.d === Infinity ? "inf" : Math.floor(pm.d || 0)}`
    + (pm.atEdge ? `/edge` : ``) + (pm.err ? `/${pm.err}` : ``);
}
// Tell the helper what the page reported, for its log; it answers the ping as it always does.
function tellPage(pm) {
  call(`/ping?pg=${encodeURIComponent(pageNote(pm))}`).catch(() => {});
}
let posBusy = false;
async function refreshPosition() {
  if (posBusy) return;
  posBusy = true;
  try {
    const tb = await activeTab();
    const pm = tb.id != null ? await readPageMedia(tb.id) : { t: 0 };
    tellPage(pm);
    pagePos = pm.t || 0;
    const shown = pm.live ? (pm.atEdge ? 0 : (pm.behind || 0)) : pagePos;
    castBehindNow = pm.live && !pm.atEdge ? (pm.behind || 0) : 0;
    const enough = pm.live ? shown > 60 : shown > 30;
    $("rewindHere").querySelector(".lbl").textContent =
      enough ? hms(shown) : tOr("rewindHere", "Position");
    $("rewindHere").hidden = !enough;      // a page at the edge has no point of its own to offer
  } catch {} finally { posBusy = false; }
}

function formatStrategy(strat) {
  if (!strat) return "";
  const map = {
    "direct-url": "Strategy: Direct CDN Handoff",
    "proxied-hls": "Strategy: Proxied HLS (SegmentCache)",
    "stitched-mp4": "Strategy: Virtual Stitched MP4",
    "dash-mpd": "Strategy: Dynamic DASH MPD",
    "remux-hls": "Strategy: Real-time MPEG-TS Remux",
    "live-pipe": "Strategy: Live MPEG-TS Pipe",
    "auto": "Strategy: Auto-negotiated",
  };
  return map[strat] || `Strategy: ${strat}`;
}

function updateStrategyDisplay(strategy) {
  const el = $("castingStrategy");
  if (!el) return;
  if (strategy) {
    el.textContent = formatStrategy(strategy);
    el.hidden = false;
  } else {
    el.hidden = true;
  }
}

// ---- Video Queue: multi-video playlist creation ----
let castQueue = [];
let queueAppendMode = true;

async function loadQueue() {
  try {
    const res = await browser.storage.local.get(["castQueue", "queueAppendMode", "defaultAppendMode"]);
    castQueue = Array.isArray(res.castQueue) ? res.castQueue : [];
    if (typeof res.queueAppendMode === "boolean") {
      queueAppendMode = res.queueAppendMode;
    } else if (typeof res.defaultAppendMode === "boolean") {
      queueAppendMode = res.defaultAppendMode;
    } else {
      queueAppendMode = true; // default true for Oculus VR compatibility
    }
  } catch {
    castQueue = [];
    queueAppendMode = true;
  }
  const toggle = $("queueAppendToggle");
  if (toggle) {
    toggle.checked = queueAppendMode;
  }
  updateQueueModeDisplay();
  renderQueue();
  if (castQueue.length > 0) {
    try {
      const modeParam = queueAppendMode ? "&mode=append&append_mode=1" : "&mode=playlist";
      const body = "items=" + encodeURIComponent(JSON.stringify(castQueue)) + modeParam;
      call("/queue", { method: "POST", body }).then(pullQueueQuality).catch(() => null);
    } catch {}
  }
}

function updateQueueModeDisplay() {
  const isAppend = queueAppendMode;
  const toggle = $("queueAppendToggle");
  if (toggle) toggle.checked = isAppend;

  const modeAppendBtn = $("modeAppendBtn");
  const modePlaylistBtn = $("modePlaylistBtn");
  if (modeAppendBtn) modeAppendBtn.classList.toggle("sel", isAppend);
  if (modePlaylistBtn) modePlaylistBtn.classList.toggle("sel", !isAppend);

  const castModeAppendBtn = $("castModeAppendBtn");
  const castModePlaylistBtn = $("castModePlaylistBtn");
  if (castModeAppendBtn) castModeAppendBtn.classList.toggle("sel", isAppend);
  if (castModePlaylistBtn) castModePlaylistBtn.classList.toggle("sel", !isAppend);

  const hint = $("queueModeHint");
  if (hint) {
    hint.textContent = isAppend ? "Combines queue into 1 video" : "Next/Prev track buttons";
  }
  const castHint = $("castQueueModeHint");
  if (castHint) {
    castHint.textContent = isAppend ? "Append to timeline" : "Separate track";
  }

  const appendBtn = $("appendCurrentBtn");
  if (appendBtn) {
    appendBtn.textContent = isAppend
      ? (tOr("appendTimelineButton", "+ Append this video to cast timeline (1 video)"))
      : (tOr("appendPlaylistButton", "+ Add this video to playlist (Tracks)"));
  }
  const modeText = $("queueModeText");
  if (modeText) {
    modeText.textContent = isAppend
      ? (t("queueModeAppend") || "Append Mode (1 video)")
      : (t("queueModePlaylist") || "Playlist Mode (separate tracks)");
  }
  const castQueueBtn = $("castQueueBtn");
  if (castQueueBtn && castQueue.length > 0) {
    const baseText = isAppend
      ? (t("queueCastAppend") || "Cast as Combined Video")
      : (t("queueCast") || "Cast Playlist");
    castQueueBtn.textContent = `${baseText} (${castQueue.length} ${castQueue.length === 1 ? "video" : "videos"})`;
  }
}

async function setQueueAppendMode(isAppend) {
  queueAppendMode = !!isAppend;
  const toggle = $("queueAppendToggle");
  if (toggle) toggle.checked = queueAppendMode;
  await browser.storage.local.set({ queueAppendMode }).catch(() => null);
  updateQueueModeDisplay();
  saveQueue();
}

async function saveQueue() {
  try {
    await browser.storage.local.set({ castQueue });
  } catch {}
  try {
    const modeParam = queueAppendMode ? "&mode=append&append_mode=1" : "&mode=playlist";
    const body = "items=" + encodeURIComponent(JSON.stringify(castQueue)) + modeParam;
    call("/queue", { method: "POST", body }).then(pullQueueQuality).catch(() => null);
  } catch {}
  refreshShareStatus();
}

// The helper reads each queued video's real size in the background; show it as it arrives.
let queueQualityTimer = 0;
function pullQueueQuality(tries = 5) {
  if (typeof tries !== "number") tries = 5;
  clearTimeout(queueQualityTimer);
  queueQualityTimer = setTimeout(async () => {
    const r = await call("/queue").catch(() => null);
    if (!r || !Array.isArray(r.items)) return;
    const byId = new Map(r.items.map(x => [x.id, x.res]));
    let changed = false;
    for (const it of castQueue) {
      const res = byId.get(it.id);
      if (res && res !== it.res) { it.res = res; changed = true; }
    }
    if (changed) {
      await browser.storage.local.set({ castQueue }).catch(() => null);
      renderQueue();
    }
    if (tries > 1 && castQueue.some(it => !it.res)) pullQueueQuality(tries - 1);
  }, 2500);
}

async function refreshQueueLinks(pageUrl, urls, duration, headers) {
  if (renewQueueItems(castQueue, pageUrl, urls, duration, () => headers)) { await saveQueue(); renderQueue(); }
}

// The background renews links and auto-saves while this is open; show what it wrote.
browser.storage.onChanged.addListener((ch, area) => {
  if (area !== "local") return;
  if (ch.castQueue && Array.isArray(ch.castQueue.newValue)
      && JSON.stringify(ch.castQueue.newValue) !== JSON.stringify(castQueue)) {
    castQueue = ch.castQueue.newValue;
    renderQueue();
  }
  if (ch.playlistsStamp) loadSavedPlaylists();
});

async function openAllQueuePages() {
  const urls = [...new Set(castQueue.map(it => it.url).filter(isHttpUrl))];
  if (!urls.length) return;
  if (!(await hasDetectPermission())) {
    notify("Turn on source detection first, or opened pages cannot renew their links", "err");
    return;
  }
  notify(`Opening ${urls.length} page(s) to renew links. Press play on any that stays unrenewed.`, "info");
  await browser.runtime.sendMessage({ cmd: "openPages", urls }).catch(() => {});
}

// Every saved playlist in one file that Import reads back. Cookies are left out of the file.
async function backupPlaylists() {
  const r = await call("/playlists").catch(() => null);
  const list = (r && Array.isArray(r.playlists)) ? r.playlists : savedPlaylists;
  if (!list.length) { notify("No saved playlists to back up", "err"); return; }
  const playlists = list.map(pl => Object.assign({}, pl, {
    items: (pl.items || []).map(it => Object.assign({}, it, {
      headers: Object.fromEntries(Object.entries(it.headers || {}).filter(([k]) => k.toLowerCase() !== "cookie")),
    })),
  }));
  const now = new Date();
  triggerFileDownload(JSON.stringify({ version: 1, exported_at: now.toISOString(), playlists }, null, 2),
    `slc-playlists-backup-${now.toISOString().slice(0, 10)}.json`, "application/json;charset=utf-8");
  notify(`Backed up ${playlists.length} playlist(s)`, "info");
}

let shareInfo = null;

async function refreshShareStatus() {
  try {
    const res = await call("/share");
    if (res && res.ok) updateShareUI(res);
  } catch {}
}

function updateShareUI(info) {
  if (!info) return;
  shareInfo = info;
  const running = !!info.running;
  const count = (info && typeof info.count === "number") ? info.count : (castQueue.length || 0);
  const host = (info && info.host) || "192.168.1.15";
  const port = (info && info.port) || 43905;

  const updateSection = (prefix) => {
    const badge = $(prefix + "Badge");
    const toggleBtn = $(prefix + "ToggleBtn");
    const countEl = $(prefix + "Count");
    const infoEl = $(prefix + "Info");

    if (badge) {
      badge.textContent = running ? "ONLINE" : "STOPPED";
      badge.classList.toggle("off", !running);
    }
    if (toggleBtn) {
      toggleBtn.textContent = running ? "🟢 Share Running" : "⚪ Start Share";
      toggleBtn.className = running ? "btn-sm" : "ghost";
      toggleBtn.title = running ? `Running on http://${host}:${port}/desc.xml. Click to stop.` : "Click to start DLNA Network Share for 4XVR";
    }
    if (countEl) countEl.textContent = String(count);
    if (infoEl) {
      infoEl.innerHTML = running
        ? `📁 Open 4XVR ➔ Network ➔ <b>Streaming LAN Cast</b> (${count} ${count === 1 ? "video" : "videos"})`
        : `📁 Network Share is stopped. Click Start Share to browse queue in 4XVR.`;
    }
  };

  updateSection("share");
  updateSection("castShare");
}

async function toggleShare() {
  const isRunning = !!(shareInfo && shareInfo.running);
  const ep = isRunning ? "/share/stop" : "/share/start";
  try {
    const res = await call(ep, { method: "POST" });
    if (res) updateShareUI(res);
    notify(isRunning ? "📡 DLNA Network Share stopped." : "📡 DLNA Network Share started! Open 4XVR Network tab.", "info");
  } catch (e) {
    notify("Error updating share: " + ((e && e.message) || e), "error");
  }
}

async function refreshShare() {
  try {
    const res = await call("/share/refresh", { method: "POST" });
    if (res) updateShareUI(res);
    notify("📡 4XVR Network Share refreshed! Check 4XVR Network tab.", "info");
  } catch (e) {
    notify("Error refreshing share: " + ((e && e.message) || e), "error");
  }
}

function heightToShortLabel(h) {
  return h >= 3840 ? "8K" : h >= 3000 ? "6K" : h >= 2500 ? "5K" : h >= 2000 ? "4K" : h >= 1400 ? "2K" : `${h}p`;
}

function resolveQueueItemQuality(it) {
  if (!it) return "";
  const q = (it.quality || "").trim();
  if (q && q.toLowerCase() !== "best" && q.toLowerCase() !== "auto") {
    const h = qualityRank(q);
    return h > 0 ? heightToShortLabel(h) : formatQualityTag(q);
  }
  if (it.res) {
    const h = qualityRank(it.res);
    return h > 0 ? heightToShortLabel(h) : it.res;
  }
  const lad = it.ladder || {};
  const hs = Object.keys(lad).map(Number).filter(n => n > 0).sort((a, b) => qualityScore(b, cachedPrefOrder) - qualityScore(a, cachedPrefOrder));
  if (hs.length) return heightToShortLabel(hs[0]);
  const inferred = inferResBadge(0, 0, it.media || (it.medias && it.medias[0]) || "");
  if (inferred) {
    const h = qualityRank(inferred);
    return h > 0 ? heightToShortLabel(h) : inferred;
  }
  return "";
}

function renderQueue() {
  const countEl = $("queueCount");
  const emptyEl = $("queueEmpty");
  const listEl = $("queueList");
  const clearBtn = $("clearQueueBtn");
  const castQueueBtn = $("castQueueBtn");
  const playQueueBtn = $("playQueueBtn");
  const playQueueLbl = $("playQueueBtnLabel");
  const vrHint = $("queueVrHint");

  if (!countEl) return;
  countEl.textContent = String(castQueue.length);

  if (castQueue.length === 0) {
    if (emptyEl) emptyEl.hidden = false;
    if (listEl) { listEl.hidden = true; listEl.replaceChildren(); }
    if (clearBtn) clearBtn.hidden = true;
    if ($("renewLinksBtn")) $("renewLinksBtn").hidden = true;
    if (castQueueBtn) castQueueBtn.hidden = true;
    if (playQueueBtn) playQueueBtn.hidden = true;
    if (vrHint) vrHint.hidden = true;
    return;
  }

  if (emptyEl) emptyEl.hidden = true;
  if (clearBtn) clearBtn.hidden = false;
  if ($("renewLinksBtn")) $("renewLinksBtn").hidden = false;
  if (vrHint) vrHint.hidden = false;
  if (playQueueBtn) {
    playQueueBtn.hidden = false;
    if (playQueueLbl) {
      playQueueLbl.textContent = queueAppendMode && castQueue.length > 1
        ? `Play Appended Video in Extension (${castQueue.length} parts)`
        : "Play Queue in Extension";
    }
  }
  if (castQueueBtn) {
    castQueueBtn.hidden = false;
    const isAppend = queueAppendMode;
    const baseText = isAppend
      ? (t("queueCastAppend") || "Cast as Combined Video")
      : (t("queueCast") || "Cast Playlist");
    castQueueBtn.textContent = `${baseText} (${castQueue.length} ${castQueue.length === 1 ? "video" : "videos"})`;
  }

  if (listEl) {
    listEl.hidden = false;
    listEl.replaceChildren();
    castQueue.forEach((it, idx) => {
      const itemEl = document.createElement("div");
      itemEl.className = "queue-item";

      const infoEl = document.createElement("div");
      infoEl.className = "queue-item-info";

      const qBadge = resolveQueueItemQuality(it);
      const lad = it.ladder || {};
      const ladHeights = Object.keys(lad).map(Number).filter(n => n > 0).sort((a, b) => b - a);

      const titleRow = document.createElement("div");
      titleRow.className = "queue-item-title-row";

      const titleEl = document.createElement("div");
      titleEl.className = "queue-item-title";
      titleEl.textContent = `${idx + 1}. ${it.title || it.url}`;
      titleRow.appendChild(titleEl);

      if (qBadge) {
        const qb = document.createElement("span");
        qb.className = "badge-res";
        qb.textContent = qBadge;
        titleRow.appendChild(qb);
      }

      const metaEl = document.createElement("div");
      metaEl.className = "queue-item-meta";
      const dur = Number(it.duration) || 0;
      const isAuto = !it.quality || it.quality === "best" || it.quality === "auto";
      const qualMeta = qBadge ? (isAuto ? `Auto (${qBadge})` : qBadge) : (isAuto ? "" : it.quality);
      metaEl.textContent = [dur > 0 ? clock(dur) : "VOD", qualMeta, siteOf(it.url),
        it.renewedAt ? `✓ renewed ${ago(it.renewedAt)}` : ""].filter(Boolean).join(" · ");
      metaEl.title = it.url || "";

      infoEl.appendChild(titleRow);
      infoEl.appendChild(metaEl);

      const btnGroup = document.createElement("div");
      btnGroup.style.display = "flex";
      btnGroup.style.gap = "3px";
      btnGroup.style.alignItems = "center";

      if (ladHeights.length > 1) {
        const qSel = document.createElement("select");
        qSel.className = "queue-qsel";
        qSel.setAttribute("aria-label", "Queued video quality");
        const bestH = [...ladHeights].sort((a, b) => qualityScore(b, cachedPrefOrder) - qualityScore(a, cachedPrefOrder))[0];
        const autoOpt = document.createElement("option");
        autoOpt.value = "best";
        autoOpt.textContent = `Auto (${heightToShortLabel(bestH)})`;
        qSel.appendChild(autoOpt);
        for (const h of ladHeights) {
          const opt = document.createElement("option");
          const lbl = heightToShortLabel(h);
          opt.value = lbl;
          opt.textContent = lbl;
          qSel.appendChild(opt);
        }
        const curH = (it.quality && it.quality !== "best" && it.quality !== "auto") ? qualityRank(it.quality) : 0;
        const curLbl = curH > 0 ? heightToShortLabel(curH) : "best";
        qSel.value = [...qSel.options].some(o => o.value === curLbl) ? curLbl : "best";
        qSel.addEventListener("change", async () => {
          const picked = qSel.value || "best";
          const pickedH = picked !== "best" ? qualityRank(picked) : bestH;
          it.quality = picked;
          if (pickedH && lad[pickedH]) {
            it.media = normalizeMediaUrl(lad[pickedH]);
            it.res = heightToShortLabel(pickedH);
            const ordered = [it.media, ...ladHeights.map(h => normalizeMediaUrl(lad[h]))].filter(Boolean);
            it.medias = [...new Set(ordered)];
          }
          await saveQueue();
          renderQueue();
        });
        btnGroup.appendChild(qSel);
      }

      if (isHttpUrl(it.url)) {
        const openBtn = document.createElement("button");
        openBtn.type = "button";
        openBtn.className = "queue-item-move";
        openBtn.textContent = "↗";
        openBtn.title = `Open page: ${it.url}`;
        openBtn.addEventListener("click", () => browser.tabs.create({ url: it.url, active: false }));
        btnGroup.appendChild(openBtn);
      }

      const upBtn = document.createElement("button");
      upBtn.type = "button";
      upBtn.className = "queue-item-move";
      upBtn.textContent = "▲";
      upBtn.title = "Move Up";
      upBtn.disabled = idx === 0;
      upBtn.addEventListener("click", () => moveQueueItem(idx, -1));

      const downBtn = document.createElement("button");
      downBtn.type = "button";
      downBtn.className = "queue-item-move";
      downBtn.textContent = "▼";
      downBtn.title = "Move Down";
      downBtn.disabled = idx === castQueue.length - 1;
      downBtn.addEventListener("click", () => moveQueueItem(idx, 1));

      const playItemBtn = document.createElement("button");
      playItemBtn.type = "button";
      playItemBtn.className = "queue-item-remove";
      playItemBtn.textContent = "▶";
      playItemBtn.title = "Play in Extension";
      playItemBtn.addEventListener("click", () => {
        const picked = pickPlayableExtensionUrl(it.media || it.url, it.medias);
        playInExtension(picked || it.url, it.title, qBadge, it.headers, it.medias, it.url, it.duration || 0, {
          quality: it.quality || "best",
        });
      });

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "queue-item-remove";
      delBtn.textContent = "×";
      delBtn.title = "Remove";
      delBtn.addEventListener("click", () => removeFromQueue(idx));

      btnGroup.appendChild(upBtn);
      btnGroup.appendChild(downBtn);
      btnGroup.appendChild(playItemBtn);
      btnGroup.appendChild(delBtn);

      itemEl.appendChild(infoEl);
      itemEl.appendChild(btnGroup);
      listEl.appendChild(itemEl);
    });
  }
}

function queueAddedMsg(count) {
  if (count === 1) return "Added to queue (1 video)";
  const raw = t("queueAdded", [String(count)]);
  if (raw && raw !== "queueAdded" && !/\(\s*videos\)/.test(raw)) {
    return raw.replace("{0}", count).replace("$COUNT$", count);
  }
  return `Added to queue (${count} videos)`;
}

async function addToQueue(tabArg, quiet) {
  const other = !!(tabArg && tabArg.id != null && typeof tabArg.url === "string");
  const tb = other ? tabArg : await activeTab();
  const url = tb.url || "";
  let media = "", headers = {}, dur = 0;
  // the quality picker and manual link belong to the tab in front; other tabs get the best
  const supplied = other ? "" : manualMedia();
  const title = supplied ? tOr("manualTitle", "Stream") : ((tb.title || "").trim() || url);

  const det = await browser.runtime.sendMessage({ cmd: "getDetected", tabId: tb.id }).catch(() => null);
  let lr = null;
  try {
    lr = await readPageLadder(tb.id);
  } catch {}
  const ladObj = effectivePageLadder(lr, url);
  const hs = Object.keys(ladObj).map(Number).sort((a, b) => qualityScore(b, cachedPrefOrder) - qualityScore(a, cachedPrefOrder));
  const ladderRungs = hs.map(h => ladObj[h]).filter(Boolean);

  if (supplied) {
    media = supplied;
    const seen = (det && det.sources || []).find(s => s.headers && Object.keys(s.headers).length);
    headers = (seen && seen.headers) || {};
  }
  let pick = null;
  if (!supplied && !isSupported(url)) {
    const pageVideo = await readPageMedia(tb.id).catch(() => null);
    const pickedQ = other ? "best" : qCtx.quality.value;
    pick = pickVideo({
      sources: mergePlayerSources((det && det.sources) || [], lr, url), ladder: ladObj, lr, pm: pageVideo,
      height: pickedQ && pickedQ !== "best" ? qualityRank(pickedQ) : 0, score: prefScore,
    });
    // a lone preview is not the video: leave the media empty so the page itself is resolved
    if (!pick.trailerOnly || (pick.source && pick.source.canonical)) {
      media = pick.url;
      headers = pick.headers;
      dur = pick.duration;
    }
  }

  const pm = await readPageMedia(tb.id).catch(() => null);
  if (!dur && !pick && pm) dur = saneDuration(pm.d);

  const effectiveUrl = (url && (url.startsWith("http://") || url.startsWith("https://"))) ? url : (media || url);
  if (!effectiveUrl) {
    if (!quiet) {
      const hasPerm = await hasDetectPermission();
      notify((!hasPerm && tb.id != null)
        ? tOr("enableDetectHint", "Enable source detection, then reload the page and try again.")
        : (t("noSourceFound") || "No castable video found on this tab"), "err");
    }
    return false;
  }

  if (!headers || !Object.keys(headers).length) {
    try {
      const uObj = new URL(effectiveUrl);
      headers = {
        "Origin": uObj.origin,
        "Referer": tb.url || (uObj.origin + "/")
      };
    } catch {}
  }

  const candidateUrls = [];
  if (media) candidateUrls.push(normalizeMediaUrl(media));
  const others = ladderRungs.length ? ladderRungs
    : (pick ? pick.sources : pickVideo({ sources: (det && det.sources) || [] }).sources).map(x => x.url);
  for (const u of others) {
    const nu = normalizeMediaUrl(u);
    if (nu && !candidateUrls.includes(nu)) candidateUrls.push(nu);
  }

  const pickedQueueQ = (other ? "best" : qCtx.quality.value) || "best";
  const pickedQueueH = pickedQueueQ !== "best" ? qualityRank(pickedQueueQ) : 0;
  const inferredQueueRes = pickedQueueH > 0
    ? heightToShortLabel(pickedQueueH)
    : (inferResBadge(0, 0, media) || (ladderRungs.length ? inferResBadge(0, 0, ladderRungs[0]) : "") || (!other && qCtx.quality.qualities && qCtx.quality.qualities[0]) || "");

  castQueue.push({
    id: Date.now() + "_" + Math.random().toString(36).slice(2, 6),
    url: effectiveUrl,
    media: media || effectiveUrl,
    medias: candidateUrls,
    ladder: Object.keys(ladObj).length ? ladObj : undefined,
    quality: pickedQueueQ,
    res: inferredQueueRes || undefined,
    title: title,
    duration: dur,
    headers: headers,
  });

  if (quiet) return true;
  await saveQueue();
  renderQueue();
  notify(queueAddedMsg(castQueue.length), "info");
  return true;
}

// Every web page open in this window, left to right, skipping ones already in the queue.
async function addAllTabs() {
  const tabs = (await browser.tabs.query({ currentWindow: true }))
    .filter(x => /^https?:/i.test(x.url || ""))
    .sort((a, b) => a.index - b.index);
  const have = new Set(castQueue.map(q => String(q.url || "").split("#")[0]));
  let added = 0, skipped = 0;
  for (const tb of tabs) {
    if (have.has(tb.url.split("#")[0])) { skipped++; continue; }
    try {
      if (await addToQueue(tb, true)) { added++; have.add(tb.url.split("#")[0]); }
    } catch {}
  }
  if (added) { await saveQueue(); renderQueue(); }
  notify(added ? `Added ${added} tab${added === 1 ? "" : "s"} to the queue` + (skipped ? ` (${skipped} already there)` : "")
    : (skipped ? "Those tabs are already in the queue" : "No web pages open in this window"), added ? "info" : "err");
}

async function removeFromQueue(idx) {
  if (idx >= 0 && idx < castQueue.length) {
    castQueue.splice(idx, 1);
    await saveQueue();
    renderQueue();
  }
}

async function moveQueueItem(idx, delta) {
  const target = idx + delta;
  if (idx < 0 || idx >= castQueue.length || target < 0 || target >= castQueue.length) return;
  const [moved] = castQueue.splice(idx, 1);
  castQueue.splice(target, 0, moved);
  await saveQueue();
  renderQueue();
}

async function clearQueue() {
  await browser.storage.local.remove("queuePlaylistId").catch(() => null);   // the saved copy stays
  castQueue = [];
  await saveQueue();
  renderQueue();
  notify(t("queueCleared") || "Queue cleared", "info");
}

// ---- Saved Playlists & Multiple Playlist Management ----
let savedPlaylists = [];
let activePlaylistId = "";
let playlistNamePromptMode = ""; // "save" | "new" | "rename"

async function cacheSavedPlaylistsLocal() {
  try {
    await browser.storage.local.set({ savedPlaylists, activePlaylistId });
  } catch {}
}

async function loadSavedPlaylists() {
  try {
    const cached = await browser.storage.local.get(["savedPlaylists", "activePlaylistId"]);
    if (Array.isArray(cached.savedPlaylists)) savedPlaylists = cached.savedPlaylists;
    if (typeof cached.activePlaylistId === "string") activePlaylistId = cached.activePlaylistId;
  } catch {}
  renderSavedPlaylists();
  try {
    const res = await call("/playlists");
    if (res && res.ok && Array.isArray(res.playlists)) {
      savedPlaylists = res.playlists;
      if (activePlaylistId && !savedPlaylists.some(p => p.id === activePlaylistId)) {
        activePlaylistId = "";
      }
      await cacheSavedPlaylistsLocal();
      renderSavedPlaylists();
    }
  } catch {}
}

function renderSavedPlaylists() {
  const countEl = $("savedPlaylistsCount");
  const sel = $("savedPlaylistSelect");
  const actions = $("savedPlaylistActions");
  if (!sel) return;

  if (countEl) countEl.textContent = String(savedPlaylists.length);

  const prevVal = activePlaylistId || sel.value || "";
  sel.replaceChildren();
  const placeholder = document.createElement("option");
  placeholder.value = "";
  placeholder.textContent = savedPlaylists.length
    ? "— Select saved playlist —"
    : "— No saved playlists yet —";
  sel.appendChild(placeholder);

  for (const pl of savedPlaylists) {
    const opt = document.createElement("option");
    opt.value = pl.id;
    const cnt = typeof pl.item_count === "number" ? pl.item_count : ((pl.items && pl.items.length) || 0);
    const modeTag = (pl.mode || "append") === "append" ? "Append" : "Tracks";
    opt.textContent = `${pl.name} (${cnt} · ${modeTag})`;
    sel.appendChild(opt);
  }

  if (prevVal && savedPlaylists.some(p => p.id === prevVal)) {
    sel.value = prevVal;
    activePlaylistId = prevVal;
  } else {
    sel.value = "";
    activePlaylistId = "";
  }
  if (actions) actions.hidden = !activePlaylistId;
}

function openPlaylistNamePrompt(mode) {
  const panel = $("playlistNamePrompt");
  const label = $("playlistNamePromptLabel");
  const inp = $("playlistNameInput");
  const overBtn = $("playlistNameOverwriteBtn");
  const importPanel = $("playlistImportPanel");
  if (!panel || !inp) return;
  if (importPanel) importPanel.hidden = true;

  playlistNamePromptMode = mode;
  const activePl = savedPlaylists.find(p => p.id === activePlaylistId);
  if (mode === "rename") {
    if (!activePl) return;
    if (label) label.textContent = `Rename "${activePl.name}"`;
    inp.value = activePl.name;
    if (overBtn) overBtn.hidden = true;
  } else if (mode === "new") {
    if (label) label.textContent = "Create New Playlist";
    inp.value = "";
    if (overBtn) overBtn.hidden = true;
  } else {
    if (label) label.textContent = "Save Current Queue as Playlist";
    inp.value = activePl ? activePl.name : `Playlist ${savedPlaylists.length + 1}`;
    if (overBtn) {
      overBtn.hidden = !activePl;
      if (activePl) overBtn.textContent = `Overwrite`;
    }
  }
  panel.hidden = false;
  inp.focus();
  inp.select();
}

function closePlaylistNamePrompt() {
  const panel = $("playlistNamePrompt");
  if (panel) panel.hidden = true;
  playlistNamePromptMode = "";
}

async function confirmPlaylistNamePrompt(overwriteExisting = false) {
  const inp = $("playlistNameInput");
  const name = ((inp && inp.value) || "").trim();
  if (!name) {
    notify("Please enter a playlist name.", "err");
    return;
  }

  const mode = queueAppendMode ? "append" : "playlist";
  if (playlistNamePromptMode === "rename") {
    const pid = activePlaylistId;
    if (!pid) return;
    try {
      const r = await call("/playlists/update", { method: "POST", json: { id: pid, name } });
      if (r && r.ok) {
        savedPlaylists = Array.isArray(r.playlists) ? r.playlists : savedPlaylists;
        await cacheSavedPlaylistsLocal();
        renderSavedPlaylists();
        closePlaylistNamePrompt();
        notify(`Renamed playlist to "${name}"`, "info");
        return;
      }
      notify((r && r.error) || "Failed to rename playlist", "err");
    } catch {
      const target = savedPlaylists.find(p => p.id === pid);
      if (target) {
        target.name = name;
        target.updated_at = Date.now() / 1000;
        await cacheSavedPlaylistsLocal();
        renderSavedPlaylists();
        closePlaylistNamePrompt();
        notify(`Renamed playlist locally to "${name}"`, "info");
      }
    }
    return;
  }

  const isNewEmpty = playlistNamePromptMode === "new";
  const itemsToSave = isNewEmpty ? [] : castQueue;
  const targetId = overwriteExisting && activePlaylistId ? activePlaylistId : undefined;

  try {
    const r = await call("/playlists", {
      method: "POST",
      json: {
        id: targetId,
        name,
        mode,
        items: itemsToSave,
        overwrite: !!overwriteExisting,
      },
    });
    if (r && r.ok && r.playlist) {
      savedPlaylists = Array.isArray(r.playlists) ? r.playlists : [...savedPlaylists, r.playlist];
      activePlaylistId = r.playlist.id;
      await browser.storage.local.set({ queuePlaylistId: r.playlist.id }).catch(() => null);
      if (isNewEmpty) {
        castQueue = [];
        await saveQueue();
        renderQueue();
      }
      await cacheSavedPlaylistsLocal();
      renderSavedPlaylists();
      closePlaylistNamePrompt();
      notify(isNewEmpty ? `Created playlist "${r.playlist.name}"` : `Saved "${r.playlist.name}" (${itemsToSave.length} videos)`, "info");
    } else {
      notify((r && r.error) || "Failed to save playlist", "err");
    }
  } catch {
    const now = Date.now() / 1000;
    const localPl = {
      id: targetId || (name.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || ("pl-" + Date.now())),
      name,
      mode,
      items: [...itemsToSave],
      item_count: itemsToSave.length,
      created_at: now,
      updated_at: now,
    };
    if (overwriteExisting && targetId) {
      const idx = savedPlaylists.findIndex(p => p.id === targetId);
      if (idx >= 0) savedPlaylists[idx] = localPl;
      else savedPlaylists.push(localPl);
    } else {
      savedPlaylists.push(localPl);
    }
    activePlaylistId = localPl.id;
    if (isNewEmpty) {
      castQueue = [];
      await saveQueue();
      renderQueue();
    }
    await cacheSavedPlaylistsLocal();
    renderSavedPlaylists();
    closePlaylistNamePrompt();
    notify(`Saved "${name}" locally (helper offline)`, "info");
  }
}

async function loadSavedPlaylistIntoQueue(pid, castAfter = false) {
  if (!pid) return;
  let pl = null;
  try {
    const r = await call("/playlists/load", { method: "POST", json: { id: pid } });
    if (r && r.ok && r.playlist) {
      pl = r.playlist;
    }
  } catch {
    pl = savedPlaylists.find(p => p.id === pid) || null;
  }
  if (!pl) {
    notify("Saved playlist not found", "err");
    return;
  }
  activePlaylistId = pl.id;
  castQueue = Array.isArray(pl.items) ? pl.items.map(it => ({ ...it })) : [];
  queueAppendMode = (pl.mode || "append") === "append";
  await browser.storage.local.set({ castQueue, queueAppendMode, activePlaylistId, queuePlaylistId: pl.id }).catch(() => null);
  updateQueueModeDisplay();
  renderQueue();
  renderSavedPlaylists();
  refreshShareStatus();
  notify(`Loaded "${pl.name}" (${castQueue.length} ${castQueue.length === 1 ? "video" : "videos"})`, "info");
  if (castAfter && castQueue.length > 0) {
    await castQueueVideos();
  }
}

async function deleteSelectedPlaylist() {
  const pid = activePlaylistId;
  if (!pid) return;
  const pl = savedPlaylists.find(p => p.id === pid);
  try {
    const r = await call("/playlists/delete", { method: "POST", json: { id: pid } });
    if (r && r.ok) {
      savedPlaylists = Array.isArray(r.playlists) ? r.playlists : savedPlaylists.filter(p => p.id !== pid);
      activePlaylistId = "";
      await cacheSavedPlaylistsLocal();
      renderSavedPlaylists();
      notify(`Deleted "${(pl && pl.name) || pid}"`, "info");
      return;
    }
    notify((r && r.error) || "Failed to delete playlist", "err");
  } catch {
    savedPlaylists = savedPlaylists.filter(p => p.id !== pid);
    activePlaylistId = "";
    await cacheSavedPlaylistsLocal();
    renderSavedPlaylists();
    notify(`Deleted "${(pl && pl.name) || pid}" locally`, "info");
  }
}

function triggerFileDownload(content, filename, mimeType) {
  const blob = new Blob([content], { type: mimeType });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1500);
}

async function exportPlaylists(fmt) {
  const pid = activePlaylistId || "";
  const activePl = savedPlaylists.find(p => p.id === pid);
  const baseName = activePl ? activePl.id : "slc-playlists";
  const ext = fmt === "m3u" ? "m3u8" : "json";
  try {
    const tok = authToken || ((await browser.storage.local.get(["token"])).token || "");
    const headers = tok ? { [TOKEN_HEADER]: tok } : {};
    const qs = `?format=${encodeURIComponent(fmt)}` + (pid ? `&id=${encodeURIComponent(pid)}` : "");
    const resp = await fetch(`${CONTROL}/playlists/export${qs}`, { cache: "no-store", headers });
    if (resp.ok) {
      if (fmt === "m3u") {
        const text = await resp.text();
        triggerFileDownload(text, `${baseName}.m3u8`, "audio/x-mpegurl;charset=utf-8");
      } else {
        const data = await resp.json();
        const cleanBundle = { version: data.version || 1, exported_at: data.exported_at, playlists: data.playlists || [] };
        triggerFileDownload(JSON.stringify(cleanBundle, null, 2), `${baseName}.json`, "application/json;charset=utf-8");
      }
      notify(`Exported ${activePl ? `"${activePl.name}"` : "all playlists"} as .${ext}`, "info");
      return;
    }
  } catch {}

  // Offline local fallback export
  const list = activePl ? [activePl] : savedPlaylists;
  if (!list.length) {
    notify("No saved playlists to export", "err");
    return;
  }
  if (fmt === "m3u") {
    const lines = ["#EXTM3U"];
    if (list.length === 1) lines.push(`#PLAYLIST:${list[0].name}`);
    for (const pl of list) {
      for (const it of (pl.items || [])) {
        const dur = Math.max(0, Math.round(Number(it.duration) || 0));
        const title = String(it.title || it.url || "Video").replace(/[\r\n,]+/g, " ");
        if (list.length > 1) lines.push(`#EXTGRP:${pl.name}`);
        lines.push(`#EXTINF:${dur},${title}`);
        lines.push(it.media || it.url || "");
      }
    }
    triggerFileDownload(lines.join("\n") + "\n", `${baseName}.m3u8`, "audio/x-mpegurl;charset=utf-8");
  } else {
    const bundle = { version: 1, exported_at: new Date().toISOString(), playlists: list };
    triggerFileDownload(JSON.stringify(bundle, null, 2), `${baseName}.json`, "application/json;charset=utf-8");
  }
  notify(`Exported ${activePl ? `"${activePl.name}"` : "all playlists"} locally as .${ext}`, "info");
}

function toggleImportPanel(show) {
  const panel = $("playlistImportPanel");
  const namePrompt = $("playlistNamePrompt");
  if (!panel) return;
  if (namePrompt) namePrompt.hidden = true;
  const shouldShow = typeof show === "boolean" ? show : panel.hidden;
  panel.hidden = !shouldShow;
  if (shouldShow && $("playlistImportText")) $("playlistImportText").focus();
}

async function importPlaylistsFromUI() {
  const fileInp = $("playlistImportFile");
  const textInp = $("playlistImportText");
  const nameInp = $("playlistImportName");
  const collSel = $("playlistImportCollision");

  let rawData = ((textInp && textInp.value) || "").trim();
  let fmt = "auto";
  if (!rawData && fileInp && fileInp.files && fileInp.files[0]) {
    const f = fileInp.files[0];
    rawData = (await f.text()).trim();
    if (/\.m3u8?$/i.test(f.name)) fmt = "m3u";
    else if (/\.json$/i.test(f.name)) fmt = "json";
  }
  if (!rawData) {
    notify("Choose a .json/.m3u/.m3u8 file or paste playlist content.", "err");
    return;
  }

  const customName = ((nameInp && nameInp.value) || "").trim();
  const collision = (collSel && collSel.value) || "rename";
  const body = {
    data: rawData,
    format: fmt,
    collision,
  };
  if (customName) body.name = customName;

  try {
    const r = await call("/playlists/import", { method: "POST", json: body });
    if (r && r.ok) {
      savedPlaylists = Array.isArray(r.playlists) ? r.playlists : savedPlaylists;
      const firstImported = Array.isArray(r.imported) && r.imported[0];
      if (firstImported) activePlaylistId = firstImported.id;
      await cacheSavedPlaylistsLocal();
      renderSavedPlaylists();
      if (textInp) textInp.value = "";
      if (fileInp) fileInp.value = "";
      if (nameInp) nameInp.value = "";
      toggleImportPanel(false);
      if (firstImported && castQueue.length === 0) {
        await loadSavedPlaylistIntoQueue(firstImported.id, false);
      }
      notify(`Imported ${r.count || 0} playlist(s)`, "info");
    } else {
      notify((r && r.error) || "Import failed", "err");
    }
  } catch (err) {
    notify((err && err.unauthorized) ? t("needTokenHint") : ("Import requires helper running: " + ((err && err.message) || err)), "err");
  }
}

async function castQueueVideos() {
  if (!selectedId) {
    notify(tOr("pickDeviceFirst", "Choose a device first"), "err");
    return;
  }
  const dev = deviceMap.get(selectedId) && deviceMap.get(selectedId).device;
  if (!dev) {
    notify(tOr("pickDeviceFirst", "Choose a device first"), "err");
    return;
  }
  if (dev.unresponsive) {
    notify((dev.name || dev.host) + " " + (t("deviceUnresponsive") || "isn't responding: restart its player app"), "err");
    return;
  }
  if (castQueue.length === 0) return;

  const btn = $("castQueueBtn");
  if (btn) btn.disabled = true;
  $("castBtn").disabled = true;

  const it0 = castQueue[0] || {};
  const quality = it0.quality || qCtx.quality.value || "best";
  let castOpts = {};
  try { castOpts = await browser.storage.local.get(["castMeta", "castOthers", "castAwake", "deviceProfile", "forceHls", "deliveryStrategy"]); } catch {}

  const firstUrl = it0.url || it0.media || "";
  const firstMedia = it0.media || "";
  const firstTitle = it0.title || "";
  const firstHeaders = (it0.headers && Object.keys(it0.headers).length) ? JSON.stringify(it0.headers) : "";

  const isAppend = queueAppendMode;
  const modeParam = isAppend ? "&mode=append&append_mode=1" : "&mode=playlist";

  const body =
    `device=${encodeURIComponent(dev.host)}&name=${encodeURIComponent(dev.name)}` +
    `&kind=${encodeURIComponent(dev.kind || "dlna")}&quality=${encodeURIComponent(quality)}` +
    `&url=${encodeURIComponent(firstUrl)}&media=${encodeURIComponent(firstMedia)}&title=${encodeURIComponent(firstTitle)}` +
    (firstHeaders ? `&headers=${encodeURIComponent(firstHeaders)}` : "") +
    (it0.ladder && Object.keys(it0.ladder).length ? `&ladder=${encodeURIComponent(JSON.stringify(it0.ladder))}` : "") +
    `&items=${encodeURIComponent(JSON.stringify(castQueue))}&queue=1` +
    modeParam +
    (castOpts.castOthers ? `&others=1` : ``) +
    (castOpts.deviceProfile && castOpts.deviceProfile !== "auto" ? `&profile=${encodeURIComponent(castOpts.deviceProfile)}` : ``);

  try {
    const r = await call("/cast", { method: "POST", body });
    if (btn) btn.disabled = false;
    castEnabled();
    if (r.ok) {
      const effMode = r.queue_mode || (isAppend ? "append" : "playlist");
      lastStatus = Object.assign({}, lastStatus || {}, {
        casting: true,
        kind: r.kind || dev.kind || "dlna",
        strategy: r.strategy || "",
        queue_mode: effMode,
        current_track: Number(r.current_track || 0),
        current_track_title: r.current_track_title || firstTitle || "",
        playlist_count: Number(r.playlist_count || castQueue.length),
        playlist: r.playlist || castQueue.map((it, idx) => ({ index: idx, url: it.url, title: it.title, duration: it.duration || 0 })),
      });
      showCasting(r.name || dev.name, whatOf(r) || r.title, r.url || firstUrl || "", r.quality || quality, r.strategy || "proxied-hls", lastStatus.playlist);
    } else {
      notify(castFailMsg(r), "err");
    }
  } catch (e) {
    if (btn) btn.disabled = false;
    castEnabled();
    notify(e && e.unauthorized ? t("needTokenHint") : t("errNoHelper"), "err");
  }
}

function renderPlaylistStatus(playlist) {
  const pStatus = $("playlistStatus");
  const navRow = $("trackNavRow");
  const listEl = $("castTrackList");
  const plItems = (Array.isArray(playlist) && playlist.length > 0)
    ? playlist
    : ((lastStatus && Array.isArray(lastStatus.playlist)) ? lastStatus.playlist : []);
  const count = Math.max(
    plItems.length || 0,
    (lastStatus && Number(lastStatus.playlist_count || 0)) || 0,
    1
  );
  const queueMode = (lastStatus && lastStatus.queue_mode) || (queueAppendMode ? "append" : "playlist");
  const isAppend = (queueMode === "append");
  const metricsT = Number((lastStatus && lastStatus.metrics && lastStatus.metrics.t) || 0);
  let curTrack = (lastStatus && typeof lastStatus.current_track === "number")
    ? Number(lastStatus.current_track)
    : Number((lastStatus && lastStatus.current_track) || 0);

  if (isAppend && plItems.length > 1) {
    let ch = 0;
    for (let i = 0; i < plItems.length; i++) {
      if (metricsT + 0.5 >= Number(plItems[i].start_time || 0)) ch = i;
    }
    curTrack = ch;
  }
  const curTitle = isAppend
    ? ((plItems[curTrack] && plItems[curTrack].title) || "")
    : ((lastStatus && lastStatus.current_track_title) || (plItems[curTrack] && plItems[curTrack].title) || "");

  if (count <= 1) {
    if (pStatus) pStatus.hidden = true;
    if (navRow) navRow.hidden = true;
    if (listEl) { listEl.hidden = true; listEl.replaceChildren(); }
    return;
  }

  if (pStatus) {
    pStatus.hidden = false;
    const rawMsg = isAppend
      ? (t("combinedTimeline") || "Combined Timeline: {0} videos (Append Mode)")
      : (t("playlistItems", [String(count)]) || "Playlist: {0} videos");
    $("playlistCount").textContent = "📑 " + rawMsg.replace("{0}", String(count)).replace("$COUNT$", String(count));
  }

  const canChapterSeek = isAppend && !!(lastStatus && lastStatus.seekable === "vod");
  if (navRow) {
    navRow.hidden = isAppend && !canChapterSeek;
    const countLabel = $("trackCountLabel");
    if (countLabel) countLabel.textContent = `${isAppend ? "Chapter" : "Track"} ${curTrack + 1} of ${count}`;
    const titleLabel = $("trackTitleLabel");
    if (titleLabel) titleLabel.textContent = curTitle || "";
    const prevBtn = $("prevTrackBtn");
    if (prevBtn) prevBtn.disabled = (curTrack <= 0);
    const nextBtn = $("nextTrackBtn");
    if (nextBtn) nextBtn.disabled = (curTrack >= count - 1);
  }

  if (listEl) {
    if (plItems.length > 1 && (!isAppend || canChapterSeek)) {
      listEl.hidden = false;
      listEl.replaceChildren();
      plItems.forEach((item, i) => {
        const row = document.createElement("button");
        row.type = "button";
        row.className = "cast-track-item" + (i === curTrack ? " active" : "");
        const idxEl = document.createElement("span");
        idxEl.className = "cast-track-idx";
        idxEl.textContent = (i === curTrack) ? "▶" : `${i + 1}.`;
        const tEl = document.createElement("span");
        tEl.className = "cast-track-title";
        tEl.textContent = item.title || item.url || `Video ${i + 1}`;
        row.append(idxEl, tEl);
        if (i === curTrack + 1) {
          const nxt = document.createElement("span");
          nxt.className = "cast-track-next-badge";
          nxt.textContent = "Next";
          row.appendChild(nxt);
        } else if (Number(item.duration || 0) > 0) {
          const dEl = document.createElement("span");
          dEl.className = "cast-track-dur";
          dEl.textContent = clock(Number(item.duration));
          row.appendChild(dEl);
        }
        row.title = item.title || item.url || "";
        row.addEventListener("click", () => {
          if (isAppend) seekTo(Number(item.start_time || 0));
          else jumpToTrack(i);
        });
        listEl.appendChild(row);
      });
    } else {
      listEl.hidden = true;
      listEl.replaceChildren();
    }
  }
}

function flashAdded(btn) {
  if (!btn) return;
  const orig = btn.textContent;
  btn.textContent = "✓";
  btn.classList.add("added");
  setTimeout(() => {
    btn.textContent = orig;
    btn.classList.remove("added");
  }, 1200);
}

async function navigateTrack(path, actionLabel) {
  if (lastStatus && lastStatus.queue_mode === "append" && Array.isArray(lastStatus.playlist) && lastStatus.playlist.length > 1) {
    if (path === "/next" || path === "/prev") {
      const pl = lastStatus.playlist;
      const metricsT = Number((lastStatus.metrics && lastStatus.metrics.t) || 0);
      let ch = 0;
      for (let i = 0; i < pl.length; i++) {
        if (metricsT + 0.5 >= Number(pl[i].start_time || 0)) ch = i;
      }
      const nextIdx = Math.max(0, Math.min(pl.length - 1, ch + (path === "/next" ? 1 : -1)));
      if (nextIdx !== ch) {
        seekTo(Number(pl[nextIdx].start_time || 0));
        notify(`${actionLabel}: Chapter ${nextIdx + 1}`, "info");
      }
      return;
    }
  }
  const prevBtn = $("prevTrackBtn");
  const nextBtn = $("nextTrackBtn");
  if (prevBtn) prevBtn.disabled = true;
  if (nextBtn) nextBtn.disabled = true;
  try {
    const r = await call(path, { method: "POST" });
    if (r && r.ok) {
      lastStatus = Object.assign({}, lastStatus || {}, {
        current_track: Number(r.current_track || 0),
        current_track_title: r.title || "",
        playlist_count: Number(r.playlist_count || (lastStatus && lastStatus.playlist_count) || 1),
        queue_mode: r.queue_mode || (lastStatus && lastStatus.queue_mode) || "playlist",
        playlist: r.playlist || (lastStatus && lastStatus.playlist) || [],
      });
      if (r.title && $("castingTitle")) $("castingTitle").textContent = r.title;
      notify(`${actionLabel} (Track ${Number(r.current_track || 0) + 1})`, "info");
      renderPlaylistStatus(lastStatus.playlist);
    } else {
      notify((r && (r.error || r.error_detail || r.reason)) || `Failed to switch track`, "err");
      renderPlaylistStatus();
    }
  } catch (err) {
    notify((err && err.unauthorized) ? t("needTokenHint") : ((err && err.message) || "Failed to switch track"), "err");
    renderPlaylistStatus();
  }
}

async function skipNextTrack() {
  return navigateTrack("/next", "Next video");
}

async function skipPrevTrack() {
  return navigateTrack("/prev", "Previous video");
}

async function jumpToTrack(idx) {
  return navigateTrack(`/playlist/jump?index=${encodeURIComponent(String(idx))}`, "Playing");
}

async function onCastAddQueue() {
  const btn = $("castAddQueueBtn");
  const inCasting = !$("castingView").hidden;
  if (inCasting) {
    await castCurrentTab({ append: true });
    flashAdded(btn);
  } else {
    await addToQueue();
    flashAdded(btn);
  }
}

async function onSwitchAddQueue() {
  const btn = $("switchAddQueueBtn");
  await castCurrentTab({ append: true });
  flashAdded(btn);
}

async function addLibraryEntryToQueue(e, btn, quality = "best") {
  const pick = entryPick(e, quality);
  const lad = e.ladder || {};
  const ladKeys = Object.keys(lad).map(Number).sort((a, b) => qualityScore(b, cachedPrefOrder) - qualityScore(a, cachedPrefOrder));
  let media = pick.trailerOnly && !(pick.source && pick.source.canonical) ? "" : pick.url;
  const headers = pick.headers;
  const dur = Number(e.dur || pick.duration) || 0;
  const title = e.title || e.page || "Video";

  if (!media && !e.page) {
    notify(t("noSourceFound") || "No castable video found", "err");
    return;
  }

  const inCasting = !$("castingView").hidden;
  if (inCasting) {
    try {
      const body = `url=${encodeURIComponent(e.page)}&title=${encodeURIComponent(title)}&media=${encodeURIComponent(media)}&quality=${encodeURIComponent(quality || "best")}&duration=${dur}&headers=${encodeURIComponent(JSON.stringify(headers))}` + (Object.keys(lad).length ? `&ladder=${encodeURIComponent(JSON.stringify(lad))}` : ``) + `&append=1`;
      const r = await call("/append", { method: "POST", body });
      if (r && r.ok) {
        lastStatus = Object.assign({}, lastStatus || {}, {
          queue_mode: r.queue_mode || (lastStatus && lastStatus.queue_mode) || "playlist",
          current_track: Number(r.current_track || 0),
          current_track_title: r.current_track_title || "",
          playlist_count: Number(r.playlist_count || 2),
          playlist: r.playlist || (lastStatus && lastStatus.playlist) || [],
        });
        notify(`Added to cast playlist (${r.playlist_count || 2} videos)`, "info");
        flashAdded(btn);
        renderPlaylistStatus(lastStatus.playlist);
      }
    } catch (err) {
      notify(err.message || "Failed to add to cast", "err");
    }
  } else {
    const candidateUrls = [];
    if (media) candidateUrls.push(normalizeMediaUrl(media));
    for (const u of (ladKeys.length ? ladKeys.map(h => lad[h]) : pick.sources.map(x => x.url))) {
      const nu = normalizeMediaUrl(u);
      if (nu && !candidateUrls.includes(nu)) candidateUrls.push(nu);
    }

    const libPickedH = (quality && quality !== "best" && quality !== "auto") ? qualityRank(quality) : 0;
    const libRes = libPickedH > 0
      ? heightToShortLabel(libPickedH)
      : (inferResBadge(0, 0, media) || e.res || "");

    castQueue.push({
      id: Date.now() + "_" + Math.random().toString(36).slice(2, 6),
      url: e.page,
      media: media,
      medias: candidateUrls,
      ladder: Object.keys(lad).length ? lad : undefined,
      quality: quality || "best",
      res: libRes || undefined,
      title: title,
      duration: dur,
      headers: headers,
    });
    await saveQueue();
    renderQueue();
    flashAdded(btn);
    notify(queueAddedMsg(castQueue.length), "info");
  }
}

function showCasting(name, what, url, quality, strategy, playlist) {
  stopScan();
  setLive(true);
  $("castingName").textContent = name;
  $("castingTitle").textContent = what || "";
  $("autoNote").hidden = true;
  updateStrategyDisplay(strategy);
  populateCastQuality(url || "", quality || "best");
  renderPlaylistStatus(playlist);
  view("casting");
}

let lastDetectedTabUrl = "";
let lastDetectedUrl = "";
let lastDetectedMediaUrl = "";
let lastDetectedResBadge = "";
let lastDetectedDim = "";
let lastDetectedDur = 0;
let dlnaPaused = false;

function isHttpUrl(u) {
  return /^https?:\/\//i.test(String(u || "").trim());
}

function resetDetectedState(tabUrl = "") {
  lastDetectedTabUrl = tabUrl || "";
  lastDetectedUrl = "";
  lastDetectedMediaUrl = "";
  lastDetectedResBadge = "";
  lastDetectedDim = "";
  lastDetectedDur = 0;
  pagePos = 0;
  pageDur = 0;
  pageLive = false;
  pageLiveKnown = false;
  pageYtState = "";
  pageBehind = 0;
  pageWindow = 0;
  castBehind = 0;
  castBehindNow = 0;
  castReplay = false;
  castFrom = -1;
  if (qCtx && qCtx.quality) {
    qCtx.quality.ladder = {};
    qCtx.quality.ladderForUrl = "";
    qCtx.quality.upcoming = false;
    qCtx.quality.ytState = "";
  }
}

function formatQualityTag(val) {
  if (!val) return "";
  const s = String(val).trim().toLowerCase();
  if (s === "best") return t("qualityBest") || "Best available";
  if (s === "4320p" || s === "4320" || s === "8k") return "8K (4320p)";
  if (s === "3160p" || s === "3160" || s === "3200p" || s === "6k") return "6K (3160p)";
  if (s === "2880p" || s === "2880" || s === "5k") return "5K (2880p)";
  if (s === "2160p" || s === "2160" || s === "4k" || s === "uhd") return "4K (2160p · UHD)";
  if (s === "1440p" || s === "1440" || s === "2k" || s === "qhd") return "2K (1440p · QHD)";
  if (s === "1080p" || s === "1080" || s === "fhd") return "1080p (Full HD)";
  if (s === "720p" || s === "720" || s === "hd") return "720p (HD)";
  if (s === "480p" || s === "480" || s === "sd") return "480p (SD)";
  if (s === "360p" || s === "360") return "360p";
  if (s === "240p" || s === "240") return "240p";
  if (/^\d{3,4}p?$/.test(s)) return s.endsWith("p") ? s : s + "p";
  return val;
}

function parseDur(val) {
  if (val == null) return 0;
  if (typeof val === "number") return (isFinite(val) && val > 0 && val < 1e7) ? val : 0;
  const s = String(val).trim();
  if (!s) return 0;
  if (/^\d+(?:\.\d+)?$/.test(s)) {
    const n = parseFloat(s);
    return (isFinite(n) && n > 0 && n < 1e7) ? n : 0;
  }
  const iso = s.match(/P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?/i);
  if (iso && (iso[1] || iso[2] || iso[3] || iso[4])) {
    const total = parseFloat(iso[1] || 0) * 86400 + parseFloat(iso[2] || 0) * 3600 + parseFloat(iso[3] || 0) * 60 + parseFloat(iso[4] || 0);
    return (total > 0 && total < 1e7) ? total : 0;
  }
  const clock = s.match(/^(?:(\d+):)?(\d{1,2}):(\d{2})$/);
  if (clock) {
    const ch = clock[1] ? parseInt(clock[1], 10) : 0;
    const cm = parseInt(clock[2], 10);
    const cs = parseInt(clock[3], 10);
    const total = ch * 3600 + cm * 60 + cs;
    return (total > 0 && total < 1e7) ? total : 0;
  }
  return 0;
}

function inferResBadge(h, w, url) {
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
    const filename = clean.split("/").pop() || clean;
    const mFmt = clean.match(/\/(?:format|quality|res)\/(\d{3,4})(?:[^\d]|$)/i);
    if (mFmt) {
      const fh = parseInt(mFmt[1], 10);
      if (fh >= 144 && fh <= 4320) return inferResBadge(fh, 0, null);
    }
    for (const target of [filename, clean]) {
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
        if (minH >= 300) return "360p";
        if (minH >= 200) return "240p";
      }
    }
  }
  return "";
}

function qualityRank(str) {
  const s = String(str || "").toLowerCase();
  if (/(?:[_\W]|^)(?:8k|4320p?)(?:[_\W]|$)/.test(s) || s.startsWith("8k") || s.includes("4320")) return 4320;
  if (/(?:[_\W]|^)(?:6k|3160p?|3200p?)(?:[_\W]|$)/.test(s) || s.startsWith("6k") || s.includes("3160") || s.includes("3200")) return 3160;
  if (/(?:[_\W]|^)(?:5k|2880p?)(?:[_\W]|$)/.test(s) || s.startsWith("5k") || s.includes("2880")) return 2880;
  if (/(?:[_\W]|^)(?:4k|2160p?|2048p?|uhd)(?:[_\W]|$)/.test(s) || s.startsWith("4k") || s.includes("2160") || s.includes("2048") || s === "uhd") return 2160;
  if (/(?:[_\W]|^)(?:2k|1440p?|qhd)(?:[_\W]|$)/.test(s) || s.startsWith("2k") || s.includes("1440") || s === "qhd") return 1440;
  if (/(?:[_\W]|^)(?:1080p?|fhd)(?:[_\W]|$)/.test(s) || s.startsWith("1080") || s === "fhd") return 1080;
  if (/(?:[_\W]|^)(?:720p?|hd)(?:[_\W]|$)/.test(s) || s.startsWith("720") || s === "hd") return 720;
  if (/(?:[_\W]|^)480p?(?:[_\W]|$)/.test(s) || s.startsWith("480") || s === "sd") return 480;
  if (/(?:[_\W]|^)360p?(?:[_\W]|$)/.test(s) || s.startsWith("360")) return 360;
  if (/(?:[_\W]|^)240p?(?:[_\W]|$)/.test(s) || s.startsWith("240")) return 240;
  const m = s.match(/(\d{3,4})p?/);
  return m ? parseInt(m[1], 10) : 0;
}

const DEFAULT_PREF_ORDER = ["6K", "5K", "4K", "1440p", "1080p", "720p", "8K", "480p", "360p", "240p"];
let cachedPrefOrder = null;
let cachedPrefOrderUrl = "";

function normalizeQualityTag(str) {
  const s = String(str || "").trim().toLowerCase();
  if (/(?:[_\W]|^)(?:8k|4320p?)(?:[_\W]|$)/.test(s) || s.startsWith("8k") || s.includes("4320")) return "8K";
  if (/(?:[_\W]|^)(?:6k|3160p?|3200p?)(?:[_\W]|$)/.test(s) || s.startsWith("6k") || s.includes("3160") || s.includes("3200")) return "6K";
  if (/(?:[_\W]|^)(?:5k|2880p?)(?:[_\W]|$)/.test(s) || s.startsWith("5k") || s.includes("2880")) return "5K";
  if (/(?:[_\W]|^)(?:4k|2160p?|2048p?|uhd)(?:[_\W]|$)/.test(s) || s.startsWith("4k") || s.includes("2160") || s.includes("2048") || s === "uhd") return "4K";
  if (/(?:[_\W]|^)(?:2k|1440p?|qhd)(?:[_\W]|$)/.test(s) || s.startsWith("2k") || s.includes("1440") || s === "qhd") return "1440p";
  if (/(?:[_\W]|^)(?:1080p?|fhd)(?:[_\W]|$)/.test(s) || s.startsWith("1080") || s === "fhd") return "1080p";
  if (/(?:[_\W]|^)(?:720p?|hd)(?:[_\W]|$)/.test(s) || s.startsWith("720") || s === "hd") return "720p";
  if (/(?:[_\W]|^)480p?(?:[_\W]|$)/.test(s) || s.startsWith("480") || s === "sd") return "480p";
  if (/(?:[_\W]|^)360p?(?:[_\W]|$)/.test(s) || s.startsWith("360")) return "360p";
  if (/(?:[_\W]|^)240p?(?:[_\W]|$)/.test(s) || s.startsWith("240")) return "240p";
  const m = s.match(/(\d{3,4})p?/);
  return m ? `${m[1]}p` : (str ? String(str).trim() : "");
}

function parsePrefOrder(strOrArr) {
  if (Array.isArray(strOrArr)) return strOrArr.map(normalizeQualityTag).filter(Boolean);
  if (typeof strOrArr === "string" && strOrArr.trim()) {
    return strOrArr.split(/[,>|]/).map(s => normalizeQualityTag(s.trim())).filter(Boolean);
  }
  return DEFAULT_PREF_ORDER;
}

async function getEffectiveQualityPreferences(url) {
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
      if (siteOrder === "6k_vr") return parsePrefOrder("6K, 5K, 4K, 1440p, 1080p, 720p, 8K, 480p, 360p, 240p");
      if (siteOrder === "max_res") return parsePrefOrder("8K, 6K, 5K, 4K, 1440p, 1080p, 720p, 480p, 360p, 240p");
      if (siteOrder === "1080p_first") return parsePrefOrder("1080p, 720p, 1440p, 4K, 480p, 6K, 5K, 8K, 360p, 240p");
      return parsePrefOrder(siteOrder);
    }
    if (st.qualityPrefGlobal) return parsePrefOrder(st.qualityPrefGlobal);
  } catch {}
  return DEFAULT_PREF_ORDER;
}

function qualityScore(str, prefOrder) {
  const norm = normalizeQualityTag(str);
  const order = prefOrder && prefOrder.length ? prefOrder : (cachedPrefOrder || DEFAULT_PREF_ORDER);
  const idx = order.indexOf(norm);
  if (idx !== -1) {
    return 1000000 - (idx * 10000);
  }
  return qualityRank(str);
}

function collectAllQualities(qCtxQuals, detQuals, sources, ladderHeights) {
  const set = new Set();
  const list = [];
  const add = (q) => {
    if (!q) return;
    const s = String(q).trim();
    if (!s || s.toLowerCase() === "best" || s.toLowerCase() === "auto") return;
    const norm = (/^\d{3,4}$/.test(s)) ? `${s}p` : s;
    const r = qualityRank(norm);
    const key = r > 0 ? String(r) : formatQualityTag(norm).toLowerCase();
    if (!set.has(key)) {
      set.add(key);
      list.push(norm);
    }
  };

  if (Array.isArray(qCtxQuals)) for (const q of qCtxQuals) add(q);
  if (Array.isArray(detQuals)) for (const q of detQuals) add(q);
  if (Array.isArray(ladderHeights)) for (const h of ladderHeights) if (h >= 100 && h <= 4320) add(`${h}p`);
  if (Array.isArray(sources)) {
    for (const s of sources) {
      if (s && s.url) {
        const u = String(s.url);
        const mm = u.match(/\/multi=([^/]+)\//);
        if (mm) {
          for (const tok of mm[1].split(",")) {
            const mh = tok.match(/:(\d{3,4})$/) || tok.match(/x(\d{3,4})/) || tok.match(/(\d{3,4})/);
            if (mh) add(`${mh[1]}p`);
          }
        }
        const b = inferResBadge(0, 0, u);
        if (b) add(b);
      }
    }
  }

  list.sort((a, b) => qualityScore(b, cachedPrefOrder) - qualityScore(a, cachedPrefOrder));
  return list;
}

function bestResolvedLabel(id) {
  const c = qCtx[id];
  const cands = [];
  if (c.matrix && c.matrix.length) {
    for (const r of c.matrix) cands.push(formatQualityTag(r.res));
  }
  if (c.renditions && c.renditions.length) {
    for (const r of c.renditions) cands.push(formatQualityTag(r.quality));
  }
  if (c.qualities && c.qualities.length) {
    for (const q of c.qualities) cands.push(formatQualityTag(q));
  }
  if (lastDetectedResBadge) {
    cands.push(lastDetectedResBadge);
  }
  cands.sort((a, b) => qualityScore(b, cachedPrefOrder) - qualityScore(a, cachedPrefOrder));
  const top = cands[0] ? formatQualityTag(cands[0]) : "";
  const base = t("qualityBest") || "Best available";
  return top ? `${base} (${top})` : base;
}

// ---- quality menu: a custom trigger + drill-down (resolution -> codec/range). A native <select>
// can't show the codec/dynamic-range variants, and a floating cascade would clip against the 300px
// popup edge, so each resolution drills down in place. Picks a value the helper casts by itag. ----
function qmk(tag, cls, txt) { const e = document.createElement(tag); if (cls) e.className = cls; if (txt != null) e.textContent = txt; return e; }
function qLabel(id) {
  const c = qCtx[id];
  if (!c.value || c.value === "best") return bestResolvedLabel(id);
  const m = /^itag:(\w+)$/.exec(c.value);
  if (m) for (const r of c.matrix) { const s = r.fps.length === 1; for (const fp of r.fps) for (const o of fp.opts)
    if (o.itag === m[1]) return r.res + "p" + (s ? fp.fps : "") + " · " + o.codec + (o.range === "HDR" ? " HDR" : ""); }
  return formatQualityTag(c.value);
}
function qSyncTrig(id) {
  const b = $(id);
  if (!b) return;
  const val = qCtx[id].value;
  b.dataset.q = val;
  b.querySelector(".qtl").textContent = qLabel(id);
  if (id === "quality") {
    const pillsEl = $("detectedQualPills");
    if (pillsEl) {
      pillsEl.querySelectorAll(".detected-qpill").forEach(el => {
        const isAct = el.dataset.q === val || (val === "best" && el.dataset.best === "1");
        el.classList.toggle("active", isAct);
      });
    }
  }
}
// is the current pick still offered by the freshly-loaded source? (else it should fall back to best)
function qValid(id) {
  const c = qCtx[id], v = c.value;
  if (!v || v === "best") return true;
  const m = /^itag:(\w+)$/.exec(v);
  if (m) { for (const r of c.matrix) for (const fp of r.fps) for (const o of fp.opts) if (o.itag === m[1]) return true; return false; }
  return (c.qualities || []).includes(v);
}
function qMenuRoot(id, menu, onPick) {
  menu.replaceChildren();
  const c = qCtx[id];
  const auto = qmk("div", "qm-item" + (c.value === "best" ? " sel" : "")); auto.appendChild(qmk("span", "qm-l", bestResolvedLabel(id)));
  auto.addEventListener("click", () => onPick("best")); menu.appendChild(auto);
  const flat = c.qualities || [];
  if (c.matrix.length || flat.length) menu.appendChild(qmk("div", "qm-sep"));
  if (c.matrix.length) {                        // YouTube: resolution -> codec/range drill-down
    for (const r of c.matrix) {
      const s = r.fps.length === 1, it = qmk("div", "qm-item");
      it.appendChild(qmk("span", "qm-l", formatQualityTag(r.res) + (s ? " @" + r.fps[0].fps + "fps" : "")));
      const badge = r.res >= 2160 ? "4K" : (r.res >= 1080 ? "HD" : ""); if (badge) it.appendChild(qmk("span", "qm-badge", badge));
      it.appendChild(qmk("span", "qm-chev", "›"));
      it.addEventListener("click", () => qMenuRes(id, menu, r, onPick));
      menu.appendChild(it);
    }
  } else {                                       // other sources (streamlink / direct files): a flat list of qualities
    const whyOf = {};
    for (const r of c.renditions || []) if (!r.playable) whyOf[r.quality] = r.why;
    for (const q of flat) {
      const it = qmk("div", "qm-item" + (c.value === q ? " sel" : ""));
      it.appendChild(qmk("span", "qm-l", formatQualityTag(q)));
      const badge = inferResBadge(0, 0, q);
      if (badge && (badge === "4K" || badge === "8K" || badge === "1080p")) it.appendChild(qmk("span", "qm-badge", badge));
      qWarn(it, whyOf[q]);
      it.addEventListener("click", () => onPick(q));
      menu.appendChild(it);
    }
  }
}
function qMenuRes(id, menu, r, onPick) {
  menu.replaceChildren();
  const s = r.fps.length === 1;
  const back = qmk("div", "qm-back"); back.appendChild(qmk("span", "qm-chev", "‹")); back.appendChild(qmk("span", null, r.res + "p" + (s ? r.fps[0].fps : "")));
  back.addEventListener("click", () => qMenuRoot(id, menu, onPick)); menu.appendChild(back);
  for (const fp of r.fps) for (const o of fp.opts) {
    const val = "itag:" + o.itag, it = qmk("div", "qm-item" + (qCtx[id].value === val ? " sel" : ""));
    it.appendChild(qmk("span", "qm-l", (s ? "" : fp.fps + "p · ") + o.codec + (o.range === "HDR" ? " · HDR" : "")));
    if (o.tbr) it.appendChild(qmk("span", "qm-hint", o.tbr + " Mbps"));
    if (o.playable === false) qWarn(it, o.why);
    it.addEventListener("click", () => onPick(val)); menu.appendChild(it);
  }
}
function qToggleMenu(id, onPick) {
  const menu = $(id + "Menu"), wasOpen = !menu.hidden;
  $("qualityMenu").hidden = true; $("castQualityMenu").hidden = true;
  if (wasOpen) return;
  qCtx[id]._pick = (val) => {
    menu.hidden = true;
    if (val === qCtx[id].value) return;         // no change -> don't re-cast / cut the TV
    qCtx[id].value = val; qSyncTrig(id); onPick(val);
  };
  qMenuRoot(id, menu, qCtx[id]._pick);
  menu.hidden = false;
}
// re-render an already-open menu once the format matrix loads (opened before /qualities came back)
function qRefresh(id) {
  const menu = $(id + "Menu");
  if (menu && !menu.hidden && qCtx[id]._pick) qMenuRoot(id, menu, qCtx[id]._pick);
}

// fill the casting-view quality dropdown from the renditions of the stream being cast
async function populateCastQuality(url, current) {
  qCtx.castQuality.value = current || "best";
  qCtx.castQuality.url = url || "";
  qCtx.castQuality.matrix = [];
  qCtx.castQuality.qualities = [];      // clear stale: a previous cast's list (even from another tab) must not linger
  $("castQualityMenu").hidden = true;   // and close a menu that could still be showing that old list
  qSyncTrig("castQuality");
  if (!url) return;
  setQSpin(true);
  try {
    if (isSupported(url)) {
      const res = await call("/qualities?url=" + encodeURIComponent(url) + qDevParams());
      if ($("castingView").hidden || qCtx.castQuality.url !== url) return;   // view changed / a newer populate won
      qCtx.castQuality.matrix = res.matrix || [];
      qCtx.castQuality.qualities = [...(res.qualities || [])].sort((a, b) => qualityScore(b, cachedPrefOrder) - qualityScore(a, cachedPrefOrder));
      qCtx.castQuality.renditions = res.renditions || [];
    } else {
      // A sniffed site's renditions are fixed for the whole cast, so use the list captured at cast time.
      let cq = null;
      try { cq = (await browser.storage.session.get("castQuals")).castQuals; } catch {}
      if (cq && cq.manual) return;
      if (cq && (cq.url === url || cq.page === url || (cq.qualities && cq.qualities.length)) && (cq.qualities || []).length) {
        if ($("castingView").hidden) return;
        qCtx.castQuality.qualities = [...cq.qualities].sort((a, b) => qualityScore(b, cachedPrefOrder) - qualityScore(a, cachedPrefOrder));
      } else if (qCtx.quality.qualities && qCtx.quality.qualities.length) {
        qCtx.castQuality.qualities = [...qCtx.quality.qualities];
        qCtx.castQuality.matrix = qCtx.quality.matrix || [];
        qCtx.castQuality.renditions = qCtx.quality.renditions || [];
      } else {
        // no stored list -> read the cast page's own renditions
        const tb = await activeTab();
        const [det, lr] = await Promise.all([
          tb ? browser.runtime.sendMessage({ cmd: "getDetected", tabId: tb.id }).catch(() => null) : Promise.resolve(null),
          tb ? readPageLadder(tb.id).catch(() => null) : Promise.resolve(null),
        ]);
        const srcs = mergePlayerSources((det && det.sources) || [], lr, activeUrl);
        const lad = effectivePageLadder(lr, activeUrl);
        const ladHeights = Object.keys(lad).map(Number).sort((a, b) => b - a);
        const topLadUrl = ladHeights.length ? lad[ladHeights[0]] : "";
        const allUrls = [...new Set([...(srcs.map(s => s.url)), ...Object.values(lad)])].filter(Boolean);
        if (allUrls.length || topLadUrl) {
          const primary = srcs[0] || {};
          const hs = {};
          for (const k of ["Referer", "Origin", "User-Agent"]) { const v = pickHeader(primary.headers, k); if (v) hs[k] = v; }
          if (!hs["Referer"] && activeUrl) hs["Referer"] = activeUrl;
          if (!hs["Origin"] && activeUrl) { try { hs["Origin"] = new URL(activeUrl).origin; } catch {} }
          let primaryUrl = primary.url;
          if (!primaryUrl || (topLadUrl && qualityRank(topLadUrl) > qualityRank(primaryUrl))) {
            primaryUrl = topLadUrl || primaryUrl || "";
          }
          const body = "url=" + encodeURIComponent(primaryUrl)
            + "&page_url=" + encodeURIComponent(activeUrl || "")
            + "&h=" + encodeURIComponent(JSON.stringify(hs))
            + "&urls=" + encodeURIComponent(JSON.stringify(allUrls))
            + "&ladder=" + encodeURIComponent(JSON.stringify(lad))
            + "&ladder_download=" + (lr && lr.downloadOnly ? "1" : "0")
            + "&has_video=1" + qDevParams();
          const res = await call("/qualities", { method: "POST", body });
          if ($("castingView").hidden) return;
          qCtx.castQuality.qualities = [...(res.qualities || [])].sort((a, b) => qualityRank(b) - qualityRank(a));
          qCtx.castQuality.renditions = res.renditions || [];
          qCtx.castQuality.matrix = res.matrix || [];
        }
      }
    }
  } catch { return; }
  finally { setQSpin(false); }
  qSyncTrig("castQuality");
  qRefresh("castQuality");
}

// change quality while casting. For a streamlink site the helper re-resolves the picked format in place
// (/quality). For a sniffed site the stream is a fixed per-quality url, so switching means re-casting the
// picked quality's own url. Only the tab actually on the cast page can rebuild that, so guard on it.
async function changeCastQuality(val) {
  const url = qCtx.castQuality.url || "";
  setQSpin(true);
  notify("Switching quality to " + formatQualityTag(val) + "...", "info");
  suppressUntil = Date.now() + RECAST_SUPPRESS_MS;             // cover the helper's ~10s relaunch grace
  try {
    if (url && !isSupported(url)) {
      const tb = await activeTab();
      if (tb && tb.url === url) { qCtx.quality.value = val; recastHold = true; await castCurrentTab(); }   // re-cast at the new quality
    } else {
      await call("/quality?value=" + encodeURIComponent(val) + "&hold=1");
    }
    notify("⚡ Quality set to " + formatQualityTag(val), "info");
  } catch { notify(t("errNoHelper"), "err"); }
  setTimeout(() => setQSpin(false), RECAST_REENABLE_MS);       // proxy is up by then
}

// Offer to start a cast inside the recording, when this tab has one.
// Only an active YouTube live stream (never VOD, ended_live, or upcoming) supports replayable DVR.
async function refreshStartRow() {
  const row = $("startRow");
  const tb = await activeTab();
  if (tb.id == null || !isSupported(tb.url || "")) { row.hidden = true; $("castRow").hidden = false; return; }
  const shown = readPageMedia(tb.id).then(async (pm) => {
    if (pm.settling) {
      tellPage(pm);
      pagePos = 0;
      pageDur = 0;
      pageLive = false;
      pageLiveKnown = false;
      pageYtState = "";
      pageBehind = 0;
      pageWindow = 0;
      $("startAtHere").hidden = true;
      return;
    }
    // For non-YouTube players reporting a finite runtime with position near the end, re-check once
    // in case it is a growing live stream. YouTube reports authoritative vd.isLive directly.
    if (!pm.ytState && !pm.live && Number.isFinite(pm.d) && pm.d > 1 && pm.d - (pm.t || 0) < 60) {
      await new Promise(r => setTimeout(r, 2200));
      const again = await readPageMedia(tb.id).catch(() => null);
      if (again && (again.url || again.ytState)) pm = again;
    }
    tellPage(pm);
    pagePos = pm.t || 0;
    pageDur = pm.d || 0;
    if (pm.ytState) {
      pageYtState = pm.ytState;
      pageLive = (pm.ytState === "live");
      pageLiveKnown = true;
    } else {
      const settled = !!(pm.live || (Number.isFinite(pm.d) && pm.d > 1));
      if (settled) {
        pageLive = !!pm.live;
        pageLiveKnown = true;
      } else if (!pageLiveKnown) {
        pageLive = false;
      }
    }
    // Only active live broadcasts compute behind/dvrWindow; VOD & ended_live stay strictly 0.
    pageBehind = pageLive && !pm.atEdge ? (pm.behind || 0) : 0;
    pageWindow = pageLive ? (pm.dvrWindow || 0) : 0;
    const off = pageLive ? pageBehind : pagePos;
    const enough = pageLive ? pageBehind > 60 : (pageYtState !== "upcoming" && pagePos > 30);
    $("startAtHere").querySelector(".lbl").textContent =
      enough ? hms(off) : tOr("rewindHere", "Position");
    $("startAtHere").hidden = !enough;     // a page at the edge has no point of its own to offer
  }).catch(() => {});
  const rec = await tabRecording(tb.id);
  await shown;
  if (pageYtState === "upcoming") {
    row.hidden = true;
    $("castRow").hidden = false;
    return;
  }
  const ytLiveReplay = pageLive && isYouTubeUrl(tb.url || "") && (pageYtState === "live" || !pageYtState);
  const atPos = !rec && (pageLive
    ? ytLiveReplay && pageBehind > 60
    : Number.isFinite(pageDur) && pageDur > 0 && pagePos > 30);
  $("startAtZero").hidden = !!pageLive && !rec && !ytLiveReplay;
  const kickChannel = /^https?:\/\/(www\.)?kick\.com\/[^/?#]+\/?$/i.test(tb.url || "");
  $("startLive").hidden = !(pageLive || recLive || (kickChannel && !!rec));
  const dev = deviceMap.get(selectedId) && deviceMap.get(selectedId).device;
  const offers = !!(dev && dev.kind === "cast") && (rec || atPos);
  row.hidden = !offers;
  $("castRow").hidden = !!offers;
}

async function ensureMediaDetected(tabId) {
  if (!tabId || tabId < 0) return;
  const det = await detectedSource(tabId);
  if (det) return;
  if (!(browser.scripting && browser.scripting.executeScript)) return;
  try {
    await browser.scripting.executeScript({
      target: { tabId },
      world: "MAIN",
      func: () => {
        try {
          if (window.videojs) {
            const players = typeof window.videojs.getAllPlayers === "function"
              ? window.videojs.getAllPlayers()
              : Object.values(window.videojs.players || {});
            for (const p of players) {
              if (p && p.paused && typeof p.load === "function") {
                try { p.load(); } catch (e) {}
              }
            }
          }
          const videos = document.querySelectorAll("video");
          for (const v of videos) {
            if (v && v.paused && v.readyState === 0 && typeof v.load === "function") {
              try { v.load(); } catch (e) {}
            }
          }
        } catch (e) {}
      }
    });
  } catch (e) {}
}

async function showPicker(opts) {
  // nudge: make the page's paused players load so their stream shows up (ensureMediaDetected). Only on
  // a deliberate open of the popup: the docked panel re-runs this on every tab switch and page load, and
  // nudging there loaded whatever the page had first (a trailer) before the viewer pressed play.
  const nudge = opts && "nudge" in opts ? !!opts.nudge : !IN_PANEL;   // the panel never nudges on its own
  setLive(false);
  view("picker");
  qCtx.castQuality.url = ""; qCtx.castQuality.value = "best";   // reset casting-view menu tracking
  deviceMap.clear(); rowMap.clear(); $("devices").replaceChildren();
  selectedId = (await browser.storage.local.get("lastDevice")).lastDevice || null;
  const tb = await activeTab();
  if (!samePageTarget(tb.url || "", activeUrl)) {
    recUrl = ""; recLive = false; recTried = 0;
    resetDetectedState(tb.url || "");
  }   // another page, another recording
  activeUrl = tb.url || "";
  cachedPrefOrder = await getEffectiveQualityPreferences(activeUrl);
  updateTuneSiteQualDisplay();
  try { mergeDevices((await call("/devices")).devices || []); }
  catch { stopAll(); setLive(false); return view("noHelper"); }
  startScan();
  onPickerDeviceChanged();
  if (nudge) await ensureMediaDetected(tb.id);
  loadQualities();
  refreshDetectUI();
  updateSourceStatus();
  refreshStartRow();
}

function startScan() { if (pickerActive) return; pickerActive = true; setSpin(true); scanLoop(); }
function stopScan() { pickerActive = false; if (scanTimer) { clearTimeout(scanTimer); scanTimer = null; } setSpin(false); }
async function scanLoop() {
  if (!pickerActive) return;
  let res;
  try { res = await call("/devices?fresh=1"); }
  catch { stopAll(); setLive(false); return view("noHelper"); }
  if (!pickerActive) return;
  mergeDevices(res.devices || []);
  updateSourceStatus();              // refresh the detected-source line while the picker is open
  refreshStartRow();                 // the recording may only surface once the page fetches it
  scanTimer = setTimeout(scanLoop, 1200);
}

// A device reachable more than one way (Cast and DLNA) comes as one entry per way, sharing a
// group. The list shows one row per group with a chip per way; a row with two ways lets the user
// choose between them, and the selection is always one entry, so the cast goes out the chosen way.
const rowMap = new Map();      // group -> row element
const wayPick = new Map();     // group -> kind last chosen for it
function groupOf(d) { return d.group || d.id; }
function entriesOf(group) {
  return [...deviceMap.values()].map(r => r.device).filter(d => groupOf(d) === group);
}
function pickedEntry(group) {
  const es = entriesOf(group);
  if (!es.length) return null;
  const want = wayPick.get(group);
  return es.find(d => want && d.kind === want) || es.find(d => d.preferred) || es[0];
}
function mergeDevices(found) {
  const ids = new Set(found.map(d => d.id));
  for (const [id, rec] of [...deviceMap]) {
    if (ids.has(id)) rec.misses = 0;
    else { rec.misses++; if (rec.misses >= 2) { deviceMap.delete(id); if (selectedId === id) selectedId = null; } }
  }
  for (const d of found) {
    if (deviceMap.has(d.id)) deviceMap.get(d.id).device = d;
    else deviceMap.set(d.id, { device: d, misses: 0 });
  }
  const groups = new Set([...deviceMap.values()].map(r => groupOf(r.device)));
  for (const [g, el] of [...rowMap]) if (!groups.has(g)) { el.remove(); rowMap.delete(g); }
  for (const g of groups) { if (!rowMap.has(g)) addDeviceEl(g); else updateDeviceEl(g); }
  if (!selectedId && deviceMap.size) {
    const first = pickedEntry(groupOf([...deviceMap.values()][0].device));
    selectedId = first ? first.id : null;
  }
  refreshSelectionUI(); updatePlaceholder(); castEnabled();
}

function addDeviceEl(group) {
  const lab = document.createElement("label");
  lab.className = "dev"; lab.dataset.group = group;
  const radio = document.createElement("input"); radio.type = "radio"; radio.name = "dev";
  const name = document.createElement("span"); name.className = "name";
  const ways = document.createElement("span"); ways.className = "ways";
  const model = document.createElement("span"); model.className = "model";
  lab.append(radio, name, ways, model);
  lab.addEventListener("click", (e) => {
    if (e.target.closest(".way")) return;
    const d = pickedEntry(group); if (d) selectDevice(d.id);
  });
  $("devices").appendChild(lab);
  rowMap.set(group, lab);
  updateDeviceEl(group);
}
function updateDeviceEl(group) {
  const el = rowMap.get(group); if (!el) return;
  const es = entriesOf(group);
  const shown = (selectedId && es.find(d => d.id === selectedId)) || pickedEntry(group);
  if (!shown) return;
  el.querySelector(".name").textContent = shown.name;
  // a renderer that announces itself but doesn't answer (4XVR wedges this way): listed, not castable
  const dead = es.length > 0 && es.every(d => d.unresponsive);
  el.classList.toggle("dead", dead);
  el.title = dead ? tOr("deviceNotRespondingHint", "It announces itself on the network but doesn't answer. Restart its player app (or the device).") : "";
  el.querySelector(".model").textContent = dead ? tOr("deviceNotResponding", "Not responding: restart its app")
                                                : (shown.model || "");
  const ways = el.querySelector(".ways");
  ways.replaceChildren();
  // A chip for each way the device can be reached: a single chip names the only way there is, and
  // two let the user choose between them.
  for (const d of es.slice().sort((a, b) => (a.kind === "cast" ? 0 : 1) - (b.kind === "cast" ? 0 : 1))) {
    const b = document.createElement("button");
    b.type = "button"; b.className = "way"; b.dataset.id = d.id;
    b.textContent = d.kind === "cast" ? "Cast" : "DLNA";
    b.addEventListener("click", (e) => { e.preventDefault(); wayPick.set(group, d.kind); selectDevice(d.id); b.blur(); });
    ways.appendChild(b);
  }
}
function removeDeviceEl(id) {
  const rec = deviceMap.get(id); if (!rec) return;
  deviceMap.delete(id);
  const g = groupOf(rec.device);
  if (!entriesOf(g).length) { const el = rowMap.get(g); if (el) el.remove(); rowMap.delete(g); }
  else updateDeviceEl(g);
}

function selectDevice(id) {
  selectedId = id;
  const rec = deviceMap.get(id);
  if (rec) wayPick.set(groupOf(rec.device), rec.device.kind);
  browser.storage.local.set({ lastDevice: id });
  refreshSelectionUI(); castEnabled();
  onPickerDeviceChanged();
}
function applyLockToDevices() {
  // locked: only the locked device can be chosen; it is selected as soon as it's listed
  for (const [g, el] of rowMap) {
    const hosts = entriesOf(g).map(e => e.host);
    el.classList.toggle("lockedout", !!lockInfo && !hosts.includes(lockInfo.host));
  }
  if (lockInfo) {
    const cur = selectedId && deviceMap.get(selectedId) && deviceMap.get(selectedId).device;
    if (!cur || cur.host !== lockInfo.host) {
      const hit = [...deviceMap.entries()].find(([, r]) => r.device && r.device.host === lockInfo.host);
      if (hit) { selectedId = hit[0]; browser.storage.local.set({ lastDevice: hit[0] }); }
      else selectedId = null;
    }
  }
}
function refreshSelectionUI() {
  applyLockToDevices();
  const cur = selectedId && deviceMap.get(selectedId) && deviceMap.get(selectedId).device;
  for (const [g, el] of rowMap) {
    const sel = !!cur && groupOf(cur) === g;
    el.classList.toggle("sel", sel);
    const r = el.querySelector("input"); if (r) r.checked = sel;
    for (const b of el.querySelectorAll(".way")) b.classList.toggle("on", sel && b.dataset.id === selectedId);
    if (sel) { el.querySelector(".name").textContent = cur.name; if (!cur.unresponsive) el.querySelector(".model").textContent = cur.model || ""; }
  }
}
function updatePlaceholder() {
  let ph = $("devices").querySelector(".ph");
  if (rowMap.size === 0 && !ph) {
    ph = document.createElement("div"); ph.className = "ph muted center";
    ph.textContent = t("searching"); $("devices").appendChild(ph);
  } else if (rowMap.size > 0 && ph) ph.remove();
}

function pickHeader(headers, name) {   // sniffed headers keep original casing; match case-insensitively
  if (!headers) return "";
  const ln = name.toLowerCase();
  for (const k in headers) if (k.toLowerCase() === ln) return headers[k];
  return "";
}

// Read a quality ladder the page lists in its own player config (a set of {quality, url} HLS renditions
// exposed before any one is fetched, so the sniffer only ever sees the playing quality). Runs in the
// loaded page's MAIN world via activeTab (the isolated world can't see inline <script> globals), reads
// the rendition list directly, and falls back to scanning the HTML. No re-fetch (which hosts bot-block);
// the page's own auth already applies. Returns {ladder:{height:url}, diag:{...}}.
async function readPageLadder(tabId) {
  try {
    return (await browser.runtime.sendMessage({ cmd: "readPageLadder", tabId })) || { ladder: {} };
  } catch (e) {
    return { ladder: {}, diag: { execErr: String(e).slice(0, 80) } };
  }
}

function effectivePageLadder(lr, pageUrl) {
  if (qCtx.quality && qCtx.quality.ladderForUrl && pageUrl && qCtx.quality.ladderForUrl === pageUrl) {
    return qCtx.quality.ladder || {};
  }
  return usableLadder(lr);
}

const prefScore = (q) => qualityScore(q, cachedPrefOrder);

// What a detected-videos entry plays: the same rule as the current-tab card, starting from what the
// card saved for the page.
function entryPick(e, quality) {
  const height = quality && quality !== "best" && quality !== "auto" ? qualityRank(quality) : 0;
  const pick = pickVideo({ sources: e.sources, ladder: e.ladder || {}, height, score: prefScore });
  const hasLadder = Object.keys(e.ladder || {}).length > 0;
  if (!hasLadder && e.main && e.main.url) {
    return Object.assign({}, pick, { url: e.main.url, headers: e.main.headers || pick.headers, trailerOnly: !!e.trailerOnly });
  }
  return pick;
}

async function loadQualities() {
  qCtx.quality.matrix = []; qCtx.quality.qualities = []; qCtx.quality.drm = false;   // keep the picked value across stop/re-cast
  if (!activeUrl) {
    const tb = await activeTab();
    if (tb && !tb.url) {
      if (!qValid("quality")) qCtx.quality.value = "best";
      qSyncTrig("quality");
      qRefresh("quality");
      return;
    }
  }
  setPickQSpin(true);                                      // show it's loading so the menu isn't opened empty
  let resolvedLad = {};
  let currentTabId = null;
  try {
    let body = "url=" + encodeURIComponent(activeUrl || "");
    if (!activeUrl || !isSupported(activeUrl)) {
      // not a streamlink-resolvable page: read the sniffed HLS/player sources & page ladder
      const tb = await activeTab();
      currentTabId = tb.id;
      const [det, lr, pm] = await Promise.all([
        browser.runtime.sendMessage({ cmd: "getDetected", tabId: tb.id }).catch(() => null),
        readPageLadder(tb.id),                    // the full ladder & player sources from MAIN world
        readPageMedia(tb.id).catch(() => null),
      ]);
      const pc = det && det.qualities;
      if (pc && (pc.qualities || []).length) {
        qCtx.quality.qualities = [...pc.qualities].sort((a, b) => qualityRank(b) - qualityRank(a));
        qCtx.quality.matrix = pc.matrix || [];
        qCtx.quality.renditions = pc.renditions || [];
        if (pc.ladder && typeof pc.ladder === "object" && Object.keys(pc.ladder).length) {
          qCtx.quality.ladder = pc.ladder;
          qCtx.quality.ladderForUrl = activeUrl || "";
          resolvedLad = pc.ladder;
        }
        if (!qValid("quality")) qCtx.quality.value = "best";
        qSyncTrig("quality"); qRefresh("quality"); setPickQSpin(false);
      }
      const rawSrcs = mergePlayerSources((det && det.sources) || [], lr, activeUrl);
      const lad = (lr && lr.ladder) || {};
      if (!Object.keys(resolvedLad).length && !(lr && lr.downloadOnly && (lr.playerUrls || []).length)) {
        resolvedLad = lad;
      }
      const pick = pickVideo({ sources: rawSrcs, ladder: usableLadder(lr), lr, pm, score: prefScore });
      const srcs = pick.sources;
      const hasVideoSignal = !!(pick.url || (lr && ((lr.playerUrls || []).length || (lr.diag && lr.diag.hits > 0))) || (pm && (pm.url || pm.currentSrc)));
      const hs = {};   // Referer/Origin/UA that the host needs to serve the master (never the Cookie, in a URL)
      for (const k of ["Referer", "Origin", "User-Agent"]) { const v = pickHeader(pick.headers, k); if (v) hs[k] = v; }
      if (!hs["Referer"] && activeUrl) hs["Referer"] = activeUrl;
      if (!hs["Origin"] && activeUrl) { try { hs["Origin"] = new URL(activeUrl).origin; } catch {} }

      const primaryUrl = pick.url || activeUrl || "";
      const allUrls = [...new Set([...(srcs.map(s => s.url)), ...Object.values(lad)])].filter(Boolean);
      body = "url=" + encodeURIComponent(primaryUrl)
           + "&page_url=" + encodeURIComponent(activeUrl || "")
           + "&h=" + encodeURIComponent(JSON.stringify(hs))
           + "&urls=" + encodeURIComponent(JSON.stringify(allUrls))
           + "&ladder=" + encodeURIComponent(JSON.stringify(lad))
           + "&ladder_download=" + (lr && lr.downloadOnly ? "1" : "0")
           + "&has_video=" + (hasVideoSignal ? "1" : "0")
           + "&ldiag=" + encodeURIComponent(JSON.stringify((lr && lr.diag) || {}));
    }
    let res;
    try { res = await call("/qualities", { method: "POST", body: body + qDevParams() }); }
    catch { return; }
    qCtx.quality.matrix = res.matrix || [];
    qCtx.quality.qualities = [...(res.qualities || [])].sort((a, b) => qualityRank(b) - qualityRank(a));
    qCtx.quality.renditions = res.renditions || [];
    qCtx.quality.drm = !!(res && res.drm);
    qCtx.quality.upcoming = !!(res && res.upcoming);
    qCtx.quality.ytState = (res && res.yt_state) || "";
    if (res.ladder && typeof res.ladder === "object") {
      qCtx.quality.ladder = res.ladder;
      qCtx.quality.ladderForUrl = activeUrl || "";
      resolvedLad = res.ladder;
    } else if (!Object.keys(qCtx.quality.ladder || {}).length && Object.keys(resolvedLad).length) {
      qCtx.quality.ladder = resolvedLad;
      qCtx.quality.ladderForUrl = activeUrl || "";
    }
    if (!qValid("quality")) qCtx.quality.value = "best";     // the pick isn't offered by this source
    qSyncTrig("quality");
    qRefresh("quality");
    if (activeUrl && Object.keys(resolvedLad).length) {
      await browser.runtime.sendMessage({
        cmd: "updateLibraryLadder",
        tabId: currentTabId,
        page: activeUrl,
        ladder: resolvedLad,
        qualities: qCtx.quality.qualities,
      }).catch(() => {});
      renderLibrary();
    }
    updateSourceStatus({ fromLoadQualities: true });
  } finally {
    setPickQSpin(false);
  }
}

// ---- generic-site discovery (optional webRequest + <all_urls>, granted from the popup) ----
// DETECT_PERM is defined in constants.js (loaded first in popup.html).
async function hasDetectPermission() {
  try { return await browser.permissions.contains(DETECT_PERM); } catch { return false; }
}
async function refreshDetectUI() {
  const hasPerm = await hasDetectPermission();
  $("enableDetect").hidden = hasPerm;
  if ($("grantTabBtn") && hasPerm) $("grantTabBtn").hidden = true;
}
async function enableDetection() {
  let granted = false;
  try { granted = await browser.permissions.request(DETECT_PERM); } catch {}
  await refreshDetectUI();
  if (granted) {
    notify(t("detectEnabledReload"));
    if (!$("pickerView").hidden) await showPicker({ nudge: false });
  }
}
async function detectedSource(tabId) {
  try {
    const det = await browser.runtime.sendMessage({ cmd: "getDetected", tabId });
    return (det && det.sources && det.sources[0]) || null;
  } catch { return null; }
}
// Every HLS source the sniffer captured for the tab (newest-first). The player fetches the master once
// then rides a variant, so the master is usually in here alongside the variant; the helper picks it out
// to list qualities and to cast adaptive / paired audio+video.
async function detectedHlsSources(tabId) {
  try {
    const det = await browser.runtime.sendMessage({ cmd: "getDetected", tabId });
    return ((det && det.sources) || []).filter(s => s.type === "hls");
  } catch { return []; }
}
// live "source detected" indicator & detected media card
async function updateSourceStatus(opts = {}) {
  const fromLoadQualities = !!(opts && opts.fromLoadQualities);
  const card = $("detectedCard");
  const st = $("status");
  const tb = await activeTab();
  const url = tb.url || "";
  const hasPerm = await hasDetectPermission();
  if (!url) {
    resetDetectedState("");
    if (card) card.hidden = true;
    if ($("detectedPlayBtn")) $("detectedPlayBtn").hidden = true;
    if ($("detectedDownloadBtn")) $("detectedDownloadBtn").hidden = true;
    if ($("grantTabBtn")) $("grantTabBtn").hidden = hasPerm || tb.id == null;
    if (st) st.textContent = (!hasPerm && tb.id != null)
      ? tOr("enableDetectHint", "Enable source detection (or click the extension toolbar icon on this tab) to read its video.")
      : "";
    return;
  }
  if ($("grantTabBtn")) $("grantTabBtn").hidden = true;
  if (!samePageTarget(url, lastDetectedTabUrl)) {
    resetDetectedState(url);
  }
  const supported = isSupported(url);
  const [det, pm, lr] = await Promise.all([
    (supported || !hasPerm) ? Promise.resolve(null) : browser.runtime.sendMessage({ cmd: "getDetected", tabId: tb.id }).catch(() => null),
    readPageMedia(tb.id).catch(() => null),
    !supported ? readPageLadder(tb.id).catch(() => null) : Promise.resolve(null),
  ]);

  const rawSources = mergePlayerSources((det && det.sources) || [], lr, url);
  let effectiveLad = {};
  if (!supported) {
    try { effectiveLad = effectivePageLadder(lr, url); } catch {}
  }
  const ladderHeights = Object.keys(effectiveLad).map(Number).sort((a, b) => qualityScore(`${b}p`, cachedPrefOrder) - qualityScore(`${a}p`, cachedPrefOrder));
  const pick = pickVideo({ sources: rawSources, ladder: effectiveLad, lr, pm, score: prefScore });
  const allSources = pick.sources;
  const primarySrc = pick.source;
  const mediaUrl = pick.url;
  const hasDrm = !!(pm && pm.drm) || !!(qCtx.quality && qCtx.quality.drm && activeUrl === url);
  let fmt = pick.type ? pick.type.toUpperCase() : "";
  if (fmt === "FILE") fmt = /\.webm/i.test(mediaUrl) ? "WEBM" : "MP4";
  if (hasDrm) fmt = fmt ? `${fmt} · DRM` : "DRM";

  // Collect all available qualities across all streams and ladders
  const qualList = collectAllQualities(
    (qCtx.quality && qCtx.quality.qualities) || [],
    (det && det.qualities && det.qualities.qualities) || [],
    allSources,
    ladderHeights
  );
  qualList.sort((a, b) => qualityScore(b, cachedPrefOrder) - qualityScore(a, cachedPrefOrder));

  const w = (pm && pm.vw) || 0;
  const h = (pm && pm.vh) || 0;

  // Determine resolution badge: pick highest quality between probed video dimensions, ladder top, and qualList
  let bestQual = qualList.length > 0 ? qualList[0] : "";
  let resBadge = inferResBadge(h, w, mediaUrl);
  if (bestQual && (!resBadge || qualityScore(bestQual, cachedPrefOrder) > qualityScore(resBadge, cachedPrefOrder))) {
    resBadge = bestQual;
  }
  if (!resBadge && bestQual) {
    resBadge = bestQual;
  }
  if (!resBadge && h > 0) {
    resBadge = `${h}p`;
  }
  if (!resBadge && allSources.length > 1) {
    resBadge = "MULTI";
  } else if (!resBadge && (mediaUrl || allSources.length > 0)) {
    resBadge = fmt || "VIDEO";
  }

  // Build dimension and stream summary string
  let dimStr = "";
  if (w && h && (!bestQual || qualityRank(bestQual) <= qualityRank(h))) {
    dimStr = `${w}×${h}`;
    if (qualList.length > 1) {
      dimStr += ` (${qualList.length} qualities)`;
    } else if (allSources.length > 1) {
      dimStr += ` (${allSources.length} streams)`;
    }
  } else if (qualList.length > 1) {
    dimStr = qualList.slice(0, 3).join(" · ") + (qualList.length > 3 ? ` +${qualList.length - 3}` : "");
  } else if (qualList.length === 1) {
    dimStr = formatQualityTag(qualList[0]);
  } else if (allSources.length > 1) {
    dimStr = `${allSources.length} streams detected`;
  } else if (resBadge) {
    dimStr = formatQualityTag(resBadge);
  }

  let dur = (pm && pm.live) ? 0 : pick.duration;
  if (dur > 0) lastDetectedDur = dur;
  else if (!(pm && pm.live) && !dur && lastDetectedDur && lastDetectedUrl === mediaUrl) dur = lastDetectedDur;
  refreshQueueLinks(tb.url, [mediaUrl, ...Object.values((qCtx.quality && qCtx.quality.ladder) || {}),
    ...allSources.map(s => s && s.url)], pick.trailerOnly ? 0 : dur, pick.headers).catch(() => {});

  // Detect quality switch in the tab's player (skip when loadQualities itself refreshed verified URLs)
  if (!fromLoadQualities && lastDetectedUrl && mediaUrl && (mediaUrl !== lastDetectedUrl || (resBadge && resBadge !== lastDetectedResBadge))) {
    const hint = resBadge ? `${resBadge}${dimStr ? ` (${dimStr})` : ""}` : (dimStr || "new quality");
    notify("⚡ Quality switched to " + hint, "info");
    loadQualities();
  }

  if (mediaUrl || resBadge || (w && h) || allSources.length > 0) {
    lastDetectedUrl = mediaUrl;
    lastDetectedMediaUrl = mediaUrl;
    lastDetectedResBadge = resBadge;
    lastDetectedDim = dimStr;

    if (card) {
      const resEl = $("detectedResBadge");
      const fmtEl = $("detectedFmtBadge");
      const nameEl = $("detectedName");
      const dimEl = $("detectedDim");
      const durEl = $("detectedDur");

      if (resEl) {
        resEl.textContent = resBadge || "VIDEO";
        resEl.hidden = false;
      }
      if (fmtEl) {
        fmtEl.textContent = fmt || (supported ? "WEB" : (allSources.length > 1 ? `${allSources.length} STREAMS` : "MEDIA"));
      }
      if (nameEl) {
        let cleanName = (lr && lr.title) || (tb.title || "").trim();
        if (!cleanName && mediaUrl) {
          try { cleanName = decodeURIComponent(mediaUrl.split("?")[0].split("/").pop()); } catch {}
        }
        nameEl.textContent = (pick.trailerOnly ? `${tOr("libTrailer", "TRAILER")} · ` : "") + (cleanName || "Video Media");
        nameEl.title = cleanName;
      }
      if (dimEl) {
        dimEl.textContent = dimStr ? `📐 ${dimStr}` : "";
        if (qualList.length > 1) {
          dimEl.title = `Available qualities: ${qualList.join(" · ")}${allSources.length > 1 ? ` (${allSources.length} streams)` : ""}`;
        } else if (allSources.length > 1) {
          dimEl.title = `${allSources.length} detected streams`;
        } else {
          dimEl.title = dimStr;
        }
      }
      if (durEl) {
        if ((pm && pm.ytState === "upcoming") || (qCtx.quality && qCtx.quality.upcoming)) {
          durEl.textContent = "⏳ Upcoming";
          durEl.hidden = false;
        } else if (pm && pm.live) {
          durEl.textContent = "🔴 Live";
          durEl.hidden = false;
        } else if (dur > 0) {
          durEl.textContent = `⏱ ${hms(dur)}`;
          durEl.hidden = false;
        } else {
          durEl.textContent = "";
          durEl.hidden = true;
        }
      }

      const pillsEl = $("detectedQualPills");
      if (pillsEl) {
        if (qualList.length > 0) {
          const pickedQ = (qCtx.quality && qCtx.quality.value) || "best";
          const pillSig = qualList.join(",") + "|" + (bestQual || "");
          if (pillsEl.dataset.sig !== pillSig || pillsEl.children.length !== qualList.length) {
            pillsEl.replaceChildren();
            pillsEl.dataset.sig = pillSig;
            for (const q of qualList) {
              const btn = document.createElement("button");
              btn.type = "button";
              btn.dataset.q = q;
              if (q === bestQual) btn.dataset.best = "1";
              btn.className = "detected-qpill";
              btn.textContent = formatQualityTag(q);
              btn.title = `Select ${formatQualityTag(q)}`;
              btn.addEventListener("click", () => {
                qCtx.quality.value = q;
                qSyncTrig("quality");
                qRefresh("quality");
                pillsEl.querySelectorAll(".detected-qpill").forEach(el => el.classList.remove("active"));
                btn.classList.add("active");
              });
              pillsEl.appendChild(btn);
            }
          }
          for (const el of pillsEl.querySelectorAll(".detected-qpill")) {
            const q = el.dataset.q || "";
            const active = pickedQ === q || (pickedQ === "best" && q === bestQual);
            el.classList.toggle("active", active);
          }
          pillsEl.hidden = false;
        } else {
          pillsEl.replaceChildren();
          pillsEl.dataset.sig = "";
          pillsEl.hidden = true;
        }
      }

      card.hidden = false;
      if ($("detectedPlayBtn")) $("detectedPlayBtn").hidden = false;
      if ($("detectedDownloadBtn")) $("detectedDownloadBtn").hidden = !($("screenCaptureCard") && $("screenCaptureCard").hidden);
      if (st) st.textContent = hasDrm ? (tOr("errDrm", "This stream is DRM-protected, so it can't be cast.")) : "";
      qSyncTrig("quality");
      if (mediaUrl) {
        browser.runtime.sendMessage({
          cmd: "registerDiscoveredMedia",
          tabId: tb.id,
          page: url,
          title: (lr && lr.title) || (tb.title || "").trim() || (nameEl ? nameEl.textContent : ""),
          url: mediaUrl,
          dur: dur,
          res: resBadge,
          fmt: fmt,
          type: pick.type,
          headers: pick.headers,
          trailerOnly: pick.trailerOnly,
          ladder: effectiveLad
        }).then(() => { renderLibrary(); }).catch(() => {});
      }
      return;
    }
  }

  if (card) card.hidden = true;
  if ($("detectedPlayBtn")) $("detectedPlayBtn").hidden = true;
  if (!supported && hasPerm && st) {
    st.textContent = primarySrc ? `${t("sourceDetected")} (${primarySrc.type.toUpperCase()})` : t("sourceNone");
  } else if (st) {
    st.textContent = "";
  }
}

// A stream address supplied in the picker, for a page whose media the sniffer cannot reach. Only
// counts while the field is showing, so a leftover value can't silently override a normal cast.
function manualMedia() {
  const row = $("manualRow"), inp = $("manualUrl");
  const v = row && !row.hidden && inp ? inp.value.trim() : "";
  return /^https?:\/\//i.test(v) ? v : "";
}

// What the page's own <video> elements point at, for a source that never crossed the wire. Only an
// ordinary address is usable: a MediaSource-fed element carries a blob: url, a buffer inside that
// page, which can be neither re-fetched nor opened by a target. The largest element across every
// reachable frame wins (players commonly live in an embed); blobOnly = a video exists, unreachable.
async function readPageMedia(tabId) {
  if (!(browser.scripting && browser.scripting.executeScript)) return { url: "", blobOnly: false };
  const probe = () => {
    // Canonical YouTube 4-state detector: verify vd.videoId matches the URL's video ID before
    // trusting player state, so SPA transitions never read stale DOM/meta from the outgoing video.
    const host = (window.location.hostname || "").toLowerCase();
    const isYt = /(?:^|\.)youtube(?:-nocookie)?\.com$/.test(host) || /(?:^|\.)youtu\.be$/.test(host);
    let urlVid = "";
    if (isYt) {
      try {
        const sp = new URLSearchParams(window.location.search || "");
        urlVid = sp.get("v") || "";
        if (!urlVid) {
          const pmVid = (window.location.pathname || "").match(/^\/(?:shorts|live|embed)\/([A-Za-z0-9_-]+)/);
          if (pmVid) urlVid = pmVid[1];
        }
      } catch {}
    }
    const mp = document.querySelector('#movie_player');
    let live = false, liveSrc = "", ytState = "", settling = false, vdDuration = 0;
    if (isYt) {
      let vd = null;
      try {
        const pr = mp && mp.getPlayerResponse ? mp.getPlayerResponse() : null;
        vd = pr && pr.videoDetails ? pr.videoDetails : null;
      } catch (e) {}
      if (urlVid && (!vd || (vd.videoId && vd.videoId !== urlVid))) {
        return {
          url: "", currentSrc: "", vw: 0, vh: 0, area: -1, blobOnly: false, drm: false,
          t: 0, d: 0, live: false, liveSrc: "settling", ytState: "", settling: true,
          behind: 0, atEdge: false, dvrWindow: 0, og: "", href: window.location.href,
        };
      }
      if (vd) {
        if (vd.isUpcoming === true) {
          ytState = "upcoming";
          live = false;
          liveSrc = "p:upcoming";
        } else if (vd.isLive === true) {
          ytState = "live";
          live = true;
          liveSrc = "p:live";
        } else if (vd.isLiveContent === true) {
          ytState = "ended_live";
          live = false;
          liveSrc = "p:ended_live";
        } else {
          ytState = "vod";
          live = false;
          liveSrc = "p:vod";
        }
        const ls = Number(vd.lengthSeconds);
        if (isFinite(ls) && ls > 0 && ls < 1e7) vdDuration = ls;
      }
    } else {
      const lb = document.querySelector('meta[itemprop="isLiveBroadcast"]');
      if (lb) {
        live = String(lb.content || "").toLowerCase() !== "false"
               && !document.querySelector('meta[itemprop="endDate"]');
        liveSrc = "m";
      }
      if (!live && mp && mp.classList && mp.classList.contains("ytp-live")) { live = true; liveSrc += "c"; }
    }
    // Only compute behind/dvrWindow when live === true; normal VODs and ended_live stay strictly 0.
    let behind = 0, atEdge = false, dvrWindow = 0;
    if (live === true) {
      try {
        const ps = mp && mp.getProgressState ? mp.getProgressState() : null;
        if (ps && isFinite(ps.seekableEnd) && isFinite(ps.current)) {
          atEdge = !!ps.isAtLiveHead;
          behind = atEdge ? 0 : Math.max(0, ps.seekableEnd - ps.current);
          dvrWindow = Math.max(0, ps.seekableEnd - (ps.seekableStart || 0));
        }
      } catch (e) {}
    }
    // The address comes from the largest element with an ordinary one. The position comes from
    // the element that is playing, else the largest: a page that moves between a broadcast and a
    // recording of it can keep both elements around, the same size, the idle one at zero.
    let best = "", bestArea = -1, bestPrev = "", bestPrevArea = -1, blobOnly = false, drm = false, bestT = 0, bestD = 0, el = null, elScore = -1;
    const isPrevSrc = (u) => /(?:preview|trailer|teaser|sample|short|heatmap|\bfree_)/i.test(String(u || ""));
    for (const v of document.querySelectorAll("video")) {
      const srcEl = v.querySelector("source");
      const s = v.currentSrc || v.src || (srcEl && srcEl.src) || "";
      const vw = v.videoWidth || 0, vh = v.videoHeight || 0;
      const a = (vw || v.clientWidth || 0) * (vh || v.clientHeight || 0);
      const dur = (isFinite(v.duration) && v.duration > 0 && v.duration < 1e7) ? v.duration : 0;
      if (v.mediaKeys) drm = true;
      if (/^https?:\/\//i.test(s)) {
        if (!isPrevSrc(s) && !v.closest("a")) {
          if (a > bestArea) { bestArea = a; best = s; }
        } else {
          if (a > bestPrevArea) { bestPrevArea = a; bestPrev = s; }
        }
      } else if (s) {
        blobOnly = true;                       // a MediaSource src still reports a usable position
      }
      const score = (!v.paused && v.readyState >= 2 ? 1e12 : 0) + a;
      if (score > elScore) {
        elScore = score; el = v; bestT = v.currentTime || 0;
        if (dur > 0) bestD = dur;
      } else if (!bestD && dur > 0) {
        bestD = dur;
      }
    }
    if (ytState === "live" || ytState === "upcoming") {
      bestD = 0;
    } else if (vdDuration > 0 && (!bestD || !isFinite(bestD))) {
      bestD = vdDuration;
    }
    if (!best && bestPrev && !blobOnly && !(bestD >= 60)) {
      best = bestPrev;
    }
    if (!best) {
      const dl8 = document.querySelector("dl8-video");
      if (dl8) {
        let dl8Sources = Array.from(dl8.querySelectorAll("source, dl8-source"));
        if (dl8Sources.length === 0) {
          try {
            const xhr = new XMLHttpRequest();
            xhr.open("GET", window.location.href, false);
            xhr.send(null);
            if (xhr.status === 200) {
              const parser = new DOMParser();
              const doc = parser.parseFromString(xhr.responseText, "text/html");
              const docDl8 = doc.querySelector("dl8-video");
              if (docDl8) {
                dl8Sources = Array.from(docDl8.querySelectorAll("source, dl8-source"));
              }
            }
          } catch {}
        }
        if (dl8Sources.length > 0) {
          const qOrder = ["8k", "6k", "5k", "4k", "2160", "2048", "1440", "2k", "1080", "720", "480", "360"];
          dl8Sources.sort((a, b) => {
            const getQ = (el) => (el.getAttribute("quality") || el.getAttribute("label") || el.getAttribute("res") || el.getAttribute("src") || "").toLowerCase();
            const qA = getQ(a), qB = getQ(b);
            const idxA = qOrder.findIndex(k => qA.includes(k));
            const idxB = qOrder.findIndex(k => qB.includes(k));
            return (idxA === -1 ? 999 : idxA) - (idxB === -1 ? 999 : idxB);
          });
          const bestEl = dl8Sources[0];
          const ds = bestEl.src || bestEl.getAttribute("src") || dl8.getAttribute("src");
          if (ds && /^https?:\/\//i.test(ds)) best = ds;
        } else {
          const ds = dl8.getAttribute("src");
          if (ds && /^https?:\/\//i.test(ds)) best = ds;
        }
      }
      if (!best) {
        for (const s of document.querySelectorAll('script[type="application/ld+json"]')) {
          try {
            const data = JSON.parse(s.textContent);
            const walk = (obj) => {
              if (!obj || typeof obj !== 'object' || best) return;
              if (obj['@type'] === 'VideoObject' && obj.contentUrl && /^https?:\/\//i.test(obj.contentUrl)) {
                best = obj.contentUrl;
              }
              for (const k in obj) walk(obj[k]);
            };
            walk(data);
          } catch {}
          if (best) break;
        }
      }
      if (!best) {
        const nuxt = document.querySelector("#__NUXT_DATA__");
        if (nuxt) {
          try {
            const arr = JSON.parse(nuxt.textContent);
            let cand = "";
            for (const it of arr) {
              if (typeof it === "string" && /^https?:\/\//i.test(it) && /\.(?:mp4|m3u8|webm)(?:\?|$)/i.test(it)) {
                if (/full/i.test(it) && !/preview|trailer|teaser/i.test(it)) { cand = it; break; }
                if (!cand) cand = it;
              }
            }
            if (cand) best = cand;
          } catch {}
        }
      }
    }
    // If <video> element did not report duration, check page metadata, JSON-LD, and player globals
    // (skip stale page DOM/global metadata when YouTube #movie_player already settled authoritatively).
    if (!bestD && !ytState) {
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

      const metaTags = [
        'meta[itemprop="duration"]',
        'meta[property="video:duration"]',
        'meta[property="og:video:duration"]',
        'meta[name="twitter:player:duration"]',
        'meta[name="duration"]'
      ];
      for (const sel of metaTags) {
        try {
          const m = document.querySelector(sel);
          if (m && m.content) {
            const parsed = parseLocalDur(m.content);
            if (parsed > 0) { bestD = parsed; break; }
          }
        } catch {}
      }
      if (!bestD) {
        try {
          for (const s of document.querySelectorAll('script[type="application/ld+json"]')) {
            const txt = s.textContent;
            if (!txt || !txt.includes("duration")) continue;
            const dm = txt.match(/"duration"\s*:\s*"([^"]+)"/) || txt.match(/"duration"\s*:\s*(\d+(?:\.\d+)?)/);
            if (dm) {
              const parsed = parseLocalDur(dm[1]);
              if (parsed > 0) { bestD = parsed; break; }
            }
          }
        } catch {}
      }
      if (!bestD) {
        try {
          const ytd = window.ytInitialPlayerResponse && window.ytInitialPlayerResponse.videoDetails;
          if (ytd && ytd.lengthSeconds) bestD = parseLocalDur(ytd.lengthSeconds);
        } catch {}
        try {
          if (!bestD && window.playerConfig) {
            const pc = window.playerConfig;
            const d = pc.duration || (pc.video && pc.video.duration) || (pc.args && pc.args.length_seconds);
            if (d) bestD = parseLocalDur(d);
          }
        } catch {}
        try {
          if (!bestD && window.__INITIAL_STATE__ && window.__INITIAL_STATE__.video) {
            const d = window.__INITIAL_STATE__.video.duration || window.__INITIAL_STATE__.video.lengthSeconds;
            if (d) bestD = parseLocalDur(d);
          }
        } catch {}
        try {
          if (!bestD && typeof window.jwplayer === "function") {
            const jw = window.jwplayer();
            if (jw && typeof jw.getDuration === "function") {
              const jd = jw.getDuration();
              if (jd > 0 && isFinite(jd) && jd < 1e7) bestD = jd;
            }
          }
        } catch {}
        try {
          if (!bestD && window.videojs && typeof window.videojs.getAllPlayers === "function") {
            const players = window.videojs.getAllPlayers();
            for (const p of players) {
              if (p && typeof p.duration === "function") {
                const vd = p.duration();
                if (vd > 0 && isFinite(vd) && vd < 1e7) { bestD = vd; break; }
              }
            }
          }
        } catch {}
      }
    }
    // Away from the player above, the element itself says what it is showing. A running broadcast
    // reports no runtime, or a placeholder of months, and its seekable range is the window it can
    // move through, the range's end being its live edge; its position counts from wherever
    // playback began. A recording reports its runtime, and its position is a point of it.
    if (!mp && el) {
      if (bestD === Infinity || bestD > 1e7) {
        live = true; liveSrc = "e"; atEdge = true;
        try {
          const sk = el.seekable;
          if (sk && sk.length) {
            const end = sk.end(sk.length - 1);
            behind = Math.max(0, end - (el.currentTime || 0));
            dvrWindow = Math.max(0, end - sk.start(0));
            // Bounds as long as the runtime placeholder say nothing about where the edge is.
            if (!isFinite(behind) || behind > 259200) { behind = 0; dvrWindow = 0; }
            atEdge = behind < 12;
          }
        } catch (e) {}
      } else if (bestD > 0) {
        live = false; liveSrc = "e";
      }
    }
    // The page's own preview image, for the card a cast can show.
    let og = "";
    try {
      const im = document.querySelector('meta[property="og:image"], meta[name="twitter:image"]');
      og = (im && im.content) || "";
    } catch (e) {}
    if (!og) {
      const dl8 = document.querySelector("dl8-video");
      if (dl8 && dl8.getAttribute("poster")) og = dl8.getAttribute("poster");
    }
    let bestVw = 0, bestVh = 0, bestCurrSrc = "";
    if (el) {
      bestVw = el.videoWidth || 0;
      bestVh = el.videoHeight || 0;
      const rawCurr = el.currentSrc || el.src || "";
      bestCurrSrc = /^https?:\/\//i.test(rawCurr) ? rawCurr : "";
    }
    if (!bestVh && best) {
      const um = String(best).match(/(?:[_\W]|^)(8k|6k|5k|4k|2k|uhd|fhd|hd|sd|4320p?|3160p?|2880p?|2160p?|1440p?|1080p?|720p?|480p?)(?:[_\W]|$)/i);
      if (um) {
        const k = um[1].toLowerCase();
        if (k === "8k" || k.startsWith("4320")) { bestVh = 4320; bestVw = 7680; }
        else if (k === "6k" || k.startsWith("3160")) { bestVh = 3160; bestVw = 6144; }
        else if (k === "5k" || k.startsWith("2880")) { bestVh = 2880; bestVw = 5120; }
        else if (k === "4k" || k === "uhd" || k.startsWith("2160")) { bestVh = 2160; bestVw = 3840; }
        else if (k === "2k" || k === "qhd" || k.startsWith("1440")) { bestVh = 1440; bestVw = 2560; }
        else if (k === "fhd" || k.startsWith("1080")) { bestVh = 1080; bestVw = 1920; }
        else if (k === "hd" || k.startsWith("720")) { bestVh = 720; bestVw = 1280; }
        else if (k === "sd" || k.startsWith("480")) { bestVh = 480; bestVw = 854; }
      }
    }
    return { url: best, currentSrc: bestCurrSrc || best, vw: bestVw, vh: bestVh, area: bestArea, blobOnly, drm, t: bestT, d: bestD, live, liveSrc, ytState, settling, behind, atEdge, dvrWindow, og, href: window.location.href };
  };
  // In the page's own world, where a player that answers for its live bounds is reachable: those are
  // methods the page script hangs on its element, and an isolated world sees the element without
  // them. The media element itself reads the same either way, so a world that cannot be had costs
  // only the live bounds.
  // The page's own frame first, which is where the player of every site handled here lives; the
  // frames inside it only when that one shows no video, since a page can carry dozens of them and
  // reaching into each is what makes the reading slow.
  let res, err = "";
  const why = (e) => String((e && e.message) || e).slice(0, 60);
  const hasVideo = (rs) => (rs || []).some((f) => f && f.result && (f.result.url || f.result.blobOnly || f.result.settling || f.result.ytState));
  try {
    res = await browser.scripting.executeScript({ target: { tabId }, world: "MAIN", func: probe });
    if (!hasVideo(res)) {
      res = await browser.scripting.executeScript({ target: { tabId, allFrames: true }, world: "MAIN", func: probe });
    }
  } catch (e1) {
    err = why(e1);
    try {
      res = await browser.scripting.executeScript({ target: { tabId }, func: probe });
      if (!hasVideo(res)) {
        res = await browser.scripting.executeScript({ target: { tabId, allFrames: true }, func: probe });
      }
    } catch (e4) { return { url: "", blobOnly: false, err: err + "|" + why(e4) }; }
  }
  let url = "", currentSrc = "", vw = 0, vh = 0, area = -1, blobOnly = false, drm = false, t = 0, d = 0, live = false, liveSrc = "", ytState = "", settling = false, og = "", href = "";
  let behind = 0, atEdge = false, dvrWindow = 0;
  for (const f of res || []) {
    const r = f && f.result;
    if (!r) continue;
    if (r.settling) settling = true;
    if (r.href && !href) href = r.href;
    if (r.og && !og) og = r.og;
    if (r.url && r.area > area) { area = r.area; url = r.url; }
    if (r.vw && r.vh && r.area >= area) { vw = r.vw; vh = r.vh; }
    if (!currentSrc && r.currentSrc) currentSrc = r.currentSrc;
    if (r.t > t) { t = r.t; }
    if (r.d > 0 && (!d || r.d > d)) { d = r.d; }
    blobOnly = blobOnly || !!r.blobOnly;
    drm = drm || !!r.drm;
    if (r.ytState && !ytState) ytState = r.ytState;
    if (r.live && !live) { live = true; liveSrc = r.liveSrc || ""; }   // the frame carrying the page's own player is the one that knows
    else if (r.liveSrc && !liveSrc) { liveSrc = r.liveSrc; }
    if (r.behind > behind) { behind = r.behind; atEdge = !!r.atEdge; }
    else if (r.atEdge) atEdge = true;
    // The page reports the window wherever its player sits, the edge included, where how far behind
    // it is reads as zero.
    if ((r.dvrWindow || 0) > dvrWindow) dvrWindow = r.dvrWindow;
  }
  if (settling && !ytState) {
    return { url: "", currentSrc: "", vw: 0, vh: 0, blobOnly: false, drm: false, t: 0, d: 0, live: false, liveSrc: "settling", ytState: "", settling: true, behind: 0, atEdge: false, dvrWindow: 0, og: "", err, frames: (res || []).length };
  }
  if (!live) { behind = 0; atEdge = false; dvrWindow = 0; }
  if (!vw && !vh) {
    for (const f of res || []) {
      const r = f && f.result;
      if (r && r.vw && r.vh) { vw = r.vw; vh = r.vh; break; }
    }
  }
  // A running broadcast whose element reports a finite runtime is one whose runtime is the end of
  // what has arrived so far: it grows in step with the clock, and the position sits a few seconds
  // short of it. Two readings a few seconds apart tell it from a video, which keeps its runtime.
  const now = Date.now();
  const seenKey = `${tabId}|${canonicalPageKey(href) || href || ""}`;
  const prevSeen = probeSeenByVideo.get(seenKey);
  if (!live && !ytState && Number.isFinite(d) && d > 0 && prevSeen && prevSeen.at && now - prevSeen.at >= 1500) {
    const grew = d - prevSeen.d, dt = (now - prevSeen.at) / 1000;
    if (grew >= 0.7 * dt && grew <= 1.5 * dt + 2 && d - t < 60) {
      live = true; liveSrc = (liveSrc || "e") + "g";
      behind = Math.max(0, d - t); atEdge = behind < 12; dvrWindow = 0;
    }
  }
  probeSeenByVideo.set(seenKey, { d, t, at: now });
  while (probeSeenByVideo.size > 32) probeSeenByVideo.delete(probeSeenByVideo.keys().next().value);
  return { url, currentSrc, vw, vh, blobOnly, drm, t, d, live, liveSrc, ytState, settling: false, behind, atEdge, dvrWindow, og, err, frames: (res || []).length };
}
const probeSeenByVideo = new Map();   // per-tab/per-video last player reading for the growth check above

function isDashPlaylist(u) {
  let p;
  try { p = new URL(u).pathname.toLowerCase(); } catch { return false; }
  return p.endsWith(".mpd");
}

// Read off the path, so a signed query string does not hide the extension.
function isHlsPlaylist(u) {
  let p;
  try { p = new URL(u).pathname.toLowerCase(); } catch { return false; }
  return p.endsWith(".m3u8") || p.endsWith(".m3u");
}

// The button casts whichever source is in play, so its label follows the field.
function syncCastLabel() {
  $("castBtn").textContent = manualMedia() ? tOr("castUrlButton", "Cast this URL")
                                           : tOr("castButton", "Cast this tab");
}

async function castCurrentTab(over) {
  // `over` is the picker Tune's choice ({tune: true, strategy, params}); as a click handler this gets
  // an Event, which carries no `tune`
  const tune = over && over.tune ? over : null;
  const isAppend = !!(over && over.append);
  let dev = null;
  if (isAppend) {
    dev = {
      host: (lastStatus && lastStatus.device) || "",
      name: (lastStatus && (lastStatus.name || lastStatus.device)) || "",
      kind: (lastStatus && lastStatus.kind) || "dlna",
    };
  } else {
    if (!selectedId) return;
    dev = deviceMap.get(selectedId) && deviceMap.get(selectedId).device;
    if (!dev) return;
  }
  if ($("castBtn")) $("castBtn").disabled = true;
  if (isAppend && $("appendCurrentBtn")) $("appendCurrentBtn").disabled = true;
  const tb = await activeTab();
  const url = tb.url || "";
  const quality = qCtx.quality.value || "best";
  let media = "", headers = "", medias = "", ladder = "", dvrRec = "", pgNote = "", pageImage = "";
  let castOpts = {};
  try { castOpts = await browser.storage.local.get(["castMeta", "castOthers", "castAwake", "deviceProfile", "forceHls", "deliveryStrategy"]); } catch {}
  const supplied = manualMedia();
  if (!supplied && !url) {
    castEnabled();
    if (isAppend && $("appendCurrentBtn")) $("appendCurrentBtn").disabled = false;
    const hasPerm = await hasDetectPermission();
    notify(!hasPerm
      ? tOr("enableDetectHint", "Enable source detection (or click the extension toolbar icon on this tab) to read its video.")
      : (t("noSourceFound") || "No castable video found on this tab"), "err");
    return;
  }
  // A supplied address is unrelated to the open page, so the tab's title names the wrong thing; sent
  // empty, the helper reads a title off the page url, which is the tab again. So send a fixed label.
  const what = supplied ? tOr("manualTitle", "Stream") : ((tb.title || "").trim() || url);
  if (supplied) {
    media = supplied;
    // The source list is what has the helper read the stream from its content, so an on-demand one
    // keeps its seek bar (a bare media url is treated as live). The list is read as HLS playlists:
    // a direct file or a DASH manifest in it would be served through the wrong proxy.
    if (isHlsPlaylist(supplied)) medias = JSON.stringify([supplied]);
    // Carry over the headers the sniffer captured on this tab. A host that checks Referer or Origin
    // refuses a request arriving without them, so the address alone is not enough to fetch it.
    const det = await browser.runtime.sendMessage({ cmd: "getDetected", tabId: tb.id }).catch(() => null);
    const seen = (det && det.sources || []).find(s => s.headers && Object.keys(s.headers).length);
    headers = JSON.stringify((seen && seen.headers) || {});
  } else if (!isSupported(url)) {
    // unknown site -> use the media the background sniffer captured or page ladder rungs. Prefer the HLS sources;
    // fall back to direct file or discovered ladder rendition.
    const det = await browser.runtime.sendMessage({ cmd: "getDetected", tabId: tb.id }).catch(() => null);
    const lr = await readPageLadder(tb.id).catch(() => ({ ladder: {} }));
    const el = await readPageMedia(tb.id);
    const lad = effectivePageLadder(lr, url);
    const hs = Object.keys(lad).map(Number).sort((a, b) => qualityScore(b, cachedPrefOrder) - qualityScore(a, cachedPrefOrder));
    if (hs.length) ladder = JSON.stringify(lad);
    const pickedQ = qCtx.quality.value;
    const pick = pickVideo({
      sources: mergePlayerSources((det && det.sources) || [], lr, url), ladder: lad, lr, pm: el,
      height: pickedQ ? qualityRank(pickedQ) : 0, score: prefScore,
    });
    const src = pick.source;
    // a lone preview is not the video: send no media and let the page itself be resolved
    const previewOnly = pick.trailerOnly && !(src && src.canonical);
    if (!previewOnly) media = pick.url;
    if (!headers && src && src.headers && Object.keys(src.headers).length) {
      headers = JSON.stringify(src.headers);
    }
    if (!headers && url) {
      try { headers = JSON.stringify({ Referer: url, Origin: new URL(url).origin }); } catch {}
    }
    if (!media || media === el.url) pageImage = el.og || "";
    if (!media && !previewOnly) {
      castEnabled();
      notify(tOr("noSourceFound", "No video source detected yet (start playing the video if needed)"));
      return;
    }
    const hls = pick.sources.filter(s => s.type === "hls");
    if (hls.length && !medias) medias = JSON.stringify(hls.map(s => s.url));
    if (hs.length && !medias) medias = JSON.stringify(hs.map(h => lad[h]));
  } else {
    // A helper-resolved page may also expose a recording of the ongoing broadcast, which its player
    // fetches over the wire once the viewer rewinds. Every sniffed playlist goes along as a candidate;
    // the helper tells the recording apart from the live window by content, and only then offers a
    // rewind. Watching live stays on the low-latency edge either way.
    dvrRec = await tabRecording(tb.id);
    const pm = await readPageMedia(tb.id);
    if (pm.ytState === "upcoming" || (qCtx.quality && qCtx.quality.upcoming)) {
      castEnabled();
      if (isAppend && $("appendCurrentBtn")) $("appendCurrentBtn").disabled = false;
      notify(tOr("errUpcoming", "This YouTube premiere/stream is scheduled and has not started yet."), "err");
      return;
    }
    pageYtState = pm.ytState || pageYtState || "";
    pageLive = pm.ytState ? (pm.ytState === "live") : !!pm.live;
    pageBehind = pageLive && !pm.atEdge ? (pm.behind || 0) : 0;
    pageWindow = pageLive ? (pm.dvrWindow || 0) : 0;
    pgNote = pageNote(pm);
    pageImage = pm.og || "";
  }
  try {
    // POST: the captured request headers (incl. Cookie) go in the body, never the URL/query.
    const body =
      `url=${encodeURIComponent(url)}&device=${encodeURIComponent(dev.host)}` +
      `&name=${encodeURIComponent(dev.name)}&title=${encodeURIComponent(what)}` +
      `&quality=${encodeURIComponent(quality)}&kind=${encodeURIComponent(dev.kind || "dlna")}` +
      (media ? `&media=${encodeURIComponent(media)}&headers=${encodeURIComponent(headers)}` : ``) +
      (medias ? `&medias=${encodeURIComponent(medias)}` : ``) +
      (ladder ? `&ladder=${encodeURIComponent(ladder)}` : ``) +
      (dvrRec ? `&dvrrec=${encodeURIComponent(dvrRec)}` : ``) +
      (dvrRec && castFrom >= 0 ? `&dvrstart=${Math.floor(castFrom)}` : ``) +
      (!dvrRec && castFrom > 0 ? `&start=${Math.floor(castFrom)}` : ``) +
      // what the page reported, for the helper's log
      (pgNote ? `&pg=${encodeURIComponent(pgNote)}` : ``) +
      // what the cast shows the other devices on the network, and whether they can control it (settings page)
      (castOpts.castMeta ? `&meta=1` : ``) +
      (castOpts.castMeta && pageImage ? `&thumb=${encodeURIComponent(pageImage)}` : ``) +
      (castOpts.castOthers ? `&others=1` : ``) +
      (castOpts.castAwake === false ? `&awake=0` : ``) +
      (castOpts.deviceProfile && castOpts.deviceProfile !== "auto" ? `&profile=${encodeURIComponent(castOpts.deviceProfile)}` : ``) +
      (castOpts.forceHls ? `&force_hls=1` : ``) +
      (tune
        ? (tune.strategy && tune.strategy !== "auto"
            ? `&strategy=${encodeURIComponent(tune.strategy)}` +
              (tune.params && Object.keys(tune.params).length ? `&params=${encodeURIComponent(JSON.stringify(tune.params))}` : ``)
            : `&nosaved=1`)
        : (castOpts.deliveryStrategy && castOpts.deliveryStrategy !== "auto" ? `&strategy=${encodeURIComponent(castOpts.deliveryStrategy)}` : ``)) +
      // a quality the viewer picked while casting holds: the helper never steps it down
      (recastHold ? `&hold=1` : ``) +
      (over && over.append
        ? `&append=1&mode=${queueAppendMode ? "append" : "playlist"}&append_mode=${queueAppendMode ? "1" : "0"}`
        : (queueAppendMode ? `&mode=append&append_mode=1` : `&mode=playlist`));
    castFrom = -1; castBehind = 0;      // consumed: a later plain cast opens on the live edge
    recastHold = false;
    const r = await call("/cast", { method: "POST", body });
    if (r.ok) {
      if (over && over.append) {
        if ($("appendCurrentBtn")) $("appendCurrentBtn").disabled = false;
        lastStatus = Object.assign({}, lastStatus || {}, {
          queue_mode: r.queue_mode || (lastStatus && lastStatus.queue_mode) || "playlist",
          current_track: Number(r.current_track || 0),
          current_track_title: r.current_track_title || "",
          playlist_count: Number(r.playlist_count || 2),
          playlist: r.playlist || (lastStatus && lastStatus.playlist) || [],
        });
        notify(tOr("appendedSuccess", "Video appended to cast timeline!"), "info");
        renderPlaylistStatus(lastStatus.playlist);
        renderSeek(r);
        return;
      }
      lastStatus = Object.assign({}, lastStatus || {}, {
        casting: true,
        kind: r.kind || dev.kind || "dlna",
        strategy: r.strategy || "",
        queue_mode: r.queue_mode || (queueAppendMode ? "append" : "playlist"),
        current_track: Number(r.current_track || 0),
        current_track_title: r.current_track_title || "",
        playlist_count: Number(r.playlist_count || 1),
        playlist: r.playlist || [],
      });
      // remember this cast's quality list extension-wide so the cast view shows it in any window/tab
      // without re-deriving it (the renditions don't change for the life of the cast).
      try { await browser.storage.session.set({ castQuals: { url: r.url || url, manual: !!supplied,
        qualities: supplied ? [] : (qCtx.quality.qualities || []) } }); } catch {}
      const chosen = tune && tune.strategy !== "auto" ? tune.strategy
        : (castOpts.deliveryStrategy && castOpts.deliveryStrategy !== "auto" ? castOpts.deliveryStrategy : "");
      // which tab is casting: the panel offers to go back to it, and tab ids work without URL access
      browser.storage.session.set({ castTab: { id: tb.id, url: r.url || url } }).catch(() => {});
      showCasting(r.name || dev.name, whatOf(r) || what, r.url || url, r.quality || quality, r.strategy || chosen);
    }
    else {
      castEnabled();
      if ($("appendCurrentBtn")) $("appendCurrentBtn").disabled = false;
      notify(castFailMsg(r), "err");
    }
  } catch (e) {
    castEnabled();
    if ($("appendCurrentBtn")) $("appendCurrentBtn").disabled = false;
    notify(e && e.unauthorized ? t("needTokenHint") : t("errNoHelper"), "err");
  }
}

async function stopCast() {
  try { await call("/stop"); } catch {}
  try { await browser.storage.session.remove("castQuals"); } catch {}   // the cached quality list is stale now
  await showPicker();
}

function isDirectBrowserMedia(u) {
  if (!isHttpUrl(u)) return false;
  const path = String(u).split("?")[0].toLowerCase();
  return /\.(?:mp4|webm|m4v|mov|ogg|ogv)$/i.test(path);
}

function pickPlayableExtensionUrl(mediaUrl, candidateSources) {
  const cleanPrimary = isHttpUrl(mediaUrl) ? normalizeMediaUrl(mediaUrl) : "";
  if (cleanPrimary && !isPreviewOrTrailer(cleanPrimary)) {
    return cleanPrimary;
  }
  const cands = [];
  if (Array.isArray(candidateSources)) {
    for (const s of candidateSources) {
      const raw = (s && typeof s === "object") ? s.url : s;
      if (isHttpUrl(raw)) cands.push(normalizeMediaUrl(raw));
    }
  }
  const nonPreview = cands.filter(u => !isPreviewOrTrailer(u));
  if (nonPreview.length) {
    nonPreview.sort((a, b) => qualityScore(b, cachedPrefOrder) - qualityScore(a, cachedPrefOrder));
    return nonPreview[0];
  }
  return cleanPrimary || cands[0] || "";
}

let extCombinedState = null;
let activeSinglePreviewToken = null;
let activeExtPreviewHandle = null;
let screenRemoteTimer = null;

function cleanupExtPreview(vid) {
  if (screenRemoteTimer) {
    clearInterval(screenRemoteTimer);
    screenRemoteTimer = null;
  }
  if (activeExtPreviewHandle) {
    try { activeExtPreviewHandle.destroy(true); } catch {}
    activeExtPreviewHandle = null;
  }
  if (vid) {
    vid.onerror = null;
    vid.onloadedmetadata = null;
    vid.onresize = null;
    vid.onplay = null;
    vid.onpause = null;
    vid.ontimeupdate = null;
    vid.onended = null;
    vid.pause();
    vid.removeAttribute("src");
    vid.load();
  }
}

function formatExtClock(sec) {
  const s = Math.max(0, Math.floor(sec || 0));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = s % 60;
  const pad = n => String(n).padStart(2, "0");
  return h > 0 ? `${h}:${pad(m)}:${pad(r)}` : `${pad(m)}:${pad(r)}`;
}

async function startPlannedPreviewOnVideo(vid, req, opts = {}) {
  const tok = authToken || ((await browser.storage.local.get(["token"])).token || "");
  if (!tok) {
    if (isDirectBrowserMedia(req.url) && req.url.includes("127.0.0.1")) {
      vid.src = req.url;
      return { mode: "progressive", timeline_kind: "vod", duration: 0, yt_state: "", quality: "" };
    }
    const err = new Error(t("needTokenHint") || "Helper token required to preview this stream.");
    err.status = 401;
    err.reason = "unauthorized";
    throw err;
  }

  const cUrls = Array.isArray(req.candidates)
    ? req.candidates
        .map(s => (s && s.url) ? normalizeMediaUrl(s.url) : normalizeMediaUrl(s))
        .filter(u => isHttpUrl(u))
        .slice(0, 12)
    : [];

  const supportedCodecs = (typeof SlcMsePlayer !== "undefined")
    ? SlcMsePlayer.probeSupportedMseCodecs()
    : [];

  const plan = await SlcMsePlayer.planPreviewStream(CONTROL, tok, {
    url: req.url,
    page_url: req.pageUrl || "",
    quality: (req.quality && req.quality !== "auto") ? req.quality : "best",
    headers: req.headers || {},
    candidates: cUrls,
    supported_codecs: supportedCodecs,
    title: req.title || "",
  });

  if (typeof opts.isCurrent === "function" && !opts.isCurrent()) {
    SlcMsePlayer.closePreviewOnServer(CONTROL, plan.sid, tok);
    return null;
  }

  const startAt = Math.max(0, Number(opts.startAt) || 0);
  if (plan.mode === "progressive" || plan.mode === "live") {
    const mediaPath = plan.media_url || "";
    const mediaSrc = mediaPath.startsWith("http") ? mediaPath : `${CONTROL}${mediaPath}`;
    activeExtPreviewHandle = {
      sid: plan.sid,
      destroy(notifyServer = true) {
        if (notifyServer && plan.sid) {
          SlcMsePlayer.closePreviewOnServer(CONTROL, plan.sid, tok);
        }
      },
    };
    vid.src = mediaSrc;
  } else {
    activeExtPreviewHandle = SlcMsePlayer.attachMsePreview(vid, plan, CONTROL, tok, {
      startAt,
      onReady: opts.onReady,
      onError: opts.onMseError,
    });
  }
  return plan;
}

async function playQueueInExtension(startGlobalSec = 0) {
  if (!Array.isArray(castQueue) || castQueue.length === 0) {
    notify(t("queueEmpty") || "Queue is empty", "err");
    return;
  }
  const box = $("extPlayerBox");
  const vid = $("extPlayer");
  const cBar = $("extCombinedBar");
  const tEl = $("extPlayerTitle");
  const bEl = $("extPlayerBadge");
  const nEl = $("extPlayerNote");
  const seekEl = $("extCombinedSeek");
  const chEl = $("extCombinedChapter");
  const tmEl = $("extCombinedTime");
  const prevBtn = $("extCombinedPrev");
  const nextBtn = $("extCombinedNext");
  if (!box || !vid) return;

  let curStart = 0;
  const slots = castQueue.map((it, idx) => {
    const dur = (Number(it.duration) > 0) ? Number(it.duration) : 30;
    const picked = pickPlayableExtensionUrl(it.media || it.url, it.medias) || normalizeMediaUrl(it.media || it.url || "");
    const slot = {
      idx,
      title: it.title || `Video ${idx + 1}`,
      mediaUrl: picked,
      pageUrl: isHttpUrl(it.url) ? it.url : "",
      headers: it.headers || {},
      medias: it.medias || [],
      quality: it.quality || "best",
      resBadge: resolveQueueItemQuality(it),
      start: curStart,
      dur,
      end: curStart + dur,
    };
    curStart += dur;
    return slot;
  });
  const totalDur = Math.max(1, curStart);
  const state = {
    slots,
    totalDur,
    curIdx: -1,
    isDummy: false,
    userScrubbing: false,
  };
  activeSinglePreviewToken = null;
  extCombinedState = state;

  box.hidden = false;
  if (cBar) cBar.hidden = false;
  if (seekEl) {
    seekEl.min = "0";
    seekEl.max = String(Math.round(totalDur));
    seekEl.value = String(Math.round(startGlobalSec));
  }

  const updateReadout = (gSec) => {
    const clamped = Math.max(0, Math.min(totalDur, gSec));
    if (tmEl) tmEl.textContent = `${formatExtClock(clamped)} / ${formatExtClock(totalDur)}`;
    if (seekEl && !state.userScrubbing) seekEl.value = String(Math.round(clamped));
  };

  const loadSlotAt = async (idx, localSec = 0) => {
    if (extCombinedState !== state) return;
    if (idx < 0 || idx >= state.slots.length) return;
    const slot = state.slots[idx];
    const cleanLocal = Math.max(0, Math.min(localSec, Math.max(0, slot.dur - 0.5)));
    const sameLoaded = (state.curIdx === idx && !state.isDummy && vid.src);
    if (sameLoaded && vid.readyState >= 1) {
      try {
        vid.currentTime = cleanLocal;
        updateReadout(slot.start + cleanLocal);
        vid.play().catch(() => null);
        return;
      } catch {}
    }

    state.curIdx = idx;
    state.isDummy = false;

    if (tEl) tEl.textContent = `Appended Queue (${state.slots.length} videos)`;
    if (bEl) { bEl.textContent = slot.resBadge || ""; bEl.hidden = !slot.resBadge; }
    if (chEl) chEl.textContent = `Part ${idx + 1}/${state.slots.length} · ${slot.title}`;
    if (prevBtn) { prevBtn.hidden = false; prevBtn.disabled = idx <= 0; }
    if (nextBtn) { nextBtn.hidden = false; nextBtn.disabled = idx >= state.slots.length - 1; }
    if (nEl) nEl.textContent = slot.mediaUrl ? "Loading part..." : "No source URL — playing white frame placeholder...";
    updateReadout(slot.start + cleanLocal);

    cleanupExtPreview(vid);

    const playDummySlate = async (reason) => {
      if (extCombinedState !== state || state.isDummy) return;
      cleanupExtPreview(vid);
      state.isDummy = true;
      if (nEl) nEl.textContent = `Part ${idx + 1} unavailable (${reason}) — white frame placeholder`;
      const tok = authToken || ((await browser.storage.local.get(["token"])).token || "");
      vid.src = `${CONTROL}/stream?dummy=1&dur=5${tok ? "&token=" + encodeURIComponent(tok) : ""}`;
      vid.play().catch(() => null);
    };

    vid.onloadedmetadata = () => {
      if (extCombinedState !== state) return;
      if (!state.isDummy && activeExtPreviewHandle && !activeExtPreviewHandle.mediaSource && cleanLocal > 0.5) {
        try { vid.currentTime = cleanLocal; } catch {}
      }
      if (nEl && nEl.textContent.startsWith("Loading")) nEl.textContent = "";
    };
    vid.ontimeupdate = () => {
      if (extCombinedState !== state) return;
      const gNow = slot.start + (state.isDummy ? cleanLocal : (vid.currentTime || 0));
      updateReadout(gNow);
    };
    vid.onended = () => {
      if (extCombinedState !== state) return;
      if (idx + 1 < state.slots.length) loadSlotAt(idx + 1, 0);
      else if (nEl) nEl.textContent = "Reached end of appended video queue.";
    };
    vid.onerror = () => {
      if (extCombinedState !== state) return;
      if (!state.isDummy) playDummySlate("stream error");
      else if (idx + 1 < state.slots.length) loadSlotAt(idx + 1, 0);
    };

    if (!slot.mediaUrl) {
      await playDummySlate("missing media");
      return;
    }
    try {
      const plan = await startPlannedPreviewOnVideo(
        vid,
        {
          url: slot.mediaUrl,
          pageUrl: slot.pageUrl,
          quality: slot.quality,
          headers: slot.headers,
          candidates: slot.medias,
          title: slot.title,
        },
        {
          startAt: cleanLocal,
          isCurrent: () => extCombinedState === state && state.curIdx === idx,
          onMseError: () => {
            if (extCombinedState === state && !state.isDummy) playDummySlate("MSE error");
          },
        }
      );
      if (!plan || extCombinedState !== state) return;
      if (plan.duration > 0 && Math.abs(plan.duration - slot.dur) > 2) {
        slot.dur = plan.duration;
      }
      vid.play().catch(() => {
        if (nEl && !vid.error && !state.isDummy) nEl.textContent = "Click play on video controls to start.";
      });
    } catch (err) {
      if (extCombinedState !== state) return;
      await playDummySlate((err && err.message) || "unavailable");
    }
  };

  if (seekEl) {
    seekEl.oninput = () => {
      state.userScrubbing = true;
      if (tmEl) tmEl.textContent = `${formatExtClock(Number(seekEl.value))} / ${formatExtClock(totalDur)}`;
    };
    seekEl.onchange = () => {
      state.userScrubbing = false;
      const tSec = Number(seekEl.value) || 0;
      const found = state.slots.find(s => tSec >= s.start && tSec < s.end) || state.slots[state.slots.length - 1];
      loadSlotAt(found.idx, Math.max(0, tSec - found.start));
    };
  }
  if (prevBtn) prevBtn.onclick = () => { if (state.curIdx > 0) loadSlotAt(state.curIdx - 1, 0); };
  if (nextBtn) nextBtn.onclick = () => { if (state.curIdx + 1 < state.slots.length) loadSlotAt(state.curIdx + 1, 0); };

  const initSlot = slots.find(s => startGlobalSec >= s.start && startGlobalSec < s.end) || slots[0];
  await loadSlotAt(initSlot.idx, Math.max(0, startGlobalSec - initSlot.start));
}

async function playInExtension(mediaUrl, title, resBadge, headers, candidateSources, pageUrl, knownDuration = 0, opts = {}) {
  extCombinedState = null;
  const cBar = $("extCombinedBar");
  if (cBar) cBar.hidden = true;
  const box = $("extPlayerBox");
  const vid = $("extPlayer");
  const tEl = $("extPlayerTitle");
  const bEl = $("extPlayerBadge");
  const nEl = $("extPlayerNote");
  if (!box || !vid) return;

  let resolvedTabUrl = isHttpUrl(pageUrl) ? pageUrl : "";
  if (!resolvedTabUrl) {
    try {
      const tb = await activeTab();
      if (tb && isHttpUrl(tb.url)) resolvedTabUrl = tb.url;
    } catch {}
  }

  mediaUrl = isHttpUrl(mediaUrl) ? normalizeMediaUrl(mediaUrl) : "";
  if (!mediaUrl && resolvedTabUrl) {
    mediaUrl = resolvedTabUrl;
  }
  if (!mediaUrl) {
    notify(t("noSourceFound") || "No playable media detected yet", "err");
    return;
  }

  const isLiveHint = !!(opts && opts.isLive);
  const previewQuality = (opts && opts.quality) ? String(opts.quality) : "best";
  const applyBadge = (liveFlag, qLabel) => {
    const qTxt = qLabel || resBadge || "";
    const txt = liveFlag ? (qTxt ? `${qTxt} · 🔴 Live` : "🔴 Live") : qTxt;
    if (bEl) {
      bEl.textContent = txt;
      bEl.hidden = !txt;
    }
  };

  if (tEl) tEl.textContent = title || "Media Preview";
  applyBadge(isLiveHint, "");
  if (nEl) nEl.textContent = isLiveHint ? "Loading live stream..." : "Loading media preview...";
  box.hidden = false;

  let hdrs = headers;
  if (!hdrs || typeof hdrs !== "object" || Object.keys(hdrs).length === 0) {
    if (resolvedTabUrl) {
      try { hdrs = { Referer: resolvedTabUrl, Origin: new URL(resolvedTabUrl).origin }; } catch {}
    }
  }

  const singleToken = { active: true };
  activeSinglePreviewToken = singleToken;
  cleanupExtPreview(vid);

  const showPreviewError = async (err) => {
    if (activeSinglePreviewToken !== singleToken || !nEl) return;
    const reason = (err && err.reason) || "";
    const status = (err && err.status) || 0;
    const msg = (err && err.message) || "";
    if (status === 451 || reason === "drm") {
      nEl.textContent = tOr("errDrm", "This stream is DRM-protected. Try 'Switch to Screen / Tab Cast' above instead.");
      return;
    }
    if (status === 425 || reason === "upcoming") {
      nEl.textContent = tOr("errUpcoming", "This YouTube premiere/stream is scheduled and has not started yet.");
      return;
    }
    if (status === 401 || status === 403 || reason === "unauthorized") {
      nEl.textContent = t("needTokenHint") || "Helper token required to preview this stream.";
      return;
    }
    if (reason === "ffmpeg_required") {
      nEl.textContent = "ffmpeg is required on the helper machine to preview this stream in the browser. You can still cast directly to your device.";
      return;
    }
    const needsPerm = (mediaUrl === resolvedTabUrl && !(await hasDetectPermission()));
    if (needsPerm && /html|login|unsupported/i.test(msg)) {
      nEl.textContent = "Could not extract stream URL (page requires login/session). Click 'Enable source detection' below and reload the tab.";
      return;
    }
    nEl.textContent = msg ? `Preview failed: ${msg}` : "Playback error in extension preview. Try casting directly to your device.";
  };

  vid.onloadedmetadata = () => {
    if (activeSinglePreviewToken !== singleToken) return;
    if (nEl && nEl.textContent.startsWith("Loading")) nEl.textContent = "";
  };
  vid.onerror = () => {
    if (activeSinglePreviewToken !== singleToken || !nEl) return;
    const errCode = vid.error ? vid.error.code : 0;
    if (errCode === 4) {
      nEl.textContent = "Video format or codec not supported by browser preview. Cast directly to your device.";
    } else {
      nEl.textContent = "Playback error in extension preview. Try casting directly to your device.";
    }
  };

  try {
    const plan = await startPlannedPreviewOnVideo(
      vid,
      {
        url: mediaUrl,
        pageUrl: resolvedTabUrl,
        quality: previewQuality,
        headers: hdrs,
        candidates: candidateSources,
        title: title || "",
      },
      {
        isCurrent: () => activeSinglePreviewToken === singleToken,
        onMseError: (err) => showPreviewError(err),
      }
    );
    if (!plan || activeSinglePreviewToken !== singleToken) return;
    const isLivePlan = plan.timeline_kind === "live";
    applyBadge(isLivePlan, plan.quality || "");
    if (nEl && !isLivePlan && nEl.textContent.startsWith("Loading")) {
      nEl.textContent = "Buffering stream via local helper...";
    }
    vid.play().catch(err => {
      console.warn("In-extension playback info:", err);
      if (nEl && !vid.error) {
        nEl.textContent = "Autoplay paused: click play on the video controls.";
      }
    });
  } catch (err) {
    await showPreviewError(err);
  }
}

async function togglePlayPause() {
  const btn = $("playPauseBtn");
  if (btn) btn.disabled = true;
  try {
    const cmd = dlnaPaused ? "/play" : "/pause";
    const r = await call(cmd, { method: "POST" });
    if (r && r.ok) {
      dlnaPaused = !dlnaPaused;
      if (btn) btn.textContent = dlnaPaused ? "▶ Play" : "⏸ Pause";
    }
  } catch (err) {
    notify((err && err.message) || "Play/Pause control failed", "err");
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function updateTuneSiteQualDisplay() {
  const sel = $("tuneSiteQual");
  const customRow = $("tuneSiteQualCustomRow");
  const customInput = $("tuneSiteQualCustom");
  if (!sel) return;
  const tb = await activeTab();
  const url = tb && tb.url ? tb.url : activeUrl;
  let domain = "";
  try { domain = new URL(url).hostname.toLowerCase().replace(/^www\./, ""); } catch {}
  if (!domain) return;

  const st = await browser.storage.local.get(["qualityPrefSites"]);
  const siteMap = st.qualityPrefSites || {};
  const currentVal = siteMap[domain] || "global";

  if (["global", "6k_vr", "max_res", "1080p_first"].includes(currentVal)) {
    sel.value = currentVal;
    if (customRow) customRow.hidden = true;
  } else {
    sel.value = "custom";
    if (customRow) customRow.hidden = false;
    if (customInput) customInput.value = currentVal;
  }
}

function triggerHelperDownload(dlUrl, filename) {
  const a = document.createElement("a");
  a.href = dlUrl;
  a.download = filename || "video.mp4";
  a.style.display = "none";
  document.body.appendChild(a);
  a.click();
  setTimeout(() => a.remove(), 1000);
}

async function downloadMediaUrl({ url, pageUrl, title, quality, headers }) {
  const tok = authToken || ((await browser.storage.local.get(["token"])).token || "");
  const q = new URLSearchParams({
    url: url || pageUrl || "",
    title: title || "video",
    quality: quality || "best",
  });
  if (pageUrl) q.set("page_url", pageUrl);
  if (headers && typeof headers === "object" && Object.keys(headers).length) {
    q.set("headers", JSON.stringify(headers));
  }
  if (tok) q.set("token", tok);
  triggerHelperDownload(`${CONTROL}/download?${q.toString()}`, `${(title || "video").replace(/[^\w.-]+/g, "_")}.mp4`);
}

$("detectedDownloadBtn")?.addEventListener("click", async () => {
  const tb = await activeTab();
  const tabUrl = (tb && isHttpUrl(tb.url)) ? tb.url : "";
  const det = tb && tb.id ? await browser.runtime.sendMessage({ cmd: "getDetected", tabId: tb.id }).catch(() => null) : null;
  const pm = tb && tb.id ? await readPageMedia(tb.id).catch(() => null) : null;
  if (pm && pm.drm) {
    notify("DRM-protected stream — use Switch to Screen / Tab Cast -> Download Recording.", "err");
    return;
  }
  let lr = { ladder: {} };
  try {
    if (tb && tb.id && !isSupported(tabUrl)) lr = await readPageLadder(tb.id).catch(() => ({ ladder: {} }));
  } catch {}
  const lad = effectivePageLadder(lr, tabUrl);
  const rawSources = mergePlayerSources(((det && det.sources) || []).filter(s => s && isHttpUrl(s.url)), lr, tabUrl);
  const pickedQ = (qCtx.quality && qCtx.quality.value) || "best";
  const pickedH = pickedQ && pickedQ !== "best" && pickedQ !== "auto" ? qualityRank(pickedQ) : 0;
  const pick = pickVideo({ sources: rawSources, ladder: lad, lr, pm, height: pickedH, score: prefScore });
  let bestUrl = pick.url || tabUrl;
  if (!bestUrl) { notify(t("noSourceFound") || "No downloadable media found", "err"); return; }
  const title = (det && det.title) || (pm && pm.title) || (tb && tb.title) || "video";
  await downloadMediaUrl({
    url: normalizeMediaUrl(bestUrl),
    pageUrl: tabUrl,
    title,
    quality: pickedQ,
    headers: pick.headers || (rawSources[0] && rawSources[0].headers) || {},
  });
});

$("detectedPlayBtn")?.addEventListener("click", async () => {
  const tb = await activeTab();
  const tabUrl = (tb && isHttpUrl(tb.url)) ? tb.url : "";
  const det = tb && tb.id ? await browser.runtime.sendMessage({ cmd: "getDetected", tabId: tb.id }).catch(() => null) : null;
  const pm = tb && tb.id ? await readPageMedia(tb.id).catch(() => null) : null;
  let lr = { ladder: {} };
  let lad = {};
  let ladderSources = [];
  try {
    if (tb && tb.id && !isSupported(tabUrl)) {
      lr = await readPageLadder(tb.id).catch(() => ({ ladder: {} }));
    }
    lad = effectivePageLadder(lr, tabUrl);
    const hs = Object.keys(lad).map(Number).sort((a, b) => qualityScore(b, cachedPrefOrder) - qualityScore(a, cachedPrefOrder));
    ladderSources = hs.map(h => lad[h]).filter(u => isHttpUrl(u));
  } catch {}

  const rawSources = mergePlayerSources(((det && det.sources) || []).filter(s => s && isHttpUrl(s.url)), lr, tabUrl);
  const pickedQ = (qCtx.quality && qCtx.quality.value) || "best";
  const pickedH = pickedQ && pickedQ !== "best" && pickedQ !== "auto" ? qualityRank(pickedQ) : 0;
  const pick = pickVideo({ sources: rawSources, ladder: lad, lr, pm, height: pickedH, score: prefScore });
  const allCandidates = ladderSources.length ? [...new Set(ladderSources)] : [...pick.sources];
  const cachedUrl = (tabUrl && tabUrl === lastDetectedTabUrl && isHttpUrl(lastDetectedMediaUrl)
    && !isPreviewOrTrailer(lastDetectedMediaUrl)) ? lastDetectedMediaUrl : "";

  let bestUrl = (pick.trailerOnly && cachedUrl) || pick.url || cachedUrl;
  bestUrl = pickPlayableExtensionUrl(bestUrl, allCandidates);
  if (!bestUrl && tabUrl) {
    bestUrl = tabUrl;
  }

  const title = (det && det.title) || (pm && pm.title) || (tb && tb.title) || $("detectedName")?.textContent || "Detected Media";
  const res = (pickedQ && pickedQ !== "best") ? formatQualityTag(pickedQ) : ($("detectedResBadge")?.textContent || "");

  if ((pm && pm.drm || (qCtx.quality && qCtx.quality.drm)) && (!pick.url || isDashPlaylist(bestUrl) || bestUrl === tabUrl)) {
    const box = $("extPlayerBox");
    const vid = $("extPlayer");
    const cBar = $("extCombinedBar");
    const tEl = $("extPlayerTitle");
    const bEl = $("extPlayerBadge");
    const nEl = $("extPlayerNote");
    if (cBar) cBar.hidden = true;
    cleanupExtPreview(vid);
    if (tEl) tEl.textContent = title;
    if (bEl) { bEl.textContent = res ? `${res} · DRM` : "DRM"; bEl.hidden = false; }
    if (nEl) nEl.textContent = tOr("errDrm", "This stream is DRM-protected, so it can't be cast.");
    if (box) box.hidden = false;
    return;
  }

  if ((pm && pm.ytState === "upcoming") || (qCtx.quality && qCtx.quality.upcoming)) {
    const box = $("extPlayerBox");
    const vid = $("extPlayer");
    const cBar = $("extCombinedBar");
    const tEl = $("extPlayerTitle");
    const bEl = $("extPlayerBadge");
    const nEl = $("extPlayerNote");
    if (cBar) cBar.hidden = true;
    cleanupExtPreview(vid);
    if (tEl) tEl.textContent = title;
    if (bEl) { bEl.textContent = "⏳ Upcoming"; bEl.hidden = false; }
    if (nEl) nEl.textContent = tOr("errUpcoming", "This YouTube premiere/stream is scheduled and has not started yet.");
    if (box) box.hidden = false;
    return;
  }

  let hdrs = pick.headers || (rawSources[0] && rawSources[0].headers) || {};
  if (!hdrs || typeof hdrs !== "object") hdrs = {};
  else hdrs = Object.assign({}, hdrs);

  if (tabUrl) {
    if (!hdrs.Referer && !hdrs.referer) {
      try { hdrs.Referer = tabUrl; } catch {}
    }
    if (!hdrs.Origin && !hdrs.origin) {
      try { hdrs.Origin = new URL(tabUrl).origin; } catch {}
    }
  }

  if (bestUrl) {
    bestUrl = normalizeMediaUrl(bestUrl);
    const isLivePlay = !!(pm && pm.live);
    const knownDur = (!isLivePlay && pm && Number.isFinite(pm.d) && pm.d > 0) ? pm.d : 0;
    playInExtension(bestUrl, title, res, hdrs, allCandidates, tabUrl, knownDur, {
      quality: pickedQ,
      isLive: isLivePlay,
      ytState: (pm && pm.ytState) || "",
    });
  } else {
    notify(t("noSourceFound") || "No playable media detected yet", "err");
  }
});
$("extPlayerClose")?.addEventListener("click", () => {
  extCombinedState = null;
  activeSinglePreviewToken = null;
  const cBar = $("extCombinedBar");
  if (cBar) cBar.hidden = true;
  const box = $("extPlayerBox");
  const vid = $("extPlayer");
  cleanupExtPreview(vid);
  if (box) box.hidden = true;
});
$("playQueueBtn")?.addEventListener("click", () => playQueueInExtension(0));
$("playPauseBtn")?.addEventListener("click", togglePlayPause);

$("castBtn").addEventListener("click", castCurrentTab);
$("castAddQueueBtn")?.addEventListener("click", onCastAddQueue);
$("switchAddQueueBtn")?.addEventListener("click", onSwitchAddQueue);
$("prevTrackBtn")?.addEventListener("click", skipPrevTrack);
$("nextTrackBtn")?.addEventListener("click", skipNextTrack);
$("appendCurrentBtn")?.addEventListener("click", () => castCurrentTab({ append: true }));
$("addToQueueBtn")?.addEventListener("click", () => addToQueue());
$("addAllTabsBtn")?.addEventListener("click", addAllTabs);
$("castQueueBtn")?.addEventListener("click", castQueueVideos);
$("clearQueueBtn")?.addEventListener("click", clearQueue);
$("renewLinksBtn")?.addEventListener("click", openAllQueuePages);
$("backupPlaylistsBtn")?.addEventListener("click", backupPlaylists);
$("savedPlaylistSelect")?.addEventListener("change", (e) => {
  activePlaylistId = e.target.value || "";
  const actions = $("savedPlaylistActions");
  if (actions) actions.hidden = !activePlaylistId;
  cacheSavedPlaylistsLocal();
});
$("newPlaylistBtn")?.addEventListener("click", () => openPlaylistNamePrompt("new"));
$("saveQueuePlaylistBtn")?.addEventListener("click", () => openPlaylistNamePrompt("save"));
$("renameSavedPlaylistBtn")?.addEventListener("click", () => openPlaylistNamePrompt("rename"));
$("playlistNameConfirmBtn")?.addEventListener("click", () => confirmPlaylistNamePrompt(false));
$("playlistNameOverwriteBtn")?.addEventListener("click", () => confirmPlaylistNamePrompt(true));
$("playlistNameCancelBtn")?.addEventListener("click", closePlaylistNamePrompt);
$("playlistNameInput")?.addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); confirmPlaylistNamePrompt(false); }
  else if (e.key === "Escape") { e.preventDefault(); closePlaylistNamePrompt(); }
});
$("loadSavedPlaylistBtn")?.addEventListener("click", () => loadSavedPlaylistIntoQueue(activePlaylistId, false));
$("castSavedPlaylistBtn")?.addEventListener("click", () => loadSavedPlaylistIntoQueue(activePlaylistId, true));
$("deleteSavedPlaylistBtn")?.addEventListener("click", deleteSelectedPlaylist);
$("toggleImportPlaylistBtn")?.addEventListener("click", () => toggleImportPanel());
$("playlistImportCancelBtn")?.addEventListener("click", () => toggleImportPanel(false));
$("playlistImportSubmitBtn")?.addEventListener("click", importPlaylistsFromUI);
$("playlistImportFile")?.addEventListener("change", async (e) => {
  const f = e.target.files && e.target.files[0];
  if (f && $("playlistImportText") && !$("playlistImportText").value.trim()) {
    try { $("playlistImportText").value = await f.text(); } catch {}
  }
  if (f && $("playlistImportName") && !$("playlistImportName").value.trim()) {
    $("playlistImportName").value = f.name.replace(/\.(?:json|m3u8?)$/i, "");
  }
});
$("exportJsonPlaylistBtn")?.addEventListener("click", () => exportPlaylists("json"));
$("exportM3uPlaylistBtn")?.addEventListener("click", () => exportPlaylists("m3u"));
$("modeAppendBtn")?.addEventListener("click", () => setQueueAppendMode(true));
$("modePlaylistBtn")?.addEventListener("click", () => setQueueAppendMode(false));
$("castModeAppendBtn")?.addEventListener("click", () => setQueueAppendMode(true));
$("castModePlaylistBtn")?.addEventListener("click", () => setQueueAppendMode(false));
$("queueAppendToggle")?.addEventListener("change", (e) => {
  setQueueAppendMode(!!e.target.checked);
});
$("shareToggleBtn")?.addEventListener("click", toggleShare);
$("shareRefreshBtn")?.addEventListener("click", refreshShare);
$("castShareToggleBtn")?.addEventListener("click", toggleShare);
$("castShareRefreshBtn")?.addEventListener("click", refreshShare);
$("quality").addEventListener("click", () => qToggleMenu("quality", () => {}));
$("castQuality").addEventListener("click", () => qToggleMenu("castQuality", changeCastQuality));
document.addEventListener("click", (e) => {   // click outside a trigger/menu closes any open menu
  if (e.target.closest(".qtrig") || e.target.closest(".qmenu")) return;
  $("qualityMenu").hidden = true; $("castQualityMenu").hidden = true;
}, true);
$("enableDetect").addEventListener("click", enableDetection);
$("grantTabBtn")?.addEventListener("click", enableDetection);
$("screenCastBtn")?.addEventListener("click", startScreenCast);
$("stopBtn").addEventListener("click", () => {
  browser.runtime.sendMessage({ action: "stopScreenCast" }).catch(() => {});
  return stopCast();
});
$("retryHelper").addEventListener("click", init);
$("getHelper").addEventListener("click", () => browser.tabs.create({ url: SITE_URL }));
$("openOptions").addEventListener("click", () => browser.runtime.openOptionsPage());
$("optionsBtn")?.addEventListener("click", () => browser.runtime.openOptionsPage());
$("reloadExtBtn")?.addEventListener("click", () => {
  notify(tOr("reloadingExt", "Reloading extension..."), "info");
  setTimeout(() => {
    try { browser.runtime.reload(); } catch {}
    window.close();
  }, 250);
});
$("manualToggle").addEventListener("click", () => {
  const row = $("manualRow");
  row.hidden = !row.hidden;
  if (!row.hidden) $("manualUrl").focus();
  syncCastLabel();
});
$("manualUrl").addEventListener("input", syncCastLabel);
$("manualPaste").addEventListener("click", async () => {
  try { $("manualUrl").value = (await navigator.clipboard.readText()).trim(); }
  catch { $("manualUrl").focus(); }   // clipboard read blocked -> the keyboard paste still works
  syncCastLabel();
});
$("startAtZero").addEventListener("click", () => {
  // The beginning of a window kept behind a live edge is however far back the source reaches, asked
  // for as more distance than any broadcast has; a recording's beginning is its moment zero.
  if (pageLive && !recUrl) { castBehind = FROM_THE_TOP; castFrom = -1; } else { castFrom = 0; castBehind = 0; }
  castCurrentTab();
});
$("startLive").addEventListener("click", () => { castFrom = -1; castBehind = 0; castCurrentTab(); });
$("startAtHere").addEventListener("click", () => {
  if (pageLive) { castBehind = pageBehind; castFrom = -1; } else { castFrom = pagePos; }
  castCurrentTab();
});
// A cast with a recording behind it is switched onto that recording at a moment; one carrying its
// own timeline is asked for a moment of what it is already playing. Same two points, different verb.
function rewindTo(sec) {
  const at = Math.max(0, Math.floor(sec));
  return castSeekable ? `/rewind?seek=1&t=${at}` : `/rewind?t=${at}`;
}
// Following the page on a replay is not a move within what is playing: the replay is anchored again,
// this time where the page is, and starts over from there. Its beginning is the same request with
// more distance asked for than any broadcast has, which the helper answers with the oldest moment
// the source still keeps.
function rewindFollow(sec) {
  return `/rewind?behind=${Math.max(0, Math.floor(sec))}`;
}
const FROM_THE_TOP = 864000;   // further back than any window reaches, so it lands on its oldest
$("rewindStart").addEventListener("click", async () => {
  try { await call(castReplay ? rewindFollow(FROM_THE_TOP) : rewindTo(0)); }
  catch { notify(t("errNoHelper"), "err"); }
});
$("rewindHere").addEventListener("click", async () => {
  // A page that answers how far behind the edge it sits names the point by that distance; one that
  // answers only its own time names it by that time, which a window over a recording counts the same way.
  try { await call(castReplay && castBehindNow > 0 ? rewindFollow(castBehindNow) : rewindTo(pagePos)); }
  catch { notify(t("errNoHelper"), "err"); }
});
$("backLive").addEventListener("click", async () => {
  // On a replay the edge is a point of the window like any other, reached by asking for no distance
  // behind it; on a cast with a recording it is the other source, and switching back to it.
  try { await call(castReplay ? rewindFollow(0) : "/rewind?live=1"); }
  catch { notify(t("errNoHelper"), "err"); }
});
$("notice").addEventListener("click", () => { $("notice").hidden = true; clearTimeout(noticeTimer); });
$("autoUp").addEventListener("click", backUpQuality);
$("helperOld").addEventListener("click", (e) => {
  e.preventDefault();
  if (updatingHelper) return;
  if (helperUpdateReady) updateHelperNow();
  else browser.tabs.create({ url: SITE_URL + "#update" });
});

// ---- Live Tuning Drawer ("Try another way") ----
let currentTuningSchema = null;

function formatTime(secs) {
  if (!secs || isNaN(secs) || secs < 0) return "00:00";
  const s = Math.round(secs);
  const m = Math.floor(s / 60);
  const sec = s % 60;
  if (m >= 60) {
    const h = Math.floor(m / 60);
    const remM = m % 60;
    return `${String(h).padStart(2, "0")}:${String(remM).padStart(2, "0")}:${String(sec).padStart(2, "0")}`;
  }
  return `${String(m).padStart(2, "0")}:${String(sec).padStart(2, "0")}`;
}

async function initTuningDrawer() {
  const toggle = $("tuningToggle");
  const drawer = $("tuningDrawer");
  if (!toggle || !drawer) return;

  toggle.addEventListener("click", async () => {
    const isHidden = drawer.hidden;
    drawer.hidden = !isHidden;
    const chev = $("tuningChev");
    if (chev) chev.textContent = isHidden ? "▴" : "▾";
    if (isHidden) {
      await loadTuningOptions();
    }
  });

  const stratSelect = $("tuneStrategy");
  if (stratSelect) {
    stratSelect.addEventListener("change", () => {
      onStrategySelected(stratSelect.value);
    });
  }

  const recastBtn = $("recastBtn");
  if (recastBtn) {
    recastBtn.addEventListener("click", async () => {
      if (tuneMode === "picker") await castWithTuneChoice();
      else await performRecast();
    });
  }

  const saveBtn = $("saveComboBtn");
  if (saveBtn) {
    saveBtn.addEventListener("click", async () => {
      await saveCurrentPreset();
    });
  }

  const clearBtn = $("clearComboBtn");
  if (clearBtn) {
    clearBtn.addEventListener("click", async () => {
      await clearCurrentPreset();
    });
  }

  const autoBtn = $("savedFailureAutoBtn");
  if (autoBtn) {
    autoBtn.addEventListener("click", async () => {
      const banner = $("savedFailureBanner");
      if (banner) banner.hidden = true;
      if (tuneMode === "picker") { await castCurrentTab({ tune: true, strategy: "auto" }); return; }
      await call("/tune", { method: "POST", json: { strategy: "auto" } });
    });
  }

  const delBtn = $("savedFailureDeleteBtn");
  if (delBtn) {
    delBtn.addEventListener("click", async () => {
      const banner = $("savedFailureBanner");
      if (banner) banner.hidden = true;
      await clearCurrentPreset();
    });
  }

  const siteQualSelect = $("tuneSiteQual");
  const customRow = $("tuneSiteQualCustomRow");
  const customInput = $("tuneSiteQualCustom");
  if (siteQualSelect) {
    siteQualSelect.addEventListener("change", async () => {
      const tb = await activeTab();
      const url = tb && tb.url ? tb.url : activeUrl;
      let domain = "";
      try { domain = new URL(url).hostname.toLowerCase().replace(/^www\./, ""); } catch {}
      if (!domain) return;

      const val = siteQualSelect.value;
      const st = await browser.storage.local.get(["qualityPrefSites"]);
      const siteMap = { ...(st.qualityPrefSites || {}) };

      if (val === "global") {
        delete siteMap[domain];
        if (customRow) customRow.hidden = true;
      } else if (val === "custom") {
        if (customRow) customRow.hidden = false;
        siteMap[domain] = (customInput && customInput.value.trim()) || DEFAULT_PREF_ORDER.join(", ");
      } else {
        if (customRow) customRow.hidden = true;
        siteMap[domain] = val;
      }
      await browser.storage.local.set({ qualityPrefSites: siteMap });
      cachedPrefOrder = await getEffectiveQualityPreferences(url);
      qSyncTrig("quality");
      qSyncTrig("castQuality");
      updateSourceStatus();
      notify(`Quality priority updated for ${domain}`, "info");
    });
  }
  if (customInput) {
    customInput.addEventListener("change", async () => {
      const tb = await activeTab();
      const url = tb && tb.url ? tb.url : activeUrl;
      let domain = "";
      try { domain = new URL(url).hostname.toLowerCase().replace(/^www\./, ""); } catch {}
      if (!domain) return;
      const st = await browser.storage.local.get(["qualityPrefSites"]);
      const siteMap = { ...(st.qualityPrefSites || {}) };
      siteMap[domain] = customInput.value.trim();
      await browser.storage.local.set({ qualityPrefSites: siteMap });
      cachedPrefOrder = await getEffectiveQualityPreferences(url);
      qSyncTrig("quality");
      qSyncTrig("castQuality");
      updateSourceStatus();
      notify(`Custom quality priority saved for ${domain}`, "info");
    });
  }
}

async function loadTuningOptions() {
  await updateTuneSiteQualDisplay();
  const statusEl = $("tuneStatus");
  if (statusEl) {
    statusEl.textContent = "Loading options...";
    statusEl.hidden = false;
  }
  try {
    const res = tuneMode === "picker" ? await pickerOptions() : await call("/options");
    if (!res || !res.ok) {
      if (statusEl) statusEl.textContent = (res && res.error) || "Failed to load tuning options.";
      return;
    }
    currentTuningSchema = res;
    // before a cast, the list starts on what the cast would use: the saved preset, else Auto
    const savedStrat = res.saved && res.saved.combo && res.saved.combo.strategy;
    populateTuningStrategies(res.strategies || [],
      tuneMode === "picker" ? (savedStrat || "auto") : (res.current ? res.current.strategy : "auto"));
    if (tuneMode === "picker") showPickerPresetWarning(res);
    populateTuningSources(res.sources || []);
    const clearBtn = $("clearComboBtn");
    if (clearBtn) clearBtn.hidden = !(res.saved && res.saved.combo);
    if (statusEl) statusEl.hidden = true;
    const curr = res.current || {};
    loadAttempts(curr.url, curr.device);
  } catch (err) {
    if (statusEl) {
      statusEl.textContent = "Error: " + (err.message || err);
      statusEl.hidden = false;
    }
  }
}

function populateTuningSources(sources) {
  const row = $("tuneSourceRow");
  const sel = $("tuneSource");
  if (!row || !sel) return;
  if (!sources || sources.length <= 1) {
    row.hidden = true;
    return;
  }
  sel.replaceChildren();
  sources.forEach(s => {
    const opt = document.createElement("option");
    opt.value = String(s.index);
    opt.textContent = s.label || `${s.resolver || s.protocol}`;
    sel.appendChild(opt);
  });
  row.hidden = false;
}

async function loadAttempts(url, device) {
  const section = $("tuneAttemptsSection");
  const list = $("tuneAttemptsList");
  if (!section || !list) return;

  try {
    const res = await call("/attempts?url=" + encodeURIComponent(url || "") + "&device=" + encodeURIComponent(device || ""));
    if (!res || !res.ok || !res.attempts || res.attempts.length === 0) {
      section.hidden = true;
      return;
    }
    list.replaceChildren();
    res.attempts.slice(0, 10).forEach(att => {
      const row = document.createElement("div");
      row.style.display = "flex";
      row.style.alignItems = "flex-start";
      row.style.gap = "6px";
      row.style.fontSize = "11px";
      row.style.lineHeight = "1.3";
      row.style.padding = "2px 0";

      const icon = document.createElement("span");
      icon.style.fontWeight = "bold";
      icon.style.fontSize = "12px";
      icon.style.flex = "0 0 14px";
      icon.style.textAlign = "center";

      if (att.result === "playing") {
        icon.textContent = "✓";
        icon.style.color = "var(--ok, #22c55e)";
      } else if (att.result === "failed") {
        icon.textContent = "✗";
        icon.style.color = "var(--danger, #ef4444)";
      } else if (att.result === "stalled") {
        icon.textContent = "⚠";
        icon.style.color = "var(--warning, #f59e0b)";
      } else if (att.result === "stopped") {
        icon.textContent = "⏹";
        icon.style.color = "var(--muted, #94a3b8)";
      } else {
        icon.textContent = "…";
        icon.style.color = "var(--accent, #3b82f6)";
      }
      row.appendChild(icon);

      const body = document.createElement("div");
      body.style.flex = "1";
      body.style.minWidth = "0";

      const title = document.createElement("div");
      title.style.fontWeight = "500";
      title.style.overflow = "hidden";
      title.style.textOverflow = "ellipsis";
      title.style.whiteSpace = "nowrap";

      const paramStr = Object.entries(att.params || {})
        .map(([k, v]) => `${k}=${v}`)
        .join(" ");
      title.textContent = (att.strategy || "auto") + (paramStr ? ` · ${paramStr}` : "") + (att.forced ? " (forced)" : "");
      body.appendChild(title);

      const ev = document.createElement("div");
      ev.style.color = "var(--muted, #94a3b8)";
      ev.style.fontSize = "10px";
      ev.textContent = (att.result ? `${att.result}: ` : "") + (att.evidence || "");
      body.appendChild(ev);

      row.appendChild(body);
      list.appendChild(row);
    });
    section.hidden = false;
  } catch (err) {
    section.hidden = true;
  }
}

function populateTuningStrategies(strategies, currentStrat) {
  const sel = $("tuneStrategy");
  if (!sel) return;
  sel.replaceChildren();

  strategies.forEach(s => {
    const opt = document.createElement("option");
    opt.value = s.id;
    opt.textContent = s.applies ? s.name : `${s.name} (not applicable)`;
    if (!s.applies) {
      opt.dataset.why = s.why || "";
      opt.dataset.forceable = s.forceable ? "1" : "0";
      // not forceable: the cast would ignore the choice, so it can't be picked at all
      if (!s.forceable) opt.disabled = true;
    }
    sel.appendChild(opt);
  });

  if (currentStrat) {
    sel.value = currentStrat;
  }
  if (!sel.value && sel.options.length > 0) {
    sel.selectedIndex = 0;
  }
  onStrategySelected(sel.value);
}

function onStrategySelected(stratId) {
  const sel = $("tuneStrategy");
  const reasonEl = $("tuneStrategyReason");
  const paramsContainer = $("tuneParams");
  if (!sel || !currentTuningSchema) return;

  const strat = (currentTuningSchema.strategies || []).find(s => s.id === stratId);
  if (!strat) return;

  if (!strat.applies && strat.why) {
    if (reasonEl) {
      reasonEl.textContent = `⚠ ${strat.why}` + (strat.forceable ? " [Force enabled]" : "");
      reasonEl.hidden = false;
    }
  } else {
    if (reasonEl) reasonEl.hidden = true;
  }

  // Render parameters for this strategy
  if (paramsContainer) {
    paramsContainer.replaceChildren();
    const params = strat.params || [];
    params.forEach(p => {
      const row = document.createElement("div");
      row.className = "qrow";
      row.style.marginTop = "4px";

      const lbl = document.createElement("span");
      lbl.className = "muted";
      lbl.style.flex = "0 0 62px";
      lbl.textContent = p.label || p.id;
      row.appendChild(lbl);

      if (p.type === "enum") {
        const pSel = document.createElement("select");
        pSel.id = `tuneParam_${p.id}`;
        pSel.style.flex = "1";
        (p.values || []).forEach(val => {
          const opt = document.createElement("option");
          opt.value = val;
          opt.textContent = String(val);
          if (val === p.default) opt.selected = true;
          pSel.appendChild(opt);
        });
        row.appendChild(pSel);
      } else if (p.type === "bool") {
        const chk = document.createElement("input");
        chk.type = "checkbox";
        chk.id = `tuneParam_${p.id}`;
        chk.checked = !!p.default;
        chk.style.flex = "none";
        row.appendChild(chk);
      }
      paramsContainer.appendChild(row);
    });
  }
}

async function performRecast() {
  const sel = $("tuneStrategy");
  const resumeSel = $("tuneResume");
  const statusEl = $("tuneStatus");
  if (!sel) return;

  const stratId = sel.value;
  const resume = resumeSel ? resumeSel.value : "position";

  // Collect params
  const params = {};
  const strat = (currentTuningSchema && currentTuningSchema.strategies)
    ? currentTuningSchema.strategies.find(s => s.id === stratId)
    : null;
  if (strat && strat.params) {
    strat.params.forEach(p => {
      const el = $(`tuneParam_${p.id}`);
      if (el) {
        if (p.type === "bool") {
          params[p.id] = el.checked;
        } else if (p.type === "enum") {
          const v = el.value;
          params[p.id] = isNaN(Number(v)) ? v : Number(v);
        }
      }
    });
  }

  const srcSel = $("tuneSource");
  const srcIdx = (srcSel && $("tuneSourceRow") && !$("tuneSourceRow").hidden) ? Number(srcSel.value) : undefined;

  if (statusEl) {
    statusEl.textContent = t("recasting") || "Re-casting...";
    statusEl.hidden = false;
  }

  try {
    const payload = {
      strategy: stratId,
      resume: resume,
      params: params,
      force: strat && !strat.applies ? [stratId] : [],
    };
    if (srcIdx !== undefined && !isNaN(srcIdx)) {
      payload.source = srcIdx;
    }
    const res = await call("/tune", { method: "POST", json: payload });
    if (res && res.ok) {
      if (statusEl) {
        if (res.start_at && res.start_at > 0) {
          statusEl.textContent = t("recastingAt", [formatTime(res.start_at)]) || `Re-casting at ${formatTime(res.start_at)}...`;
        } else {
          statusEl.textContent = t("recastSuccess") || "Re-cast sent successfully!";
        }
        statusEl.hidden = false;
      }
      updateStrategyDisplay(res.strategy || stratId);
      const curr = (currentTuningSchema && currentTuningSchema.current) || {};
      setTimeout(() => {
        loadAttempts(curr.url, curr.device);
        if (statusEl) statusEl.hidden = true;
      }, 3500);
    } else {
      if (statusEl) {
        statusEl.textContent = "Failed: " + ((res && res.error) || "unknown error");
      }
    }
  } catch (err) {
    if (statusEl) {
      statusEl.textContent = "Error: " + (err.message || err);
    }
  }
}

async function saveCurrentPreset() {
  const sel = $("tuneStrategy");
  const statusEl = $("tuneStatus");
  if (!sel || !currentTuningSchema) return;
  const stratId = sel.value;
  const curr = currentTuningSchema.current || {};

  // Collect params
  const params = {};
  const strat = (currentTuningSchema && currentTuningSchema.strategies)
    ? currentTuningSchema.strategies.find(s => s.id === stratId)
    : null;
  if (strat && strat.params) {
    strat.params.forEach(p => {
      const el = $(`tuneParam_${p.id}`);
      if (el) {
        if (p.type === "bool") {
          params[p.id] = el.checked;
        } else if (p.type === "enum") {
          const v = el.value;
          params[p.id] = isNaN(Number(v)) ? v : Number(v);
        }
      }
    });
  }

  try {
    const res = await call("/saved", {
      method: "POST",
      json: {
        site: curr.url || "",
        device: curr.device || "",
        combo: { strategy: stratId, params: params },
      },
    });
    if (res && res.ok) {
      if (statusEl) {
        statusEl.textContent = t("presetSaved") || "Preset saved for this site and device";
        statusEl.hidden = false;
      }
      const clearBtn = $("clearComboBtn");
      if (clearBtn) clearBtn.hidden = false;
      if (tuneMode === "picker") refreshPickerPreset();
      setTimeout(() => { if (statusEl) statusEl.hidden = true; }, 3500);
    }
  } catch (err) {
    if (statusEl) {
      statusEl.textContent = "Error saving preset: " + (err.message || err);
      statusEl.hidden = false;
    }
  }
}

async function clearCurrentPreset() {
  const statusEl = $("tuneStatus");
  if (!currentTuningSchema) return;
  const curr = currentTuningSchema.current || {};

  try {
    const res = await call("/saved/delete", {
      method: "POST",
      json: {
        site: curr.url || "",
        device: curr.device || "",
      },
    });
    if (res && res.ok) {
      if (statusEl) {
        statusEl.textContent = t("presetCleared") || "Preset cleared";
        statusEl.hidden = false;
      }
      const clearBtn = $("clearComboBtn");
      if (clearBtn) clearBtn.hidden = true;
      if (tuneMode === "picker") { refreshPickerPreset(); const b = $("savedFailureBanner"); if (b) b.hidden = true; }
      setTimeout(() => { if (statusEl) statusEl.hidden = true; }, 3500);
    }
  } catch (err) {
    if (statusEl) {
      statusEl.textContent = "Error clearing preset: " + (err.message || err);
      statusEl.hidden = false;
    }
  }
}

// --- Tune on the picker: choose how to cast before casting ----------------------------------------
// One Tune block serves both screens; view() moves it. On the picker it reads this tab on the chosen
// device, shows the saved preset (a stale one was invisible until a cast ran with it), and casts with
// the choice. Resume and the attempts' live state only mean something once a cast exists.
let tuneMode = "casting";

function placeTuning(mode) {
  const sec = $("tuningSection");
  if (!sec) return;
  if (mode === "picker") {
    const anchor = $("castRow");
    if (anchor && sec.nextElementSibling !== anchor) anchor.parentNode.insertBefore(sec, anchor);
  } else {
    const view = $("castingView");
    if (view && sec.parentNode !== view) view.appendChild(sec);
  }
  if (tuneMode === mode) return;
  tuneMode = mode;
  const drawer = $("tuningDrawer");
  if (drawer) drawer.hidden = true;                 // options are per screen: reload on open
  const chev = $("tuningChev"); if (chev) chev.textContent = "▾";
  const resume = $("tuneResumeRow"); if (resume) resume.hidden = mode === "picker";
  const btn = $("recastBtn");
  if (btn) btn.textContent = mode === "picker" ? tOr("castWithChoice", "Cast with this")
                                               : tOr("recastButton", "Re-cast");
  const banner = $("savedFailureBanner"); if (banner) banner.hidden = true;
  const line = $("tunePresetLine"); if (line) line.hidden = true;
  currentTuningSchema = null;
}

function pickerDevice() {
  const rec = selectedId && deviceMap.get(selectedId);
  return rec ? rec.device : null;
}

// What the cast would send as its source, without the side effects of a cast: an unsupported site's
// captured streams and their headers; a supported site resolves from its page url alone.
async function capturedForOptions(tb) {
  const url = tb.url || "";
  const supplied = manualMedia();
  if (!supplied && !url) {
    castEnabled();
    if (isAppend && $("appendCurrentBtn")) $("appendCurrentBtn").disabled = false;
    const hasPerm = await hasDetectPermission();
    notify(!hasPerm
      ? tOr("enableDetectHint", "Enable source detection (or click the extension toolbar icon on this tab) to read its video.")
      : (t("noSourceFound") || "No castable video found on this tab"), "err");
    return;
  }
  const det = (supplied || !isSupported(url))
    ? await browser.runtime.sendMessage({ cmd: "getDetected", tabId: tb.id }).catch(() => null) : null;
  const srcs = (det && det.sources) || [];
  if (supplied) {
    const seen = srcs.find(s => s.headers && Object.keys(s.headers).length);
    return { media: supplied, medias: isHlsPlaylist(supplied) ? [supplied] : [], headers: (seen && seen.headers) || {} };
  }
  if (isSupported(url)) return { media: "", medias: [], headers: {} };
  const hls = srcs.filter(s => s.type === "hls");
  const src = hls[0] || srcs[0] || null;
  if (!src) return { media: "", medias: [], headers: {} };
  return { media: src.url, medias: hls.map(s => s.url), headers: src.headers || {} };
}

async function pickerOptions() {
  const dev = pickerDevice();
  if (!dev) return { ok: false, error: tOr("pickDeviceFirst", "Choose a device first") };
  const tb = await activeTab();
  const cap = await capturedForOptions(tb);
  // POST: captured headers (incl. Cookie) go in the body, never the URL
  const body = `url=${encodeURIComponent(tb.url || "")}&device=${encodeURIComponent(dev.host)}` +
    (cap.media ? `&media=${encodeURIComponent(cap.media)}` : ``) +
    (cap.medias.length ? `&medias=${encodeURIComponent(JSON.stringify(cap.medias))}` : ``) +
    (cap.media || cap.medias.length ? `&headers=${encodeURIComponent(JSON.stringify(cap.headers))}` : ``);
  const res = await call("/options", { method: "POST", body });
  // save/clear act on this tab and device, even if the daemon still remembers an older cast
  if (res && res.ok) res.current = Object.assign({}, res.current, { url: tb.url || "", device: dev.host, strategy: "auto" });
  return res;
}

// The saved preset for this tab on the chosen device, shown on the collapsed drawer.
async function refreshPickerPreset() {
  const line = $("tunePresetLine");
  if (!line || tuneMode !== "picker") return;
  const dev = pickerDevice();
  const tb = await activeTab();
  if (!dev || !tb.url) { line.hidden = true; return; }
  let res = null;
  try { res = await call("/saved?site=" + encodeURIComponent(tb.url) + "&device=" + encodeURIComponent(dev.host)); } catch {}
  const combo = res && res.ok && res.combo;
  if (!combo || !combo.strategy || combo.strategy === "auto") { line.hidden = true; return; }
  line.textContent = tOr("savedPresetLine", "Saved for this site: ") + combo.strategy;
  line.hidden = false;
}

// A preset that doesn't apply to what this tab plays is forced anyway by a cast: say so up front.
function showPickerPresetWarning(res) {
  const banner = $("savedFailureBanner"), text = $("savedFailureText");
  if (!banner || !text) return;
  const sid = res.saved && res.saved.combo && res.saved.combo.strategy;
  const st = sid && (res.strategies || []).find(s => s.id === sid);
  if (st && !st.applies && res.source && res.source !== "unknown") {
    text.textContent = tOr("savedPresetStale", "Saved preset ") + sid + ": " + (st.why || "doesn't apply") +
      " (" + res.source + ")";
    banner.hidden = false;
  } else {
    banner.hidden = true;
  }
}

function onPickerDeviceChanged() {
  if (tuneMode !== "picker") return;
  refreshPickerPreset();
  const drawer = $("tuningDrawer");
  if (drawer && !drawer.hidden) loadTuningOptions();
}

function tuneParamsFor(stratId) {
  const params = {};
  const strat = (currentTuningSchema && currentTuningSchema.strategies || []).find(s => s.id === stratId);
  (strat && strat.params || []).forEach(p => {
    const el = $(`tuneParam_${p.id}`);
    if (!el) return;
    if (p.type === "bool") params[p.id] = el.checked;
    else if (p.type === "enum") { const v = el.value; params[p.id] = isNaN(Number(v)) ? v : Number(v); }
  });
  return params;
}

async function castWithTuneChoice() {
  const sel = $("tuneStrategy");
  if (!sel) return;
  if (!pickerDevice()) { notify(tOr("pickDeviceFirst", "Choose a device first"), "err"); return; }
  await castCurrentTab({ tune: true, strategy: sel.value || "auto", params: tuneParamsFor(sel.value) });
}

// ---- the tab in view vs. the tab casting ----
// A docked panel stays open while tabs change. When the tab in view isn't the one casting and has a
// video, offer to cast it instead: the helper replaces the running cast, so there's no stop first.
function pageKey(u) {
  if (!u) return "";
  if (isYouTubeUrl(u)) {
    const ck = canonicalPageKey(u);
    if (ck) return ck;
  }
  return (u || "").split("#")[0];
}
async function refreshSwitchBanner(s) {
  const bar = $("switchBanner");
  if (!bar) return;
  const tb = await activeTab();
  const here = pageKey(tb.url), playing = pageKey(s && s.url);
  const ct = await castTab(s);
  // by tab id when this panel started the cast (works without access to tab URLs), else by URL
  const elsewhere = ct ? tb.id !== ct.id : !!(here && playing && here !== playing);
  if (!(s && s.casting) || !elsewhere || (here && !/^https?:/i.test(here))) { bar.hidden = true; return; }
  let has = here ? isSupported(here) : false;
  if (!has) {
    const det = await browser.runtime.sendMessage({ cmd: "getDetected", tabId: tb.id }).catch(() => null);
    has = !!(det && det.sources && det.sources.length);
  }
  $("switchText").textContent = has ? tOr("switchHasMedia", "This tab has a video.")
                                    : tOr("switchElsewhere", "Casting from another tab.");
  $("switchCast").hidden = !has;
  bar.hidden = false;
}
async function switchCastToThisTab() {
  const host = lastStatus && lastStatus.device;
  switchUntil = Date.now() + 30000;
  try {
    await showPicker({ nudge: false });     // cast what the page itself loaded, never a nudged trailer
    const ids = [...deviceMap.entries()].filter(([, r]) => r.device && r.device.host === host).map(([id]) => id);
    if (!ids.length) {
      notify(tOr("switchNoDevice", "The casting device isn't listed yet. Choose it and press Cast."), "err");
      return;
    }
    selectDevice(ids.includes(selectedId) ? selectedId : ids[0]);
    await castCurrentTab();
  } finally {
    switchUntil = 0;
  }
}
async function castTab(s) {
  try {
    const ct = (await browser.storage.session.get("castTab")).castTab;
    if (ct && ct.id != null && pageKey(ct.url) === pageKey(s && s.url)) {
      await browser.tabs.get(ct.id);          // throws when the tab is gone
      return ct;
    }
  } catch {}
  return null;
}
async function goToPlayingTab() {
  const playing = pageKey(lastStatus && lastStatus.url);
  const ct = await castTab(lastStatus);
  let t = null;
  if (ct) t = await browser.tabs.get(ct.id).catch(() => null);
  if (!t) t = (await browser.tabs.query({}).catch(() => [])).find(x => pageKey(x.url) === playing);
  if (!t) { notify(tOr("switchTabGone", "The playing tab is closed."), "err"); return; }
  await browser.tabs.update(t.id, { active: true });
  if (browser.windows && t.windowId != null) browser.windows.update(t.windowId, { focused: true }).catch(() => {});
}
$("switchCast")?.addEventListener("click", switchCastToThisTab);
$("switchBack")?.addEventListener("click", goToPlayingTab);

// Docked: follow the tab in view. The casting view re-checks the banner; the picker re-reads the page.
let tabChangeTimer = 0;
function onTabChanged() {
  clearTimeout(tabChangeTimer);
  tabChangeTimer = setTimeout(async () => {
    if (!$("castingView").hidden) return refreshSwitchBanner(lastStatus);
    if (!$("pickerView").hidden && Date.now() >= switchUntil) await showPicker({ nudge: false });
  }, 300);
}
if (IN_PANEL) {
  document.body.classList.add("panel");
  browser.tabs.onActivated.addListener(onTabChanged);
  browser.tabs.onUpdated.addListener((tabId, info, tab) => {
    if (tab && tab.active && (info.url || info.status === "complete")) onTabChanged();
  });
  if (browser.windows && browser.windows.onFocusChanged) browser.windows.onFocusChanged.addListener(onTabChanged);
}

// ---- detected videos, kept past their tabs ----
function formatBytes(bytes) {
  const b = Number(bytes);
  if (!b || b <= 0) return "";
  if (b >= 1073741824) return `${(b / 1073741824).toFixed(1)} GB`;
  if (b >= 1048576) return `${(b / 1048576).toFixed(0)} MB`;
  if (b >= 1024) return `${(b / 1024).toFixed(0)} KB`;
  return `${b} B`;
}
function ago(ms) {
  const m = Math.floor((Date.now() - ms) / 60000);
  return m < 1 ? tOr("libNow", "just now") : m < 60 ? m + " min" : Math.floor(m / 60) + " h " + (m % 60) + " min";
}
function siteOf(u) { try { return new URL(u).hostname.replace(/^www\./, ""); } catch { return ""; } }
async function renderLibrary() {
  const sec = $("libSection"), list = $("libList");
  if (!sec || !list) return;
  const inViews = !$("pickerView").hidden || !$("castingView").hidden;
  const lib = inViews ? await browser.runtime.sendMessage({ cmd: "getLibrary" }).catch(() => []) : [];
  const casting = !$("castingView").hidden;
  const playing = pageKey(lastStatus && lastStatus.url);

  // Read duration filter threshold
  let filterDur = 0;
  try {
    const saved = await browser.storage.local.get("libFilterDur");
    if (saved && saved.libFilterDur !== undefined) filterDur = parseInt(saved.libFilterDur, 10) || 0;
  } catch {}
  if ($("libFilterDur") && $("libFilterDur").value !== String(filterDur)) {
    $("libFilterDur").value = String(filterDur);
  }

  function normPUrl(u) {
    if (!u) return "";
    const ck = canonicalPageKey(u);
    if (ck) return ck;
    return String(u).split("?")[0].split("#")[0].replace(/\/+$/, "");
  }

  // Deduplicate entries by normalized URL or matching title on the same site,
  // and exclude the currently active tab (unless currently casting it) so the Current Tab card isn't duplicated.
  const activeNorm = normPUrl(activeUrl);
  const seenUrls = new Set();
  const seenTitles = new Set();
  const deduped = [];
  for (const e of (lib || [])) {
    const np = normPUrl(e.page);
    if (activeNorm && np === activeNorm && !(casting && pageKey(e.page) === playing)) continue;
    const site = siteOf(e.page);
    const ytId = extractYouTubeId(e.page);
    const tKey = (e.title && site && !ytId) ? `${site}||${e.title}` : "";
    if (seenUrls.has(np)) continue;
    if (tKey && seenTitles.has(tKey)) continue;
    seenUrls.add(np);
    if (tKey) seenTitles.add(tKey);
    deduped.push(e);
  }

  list.replaceChildren();

  let renderedCount = 0;
  for (const e of deduped) {
    const durVal = e.dur > 0 ? e.dur : (lastDetectedDur && e.page === activeUrl ? lastDetectedDur : 0);

    // Apply duration and size threshold filtering (e.g. skip trailers)
    if (filterDur > 0 && e.kind !== "live") {
      if (durVal > 0 && durVal < filterDur) continue;
      if (filterDur >= 180 && e.size > 0 && e.size < 50 * 1024 * 1024 && (!durVal || durVal < 300)) continue;
    }

    renderedCount++;
    const row = qmk("div", "libitem" + (casting && e.page === playing ? " playing" : ""));
    const txt = qmk("div", "lt");

    // Discover highest resolution among entry's ladder, sources, and metadata
    const quals = [];
    if (e.res) quals.push(e.res);
    for (const h of Object.keys(e.ladder || {})) {
      const n = Number(h);
      if (n >= 240) quals.push(`${n}p`);
    }
    for (const s of (e.sources || [])) {
      if (!s || !s.url) continue;
      const u = String(s.url);
      const mm = u.match(/\/multi=([^/]+)\//);
      if (mm) {
        for (const tok of mm[1].split(",")) {
          const mh = tok.match(/:(\d{3,4})$/) || tok.match(/x(\d{3,4})/) || tok.match(/(\d{3,4})/);
          if (mh) quals.push(`${mh[1]}p`);
        }
      }
      const b = inferResBadge(0, 0, u);
      if (b) quals.push(b);
    }
    quals.sort((a, b) => qualityScore(b, cachedPrefOrder) - qualityScore(a, cachedPrefOrder));
    const bestRes = quals[0] || (e.quality ? formatQualityTag(e.quality) : "");

    const short = e.trailerOnly || (e.kind !== "live" && durVal > 0 && durVal < 180);
    const titleRow = qmk("div", "ln");
    const titleText = qmk("span", "ln-title", e.title || e.page);
    titleRow.append(titleText);
    if (short) {
      const tb = qmk("span", "badge-trailer", tOr("libTrailer", "TRAILER"));
      titleRow.append(tb);
    }
    if (bestRes) {
      const qb = qmk("span", "badge-res", bestRes);
      titleRow.append(qb);
    }
    txt.append(titleRow);

    const kinds = [...new Set((e.sources || []).map(x => x.type))].join(", ");
    const len = e.kind === "live" ? tOr("libLive", "live") : (durVal > 0 ? clock(durVal) : "");
    const sizeStr = e.size > 0 ? formatBytes(e.size) : "";
    const metaParts = [
      siteOf(e.page),
      bestRes,
      len,
      sizeStr,
      kinds,
      ago(e.ts),
    ].filter(Boolean);
    txt.append(qmk("div", "lm muted", metaParts.join(" · ")));
    txt.title = e.page;
    row.append(txt);
    if (!(casting && pageKey(e.page) === playing)) {
      if (activeUrl && e.page && normPUrl(e.page) === normPUrl(activeUrl)) {
        const ab = qmk("span", "lib-active-badge", "Active");
        row.append(ab);
      }
      const lad = e.ladder || {};
      const ladHeights = Object.keys(lad).map(Number).sort((a, b) => b - a);
      let qSel = null;
      if (ladHeights.length > 1) {
        qSel = qmk("select", "lib-qsel");
        qSel.style.cssText = "padding:2px 4px; font-size:10px; border-radius:4px; background:var(--card); color:var(--fg); border:1px solid var(--border);";
        const autoOpt = document.createElement("option");
        autoOpt.value = "best";
        const bestH = [...ladHeights].sort((a, b) => qualityScore(b, cachedPrefOrder) - qualityScore(a, cachedPrefOrder))[0];
        autoOpt.textContent = `Auto (${bestH >= 3840 ? "8K" : bestH >= 3000 ? "6K" : bestH >= 2500 ? "5K" : bestH >= 2000 ? "4K" : bestH >= 1400 ? "2K" : bestH + "p"})`;
        qSel.append(autoOpt);
        for (const h of ladHeights) {
          const opt = document.createElement("option");
          const lbl = h >= 3840 ? "8K" : h >= 3000 ? "6K" : h >= 2500 ? "5K" : h >= 2000 ? "4K" : h >= 1400 ? "2K" : h + "p";
          opt.value = lbl;
          opt.textContent = lbl;
          qSel.append(opt);
        }
        row.append(qSel);
      }
      const b = qmk("button", "", casting ? tOr("libCastInstead", "Cast instead") : tOr("libCast", "Cast"));
      b.addEventListener("click", () => castLibraryEntry(e, b, qSel ? qSel.value : "best"));
      row.append(b);
      const pb = qmk("button", "lib-play-btn", "▶");
      pb.title = tOr("playInExt", "Play in Extension (Preview)");
      pb.style.cssText = "padding:4px 7px; font-size:11px; cursor:pointer;";
      pb.addEventListener("click", () => {
        const qVal = qSel ? qSel.value : "best";
        const pickedH = qVal && qVal !== "best" && qVal !== "auto" ? qualityRank(qVal) : 0;
        const ladOrdered = ladHeights.length ? [...ladHeights].sort((a, b) => qualityScore(b, cachedPrefOrder) - qualityScore(a, cachedPrefOrder)) : [];
        const chosenLadUrl = (pickedH && lad[pickedH]) ? lad[pickedH] : (ladOrdered.length ? lad[ladOrdered[0]] : "");
        const candList = ladOrdered.length ? ladOrdered.map(h => lad[h]) : e.sources;
        const pick = entryPick(e, qVal);
        const rawTarget = chosenLadUrl || pick.url || e.page;
        const targetUrl = pickPlayableExtensionUrl(rawTarget, candList);
        if (targetUrl) {
          const hdrs = pick.headers || null;
          const badge = (qVal && qVal !== "best") ? formatQualityTag(qVal) : bestRes;
          playInExtension(targetUrl, e.title || e.page, badge, hdrs, candList, e.page, e.dur || 0, {
            quality: qVal || "best",
            isLive: e.kind === "live",
          });
        } else {
          notify(t("noSourceFound") || "No playable source found", "err");
        }
      });
      row.append(pb);
      const db = qmk("button", "lib-dl-btn", "⬇");
      db.title = "Download";
      db.style.cssText = "padding:4px 7px; font-size:11px; cursor:pointer;";
      db.addEventListener("click", () => {
        const qVal = qSel ? qSel.value : "best";
        const pick = entryPick(e, qVal);
        const targetUrl = pick.url || e.page;
        if (!targetUrl) { notify(t("noSourceFound") || "No downloadable source found", "err"); return; }
        downloadMediaUrl({
          url: normalizeMediaUrl(targetUrl),
          pageUrl: e.page,
          title: e.title || "video",
          quality: qVal || "best",
          headers: pick.headers || null,
        });
      });
      row.append(db);
      const qb = qmk("button", "lib-plus-btn", "+");
      qb.title = tOr("addToQueue", "Add to Playlist / Queue");
      qb.addEventListener("click", () => addLibraryEntryToQueue(e, qb, qSel ? qSel.value : "best"));
      row.append(qb);
    }
    const x = qmk("button", "lx", "×");
    x.title = tOr("libForget", "Forget");
    x.addEventListener("click", async () => { await browser.runtime.sendMessage({ cmd: "forgetLibrary", page: e.page }).catch(() => {}); renderLibrary(); });
    row.append(x);
    list.append(row);
  }

  if (renderedCount === 0 && deduped.length > 0) {
    const emptyMsg = qmk("div", "muted", tOr("libAllTrailersHidden", "All detected clips hidden by duration filter"));
    emptyMsg.style.cssText = "padding:8px 0; font-size:11px; text-align:center;";
    list.append(emptyMsg);
    sec.hidden = false;
  } else {
    sec.hidden = renderedCount === 0;
  }
}
$("libClear")?.addEventListener("click", async () => { await browser.runtime.sendMessage({ cmd: "forgetLibrary" }).catch(() => {}); renderLibrary(); });
$("libFilterDur")?.addEventListener("change", async (ev) => {
  const val = parseInt(ev.target.value, 10) || 0;
  try { await browser.storage.local.set({ libFilterDur: val }); } catch {}
  renderLibrary();
});
browser.storage.onChanged.addListener((ch, area) => { if (area === "session" && ch.library) renderLibrary(); });

// The device a list entry casts to: the one casting now (cast instead), else the picker's choice.
async function libraryDevice() {
  if (lockInfo && $("castingView").hidden) {
    const hit = [...deviceMap.values()].find(r => r.device && r.device.host === lockInfo.host);
    return (hit && hit.device) || { host: lockInfo.host, name: lockInfo.name, kind: "dlna" };
  }
  if (!$("castingView").hidden && lastStatus && lastStatus.device) {
    let found = [];
    try { found = (await call("/devices")).devices || []; } catch {}
    const same = found.filter(d => d.host === lastStatus.device);
    const prev = selectedId && same.find(d => d.id === selectedId);
    return prev || same[0] || { host: lastStatus.device, name: lastStatus.name || lastStatus.device, kind: "dlna" };
  }
  return selectedId && deviceMap.get(selectedId) && deviceMap.get(selectedId).device;
}
async function castLibraryEntry(e, btn, quality = "best") {
  const dev = await libraryDevice();
  if (!dev) { notify(tOr("pickDeviceFirst", "Choose a device first"), "err"); return; }
  const pick = entryPick(e, quality);
  const lad = e.ladder || {};
  const ladKeys = Object.keys(lad).map(Number).sort((a, b) => qualityScore(b, cachedPrefOrder) - qualityScore(a, cachedPrefOrder));
  const pickedH = quality && quality !== "best" && quality !== "auto" ? qualityRank(quality) : 0;
  const chosenUrl = (pickedH && lad[pickedH]) ? lad[pickedH] : (ladKeys.length ? lad[ladKeys[0]] : pick.url);
  if (!chosenUrl) { notify(t("noSourceFound"), "err"); return; }
  let castOpts = {};
  try { castOpts = await browser.storage.local.get(["castMeta", "castOthers", "castAwake", "deviceProfile", "forceHls", "deliveryStrategy"]); } catch {}
  if (btn) btn.disabled = true;
  const what = (e.title || "").trim() || e.page;
  const hls = pick.sources.filter(x => x.type === "hls");
  // POST: the captured request headers (incl. Cookie) go in the body, never the URL/query.
  const body =
    `url=${encodeURIComponent(e.page)}&device=${encodeURIComponent(dev.host)}` +
    `&name=${encodeURIComponent(dev.name || dev.host)}&title=${encodeURIComponent(what)}` +
    `&quality=${encodeURIComponent(quality || "best")}&kind=${encodeURIComponent(dev.kind || "dlna")}` +
    `&media=${encodeURIComponent(chosenUrl)}&headers=${encodeURIComponent(JSON.stringify(pick.headers))}` +
    (Object.keys(lad).length ? `&ladder=${encodeURIComponent(JSON.stringify(lad))}` : ``) +
    (hls.length ? `&medias=${encodeURIComponent(JSON.stringify(hls.map(x => x.url)))}` : ``) +
    (castOpts.castMeta ? `&meta=1` : ``) +
    (castOpts.castOthers ? `&others=1` : ``) +
    (castOpts.castAwake === false ? `&awake=0` : ``) +
    (castOpts.deviceProfile && castOpts.deviceProfile !== "auto" ? `&profile=${encodeURIComponent(castOpts.deviceProfile)}` : ``) +
    (castOpts.forceHls ? `&force_hls=1` : ``) +
    (castOpts.deliveryStrategy && castOpts.deliveryStrategy !== "auto" ? `&strategy=${encodeURIComponent(castOpts.deliveryStrategy)}` : ``);
  try {
    suppressUntil = Date.now() + RECAST_SUPPRESS_MS;   // the old cast ends before the new one reports
    const r = await call("/cast", { method: "POST", body });
    if (r.ok) {
      browser.storage.session.set({ castTab: { id: e.tabId, url: r.url || e.page } }).catch(() => {});
      const entryQuals = [];
      if (e.res) entryQuals.push(e.res);
      for (const s of (e.sources || [])) {
        const b = s.res || inferResBadge(0, 0, s.url);
        if (b) entryQuals.push(b);
      }
      entryQuals.sort((a, b) => qualityRank(b) - qualityRank(a));
      try {
        await browser.storage.session.set({
          castQuals: {
            url: r.url || e.page,
            page: e.page,
            manual: false,
            qualities: [...new Set(entryQuals)]
          }
        });
      } catch {}
      showCasting(r.name || dev.name || dev.host, whatOf(r) || what, r.url || e.page, r.quality || "best", r.strategy || "");
    } else {
      notify(castFailMsg(r) + " " + tOr("libExpired", "(an older entry's address may have expired: open its page again)"), "err");
    }
  } catch (err) {
    notify(err && err.unauthorized ? t("needTokenHint") : t("errNoHelper"), "err");
  } finally {
    if (btn) btn.disabled = false;
  }
}

const scState = {
  tabId: null,
  pageUrl: "",
  title: "",
  dev: null,
  probe: { found: false, frameId: 0, vw: 0, vh: 0, rw: 0, rh: 0, drm: false, hasAudio: true, permitted: true },
  activeSid: "",
  activePullUrl: "",
  activeMode: "",
  capW: 0,
  capH: 0,
  boxW: 0,
  boxH: 0,
  surgical: false,
  wantExt: true,
  stream: null,
  recorder: null,
  uploadChain: Promise.resolve(),
  uploadedBytes: 0,
  uploadedChunks: 0,
  castFired: false,
  castAt: 0,
  stopping: false,
  savedSec: 0,
  savedSids: [],
  baseSec: 0,
  activeSec: 0,
  lastTickMs: 0,
  lastDriftAt: 0,
  pollTimer: null,
  vidTimer: null,
};

function scFmt(sec) {
  const s = Math.max(0, Math.floor(sec || 0));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
  const pad = n => String(n).padStart(2, "0");
  return h > 0 ? `${h}:${pad(m)}:${pad(r)}` : `${m}:${pad(r)}`;
}

function scSiteKey() {
  if (!scState.pageUrl) return "";
  try { return new URL(scState.pageUrl).origin; } catch { return ""; }
}

async function scSaveSiteConfig() {
  const host = scSiteKey();
  if (!host) return;
  const method = ($("scStratSelect") && $("scStratSelect").value) || "display";
  const surgical = !!($("scSurgicalCheck") && $("scSurgicalCheck").checked);
  const hideCursor = !!($("scHideCursorCheck") && $("scHideCursorCheck").checked);
  try {
    const st = await browser.storage.local.get("captureSiteConfig");
    const map = (st && st.captureSiteConfig) || {};
    map[host] = { method, surgical, hideCursor, updatedAt: Date.now() };
    await browser.storage.local.set({ captureSiteConfig: map });
  } catch {}
}

async function scLoadSiteConfig() {
  const host = scSiteKey();
  if (!host) return null;
  try {
    const st = await browser.storage.local.get("captureSiteConfig");
    return (st && st.captureSiteConfig && st.captureSiteConfig[host]) || null;
  } catch {
    return null;
  }
}

function scKey() {
  if (!scState.pageUrl) return "";
  try { const u = new URL(scState.pageUrl); u.hash = ""; return u.toString(); } catch { return scState.pageUrl.split("#")[0]; }
}

function scRenderProgress(curSec = scState.savedSec, actualSec = null, paused = null) {
  const pEl = $("scProgressVal"), aEl = $("scActualVal"), rBtn = $("scResetBtn");
  const hasSaved = curSec > 2;
  const exp = scState.activeSid ? (scState.baseSec + scState.activeSec) : (hasSaved ? curSec : 0);
  if (pEl) pEl.textContent = scState.activeSid ? scFmt(exp) : (hasSaved ? scFmt(curSec) : "0:00");
  if (aEl) {
    if (actualSec !== null && Number.isFinite(actualSec)) {
      const stateTag = paused === true ? " (paused)" : "";
      aEl.textContent = `${scFmt(actualSec)}${stateTag}`;
    } else {
      aEl.textContent = "—";
    }
  }
  const dlBtn = $("scDownloadBtn");
  if (dlBtn) dlBtn.hidden = !(scState.savedSids.length > 0 || scState.uploadedChunks > 0);
  if (rBtn) rBtn.hidden = !!scState.activeSid || (!hasSaved && !(actualSec !== null && actualSec > 2));
  if (!scState.activeSid && hasSaved && actualSec !== null && Math.abs(actualSec - curSec) > 5) {
    const sb = $("scStatusBox");
    if (sb) sb.textContent = `Saved ${scFmt(curSec)} (video is at ${scFmt(actualSec)}). Click Play in Extension to resume from ${scFmt(curSec)}.`;
  }
}

async function scLoadProgress() {
  const key = scKey();
  if (!key) { scState.savedSec = 0; scState.savedSids = []; scRenderProgress(0); return 0; }
  try {
    const st = await browser.storage.local.get("captureProgress");
    const map = (st && st.captureProgress) || {};
    const entry = map[key];
    scState.savedSec = (entry && Number(entry.time) > 2) ? Number(entry.time) : 0;
    scState.savedSids = (entry && Array.isArray(entry.sids)) ? entry.sids.filter(Boolean) : [];
    if (scState.savedSec > 2 && scState.savedSids.length === 0) {
      scState.savedSec = 0;
      delete map[key];
      await browser.storage.local.set({ captureProgress: map }).catch(() => {});
    } else if (scState.savedSids.length > 0) {
      const keep = [];
      let verified = false;
      const headers = authToken ? { [TOKEN_HEADER]: authToken } : {};
      for (const s of scState.savedSids) {
        try {
          const r = await fetch(`${CONTROL}/screen/chunks?sid=${encodeURIComponent(s)}&since=1`, { cache: "no-store", headers });
          if (r.ok) {
            keep.push(s);
            verified = true;
          } else if (r.status === 404) {
            verified = true;
          }
        } catch {}
      }
      if (verified && keep.length === 0) {
        scState.savedSids = [];
        scState.savedSec = 0;
        delete map[key];
        await browser.storage.local.set({ captureProgress: map }).catch(() => {});
      } else if (keep.length > 0) {
        scState.savedSids = keep;
      }
    }
  } catch {
    scState.savedSec = 0;
    scState.savedSids = [];
  }
  scRenderProgress(scState.savedSec);
  return scState.savedSec;
}

async function scSaveProgress(curSec, durSec = 0) {
  const key = scKey();
  if (!key || !(curSec > 2)) return;
  scState.savedSec = curSec;
  if (scState.activeSid && !scState.savedSids.includes(scState.activeSid)) scState.savedSids.push(scState.activeSid);
  scRenderProgress(curSec);
  try {
    const st = await browser.storage.local.get("captureProgress");
    const map = (st && st.captureProgress) || {};
    map[key] = { time: Math.floor(curSec), duration: Math.floor(durSec || 0), sids: scState.savedSids.slice(), updatedAt: Date.now() };
    await browser.storage.local.set({ captureProgress: map });
  } catch {}
}

async function scResetProgress() {
  const key = scKey();
  scState.savedSec = 0;
  scState.savedSids = [];
  scRenderProgress(0);
  if (key) {
    try {
      const st = await browser.storage.local.get("captureProgress");
      const map = (st && st.captureProgress) || {};
      delete map[key];
      await browser.storage.local.set({ captureProgress: map });
    } catch {}
  }
  if (scState.tabId != null) {
    await browser.runtime.sendMessage({
      action: "controlCaptureVideo",
      tabId: scState.tabId,
      frameId: scState.probe.frameId || 0,
      op: "seek",
      time: 0,
    }).catch(() => {});
  }
  scState.baseSec = 0;
  scState.activeSec = 0;
  scState.lastTickMs = Date.now();
  const sb = $("scStatusBox");
  if (sb) sb.textContent = "Reset to 0:00.";
}

function scSetUiActive(isActive) {
  const playBtn = $("scPlayBtn"), castBtn = $("scCastBtn"), resetBtn = $("scResetBtn"), stopBtn = $("scStopBtn");
  const sel = $("scStratSelect"), surg = $("scSurgicalCheck"), cur = $("scHideCursorCheck");
  if (playBtn) { playBtn.hidden = isActive && scState.wantExt; playBtn.disabled = isActive && scState.wantExt; }
  if (castBtn) { castBtn.hidden = isActive || !(scState.dev && scState.dev.host); castBtn.disabled = isActive; }
  if (resetBtn) { resetBtn.hidden = isActive || !(scState.savedSec > 2); resetBtn.disabled = isActive; }
  if (stopBtn) stopBtn.hidden = !isActive;
  if (sel) sel.disabled = isActive;
  if (surg) surg.disabled = isActive;
  if (cur) cur.disabled = isActive;
}

function scPickMime(hasAudio) {
  const cands = hasAudio
    ? ["video/webm;codecs=vp8,opus", "video/webm;codecs=h264,opus", "video/webm;codecs=vp9,opus", "video/webm"]
    : ["video/webm;codecs=vp8", "video/webm;codecs=h264", "video/webm;codecs=vp9", "video/webm"];
  if (typeof MediaRecorder === "undefined" || typeof MediaRecorder.isTypeSupported !== "function") return "video/webm";
  for (const m of cands) { try { if (MediaRecorder.isTypeSupported(m)) return m; } catch {} }
  return "video/webm";
}

async function scStop(opts = {}) {
  const { stopHelper = true, keepStatus = false } = opts;
  if (scState.stopping) return;
  scState.stopping = true;
  if (scState.pollTimer) { clearInterval(scState.pollTimer); scState.pollTimer = null; }
  try {
    if (scState.recorder && scState.recorder.state !== "inactive") { try { scState.recorder.stop(); } catch {} }
    scState.recorder = null;
    if (scState.stream) {
      for (const tr of scState.stream.getTracks()) { try { tr.stop(); } catch {} }
      scState.stream = null;
    }
    await browser.runtime.sendMessage({
      action: "stopScreenCast",
      sid: scState.activeSid,
      targetTabId: scState.tabId,
      stopHelper,
    }).catch(() => {});
  } finally {
    scState.activeSid = "";
    scState.activePullUrl = "";
    scState.activeMode = "";
    scState.castAt = 0;
    scState.castFired = false;
    scState.stopping = false;
    scSetUiActive(false);
    if (!keepStatus) {
      const b = $("scBadge"), s = $("scStatusBox");
      if (b) b.textContent = "Stopped";
      if (s) s.textContent = "Capture stopped.";
    }
  }
}

async function scEnsurePlaying() {
  if (scState.tabId == null || !scState.probe.found) return true;
  await scLoadProgress();
  const s = $("scStatusBox");
  if (s) s.textContent = scState.savedSec > 2 ? `Seeking to ${scFmt(scState.savedSec)}…` : "Starting video at 0:00…";
  const res = await browser.runtime.sendMessage({
    action: "controlCaptureVideo",
    tabId: scState.tabId,
    frameId: scState.probe.frameId || 0,
    op: "play",
    startAt: scState.savedSec > 2 ? scState.savedSec : 0,
    muteTab: scState.wantExt || !(scState.dev && scState.dev.host),
  }).catch(() => null);
  if (!(res && res.playing)) {
    const b = $("scBadge");
    if (b) b.textContent = "Paused";
    if (s) s.textContent = `Video not playing (${(res && res.error) || "paused"}). Click Play on video tab and retry.`;
    return false;
  }
  return true;
}

async function scLaunchOutput() {
  if (scState.castFired || scState.stopping || !scState.activePullUrl) return;
  scState.castFired = true;
  const sids = scState.savedSids.slice();
  if (!sids.includes(scState.activeSid)) sids.push(scState.activeSid);
  if (scState.wantExt || !(scState.dev && scState.dev.host)) {
    const b = $("scBadge"), s = $("scStatusBox");
    if (b) b.textContent = "Live";
    if (s) s.textContent = "Capturing in background & playing below.";
    playScreenRecordingInExtension({
      sid: scState.activeSid,
      sids,
      pullUrl: scState.activePullUrl + "&from=0",
      pageUrl: scState.pageUrl,
      title: scState.title,
      width: scState.capW,
      height: scState.capH,
      videoBoxW: scState.boxW,
      videoBoxH: scState.boxH,
      surgical: scState.surgical,
    });
  }
  if (scState.dev && scState.dev.host && !scState.wantExt) {
    try {
      const r = await call("/cast", {
        method: "POST",
        form: {
          url: `screen://tab/${scState.tabId || 0}`,
          device: scState.dev.host,
          name: scState.dev.name || scState.dev.host,
          title: scState.title,
          kind: scState.dev.kind || "dlna",
          strategy: "screen-cast",
          media: scState.activePullUrl,
        },
      });
      if (r && r.ok) {
        scState.castAt = Date.now();
        await browser.runtime.sendMessage({ action: "markScreenCastActive", sid: scState.activeSid, targetTabId: scState.tabId }).catch(() => {});
        const b = $("scBadge"), s = $("scStatusBox");
        if (b) b.textContent = "Live";
        if (s) s.textContent = `Casting to ${scState.dev.name || scState.dev.host}.`;
      } else {
        const s = $("scStatusBox");
        if (s) s.textContent = `Cast failed: ${(r && (r.error || r.reason)) || "error"}`;
        await scStop({ stopHelper: false, keepStatus: true });
        return;
      }
    } catch {
      await scStop({ stopHelper: false, keepStatus: true });
      return;
    }
  }
  if (scState.pollTimer) clearInterval(scState.pollTimer);
  scState.pollTimer = setInterval(async () => {
    if (scState.stopping || !scState.activeSid) return;
    try {
      if (scState.activeMode === "direct") {
        const rs = await browser.runtime.sendMessage({ action: "getScreenRelayStatus" });
        if (rs && rs.sid === scState.activeSid) {
          scState.uploadedBytes = rs.bytesSent || 0;
          scState.uploadedChunks = rs.chunksSent || 0;
          const bv = $("scBytesVal");
          if (bv) bv.textContent = `${(scState.uploadedBytes / (1024 * 1024)).toFixed(1)} MB (${scState.uploadedChunks})`;
          if (rs.stopped) { await scStop({ stopHelper: false }); return; }
        }
      }
      if (scState.tabId != null) {
        const vst = await browser.runtime.sendMessage({
          action: "controlCaptureVideo",
          tabId: scState.tabId,
          frameId: scState.probe.frameId || 0,
          op: "status",
        }).catch(() => null);
        if (vst && vst.ok) {
          const nowMs = Date.now();
          if (vst.playing && scState.lastTickMs > 0) scState.activeSec += Math.max(0, (nowMs - scState.lastTickMs) / 1000);
          scState.lastTickMs = nowMs;
          if (vst.playing && vst.currentTime > 2 && scState.uploadedChunks > 0) await scSaveProgress(vst.currentTime, vst.duration || 0);
          const exp = scState.baseSec + scState.activeSec;
          const drift = vst.currentTime - exp;
          if (vst.playing && Math.abs(drift) > 8 && Date.now() - scState.lastDriftAt > 12000) {
            scState.lastDriftAt = Date.now();
            await browser.runtime.sendMessage({
              action: "controlCaptureVideo",
              tabId: scState.tabId,
              frameId: scState.probe.frameId || 0,
              op: "seek",
              time: exp,
            }).catch(() => null);
          }
          scRenderProgress(scState.savedSec, vst.currentTime, vst.paused);
          if (vst.ended) {
            const b = $("scBadge"), s = $("scStatusBox");
            if (b) b.textContent = "Completed";
            if (s) s.textContent = "Video ended — capture stopped.";
            await scStop({ stopHelper: true, keepStatus: true });
            return;
          }
          const b = $("scBadge"), s = $("scStatusBox");
          if (!vst.playing) {
            if (scState.recorder && scState.recorder.state === "recording") { try { scState.recorder.pause(); } catch {} }
            if (b) b.textContent = vst.paused ? "Paused" : "Buffering…";
            if (s) s.textContent = vst.paused ? "Video paused — capture paused." : "Video buffering — capture paused.";
          } else if (scState.recorder && scState.recorder.state === "paused") {
            try { scState.recorder.resume(); } catch {}
            if (b) b.textContent = "Live";
            if (s) s.textContent = "Capturing in background & playing below.";
          }
        }
      }
    } catch {}
  }, 1500);
}

async function scStartOnStream(stream, surgicalOn) {
  scState.stream = stream;
  scState.activeMode = "display";
  const vTrack = stream.getVideoTracks()[0], aTracks = stream.getAudioTracks();
  const vs = (vTrack && vTrack.getSettings && vTrack.getSettings()) || {};
  const capW = vs.width || 0, capH = vs.height || 0, capFps = Math.round(vs.frameRate || 30) || 30;
  const boxW = scState.probe.rw || capW || 0;
  const boxH = scState.probe.rh || capH || 0;
  const effH = Math.max(boxH || capH || 720, surgicalOn ? (scState.probe.vh || 0) : 0);
  const renderCapQuality = (cw, ch, cf) => {
    const pv = $("scProbeVal");
    if (!pv) return;
    const cTxt = (cw && ch) ? `${cw}×${ch}` : "unknown";
    if (boxW > 0 && boxH > 0 && ch > 0 && boxH < ch) {
      pv.textContent = `Video ${boxW}×${boxH} (${boxH}p) in ${cTxt} @${cf}fps`;
    } else {
      pv.textContent = `Video ${cTxt} (${ch}p) @${cf}fps`;
    }
  };
  renderCapQuality(capW, capH, capFps);
  setTimeout(() => {
    if (!scState.activeSid || !vTrack || !vTrack.getSettings) return;
    const s2 = vTrack.getSettings() || {};
    if (s2.width && s2.height) {
      scState.capW = s2.width;
      scState.capH = s2.height;
      renderCapQuality(s2.width, s2.height, Math.round(s2.frameRate || capFps) || capFps);
    }
  }, 600);
  const mime = scPickMime(aTracks.length > 0);
  const startRes = await call("/screen/start", {
    method: "POST",
    json: { title: scState.title, width: capW, height: capH, fps: capFps, mimeType: mime },
  }).catch(() => null);
  if (!(startRes && startRes.ok && startRes.sid && startRes.pull_url)) {
    for (const tr of stream.getTracks()) try { tr.stop(); } catch {}
    if (surgicalOn && scState.tabId != null) {
      await browser.runtime.sendMessage({ action: "setSurgicalStage", tabId: scState.tabId, frameId: scState.probe.frameId || 0, enable: false }).catch(() => {});
    }
    const s = $("scStatusBox");
    if (s) s.textContent = "Helper offline or refused session.";
    return false;
  }
  scState.activeSid = startRes.sid;
  scState.activePullUrl = startRes.pull_url;
  if (!scState.savedSids.includes(scState.activeSid)) scState.savedSids.push(scState.activeSid);
  scState.baseSec = scState.savedSec > 2 ? scState.savedSec : 0;
  scState.activeSec = 0;
  scState.lastTickMs = Date.now();
  scState.capW = capW; scState.capH = capH; scState.boxW = boxW; scState.boxH = boxH; scState.surgical = !!surgicalOn;
  await browser.runtime.sendMessage({
    action: "registerScreenSession",
    sid: scState.activeSid,
    sids: scState.savedSids.slice(),
    pullUrl: scState.activePullUrl,
    pageUrl: scState.pageUrl,
    title: scState.title,
    width: capW, height: capH, videoBoxW: boxW, videoBoxH: boxH, surgical: !!surgicalOn,
    targetTabId: scState.tabId,
  }).catch(() => {});
  scSetUiActive(true);
  if (vTrack) vTrack.addEventListener("ended", () => { if (!scState.stopping && scState.activeSid) scStop({ stopHelper: true }); });
  const bps = effH >= 2160 ? 16e6 : (effH >= 1440 ? 12e6 : (effH >= 1080 ? 8e6 : (effH >= 720 ? 5e6 : 3.5e6)));
  try { scState.recorder = new MediaRecorder(stream, { mimeType: mime, videoBitsPerSecond: bps }); } catch { scState.recorder = new MediaRecorder(stream); }
  const sidForRun = scState.activeSid;
  scState.recorder.ondataavailable = (ev) => {
    if (!ev.data || ev.data.size === 0 || scState.stopping || scState.activeSid !== sidForRun) return;
    scState.uploadChain = scState.uploadChain.then(async () => {
      if (scState.stopping || scState.activeSid !== sidForRun) return;
      const buf = await ev.data.arrayBuffer();
      const headers = { "Content-Type": "application/octet-stream" };
      if (authToken) headers[TOKEN_HEADER] = authToken;
      const r = await fetch(`${CONTROL}/screen/chunk?sid=${encodeURIComponent(sidForRun)}&seq=${scState.uploadedChunks}`, {
        method: "POST", cache: "no-store", headers, body: buf,
      });
      if (r.status === 404 || r.status === 409) { scStop({ stopHelper: false }); return; }
      scState.uploadedChunks += 1;
      scState.uploadedBytes += buf.byteLength;
      const bv = $("scBytesVal");
      if (bv) bv.textContent = `${(scState.uploadedBytes / (1024 * 1024)).toFixed(1)} MB (${scState.uploadedChunks})`;
      if (scState.uploadedChunks === 1) await scLaunchOutput();
    }).catch(() => {});
  };
  scState.recorder.start(400);
  return true;
}

async function scRunMethod(wantExt) {
  if (scState.activeSid) return;
  scState.wantExt = !!wantExt;
  scState.stopping = false;
  scState.uploadedBytes = 0; scState.uploadedChunks = 0; scState.castFired = false; scState.castAt = 0;
  const strat = ($("scStratSelect") && $("scStratSelect").value) || "display";
  const useSurg = !!($("scSurgicalCheck") && $("scSurgicalCheck").checked && scState.probe.found);
  const hideCur = !($("scHideCursorCheck") && !$("scHideCursorCheck").checked);

  if (strat === "display") {
    const idealW = scState.probe.vw > 0 ? Math.max(1280, Math.min(3840, scState.probe.vw)) : 1920;
    const idealH = scState.probe.vh > 0 ? Math.max(720, Math.min(2160, scState.probe.vh)) : 1080;
    let stream = null;
    try {
      stream = await navigator.mediaDevices.getDisplayMedia({
        video: { width: { ideal: idealW }, height: { ideal: idealH }, frameRate: { ideal: 30, max: 60 } },
        audio: { echoCancellation: false, noiseSuppression: false, autoGainControl: false, suppressLocalAudioPlayback: false },
        systemAudio: "include",
      });
    } catch {
      try { stream = await navigator.mediaDevices.getDisplayMedia({ video: true, audio: true, systemAudio: "include" }); }
      catch { const s = $("scStatusBox"); if (s) s.textContent = "Screen share cancelled."; return; }
    }
    if (scState.tabId != null && scState.probe.found && !(await scEnsurePlaying())) {
      for (const tr of stream.getTracks()) try { tr.stop(); } catch {}
      return;
    }
    if (useSurg && scState.tabId != null) {
      const sr = await browser.runtime.sendMessage({ action: "setSurgicalStage", tabId: scState.tabId, frameId: scState.probe.frameId || 0, enable: true, hideCursor: hideCur }).catch(() => null);
      if (sr && sr.rw && sr.rh) { scState.probe.rw = sr.rw; scState.probe.rh = sr.rh; }
    }
    await scStartOnStream(stream, useSurg);
    return;
  }

  if (strat === "tab") {
    if (scState.tabId == null) return;
    if (!(await scEnsurePlaying())) return;
    if (useSurg) {
      const sr = await browser.runtime.sendMessage({ action: "setSurgicalStage", tabId: scState.tabId, frameId: scState.probe.frameId || 0, enable: true, hideCursor: hideCur }).catch(() => null);
      if (sr && sr.rw && sr.rh) { scState.probe.rw = sr.rw; scState.probe.rh = sr.rh; }
    }
    const res = await browser.runtime.sendMessage({ action: "getTabCaptureStreamId", tabId: scState.tabId }).catch(e => ({ ok: false, error: String(e) }));
    if (!(res && res.ok && res.streamId)) {
      if (useSurg) await browser.runtime.sendMessage({ action: "setSurgicalStage", tabId: scState.tabId, frameId: scState.probe.frameId || 0, enable: false }).catch(() => {});
      const s = $("scStatusBox");
      if (s) s.textContent = "Tab Capture needs toolbar-icon click on tab, OR switch Method to Screen / Tab Picker.";
      return;
    }
    const targetW = scState.probe.vw > 0 ? Math.min(3840, scState.probe.vw) : 1280;
    const targetH = scState.probe.vh > 0 ? Math.min(2160, scState.probe.vh) : 720;
    try {
      let stream = null;
      try {
        stream = await navigator.mediaDevices.getUserMedia({
          audio: { mandatory: { chromeMediaSource: "tab", chromeMediaSourceId: res.streamId } },
          video: {
            mandatory: {
              chromeMediaSource: "tab",
              chromeMediaSourceId: res.streamId,
              minWidth: targetW,
              minHeight: targetH,
              maxWidth: targetW,
              maxHeight: targetH,
              maxFrameRate: 30,
            },
          },
        });
      } catch {
        stream = await navigator.mediaDevices.getUserMedia({
          audio: { mandatory: { chromeMediaSource: "tab", chromeMediaSourceId: res.streamId } },
          video: { mandatory: { chromeMediaSource: "tab", chromeMediaSourceId: res.streamId, maxWidth: targetW, maxHeight: targetH, maxFrameRate: 30 } },
        });
      }
      await scStartOnStream(stream, useSurg);
    } catch (e) {
      if (useSurg) await browser.runtime.sendMessage({ action: "setSurgicalStage", tabId: scState.tabId, frameId: scState.probe.frameId || 0, enable: false }).catch(() => {});
      const s = $("scStatusBox");
      if (s) s.textContent = `Tab Capture failed: ${(e && e.message) || e}`;
    }
    return;
  }

  // direct
  if (scState.tabId == null || !scState.probe.found || scState.probe.drm) {
    const s = $("scStatusBox");
    if (s) s.textContent = scState.probe.drm ? "Direct <video> blocked by DRM. Use Screen / Tab Picker or Tab Container." : "Direct <video> unavailable.";
    return;
  }
  if (!(await scEnsurePlaying())) return;
  const w = scState.probe.vw || 1280, h = scState.probe.vh || 720, mime = scPickMime(scState.probe.hasAudio !== false);
  const startRes = await call("/screen/start", { method: "POST", json: { title: scState.title, width: w, height: h, fps: 30, mimeType: mime } }).catch(() => null);
  if (!(startRes && startRes.ok && startRes.sid && startRes.pull_url)) return;
  scState.activeSid = startRes.sid; scState.activePullUrl = startRes.pull_url; scState.activeMode = "direct";
  if (!scState.savedSids.includes(scState.activeSid)) scState.savedSids.push(scState.activeSid);
  scState.baseSec = scState.savedSec > 2 ? scState.savedSec : 0; scState.activeSec = 0; scState.lastTickMs = Date.now();
  scState.capW = w; scState.capH = h; scState.boxW = w; scState.boxH = h; scState.surgical = false;
  await browser.runtime.sendMessage({ action: "registerScreenSession", sid: scState.activeSid, sids: scState.savedSids.slice(), pullUrl: scState.activePullUrl, pageUrl: scState.pageUrl, title: scState.title, width: w, height: h, targetTabId: scState.tabId }).catch(() => {});
  const capRes = await browser.runtime.sendMessage({ action: "startDirectCapture", tabId: scState.tabId, frameId: scState.probe.frameId || 0, sid: scState.activeSid, mimeType: mime, fps: 30 }).catch(() => null);
  if (!(capRes && capRes.ok)) {
    await call("/screen/stop", { method: "POST", json: { sid: scState.activeSid, reason: "direct-failed" } }).catch(() => {});
    scState.activeSid = ""; scState.activePullUrl = ""; scState.activeMode = "";
    const s = $("scStatusBox"); if (s) s.textContent = "Direct <video> blocked. Switch Method to Screen / Tab Picker.";
    return;
  }
  scSetUiActive(true);
  const t0 = Date.now();
  while (Date.now() - t0 < 3500 && !scState.stopping && scState.activeSid) {
    const rs = await browser.runtime.sendMessage({ action: "getScreenRelayStatus" }).catch(() => null);
    if (rs && rs.sid === scState.activeSid && rs.chunksSent > 0) { await scLaunchOutput(); return; }
    await new Promise(r => setTimeout(r, 150));
  }
  if (!scState.stopping && scState.activeSid && !scState.castFired) await scLaunchOutput();
}

async function scDownloadRecording() {
  const sids = scState.savedSids.slice();
  if (scState.activeSid && !sids.includes(scState.activeSid)) sids.push(scState.activeSid);
  if (!sids.length) {
    const sb = $("scStatusBox");
    if (sb) sb.textContent = "No recorded segments yet.";
    return;
  }
  const tok = authToken || ((await browser.storage.local.get(["token"])).token || "");
  const q = new URLSearchParams({
    sids: sids.join(","),
    title: scState.title || "screen-recording",
  });
  if (tok) q.set("token", tok);
  triggerHelperDownload(`${CONTROL}/screen/download?${q.toString()}`, `${(scState.title || "screen-recording").replace(/[^\w.-]+/g, "_")}.webm`);
}

$("scStratSelect")?.addEventListener("change", scSaveSiteConfig);
$("scSurgicalCheck")?.addEventListener("change", scSaveSiteConfig);
$("scHideCursorCheck")?.addEventListener("change", scSaveSiteConfig);
$("scPlayBtn")?.addEventListener("click", () => scRunMethod(true));
$("scCastBtn")?.addEventListener("click", () => scRunMethod(false));
$("scResetBtn")?.addEventListener("click", scResetProgress);
$("scDownloadBtn")?.addEventListener("click", scDownloadRecording);
$("scStopBtn")?.addEventListener("click", () => scStop({ stopHelper: true }));
$("scCloseBtn")?.addEventListener("click", () => {
  const card = $("screenCaptureCard");
  if (card) card.hidden = true;
  if ($("detectedPlayBtn")) $("detectedPlayBtn").hidden = false;
  if ($("detectedDownloadBtn")) $("detectedDownloadBtn").hidden = false;
  if (!scState.activeSid && scState.vidTimer) { clearInterval(scState.vidTimer); scState.vidTimer = null; }
});

// Launch unblockable Tab / Screen Cast capture inline inside Side Panel (or popup window if not in panel).
async function startScreenCast() {
  const dev = await libraryDevice().catch(() => null);
  const tab = await activeTab().catch(() => null);
  let probe = null;
  if (tab && tab.id != null) {
    probe = await browser.runtime.sendMessage({ action: "probeCaptureTab", tabId: tab.id }).catch(() => null);
  }
  if (IN_PANEL) {
    const card = $("screenCaptureCard");
    if (card) {
      if (!card.hidden && !scState.activeSid) {
        card.hidden = true;
        if ($("detectedPlayBtn")) $("detectedPlayBtn").hidden = false;
      if ($("detectedDownloadBtn")) $("detectedDownloadBtn").hidden = !($("screenCaptureCard") && $("screenCaptureCard").hidden);
        if (scState.vidTimer) { clearInterval(scState.vidTimer); scState.vidTimer = null; }
        return;
      }
      if ($("detectedPlayBtn")) $("detectedPlayBtn").hidden = true;
    if ($("detectedDownloadBtn")) $("detectedDownloadBtn").hidden = true;
      scState.tabId = tab && tab.id != null ? tab.id : null;
      scState.pageUrl = (tab && tab.url) || "";
      scState.title = (tab && tab.title) || "Tab / Screen Cast";
      scState.dev = dev;
      scState.probe = probe || { found: false, frameId: 0, vw: 0, vh: 0, rw: 0, rh: 0, drm: false, hasAudio: true, permitted: true };
      const pv = $("scProbeVal"), dOpt = $("scStratDirectOpt"), tOpt = $("scStratTabOpt"), sel = $("scStratSelect");
      if (pv) pv.textContent = scState.probe.found && scState.probe.vw > 0
        ? `${scState.probe.vw}×${scState.probe.vh}${scState.probe.drm ? " [DRM]" : ""}`
        : "No <video>";
      if (dOpt) dOpt.disabled = !scState.probe.found || !!scState.probe.drm;
      if (tOpt) tOpt.disabled = scState.tabId == null;
      const siteCfg = await scLoadSiteConfig();
      const defMethod = (scState.probe.found && !scState.probe.drm) ? "direct" : "display";
      if (sel) {
        const want = siteCfg && siteCfg.method ? siteCfg.method : defMethod;
        const opt = sel.querySelector(`option[value="${want}"]`);
        sel.value = (opt && !opt.disabled) ? want : defMethod;
      }
      if ($("scSurgicalCheck") && siteCfg && typeof siteCfg.surgical === "boolean") {
        $("scSurgicalCheck").checked = siteCfg.surgical;
      }
      if ($("scHideCursorCheck") && siteCfg && typeof siteCfg.hideCursor === "boolean") {
        $("scHideCursorCheck").checked = siteCfg.hideCursor;
      }
      scSetUiActive(!!scState.activeSid);
      await scLoadProgress();
      if (!scState.vidTimer && scState.tabId != null) {
        scState.vidTimer = setInterval(async () => {
          if (scState.activeSid || card.hidden) return;
          const vst = await browser.runtime.sendMessage({ action: "controlCaptureVideo", tabId: scState.tabId, frameId: scState.probe.frameId || 0, op: "status" }).catch(() => null);
          if (vst && vst.ok) scRenderProgress(scState.savedSec, vst.currentTime, vst.paused);
        }, 1000);
      }
      card.hidden = false;
      return;
    }
  }
  let castOpts = {};
  try {
    castOpts = await browser.storage.local.get(["castAwake", "deviceProfile", "forceHls"]);
  } catch {}
  await browser.runtime.sendMessage({
    action: "openScreenCaptureWindow",
    params: {
      tabId: tab && tab.id != null ? tab.id : "",
      sourceWindowId: tab && tab.windowId != null ? tab.windowId : "",
      device: (dev && dev.host) ? dev.host : "",
      name: (dev && (dev.name || dev.host)) || "Extension Player",
      kind: (dev && dev.kind) || "extension",
      pageUrl: (tab && tab.url) || "",
      title: (tab && tab.title) || "Tab / Screen Cast",
      vw: (probe && probe.vw) || 0,
      vh: (probe && probe.vh) || 0,
      drm: (probe && probe.drm) ? "1" : "0",
      hasVideo: (probe && probe.found) ? "1" : "0",
      profile: (castOpts.deviceProfile && castOpts.deviceProfile !== "auto") ? castOpts.deviceProfile : "",
      forceHls: castOpts.forceHls ? "1" : "0",
      awake: castOpts.castAwake === false ? "0" : "1",
    },
  });
}

function playScreenRecordingInExtension(info) {
  if (!info || !info.pullUrl) return;
  const box = $("extPlayerBox");
  const vid = $("extPlayer");
  const cBar = $("extCombinedBar");
  const tEl = $("extPlayerTitle");
  const bEl = $("extPlayerBadge");
  const nEl = $("extPlayerNote");
  if (!box || !vid) return;

  extCombinedState = null;
  activeSinglePreviewToken = null;
  if (cBar) cBar.hidden = true;
  cleanupExtPreview(vid);

  const updateScreenBadge = (actualW, actualH) => {
    const capW = actualW || info.width || 0;
    const capH = actualH || info.height || 0;
    const boxW = info.videoBoxW || 0;
    const boxH = info.videoBoxH || 0;
    let qTxt = "";
    if (boxW > 0 && boxH > 0 && capH > 0 && boxH < capH) {
      qTxt = `Video ${boxW}×${boxH} (${boxH}p) in ${capW}×${capH} screen · `;
    } else if (capW > 0 && capH > 0) {
      qTxt = `${capW}×${capH} (${capH}p) · `;
    }
    if (bEl) {
      bEl.textContent = `${qTxt}🔴 Screen Live`;
      bEl.hidden = false;
    }
  };
  if (tEl) tEl.textContent = info.title || "Screen Recording";
  updateScreenBadge(info.width, info.height);
  if (nEl) nEl.textContent = "";
  box.hidden = false;

  vid.onloadedmetadata = () => {
    if (vid.videoWidth && vid.videoHeight) updateScreenBadge(vid.videoWidth, vid.videoHeight);
  };
  vid.onresize = () => {
    if (vid.videoWidth && vid.videoHeight) updateScreenBadge(vid.videoWidth, vid.videoHeight);
  };
  vid.onerror = () => {
    if (nEl) nEl.textContent = "Screen recording stream ended or failed to load.";
  };

  let chunksBaseUrl = "";
  try {
    const u = new URL(info.pullUrl);
    u.pathname = "/screen/chunks";
    u.searchParams.delete("from");
    chunksBaseUrl = u.toString();
  } catch {}

  if (!chunksBaseUrl || typeof MediaSource === "undefined") {
    vid.src = info.pullUrl;
    vid.play().catch(() => {});
    return;
  }

  let aborted = false;
  let pollId = null;
  let activeCtrl = null;
  const ms = new MediaSource();
  const objUrl = URL.createObjectURL(ms);
  const cleanupMse = () => {
    aborted = true;
    if (pollId) { clearTimeout(pollId); pollId = null; }
    if (activeCtrl) { try { activeCtrl.abort(); } catch {} activeCtrl = null; }
    try { if (ms.readyState === "open") ms.endOfStream(); } catch {}
    try { URL.revokeObjectURL(objUrl); } catch {}
  };
  activeExtPreviewHandle = { destroy: cleanupMse };

  const waitUpdateEnd = (sb) => new Promise((resolve) => {
    if (!sb.updating) { resolve(); return; }
    const onEnd = () => { sb.removeEventListener("updateend", onEnd); resolve(); };
    sb.addEventListener("updateend", onEnd);
  });

  ms.addEventListener("sourceopen", async () => {
    let sb = null;
    const sidsList = (Array.isArray(info.sids) && info.sids.length)
      ? info.sids.filter(Boolean)
      : (info.sid ? [info.sid] : [""]);
    let sidIdx = 0;
    let since = 0;
    let startedPlay = false;

    const urlForSid = (sidVal, seqVal) => {
      try {
        const u = new URL(chunksBaseUrl);
        if (sidVal) u.searchParams.set("sid", sidVal);
        u.searchParams.set("since", String(seqVal));
        return u.toString();
      } catch {
        return `${chunksBaseUrl}&since=${seqVal}`;
      }
    };

    const advanceSid = async () => {
      if (sidIdx + 1 >= sidsList.length) return false;
      sidIdx += 1;
      since = 0;
      if (sb) {
        await waitUpdateEnd(sb);
        try { sb.abort(); } catch {}
        if (sb.buffered.length > 0) {
          try { sb.timestampOffset = sb.buffered.end(sb.buffered.length - 1); } catch {}
        }
      }
      return true;
    };

    const step = async () => {
      if (aborted || ms.readyState !== "open") return;
      try {
        const curSid = sidsList[sidIdx];
        activeCtrl = new AbortController();
        const resp = await fetch(urlForSid(curSid, since), {
          cache: "no-store",
          signal: activeCtrl.signal,
        });
        activeCtrl = null;
        if (resp.status === 404 && (await advanceSid())) {
          if (!aborted) pollId = setTimeout(step, 20);
          return;
        }
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const mime = resp.headers.get("X-Slc-Mime") || "video/webm;codecs=vp8,opus";
        const nextSeq = parseInt(resp.headers.get("X-Slc-Next-Seq") || String(since), 10);
        const closed = resp.headers.get("X-Slc-Closed") === "1";
        const buf = await resp.arrayBuffer();
        if (aborted || ms.readyState !== "open") return;

        if (!sb && buf.byteLength > 0) {
          const useMime = MediaSource.isTypeSupported(mime)
            ? mime
            : (MediaSource.isTypeSupported("video/webm;codecs=vp8,opus") ? "video/webm;codecs=vp8,opus" : "video/webm");
          if (!MediaSource.isTypeSupported(useMime)) {
            cleanupMse();
            vid.src = info.pullUrl;
            vid.play().catch(() => {});
            return;
          }
          sb = ms.addSourceBuffer(useMime);
        }

        if (sb && buf.byteLength > 0) {
          await waitUpdateEnd(sb);
          if (aborted || ms.readyState !== "open") return;
          try {
            sb.appendBuffer(buf);
            await waitUpdateEnd(sb);
          } catch (err) {
            if (err && err.name === "QuotaExceededError" && sb.buffered.length > 0) {
              const evictTo = Math.max(0, (vid.currentTime || 0) - 30);
              if (evictTo > sb.buffered.start(0)) {
                sb.remove(sb.buffered.start(0), evictTo);
                await waitUpdateEnd(sb);
                sb.appendBuffer(buf);
                await waitUpdateEnd(sb);
              }
            } else {
              console.warn("MSE appendBuffer error:", err);
            }
          }
          since = Number.isFinite(nextSeq) ? nextSeq : since;
          if (sb.buffered.length > 0 && ms.readyState === "open") {
            const bufEnd = sb.buffered.end(sb.buffered.length - 1);
            if (Number.isFinite(bufEnd) && bufEnd > 0) {
              try {
                if (!Number.isFinite(ms.duration) || bufEnd > ms.duration) {
                  ms.duration = bufEnd;
                }
              } catch {}
            }
            if (!startedPlay) {
              startedPlay = true;
              vid.play().catch(() => {});
            }
          }
        }

        if (closed && buf.byteLength === 0) {
          if (await advanceSid()) {
            if (!aborted) pollId = setTimeout(step, 20);
            return;
          }
          if (sb) await waitUpdateEnd(sb);
          if (ms.readyState === "open") {
            try { ms.endOfStream(); } catch {}
          }
          return;
        }
        if (!aborted) {
          pollId = setTimeout(step, buf.byteLength > 0 ? 60 : 350);
        }
      } catch (e) {
        if (!aborted) {
          pollId = setTimeout(step, 800);
        }
      }
    };
    step();
  }, { once: true });

  vid.src = objUrl;
}

browser.runtime.onMessage.addListener((msg) => {
  if (msg && msg.action === "playScreenInExtension" && msg.pullUrl) {
    playScreenRecordingInExtension(msg);
  }
});

// ---- seek bar for the playing video ----
let seekDragging = false;
let seekHoldUntil = 0;     // after a seek, show the asked time until the renderer reports the new one
let seekAsked = -1;
function clock(sec) {
  sec = Math.max(0, Math.floor(sec || 0));
  const h = Math.floor(sec / 3600), m = Math.floor(sec % 3600 / 60), x = sec % 60;
  return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(x).padStart(2, "0");
}
let seekFor = "";          // the cast the seek bar shows: a new video or a re-cast resets it
function renderSeek(s) {
  const wrap = $("seekWrap");
  if (!wrap) return;
  const ident = (s && (s.url || "") + "|" + (s.strategy || "") + "|" + ((s.session || {}).duration || 0)) || "";
  if (ident !== seekFor) {
    seekFor = ident;
    seekAsked = -1; seekHoldUntil = 0; seekDragging = false;
  }
  const m = (s && s.metrics) || {};
  const dur = Number((s && s.session && s.session.duration) || 0) || Number(m.dur || 0);
  const ok = !!(s && s.casting && s.seekable === "vod" && dur > 0);
  wrap.hidden = !ok;
  if (!ok) return;
  const bar = $("seekBar");
  bar.max = String(Math.floor(dur));
  $("seekDur").textContent = clock(dur);
  if (seekDragging) return;
  let t = Number(m.t || 0);
  if (Date.now() < seekHoldUntil && seekAsked >= 0) {
    if (Math.abs(t - seekAsked) < 15) seekHoldUntil = 0; else t = seekAsked;
  }
  bar.value = String(Math.floor(t));
  $("seekPos").textContent = clock(t);
}
async function seekTo(pos) {
  const dur = Number($("seekBar").max || 0);
  pos = Math.max(0, Math.min(dur > 5 ? dur - 5 : pos, pos));
  seekAsked = pos; seekHoldUntil = Date.now() + 20000;
  $("seekBar").value = String(Math.floor(pos)); $("seekPos").textContent = clock(pos);
  suppressUntil = Date.now() + RECAST_SUPPRESS_MS;   // a re-cast seek (hls-ts) briefly reports not casting
  try {
    const r = await call("/seek?pos=" + Math.floor(pos));
    if (r && r.ok === false) notify((r.error || r.reason || "seek failed"), "err");
  } catch (e) { notify(e && e.unauthorized ? t("needTokenHint") : t("errNoHelper"), "err"); }
}
$("seekBar")?.addEventListener("input", () => { seekDragging = true; $("seekPos").textContent = clock(Number($("seekBar").value)); });
$("seekBar")?.addEventListener("change", () => { seekDragging = false; seekTo(Number($("seekBar").value)); });
document.querySelectorAll("#seekBtns button").forEach(b => b.addEventListener("click", () => {
  const cur = Date.now() < seekHoldUntil && seekAsked >= 0 ? seekAsked : Number((lastStatus.metrics || {}).t || 0);
  seekTo(cur + Number(b.dataset.skip));
}));

// ---- device lock (the helper refuses casts to any other device while it's set) ----
function renderLock() {
  const bar = $("pickLockBar"), pick = $("pickLock"), cl = $("castLock");
  if (bar) {
    bar.hidden = !lockInfo;
    if (lockInfo) $("pickLockText").textContent = "🔒 " + tOr("lockedTo", "Casting locked to") + " " + lockInfo.name;
  }
  if (pick) pick.hidden = !!lockInfo;
  if (cl) cl.textContent = lockInfo
    ? "🔒 " + tOr("lockedTo", "Casting locked to") + " " + lockInfo.name + " · " + tOr("lockUnlock", "Unlock")
    : "🔓 " + tOr("lockThis", "Lock casting to this device");
  if (rowMap.size) { refreshSelectionUI(); castEnabled(); }
}
async function setLock(host, name) {
  try {
    const r = await call("/lock", { method: "POST", json: { host, name } });
    if (r && r.ok) { lockInfo = r.lock; renderLock(); }
    else notify((r && r.error) || "lock failed", "err");
  } catch (e) { notify(e && e.unauthorized ? t("needTokenHint") : t("errNoHelper"), "err"); }
}
async function unlock() {
  try { await call("/lock", { method: "DELETE" }); lockInfo = null; renderLock(); }
  catch (e) { notify(e && e.unauthorized ? t("needTokenHint") : t("errNoHelper"), "err"); }
}
$("castLock")?.addEventListener("click", () => lockInfo ? unlock()
  : setLock(lastStatus && lastStatus.device, (lastStatus && (lastStatus.name || lastStatus.device)) || ""));
$("pickUnlock")?.addEventListener("click", unlock);
$("pickLock")?.addEventListener("click", () => {
  const d = selectedId && deviceMap.get(selectedId) && deviceMap.get(selectedId).device;
  if (!d) { notify(tOr("pickDeviceFirst", "Choose a device first"), "err"); return; }
  setLock(d.host, d.name || d.host);
});

// "Keep open": move from the popup into the browser's side panel (Chrome) or sidebar (Firefox). Both
// must be opened from a click, which this is.
(function setupPanelButton() {
  const btn = $("panelBtn");
  if (!btn || IN_PANEL) return;
  const cr = globalThis.chrome;
  const canChrome = !!(cr && cr.sidePanel && cr.sidePanel.open);
  const canFirefox = !!(browser.sidebarAction && browser.sidebarAction.open);
  if (!canChrome && !canFirefox) return;
  btn.title = tOr("panelOpen", "Keep open in the side panel");
  btn.hidden = false;
  btn.addEventListener("click", async () => {
    try {
      if (canChrome) {
        const w = await browser.windows.getCurrent();
        await cr.sidePanel.open({ windowId: w.id });
      } else {
        await browser.sidebarAction.open();
      }
      window.close();
    } catch (e) {
      notify(tOr("panelFailed", "Couldn't open the side panel: ") + (e && e.message || e), "err");
    }
  });
})();

// boot
localize();
initTheme();
initTuningDrawer();
(async () => {
  const st = await browser.storage.local.get(["token"]);
  authToken = st.token || "";
  init();
  try {
    const rs = await browser.runtime.sendMessage({ action: "getScreenRelayStatus" });
    if (rs && rs.sid && rs.pullUrl && !rs.stopped && rs.previewActive) {
      playScreenRecordingInExtension(rs);
    }
  } catch {}
})();
