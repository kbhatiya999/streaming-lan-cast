// Tab / Screen Cast controller window (Tier 1 <video>.captureStream + Tier 2 getDisplayMedia + Surgical Stage).

const $c = (id) => document.getElementById(id);

const qs = new URLSearchParams(location.search);
const TARGET_TAB_ID = qs.get("tabId") ? parseInt(qs.get("tabId"), 10) : null;
const TARGET_DEVICE = qs.get("device") || "";
const TARGET_NAME = qs.get("name") || TARGET_DEVICE || "Device";
const TARGET_KIND = qs.get("kind") || "dlna";
const PAGE_TITLE = qs.get("title") || "Tab / Screen Cast";
const PAGE_URL = qs.get("pageUrl") || "";
const PROFILE_OPT = qs.get("profile") || "";
const FORCE_HLS = qs.get("forceHls") === "1";
const AWAKE_OPT = qs.get("awake") !== "0";

let probeInfo = {
  found: qs.get("hasVideo") === "1",
  frameId: 0,
  vw: parseInt(qs.get("vw") || "0", 10) || 0,
  vh: parseInt(qs.get("vh") || "0", 10) || 0,
  rw: 0,
  rh: 0,
  drm: qs.get("drm") === "1",
  hasAudio: true,
  permitted: true,
};

let cfg = { controlUrl: typeof CONTROL === "string" ? CONTROL : "http://127.0.0.1:9988", token: "" };
let activeSid = "";
let activePullUrl = "";
let activeMode = ""; // "direct" | "display"
let capWidth = 0;
let capHeight = 0;
let capVideoBoxW = 0;
let capVideoBoxH = 0;
let capSurgical = false;
let wantExtPreview = !TARGET_DEVICE;
let savedProgressSec = 0;
let savedSids = [];
let captureBaseSec = 0;
let captureActiveSec = 0;
let captureLastTickMs = 0;
let lastDriftSeekAt = 0;
let videoPollTimer = null;
let activeStream = null;
let recorder = null;
let uploadChain = Promise.resolve();
let uploadedBytes = 0;
let uploadedChunks = 0;
let castStartedAt = 0;
let castLaunchFired = false;
let pollTimer = null;
let stopping = false;

function formatClock(sec) {
  const s = Math.max(0, Math.floor(sec || 0));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = s % 60;
  const pad = (n) => String(n).padStart(2, "0");
  return h > 0 ? `${h}:${pad(m)}:${pad(r)}` : `${m}:${pad(r)}`;
}

function progressKey() {
  if (!PAGE_URL) return "";
  try {
    const u = new URL(PAGE_URL);
    u.hash = "";
    return u.toString();
  } catch {
    return PAGE_URL.split("#")[0];
  }
}

function renderProgressUI(curSec = savedProgressSec, actualSec = null, paused = null) {
  const el = $c("progressVal");
  const actEl = $c("actualTimeVal");
  const btn = $c("clearProgressBtn");
  const hasSaved = curSec > 2;
  const expectedSec = activeSid ? (captureBaseSec + captureActiveSec) : (hasSaved ? curSec : 0);
  if (el) {
    el.textContent = activeSid
      ? formatClock(expectedSec)
      : (hasSaved ? `Resume from ${formatClock(curSec)}` : "0:00 (Start)");
  }
  if (actEl) {
    if (actualSec !== null && Number.isFinite(actualSec)) {
      const diff = Math.round(actualSec - expectedSec);
      const diffTxt = activeSid
        ? (diff === 0 ? " · Δ 0s" : ` · Δ ${diff > 0 ? "+" : ""}${diff}s`)
        : (paused === true ? " (paused)" : (paused === false ? " (playing)" : ""));
      actEl.textContent = `${formatClock(actualSec)}${diffTxt}`;
    } else {
      actEl.textContent = "—";
    }
  }
  if (btn) btn.hidden = !!activeSid || (!hasSaved && !(actualSec !== null && actualSec > 2));
  if (!activeSid && hasSaved && actualSec !== null && Math.abs(actualSec - curSec) > 5) {
    setStatus(`Saved at ${formatClock(curSec)} (video is at ${formatClock(actualSec)}). Click Play in Extension to seek to ${formatClock(curSec)} & resume, or Reset for 0:00.`);
  }
}

async function loadSavedProgress() {
  const key = progressKey();
  if (!key) { savedProgressSec = 0; savedSids = []; renderProgressUI(0); return 0; }
  try {
    const st = await browser.storage.local.get("captureProgress");
    const map = (st && st.captureProgress) || {};
    const entry = map[key];
    savedProgressSec = (entry && Number(entry.time) > 2) ? Number(entry.time) : 0;
    savedSids = (entry && Array.isArray(entry.sids)) ? entry.sids.filter(Boolean) : [];
    if (savedProgressSec > 2 && savedSids.length === 0) {
      // Never claim a resume point if no recorded segment IDs exist
      savedProgressSec = 0;
      delete map[key];
      await browser.storage.local.set({ captureProgress: map }).catch(() => {});
    } else if (savedSids.length > 0 && cfg.controlUrl) {
      // Verify at least one saved segment still exists on the helper
      const keep = [];
      let verified = false;
      const headers = cfg.token ? { [TOKEN_HEADER]: cfg.token } : {};
      for (const s of savedSids) {
        try {
          const r = await fetch(`${cfg.controlUrl}/screen/chunks?sid=${encodeURIComponent(s)}&since=1`, { cache: "no-store", headers });
          if (r.ok) { keep.push(s); verified = true; }
          else if (r.status === 404) { verified = true; }
        } catch {}
      }
      if (verified && keep.length === 0) {
        savedSids = [];
        savedProgressSec = 0;
        delete map[key];
        await browser.storage.local.set({ captureProgress: map }).catch(() => {});
      } else if (keep.length > 0) {
        savedSids = keep;
      }
    }
  } catch {
    savedProgressSec = 0;
    savedSids = [];
  }
  renderProgressUI(savedProgressSec);
  return savedProgressSec;
}

async function saveCapturedProgress(curSec, durSec = 0) {
  const key = progressKey();
  if (!key || !(curSec > 2)) return;
  savedProgressSec = curSec;
  if (activeSid && !savedSids.includes(activeSid)) savedSids.push(activeSid);
  renderProgressUI(curSec);
  try {
    const st = await browser.storage.local.get("captureProgress");
    const map = (st && st.captureProgress) || {};
    map[key] = { time: Math.floor(curSec), duration: Math.floor(durSec || 0), sids: savedSids.slice(), updatedAt: Date.now() };
    await browser.storage.local.set({ captureProgress: map });
  } catch {}
}

async function clearSavedProgress() {
  const key = progressKey();
  savedProgressSec = 0;
  savedSids = [];
  renderProgressUI(0);
  if (key) {
    try {
      const st = await browser.storage.local.get("captureProgress");
      const map = (st && st.captureProgress) || {};
      delete map[key];
      await browser.storage.local.set({ captureProgress: map });
    } catch {}
  }
  if (TARGET_TAB_ID) {
    await browser.runtime.sendMessage({
      action: "controlCaptureVideo",
      tabId: TARGET_TAB_ID,
      frameId: probeInfo.frameId || 0,
      op: "seek",
      time: 0,
    }).catch(() => {});
  }
  captureBaseSec = 0;
  captureActiveSec = 0;
  captureLastTickMs = Date.now();
  setStatus("Cleared captured time — starting from 0:00.");
}

function startVideoTimePoll() {
  if (videoPollTimer || !TARGET_TAB_ID) return;
  const tick = async () => {
    if (activeSid) return;
    const vst = await browser.runtime.sendMessage({
      action: "controlCaptureVideo",
      tabId: TARGET_TAB_ID,
      frameId: probeInfo.frameId || 0,
      op: "status",
    }).catch(() => null);
    if (vst && vst.ok) {
      renderProgressUI(savedProgressSec, vst.currentTime, vst.paused);
    }
  };
  tick();
  videoPollTimer = setInterval(tick, 1000);
}

function setBadge(text, cls = "") {
  const el = $c("stateBadge");
  el.textContent = text;
  el.className = "pill" + (cls ? " " + cls : "");
}

function setStatus(msg) {
  $c("statusBox").textContent = msg;
}

function targetBitrateForHeight(h) {
  if (h >= 2160) return 16_000_000;
  if (h >= 1440) return 12_000_000;
  if (h >= 1080) return 8_000_000;
  if (h >= 720) return 5_000_000;
  return 3_500_000;
}

function pickRecorderMime(hasAudio) {
  const cands = hasAudio
    ? [
        "video/webm;codecs=vp8,opus",
        "video/webm;codecs=h264,opus",
        "video/webm;codecs=vp9,opus",
        "video/webm",
      ]
    : [
        "video/webm;codecs=vp8",
        "video/webm;codecs=h264",
        "video/webm;codecs=vp9",
        "video/webm",
      ];
  if (typeof MediaRecorder === "undefined" || typeof MediaRecorder.isTypeSupported !== "function") {
    return "video/webm";
  }
  for (const m of cands) {
    try {
      if (MediaRecorder.isTypeSupported(m)) return m;
    } catch {}
  }
  return "video/webm";
}

function selectedStrategy() {
  const sel = $c("stratSelect");
  return sel ? sel.value : "tab";
}

function setStrategy(val) {
  const sel = $c("stratSelect");
  const opt = sel && sel.querySelector(`option[value="${val}"]`);
  if (sel && opt && !opt.disabled) sel.value = val;
}

function renderProbeUI() {
  $c("devVal").textContent = TARGET_DEVICE
    ? `${TARGET_NAME} (${TARGET_KIND.toUpperCase()})`
    : "Extension Player (Local)";
  $c("titleVal").textContent = PAGE_TITLE;
  $c("startBtn").hidden = !TARGET_DEVICE;

  const pVal = $c("probeVal");
  const pNote = $c("probeNote");
  pNote.className = "note";

  if (!TARGET_TAB_ID) {
    pVal.textContent = "Manual / Screen Share";
    pNote.textContent = "No target tab ID — using Screen / Tab Picker.";
    $c("stratDirectOpt").disabled = true;
    $c("stratTabOpt").disabled = true;
    setStrategy("display");
    return;
  }

  $c("stratTabOpt").disabled = false;
  if (probeInfo.found && probeInfo.vw > 0 && probeInfo.vh > 0) {
    const boxTxt = (probeInfo.rw > 0 && probeInfo.rh > 0)
      ? ` (box ${probeInfo.rw}×${probeInfo.rh})`
      : "";
    pVal.textContent = `${probeInfo.vw}×${probeInfo.vh}${probeInfo.drm ? " [DRM]" : ""}${boxTxt}`;

    if (probeInfo.drm) {
      pNote.textContent = "DRM/Bitmovin detected — using Tab Container + Video-Only Isolation.";
      pNote.className = "note ok";
      $c("stratDirectOpt").disabled = true;
      setStrategy("tab");
    } else {
      pNote.textContent = `Direct <video> ready (${probeInfo.vw}×${probeInfo.vh}).`;
      pNote.className = "note ok";
      $c("stratDirectOpt").disabled = false;
      setStrategy("direct");
    }
  } else if (probeInfo.permitted === false) {
    pVal.textContent = "Tab permission not granted";
    pNote.textContent = "Using Screen / Tab Picker.";
    $c("stratDirectOpt").disabled = true;
    setStrategy("display");
  } else {
    pVal.textContent = "No <video> element found";
    pNote.textContent = "Using Tab Container (or pick Screen / Tab Picker).";
    $c("stratDirectOpt").disabled = true;
    setStrategy("tab");
  }
}

async function refreshConfig() {
  try {
    const r = await browser.runtime.sendMessage({ action: "getScreenConfig" });
    if (r) {
      if (r.controlUrl) cfg.controlUrl = r.controlUrl;
      if (r.token) cfg.token = r.token;
    }
  } catch {}
  if (!cfg.token) {
    try {
      cfg.token = (await browser.storage.local.get("token")).token || "";
    } catch {}
  }
}

async function refreshProbe() {
  if (!TARGET_TAB_ID) {
    renderProbeUI();
    return;
  }
  try {
    const r = await browser.runtime.sendMessage({ action: "probeCaptureTab", tabId: TARGET_TAB_ID });
    if (r) probeInfo = Object.assign({}, probeInfo, r);
  } catch {}
  renderProbeUI();
}

async function apiJson(path, method = "GET", bodyObj = null) {
  await refreshConfig();
  const headers = {};
  if (cfg.token) headers[TOKEN_HEADER] = cfg.token;
  const opts = { method, cache: "no-store", headers };
  if (bodyObj !== null) {
    headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(bodyObj);
  }
  const resp = await fetch(cfg.controlUrl + path, opts);
  return await resp.json().catch(() => ({ ok: false, error: `HTTP ${resp.status}` }));
}

async function sendPlayInExtension(background = false) {
  if (!activeSid || !activePullUrl) return;
  const fullUrl = activePullUrl.includes("from=") ? activePullUrl : (activePullUrl + "&from=0");
  const sids = savedSids.slice();
  if (!sids.includes(activeSid)) sids.push(activeSid);
  await browser.runtime.sendMessage({
    action: "playScreenInExtension",
    sid: activeSid,
    sids,
    pullUrl: fullUrl,
    pageUrl: PAGE_URL,
    title: PAGE_TITLE,
    width: capWidth || 0,
    height: capHeight || 0,
    videoBoxW: capVideoBoxW || 0,
    videoBoxH: capVideoBoxH || 0,
    surgical: capSurgical,
    targetTabId: TARGET_TAB_ID,
    frameId: probeInfo.frameId || 0,
    background: false,
  }).catch(() => {});
}

async function triggerCastLaunch() {
  if (castLaunchFired || stopping || !activePullUrl) return;
  castLaunchFired = true;

  if (!TARGET_DEVICE) {
    setBadge("Live", "live");
    setStatus("Recording in background & playing in Extension.");
    await sendPlayInExtension(true);
    startHelperStatusPoll();
    return;
  }

  setBadge("Connecting…", "warn");
  setStatus(`Starting ${TARGET_NAME} playback…`);

  const qsCast = new URLSearchParams({
    url: `screen://tab/${TARGET_TAB_ID || 0}`,
    device: TARGET_DEVICE,
    name: TARGET_NAME,
    title: PAGE_TITLE,
    kind: TARGET_KIND,
    strategy: "screen-cast",
    media: activePullUrl,
    awake: AWAKE_OPT ? "1" : "0",
  });
  if (PROFILE_OPT && PROFILE_OPT !== "auto") qsCast.set("profile", PROFILE_OPT);
  if (FORCE_HLS) qsCast.set("force_hls", "1");

  try {
    await refreshConfig();
    const headers = { "Content-Type": "application/x-www-form-urlencoded" };
    if (cfg.token) headers[TOKEN_HEADER] = cfg.token;
    const resp = await fetch(cfg.controlUrl + "/cast", {
      method: "POST",
      cache: "no-store",
      headers,
      body: qsCast.toString(),
    });
    const res = await resp.json().catch(() => null);
    if (res && res.ok) {
      castStartedAt = Date.now();
      await browser.runtime.sendMessage({
        action: "markScreenCastActive",
        sid: activeSid,
        targetTabId: TARGET_TAB_ID,
      }).catch(() => {});
      const outKind = TARGET_KIND === "cast" ? "Live HLS" : "Live Stream";
      setBadge("Live", "live");
      setStatus(`Casting live to ${TARGET_NAME} (${outKind}).`);
      if (wantExtPreview) await sendPlayInExtension(true);
      startHelperStatusPoll();
    } else {
      const errMsg = (res && (res.error || res.message || res.reason)) || "Cast failed";
      setBadge("Error", "err");
      setStatus(`Cast launch failed: ${errMsg}`);
      await stopCapture({ stopHelper: false, keepStatus: true });
    }
  } catch (e) {
    setBadge("Error", "err");
    setStatus(`Cannot reach helper daemon: ${e && e.message ? e.message : e}`);
    await stopCapture({ stopHelper: false, keepStatus: true });
  }
}

function startHelperStatusPoll() {
  stopHelperStatusPoll();
  pollTimer = setInterval(async () => {
    if (stopping || !activeSid) return;
    try {
      if (activeMode === "direct") {
        const rs = await browser.runtime.sendMessage({ action: "getScreenRelayStatus" });
        if (rs && rs.sid === activeSid) {
          uploadedBytes = rs.bytesSent || 0;
          uploadedChunks = rs.chunksSent || 0;
          $c("bytesVal").textContent = `${(uploadedBytes / (1024 * 1024)).toFixed(1)} MB (${uploadedChunks} chunks)`;
          if (rs.stopped) {
            await stopCapture({ stopHelper: false });
            return;
          }
        }
      }
      if (TARGET_TAB_ID) {
        const vst = await browser.runtime.sendMessage({
          action: "controlCaptureVideo",
          tabId: TARGET_TAB_ID,
          frameId: probeInfo.frameId || 0,
          op: "status",
        }).catch(() => null);
        if (vst && vst.ok) {
          const nowMs = Date.now();
          if (vst.playing && captureLastTickMs > 0) {
            captureActiveSec += Math.max(0, (nowMs - captureLastTickMs) / 1000);
          }
          captureLastTickMs = nowMs;
          if (vst.playing && vst.currentTime > 2 && uploadedChunks > 0) {
            await saveCapturedProgress(vst.currentTime, vst.duration || 0);
          }
          const expectedSec = captureBaseSec + captureActiveSec;
          const drift = vst.currentTime - expectedSec;
          if (vst.playing && Math.abs(drift) > 8 && Date.now() - lastDriftSeekAt > 12000) {
            lastDriftSeekAt = Date.now();
            setStatus(`Drift (${drift > 0 ? "+" : ""}${Math.round(drift)}s) — seeking back to ${formatClock(expectedSec)}…`);
            await browser.runtime.sendMessage({
              action: "controlCaptureVideo",
              tabId: TARGET_TAB_ID,
              frameId: probeInfo.frameId || 0,
              op: "seek",
              time: expectedSec,
            }).catch(() => null);
          }
          renderProgressUI(savedProgressSec, vst.currentTime, vst.paused);
          if (vst.ended) {
            setBadge("Completed");
            setStatus("Video ended — capture stopped.");
            await stopCapture({ stopHelper: true, keepStatus: true });
            return;
          }
          if (!vst.playing) {
            if (recorder && recorder.state === "recording") {
              try { recorder.pause(); } catch {}
            }
            if (vst.paused) {
              setBadge("Paused", "warn");
              setStatus("Video paused — capture paused.");
            } else {
              setBadge("Buffering…", "warn");
              setStatus("Video buffering — capture paused until playback resumes.");
            }
          } else {
            if (recorder && recorder.state === "paused") {
              try { recorder.resume(); } catch {}
              setBadge("Live", "live");
              setStatus(TARGET_DEVICE ? `Casting live to ${TARGET_NAME}.` : "Recording in background & playing in Extension.");
            }
          }
        }
      }
      if (TARGET_DEVICE) {
        const st = await apiJson("/status");
        if (st && st.ok && !st.casting && castStartedAt > 0 && Date.now() - castStartedAt > 12000) {
          setStatus("Playback ended on device.");
          await stopCapture({ stopHelper: false, keepStatus: true });
        }
      }
    } catch {}
  }, 1500);
}

function stopHelperStatusPoll() {
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
}

function setUiActive(isActive) {
  $c("extPlayBtn").hidden = isActive && wantExtPreview;
  $c("extPlayBtn").disabled = isActive && wantExtPreview;
  $c("extPlayBtn").textContent = isActive
    ? "📺 Show in Extension"
    : "▶ Play in Extension (Background)";
  $c("startBtn").hidden = isActive || !TARGET_DEVICE;
  $c("startBtn").disabled = isActive;
  $c("clearProgressBtn").hidden = isActive || !(savedProgressSec > 2);
  $c("clearProgressBtn").disabled = isActive;
  $c("surgicalCheck").disabled = isActive;
  $c("hideCursorCheck").disabled = isActive;
  const sel = $c("stratSelect");
  if (sel) sel.disabled = isActive;
  $c("stopBtn").hidden = !isActive;
}

async function stopCapture(opts = {}) {
  const { stopHelper = true, keepStatus = false } = opts;
  if (stopping) return;
  stopping = true;
  stopHelperStatusPoll();

  try {
    if (recorder && recorder.state !== "inactive") {
      try { recorder.stop(); } catch {}
    }
    recorder = null;
    if (activeStream) {
      for (const tr of activeStream.getTracks()) {
        try { tr.stop(); } catch {}
      }
      activeStream = null;
    }
    await browser.runtime.sendMessage({
      action: "stopScreenCast",
      sid: activeSid,
      targetTabId: TARGET_TAB_ID,
      stopHelper,
    }).catch(() => {});
  } finally {
    activeSid = "";
    activePullUrl = "";
    activeMode = "";
    castStartedAt = 0;
    castLaunchFired = false;
    stopping = false;
    setUiActive(false);
    renderProbeUI();
    if (!keepStatus) {
      setBadge("Stopped");
      setStatus("Capture stopped and page layout restored.");
    }
  }
}

async function startRecorderOnStream(stream, modeTag, surgicalOn) {
  activeStream = stream;
  activeMode = "display";
  const vTrack = stream.getVideoTracks()[0];
  const aTracks = stream.getAudioTracks();
  const vSettings = (vTrack && vTrack.getSettings && vTrack.getSettings()) || {};

  const capW = vSettings.width || 0;
  const capH = vSettings.height || 0;
  const capFps = Math.round(vSettings.frameRate || 30) || 30;
  const videoBoxW = surgicalOn ? (capW || probeInfo.vw || 0) : (probeInfo.rw || capW || 0);
  const videoBoxH = surgicalOn ? (capH || probeInfo.vh || 0) : (probeInfo.rh || capH || 0);
  const effH = surgicalOn
    ? Math.max(capH, (probeInfo.found && !probeInfo.drm && probeInfo.vh) || 0)
    : (videoBoxH || capH || 720);

  const capLabel = (capW && capH) ? `${capW}×${capH}` : "unknown size";
  const boxLabel = (!surgicalOn && probeInfo.rw > 0 && probeInfo.rh > 0)
    ? ` · Video ${probeInfo.rw}×${probeInfo.rh} (${probeInfo.rh}p)`
    : (surgicalOn && capH ? ` · Full-stage (${capH}p)` : "");
  $c("streamVal").textContent = `${capLabel} @ ${capFps}fps (${aTracks.length ? "Video+Audio" : "Video only"} · ${modeTag}${boxLabel})`;
  if (aTracks.length === 0) {
    setStatus("Captured Video only (no audio track). For audio, share a Chrome Tab with 'Share tab audio' checked or Entire Screen with 'Share system audio'.");
  }

  const mime = pickRecorderMime(aTracks.length > 0);
  const startRes = await apiJson("/screen/start", "POST", {
    title: PAGE_TITLE,
    width: capW,
    height: capH,
    fps: capFps,
    mimeType: mime,
  });

  if (!(startRes && startRes.ok && startRes.sid && startRes.pull_url)) {
    for (const tr of stream.getTracks()) try { tr.stop(); } catch {}
    if (surgicalOn && TARGET_TAB_ID) {
      await browser.runtime.sendMessage({
        action: "setSurgicalStage",
        tabId: TARGET_TAB_ID,
        frameId: probeInfo.frameId || 0,
        enable: false,
      }).catch(() => {});
    }
    setBadge("Error", "err");
    setStatus(`Helper refused screen session: ${(startRes && startRes.error) || "offline"}`);
    return false;
  }

  activeSid = startRes.sid;
  activePullUrl = startRes.pull_url;
  if (!savedSids.includes(activeSid)) savedSids.push(activeSid);
  captureBaseSec = savedProgressSec > 2 ? savedProgressSec : 0;
  captureActiveSec = 0;
  captureLastTickMs = Date.now();
  capWidth = capW;
  capHeight = capH;
  capVideoBoxW = videoBoxW;
  capVideoBoxH = videoBoxH;
  capSurgical = !!surgicalOn;
  await browser.runtime.sendMessage({
    action: "registerScreenSession",
    sid: activeSid,
    sids: savedSids.slice(),
    pullUrl: activePullUrl,
    pageUrl: PAGE_URL,
    title: PAGE_TITLE,
    width: capW,
    height: capH,
    videoBoxW,
    videoBoxH,
    surgical: !!surgicalOn,
    targetTabId: TARGET_TAB_ID,
  }).catch(() => {});
  setUiActive(true);
  setBadge("Buffering…", "warn");
  setStatus("Capturing initial media header…");

  if (vTrack) {
    vTrack.addEventListener("ended", () => {
      if (!stopping && activeSid) stopCapture({ stopHelper: true });
    });
  }

  const bps = targetBitrateForHeight(effH);
  try {
    recorder = new MediaRecorder(stream, { mimeType: mime, videoBitsPerSecond: bps });
  } catch {
    recorder = new MediaRecorder(stream);
  }

  const sidForRun = activeSid;
  recorder.ondataavailable = (ev) => {
    if (!ev.data || ev.data.size === 0 || stopping || activeSid !== sidForRun) return;
    uploadChain = uploadChain.then(async () => {
      if (stopping || activeSid !== sidForRun) return;
      await refreshConfig();
      const buf = await ev.data.arrayBuffer();
      const headers = { "Content-Type": "application/octet-stream" };
      if (cfg.token) headers[TOKEN_HEADER] = cfg.token;
      const r = await fetch(
        `${cfg.controlUrl}/screen/chunk?sid=${encodeURIComponent(sidForRun)}&seq=${uploadedChunks}`,
        { method: "POST", cache: "no-store", headers, body: buf }
      );
      if (r.status === 404 || r.status === 409) {
        stopCapture({ stopHelper: false });
        return;
      }
      uploadedChunks += 1;
      uploadedBytes += buf.byteLength;
      $c("bytesVal").textContent = `${(uploadedBytes / (1024 * 1024)).toFixed(1)} MB (${uploadedChunks} chunks)`;
      if (uploadedChunks === 1) {
        await triggerCastLaunch();
      }
    }).catch(() => {});
  };

  recorder.start(400);
  return true;
}

async function ensureTargetVideoPlaying() {
  if (!TARGET_TAB_ID || !probeInfo.found) return true;
  await loadSavedProgress();
  setStatus(savedProgressSec > 2
    ? `Resuming <video> at ${formatClock(savedProgressSec)}…`
    : "Starting <video> from 0:00…");
  const res = await browser.runtime.sendMessage({
    action: "controlCaptureVideo",
    tabId: TARGET_TAB_ID,
    frameId: probeInfo.frameId || 0,
    op: "play",
    startAt: savedProgressSec > 2 ? savedProgressSec : 0,
    muteTab: wantExtPreview || !TARGET_DEVICE,
  }).catch(() => null);
  if (!(res && res.playing)) {
    setBadge("Video Paused", "warn");
    const why = (res && res.error) ? ` (${res.error})` : " (paused/not ready)";
    setStatus(`Target <video> did not start playing${why}. Click Play on the video tab and retry.`);
    return false;
  }
  if (res.mutedAutoplay) {
    setStatus("Started muted (Chrome blocked unmuted autoplay — click video tab once for audio).");
  }
  return true;
}

async function startContainerTabCapture() {
  if (activeSid || !TARGET_TAB_ID) return false;
  stopping = false;
  uploadedBytes = 0;
  uploadedChunks = 0;
  castLaunchFired = false;
  castStartedAt = 0;

  if (!(await ensureTargetVideoPlaying())) {
    return false;
  }

  let surgicalOn = false;
  if ($c("surgicalCheck").checked && probeInfo.found) {
    setStatus("Isolating <video> in full-viewport container…");
    await browser.runtime.sendMessage({
      action: "setSurgicalStage",
      tabId: TARGET_TAB_ID,
      frameId: probeInfo.frameId || 0,
      enable: true,
      hideCursor: $c("hideCursorCheck").checked,
    }).catch(() => {});
    surgicalOn = true;
  }

  const res = await browser.runtime.sendMessage({
    action: "getTabCaptureStreamId",
    tabId: TARGET_TAB_ID,
  }).catch((e) => ({ ok: false, error: e && e.message ? e.message : "tabCapture failed" }));

  if (!(res && res.ok && res.streamId)) {
    if (surgicalOn) {
      await browser.runtime.sendMessage({
        action: "setSurgicalStage",
        tabId: TARGET_TAB_ID,
        frameId: probeInfo.frameId || 0,
        enable: false,
      }).catch(() => {});
    }
    setBadge("Failed", "err");
    const rawErr = (res && res.error) || "extension was not invoked on target tab";
    const hint = rawErr.includes("invoked")
      ? "Tab Capture needs a toolbar-icon click on the video tab first (side panel doesn't grant activeTab). Switch Method to 'Screen / Tab Picker' and click Play in Extension."
      : `Tab Capture failed: ${rawErr}`;
    setStatus(hint);
    return false;
  }

  const targetW = (probeInfo.vw > 0) ? Math.min(3840, probeInfo.vw) : 1280;
  const targetH = (probeInfo.vh > 0) ? Math.min(2160, probeInfo.vh) : 720;

  let stream = null;
  try {
    try {
      stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          mandatory: {
            chromeMediaSource: "tab",
            chromeMediaSourceId: res.streamId,
          },
        },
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
        audio: {
          mandatory: {
            chromeMediaSource: "tab",
            chromeMediaSourceId: res.streamId,
          },
        },
        video: {
          mandatory: {
            chromeMediaSource: "tab",
            chromeMediaSourceId: res.streamId,
            maxWidth: targetW,
            maxHeight: targetH,
            maxFrameRate: 30,
          },
        },
      });
    }
  } catch (e) {
    if (surgicalOn) {
      await browser.runtime.sendMessage({
        action: "setSurgicalStage",
        tabId: TARGET_TAB_ID,
        frameId: probeInfo.frameId || 0,
        enable: false,
      }).catch(() => {});
    }
    setBadge("Failed", "err");
    setStatus(`Tab Capture getUserMedia failed: ${(e && e.message) || e}`);
    return false;
  }

  return startRecorderOnStream(stream, "Tab Capture", surgicalOn);
}

async function startDisplayMediaCapture() {
  if (activeSid) return;
  stopping = false;
  uploadedBytes = 0;
  uploadedChunks = 0;
  castLaunchFired = false;
  castStartedAt = 0;

  const idealW = (probeInfo.vw > 0) ? Math.max(1280, Math.min(3840, probeInfo.vw)) : 1920;
  const idealH = (probeInfo.vh > 0) ? Math.max(720, Math.min(2160, probeInfo.vh)) : 1080;

  let stream = null;
  try {
    stream = await navigator.mediaDevices.getDisplayMedia({
      video: { width: { ideal: idealW }, height: { ideal: idealH }, frameRate: { ideal: 30, max: 60 } },
      audio: {
        echoCancellation: false,
        noiseSuppression: false,
        autoGainControl: false,
        suppressLocalAudioPlayback: false,
      },
      systemAudio: "include",
    });
  } catch (e1) {
    try {
      stream = await navigator.mediaDevices.getDisplayMedia({ video: true, audio: true, systemAudio: "include" });
    } catch (e2) {
      setBadge("Cancelled");
      setStatus(`Screen share cancelled or blocked (${e2 && e2.message ? e2.message : e1}).`);
      return;
    }
  }

  if (TARGET_TAB_ID && probeInfo.found) {
    if (!(await ensureTargetVideoPlaying())) {
      for (const tr of stream.getTracks()) try { tr.stop(); } catch {}
      return;
    }
  }

  let surgicalOn = false;
  if (TARGET_TAB_ID && $c("surgicalCheck").checked && probeInfo.found) {
    setStatus("Applying surgical full-viewport stage to target video…");
    await browser.runtime.sendMessage({
      action: "setSurgicalStage",
      tabId: TARGET_TAB_ID,
      frameId: probeInfo.frameId || 0,
      enable: true,
      hideCursor: $c("hideCursorCheck").checked,
    }).catch(() => {});
    surgicalOn = true;
  }

  await startRecorderOnStream(stream, "Screen Share", surgicalOn);
}

async function startDirectCapture() {
  if (activeSid || !TARGET_TAB_ID || !probeInfo.found || probeInfo.drm) {
    setBadge("Blocked", "err");
    setStatus(probeInfo.drm
      ? "Direct <video> blocked by DRM. Pick Tab Capture or Screen Share."
      : "Direct <video> unavailable for this tab.");
    return false;
  }
  stopping = false;
  uploadedBytes = 0;
  uploadedChunks = 0;
  castLaunchFired = false;
  castStartedAt = 0;

  if (!(await ensureTargetVideoPlaying())) {
    return false;
  }

  const w = probeInfo.vw || 1280;
  const h = probeInfo.vh || 720;
  const fps = 30;
  const mime = pickRecorderMime(probeInfo.hasAudio !== false);

  setBadge("Probing…", "warn");
  setStatus(`Starting direct capture on <video> (${w}×${h})…`);

  const startRes = await apiJson("/screen/start", "POST", {
    title: PAGE_TITLE,
    width: w,
    height: h,
    fps,
    mimeType: mime,
  });
  if (!(startRes && startRes.ok && startRes.sid && startRes.pull_url)) {
    setBadge("Error", "err");
    setStatus(`Helper offline or refused session: ${(startRes && startRes.error) || "offline"}`);
    return false;
  }

  activeSid = startRes.sid;
  activePullUrl = startRes.pull_url;
  if (!savedSids.includes(activeSid)) savedSids.push(activeSid);
  activeMode = "direct";
  captureBaseSec = savedProgressSec > 2 ? savedProgressSec : 0;
  captureActiveSec = 0;
  captureLastTickMs = Date.now();
  capWidth = w;
  capHeight = h;
  await browser.runtime.sendMessage({
    action: "registerScreenSession",
    sid: activeSid,
    sids: savedSids.slice(),
    pullUrl: activePullUrl,
    pageUrl: PAGE_URL,
    title: PAGE_TITLE,
    width: w,
    height: h,
    targetTabId: TARGET_TAB_ID,
  }).catch(() => {});

  const capRes = await browser.runtime.sendMessage({
    action: "startDirectCapture",
    tabId: TARGET_TAB_ID,
    frameId: probeInfo.frameId || 0,
    sid: activeSid,
    mimeType: mime,
    fps,
  }).catch((e) => ({ ok: false, error: e && e.message ? e.message : "script error" }));

  if (!(capRes && capRes.ok)) {
    await apiJson("/screen/stop", "POST", { sid: activeSid, reason: "direct-failed" }).catch(() => {});
    activeSid = "";
    activePullUrl = "";
    activeMode = "";
    setBadge("Failed", "err");
    const why = (capRes && capRes.reason === "tainted")
      ? "Direct <video> blocked: cross-origin media without CORS. Pick Tab Capture or Screen Share."
      : `Direct <video> failed (${(capRes && (capRes.reason || capRes.error)) || "blocked"}). Pick Tab Capture or Screen Share.`;
    setStatus(why);
    return false;
  }

  setUiActive(true);
  $c("streamVal").textContent = `${capRes.vw || w}×${capRes.vh || h} @ ${fps}fps (Direct <video>)`;
  setBadge("Buffering…", "warn");
  setStatus("Waiting for first direct media chunk…");
  startHelperStatusPoll();

  // Wait up to 3.5s for Chunk #0 before calling /cast so ffmpeg starts immediately.
  const t0 = Date.now();
  while (Date.now() - t0 < 3500 && !stopping && activeSid) {
    const rs = await browser.runtime.sendMessage({ action: "getScreenRelayStatus" }).catch(() => null);
    if (rs && rs.sid === activeSid && rs.chunksSent > 0) {
      await triggerCastLaunch();
      return true;
    }
    await new Promise((r) => setTimeout(r, 150));
  }

  if (!stopping && activeSid && !castLaunchFired) {
    await triggerCastLaunch();
  }
  return true;
}

async function runSelectedStrategy() {
  const strat = selectedStrategy();
  if (strat === "direct") return startDirectCapture();
  if (strat === "tab") return startContainerTabCapture();
  return startDisplayMediaCapture();
}

async function playInExtensionFromCapture() {
  wantExtPreview = true;
  if (activeSid && activePullUrl) {
    await sendPlayInExtension(true);
    setStatus("Playing in Extension (capture running in background).");
    return;
  }
  await runSelectedStrategy();
}

$c("startBtn").addEventListener("click", runSelectedStrategy);
$c("extPlayBtn").addEventListener("click", playInExtensionFromCapture);
$c("clearProgressBtn").addEventListener("click", clearSavedProgress);
$c("stopBtn").addEventListener("click", () => stopCapture({ stopHelper: true }));

(async () => {
  const originEl = $c("siteOriginTxt");
  if (originEl && PAGE_URL) {
    try { originEl.textContent = new URL(PAGE_URL).origin; } catch {}
  }
  await refreshConfig();
  await loadSavedProgress();
  await refreshProbe();
  startVideoTimePoll();
})();
