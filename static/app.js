const $ = (id) => document.getElementById(id);
const ALERT = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3"/><path d="M12 9v4"/><path d="M12 17h.01"/></svg>';
const TAPE_BACK = 8;
const COLORS = { clean: "#8a8a90", cleanPast: "#55555a", vocals: "#a1a1a6", cut: "#e5484d", line: "rgba(237,237,237,0.08)", text3: "#85858b", text: "#ededed" };

let state = null;
let stateAt = 0;
let lastWordsKey = "";
let lastEventsKey = "";

function post(path, body) {
  return fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
}
const setSetting = (changes) => post("/api/settings", changes);
const action = (name) => post("/api/action", { action: name });

function esc(s) {
  return String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
}
function redaction(text) {
  const n = Math.max(3, String(text).replace(/\W/g, "").length);
  return `<span class="redact" style="width:${Math.round(n * 8.5)}px" role="img" aria-label="censored word"></span>`;
}
function cleanTitle(t) {
  return (t || "")
    .replace(/\s*[\[(](?:prod|feat|ft|with)\.?[^\])]*[\])]/gi, "")
    .replace(/[\p{Extended_Pictographic}\u{FE0F}\u{200D}]/gu, "")
    .replace(/\s+/g, " ")
    .trim();
}

function statusLine(s) {
  if (s.app_error) return ["is-bad", s.app_error];
  if (s.output_missing) return ["is-bad", `Waiting for ${s.output_missing}`];
  if (s.busy) return ["is-wait", s.busy];
  if (s.status === "error") return ["is-bad", "The filter stopped working, so audio is silenced"];
  if (s.status === "loading" || s.status === "starting") return ["is-wait", s.detail || "Starting"];
  if (!s.routed) return ["is-bad", "Spotify isn't going through the filter, so it's muted"];
  if (s.live && !s.live.playing) return ["", "Spotify is paused"];
  return ["is-ok", `Filtering, ${s.delay} s behind Spotify`];
}

function renderBanners(s) {
  const items = [];
  if (!s.sink_present) {
    items.push(["bad", "VB-Audio Virtual Cable is missing", "The filter needs it so Spotify can play somewhere silent. Install it from vb-audio.com, then restart Clean Filter."]);
  }
  if (s.sink_present && !s.routed && !s.busy && s.status !== "loading") {
    items.push(["bad", "Spotify is playing straight to your speakers", "Spotify is muted until it plays through the filter. Routing restarts Spotify once.", "route"]);
  }
  if (s.output_missing) {
    items.push(["bad", `${s.output_missing} isn't connected`, "Turn the speaker off and on, or reconnect it in Windows Bluetooth settings. The filter starts playing as soon as it's back, or pick other speakers on the right."]);
  }
  if (s.status === "error") items.push(["bad", "The filter hit an error", s.detail]);
  for (const w of s.warnings || []) items.push(["bad", "Unfiltered audio can leak", w]);
  if (s.routed && s.behind !== null && s.behind > s.delay) {
    items.push(["", "Speech recognition is falling behind", "Unchecked audio comes out as silence. A longer delay gives it more room."]);
  }
  const html = items.map(([kind, title, text, act]) =>
    `<div class="banner ${kind}">${ALERT}<div><strong>${esc(title)}</strong>${esc(text || "")}</div>${act ? `<button class="primary" data-act="${act}">Route Spotify</button>` : ""}</div>`).join("");
  if ($("banners").innerHTML !== html) $("banners").innerHTML = html;
}

function renderNow(s) {
  const heard = s.heard;
  $("title").textContent = heard ? cleanTitle(heard.title) || "Untitled" : (s.live ? "Starting up" : "Nothing playing yet");
  $("artist").textContent = heard ? heard.artist : (s.live ? "" : "Play something in Spotify");
  const meta = [];
  if (heard) {
    meta.push({ timed: "Synced lyrics found, used as a second check", untimed: "No synced lyrics, speech recognition only",
      notfound: "No lyrics online, speech recognition only", instrumental: "Instrumental", error: "Lyrics offline, speech recognition only",
      checking: "Looking up lyrics" }[s.lyrics] || "Speech recognition only");
  }
  if (s.live && heard && s.live.title !== heard.title) meta.push(`Up next from Spotify: ${cleanTitle(s.live.title)}`);
  $("meta").textContent = meta.join("  ·  ");
  $("tape-right").textContent = s.live && s.live.playing ? `Spotify, ${s.delay} s ahead` : "Spotify";
}

function renderWords(s) {
  const key = JSON.stringify(s.words.map((w) => [w.text, w.swear, w.unsure, w.t > 0]));
  if (key === lastWordsKey) return;
  lastWordsKey = key;
  const words = s.words.filter((w) => w.t > -10);
  if (!words.length) {
    $("words").innerHTML = `<span class="empty">${s.routed ? "Words show up here as the filter hears them" : "Waiting for Spotify"}</span>`;
    return;
  }
  $("words").innerHTML = words.map((w) => {
    if (w.swear) return redaction(w.text);
    const cls = ["w", w.t > 0 ? "later" : "", w.unsure ? "unsure" : ""].join(" ");
    return `<span class="${cls}">${esc(w.text)}</span>`;
  }).join(" ");
}

function renderEvents(s) {
  const key = JSON.stringify(s.events.map((e) => e.at));
  if (key === lastEventsKey) return;
  lastEventsKey = key;
  $("events").innerHTML = s.events.length
    ? s.events.slice().reverse().map((e) => {
      const t = new Date(e.at * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
      const what = e.text === "lyrics" ? `<span>From lyrics</span>` : redaction(e.text);
      return `<li><span class="mono">${t}</span><span>${what}</span><span class="track">${esc(cleanTitle(e.track))}</span></li>`;
    }).join("")
    : `<li class="none">No swears yet this session</li>`;
  $("cuts-hint").textContent = s.events.length ? "Newest first" : "";
}

function renderSettings(s) {
  const st = s.settings;
  document.querySelectorAll("[data-strict]").forEach((b) => b.setAttribute("aria-checked", String(String(st.strict) === b.dataset.strict)));
  document.querySelectorAll("[data-cut]").forEach((b) => b.setAttribute("aria-checked", String(st.swear_cut === b.dataset.cut)));
  $("cut-caption").textContent = st.swear_cut === "vocals"
    ? "The beat keeps going with the voice range filtered out, so the word can't be made out"
    : "Everything goes quiet for the swear";
  $("cut-legend").textContent = st.swear_cut === "vocals" ? "Swear, beat only" : "Swear, silenced";
  $("strict-caption").textContent = st.strict
    ? "Cuts swears and removes vocals the filter can't make out clearly, so a misheard swear can't slip through"
    : "Cuts only the words it recognizes as swears. More vocals get through, with more risk";
  if (document.activeElement !== $("mild")) $("mild").checked = st.include_mild;
  if (document.activeElement !== $("delay")) $("delay").value = st.delay;
  $("delay-value").textContent = `${Number($("delay").value)} s`;
  const options = s.devices.map((d) => `<option${d === s.output ? " selected" : ""}>${esc(d)}</option>`).join("");
  if ($("device").dataset.key !== options && document.activeElement !== $("device")) {
    $("device").innerHTML = options;
    $("device").dataset.key = options;
  }
  $("route-text").textContent = s.routed ? "Plays through the filter" : (s.busy ? s.busy : "Not going through the filter");
  $("route").className = "route " + (s.routed ? "is-ok" : "is-bad");
  $("route-btn").hidden = s.routed || !s.sink_present;
  $("route-btn").disabled = !!s.busy;
  $("restore-btn").hidden = !s.routed || !s.original;
  renderMic(s);
  $("sink-caption").textContent = s.routed ? `Spotify plays silently into ${s.sink}` : "";
  $("stat-cuts").textContent = s.silenced;
  const v = s.vocals_removed;
  $("stat-vocals").textContent = `${Math.floor(v / 60)}:${String(v % 60).padStart(2, "0")}`;
  const parts = [];
  if (s.gpu) parts.push(`Speech recognition on ${s.gpu === "cuda" ? "GPU" : "CPU"}`);
  if (s.separation) parts.push(`vocal split on ${s.separation === "CPU" ? "CPU" : "GPU"}`);
  if (s.output) parts.push(`out: ${s.output}`);
  $("foot").textContent = parts.join(" · ");
}

function renderMic(s) {
  const m = s.mic;
  const options = [`<option value="">Off</option>`].concat(
    s.mic_devices.map((d) => `<option value="${esc(d)}"${d === m.device ? " selected" : ""}>${esc(d)}</option>`)).join("");
  if ($("mic").dataset.key !== options + m.device && document.activeElement !== $("mic")) {
    $("mic").innerHTML = options;
    $("mic").value = m.device;
    $("mic").dataset.key = options + m.device;
  }
  const states = {
    off: ["", "Off"],
    on: ["is-ok", "Sending the filtered music"],
    spotify: ["is-wait", "Moving Spotify off this cable first"],
    missing: ["is-bad", `Can't open ${m.device}`],
    same: ["is-bad", "That's the same device as your speakers"],
  };
  const [cls, text] = states[m.state] || ["", m.state];
  $("mic-status").className = "route " + cls;
  $("mic-text").textContent = text;
  $("mic-status").hidden = m.state === "off";
  $("mic-volume-field").hidden = m.state === "off";
  if (document.activeElement !== $("mic-volume")) $("mic-volume").value = Math.round(m.volume * 100);
  $("mic-volume-value").textContent = `${$("mic-volume").value}%`;
  $("mic-caption").textContent = m.state === "off"
    ? "Pick a virtual cable to use the filtered music as a microphone, alongside your speakers"
    : `In Roblox, choose ${m.record_as} as your microphone. It carries only the filtered music, not your voice`;
}

function render() {
  const s = state;
  const [cls, text] = statusLine(s);
  $("status").className = "status " + cls;
  $("status-text").textContent = text;
  renderBanners(s);
  renderNow(s);
  renderWords(s);
  renderEvents(s);
  renderSettings(s);
}

/* tape: vocal level over time, coloured by what the filter decided */
const canvas = $("tape");
const ctx = canvas.getContext("2d");
function draw() {
  requestAnimationFrame(draw);
  const dpr = window.devicePixelRatio || 1;
  const w = canvas.clientWidth, h = canvas.clientHeight;
  if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
  }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);
  if (!state) return;
  const ahead = state.delay;
  const span = TAPE_BACK + ahead;
  const top = 20, bottom = h - 20, mid = (top + bottom) / 2, half = (bottom - top) / 2;
  const moving = state.live && state.live.playing && state.routed;
  const drift = moving ? Math.min(0.3, (performance.now() - stateAt) / 1000) : 0;
  const x = (t) => ((t - drift + TAPE_BACK) / span) * w;

  ctx.strokeStyle = COLORS.line;
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(0, mid + 0.5);
  ctx.lineTo(w, mid + 0.5);
  ctx.stroke();

  const tape = state.tape || [];
  const peak = Math.max(0.02, ...tape.map((p) => p[2]));
  const barW = Math.max(1.5, (w / span) * 0.05 - 1.2);
  let cutStart = null;
  const cuts = [];
  for (const [t, kind, level] of tape) {
    const px = x(t);
    if (kind === 2 && cutStart === null) cutStart = px;
    if (kind !== 2 && cutStart !== null) { cuts.push([cutStart, px]); cutStart = null; }
    if (px < -barW || px > w) continue;
    const amp = kind === 3 ? 0 : Math.max(1, Math.sqrt(level / peak) * half);
    if (kind === 3) {
      ctx.fillStyle = COLORS.text3;
      ctx.fillRect(px, mid - 0.5, 1, 1);
      continue;
    }
    if (kind === 1) {
      ctx.strokeStyle = COLORS.vocals;
      ctx.lineWidth = 1;
      ctx.strokeRect(px + 0.5, mid - amp + 0.5, Math.max(1, barW - 1), amp * 2 - 1);
      continue;
    }
    ctx.fillStyle = kind === 2 ? COLORS.cut : (t < drift ? COLORS.cleanPast : COLORS.clean);
    ctx.fillRect(px, mid - amp, barW, amp * 2);
  }
  if (cutStart !== null) cuts.push([cutStart, x(tape[tape.length - 1][0])]);
  ctx.fillStyle = "rgba(229,72,77,0.14)";
  for (const [a, b] of cuts) ctx.fillRect(a, top - 8, Math.max(2, b - a), bottom - top + 16);

  const nowX = x(drift);
  ctx.fillStyle = COLORS.text;
  ctx.fillRect(Math.round(nowX), 4, 1, h - 8);
  ctx.font = "12px 'Geist Mono', monospace";
  ctx.fillStyle = COLORS.text3;
  ctx.textBaseline = "alphabetic";
  ctx.textAlign = "left";
  ctx.fillText(`-${TAPE_BACK} s`, 0, h - 2);
  ctx.textAlign = "right";
  ctx.fillText(`+${ahead} s`, w, h - 2);
  ctx.textAlign = "center";
  ctx.fillStyle = COLORS.text;
  ctx.fillText("now", nowX, h - 2);
}
requestAnimationFrame(draw);

/* controls */
document.querySelectorAll("[data-strict]").forEach((b) => b.addEventListener("click", () => setSetting({ strict: b.dataset.strict === "true" })));
document.querySelectorAll("[data-cut]").forEach((b) => b.addEventListener("click", () => setSetting({ swear_cut: b.dataset.cut })));
$("mild").addEventListener("change", (e) => setSetting({ include_mild: e.target.checked }));
$("delay").addEventListener("input", (e) => { $("delay-value").textContent = `${e.target.value} s`; });
$("delay").addEventListener("change", (e) => setSetting({ delay: Number(e.target.value) }));
$("device").addEventListener("change", (e) => setSetting({ output_device: e.target.value }));
$("mic").addEventListener("change", (e) => setSetting({ mic_output: e.target.value }));
$("mic").addEventListener("focus", () => action("refresh_devices"));
$("mic-volume").addEventListener("input", (e) => { $("mic-volume-value").textContent = `${e.target.value}%`; });
$("mic-volume").addEventListener("change", (e) => setSetting({ mic_volume: Number(e.target.value) / 100 }));
$("device").addEventListener("focus", () => action("refresh_devices"));
$("route-btn").addEventListener("click", () => action("route"));
$("words-btn").addEventListener("click", () => action("edit_words"));
$("restore-btn").addEventListener("click", () => $("confirm").showModal());
$("confirm").addEventListener("close", () => { if ($("confirm").returnValue === "ok") action("restore"); });
$("banners").addEventListener("click", (e) => { const b = e.target.closest("[data-act]"); if (b) action(b.dataset.act); });

function connect() {
  const es = new EventSource("/events");
  es.onmessage = (e) => { state = JSON.parse(e.data); stateAt = performance.now(); render(); };
  es.onerror = () => {
    $("status").className = "status is-bad";
    $("status-text").textContent = "Lost connection to the filter";
  };
}
connect();
