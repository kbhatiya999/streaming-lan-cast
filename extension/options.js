// Streaming LAN Cast options: store the per-install token and verify it against the helper.
// CONTROL / TOKEN_HEADER come from constants.js (loaded first in options.html).
const $ = (id) => document.getElementById(id);

async function load() {
  const st = await browser.storage.local.get([
    "token", "castMeta", "castOthers", "castAwake",
    "deviceProfile", "forceHls", "logLevel"
  ]);
  $("token").value = st.token || "";
  $("castMeta").checked = !!st.castMeta;
  $("castOthers").checked = !!st.castOthers;
  $("castAwake").checked = st.castAwake !== false;    // on until turned off here
  $("deviceProfile").value = st.deviceProfile || "auto";
  $("forceHls").checked = !!st.forceHls;
  $("logLevel").value = (st.logLevel || "INFO").toUpperCase();

  // If token is known, sync live profile list and log level from helper
  const tok = $("token").value.trim();
  if (tok) {
    try {
      const [cfgRes, profRes] = await Promise.all([
        fetch(CONTROL + "/logs/config", { cache: "no-store", headers: { [TOKEN_HEADER]: tok } })
          .then(r => r.ok ? r.json() : null).catch(() => null),
        fetch(CONTROL + "/profiles", { cache: "no-store", headers: { [TOKEN_HEADER]: tok } })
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
    } catch {}
  }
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
