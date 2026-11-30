// Streaming LAN Cast options: store the per-install token and verify it against the helper.
// CONTROL / TOKEN_HEADER come from constants.js (loaded first in options.html).
const $ = (id) => document.getElementById(id);

const DEFAULT_PREF_ORDER_STR = "6K, 5K, 4K, 1440p, 1080p, 720p, 8K, 480p, 360p, 240p";
const PRESET_VR = "6K, 5K, 4K, 1440p, 1080p, 720p, 8K, 480p, 360p, 240p";
const PRESET_MAX = "8K, 6K, 5K, 4K, 1440p, 1080p, 720p, 480p, 360p, 240p";
const PRESET_1080 = "1080p, 720p, 1440p, 4K, 480p, 6K, 5K, 8K, 360p, 240p";

function renderSiteQualTable(sites) {
  const table = $("siteQualTable");
  if (!table) return;
  table.replaceChildren();
  const keys = Object.keys(sites || {});
  if (!keys.length) {
    const empty = document.createElement("div");
    empty.className = "muted";
    empty.style.fontSize = "11px";
    empty.textContent = "No site-specific rules added yet. All sites follow the global priority.";
    table.appendChild(empty);
    return;
  }
  for (const domain of keys) {
    const row = document.createElement("div");
    row.className = "trow";
    row.style.cssText = "padding:4px 6px; background:var(--card); border:1px solid var(--border); border-radius:6px; font-size:12px;";

    const domEl = document.createElement("strong");
    domEl.style.flex = "1";
    domEl.textContent = domain;

    const prefEl = document.createElement("span");
    prefEl.className = "muted";
    prefEl.style.flex = "2";
    prefEl.style.overflow = "hidden";
    prefEl.style.textOverflow = "ellipsis";
    prefEl.style.whiteSpace = "nowrap";
    prefEl.textContent = sites[domain];

    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "ghost";
    delBtn.style.cssText = "padding:2px 8px; font-size:11px; cursor:pointer;";
    delBtn.textContent = "Remove";
    delBtn.addEventListener("click", async () => {
      const { qualityPrefSites } = await browser.storage.local.get("qualityPrefSites");
      const updated = { ...(qualityPrefSites || {}) };
      delete updated[domain];
      await browser.storage.local.set({ qualityPrefSites: updated });
      renderSiteQualTable(updated);
    });

    row.appendChild(domEl);
    row.appendChild(prefEl);
    row.appendChild(delBtn);
    table.appendChild(row);
  }
}

async function load() {
  const st = await browser.storage.local.get([
    "token", "castMeta", "castOthers", "castAwake",
    "deviceProfile", "forceHls", "defaultAppendMode", "deliveryStrategy", "logLevel", "libFilterDur",
    "qualityPrefGlobal", "qualityPrefSites"
  ]);
  $("token").value = st.token || "";
  $("castMeta").checked = !!st.castMeta;
  $("castOthers").checked = !!st.castOthers;
  $("castAwake").checked = st.castAwake !== false;    // on until turned off here
  loadAutoUpdate();
  if ($("qualityPrefGlobal")) $("qualityPrefGlobal").value = st.qualityPrefGlobal || DEFAULT_PREF_ORDER_STR;
  renderSiteQualTable(st.qualityPrefSites || {});
  $("deviceProfile").value = st.deviceProfile || "auto";
  $("forceHls").checked = !!st.forceHls;
  $("defaultAppendMode").checked = !!st.defaultAppendMode;
  if ($("libFilterDur")) $("libFilterDur").value = String(st.libFilterDur !== undefined ? st.libFilterDur : "0");
  $("deliveryStrategy").value = st.deliveryStrategy || "auto";
  $("logLevel").value = (st.logLevel || "INFO").toUpperCase();

  // If token is known, sync live profile list and log level from helper
  const tok = $("token").value.trim();
  if (tok) {
    try {
      const [cfgRes, profRes, stratRes] = await Promise.all([
        fetch(CONTROL + "/logs/config", { cache: "no-store", headers: { [TOKEN_HEADER]: tok } })
          .then(r => r.ok ? r.json() : null).catch(() => null),
        fetch(CONTROL + "/profiles", { cache: "no-store", headers: { [TOKEN_HEADER]: tok } })
          .then(r => r.ok ? r.json() : null).catch(() => null),
        fetch(CONTROL + "/strategies", { cache: "no-store", headers: { [TOKEN_HEADER]: tok } })
          .then(r => r.ok ? r.json() : null).catch(() => null)
      ]);
      if (cfgRes && cfgRes.ok && cfgRes.level) {
        $("logLevel").value = cfgRes.level.toUpperCase();
        browser.storage.local.set({ logLevel: cfgRes.level.toUpperCase() });
      }
      if (profRes && profRes.ok && Array.isArray(profRes.profiles)) {
        const currentVals = new Set(Array.from($("deviceProfile").options).map(o => o.value));
        for (const name of profRes.profiles) {
          if (!currentVals.has(name)) {
            const opt = document.createElement("option");
            opt.value = name;
            opt.textContent = name;
            $("deviceProfile").appendChild(opt);
          }
        }
        if (st.deviceProfile) $("deviceProfile").value = st.deviceProfile;
      }
      if (stratRes && stratRes.ok && Array.isArray(stratRes.strategies)) {
        const currentVals = new Set(Array.from($("deliveryStrategy").options).map(o => o.value));
        for (const s of stratRes.strategies) {
          if (!currentVals.has(s.id)) {
            const opt = document.createElement("option");
            opt.value = s.id;
            opt.textContent = s.name;
            $("deliveryStrategy").appendChild(opt);
          }
        }
        if (st.deliveryStrategy) $("deliveryStrategy").value = st.deliveryStrategy;
      }
    } catch {}
  }
}

// The update setting lives in the helper, which acts on it without the extension: the box shows
// what the helper reports, and a change is sent to it (and kept here, so the popup can resend it
// to a helper that was not running when it changed). It starts off, and until it is answered the
// token step asks about it.
const AUTO_OFF_MSG = { env: "optAutoUpdOffEnv", source: "optAutoUpdOffSource",
                       readonly: "optAutoUpdOffReadonly", platform: "optAutoUpdOffPlatform" };
async function loadAutoUpdate() {
  const st = await browser.storage.local.get(["token", "autoUpdate"]);
  $("autoUpdate").checked = st.autoUpdate === true;
  $("updAsk").hidden = typeof st.autoUpdate === "boolean";
  try {
    const r = await fetch(CONTROL + "/ping", { cache: "no-store", headers: { [TOKEN_HEADER]: st.token || "" } });
    if (!r.ok) return;
    const ping = await r.json();
    if (typeof st.autoUpdate !== "boolean" && typeof ping.auto_update === "boolean") $("autoUpdate").checked = ping.auto_update;
    const why = ping.auto_update_off && AUTO_OFF_MSG[ping.auto_update_off];
    $("autoUpdOff").textContent = why ? (browser.i18n.getMessage(why) || "") : "";
    $("autoUpdOff").hidden = !why;
  } catch {}
}
async function saveAutoUpdate() {
  const on = $("autoUpdate").checked;
  await browser.storage.local.set({ autoUpdate: on });
  const { token } = await browser.storage.local.get("token");
  try {
    await fetch(CONTROL + "/settings", {
      method: "POST", cache: "no-store", body: "auto_update=" + (on ? "1" : "0"),
      headers: { [TOKEN_HEADER]: token || "", "Content-Type": "application/x-www-form-urlencoded" },
    });
  } catch {}
}
$("autoUpdate").addEventListener("change", saveAutoUpdate);
for (const [id, on] of [["updYes", true], ["updNo", false]]) {
  $(id).addEventListener("click", () => {
    $("autoUpdate").checked = on;
    $("updAsk").hidden = true;
    saveAutoUpdate();
  });
}
// Both are off until turned on here: a cast shows nothing about itself to the other devices on
// the network and takes no commands from them.
for (const id of ["castMeta", "castOthers", "castAwake"]) {
  $(id).addEventListener("change", () => browser.storage.local.set({ [id]: $(id).checked }));
}
$("deviceProfile").addEventListener("change", () => {
  browser.storage.local.set({ deviceProfile: $("deviceProfile").value });
});
$("forceHls").addEventListener("change", () => {
  browser.storage.local.set({ forceHls: $("forceHls").checked });
});
$("defaultAppendMode").addEventListener("change", () => {
  browser.storage.local.set({ defaultAppendMode: $("defaultAppendMode").checked });
});
$("qualityPrefGlobal")?.addEventListener("change", () => {
  browser.storage.local.set({ qualityPrefGlobal: $("qualityPrefGlobal").value.trim() });
});
$("qualPresetVr")?.addEventListener("click", () => {
  $("qualityPrefGlobal").value = PRESET_VR;
  browser.storage.local.set({ qualityPrefGlobal: PRESET_VR });
});
$("qualPresetMax")?.addEventListener("click", () => {
  $("qualityPrefGlobal").value = PRESET_MAX;
  browser.storage.local.set({ qualityPrefGlobal: PRESET_MAX });
});
$("qualPreset1080")?.addEventListener("click", () => {
  $("qualityPrefGlobal").value = PRESET_1080;
  browser.storage.local.set({ qualityPrefGlobal: PRESET_1080 });
});
$("addSiteQualBtn")?.addEventListener("click", async () => {
  const dom = ($("newSiteDomain").value || "").trim().toLowerCase().replace(/^https?:\/\//, "").replace(/^www\./, "").split("/")[0];
  const pref = ($("newSitePref").value || "").trim();
  if (!dom) return;
  const { qualityPrefSites } = await browser.storage.local.get("qualityPrefSites");
  const updated = { ...(qualityPrefSites || {}), [dom]: pref || DEFAULT_PREF_ORDER_STR };
  await browser.storage.local.set({ qualityPrefSites: updated });
  $("newSiteDomain").value = "";
  $("newSitePref").value = "";
  renderSiteQualTable(updated);
});
$("libFilterDur")?.addEventListener("change", () => {
  browser.storage.local.set({ libFilterDur: parseInt($("libFilterDur").value, 10) || 0 });
});
$("deliveryStrategy").addEventListener("change", () => {
  browser.storage.local.set({ deliveryStrategy: $("deliveryStrategy").value });
});
$("logLevel").addEventListener("change", async () => {
  const lvl = $("logLevel").value;
  await browser.storage.local.set({ logLevel: lvl });
  const tok = $("token").value.trim();
  const ls = $("levelSaved");
  if (!tok) return;
  try {
    const r = await fetch(CONTROL + "/logs/config", {
      method: "POST",
      headers: { [TOKEN_HEADER]: tok, "Content-Type": "application/json" },
      body: JSON.stringify({ level: lvl }),
    });
    if (r.ok) {
      ls.textContent = "Helper log level set to " + lvl + " ✓";
      ls.classList.add("on");
      setTimeout(() => ls.classList.remove("on"), 2400);
    }
  } catch {}
});

async function fetchLogs() {
  const tok = $("token").value.trim();
  const src = $("logSource").value || "memory";
  const stEl = $("logStatus");
  const outEl = $("logOutput");
  const clrBtn = $("clearLogs");

  if (!tok) {
    stEl.textContent = browser.i18n.getMessage("needTokenHint") || "Token not set up.";
    return;
  }
  stEl.textContent = browser.i18n.getMessage("logsFetching") || "Fetching logs...";
  try {
    const r = await fetch(CONTROL + `/logs/tail?lines=100&source=${encodeURIComponent(src)}`, {
      cache: "no-store",
      headers: { [TOKEN_HEADER]: tok },
    });
    if (!r.ok) {
      stEl.textContent = browser.i18n.getMessage("logsFailed") || "Failed to fetch logs.";
      return;
    }
    const data = await r.json();
    const lines = (data && data.lines) || [];
    if (!lines.length) {
      outEl.textContent = "";
      outEl.style.display = "none";
      clrBtn.style.display = "none";
      stEl.textContent = browser.i18n.getMessage("logsNoOutput") || "No log entries found.";
    } else {
      outEl.textContent = lines.join("\n");
      outEl.style.display = "block";
      clrBtn.style.display = "inline-block";
      stEl.textContent = `${lines.length} lines loaded (${data.source || src})`;
      outEl.scrollTop = outEl.scrollHeight;
    }
  } catch (e) {
    stEl.textContent = browser.i18n.getMessage("logsFailed") || "Failed to fetch logs.";
  }
}

function clearLogs() {
  $("logOutput").textContent = "";
  $("logOutput").style.display = "none";
  $("clearLogs").style.display = "none";
  $("logStatus").textContent = "";
}

async function save() {
  const tok = $("token").value.trim();
  let ok = false, rejected = false;
  try {
    const r = await fetch(CONTROL + "/ping", { cache: "no-store", headers: { [TOKEN_HEADER]: tok } });
    ok = r.ok;
    rejected = (r.status === 401 || r.status === 403);
  } catch { ok = false; }
  // Don't clobber a working stored token with one the helper explicitly REJECTED. A network
  // error (helper offline) still saves, so first-time setup works before the helper is running.
  // SECURITY: keep this in storage.local (per-device, origin-isolated). NEVER storage.sync,
  // which would upload the per-install secret to the browser vendor's servers and off-device.
  if (!rejected) await browser.storage.local.set({ token: tok });
  const s = $("saved");
  s.textContent = ok ? (browser.i18n.getMessage("saved") || "Saved ✓")
                : rejected ? (browser.i18n.getMessage("savedRejected") || "Token rejected, not saved")
                : (browser.i18n.getMessage("savedNoConn") || "Saved (helper not reachable)");
  s.style.color = ok ? "#16a34a" : "#dc2626";
  s.classList.add("on");
  setTimeout(() => s.classList.remove("on"), 2600);
}

// fill the token field from the clipboard (the token is long and opaque, so a one-click paste helps)
async function pasteToken() {
  try {
    const t = (await navigator.clipboard.readText()).trim();
    if (t) $("token").value = t;
  } catch (e) {
    // clipboard read blocked (older browser / missing permission) -> the user can still Ctrl+V
  }
  $("token").focus();
}

// match the OS color scheme for native form controls
document.documentElement.style.colorScheme =
  matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";

localize();
load();
$("save").addEventListener("click", save);
$("paste").addEventListener("click", pasteToken);
$("fetchLogs").addEventListener("click", fetchLogs);
$("clearLogs").addEventListener("click", clearLogs);
$("token").addEventListener("keydown", (e) => { if (e.key === "Enter") save(); });
