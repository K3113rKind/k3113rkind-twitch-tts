"use strict";

const $ = (id) => document.getElementById(id);
const el = {
  channel: $("channel"), voice: $("voice"),
  volume: $("volume"), volumeVal: $("volume-val"),
  speed: $("speed"), speedVal: $("speed-val"), speedNote: $("speed-note"),
  readUser: $("read_username"), readEmotes: $("read_emotes"),
  usernameStyle: $("username_style"),
  readMentions: $("read_mentions"), readSmileys: $("read_smileys"),
  keepAwake: $("keep_speakers_awake"), loudness: $("loudness_norm"),
  chatLlm: $("chat_llm"), poolChat: $("voice_pool_chat"), poolYt: $("voice_pool_youtube"), pool: $("voice-pool"),
  keepaliveLevel: $("keepalive_level"), keepaliveVal: $("keepalive-val"),
  cooldown: $("cooldown_seconds"), queueLimit: $("queue_limit"),
  blocklist: $("bot_blocklist"),
  skip: $("skip"), pause: $("pause"), startstop: $("startstop"), audioUnlock: $("audio-unlock"),
  applyChannel: $("apply-channel"), applyVoice: $("apply-voice"), renameVoice: $("rename-voice"),
  hideVoice: $("hide-voice"), voiceManager: $("voice-manager"),
  voiceFilter: $("voice-filter"), voiceGroups: $("voice-groups"),
  prodUrl: $("prod-url"), shareToken: $("share-token"), shareSelfUrl: $("share-self-url"),
  shareStatus: $("share-status"), sharePublish: $("share-publish"),
  dot: $("dot"), statusText: $("status-text"), now: $("now-playing"),
  errorBanner: $("error-banner"),
  sayText: $("say-text"), sayBtn: $("say"), sayCancel: $("say-cancel"), sayHint: $("say-hint"),
  sayDelayed: $("say-delayed"), sayPrebuffer: $("say-prebuffer"),
  cloneUrl: $("clone-url"), cloneFile: $("clone-file"), cloneName: $("clone-name"),
  cloneStart: $("clone-start"),
  cloneList: $("clone-list"), cloneResult: $("clone-result"),
  cloneCandsBox: $("clone-cands-box"), cloneCands: $("clone-cands"), cloneText: $("clone-text"), cloneTextSave: $("clone-text-save"),
  tempo: $("qwen_tempo"), tempoRow: $("tempo-row"),
  style: $("qwen_style"), styleCustom: $("qwen_style_custom"), styleRow: $("style-row"),
  temperature: $("qwen_temperature"), temperatureVal: $("temperature-val"), temperatureRow: $("temperature-row"),
  perf: $("perf"),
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
  el.audioUnlock.classList.toggle("hidden", !player.paused);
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

// Während die Sprache berechnet wird: Hinweis mit mitlaufenden Sekunden.
// Bei langen Texten zusätzlich: wie viele Sätze fertig sind und ab wann es
// losgeht (Vorpuffer), während der Wiedergabe: welcher Satz gerade spielt.
let genTimer = null;
let genRender = null;
let progress = null;
function progressText() {
  const p = progress;
  if (!p || p.total < 2) return "";
  if (!p.playing) {
    return `${p.done} von ${p.total} Abschnitten fertig` +
      (p.needed > 1 ? (p.needed >= p.total ? " · Start, sobald alles fertig ist"
                                           : ` · Start, sobald ${p.needed} fertig sind`) : "") +
      (p.workers > 1 ? ` · ${p.workers} Prozesse` : "");
  }
  return `Abschnitt ${p.playing} von ${p.total} · ${p.done} fertig` +
    (p.done <= p.playing && p.playing < p.total ? " · nächster rechnet noch" : "");
}
/* ------------------------------------------- Aktivitätsfenster (oben)
   Alles, was gerade passiert, landet hier: Vorlesen, Stimme erstellen,
   YouTube, Aufwärmen. Oben die aktuelle Aktion (wird laufend aktualisiert),
   darunter die zwei davor; angetippt der ganze Verlauf (letzte 60). */
const statusLines = [];  // [{key, text, time, err}]
function statusSet(key, text, err = false) {
  const now = new Date().toLocaleTimeString("de-DE", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  const same = statusLines.findIndex((l) => l.key === key);
  if (same === 0) {
    statusLines[0].text = text;
    statusLines[0].err = err;
  } else {
    if (same > 0 && statusLines[same].text === text) return;  // schon gemeldet
    statusLines.unshift({ key, text, time: now, err });
    statusLines.length = Math.min(statusLines.length, 60);
  }
  renderStatus();
}
// Nächster Schritt (oberste Zeile): laufende Aufträge (Stimme erstellen,
// YouTube) vor Abschnitten des Vorlesens vor der Chat-Warteschlange
const nextBy = {};
function setNext(source, text) {
  if (text) nextBy[source] = text; else delete nextBy[source];
  renderStatus();
}
// Was gerade läuft (Stimme erstellen, YouTube, Aufwärmen …) bleibt oben
// stehen – mit Laufzeit –, auch wenn darunter neue Meldungen anderer
// Aufträge kommen. Sonst rutscht z. B. „Stimme trennen“ nach unten weg.
const runningJobs = {};  // key -> {text, since}
let warmCancelStage = 0;  // 1 = sanft abgebrochen, nächster Klick beendet die Prozesse
function setRunning(key, text) {
  if (key === "warm" && !text) warmCancelStage = 0;
  if (text) {
    const cur = runningJobs[key];
    runningJobs[key] = { text, since: cur && cur.text === text ? cur.since : Date.now() };
  } else delete runningJobs[key];
  renderStatus();
}
function fmtRun(ms) {
  const s = Math.max(0, Math.round(ms / 1000));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}
setInterval(() => { if (Object.keys(runningJobs).length) renderStatus(); }, 1000);

function renderStatus() {
  const box = document.getElementById("status-log");
  if (!box) return;
  const open = document.getElementById("activity").classList.contains("open");
  const next = nextBy.progress || nextBy.queue || "";  // Chat: wer als Nächstes dran ist
  box.innerHTML = "";
  const runs = Object.entries(runningJobs);
  // „als Nächstes“ über den laufenden Aufträgen: was ohne Unterbrechung als
  // Nächstes kommt (Schritt des Auftrags bzw. nächste Chat-Nachricht)
  const nexts = runs.filter(([key]) => nextBy[key]).map(([key]) => nextBy[key]);
  if (next) nexts.push(next);
  for (const text of nexts) {
    const div = document.createElement("div");
    div.className = "line next";
    const t = document.createElement("span");
    t.className = "time";
    t.textContent = "als Nächstes";
    div.append(t, document.createTextNode(text));
    box.append(div);
  }
  for (const [key, r] of runs) {
    const div = document.createElement("div");
    div.className = "line running";
    const t = document.createElement("span");
    t.className = "time";
    t.textContent = "läuft " + fmtRun(Date.now() - r.since);
    div.append(t, document.createTextNode(r.text));
    if (key === "warm") {  // Aufwärmen abbrechen: erst sanft, dann hart
      const x = document.createElement("button");
      x.type = "button";
      x.className = "run-cancel";
      const hard = warmCancelStage >= 1;
      x.textContent = hard ? "⛔ Prozesse beenden" : "✕ abbrechen";
      x.title = hard
        ? "Qwen-/Pocket-Rechenprozesse sofort beenden (auch laufende Sätze) – sie starten beim nächsten Auftrag frisch"
        : "Aufwärmen abbrechen – nichts Neues mehr aufwärmen, laufende Sätze rechnen noch zu Ende";
      x.addEventListener("click", async (ev) => {
        ev.stopPropagation();  // nicht den Verlauf auf-/zuklappen
        x.disabled = true;
        const res = await fetch("/api/warm_cancel", { method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ hard }) }).catch(() => null);
        const ok = res && res.ok;
        if (ok && !hard) warmCancelStage = 1;  // läuft es weiter: nächster Klick ist hart
        statusSet("warmcancel:" + Date.now(), !ok ? "Abbrechen fehlgeschlagen"
          : hard ? "Rechenprozesse beendet – Aufwärmen gestoppt"
          : "Aufwärmen abgebrochen – laufende Sätze rechnen noch zu Ende (hängt es: nochmal klicken = hart)", !ok);
        renderStatus();
      });
      div.append(x);
    }
    box.append(div);
  }
  const free = Math.max(1, 6 - runs.length - nexts.length);
  // die Zeile, die oben schon als „läuft“ steht, nicht doppelt zeigen
  const runTexts = new Set(runs.map(([, r]) => r.text));
  statusLines.filter((l) => !runTexts.has(l.text)).slice(0, open ? 60 : free).forEach((l, k) => {
    const div = document.createElement("div");
    // läuft etwas, ist das oben das Aktuelle – der Verlauf ist dann Vergangenheit
    div.className = "line" + (k === 0 && !runs.length ? " current" : " past") + (l.err ? " err" : "");
    const t = document.createElement("span");
    t.className = "time";
    t.textContent = l.time;
    div.append(t, document.createTextNode(l.text));
    box.append(div);
  });
}
document.getElementById("status-log").addEventListener("click", () => {
  document.getElementById("activity").classList.toggle("open");
  renderStatus();
});
// Bekannte Abläufe: nach welcher Meldung kommt welcher Schritt?
const NEXT_STEPS = {
  clone: [
    [/Gestartet|Ton aus dem Video|aus der Datei schneiden/, "Pegel prüfen, Stimme von Musik trennen"],
    [/Quelle:/, "Stimme von Musik trennen"],
    [/Eigene Aufnahme/, "Abschreiben (Whisper)"],
    [/trennen|Enthallt|Enthallung|^Stimme:/, "Abschreiben (Whisper)"],
    [/Abschreiben/, "Sprache erkennen"],
    [/Sprache erkannt|Spracherkennung/, "erkannten Text prüfen"],
    [/Erkannt \(/, "beste Ausschnitte wählen"],
    [/Abschnitte wählen|ohne saubere Pause/, "fertigstellen"],
    [/Erzeuge \d+ (deutsche|englische) Varianten|(Deutsche|Englische) Variante \d+ von/, "weitere Varianten"],
    [/Fertig|Vorlagen \(DE\)/, ""],
  ],
  yt: [
    [/Hole Video-Infos|Original:/, "Video laden"],
    [/Lade Video|Wandle Video/, "Text besorgen (Untertitel oder Whisper)"],
    [/Untertitel|Abschreiben|schreibe selbst ab/, "übersetzen"],
    [/Übersetze|Übersetzer|Opus-MT|LLM/, "vertonen"],
    [/^Fertig: \d+ Sätze$/, "vertonen"],
    [/Sprecherwechsel|Vertone/, "deutsche Tonspur bauen"],
    [/baue deutsche Tonspur/, "Tonspur ins Video setzen"],
    [/Setze Tonspur/, "fertig – Video bereitstellen"],
    [/^Fertig: .*Versatz/, ""],
  ],
};
function nextFromLog(kind, line) {
  for (const [rx, text] of NEXT_STEPS[kind] || []) if (rx.test(line)) return text;
  return null;
}
// Meldungen aus Hintergrund-Aufträgen (Server-Log-Zeilen) übernehmen:
// gleiche Zeile mit anderen Zahlen (Fortschritt) aktualisiert die vorige
function statusFromJob(prefix, lines, seen, raw) {
  for (const line of lines || []) {
    if (seen.has(line)) continue;
    seen.add(line);
    statusSet(prefix + ":" + line.replace(/\d+([.,]\d+)?/g, "#"), line);
  }
  // nächster Schritt aus der letzten Meldung des Auftrags (ohne Namens-Vorsatz)
  const last = (raw || [])[(raw || []).length - 1];
  if (last !== undefined) {
    const kind = prefix === "clone" ? "clone" : "yt";
    const nxt = nextFromLog(kind, last);
    if (nxt !== null) setNext(prefix, nxt);
  }
}
window.statusSet = statusSet;
window.statusFromJob = statusFromJob;
window.setNext = setNext;
let actionSeq = 0;  // jede neue Nachricht = neue Zeile

let speakingMsg = null;
function renderNowProgress() {
  if (!speakingMsg) return;
  const pt = progressText();
  statusSet("speak" + actionSeq, `Spricht: ${speakingMsg.username}` + (pt ? ` · ${pt}` : ""));
}
function showGenerating(msg) {
  stopGenerating();
  progress = null;
  const started = msg.ts || Date.now();  // nach Tab neu öffnen: echte Startzeit vom Server
  actionSeq += 1;
  const key = "gen" + actionSeq;
  speakingMsg = null;
  // Text der Nachricht im Textfeld, Status im Statusfeld darüber
  el.now.innerHTML = "";
  const user = document.createElement("span");
  user.className = "user";
  user.textContent = msg.username;
  el.now.append(user, document.createTextNode(": " + msg.text));
  const render = () => {
    const s = Math.floor((Date.now() - started) / 1000);
    const pt = progressText();
    statusSet(key, `Erzeuge Sprache für ${msg.username} … ${s} s` + (pt ? ` · ${pt}` : ""));
  };
  render();
  genRender = render;
  genTimer = setInterval(render, 1000);
}
function stopGenerating() {
  clearInterval(genTimer);
  genTimer = null;
  genRender = null;
}

function showNow(msg) {
  el.now.innerHTML = "";
  const user = document.createElement("span");
  user.className = "user";
  user.textContent = msg.username;
  el.now.append(user, document.createTextNode(": " + msg.text));
  speakingMsg = msg;
  renderNowProgress();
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
    // für Zusatzmodule (YouTube vorlesen)
    window.dispatchEvent(new CustomEvent("tts-event", { detail: msg }));
    switch (msg.type) {
      case "generating":
        showGenerating(msg);
        break;
      case "progress":
        progress = msg;
        if (genRender) genRender(); else renderNowProgress();
        setNext("progress", msg.total > 1 && msg.playing && msg.playing < msg.total
          ? `Abschnitt ${msg.playing + 1} von ${msg.total}` + (msg.done > msg.playing ? " (fertig gerechnet)" : " (rechnet noch)")
          : null);
        break;
      case "queue":
        setNext("queue", msg.size > 0 && msg.next
          ? `${msg.next.username}: ${msg.next.text}` + (msg.size > 1 ? ` (+${msg.size - 1} wartend)` : "")
          : null);
        break;
      case "speak":
        stopGenerating();
        showPerf(msg.perf);
        speaking = true;
        updateSkipButton();
        showNow(msg);
        break;
      case "done":
        if (msg.perf) showPerf(msg.perf);
        if (speakingMsg) statusSet("done" + actionSeq, `Fertig: ${speakingMsg.username}`);
        speakingMsg = null;
        setNext("progress", null);
        // fällt durch
      case "stop_audio":
        if (msg.type === "stop_audio" && (speakingMsg || genTimer)) statusSet("stop" + actionSeq, "Abgebrochen");
        speakingMsg = null;
        stopGenerating();
        speaking = false;
        updateSkipButton();
        el.now.textContent = "–";
        progress = null;
        endTestText();
        break;
      case "status":
        applyStatus(msg);
        break;
      case "paused":
        if (msg.paused !== paused) { actionSeq += 1; statusSet("pause" + actionSeq, msg.paused ? "Pausiert" : "Fortgesetzt"); }
        setPaused(msg.paused);
        break;
      case "voices_changed":
        refreshStatus();
        loadCloneList();
        if ($("fold-voices").open) loadVoiceCatalog();
        if (window.overviewReload) window.overviewReload();
        break;
      case "error":
        statusSet("err" + actionSeq, "Fehler: " + (msg.message || ""));
        speakingMsg = null;
        stopGenerating();
        el.now.textContent = "–";
        showError(msg.message);
        endTestText();
        break;
    }
  };
}

/* ---------------------------------------------------------------- Status */
// Überspringen geht auch ohne laufenden Chat, z. B. bei einem Testtext.
let running = false;
let speaking = false;
function updateSkipButton() { el.skip.disabled = !running && !speaking; }

let paused = false;
function setPaused(p) {
  paused = !!p;
  el.pause.textContent = paused ? "▶ Weiter" : "⏸ Pause";
  el.pause.classList.toggle("running", paused);
  el.pause.title = paused
    ? "Vorlesen fortsetzen – es geht an derselben Stelle weiter"
    : "Vorlesen anhalten/fortsetzen – Chat und Testtext";
}

// Aufwärmen im Aktivitätsfenster: Beginn und Ende als eine Zeile
// Schalter DE/EN oben: Ausgabesprache für Qwen und ZONOS3
let outputLang = "de";
function showLang(lang) {
  outputLang = lang;
  for (const b of document.querySelectorAll("#out-lang button")) {
    b.classList.toggle("on", b.dataset.lang === lang);
  }
}
for (const b of document.querySelectorAll("#out-lang button")) {
  b.addEventListener("click", async () => {
    showLang(b.dataset.lang);
    updateStdButton();
    const res = await fetch("/api/output_lang", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ lang: b.dataset.lang }),
    }).catch(() => null);
    if (res && res.ok) statusSet("lang:" + Date.now(), b.dataset.lang === "en"
      ? "Ausgabe jetzt Englisch (Qwen, ZONOS3)" : "Ausgabe jetzt Deutsch");
    else showError("Umschalten der Sprache fehlgeschlagen.");
  });
}

let warmingLine = null;  // {key, name, since}
let warmPauseKey = null;
function showWarming(s) {
  if (s.warm_paused && !warmPauseKey) {
    warmPauseKey = "warmpause:" + Date.now();
    statusSet(warmPauseKey, "Aufwärmen pausiert – Vorlesen hat Vorrang …");
  } else if (!s.warm_paused && warmPauseKey) {
    statusSet(warmPauseKey, "Aufwärmen fortgesetzt (Pause im Chat)");
    warmPauseKey = null;
  }
  const name = s.warming ? (s.warming_voice || "Stimme") : "";
  if (warmingLine && warmingLine.name !== name) {
    const secs = Math.round((Date.now() - warmingLine.since) / 1000);
    statusSet(warmingLine.key, `Aufgewärmt: ${warmingLine.name}` + (secs > 1 ? ` (${secs} s)` : ""));
    warmingLine = null;
  }
  if (name && !warmingLine) {
    warmingLine = { key: "warm:" + Date.now(), name, since: Date.now() };
    statusSet(warmingLine.key, `Stimme wird aufgewärmt: ${name} …`);
  }
  setRunning("warm", name ? `Aufwärmen: ${name}` + (s.warm_paused ? " (pausiert – Vorlesen hat Vorrang)" : "")
    : s.warm_bg ? "Aufwärmen im Hintergrund" + (s.warm_paused ? " (pausiert – Vorlesen hat Vorrang)" : " …") : null);
}

function applyStatus(s) {
  el.dot.className = "dot " + (s.connected ? "ok" : s.running ? "warn" : "");
  el.statusText.textContent = s.connected
    ? `Verbunden mit #${s.channel}`
    : s.running ? "Verbinde …" : "Nicht verbunden";
  showWarming(s);
  if (s.output_lang) { showLang(s.output_lang); updateStdButton(); }
  el.startstop.textContent = s.running ? "Vorlesen stoppen" : "Vorlesen starten";
  el.startstop.classList.toggle("running", s.running);
  running = s.running;
  if (typeof s.paused === "boolean") setPaused(s.paused);
  // Rückfall: "fertig" über die WebSocket verpasst (z. B. Verbindung kurz weg)
  if (testActive && s.test_active === false && Date.now() - testSince > 4000) endTestText();
  // Tab neu geöffnet, während ein Testtext läuft: Knöpfe wieder sperren
  if (!testActive && s.test_active === true) { testActive = true; sayBusy = true; testSince = Date.now(); }
  updateSkipButton();
  updateSayButton();
  if (typeof s.voice === "string") el.voice.dataset.active = s.voice;
  if (typeof s.standard_voice === "string") stdVoiceKey = s.standard_voice;
  fillVoices(s.voices || []);
  if (Array.isArray(s.warm)) { renderWarm(s.warm); updateStdButton(); }
  if (s.workers) fillWorkers(s.workers);
  if (s.last_perf && !el.perf.textContent) showPerf(s.last_perf);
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
// Standardstimme: nur Qwen-/Pocket-Stimmen (Kokoro ist ohnehin sofort da)
function fillStandardVoices(voices) {
  const sel = $("standard_voice");
  if (!sel || document.activeElement === sel) return;
  const list = voices.filter((v) => v.qwen || v.pocket);
  const sig = JSON.stringify(list.map((v) => [v.key, v.label]));
  if (sel.dataset.sig === sig) return;
  sel.dataset.sig = sig;
  const want = sel.dataset.selected || sel.value;
  sel.innerHTML = "";
  const none = document.createElement("option");
  none.value = "";
  none.textContent = "– keine –";
  sel.append(none);
  for (const v of list) {
    const o = document.createElement("option");
    o.value = v.key;
    o.textContent = v.label;
    sel.append(o);
  }
  sel.value = list.some((v) => v.key === want) ? want : "";
}

// Liste der aufgewärmten Stimmen unter dem Standard-Knopf; antippen = verwenden
// Aufgewärmte Stimmen: Anzeige in der Liste "Alle Stimmen" (static/overview.js)
let lastWarm = [];
function renderWarm(list) {
  lastWarm = list;
  if (window.overviewSetWarm) window.overviewSetWarm(list, el.voice.dataset.active || "", stdVoiceKey);
}

// Knopf oben: Standardstimme (im Hintergrund warm) direkt verwenden
let stdVoiceKey = "";
let lastVoices = [];
function updateStdButton() {
  const btn = $("std-voice");
  if (!btn) return;
  // aktive Stimme immer sichtbar (auch bei eingeklappter Liste)
  const cur = $("voice-current");
  if (cur) {
    const a = lastVoices.find((x) => x.key === (el.voice.dataset.active || ""));
    cur.textContent = a ? a.label : "–";
    const w = a && lastWarm.find((x) => x.key === a.key);
    cur.classList.toggle("warm", !!w);
    cur.title = a ? (w ? "Aktive Stimme – aufgewärmt" : "Aktive Stimme – noch nicht aufgewärmt") : "";
    // EN an, aber Kokoro/Pocket: spricht trotzdem deutsch – Hinweis zeigen
    const hint = $("voice-lang-hint");
    if (hint) hint.classList.toggle("hidden", !(outputLang === "en" && a && !a.qwen && !a.ext));
  }
  const v = lastVoices.find((x) => x.key === stdVoiceKey);
  if (!stdVoiceKey || !v) {
    btn.disabled = true;
    btn.classList.remove("active");
    btn.textContent = "★ Keine Standardstimme festgelegt";
    return;
  }
  const active = (el.voice.dataset.active || "") === stdVoiceKey;
  btn.disabled = false;
  btn.classList.toggle("active", active);
  btn.textContent = `★ Standard: ${v.label}` + (active ? " · aktiv" : "");
}
$("std-voice").addEventListener("click", () => {
  if (!stdVoiceKey) return;
  el.voice.value = stdVoiceKey;
  el.voice.dataset.selected = stdVoiceKey;
  el.voice.dispatchEvent(new Event("change"));
  applyNow($("std-voice"), "/api/apply/voice").then(updateStdButton);
});

function fillVoices(voices) {
  lastVoices = voices;
  fillStandardVoices(voices);
  updateStdButton();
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
    opt.dataset.defaultLabel = v.default_label || v.label;
    opt.dataset.name = v.name || v.label;  // ohne Kommentar (fürs Umbenennen)
    opt.dataset.qwen = v.qwen ? "1" : "";
    opt.dataset.styleable = v.styleable ? "1" : "";
    opt.dataset.pocket = v.pocket ? "1" : "";
    el.voice.append(opt);
  }
  if (voices.some((v) => v.key === selected)) el.voice.value = selected;
  updateTemperatureRow();
  renderVoicePool(voices);
}

// Stimmen-Wechsel: Auswahl aus Kokoro- und Pocket-Stimmen
let poolSelected = [];
function renderVoicePool(voices) {
  // Aufklappliste mit Häkchen (mehrere Stimmen wählbar)
  if (!el.pool) return;
  const list = voices.filter((v) => !v.qwen);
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

// Betonungs-Regler nur bei Qwen-Stimmen zeigen
function updateTemperatureRow() {
  const opt = el.voice.selectedOptions[0];
  el.temperatureRow.classList.toggle("hidden", !(opt && opt.dataset.qwen));
  el.styleRow.classList.toggle("hidden", !(opt && opt.dataset.styleable));
  el.styleCustom.classList.toggle("hidden", el.style.value !== "eigen");
  // Qwen: Presets grob per Anweisung, eigene Stimmen werden nachträglich gestreckt
  const qwen = !!(opt && opt.dataset.qwen), styleable = !!(opt && opt.dataset.styleable);
  const pocket = !!(opt && opt.dataset.pocket);
  el.speed.disabled = pocket;
  el.tempoRow.classList.toggle("hidden", !(qwen && !styleable));
  el.speedNote.classList.toggle("hidden", !qwen && !pocket);
  el.speedNote.textContent = pocket
    ? "Pocket TTS: kein Tempo-Regler, Tempo kommt aus der Stimme"
    : !qwen ? "" : styleable
    ? "Qwen: wirkt grob als Anweisung (langsamer/schneller), nicht exakt"
    : "Eigene Stimme: Tempo wird nachträglich angepasst – Verfahren unten wählbar";
}

// Leistung der letzten Ausgabe (Testtext oder Twitch), z. B.
// "Letzte Ausgabe: 7,4 s Rechenzeit für 2,1 s Audio · RTF 3,52 · Qwen 1.7B · Vivian"
const fmt = (n) => Number(n).toLocaleString("de-DE", { maximumFractionDigits: 2, minimumFractionDigits: 1 });
function showPerf(p) {
  if (!p) return;
  if (p.cached) {
    el.perf.innerHTML = `Letzte Ausgabe: <b>aus dem Zwischenspeicher</b> (sofort) · ${fmt(p.audio_s)} s Audio`;
    el.perf.append(" · " + p.voice);
    return;
  }
  let text = `Letzte Ausgabe: <b>${fmt(p.compute_s)} s</b> Rechenzeit für ${fmt(p.audio_s)} s Audio`;
  if (p.rtf != null) text += ` · RTF ${fmt(p.rtf)}`;
  if (p.decode_s >= 0.1) text += ` · davon Klang-Decoder ${fmt(p.decode_s)} s`;
  if (p.first_s != null && p.audio_s > 0 && p.compute_s - p.first_s > 0.5) text += ` · erster Ton nach ${fmt(p.first_s)} s`;
  if (p.load_s >= 1) text += ` · + ${fmt(p.load_s)} s Modell laden`;
  if (p.wait_s != null) text += ` · <b>${fmt(p.wait_s)} s</b> nach Eingang`;
  el.perf.innerHTML = text;
  el.perf.append(" · " + p.voice + (p.device ? ` · ${p.device}` : ""));
}

/* ------------------------------------------------------- Konfiguration */
let saveTimer = null;

function collectConfig(raw = false) {
  const c = {
    channel: cleanChannel(el.channel.value),
    voice: el.voice.value,
    volume: parseFloat(el.volume.value),
    speed: parseFloat(el.speed.value),
    read_username: el.readUser.checked,
    username_style: el.usernameStyle.value,
    read_emotes: el.readEmotes.checked,
    read_mentions: el.readMentions.checked,
    read_smileys: el.readSmileys.checked,
    keep_speakers_awake: el.keepAwake.checked,
    loudness_norm: el.loudness.checked,
    voice_pool_chat: el.poolChat.checked,
    chat_llm: el.chatLlm.checked,
    voice_pool_youtube: el.poolYt.checked,
    voice_pool: poolSelected,
    keepalive_level: parseFloat(el.keepaliveLevel.value),
    cooldown_seconds: parseInt(el.cooldown.value || "0", 10),
    queue_limit: parseInt(el.queueLimit.value || "1", 10),
    bot_blocklist: el.blocklist.value.split("\n").map((s) => s.trim()).filter(Boolean),
    pronunciations: $("pronunciations").value,
    warm_models: Number($("warm_models").value),
    warm_all: $("warm_all").checked,
    qwen_temperature: parseFloat(el.temperature.value),
    qwen_style: el.style.value,
    qwen_tempo: el.tempo.value,
    qwen_style_custom: el.styleCustom.value,
  };
  // Wiedergabe noch nicht übernommen: gespeicherte Werte mitschicken
  if (!raw && playDirty && playSaved) for (const k of PLAY_KEYS) c[k] = playSaved[k];
  return c;
}

// Wiedergabe: Änderungen erst mit „Übernehmen“ speichern (klar, wann sie greifen)
const PLAY_KEYS = ["volume", "speed", "qwen_temperature", "qwen_style", "qwen_style_custom", "qwen_tempo",
                   "loudness_norm", "keep_speakers_awake", "keepalive_level"];
let playSaved = null;
let playDirty = false;
function playUI() {
  const c = collectConfig(true);
  return Object.fromEntries(PLAY_KEYS.map((k) => [k, c[k]]));
}
function setPlayUI(v) {
  el.volume.value = v.volume;
  el.speed.value = v.speed;
  el.temperature.value = v.qwen_temperature ?? 0.9;
  el.style.value = v.qwen_style || "neutral";
  el.styleCustom.value = v.qwen_style_custom || "";
  el.tempo.value = v.qwen_tempo || "auto";
  el.loudness.checked = v.loudness_norm !== false;
  el.keepAwake.checked = !!v.keep_speakers_awake;
  el.keepaliveLevel.value = v.keepalive_level;
  updateTemperatureRow();
  updateSliderLabels();
  updateKeepaliveLabel();
}
function markPlayDirty() {
  playDirty = !!playSaved && PLAY_KEYS.some((k) => String(playUI()[k]) !== String(playSaved[k]));
  $("play-apply").disabled = !playDirty;
  $("play-discard").disabled = !playDirty;
  $("play-state").textContent = playDirty ? "Geändert – noch nicht übernommen" : "";
  $("play-state").classList.toggle("warn", playDirty);
}
$("play-apply").addEventListener("click", () => {
  playSaved = playUI();
  playDirty = false;
  saveConfig(true);
  markPlayDirty();
  $("play-state").textContent = "✓ Übernommen – gilt ab dem nächsten Satz";
  statusSet("play:" + Date.now(), "Wiedergabe-Einstellungen übernommen (gilt ab dem nächsten Satz)");
});
$("play-discard").addEventListener("click", () => {
  if (playSaved) setPlayUI(playSaved);
  markPlayDirty();
});

function saveConfig(now = false) {
  clearTimeout(saveTimer);
  saveTimer = setTimeout(async () => {
    const body = collectConfig();
    await fetch("/api/config", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
  }, now === true ? 0 : 300);
}

let pendingPlay = null;
function applyConfig(c) {
  pendingPlay = playDirty ? playUI() : null;
  fillShareInfo(c);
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
  el.loudness.checked = c.loudness_norm !== false;
  el.poolChat.checked = !!c.voice_pool_chat;
  el.chatLlm.checked = !!c.chat_llm;
  el.poolYt.checked = !!c.voice_pool_youtube;
  poolSelected = Array.isArray(c.voice_pool) ? c.voice_pool : [];
  if (el.pool) el.pool.querySelectorAll("input").forEach((cb) => { cb.checked = poolSelected.includes(cb.value); });
  updatePoolButton();
  el.keepaliveLevel.value = c.keepalive_level;
  el.cooldown.value = c.cooldown_seconds;
  el.queueLimit.value = c.queue_limit;
  el.blocklist.value = c.bot_blocklist.join("\n");
  $("pronunciations").value = c.pronunciations || "";
  $("warm_models").value = String(c.warm_models || 2);
  $("warm_all").checked = !!c.warm_all;
  $("warm_models").disabled = !!c.warm_all;
  $("standard_voice").dataset.selected = c.standard_voice || "";
  $("standard_voice").dataset.saved = c.standard_voice || "";
  stdVoiceKey = c.standard_voice || "";
  el.voice.dataset.active = c.voice || "";
  updateStdButton();
  $("standard_voice").value = c.standard_voice || "";
  voiceLabels = c.voice_labels || {};
  el.temperature.value = c.qwen_temperature ?? 0.9;
  el.style.value = c.qwen_style || "neutral";
  el.tempo.value = c.qwen_tempo || "auto";
  el.styleCustom.value = c.qwen_style_custom || "";
  updateTemperatureRow();
  updateSliderLabels();
  updateKeepaliveLabel();
  // gespeicherter Stand = was die Regler nach dem Laden zeigen
  const fresh = playDirty ? null : playUI();
  if (playDirty && pendingPlay) {  // eigene, nicht übernommene Änderungen behalten
    playSaved = playUI();
    setPlayUI(pendingPlay);
  } else playSaved = fresh;
  markPlayDirty();
}

function updateKeepaliveLabel() {
  const v = parseFloat(el.keepaliveLevel.value);
  el.keepaliveVal.textContent = v === 0 ? "aus" : v.toFixed(3);
}

el.keepaliveLevel.addEventListener("input", () => { updateKeepaliveLabel(); markPlayDirty(); });

function updateSliderLabels() {
  el.volumeVal.textContent = Math.round(parseFloat(el.volume.value) * 100) + " %";
  el.speedVal.textContent = parseFloat(el.speed.value).toFixed(2) + "\u00d7";
  el.temperatureVal.textContent = parseFloat(el.temperature.value).toFixed(2);
}

/* ---------------------------------------------------------------- Events */
for (const input of [el.channel, el.voice, el.readUser, el.usernameStyle, el.readEmotes,
                     el.readMentions, el.readSmileys, el.chatLlm, el.poolChat, el.poolYt, el.cooldown, el.queueLimit, el.blocklist]) {
  input.addEventListener("change", saveConfig);
}
el.voice.addEventListener("change", () => {
  el.voice.dataset.selected = el.voice.value;
  updateTemperatureRow();
  // Aufgewärmt wird erst bei „Wechseln“ (nicht schon beim Durchblättern der Liste)
});
el.style.addEventListener("change", () => { updateTemperatureRow(); markPlayDirty(); });
el.tempo.addEventListener("change", markPlayDirty);
el.styleCustom.addEventListener("input", markPlayDirty);
el.keepAwake.addEventListener("change", markPlayDirty);
el.loudness.addEventListener("change", markPlayDirty);

// Ganzen Twitch-Link einfügen können: https://www.twitch.tv/name -> name
function cleanChannel(v) {
  v = (v || "").trim();
  const m = v.match(/twitch\.tv\/(?:(?:popout|moderator|embed)\/)?([A-Za-z0-9_]{2,25})/i);
  if (m) v = m[1];
  return v.replace(/^[@#]+/, "").trim().toLowerCase();
}
el.channel.addEventListener("input", () => {
  if (/twitch\.tv\/[A-Za-z0-9_]{2,}|^[@#]/i.test(el.channel.value)) el.channel.value = cleanChannel(el.channel.value);
});
el.channel.addEventListener("change", setMediaSession);
for (const slider of [el.volume, el.speed, el.temperature]) {
  slider.addEventListener("input", () => { updateSliderLabels(); markPlayDirty(); });
}

el.skip.addEventListener("click", () => fetch("/api/skip", { method: "POST" }));
document.getElementById("emergency").addEventListener("click", async () => {
  if (!confirm("Not-Aus: Alles Laufende sofort abbrechen (YouTube-Vertonung, Testtexte, " +
               "Warteschlange) und die Rechenprozesse neu starten?")) return;
  const res = await fetch("/api/emergency_stop", { method: "POST" }).catch(() => null);
  if (res && res.ok) {
    hideError();
    testActive = false; sayBusy = false; updateSayButton();
    window.dispatchEvent(new CustomEvent("tts-emergency"));
  } else {
    showError("Not-Aus fehlgeschlagen – Container neu starten.");
  }
});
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

/* Stimme umbenennen: eigener Anzeigename, leer = Standardname */
let voiceLabels = {};

el.renameVoice.addEventListener("click", async () => {
  const opt = el.voice.selectedOptions[0];
  if (!opt) return;
  const name = window.prompt(
    `Neuer Name für diese Stimme (leer lassen = Standard):\n${opt.dataset.defaultLabel}`,
    opt.dataset.name || opt.textContent,
  );
  if (name === null) return; // abgebrochen
  const labels = { ...voiceLabels };
  if (name.trim() && name.trim() !== opt.dataset.defaultLabel) labels[opt.value] = name.trim();
  else delete labels[opt.value];
  const res = await fetch("/api/config", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ voice_labels: labels }),
  });
  if (res.ok) {
    voiceLabels = (await res.json()).voice_labels || {};
    refreshStatus();
    if (window.overviewReload) window.overviewReload();
  } else {
    showError("Umbenennen fehlgeschlagen");
  }
});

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

/* ------------------------------------------------------------- Testtext */
// Testtext nur, wenn der Chat nicht vorgelesen wird
let sayBusy = false;
let testActive = false;  // Testtext wird erzeugt/gespielt -> Knopf gesperrt
let testSince = 0;
function endTestText() {
  if (!testActive) return;
  testActive = false;
  sayBusy = false;
  updateSayButton();
}
function updateSayButton() {
  el.sayBtn.disabled = running || sayBusy;
  el.sayDelayed.disabled = running || sayBusy;
  el.sayText.disabled = running;
  el.sayHint.classList.toggle("hidden", !running);
}

el.sayBtn.addEventListener("click", () => sayTest("direct"));
el.sayDelayed.addEventListener("click", () => sayTest(el.sayPrebuffer.value));
// Aussprache-Liste: speichern bei Änderung, Probe mit der eingestellten Stimme
$("pronunciations").addEventListener("change", saveConfig);
$("warm_models").addEventListener("change", saveConfig);
$("warm_all").addEventListener("change", () => {
  $("warm_models").disabled = $("warm_all").checked;
  saveConfig();
});
// Standardstimme: Auswahl merken, erst „Übernehmen & aufwärmen“ speichert
$("standard_voice").addEventListener("change", () => {
  const sel = $("standard_voice");
  sel.dataset.selected = sel.value;
  $("standard-info").textContent = sel.value === (sel.dataset.saved || "") ? "" : "noch nicht übernommen";
});
$("standard-apply").addEventListener("click", async () => {
  const sel = $("standard_voice"), btn = $("standard-apply"), info = $("standard-info");
  btn.disabled = true;
  const res = await fetch("/api/standard_voice", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ voice: sel.value }),
  }).catch(() => null);
  const data = res ? await res.json().catch(() => ({})) : {};
  if (!res || !res.ok) {
    showError(data.detail || "Standardstimme konnte nicht übernommen werden.");
    btn.disabled = false;
    return;
  }
  hideError();
  sel.dataset.saved = sel.value;
  stdVoiceKey = sel.value;
  updateStdButton();
  if (!data.warming) { info.textContent = "keine Standardstimme"; btn.disabled = false; return; }
  info.textContent = "wird aufgewärmt …" + (data.note ? " " + data.note : "");
  // fertig, sobald der Server kein Aufwärmen mehr meldet
  await new Promise((r) => setTimeout(r, 1500));
  for (let k = 0; k < 600; k++) {
    const st = await fetch("/api/status").then((r) => r.json()).catch(() => null);
    if (st && !st.warming) break;
    await new Promise((r) => setTimeout(r, 2000));
  }
  info.textContent = "✓ übernommen und warm";
  btn.disabled = false;
});
$("pron-play").addEventListener("click", () => sayTest("direct", $("pron-test").value));
$("pron-test").addEventListener("keydown", (ev) => {
  if (ev.key === "Enter") { ev.preventDefault(); sayTest("direct", $("pron-test").value); }
});

async function sayTest(prebuffer, override) {
  const text = (override !== undefined ? override : el.sayText.value).trim();
  if (!text) { (override !== undefined ? $("pron-test") : el.sayText).focus(); return; }
  if (running) return;
  ensureAudio(); // Nutzer-Geste: löst die Autoplay-Sperre des Browsers
  sayBusy = true;
  // schon vor der Anfrage: ein sehr schnelles "fertig"/"Fehler" vom Server
  // käme sonst vor der Antwort an und der Knopf bliebe gesperrt
  testActive = true;
  testSince = Date.now();
  updateSayButton();
  try {
    // Aktuelle Stimme/Geschwindigkeit sofort speichern, nicht erst nach 300 ms
    clearTimeout(saveTimer);
    await fetch("/api/config", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(collectConfig()),
    });
    const res = await fetch("/api/say", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text, prebuffer }),
    });
    if (!res.ok) {
      const body = await res.json().catch(() => ({}));
      showError(body.detail || res.statusText);
      sayBusy = false;
      testActive = false;
    } else {
      hideError();
      // gesperrt bis "fertig", "abgebrochen" oder Fehler; sofort Rückmeldung, bis der Server "Erzeuge Sprache" meldet
      if (!genTimer && !speaking) showGenerating({ username: "Test", text });
    }
  } catch (e) {
    showError("Vorlesen fehlgeschlagen: " + e);
    sayBusy = false;
    testActive = false;
  } finally {
    updateSayButton();
  }
}

el.sayCancel.addEventListener("click", () => fetch("/api/say/cancel", { method: "POST" }));

// Hörprobe: fester Satz, gleiche Sperre wie beim Testtext
const previewBtn = document.getElementById("preview-voice");
previewBtn.addEventListener("click", async () => {
  if (running) { showError("Hörprobe geht nur, solange der Chat nicht vorgelesen wird."); return; }
  ensureAudio();
  previewBtn.disabled = true;
  try {
    clearTimeout(saveTimer);
    await fetch("/api/config", {
      method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(collectConfig()),
    });
    const res = await fetch("/api/preview", { method: "POST" });
    if (!res.ok) {
      const body = await res.json().catch(() => ({}));
      showError(body.detail || res.statusText);
    } else hideError();
  } catch (e) {
    showError("Hörprobe fehlgeschlagen: " + e);
  } finally {
    previewBtn.disabled = false;
  }
});

// Strg+Enter (bzw. Cmd+Enter) im Textfeld = Vorlesen
el.sayText.addEventListener("keydown", (ev) => {
  if (ev.key === "Enter" && (ev.ctrlKey || ev.metaKey)) {
    ev.preventDefault();
    sayTest("direct");
  }
});

/* ------------------------------------------------ Eigene Stimme erstellen */
let clonePoll = null;

let cloneSeen = new Set(), cloneJobId = "", cloneFollow = false;
function showCloneStatus(job) {
  // Fortschritt ins gemeinsame Aktivitätsfenster (kein eigenes Ausgabefeld).
  // Nur Läufe, die diese Seite miterlebt – alte nicht beim Neuladen wiederholen.
  const id = `${job.name || ""}|${(job.log || [])[0] || ""}`;
  if (id !== cloneJobId) { cloneJobId = id; cloneSeen = new Set(); cloneFollow = !!job.running; }
  if (job.running) cloneFollow = true;
  if (!cloneFollow) {
    el.cloneStart.disabled = false;
    el.cloneStart.textContent = "Sätze heraussuchen →";
    if (job.result && job.result.name === job.name && el.cloneResult.dataset.name !== job.result.name) {
      el.cloneText.value = job.result.text || "";
      el.cloneResult.dataset.name = job.result.name;
      loadCandidates(job.result.name);
      el.cloneResult.classList.remove("hidden");
    }
    return;
  }
  const who = job.name ? `Stimme „${job.name}“: ` : "";
  statusFromJob("clone", (job.log || []).map((l) => who + l), cloneSeen, job.log);
  if (!job.running) setNext("clone", null);
  const lastStep = (job.log || [])[(job.log || []).length - 1];
  setRunning("clone", job.running && lastStep ? who + lastStep : null);
  if (job.error && !cloneSeen.has("E:" + job.error)) {
    cloneSeen.add("E:" + job.error);
    statusSet("clone-err", who + "Fehler: " + job.error, true);
  }
  el.cloneStart.disabled = !!job.running;
  el.cloneStart.textContent = job.running ? `Bearbeite „${job.name}“ …` : "Sätze heraussuchen →";
  // Ergebnis nur zeigen, wenn es zu diesem Auftrag gehört (beim Eindeutschen
  // einer anderen Stimme bleibt die Ansicht bei der gerade bearbeiteten)
  if (job.result && job.result.name === job.name) {
    const r = job.result;
    if (r.mode !== "saetze") {
      const used = `Stimme „${r.name}“: verwendet ${r.start}–${r.end} s (${r.seconds} s) aus der Aufnahme`;
      if (!cloneSeen.has(used)) { cloneSeen.add(used); statusSet("clone-used", used); }
    }
    if (el.cloneResult.dataset.name !== r.name) {
      el.cloneText.value = r.text || "";
      el.cloneResult.dataset.name = r.name;
      loadCandidates(r.name);
    }
    el.cloneResult.classList.remove("hidden");
  }
}

async function pollClone() {
  const job = await fetch("/api/clone").then((r) => r.json()).catch(() => null);
  if (!job) return;
  showCloneStatus(job);
  if (!job.running) {
    clearInterval(clonePoll);
    clonePoll = null;
    refreshStatus();
    // neu erzeugte (deutsche) Ausschnitte anzeigen
    if (el.cloneResult.dataset.name && !el.cloneResult.classList.contains("hidden")) {
      loadCandidates(el.cloneResult.dataset.name);
    }
    $("clone-variants").disabled = false;
  }
}

// ④ Varianten in der Zielsprache erzeugen (Qwen spricht einen Übungstext mit
// der Vorlage, 6 Temperaturen): DE gegen englischen Akzent, EN gezielt englisch
let varLang = "de";
function setVarLang(lang) {
  varLang = lang === "en" ? "en" : "de";
  for (const b of document.querySelectorAll(".var-lang button")) b.classList.toggle("on", b.dataset.lang === varLang);
}
for (const b of document.querySelectorAll(".var-lang button")) b.addEventListener("click", () => setVarLang(b.dataset.lang));
let varModel = "1.7b";
function setVarModel(m, available) {
  if (available) {
    for (const b of document.querySelectorAll(".var-model button")) {
      b.disabled = !available.includes(b.dataset.model);
      b.title = b.disabled ? "Für diese Stimme nicht verfügbar" : "";
    }
    if (!available.includes(m)) m = available[available.length - 1] || m;
  }
  varModel = m;
  for (const b of document.querySelectorAll(".var-model button")) b.classList.toggle("on", b.dataset.model === varModel);
}
for (const b of document.querySelectorAll(".var-model button")) b.addEventListener("click", () => { if (!b.disabled) setVarModel(b.dataset.model); });
$("clone-variants").addEventListener("click", async () => {
  const name = el.cloneResult.dataset.name;
  if (!name) return;
  const btn = $("clone-variants");
  btn.disabled = true;
  const res = await fetch(`/api/clone/candidates/${encodeURIComponent(name)}/${varLang === "en" ? "englisch" : "deutsch"}?model=${varModel}`,
    { method: "POST" }).catch(() => null);
  if (!res || !res.ok) {
    const b = res ? await res.json().catch(() => ({})) : {};
    showError(b.detail || "Varianten konnten nicht gestartet werden.");
    btn.disabled = false;
    return;
  }
  hideError();
  if (!clonePoll) clonePoll = setInterval(pollClone, 1500);
  pollClone();
});
$("clone-restore").addEventListener("click", async () => {
  const name = el.cloneResult.dataset.name;
  if (!name) return;
  const res = await fetch(`/api/clone/sentences/${encodeURIComponent(name)}/restore`, { method: "POST" }).catch(() => null);
  const d = res ? await res.json().catch(() => ({})) : {};
  if (!res || !res.ok) { showError(d.detail || "Zurückholen fehlgeschlagen."); return; }
  hideError();
  el.cloneText.value = d.text || "";
  statusSet("clone-used", `Stimme „${name}“: wieder die gebaute Vorlage`);
  loadCandidates(name);
});
$("clone-back-sents").addEventListener("click", () => {
  $("clone-step2").scrollIntoView({ behavior: "smooth", block: "start" });
});
$("clone-tpl-preview").addEventListener("click", async () => {
  const name = el.cloneResult.dataset.name;
  if (!name) return;
  const btn = $("clone-tpl-preview");
  btn.disabled = true;
  let res = null;
  for (const size of ["0.6b", "1.7b"]) {
    res = await fetch("/api/preview", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ voice: `klon-${size}-${name}` }) }).catch(() => null);
    if (res && res.status !== 404 && res.status !== 400) break;
  }
  btn.disabled = false;
  if (!res || !res.ok) {
    const d = res ? await res.json().catch(() => ({})) : {};
    showError(d.detail || "Hörprobe fehlgeschlagen.");
  } else hideError();
});

async function startClone(overwrite = false) {
  const name = el.cloneName.value.trim().toLowerCase();
  const url = el.cloneUrl.value.trim();
  const file = el.cloneFile.files[0];
  if (!name) { showError("Bitte einen Namen für die Stimme eingeben."); el.cloneName.focus(); return; }
  if (!url && !file) { showError("Bitte einen Video-Link eingeben oder eine Datei auswählen."); return; }
  if (url && file) { showError("Bitte entweder Link oder Datei – nicht beides."); return; }
  hideError();
  const form = new FormData();
  form.append("name", name);
  form.append("overwrite", overwrite ? "true" : "false");
  if (url) form.append("url", url); else form.append("file", file);
  form.append("start", document.getElementById("clone-tstart").value.trim());
  form.append("end", document.getElementById("clone-tend").value.trim());
  form.append("singing", $("clone-singing").checked ? "true" : "false");
  el.cloneStart.disabled = true;
  el.cloneResult.classList.add("hidden");
  el.cloneResult.dataset.name = "";
  const res = await fetch("/api/clone", { method: "POST", body: form });
  if (res.status === 409) {
    const body = await res.json().catch(() => ({}));
    if (body.detail === "EXISTS") {
      if (window.confirm(`Die Stimme „${name}“ gibt es schon. Überschreiben?`)) return startClone(true);
      el.cloneStart.disabled = false;
      return;
    }
    showError(body.detail || "Läuft bereits.");
  } else if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    showError(body.detail || res.statusText);
    el.cloneStart.disabled = false;
    return;
  }
  // Gestartet: Eingaben leeren, damit die nächste Stimme frisch beginnt
  if (res.ok) clearCloneInputs();
  showCloneStatus(await res.json().catch(() => ({ running: true, name, log: [] })));
  if (!clonePoll) clonePoll = setInterval(pollClone, 1500);
}

function clearCloneInputs() {
  el.cloneUrl.value = "";
  clearCloneFile();
  el.cloneName.value = "";
  $("clone-tstart").value = "";
  $("clone-tend").value = "";
  $("clone-singing").checked = false;
}

el.cloneStart.addEventListener("click", () => startClone(false));
// Link und Datei schließen sich aus: das eine wählen leert das andere
const fileClear = $("clone-file-clear");
function syncFileClear() { fileClear.classList.toggle("hidden", !el.cloneFile.files.length); }
function clearCloneFile() { el.cloneFile.value = ""; syncFileClear(); }
fileClear.addEventListener("click", clearCloneFile);
el.cloneFile.addEventListener("change", () => { if (el.cloneFile.files.length) el.cloneUrl.value = ""; syncFileClear(); });
el.cloneUrl.addEventListener("input", () => { if (el.cloneUrl.value.trim()) clearCloneFile(); });
syncFileClear();  // Browser stellen die Auswahl nach Neuladen teils wieder her
// ------------------------------------------- Aufnahme vom Gerätemikrofon
// 12 s aufnehmen und sofort als neue Stimme "aufnahmeNN" erstellen
// (umbenennen geht danach in der Stimmenliste). Browser erlauben das
// Mikrofon nur über HTTPS (oder localhost).
const REC_SECONDS = 12;
const recBtn = document.getElementById("clone-rec");
const recInfo = document.getElementById("clone-rec-info");

async function nextRecordingName() {
  const list = await fetch("/api/clone/voices").then((r) => r.json()).catch(() => []);
  let max = 0;
  for (const v of list || []) {
    const m = /^aufnahme(\d+)$/.exec(v.name);
    if (m) max = Math.max(max, parseInt(m[1], 10));
  }
  return "aufnahme" + String(max + 1).padStart(2, "0");
}

function recorderType() {
  if (!window.MediaRecorder) return null;
  for (const t of ["audio/mp4", "audio/webm;codecs=opus", "audio/webm", "audio/ogg;codecs=opus"]) {
    if (MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(t)) return t;
  }
  return "";  // Browser-Standard
}

async function submitRecording(blob, ext) {
  const name = await nextRecordingName();
  const form = new FormData();
  form.append("name", name);
  form.append("seconds", String(REC_SECONDS - 2));  // Vorlage etwas kürzer: Anfang/Ende frei wählbar
  form.append("overwrite", "false");
  form.append("direct", "true");  // Mikrofon: keine Musik, nicht trennen
  form.append("file", blob, `aufnahme${ext}`);
  el.cloneStart.disabled = true;
  el.cloneResult.classList.add("hidden");
  el.cloneResult.dataset.name = "";
  const res = await fetch("/api/clone", { method: "POST", body: form });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    showError(body.detail === "EXISTS" ? `„${name}“ gibt es schon.` : (body.detail || res.statusText));
    el.cloneStart.disabled = false;
    return;
  }
  recInfo.textContent += ` Stimme „${name}“ wird erstellt …`;
  showCloneStatus(await res.json().catch(() => ({ running: true, name, log: [] })));
  if (!clonePoll) clonePoll = setInterval(pollClone, 1500);
}

recBtn.addEventListener("click", async () => {
  if (!window.isSecureContext || !navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    showError("Mikrofon-Aufnahme geht im Browser nur über HTTPS. Alternative: mit der Sprachmemos-App " +
              "aufnehmen und oben unter „Datei hochladen“ auswählen.");
    return;
  }
  const type = recorderType();
  if (type === null) { showError("Dieser Browser kann nicht aufnehmen (MediaRecorder fehlt)."); return; }
  let stream;
  try {
    // Rohsignal: keine Rauschunterdrückung/Pegelautomatik – die verfälschen die Stimme
    stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: false, noiseSuppression: false, autoGainControl: false, channelCount: 1 },
    });
  } catch (e) {
    showError("Kein Zugriff aufs Mikrofon: " + (e.message || e));
    return;
  }
  hideError();
  // Pegel live messen (nur Anzeige): zu leise Aufnahmen fallen sofort auf
  let meter = null, peakDb = -100;
  try {
    const ctx = new (window.AudioContext || window.webkitAudioContext)();
    const an = ctx.createAnalyser();
    an.fftSize = 2048;
    ctx.createMediaStreamSource(stream).connect(an);
    const buf = new Float32Array(an.fftSize);
    meter = { ctx, read() {
      an.getFloatTimeDomainData(buf);
      let p = 0;
      for (const v of buf) p = Math.max(p, Math.abs(v));
      const db = 20 * Math.log10(Math.max(p, 1e-6));
      peakDb = Math.max(peakDb, db);
      return db;
    } };
  } catch (e) { meter = null; }
  const rec = new MediaRecorder(stream, type ? { mimeType: type } : undefined);
  const parts = [];
  const started = Date.now();
  rec.ondataavailable = (ev) => { if (ev.data && ev.data.size) parts.push(ev.data); };
  rec.onstop = () => {
    stream.getTracks().forEach((t) => t.stop());
    if (meter) meter.ctx.close().catch(() => {});
    recBtn.disabled = false;
    recBtn.textContent = "🎙 Aufnahme (12 Sek.)";
    const mime = rec.mimeType || type || "audio/webm";
    const ext = mime.includes("mp4") ? ".m4a" : mime.includes("ogg") ? ".ogg" : ".webm";
    const blob = new Blob(parts, { type: mime });
    const secs = ((Date.now() - started) / 1000).toFixed(1).replace(".", ",");
    const level = meter ? ` · Spitze ${Math.round(peakDb)} dB` : "";
    if (meter && peakDb < -30) {
      showError(`Aufnahme sehr leise (Spitze ${Math.round(peakDb)} dB) – näher ans Mikrofon und lauter sprechen.`);
    }
    recInfo.textContent = `Aufgenommen: ${secs} s · ${Math.round(blob.size / 1024)} KB${level} – lade hoch …`;
    submitRecording(blob, ext);
  };
  recBtn.disabled = true;
  rec.start(1000);  // in 1-s-Stücken: iOS/Safari verliert so am Ende nichts
  let left = REC_SECONDS;
  const label = () => {
    const lv = meter ? `  ·  Pegel ${Math.round(meter.read())} dB` : "";
    recBtn.textContent = `● Aufnahme … ${left} s${lv}`;
  };
  label();
  recInfo.textContent = "Jetzt sprechen – ruhig und deutlich, ganze Sätze.";
  const levelTimer = meter ? setInterval(label, 200) : null;
  const timer = setInterval(() => {
    left -= 1;
    if (left <= 0) { clearInterval(timer); if (levelTimer) clearInterval(levelTimer); rec.stop(); }
  }, 1000);
});

// Name: nur erlaubte Zeichen (klein, ohne Leerzeichen)
el.cloneName.addEventListener("input", () => {
  el.cloneName.value = el.cloneName.value.toLowerCase().replace(/[^a-z0-9_-]/g, "");
});
el.cloneTextSave.addEventListener("click", async () => {
  const res = await fetch("/api/clone/text", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name: el.cloneResult.dataset.name, text: el.cloneText.value }),
  });
  if (res.ok) { hideError(); el.cloneTextSave.textContent = "Gespeichert ✓"; setTimeout(() => (el.cloneTextSave.textContent = "Text speichern"), 2000); }
  else { const b = await res.json().catch(() => ({})); showError(b.detail || "Speichern fehlgeschlagen"); }
});

/* ------------------------------------------ Ausschnitte zur Auswahl */
// Ein Player für alle Ausschnitte: ▶ startet, nochmal klicken stoppt
const candAudio = new Audio();
let candPlaying = null;
candAudio.addEventListener("ended", () => setCandPlaying(null));

function setCandPlaying(btn) {
  if (candPlaying && candPlaying !== btn) candPlaying.textContent = candPlaying.dataset.idle || "▶";
  candPlaying = btn;
  if (btn) btn.textContent = btn.dataset.idle ? "■ Stopp" : "■";
}

function fmtSec(s) {
  return `${s.toFixed(1).replace(".", ",")} s`;
}

// ---- Satzliste: Vorlage aus selbst gewählten Sätzen ----------------------
let sentState = { name: "", items: [] };
function sentSummary() {
  const sel = sentState.items.filter((it) => it.sel);
  const secs = sel.reduce((a, it) => a + it.seconds, 0) + Math.max(0, sel.length - 1) * 0.25;
  const sum = $("clone-sents-sum");
  sum.textContent = `${sel.length} Sätze gewählt · ${fmtSec(secs)} (ideal 10–25 s)`;
  sum.classList.toggle("warn", sel.length > 0 && (secs < 8 || secs > 30));
  $("clone-sents-build").disabled = !sel.length;
}
function renderSentences() {
  const ul = $("clone-sents");
  ul.innerHTML = "";
  for (const it of sentState.items) {
    const li = document.createElement("li");
    li.classList.toggle("chosen", !!it.sel);
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = !!it.sel;
    cb.title = "Für die Vorlage verwenden";
    cb.addEventListener("change", () => { it.sel = cb.checked; li.classList.toggle("chosen", cb.checked); sentSummary(); });
    const play = document.createElement("button");
    play.type = "button";
    play.textContent = "▶";
    play.title = "Anhören";
    const playIt = () => {
      candAudio.src = `/api/clone/sentences/${encodeURIComponent(sentState.name)}/${it.idx}.wav?t=${Date.now()}`;
      candAudio.play().then(() => setCandPlaying(play)).catch((e) => showError("Abspielen nicht möglich: " + e));
    };
    play.addEventListener("click", () => {
      if (candPlaying === play) { candAudio.pause(); setCandPlaying(null); return; }
      playIt();
    });
    // vorn/hinten 0,1 s wegschneiden (Reste anderer Sprecher) und gleich nochmal anhören
    const trimBtn = (label, title, body) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "sent-trim";
      b.textContent = label;
      b.title = title;
      b.addEventListener("click", async () => {
        b.disabled = true;
        const res = await fetch(`/api/clone/sentences/${encodeURIComponent(sentState.name)}/${it.idx}/trim`, {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
        }).catch(() => null);
        const d = res ? await res.json().catch(() => ({})) : {};
        b.disabled = false;
        if (!res || !res.ok) { showError(d.detail || "Schneiden fehlgeschlagen."); return; }
        hideError();
        it.seconds = d.seconds;
        it.trim = d.trim;
        if (d.start !== undefined) it.start = d.start;
        updMeta();
        playIt();
      });
      return b;
    };
    // vorn/hinten: − kürzer, + länger (je 0,1 s), danach sofort anhören
    const edge = (label, side) => {
      const g = document.createElement("span");
      g.className = "sent-edge";
      g.title = `${label}: − kürzt, + verlängert um 0,1 s`;
      const l = document.createElement("span");
      l.textContent = label;
      g.append(l, trimBtn("−", `${label} 0,1 s kürzer`, { side, amount: -0.1 }),
        trimBtn("+", `${label} 0,1 s länger`, { side, amount: 0.1 }));
      return g;
    };
    const edgeStart = edge("vorn", "start");
    const edgeEnd = edge("hinten", "end");
    const undo = trimBtn("↺", "Ursprüngliche Grenzen wiederherstellen und anhören", { reset: true });
    const meta = document.createElement("span");
    meta.className = "meta sent-meta";
    const updMeta = () => {
      const m = Math.floor(it.start / 60), sec = Math.floor(it.start % 60);
      const t = it.trim || [0, 0];
      const sgn = (v) => (v > 0 ? "+" : "−") + fmtSec(Math.abs(v));
      const parts = [t[0] ? `vorn ${sgn(t[0])}` : "", t[1] ? `hinten ${sgn(t[1])}` : ""].filter(Boolean);
      const cutTxt = parts.length ? ` · ✂ ${parts.join(", ")}` : "";
      meta.textContent = `${m}:${String(sec).padStart(2, "0")} · ${fmtSec(it.seconds)}`
        + (it.score !== undefined ? ` · ≈ ${it.score.toFixed(2).replace(".", ",")}` : "")
        + ((it.sung || 0) >= 0.5 ? " · ♪" : "") + cutTxt;
      undo.classList.toggle("hidden", !(t[0] || t[1]));
      sentSummary();
    };
    if ((it.sung || 0) >= 0.5) meta.title = "Eher gesungen – klingt als Vorlage leicht singend";
    const txt = document.createElement("input");
    txt.type = "text";
    txt.className = "sent-text";
    txt.value = it.text;
    txt.title = "Text muss wortgenau zum Gesprochenen passen – hier korrigieren";
    txt.addEventListener("input", () => { it.text = txt.value; });
    li.append(cb, play, edgeStart, edgeEnd, undo, meta, txt);
    updMeta();
    ul.append(li);
  }
  sentSummary();
}
let sentInfo = null;  // Satzliste-Infos: template, backup, variant_active, language
async function loadSentences(name) {
  const data = await fetch(`/api/clone/sentences/${encodeURIComponent(name)}`).then((r) => r.json()).catch(() => null);
  const items = (data && data.items) || [];
  $("clone-sents-box").classList.toggle("hidden", !items.length);
  sentInfo = items.length ? data : null;
  if (!items.length) return false;
  sentState = { name, items: items.map((it) => ({ ...it, sel: !!it.chosen })) };
  $("clone-sents-similar").disabled = !items.some((it) => it.similar_ok);
  renderSentences();
  return true;
}
$("clone-sents-none").addEventListener("click", () => {
  for (const it of sentState.items) it.sel = false;
  renderSentences();
});
$("clone-sents-similar").addEventListener("click", async () => {
  const selected = sentState.items.filter((it) => it.sel).map((it) => it.idx);
  const res = await fetch(`/api/clone/sentences/${encodeURIComponent(sentState.name)}/similar`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ selected }),
  }).catch(() => null);
  const d = res ? await res.json().catch(() => ({})) : {};
  if (!res || !res.ok) { showError(d.detail || "Ähnliche markieren fehlgeschlagen."); return; }
  hideError();
  const add = new Set(d.similar || []);
  let n = 0;
  for (const it of sentState.items) {
    if (d.scores && d.scores[it.idx] !== undefined) it.score = d.scores[it.idx];
    if (add.has(it.idx) && !it.sel) { it.sel = true; n++; }
  }
  renderSentences();
  statusSet("sentsim:" + Date.now(), `${n} ähnliche Sätze dazu angehakt – bitte per ▶ prüfen (≈ = Ähnlichkeit)`);
});
$("clone-sents-build").addEventListener("click", async () => {
  const items = sentState.items.filter((it) => it.sel).map((it) => ({ idx: it.idx, text: it.text }));
  const btn = $("clone-sents-build");
  btn.disabled = true;
  const res = await fetch(`/api/clone/sentences/${encodeURIComponent(sentState.name)}/build`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ items }),
  }).catch(() => null);
  const d = res ? await res.json().catch(() => ({})) : {};
  btn.disabled = false;
  if (!res || !res.ok) { showError(d.detail || "Vorlage bauen fehlgeschlagen."); return; }
  hideError();
  el.cloneText.value = d.text;
  statusSet("sentbuild:" + Date.now(), `Stimme „${d.name}“: Vorlage aus ${d.sentences} Sätzen gebaut (${fmtSec(d.seconds)}) – steht jetzt in der Stimmenliste`);
  refreshStatus();
  if (typeof loadCloneList === "function") loadCloneList();
  await loadCandidates(d.name);
  $("clone-step3").scrollIntoView({ behavior: "smooth", block: "start" });
});

// Aktuelle Vorlage anhören – vor dem Erzeugen von DE/EN-Vorlagen prüfen
$("clone-tpl-play").addEventListener("click", () => {
  const btn = $("clone-tpl-play");
  const name = el.cloneResult.dataset.name;
  if (!name) return;
  if (candPlaying === btn) { candAudio.pause(); setCandPlaying(null); return; }
  candAudio.src = `/api/clone/template/${encodeURIComponent(name)}.wav?t=${Date.now()}`;
  candAudio.play().then(() => setCandPlaying(btn))
    .catch(() => showError("Noch keine Vorlage – erst Sätze anhaken und „Vorlage bauen“."));
});

async function loadCandidates(name) {
  // Satzliste (②) oder – bei Mikrofon/älteren Stimmen – Ausschnitte (②),
  // dann Vorlage prüfen (③) und optional Varianten (④)
  const withSentences = await loadSentences(name);
  const data = await fetch(`/api/clone/candidates/${encodeURIComponent(name)}`)
    .then((r) => r.json()).catch(() => null);
  const all = (data && data.candidates) || [];
  const vars = all.filter((c) => c.german || c.english).sort((a, b) => b.idx - a.idx);
  const cands = withSentences ? [] : all.filter((c) => !c.german && !c.english);
  const chosen = data ? data.chosen : null;
  const varActive = vars.some((c) => c.idx === chosen);
  const hasTemplate = withSentences ? !!sentInfo.template : all.length > 0;

  // ② Ausschnitte (ohne Satzliste)
  el.cloneCands.innerHTML = "";
  el.cloneCandsBox.classList.toggle("hidden", cands.length < 1);
  $("clone-cands-title").innerHTML = '<span class="step-no">②</span> ' + (cands.some((c) => c.speaker)
    ? 'Sprecher wählen <span class="muted">(mehrere Personen erkannt – ▶ anhören und den richtigen nehmen)</span>'
    : cands.length > 1
    ? 'Ausschnitt wählen <span class="muted">(anhören mit ▶, der beste ist vorausgewählt)</span>'
    : 'Ausschnitt <span class="muted">(▶ – passt der Text, sind Störgeräusche weg?)</span>');
  for (const c of cands) el.cloneCands.append(candItem(name, c, chosen, false));

  // ③ Vorlage prüfen
  $("clone-step3").classList.toggle("hidden", !hasTemplate);
  $("clone-back-sents").classList.toggle("hidden", !withSentences);
  const which = varActive
    ? (() => { const c = vars.find((v) => v.idx === chosen); return `(Variante ${c.english ? "EN" : "DE"}${c.temp ? ", Temperatur " + String(c.temp).replace(".", ",") : ""})`; })()
    : withSentences ? "(aus den Sätzen gebaut)" : chosen ? `(Ausschnitt ${chosen})` : "";
  $("clone-text-which").textContent = which;
  if (hasTemplate) {
    const tpl = await fetch(`/api/clone/voices`).then((r) => r.json()).catch(() => []);
    const me = (tpl || []).find((v) => v.name === name);
    if (me) el.cloneText.value = me.text;
  }
  // Satzliste: „Weiter“-Knopf nennt, ob neu gebaut wird
  $("clone-sents-build").textContent = hasTemplate && withSentences ? "Vorlage neu bauen →" : "Weiter: Vorlage bauen →";

  // ④ Varianten
  const step4 = $("clone-step4");
  step4.classList.toggle("hidden", !hasTemplate);
  const models = (data && data.models) || [];
  if (step4.dataset.name !== name) {  // je Stimme: Zielsprache DE vorbelegt
    step4.dataset.name = name;
    setVarLang("de");
    setVarModel("1.7b", models);
    step4.open = vars.length > 0;
  }
  if (models.length) setVarModel(varModel, models);
  $("clone-step4-state").textContent = varActive ? "– Variante aktiv" : vars.length ? `– ${vars.length} Varianten` : "";
  $("clone-restore").classList.toggle("hidden", !(withSentences && sentInfo.backup && varActive));
  const ul = $("clone-vars");
  ul.innerHTML = "";
  for (const c of vars) ul.append(candItem(name, c, chosen, true));
}

function candItem(name, c, chosen, isVar) {
  const li = document.createElement("li");
  const play = document.createElement("button");
  play.type = "button";
  play.textContent = "▶";
  play.title = "Anhören";
  play.addEventListener("click", () => {
    if (candPlaying === play) { candAudio.pause(); setCandPlaying(null); return; }
    for (const x of document.querySelectorAll(".clone-list li.listening")) x.classList.remove("listening");
    li.classList.add("listening");
    candAudio.src = `/api/clone/candidates/${encodeURIComponent(name)}/${c.idx}.wav?t=${Date.now()}`;
    candAudio.play().then(() => setCandPlaying(play)).catch((e) => showError("Abspielen nicht möglich: " + e));
  });
  const meta = document.createElement("span");
  meta.className = "meta";
  if (isVar) {
    const temp = c.temp ? `Temperatur ${String(c.temp).replace(".", ",")}` : "ältere Variante";
    meta.innerHTML = "";
    const tag = document.createElement("span");
    tag.className = "var-temp-tag";
    tag.textContent = `${c.english ? "EN" : "DE"}${c.model ? " · " + c.model.toUpperCase() : ""} · ${temp}`;
    meta.append(tag, ` · ${fmtSec(c.seconds)} · ${c.text}`);
  } else {
    meta.textContent = `${c.idx || "Vorlage"}${c.speaker ? " · " + c.speaker : ""} · ${fmtSec(c.seconds)} · ${c.text}`;
  }
  meta.title = c.text;
  const active = chosen === c.idx;
  if (active) li.classList.add("chosen");
  const pick = document.createElement("button");
  pick.type = "button";
  pick.textContent = active ? "✓ aktiv" : isVar ? "Übernehmen" : "Diesen nehmen";
  pick.disabled = active;
  pick.addEventListener("click", async () => {
    pick.disabled = true;
    const res = await fetch(`/api/clone/candidates/${encodeURIComponent(name)}/${c.idx}`, { method: "POST" });
    if (!res.ok) {
      const b = await res.json().catch(() => ({}));
      showError(b.detail || "Übernehmen fehlgeschlagen");
      pick.disabled = false;
      return;
    }
    const r = await res.json();
    hideError();
    el.cloneText.value = r.text;
    el.cloneResult.dataset.name = name;
    statusSet("clone-used", isVar
      ? `Stimme „${name}“: Variante ${c.english ? "EN" : "DE"}${c.model ? " " + c.model.toUpperCase() : ""}${c.temp ? " (Temperatur " + String(c.temp).replace(".", ",") + ")" : ""} übernommen`
      : `Stimme „${name}“: Ausschnitt ${c.idx} übernommen (${fmtSec(c.seconds)})`);
    loadCandidates(name);
  });
  li.append(play, meta, pick);
  if (isVar && !active) {
    const del = document.createElement("button");
    del.type = "button";
    del.textContent = "✕";
    del.title = "Variante löschen";
    del.addEventListener("click", async () => {
      del.disabled = true;
      const res = await fetch(`/api/clone/candidates/${encodeURIComponent(name)}/${c.idx}`, { method: "DELETE" }).catch(() => null);
      const d = res ? await res.json().catch(() => ({})) : {};
      if (!res || !res.ok) { showError(d.detail || "Löschen fehlgeschlagen."); del.disabled = false; return; }
      loadCandidates(name);
    });
    li.append(del);
  }
  return li;
}

/* ------------------------------------------------------------------ Init */
(async function init() {
  applyConfig(await fetch("/api/config").then((r) => r.json()));
  pollClone(); // läuft gerade eine Erstellung (z. B. nach Neuladen)? Dann weiter anzeigen
  fetch("/api/clone").then((r) => r.json()).then((j) => { if (j.running && !clonePoll) clonePoll = setInterval(pollClone, 1500); }).catch(() => {});
  connectWs();
  setInterval(refreshStatus, 5000);
})();

// ---------------------------------------------------- eigene Stimmen löschen
// Import: Export-ZIPs (auch mehrere) als eigene Stimmen übernehmen
$("clone-import").addEventListener("click", () => $("clone-import-file").click());
$("clone-import-file").addEventListener("change", async () => {
  const input = $("clone-import-file");
  const files = [...input.files];
  input.value = "";
  for (const f of files) await importVoice(f, "", false);
  loadCloneList();
});
async function importVoice(file, name, overwrite) {
  const form = new FormData();
  form.append("file", file);
  form.append("name", name);
  form.append("overwrite", overwrite ? "true" : "false");
  const res = await fetch("/api/clone/import", { method: "POST", body: form }).catch(() => null);
  const d = res ? await res.json().catch(() => ({})) : {};
  if (res && res.status === 409 && d.detail === "EXISTS") {
    const shown = name || file.name.replace(/^stimme-/, "").replace(/\.zip$/i, "");
    if (window.confirm(`Die Stimme „${shown}“ gibt es schon. Überschreiben?\n(Abbrechen = unter anderem Namen importieren)`)) {
      return importVoice(file, name, true);
    }
    const other = window.prompt("Unter welchem Namen importieren? (a–z, 0–9, - und _)", `${shown}-2`);
    if (!other) return;
    return importVoice(file, other.trim().toLowerCase().replace(/[^a-z0-9_-]/g, ""), false);
  }
  if (!res || !res.ok) { showError(`Import „${file.name}“: ${d.detail || "fehlgeschlagen"}`); return; }
  hideError();
  statusSet("import:" + d.name, `Stimme „${d.name}“ importiert${d.kokoro ? " (mit Kokoro-Paket)" : ""}${d.note ? " – " + d.note : ""}`);
}

async function loadCloneList() {
  const list = await fetch("/api/clone/voices").then((r) => r.json()).catch(() => null);
  if (!list) return;
  el.cloneList.innerHTML = "";
  if (!list.length) {
    el.cloneList.innerHTML = '<li class="muted">Keine eigenen Stimmen.</li>';
    return;
  }
  for (const v of list) {
    const li = document.createElement("li");
    const name = document.createElement("span");
    name.className = "name";
    name.textContent = v.name;
    const meta = document.createElement("span");
    meta.className = "meta muted";
    meta.textContent = `${v.kb} KB · ${v.text}`;
    meta.title = v.text;
    const btn = document.createElement("button");
    btn.type = "button";
    btn.textContent = "Löschen";
    btn.addEventListener("click", async () => {
      if (!window.confirm(`Eigene Stimme „${v.name}“ endgültig löschen?`)) return;
      btn.disabled = true;
      const res = await fetch(`/api/clone/voices/${encodeURIComponent(v.name)}`, { method: "DELETE" });
      if (!res.ok) {
        btn.disabled = false;
        const err = await res.json().catch(() => ({}));
        showError(err.detail || "Löschen fehlgeschlagen.");
        return;
      }
      const data = await res.json();
      el.voice.dataset.selected = data.voice;
      if (el.cloneResult.dataset.name === v.name) el.cloneResult.classList.add("hidden");
      // Liste/Dropdown aktualisiert die voices_changed-Nachricht
    });
    // Ausschnitt nachträglich wechseln (falls beim Erstellen Kandidaten entstanden)
    const cands = document.createElement("button");
    cands.type = "button";
    cands.textContent = "Bearbeiten";
    cands.title = "Sätze/Ausschnitte, Vorlage prüfen und Varianten (Schritte ②–④)";
    cands.addEventListener("click", () => {
      el.cloneResult.dataset.name = v.name;
      el.cloneText.value = v.text;
      el.cloneResult.classList.remove("hidden");
      loadCandidates(v.name);
      el.cloneResult.scrollIntoView({ behavior: "smooth", block: "center" });
    });
    // Richtig umbenennen (Dateien + Einstellungen), nicht nur den Anzeigenamen
    const ren = document.createElement("button");
    ren.type = "button";
    ren.textContent = "Umbenennen";
    ren.addEventListener("click", async () => {
      const input = window.prompt(`Neuer Name für „${v.name}“ (a–z, 0–9, - und _):`, v.name);
      if (input === null) return;
      const newName = input.trim().toLowerCase().replace(/[^a-z0-9_-]/g, "");
      if (!newName || newName === v.name) return;
      ren.disabled = true;
      const res = await fetch(`/api/clone/voices/${encodeURIComponent(v.name)}/rename`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ new: newName }),
      });
      ren.disabled = false;
      const data = await res.json().catch(() => ({}));
      if (!res.ok) { showError(data.detail || "Umbenennen fehlgeschlagen."); return; }
      hideError();
      el.voice.dataset.selected = data.voice;
      if (el.cloneResult.dataset.name === v.name) el.cloneResult.dataset.name = newName;
      if (data.was_shared) {
        showError(`„${newName}“ war für die Freunde-Instanz freigegeben – dort bitte erneut ` +
                  "„Für Produktiv übernehmen“, sonst fehlt sie dort.");
      }
      // Liste/Dropdown aktualisiert die voices_changed-Nachricht
    });
    // Export: ZIP mit Aufnahme (wav) + Text (txt), ggf. Kokoro-Paket
    const exp = document.createElement("a");
    exp.className = "btn-export";
    exp.textContent = "Export";
    exp.title = "Aufnahme + Text als ZIP herunterladen";
    exp.href = `/api/clone/voices/${encodeURIComponent(v.name)}/export`;
    exp.setAttribute("download", `stimme-${v.name}.zip`);
    // Karte: oben Name und Größe, darunter der Text, darunter die Knöpfe
    li.className = "clone-card";
    const head = document.createElement("div");
    head.className = "card-head";
    const size = document.createElement("span");
    size.className = "muted";
    size.textContent = `${v.kb} KB`;
    head.append(name, size);
    meta.textContent = v.text || "– kein Text –";
    const actions = document.createElement("div");
    actions.className = "card-actions";
    btn.classList.add("danger");
    actions.append(cands, ren, exp, btn);
    li.append(head, meta, actions);
    el.cloneList.append(li);
  }
}
loadCloneList();

// ------------------------------------------------------ Stimmen verwalten
async function setVisibility(changes) {
  const res = await fetch("/api/voices/visibility", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(changes),
  });
  if (!res.ok) { showError("Ändern der Stimmenliste fehlgeschlagen."); return; }
  const data = await res.json();
  el.voice.dataset.selected = data.voice;
  // Dropdown + Liste aktualisiert die voices_changed-Nachricht
}

el.hideVoice.addEventListener("click", () => {
  const opt = el.voice.selectedOptions[0];
  if (!opt) return;
  if (el.voice.options.length <= 1) { showError("Die letzte Stimme lässt sich nicht entfernen."); return; }
  if (!window.confirm(`„${opt.textContent}“ aus der Liste entfernen?\n\nÜber „Stimmen verwalten …“ jederzeit wieder einblendbar.`)) return;
  setVisibility({ [opt.value]: false });
});

$("fold-voices").addEventListener("toggle", () => {
  if ($("fold-voices").open) {
    loadVoiceCatalog();
    fetch("/api/share/state").then((r) => r.json()).then(showShareState).catch(() => null);
  }
});

// Aufgeklappte Bereiche merken (nur in diesem Browser)
for (const det of document.querySelectorAll("details.fold")) {
  try {
    const v = localStorage.getItem("fold:" + det.id);
    if (v !== null) det.open = v === "1";
  } catch (e) { /* ohne Speicher eben Standard */ }
  det.addEventListener("toggle", () => {
    try { localStorage.setItem("fold:" + det.id, det.open ? "1" : "0"); } catch (e) { /* egal */ }
  });
}
if ($("fold-voices").open) {  // war beim letzten Mal offen
  loadVoiceCatalog();
  fetch("/api/share/state").then((r) => r.json()).then(showShareState).catch(() => null);
}

const openGroups = new Set();
async function loadVoiceCatalog() {
  const groups = await fetch("/api/voices/catalog").then((r) => r.json()).catch(() => null);
  if (!groups) return;
  el.voiceGroups.innerHTML = "";
  for (const g of groups) {
    const det = document.createElement("details");
    det.open = openGroups.has(g.group);
    det.addEventListener("toggle", () => { det.open ? openGroups.add(g.group) : openGroups.delete(g.group); });
    const sum = document.createElement("summary");
    const active = g.voices.filter((v) => v.visible).length;
    sum.textContent = g.group + " ";
    const cnt = document.createElement("span");
    cnt.className = "muted";
    cnt.textContent = `(${active} von ${g.voices.length} aktiv)`;
    sum.append(cnt);
    det.append(sum);
    for (const v of g.voices) {
      const row = document.createElement("div");
      row.className = "vm-item";
      row.dataset.search = `${g.group} ${v.label} ${v.comment || ""}${v.shared ? " freigegeben" : ""}`.toLowerCase();
      const lab = document.createElement("label");
      lab.className = "vm-show";
      lab.title = "In der Stimmauswahl anzeigen";
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = v.visible;
      cb.addEventListener("change", () => setVisibility({ [v.key]: cb.checked }));
      const txt = document.createElement("span");
      txt.textContent = v.label;
      lab.append(cb, txt);
      const shareLab = document.createElement("label");
      shareLab.className = "vm-share";
      shareLab.title = "Für die Freunde-Instanz freigeben";
      const sb = document.createElement("input");
      sb.type = "checkbox";
      sb.checked = !!v.shared;
      sb.addEventListener("change", () => setShared({ [v.key]: sb.checked }));
      shareLab.append(sb, document.createTextNode("Freigeben"));
      row.append(lab, shareLab);
      const state = v.download_state || (v.visible && v.download ? "wird geladen …" : v.download ? "wird beim Aktivieren geladen" : "");
      if (state) {
        const st = document.createElement("span");
        st.className = "vm-state" + (state.startsWith("Download fehl") ? " err" : "");
        st.textContent = state === "läuft" ? "wird geladen …" : state;
        lab.append(st);
      }
      det.append(row);
    }
    el.voiceGroups.append(det);
  }
  applyVoiceFilter();
}

async function setShared(changes) {
  const r = await fetch("/api/voices/shared", {
    method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(changes),
  }).then((x) => x.json()).catch(() => null);
  if (r) showShareState(r);
}

function showShareState(st) {
  el.shareStatus.textContent = st.pending
    ? `${st.draft} freigegeben – Änderungen noch nicht übernommen`
    : `${st.published} Stimme${st.published === 1 ? "" : "n"} in der Produktiv-Instanz`;
  el.sharePublish.classList.toggle("btn-primary", !!st.pending);
}

function fillShareInfo(cfg) {
  if (document.activeElement !== el.prodUrl) el.prodUrl.value = cfg.prod_url || "";
  if (document.activeElement !== el.shareSelfUrl) {
    // Hinter einem Reverse-Proxy passt die Browser-Adresse nicht – nur IP-Adressen vorschlagen
    const guess = /^\d+\.\d+\.\d+\.\d+$/.test(location.hostname) ? location.origin : "";
    el.shareSelfUrl.value = cfg.share_self_url || guess;
  }
  el.shareToken.placeholder = cfg.share_token_set ? "gespeichert" : "";
}

async function saveShareSettings() {
  const changes = { prod_url: el.prodUrl.value, share_self_url: el.shareSelfUrl.value };
  if (el.shareToken.value.trim()) changes.share_token = el.shareToken.value.trim();
  const c = await fetch("/api/config", {
    method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(changes),
  }).then((x) => x.json()).catch(() => null);
  if (c) { el.shareToken.value = ""; fillShareInfo(c); }
}
for (const input of [el.prodUrl, el.shareToken, el.shareSelfUrl]) {
  input.addEventListener("change", saveShareSettings);
}

el.sharePublish.addEventListener("click", async () => {
  el.sharePublish.disabled = true;
  el.shareStatus.textContent = "Übertrage …";
  try {
    await saveShareSettings();
    const res = await fetch("/api/share/publish", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ self_url: el.shareSelfUrl.value }),
    });
    const r = await res.json().catch(() => ({}));
    if (res.ok) showShareState(r);
    else el.shareStatus.textContent = r.detail || "Übertragung fehlgeschlagen";
  } finally {
    el.sharePublish.disabled = false;
  }
});

function applyVoiceFilter() {
  const words = el.voiceFilter.value.toLowerCase().split(/\s+/).filter(Boolean);
  for (const det of el.voiceGroups.querySelectorAll("details")) {
    let hits = 0;
    for (const lab of det.querySelectorAll(".vm-item")) {
      const ok = words.every((w) => lab.dataset.search.includes(w));
      lab.classList.toggle("hidden", !ok);
      if (ok) hits++;
    }
    det.classList.toggle("hidden", hits === 0);
    if (words.length) det.open = hits > 0;
  }
}
el.voiceFilter.addEventListener("input", applyVoiceFilter);

// ------------------------------------------------------ Rechenprozesse
const workersList = $("workers-list");
const workerRows = {};
function fillWorkers(state) {
  for (const [engine, w] of Object.entries(state)) {
    let row = workerRows[engine];
    if (!row) {
      const div = document.createElement("div");
      div.className = "workers-row";
      const name = document.createElement("span");
      name.className = "wname";
      name.textContent = w.label;
      const sel = document.createElement("select");
      for (let i = 1; i <= 6; i++) {
        const o = document.createElement("option");
        o.value = String(i);
        o.textContent = i === 1 ? "1 Prozess" : `${i} Prozesse`;
        sel.append(o);
      }
      const btn = document.createElement("button");
      btn.type = "button";
      btn.textContent = "Anwenden";
      const st = document.createElement("span");
      st.className = "wstate";
      const note = document.createElement("p");
      note.className = "workers-note hidden";
      sel.addEventListener("change", () => { sel.dataset.dirty = "1"; });
      btn.addEventListener("click", async () => {
        btn.disabled = true;
        st.textContent = "starte neu …";
        const res = await fetch("/api/workers", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ engine, count: Number(sel.value) }),
        }).catch(() => null);
        btn.disabled = false;
        delete sel.dataset.dirty;
        if (!res || !res.ok) {
          const err = res ? await res.json().catch(() => ({})) : {};
          showError(err.detail || "Rechenprozesse konnten nicht umgestellt werden.");
          st.textContent = "";
          return;
        }
        fillWorkers((await res.json()).workers);
      });
      div.append(name, sel, btn, st);
      workersList.append(div, note);
      row = workerRows[engine] = { sel, st, note };
    }
    // nicht bei offener Auswahl oder ungesendeter Änderung setzen (iPhone springt sonst zurück)
    if (!row.sel.dataset.dirty && document.activeElement !== row.sel && row.sel.value !== String(w.count)) {
      row.sel.value = String(w.count);
    }
    row.st.textContent = w.count <= 1 ? "im Hauptprozess"
      : w.running ? `${w.running} laufen` : "starten bei Bedarf";
    row.note.textContent = w.note || "";
    row.note.classList.toggle("hidden", !w.note);
  }
}

// Letzter Ausweg: Dienst neu starten (Docker startet den Container neu)
document.getElementById("restart-app").addEventListener("click", async () => {
  if (!confirm("Dienst neu starten? Alles Laufende bricht ab, Modelle werden neu geladen. " +
               "Die Seite verbindet sich danach von selbst wieder (dauert etwa eine halbe Minute).")) return;
  const res = await fetch("/api/restart_app", { method: "POST" }).catch(() => null);
  statusSet("restart:" + Date.now(), res && res.ok ? "Dienst wird neu gestartet …" : "Neustart fehlgeschlagen", !(res && res.ok));
});
