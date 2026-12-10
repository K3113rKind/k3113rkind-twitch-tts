"use strict";

const $ = (id) => document.getElementById(id);
const el = {
  channel: $("channel"), voice: $("voice"),
  volume: $("volume"), volumeVal: $("volume-val"),
  speed: $("speed"), speedVal: $("speed-val"),
  readUser: $("read_username"), readEmotes: $("read_emotes"),
  usernameStyle: $("username_style"),
  readMentions: $("read_mentions"), readSmileys: $("read_smileys"),
  keepAwake: $("keep_speakers_awake"),
  poolChat: $("voice_pool_chat"), pool: $("voice-pool"), pause: $("pause"),
  keepaliveLevel: $("keepalive_level"), keepaliveVal: $("keepalive-val"),
  cooldown: $("cooldown_seconds"), queueLimit: $("queue_limit"),
  blocklist: $("bot_blocklist"),
  skip: $("skip"), startstop: $("startstop"), audioUnlock: $("audio-unlock"),
  applyChannel: $("apply-channel"), applyVoice: $("apply-voice"),
  dot: $("dot"), statusText: $("status-text"), now: $("now-playing"),
  errorBanner: $("error-banner"),
};

/* --------------------------------------------------------- Audio-Player */
// Der Ton kommt als durchgehender MP3-Stream vom Server (/stream) und läuft
// über ein normales <audio>-Element – wie ein Internetradio. Nur so spielt
// das iPhone auch im Hintergrund und bei gesperrtem Display weiter: iOS
// pausiert reines WebAudio samt JavaScript, ein laufendes Media-Element
// dagegen nicht. Hintergrundton und Weckimpuls für die Lautsprecher mischt
// der Server direkt in den Stream, Lautstärke ebenfalls (iOS ignoriert
// audio.volume).
const player = new Audio();
player.preload = "none";
player.setAttribute("playsinline", "");
let wantPlay = false;     // Nutzer hat den Ton auf diesem Gerät eingeschaltet
let restartTimer = null;

// Die Chat-Verbindung ist serverseitig global, die Audiofreigabe aber pro
// Gerät: Sie braucht eine Nutzer-Geste auf genau diesem Gerät
// (Autoplay-Sperre). Öffnet man die Seite auf einem zweiten Gerät, während
// die Verbindung schon läuft, gibt es dafür diesen eigenen Knopf.
function updateUnlockButton() {
  // fester Platz in der Knopfreihe: gelb = Ton gesperrt, grau = Ton läuft
  el.audioUnlock.classList.toggle("on", !player.paused);
  el.audioUnlock.disabled = !player.paused;
  el.audioUnlock.textContent = player.paused ? "🔊 Ton an" : "🔊 Ton läuft";
}

// Immer frisch verbinden statt fortsetzen: Nach einer Pause stünde sonst
// alter Ton im Puffer.
function startStream() {
  wantPlay = true;
  clearTimeout(restartTimer);
  player.src = "/stream?t=" + Date.now();
  const p = player.play();
  if (p) p.catch((e) => { console.warn("Wiedergabe blockiert", e); updateUnlockButton(); });
  setMediaSession();
}

function stopStream() {
  wantPlay = false;
  clearTimeout(restartTimer);
  player.pause();
  player.removeAttribute("src");
  player.load();  // Verbindung zum Server wirklich schließen
  updateUnlockButton();
}

// Verbindungsabbruch (WLAN-Wechsel, Server-Neustart …): neu verbinden.
function scheduleRestart() {
  if (!wantPlay) return;
  clearTimeout(restartTimer);
  restartTimer = setTimeout(startStream, 2000);
}

function ensureAudio() {
  if (player.paused) startStream();
}

player.addEventListener("playing", updateUnlockButton);
player.addEventListener("pause", updateUnlockButton);
player.addEventListener("error", scheduleRestart);
player.addEventListener("ended", scheduleRestart);
player.addEventListener("stalled", scheduleRestart);

// Beim Zurückholen der Seite (z. B. nach einem Anruf, der die Wiedergabe
// unterbrochen hat) wieder anwerfen.
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && wantPlay && player.paused) startStream();
});

// Sperrbildschirm/Kontrollzentrum: Titel anzeigen, Play/Pause bedienbar.
function setMediaSession() {
  if (!("mediaSession" in navigator)) return;
  const ch = el.channel.value ? "#" + el.channel.value : "Twitch-Chat";
  navigator.mediaSession.metadata = new MediaMetadata({
    title: "Chat wird vorgelesen", artist: ch, album: "K3113rkind's Twitch TTS",
    artwork: [{ src: "/static/favicon.svg", sizes: "any", type: "image/svg+xml" }],
  });
  navigator.mediaSession.setActionHandler("play", startStream);
  navigator.mediaSession.setActionHandler("pause", stopStream);
  navigator.mediaSession.setActionHandler("stop", stopStream);
}

el.audioUnlock.addEventListener("click", startStream);
updateUnlockButton();

/* ------------------------------------------- Aktivitätsfenster (oben)
   Oben „als Nächstes“, darunter die aktuelle Aktion (hervorgehoben) und
   die drei davor; angetippt der ganze Verlauf (letzte 60). */
const statusLines = [];  // [{key, text, time, err}]
const nextBy = {};
function statusSet(key, text, err = false) {
  const now = new Date().toLocaleTimeString("de-DE", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  const same = statusLines.findIndex((l) => l.key === key);
  if (same === 0) {
    statusLines[0].text = text;
    statusLines[0].err = err;
  } else {
    if (same > 0 && statusLines[same].text === text) return;
    statusLines.unshift({ key, text, time: now, err });
    statusLines.length = Math.min(statusLines.length, 60);
  }
  renderStatus();
}
function setNext(source, text) {
  if (text) nextBy[source] = text; else delete nextBy[source];
  renderStatus();
}
function renderStatus() {
  const box = $("status-log");
  const open = $("activity").classList.contains("open");
  const next = nextBy.yt || nextBy.queue || "";
  box.innerHTML = "";
  if (next) {
    const div = document.createElement("div");
    div.className = "line next";
    const t = document.createElement("span");
    t.className = "time";
    t.textContent = "als Nächstes";
    div.append(t, document.createTextNode(next));
    box.append(div);
  }
  statusLines.slice(0, open ? 60 : (next ? 5 : 6)).forEach((l, k) => {
    const div = document.createElement("div");
    div.className = "line" + (k === 0 ? " current" : " past") + (l.err ? " err" : "");
    const t = document.createElement("span");
    t.className = "time";
    t.textContent = l.time;
    div.append(t, document.createTextNode(l.text));
    box.append(div);
  });
}
$("status-log").addEventListener("click", () => {
  $("activity").classList.toggle("open");
  renderStatus();
});
// Meldungen von Hintergrund-Aufträgen (YouTube): gleiche Zeile mit anderen
// Zahlen (Fortschritt) aktualisiert die vorige
const YT_NEXT = [
  [/Hole Video-Infos|Original:/, "Video laden"],
  [/Lade Video|Wandle Video/, "Text besorgen (Untertitel oder Whisper)"],
  [/Untertitel|Abschreiben|schreibe selbst ab/, "übersetzen"],
  [/Übersetze|Übersetzer|Opus-MT|LLM/, "vertonen"],
  [/^Fertig: \d+ Sätze$/, "vertonen"],
  [/Sprecherwechsel|Vertone/, "deutsche Tonspur bauen"],
  [/baue deutsche Tonspur/, "Tonspur ins Video setzen"],
  [/Setze Tonspur/, "fertig – Video bereitstellen"],
  [/^Fertig: .*Versatz/, ""],
];
function statusFromJob(prefix, lines, seen, raw) {
  for (const line of lines || []) {
    if (seen.has(line)) continue;
    seen.add(line);
    statusSet(prefix + ":" + line.replace(/\d+([.,]\d+)?/g, "#"), line);
  }
  const last = (raw || [])[(raw || []).length - 1];
  if (last !== undefined) {
    for (const [rx, text] of YT_NEXT) if (rx.test(last)) { setNext(prefix, text); break; }
  }
}
window.statusSet = statusSet;
window.statusFromJob = statusFromJob;
window.setNext = setNext;

let speakingUser = null;
let actionSeq = 0;
function showNow(msg) {
  el.now.innerHTML = "";
  const user = document.createElement("span");
  user.className = "user";
  user.textContent = msg.username;
  el.now.append(user, document.createTextNode(": " + msg.text));
}

/* ------------------------------------------------------------ WebSocket */
let ws = null;
let wsRetry = 1000;
let pingTimer = null;

function sendWs(obj) {
  if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(obj));
}

function connectWs() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  ws = new WebSocket(`${proto}://${location.host}/ws`);
  ws.onopen = () => {
    wsRetry = 1000;
    refreshStatus();
    // Regelmäßiges Lebenszeichen: Reverse-Proxys (z. B. Traefik/Pangolin)
    // kappen sonst Verbindungen, über die längere Zeit nichts läuft.
    clearInterval(pingTimer);
    pingTimer = setInterval(() => sendWs({ type: "ping" }), 25000);
  };
  ws.onclose = () => {
    clearInterval(pingTimer);
    setTimeout(connectWs, wsRetry);
    wsRetry = Math.min(wsRetry * 2, 15000);
  };
  ws.onmessage = (ev) => {
    const msg = JSON.parse(ev.data);
    switch (msg.type) {
      case "speak":
        showNow(msg);
        speakingUser = msg.username;
        statusSet("speak" + (++actionSeq), `Spricht: ${msg.username}`);
        break;
      case "done":
      case "stop_audio":
        el.now.textContent = "–";
        if (speakingUser) {
          statusSet("speak" + actionSeq, msg.type === "done" ? `Fertig: ${speakingUser}` : `Abgebrochen: ${speakingUser}`);
          speakingUser = null;
        }
        break;
      case "queue":
        setNext("queue", msg.size > 0 && msg.next
          ? `${msg.next.username}: ${msg.next.text}` + (msg.size > 1 ? ` (+${msg.size - 1} wartend)` : "")
          : null);
        break;
      case "status":
        applyStatus(msg);
        break;
      case "paused":
        setPaused(msg.paused);
        break;
      case "error":
        showError(msg.message);
        break;
    }
  };
}

/* ---------------------------------------------------------------- Status */
function applyStatus(s) {
  el.dot.className = "dot " + (s.connected ? "ok" : s.running ? "warn" : "");
  el.statusText.textContent = s.connected
    ? `Verbunden mit #${s.channel}`
    : s.running ? "Verbinde …" : "Nicht verbunden";
  el.startstop.textContent = s.running ? "Vorlesen stoppen" : "Vorlesen starten";
  el.startstop.classList.toggle("running", s.running);
  el.skip.disabled = !s.running;
  if (typeof s.paused === "boolean") setPaused(s.paused);
  if (typeof s.voice === "string") el.voice.dataset.active = s.voice;
  fillVoices(s.voices || []);
  showCurrentVoice(s.voices || [], s.warm || []);
  if (s.error) showError(s.error); else hideError();
}

function showError(text) {
  el.errorBanner.textContent = text;
  el.errorBanner.classList.remove("hidden");
  statusSet("err:" + text, "Fehler: " + text, true);  // auch im Verlauf
}
function hideError() { el.errorBanner.classList.add("hidden"); }

async function refreshStatus() {
  applyStatus(await fetch("/api/status").then((r) => r.json()));
}

// Die Liste kommt alle paar Sekunden mit dem Status. Neu aufbauen nur, wenn
// sie sich geändert hat, und nie, während die Auswahl offen ist – sonst
// springt die geöffnete Liste (iPhone) ständig zur gewählten Stimme zurück.
let pendingVoices = null;
el.voice.addEventListener("blur", () => {
  if (pendingVoices) { const v = pendingVoices; pendingVoices = null; fillVoices(v); }
});
// aktive Stimme immer sichtbar (auch bei eingeklappter Liste)
let lastWarm = [];
function showCurrentVoice(voices, warm) {
  lastWarm = warm;
  const active = el.voice.dataset.active || "";
  const a = voices.find((x) => x.key === active);
  const cur = $("voice-current");
  cur.textContent = a ? a.label : "–";
  cur.classList.toggle("warm", !!(a && warm.some((w) => w.key === a.key)));
  if (window.overviewSetWarm) window.overviewSetWarm(warm, active, "");
}

function fillVoices(voices) {
  const sig = JSON.stringify(voices);
  const open = document.activeElement === el.voice;
  if (el.voice.dataset.sig === sig) {
    // unverändert: nur eine anderswo geänderte Auswahl übernehmen (nicht bei offener Liste)
    const want = el.voice.dataset.selected;
    if (!open && want && el.voice.value !== want && voices.some((v) => v.key === want)) el.voice.value = want;
    renderVoicePool(voices);
    return;
  }
  if (open) { pendingVoices = voices; return; }
  el.voice.dataset.sig = sig;
  const selected = el.voice.dataset.selected || el.voice.value;
  el.voice.innerHTML = "";
  for (const v of voices) {
    const opt = document.createElement("option");
    opt.value = v.key;
    opt.textContent = v.label;
    el.voice.append(opt);
  }
  if (voices.some((v) => v.key === selected)) el.voice.value = selected;
  renderVoicePool(voices);
}

// Stimmen-Wechsel: Auswahl aus den lokalen Stimmen
let poolSelected = [];
let poolKeys = "";
function renderVoicePool(voices) {
  // Aufklappliste mit Häkchen (mehrere Stimmen wählbar)
  if (!el.pool) return;
  const list = voices;
  const keys = list.map((v) => v.key).join(",");
  if (el.pool.dataset.keys === keys) { updatePoolButton(); return; }
  el.pool.dataset.keys = keys;
  el.pool.innerHTML = "";
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "multi-btn";
  const panel = document.createElement("div");
  panel.className = "multi-panel hidden";
  for (const v of list) {
    const label = document.createElement("label");
    label.className = "check";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.value = v.key;
    cb.checked = poolSelected.includes(v.key);
    cb.addEventListener("change", () => {
      poolSelected = [...panel.querySelectorAll("input:checked")].map((x) => x.value);
      updatePoolButton();
      saveConfig();
    });
    label.append(cb, document.createTextNode(" " + v.label));
    panel.append(label);
  }
  btn.addEventListener("click", (ev) => { ev.stopPropagation(); panel.classList.toggle("hidden"); });
  panel.addEventListener("click", (ev) => ev.stopPropagation());
  document.addEventListener("click", () => panel.classList.add("hidden"));
  el.pool.append(btn, panel);
  updatePoolButton();
}
function updatePoolButton() {
  const btn = el.pool && el.pool.querySelector(".multi-btn");
  if (!btn) return;
  const labels = [...el.pool.querySelectorAll("input:checked")].map((cb) => cb.parentElement.textContent.trim());
  btn.textContent = (labels.length === 0 ? "Stimmen auswählen …"
    : labels.length <= 2 ? labels.join(", ") : `${labels.length} Stimmen ausgewählt`) + "  ▾";
}

// Pause-Knopf
let paused = false;
function setPaused(p) {
  paused = !!p;
  el.pause.textContent = paused ? "▶ Weiter" : "⏸ Pause";
  el.pause.classList.toggle("running", paused);
}

/* ------------------------------------------------------- Konfiguration */
let saveTimer = null;

function collectConfig() {
  return {
    channel: el.channel.value,
    voice: el.voice.value,
    volume: parseFloat(el.volume.value),
    speed: parseFloat(el.speed.value),
    read_username: el.readUser.checked,
    username_style: el.usernameStyle.value,
    read_emotes: el.readEmotes.checked,
    read_mentions: el.readMentions.checked,
    read_smileys: el.readSmileys.checked,
    keep_speakers_awake: el.keepAwake.checked,
    voice_pool_chat: el.poolChat.checked,
    voice_pool: poolSelected,
    keepalive_level: parseFloat(el.keepaliveLevel.value),
    cooldown_seconds: parseInt(el.cooldown.value || "0", 10),
    queue_limit: parseInt(el.queueLimit.value || "1", 10),
    bot_blocklist: el.blocklist.value.split("\n").map((s) => s.trim()).filter(Boolean),
  };
}

function saveConfig() {
  clearTimeout(saveTimer);
  saveTimer = setTimeout(async () => {
    await fetch("/api/config", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(collectConfig()),
    });
  }, 300);
}

function applyConfig(c) {
  el.channel.value = c.channel;
  el.voice.dataset.selected = c.voice;
  el.volume.value = c.volume;
  el.speed.value = c.speed;
  el.readUser.checked = c.read_username;
  el.usernameStyle.value = c.username_style;
  el.readEmotes.checked = c.read_emotes;
  el.readMentions.checked = c.read_mentions;
  el.readSmileys.checked = c.read_smileys;
  el.keepAwake.checked = c.keep_speakers_awake;
  el.poolChat.checked = !!c.voice_pool_chat;
  poolSelected = Array.isArray(c.voice_pool) ? c.voice_pool : [];
  if (el.pool) el.pool.querySelectorAll("input").forEach((cb) => { cb.checked = poolSelected.includes(cb.value); });
  updatePoolButton();
  el.keepaliveLevel.value = c.keepalive_level;
  el.cooldown.value = c.cooldown_seconds;
  el.queueLimit.value = c.queue_limit;
  el.blocklist.value = c.bot_blocklist.join("\n");
  updateSliderLabels();
  updateKeepaliveLabel();
}

function updateKeepaliveLabel() {
  const v = parseFloat(el.keepaliveLevel.value);
  el.keepaliveVal.textContent = v === 0 ? "aus" : v.toFixed(3);
}

el.keepaliveLevel.addEventListener("input", () => { updateKeepaliveLabel(); saveConfig(); });

function updateSliderLabels() {
  el.volumeVal.textContent = Math.round(parseFloat(el.volume.value) * 100) + " %";
  el.speedVal.textContent = parseFloat(el.speed.value).toFixed(2) + "\u00d7";
}

/* ---------------------------------------------------------------- Events */
for (const input of [el.channel, el.voice, el.readUser, el.usernameStyle, el.readEmotes,
                     el.readMentions, el.readSmileys, el.keepAwake, el.poolChat, el.cooldown, el.queueLimit, el.blocklist]) {
  input.addEventListener("change", saveConfig);
}
el.voice.addEventListener("change", () => { el.voice.dataset.selected = el.voice.value; });
el.channel.addEventListener("change", setMediaSession);
for (const slider of [el.volume, el.speed]) {
  slider.addEventListener("input", () => { updateSliderLabels(); saveConfig(); });
}

el.skip.addEventListener("click", () => fetch("/api/skip", { method: "POST" }));
el.pause.addEventListener("click", async () => {
  const res = await fetch("/api/pause", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ paused: !paused }),
  }).catch(() => null);
  if (res && res.ok) setPaused((await res.json()).paused);
});

/* Übernehmen-Knöpfe: erst die aktuelle Eingabe speichern (das normale
   change-Event könnte noch nicht gefeuert haben, wenn direkt aus dem Feld
   heraus geklickt wird), dann serverseitig anwenden. */
async function applyNow(button, endpoint) {
  ensureAudio(); // Nutzer-Geste mitnehmen: löst ggf. die Autoplay-Sperre
  button.disabled = true;
  const original = button.textContent;
  button.textContent = "…";
  try {
    clearTimeout(saveTimer);
    await fetch("/api/config", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(collectConfig()),
    });
    const res = await fetch(endpoint, { method: "POST" });
    if (!res.ok) {
      const body = await res.json().catch(() => ({}));
      showError(body.detail || res.statusText);
    } else {
      hideError();
      applyStatus(await res.json());
    }
  } catch (e) {
    showError("Wechsel fehlgeschlagen: " + e);
  } finally {
    button.textContent = original;
    button.disabled = false;
    refreshStatus();
  }
}

el.applyChannel.addEventListener("click", () => applyNow(el.applyChannel, "/api/apply/channel"));
el.applyVoice.addEventListener("click", () => applyNow(el.applyVoice, "/api/apply/voice"));
const previewBtn = document.getElementById("preview-voice");
previewBtn.addEventListener("click", () => applyNow(previewBtn, "/api/preview"));

// Enter im Kanalfeld verhält sich wie der Wechseln-Knopf.
el.channel.addEventListener("keydown", (ev) => {
  if (ev.key === "Enter") {
    ev.preventDefault();
    el.applyChannel.click();
  }
});

el.startstop.addEventListener("click", async () => {
  ensureAudio(); // Nutzer-Geste: löst die Autoplay-Sperre des Browsers
  el.startstop.disabled = true;
  const running = el.startstop.classList.contains("running");
  try {
    const res = await fetch(running ? "/api/stop" : "/api/start", { method: "POST" });
    if (!res.ok) {
      const body = await res.json().catch(() => ({}));
      showError(body.detail || res.statusText);
    } else {
      hideError();
      applyStatus(await res.json());
    }
  } finally {
    el.startstop.disabled = false;
    refreshStatus();
  }
});

/* ------------------------------------------------------------- Textbox */
const sayText = document.getElementById("say-text");
const sayCount = document.getElementById("say-count");
sayText.addEventListener("input", () => { sayCount.textContent = sayText.value.length; });

async function sayNow(prebuffer, button) {
  ensureAudio(); // Nutzer-Geste: löst ggf. die Autoplay-Sperre
  const text = sayText.value.trim();
  if (!text) { sayText.focus(); return; }
  button.disabled = true;
  try {
    clearTimeout(saveTimer);
    await fetch("/api/config", {  // aktuelle Stimme/Geschwindigkeit mitnehmen
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(collectConfig()),
    });
    const res = await fetch("/api/say", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text, prebuffer }),
    });
    if (!res.ok) {
      const body = await res.json().catch(() => ({}));
      showError(body.detail || res.statusText);
    } else {
      hideError();
    }
  } catch (e) {
    showError("Vorlesen fehlgeschlagen: " + e);
  } finally {
    button.disabled = false;
  }
}

const sayDirect = document.getElementById("say-direct");
const sayDelayed = document.getElementById("say-delayed");
sayDirect.addEventListener("click", () => sayNow("direct", sayDirect));
sayDelayed.addEventListener("click", () =>
  sayNow(document.getElementById("say-prebuffer").value, sayDelayed));
document.getElementById("say-cancel").addEventListener("click", () =>
  fetch("/api/say/cancel", { method: "POST" }).catch(() => {}));

/* ---------------------------------------- Bereiche auf-/zuklappen */
// Zustand merken (nur in diesem Browser)
for (const det of document.querySelectorAll("details.fold")) {
  try {
    const v = localStorage.getItem("fold:" + det.id);
    if (v !== null) det.open = v === "1";
  } catch (e) { /* ohne Speicher eben Standard */ }
  det.addEventListener("toggle", () => {
    try { localStorage.setItem("fold:" + det.id, det.open ? "1" : "0"); } catch (e) { /* egal */ }
  });
}

/* ------------------------------------------------------------------ Init */
(async function init() {
  applyConfig(await fetch("/api/config").then((r) => r.json()));
  connectWs();
  setInterval(refreshStatus, 5000);
})();

/* ------------------------------------------- Eigene Stimme aufnehmen
   12 s Mikrofon -> Administrativ-Instanz (ZONOS3-Stimme). Der Löschschlüssel
   bleibt nur in diesem Browser (localStorage „own:voices“). */
(function ownVoice() {
  const OWN_SECONDS = 12;
  const recBtn = $("own-rec"), playBtn = $("own-play"), sendBtn = $("own-send");
  const info = $("own-info"), consent = $("own-consent"), nameIn = $("own-name");
  let blob = null, ext = ".webm", audio = null;

  const load = () => { try { return JSON.parse(localStorage.getItem("own:voices") || "[]"); } catch (e) { return []; } };
  const save = (list) => { try { localStorage.setItem("own:voices", JSON.stringify(list)); } catch (e) { /* egal */ } };

  function updateButtons() {
    const ok = consent.checked && nameIn.value.trim().length > 0;
    recBtn.disabled = !ok;
    sendBtn.disabled = !ok || !blob;
  }
  consent.addEventListener("change", updateButtons);
  nameIn.addEventListener("input", () => {
    nameIn.value = nameIn.value.toLowerCase().replace(/[^a-z0-9_ -]/g, "");
    updateButtons();
  });

  function recorderType() {
    if (!window.MediaRecorder) return null;
    for (const t of ["audio/mp4", "audio/webm;codecs=opus", "audio/webm", "audio/ogg;codecs=opus"]) {
      if (MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(t)) return t;
    }
    return "";
  }

  recBtn.addEventListener("click", async () => {
    if (!window.isSecureContext || !navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      showError("Mikrofon-Aufnahme geht im Browser nur über HTTPS.");
      return;
    }
    const type = recorderType();
    if (type === null) { showError("Dieser Browser kann nicht aufnehmen."); return; }
    let stream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: false, noiseSuppression: true, autoGainControl: true } });
    } catch (e) {
      showError("Kein Zugriff aufs Mikrofon: " + e.message);
      return;
    }
    hideError();
    const rec = new MediaRecorder(stream, type ? { mimeType: type } : undefined);
    const chunks = [];
    rec.ondataavailable = (e) => { if (e.data.size) chunks.push(e.data); };
    rec.onstop = () => {
      stream.getTracks().forEach((t) => t.stop());
      const mt = rec.mimeType || type || "audio/webm";
      ext = mt.includes("mp4") ? ".m4a" : mt.includes("ogg") ? ".ogg" : ".webm";
      blob = new Blob(chunks, { type: mt });
      recBtn.disabled = false;
      recBtn.textContent = "🎙 Neu aufnehmen (12 Sek.)";
      playBtn.classList.remove("hidden");
      sendBtn.classList.remove("hidden");
      info.textContent = "Fertig – erst anhören. Passt es, „Stimme erstellen“.";
      updateButtons();
    };
    rec.start();
    recBtn.disabled = true;
    sendBtn.disabled = true;
    let left = OWN_SECONDS;
    info.textContent = `Aufnahme läuft … noch ${left} s`;
    const t = setInterval(() => {
      left -= 1;
      if (left > 0) info.textContent = `Aufnahme läuft … noch ${left} s`;
      else { clearInterval(t); rec.stop(); }
    }, 1000);
  });

  playBtn.addEventListener("click", () => {
    if (!blob) return;
    if (audio) { audio.pause(); audio = null; playBtn.textContent = "▶ Anhören"; return; }
    audio = new Audio(URL.createObjectURL(blob));
    audio.onended = () => { audio = null; playBtn.textContent = "▶ Anhören"; };
    audio.play();
    playBtn.textContent = "■ Stopp";
  });

  sendBtn.addEventListener("click", async () => {
    if (!blob || !consent.checked) return;
    const form = new FormData();
    form.append("name", nameIn.value.trim());
    form.append("consent", "true");
    form.append("file", blob, "aufnahme" + ext);
    sendBtn.disabled = true;
    recBtn.disabled = true;
    info.textContent = "Wird erstellt … (dauert ein paar Sekunden)";
    const res = await fetch("/api/own_voice", { method: "POST", body: form }).catch(() => null);
    const d = res ? await res.json().catch(() => ({})) : {};
    if (!res || !res.ok) {
      showError(d.detail || "Stimme konnte nicht erstellt werden.");
      info.textContent = "";
      updateButtons();
      return;
    }
    hideError();
    const list = load();
    list.push({ name: d.name, key: d.key, delete_key: d.delete_key, created: Date.now() });
    save(list);
    blob = null;
    playBtn.classList.add("hidden");
    sendBtn.classList.add("hidden");
    recBtn.textContent = "🎙 Aufnehmen (12 Sek.)";
    info.textContent = d.published === false
      ? `Stimme „${d.name}“ erstellt – erscheint, sobald die Freigabe übertragen ist.`
      : `Stimme „${d.name}“ erstellt – steht jetzt in der Stimmenliste.`;
    statusSet("own:" + d.name, `Eigene Stimme „${d.name}“ erstellt`);
    updateButtons();
    render();
  });

  function render() {
    const ul = $("own-list");
    const list = load();
    ul.innerHTML = "";
    if (!list.length) { ul.innerHTML = '<li class="muted">Noch keine.</li>'; return; }
    for (const v of list) {
      const li = document.createElement("li");
      const label = document.createElement("span");
      label.textContent = v.name;
      const use = document.createElement("button");
      use.type = "button";
      use.className = "btn-secondary";
      use.textContent = "Wählen";
      use.title = "Als aktive Stimme verwenden";
      use.addEventListener("click", () => {
        const sel = $("voice");
        if (![...sel.options].some((o) => o.value === v.key)) {
          showError("Die Stimme ist hier noch nicht angekommen – kurz warten oder Seite neu laden.");
          return;
        }
        sel.value = v.key;
        sel.dataset.selected = v.key;
        sel.dispatchEvent(new Event("change"));
        $("apply-voice").click();
      });
      const del = document.createElement("button");
      del.type = "button";
      del.className = "btn-secondary";
      del.textContent = "Löschen";
      del.addEventListener("click", async () => {
        if (!window.confirm(`Stimme „${v.name}“ endgültig löschen? Die Aufnahme wird auf dem Server entfernt.`)) return;
        del.disabled = true;
        const res = await fetch("/api/own_voice/delete", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ name: v.name, delete_key: v.delete_key }),
        }).catch(() => null);
        const d = res ? await res.json().catch(() => ({})) : {};
        // 404: dort schon gelöscht (z. B. vom Betreiber) -> hier auch austragen
        if (res && (res.ok || res.status === 404)) {
          save(load().filter((x) => x.name !== v.name));
          statusSet("own-del:" + v.name, `Eigene Stimme „${v.name}“ gelöscht`);
          render();
        } else {
          del.disabled = false;
          showError(d.detail || "Löschen fehlgeschlagen.");
        }
      });
      li.append(label, use, del);
      ul.append(li);
    }
  }
  render();
  updateButtons();
})();
