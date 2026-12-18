// Native MediaSource (MSE) preview controller & planner client for bounded VOD playback.
// Loaded before popup.js in popup.html; also exports helpers for Node unit testing.

(function (root) {
  "use strict";

  const MSE_CODEC_PROBES = [
    'video/mp4; codecs="avc1.640028"',
    'video/mp4; codecs="avc1.4d401f"',
    'video/mp4; codecs="av01.0.08M.08"',
    'video/mp4; codecs="hvc1.1.6.L120.90"',
    'video/mp4; codecs="vp09.00.41.08"',
    'audio/mp4; codecs="mp4a.40.2"',
    'audio/mp4; codecs="mp4a.40.5"',
    'audio/mp4; codecs="opus"',
    'video/webm; codecs="vp9,opus"',
  ];

  function probeSupportedMseCodecs(MediaSourceCtor = globalThis.MediaSource) {
    if (!MediaSourceCtor || typeof MediaSourceCtor.isTypeSupported !== "function") {
      return [];
    }
    const out = [];
    for (const mime of MSE_CODEC_PROBES) {
      try {
        if (MediaSourceCtor.isTypeSupported(mime)) out.push(mime);
      } catch {}
    }
    return out;
  }

  function findSegmentIndex(segments, targetSec) {
    if (!Array.isArray(segments) || segments.length === 0) return 0;
    const t = Math.max(0, Number(targetSec) || 0);
    let lo = 0;
    let hi = segments.length - 1;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      const start = Number(segments[mid][0]) || 0;
      if (start <= t) lo = mid;
      else hi = mid - 1;
    }
    return lo;
  }

  function isSegmentBuffered(sb, seg) {
    if (!sb || !sb.buffered || !seg) return false;
    const start = Number(seg[0]) || 0;
    const dur = Math.max(0.05, Number(seg[1]) || 0);
    const tol = Math.min(0.25, dur * 0.25);
    const needStart = start + tol;
    const needEnd = start + Math.max(tol + 0.01, dur - tol);
    const br = sb.buffered;
    for (let i = 0; i < br.length; i++) {
      if (br.start(i) <= needStart && br.end(i) >= needEnd) return true;
    }
    return false;
  }

  function waitNotUpdating(sb) {
    if (!sb || !sb.updating) return Promise.resolve();
    return new Promise((resolve) => {
      const done = () => {
        sb.removeEventListener("updateend", done);
        sb.removeEventListener("error", done);
        sb.removeEventListener("abort", done);
        resolve();
      };
      sb.addEventListener("updateend", done, { once: true });
      sb.addEventListener("error", done, { once: true });
      sb.addEventListener("abort", done, { once: true });
    });
  }

  async function planPreviewStream(controlBase, token, payload, fetchFn = globalThis.fetch) {
    const hdrs = { "Content-Type": "application/json" };
    if (token) hdrs["X-LanCast-Token"] = token;
    const resp = await fetchFn(`${controlBase}/preview/plan`, {
      method: "POST",
      headers: hdrs,
      body: JSON.stringify(payload || {}),
      cache: "no-store",
    });
    let data = null;
    try {
      data = await resp.json();
    } catch {}
    if (!resp.ok || !data || !data.ok) {
      const reason = (data && data.reason) || resp.headers.get("X-Slc-Reason") || "";
      const message = (data && data.error) || resp.headers.get("X-Slc-Error") || `HTTP ${resp.status}`;
      const err = new Error(message);
      err.status = resp.status;
      err.reason = reason;
      throw err;
    }
    return data;
  }

  async function closePreviewOnServer(controlBase, sid, token, fetchFn = globalThis.fetch) {
    if (!sid || !controlBase) return;
    try {
      const hdrs = {};
      if (token) hdrs["X-LanCast-Token"] = token;
      await fetchFn(`${controlBase}/preview/${encodeURIComponent(sid)}/close`, {
        method: "POST",
        headers: hdrs,
      });
    } catch {}
  }

  function buildControlUrl(controlBase, path, token) {
    if (!path) return "";
    const raw = path.startsWith("http") ? path : `${controlBase}${path}`;
    if (!token || raw.includes("token=")) return raw;
    return `${raw}${raw.includes("?") ? "&" : "?"}token=${encodeURIComponent(token)}`;
  }

  function attachMsePreview(vid, plan, controlBase, token, opts = {}) {
    const MediaSourceCtor = opts.MediaSourceCtor || globalThis.MediaSource;
    const fetchFn = opts.fetchFn || globalThis.fetch;
    const URLApi = opts.URLApi || globalThis.URL;
    const LOOKAHEAD_S = Number(opts.lookaheadS) > 0 ? Number(opts.lookaheadS) : 25;
    const BACK_KEEP_S = 30;
    const startAt = Math.max(0, Number(opts.startAt) || 0);

    if (!MediaSourceCtor) {
      throw new Error("MediaSource API unavailable in this browser");
    }

    const ms = new MediaSourceCtor();
    const objectUrl = URLApi.createObjectURL(ms);
    let closed = false;
    let gen = 0;
    let abortCtrl = new AbortController();
    let initialSeekDone = startAt <= 0;

    const trackStates = (plan.tracks || []).map((tr) => ({
      spec: tr,
      sb: null,
      curInitId: null,
      initCache: new Map(),
      opChain: Promise.resolve(),
      nextSegIdx: findSegmentIndex(tr.segments || [], startAt),
      feedingGen: -1,
      done: false,
    }));

    const hdrs = token ? { "X-LanCast-Token": token } : {};

    const runSbOp = (ts, fn) => {
      ts.opChain = ts.opChain.then(async () => {
        if (closed || !ts.sb || ms.readyState === "closed") return;
        await waitNotUpdating(ts.sb);
        if (closed || !ts.sb || ms.readyState === "closed") return;
        await fn(ts.sb);
        await waitNotUpdating(ts.sb);
      });
      return ts.opChain;
    };

    const appendWithQuotaRetry = async (ts, sb, bytes) => {
      try {
        sb.appendBuffer(bytes);
        await waitNotUpdating(sb);
      } catch (err) {
        if (!err || err.name !== "QuotaExceededError" || ms.readyState !== "open") throw err;
        const curT = Number(vid.currentTime) || 0;
        try {
          if (curT > 10) {
            sb.remove(0, curT - 5);
            await waitNotUpdating(sb);
          }
          if (sb.buffered && sb.buffered.length > 0) {
            const bEnd = sb.buffered.end(sb.buffered.length - 1);
            if (bEnd > curT + 45) {
              sb.remove(curT + 40, bEnd + 1);
              await waitNotUpdating(sb);
            }
          }
        } catch {}
        sb.appendBuffer(bytes);
        await waitNotUpdating(sb);
      }
    };

    const ensureInit = async (ts, initId, curGen, signal) => {
      if (ts.curInitId === initId) return;
      let initBuf = ts.initCache.get(initId);
      if (!initBuf) {
        const initPath = (ts.spec.init_urls && ts.spec.init_urls[initId]) || "";
        if (!initPath) throw new Error(`Missing init URL for track ${ts.spec.id} init ${initId}`);
        const resp = await fetchFn(buildControlUrl(controlBase, initPath, token), {
          headers: hdrs,
          signal,
          cache: "no-store",
        });
        if (!resp.ok) throw new Error(`Init fetch HTTP ${resp.status}`);
        initBuf = await resp.arrayBuffer();
        ts.initCache.set(initId, initBuf);
      }
      if (closed || curGen !== gen) return;
      await runSbOp(ts, async (sb) => {
        if (closed || curGen !== gen) return;
        await appendWithQuotaRetry(ts, sb, initBuf);
        const targetOffset = (ts.spec.init_offsets && ts.spec.init_offsets[initId] != null)
          ? Number(ts.spec.init_offsets[initId])
          : 0;
        if (Number.isFinite(targetOffset) && Math.abs((sb.timestampOffset || 0) - targetOffset) > 0.001) {
          sb.timestampOffset = targetOffset;
        }
        ts.curInitId = initId;
      });
    };

    const checkEndOfStream = () => {
      if (closed || ms.readyState !== "open") return;
      if (trackStates.length > 0 && trackStates.every((ts) => ts.done && (!ts.sb || !ts.sb.updating))) {
        try { ms.endOfStream(); } catch {}
      }
    };

    const pumpTrack = async (ts, curGen) => {
      if (closed || curGen !== gen || ts.feedingGen === curGen || !ts.sb) return;
      ts.feedingGen = curGen;
      try {
        const segs = ts.spec.segments || [];
        while (!closed && curGen === gen) {
          if (ts.nextSegIdx >= segs.length) {
            ts.done = true;
            checkEndOfStream();
            break;
          }
          const curTime = !initialSeekDone ? startAt : (Number(vid.currentTime) || 0);
          const seg = segs[ts.nextSegIdx];
          const segStart = Number(seg[0]) || 0;
          const minTargetIdx = findSegmentIndex(segs, curTime) + 2;
          if (segStart > curTime + LOOKAHEAD_S && ts.nextSegIdx >= minTargetIdx) {
            break;
          }
          if (isSegmentBuffered(ts.sb, seg)) {
            ts.nextSegIdx += 1;
            continue;
          }

          const initId = String(seg[2] != null ? seg[2] : "0");
          const signal = abortCtrl.signal;
          await ensureInit(ts, initId, curGen, signal);
          if (closed || curGen !== gen) break;

          const segUrl = String(ts.spec.seg_url_template || "").replace("{index}", String(ts.nextSegIdx));
          const resp = await fetchFn(buildControlUrl(controlBase, segUrl, token), {
            headers: hdrs,
            signal,
            cache: "no-store",
          });
          if (!resp.ok) throw new Error(`Segment ${ts.nextSegIdx} HTTP ${resp.status}`);
          const segBuf = await resp.arrayBuffer();
          if (closed || curGen !== gen) break;

          await runSbOp(ts, async (sb) => {
            if (closed || curGen !== gen) return;
            await appendWithQuotaRetry(ts, sb, segBuf);
          });

          if (!initialSeekDone && vid.readyState >= 1) {
            initialSeekDone = true;
            try { vid.currentTime = startAt; } catch {}
          }
          ts.nextSegIdx += 1;
        }
      } catch (err) {
        if (err && err.name === "AbortError") return;
        if (!closed && typeof opts.onError === "function") opts.onError(err);
      } finally {
        if (ts.feedingGen === curGen) ts.feedingGen = -1;
      }
    };

    const pumpAll = (curGen = gen) => {
      for (const ts of trackStates) {
        pumpTrack(ts, curGen);
      }
    };

    const evictOldBuffers = () => {
      if (closed || ms.readyState !== "open") return;
      const curT = Number(vid.currentTime) || 0;
      if (curT <= BACK_KEEP_S + 10) return;
      const cut = curT - BACK_KEEP_S;
      for (const ts of trackStates) {
        if (!ts.sb || !ts.sb.buffered || ts.sb.buffered.length === 0) continue;
        if (ts.sb.buffered.start(0) < cut - 5) {
          runSbOp(ts, async (sb) => {
            if (sb.buffered && sb.buffered.length > 0 && sb.buffered.start(0) < cut - 5) {
              try { sb.remove(0, cut); } catch {}
            }
          });
        }
      }
    };

    const onLoadedMetadata = () => {
      if (closed) return;
      if (!initialSeekDone && startAt > 0) {
        initialSeekDone = true;
        try { vid.currentTime = startAt; } catch {}
      }
      if (typeof opts.onReady === "function") opts.onReady();
    };

    const onTimeUpdate = () => {
      if (closed) return;
      evictOldBuffers();
      pumpAll(gen);
    };

    const onSeeking = () => {
      if (closed) return;
      const curGen = ++gen;
      try { abortCtrl.abort(); } catch {}
      abortCtrl = new AbortController();
      const targetT = Number(vid.currentTime) || 0;
      for (const ts of trackStates) {
        ts.done = false;
        ts.nextSegIdx = findSegmentIndex(ts.spec.segments || [], targetT);
        if (ts.sb && ts.sb.updating && ms.readyState === "open") {
          try { ts.sb.abort(); } catch {}
        }
      }
      pumpAll(curGen);
    };

    const onSourceOpen = () => {
      if (closed) return;
      try {
        for (const ts of trackStates) {
          if (!ts.sb) {
            ts.sb = ms.addSourceBuffer(ts.spec.mime);
          }
        }
        if (Number.isFinite(plan.duration) && plan.duration > 0) {
          ms.duration = Number(plan.duration);
        }
      } catch (err) {
        if (typeof opts.onError === "function") opts.onError(err);
        return;
      }
      pumpAll(gen);
    };

    ms.addEventListener("sourceopen", onSourceOpen, { once: true });
    vid.addEventListener("loadedmetadata", onLoadedMetadata);
    vid.addEventListener("timeupdate", onTimeUpdate);
    vid.addEventListener("seeking", onSeeking);
    vid.src = objectUrl;

    return {
      sid: plan.sid,
      objectUrl,
      mediaSource: ms,
      destroy(notifyServer = true) {
        if (closed) return;
        closed = true;
        gen += 1;
        try { abortCtrl.abort(); } catch {}
        vid.removeEventListener("loadedmetadata", onLoadedMetadata);
        vid.removeEventListener("timeupdate", onTimeUpdate);
        vid.removeEventListener("seeking", onSeeking);
        try { ms.removeEventListener("sourceopen", onSourceOpen); } catch {}
        for (const ts of trackStates) {
          if (ts.sb && ts.sb.updating && ms.readyState === "open") {
            try { ts.sb.abort(); } catch {}
          }
          ts.initCache.clear();
        }
        if (ms.readyState === "open") {
          try { ms.endOfStream(); } catch {}
        }
        try { URLApi.revokeObjectURL(objectUrl); } catch {}
        if (notifyServer && plan.sid) {
          closePreviewOnServer(controlBase, plan.sid, token, fetchFn);
        }
      },
    };
  }

  const api = {
    probeSupportedMseCodecs,
    findSegmentIndex,
    isSegmentBuffered,
    planPreviewStream,
    closePreviewOnServer,
    attachMsePreview,
  };

  root.SlcMsePlayer = api;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : this);
