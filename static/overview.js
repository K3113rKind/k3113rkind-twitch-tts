/* Stimmenübersicht: alle sichtbaren Stimmen als Liste mit Sterne-Bewertung
   (Schnitt aus Admin- und Freunde-Instanz), eigenem Kommentar, Hörprobe und
   Auswählen. Gleiche Datei in beiden Instanzen. */
(() => {
  const box = document.getElementById("ov-list");
  const fold = document.getElementById("fold-overview");
  const sortSel = document.getElementById("ov-sort");
  const dirBtn = document.getElementById("ov-dir");
  if (!box || !fold) return;

  // Kennung dieses Browsers für die eigene Bewertung (zufällig, bleibt gespeichert)
  let rater = "";
  try { rater = localStorage.getItem("raterId") || ""; } catch (e) { /* egal */ }
  if (!/^[A-Za-z0-9_-]{8,64}$/.test(rater)) {
    rater = (crypto.randomUUID ? crypto.randomUUID() : String(Math.random()).slice(2) + Date.now()).replace(/[^A-Za-z0-9-]/g, "");
    try { localStorage.setItem("raterId", rater); } catch (e) { /* egal */ }
  }

  let voices = [];
  let desc = true;
  // Admin-Instanz: aufgewärmte Stimmen, aktive und Standardstimme (von app.js)
  let warm = new Map();
  let activeKey = "";
  let stdKey = "";
  const unloadAll = document.getElementById("ov-unload-all");
  const warmMarkedBtn = document.getElementById("ov-warm-marked");
  const markedCount = document.getElementById("ov-marked-count");
  try {
    sortSel.value = localStorage.getItem("ov:sort") || "rating";
    desc = localStorage.getItem("ov:desc") !== "0";
  } catch (e) { /* egal */ }

  // Modellgröße aus dem Schlüssel (Admin-Schlüssel, auf 173 mit "remote-")
  function sizeRank(key) {
    const k = key.replace(/^remote-/, "");
    if (/^(klon-)?zonos-/.test(k)) return [6, "ZONOS3"];
    if (/^(qwen|klon)-1\.7b-/.test(k)) return [5, "Qwen 1.7B"];
    if (/^(qwen|klon)-0\.6b-/.test(k)) return [4, "Qwen 0.6B"];
    if (/^(klon-)?pocket24-/.test(k)) return [3, "Pocket 24L"];
    if (/^(klon-)?pocket-/.test(k)) return [2, "Pocket"];
    return [1, "Kokoro"];
  }

  const collator = new Intl.Collator("de", { sensitivity: "base", numeric: true });
  function sorted() {
    const by = sortSel.value;
    const f = desc ? -1 : 1;
    const name = (a, b) => collator.compare(a.name, b.name);
    return [...voices].sort((a, b) => {
      let r = 0;
      if (by === "rating") r = (a.avg - b.avg) || (a.count - b.count);
      else if (by === "size") r = sizeRank(a.key)[0] - sizeRank(b.key)[0];
      else if (by === "comment") {
        // ohne Kommentar immer ans Ende
        if (!a.comment !== !b.comment) return a.comment ? -1 : 1;
        r = collator.compare(a.comment, b.comment);
      } else r = name(a, b);
      return r * f || name(a, b);
    });
  }

  function stars(v) {
    const wrap = document.createElement("span");
    wrap.className = "ov-stars";
    const full = Math.round(v.avg);
    for (let n = 1; n <= 5; n++) {
      const s = document.createElement("button");
      s.type = "button";
      s.className = "ov-star" + (n <= full ? " on" : "") + (n === v.mine ? " mine" : "");
      s.textContent = n <= full ? "★" : "☆";
      s.title = v.mine === n ? "Deine Bewertung – nochmal klicken zum Entfernen" : `${n} von 5 Sternen vergeben`;
      s.setAttribute("aria-label", `${n} Sterne`);
      s.addEventListener("click", () => rate(v, v.mine === n ? 0 : n));
      wrap.append(s);
    }
    const info = document.createElement("span");
    info.className = "ov-avg muted";
    info.textContent = (v.count ? `Ø ${v.avg.toLocaleString("de", { maximumFractionDigits: 1 })} (${v.count})` : "–")
      + (v.mine ? ` · du: ${v.mine}` : "");
    info.title = v.mine ? `Deine Bewertung: ${v.mine} – Schnitt aus ${v.count} Bewertung${v.count === 1 ? "" : "en"} beider Instanzen` : "Noch nicht von dir bewertet";
    wrap.append(info);
    return wrap;
  }

  // Eigene Stimme? Schlüssel klon-<modell>-NAME (auf 173 mit "remote-" davor)
  const OWN = /^(?:remote-)?klon-(?:0\.6b|1\.7b|pocket24|pocket|zonos|kokoro)-(.+)$/;
  function ownName(key) { const m = OWN.exec(key); return m ? m[1] : null; }

  const best = (g) => Math.max(...g.items.map((v) => v.avg));

  function groupOpen(id) {
    try { return localStorage.getItem("ovg:" + id) === "1"; } catch (e) { return false; }
  }

  // Liste in Gruppen: Standardstimmen je Modell, eigene Stimmen je Stimme
  function render() {
    box.innerHTML = "";
    if (!voices.length) { box.innerHTML = '<p class="muted">Keine Stimmen.</p>'; return; }
    const active = activeKey || (document.getElementById("voice") || {}).value;
    const std = new Map(), own = new Map();
    for (const v of sorted()) {  // Reihenfolge innerhalb der Gruppen = Sortierung
      const name = ownName(v.key);
      const [rank, label] = sizeRank(v.key);
      const map = name ? own : std;
      const id = name ? "own:" + name : "std:" + label;
      if (!map.has(id)) map.set(id, { id, title: name || label, rank, items: [] });
      map.get(id).items.push(v);
    }
    const stdGroups = [...std.values()].sort((a, b) => a.rank - b.rank);
    const ownGroups = [...own.values()].sort((a, b) =>
      (sortSel.value === "rating" ? (best(b) - best(a)) * (desc ? 1 : -1) : 0)
      || collator.compare(a.title, b.title) * (sortSel.value === "name" && desc ? -1 : 1));
    for (const [title, groups] of [["Standardstimmen je Modell", stdGroups], ["Eigene Stimmen", ownGroups]]) {
      if (!groups.length) continue;
      const h = document.createElement("div");
      h.className = "ov-section";
      h.textContent = title;
      box.append(h);
      for (const g of groups) box.append(groupBox(g, active));
    }
  }

  function groupBox(g, active) {
    const det = document.createElement("details");
    det.className = "ov-group";
    const hasActive = g.items.some((v) => v.key === active);
    det.open = groupOpen(g.id);
    det.addEventListener("toggle", () => {
      try { localStorage.setItem("ovg:" + g.id, det.open ? "1" : "0"); } catch (e) { /* egal */ }
    });
    const sum = document.createElement("summary");
    if (hasActive) sum.classList.add("has-active");
    const t = document.createElement("span");
    t.className = "ov-gtitle";
    t.textContent = (g.items.some((v) => v.key === stdKey) ? "★ " : "") + g.title;
    const info = document.createElement("span");
    info.className = "ov-ginfo";
    const nWarm = g.items.filter((v) => warm.has(v.key)).length;
    const rated = g.items.filter((v) => v.count);
    const parts = [`${g.items.length}`];
    if (nWarm) parts.push(`${nWarm} warm`);
    if (rated.length) parts.push(`★ ${best(g).toLocaleString("de", { maximumFractionDigits: 1 })}`);
    if (hasActive) parts.push("aktiv");
    info.textContent = parts.join(" · ");
    if (nWarm) info.classList.add("warm");
    sum.append(t, info);
    det.append(sum);
    for (const v of g.items) det.append(makeRow(v, active));
    return det;
  }

  function makeRow(v, active) {
    {
      const w = warm.get(v.key);
      const row = document.createElement("div");
      row.className = "ov-row" + (w ? " warm" : "") + (v.key === active ? " active" : "");
      const head = document.createElement("div");
      head.className = "ov-head";
      const nm = document.createElement("span");
      nm.className = "ov-name";
      nm.textContent = (v.key === stdKey ? "★ " : "") + v.name;
      if (w) {
        nm.title = w.warm < w.of ? `Aufgewärmt in ${w.warm} von ${w.of} Rechenprozessen` : "Aufgewärmt – sofort bereit";
        if (w.warm < w.of) nm.textContent += ` (${w.warm}/${w.of})`;
      }
      const size = document.createElement("span");
      size.className = "ov-size";
      size.textContent = sizeRank(v.key)[1];
      head.append(nm, size);
      if (typeof v.marked === "boolean") {  // nur Admin-Instanz: zum Aufwärmen markieren
        const lab = document.createElement("label");
        lab.className = "ov-mark";
        lab.title = "Mit „Markierte aufwärmen“ (und auf Wunsch nach jedem Neustart) aufwärmen";
        const cb = document.createElement("input");
        cb.type = "checkbox";
        cb.checked = v.marked;
        cb.addEventListener("change", () => mark(v, cb.checked, cb));
        lab.append(cb, document.createTextNode("warm"));
        head.append(lab);
      }
      if (w && v.key !== stdKey && unloadAll) {  // Standardstimme bleibt immer warm; ✕ nur auf der Admin-Instanz
        const x = document.createElement("button");
        x.type = "button";
        x.className = "ov-x";
        x.textContent = "✕";
        x.title = "Entladen (Modell geht mit, wenn keine andere warme Stimme darauf läuft)";
        x.addEventListener("click", () => unload({ voice: v.key }, x));
        head.append(x);
      }
      const tools = document.createElement("div");
      tools.className = "ov-tools";
      const note = document.createElement("input");
      note.type = "text";
      note.className = "ov-note";
      note.maxLength = 60;
      note.placeholder = "Kommentar";
      note.title = "Eigener Kommentar – steht in Klammern hinter dem Namen (nur auf dieser Instanz)";
      note.value = v.comment || "";
      note.addEventListener("change", () => comment(v, note.value));
      note.addEventListener("keydown", (e) => { if (e.key === "Enter") note.blur(); });
      const play = document.createElement("button");
      play.type = "button";
      play.className = "btn-secondary ov-btn";
      play.textContent = "▶";
      play.title = "Hörprobe";
      play.addEventListener("click", () => preview(v, play));
      const pick = document.createElement("button");
      pick.type = "button";
      pick.className = "btn-secondary ov-btn";
      pick.textContent = "Wählen";
      pick.title = "Diese Stimme übernehmen (wie Auswahl + „Wechseln“)";
      pick.addEventListener("click", () => select(v));
      if (v.key === active) { pick.disabled = true; pick.textContent = "Aktiv"; }
      tools.append(stars(v), note, play, pick);
      row.append(head, tools);
      return row;
    }
  }

  function updateMarkedCount() {
    if (!markedCount) return;
    const n = voices.filter((v) => v.marked).length;
    markedCount.textContent = n ? `(${n})` : "";
    if (warmMarkedBtn) warmMarkedBtn.disabled = !n;
  }

  async function mark(v, on, cb) {
    const res = await fetch("/api/voices/mark", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ voice: v.key, on }),
    }).catch(() => null);
    if (res && res.ok) v.marked = on; else cb.checked = !on;
    updateMarkedCount();
  }

  // Unten: Häkchen übernehmen (aufwärmen + nicht markierte entladen) und
  // Schalter „nach Neustart“ – derselbe wie unter Rechenprozesse
  const applyBtn = document.getElementById("ov-warm-apply");
  const autoCb = document.getElementById("ov-warm-all");
  const mainCb = document.getElementById("warm_all");
  if (autoCb && mainCb) {
    const sync = () => { autoCb.checked = mainCb.checked; };
    sync();
    mainCb.addEventListener("change", sync);
    setInterval(sync, 2000);  // Config wird asynchron geladen
    autoCb.addEventListener("change", () => {
      mainCb.checked = autoCb.checked;
      mainCb.dispatchEvent(new Event("change"));  // speichert wie unter Rechenprozesse
    });
  }
  if (applyBtn) applyBtn.addEventListener("click", async () => {
    applyBtn.disabled = true;
    const res = await fetch("/api/warm_apply", { method: "POST" }).catch(() => null);
    const d = res ? await res.json().catch(() => ({})) : {};
    applyBtn.disabled = false;
    if (!res || !res.ok) {
      if (typeof showError === "function") showError(d.detail || "Übernehmen fehlgeschlagen.");
      return;
    }
    const parts = [];
    if (d.warm) parts.push(`${d.warm} Stimme${d.warm === 1 ? " wird" : "n werden"} aufgewärmt`);
    if (d.unloaded) parts.push(`${d.unloaded} entladen`);
    if (typeof statusSet === "function") statusSet("warmapply:" + Date.now(), "Übernommen: " + (parts.join(", ") || "nichts zu tun"));
    if (typeof refreshStatus === "function") refreshStatus();
  });

  if (warmMarkedBtn) warmMarkedBtn.addEventListener("click", async () => {
    warmMarkedBtn.disabled = true;
    const res = await fetch("/api/warm_marked", { method: "POST" }).catch(() => null);
    const d = res ? await res.json().catch(() => ({})) : {};
    if (!res || !res.ok) {
      if (typeof showError === "function") showError(d.detail || "Aufwärmen nicht möglich.");
    } else if (typeof statusSet === "function") {
      statusSet("warmmarked:" + Date.now(), `${d.count} markierte Stimme${d.count === 1 ? "" : "n"} werden nacheinander aufgewärmt …`);
    }
    updateMarkedCount();
  });

  function renderUnloadAll() {
    if (!unloadAll) return;
    const any = [...warm.keys()].some((k) => k !== stdKey);
    unloadAll.classList.toggle("hidden", !any);
    if (!any || unloadAll.firstChild) return;
    const b = document.createElement("button");
    b.type = "button";
    b.className = "ov-x-all";
    b.textContent = "✕ Alle entladen (außer ★ Standard)";
    b.addEventListener("click", () => {
      if (confirm("Alle aufgewärmten Stimmen außer der Standardstimme entladen?")) unload({ all: true }, b);
    });
    unloadAll.append(b);
  }

  async function unload(body, btn) {
    btn.disabled = true;
    const res = await fetch("/api/unload", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    }).catch(() => null);
    btn.disabled = false;
    if (!res || !res.ok) {
      const d = res ? await res.json().catch(() => ({})) : {};
      if (typeof showError === "function") showError(d.detail || "Entladen fehlgeschlagen.");
      return;
    }
    if (typeof refreshStatus === "function") refreshStatus();  // liefert die neue Warm-Liste
  }

  // von app.js bei jedem Status: [{key, warm, of}], aktive und Standardstimme
  window.overviewSetWarm = (list, active, std) => {
    const next = new Map((list || []).map((w) => [w.key, w]));
    const sig = JSON.stringify([[...next.values()], active, std]);
    if (sig === window.overviewSetWarm.sig) return;
    window.overviewSetWarm.sig = sig;
    warm = next; activeKey = active || ""; stdKey = std || "";
    renderUnloadAll();
    if (voices.length && !(document.activeElement && document.activeElement.classList.contains("ov-note"))) render();
  };

  async function load() {
    const data = await fetch("/api/voices/overview?rater=" + encodeURIComponent(rater))
      .then((r) => r.json()).catch(() => null);
    if (!data || !data.voices) return;
    // nicht neu zeichnen, während jemand einen Kommentar tippt
    if (document.activeElement && document.activeElement.classList.contains("ov-note")) return;
    voices = data.voices;
    render();
    updateMarkedCount();
  }

  async function rate(v, n) {
    const res = await fetch("/api/voices/rate", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ voice: v.key, rater, stars: n }),
    }).catch(() => null);
    if (res && res.ok) Object.assign(v, await res.json());
    render();
  }

  async function comment(v, text) {
    const res = await fetch("/api/voices/comment", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ voice: v.key, comment: text }),
    }).catch(() => null);
    if (res && res.ok) {
      v.comment = text.trim();
      if (typeof refreshStatus === "function") refreshStatus();  // Name im Dropdown
    }
  }

  // Rückmeldung im Aktivitätsfenster oben (statusSet aus app.js)
  function activity(key, text, err = false) {
    if (typeof statusSet === "function") statusSet(key, text, err);
  }

  async function preview(v, btn) {
    btn.disabled = true;
    btn.textContent = "…";
    const key = "ovprev:" + v.key + ":" + Date.now();
    activity(key, `Hörprobe wird vorbereitet: ${v.name} …`);
    try {
      if (typeof ensureAudio === "function") ensureAudio();
      const res = await fetch("/api/preview", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ voice: v.key }),
      });
      const b = await res.json().catch(() => ({}));
      if (!res.ok) {
        activity(key, `Hörprobe ${v.name}: ${b.detail || "fehlgeschlagen"}`, true);
        if (typeof showError === "function") showError(b.detail || "Hörprobe fehlgeschlagen.");
      } else {
        // Admin reiht die Hörprobe ein (läuft danach), Freunde-Instanz antwortet
        // nach dem Abspielen mit dem Status (enthält "running")
        activity(key, "running" in b ? `Hörprobe fertig: ${v.name}` : `Hörprobe eingereiht: ${v.name}`);
      }
    } catch (e) {
      activity(key, `Hörprobe ${v.name}: ${e}`, true);
    } finally {
      btn.disabled = false;
      btn.textContent = "▶";
    }
  }

  function select(v) {
    const sel = document.getElementById("voice");
    const apply = document.getElementById("apply-voice");
    if (!sel || !apply) return;
    sel.value = v.key;
    sel.dataset.selected = v.key;
    sel.dispatchEvent(new Event("change"));
    apply.click();
    setTimeout(render, 300);
  }

  sortSel.addEventListener("change", () => {
    try { localStorage.setItem("ov:sort", sortSel.value); } catch (e) { /* egal */ }
    desc = sortSel.value === "rating";  // Bewertung: beste zuerst, sonst A–Z
    try { localStorage.setItem("ov:desc", desc ? "1" : "0"); } catch (e) { /* egal */ }
    dirBtn.textContent = desc ? "↓" : "↑";
    render();
  });
  dirBtn.textContent = desc ? "↓" : "↑";
  dirBtn.addEventListener("click", () => {
    desc = !desc;
    try { localStorage.setItem("ov:desc", desc ? "1" : "0"); } catch (e) { /* egal */ }
    dirBtn.textContent = desc ? "↓" : "↑";
    render();
  });

  // eingebettete Liste (Admin: im Kasten "Stimme"): offen/zu merken
  if (fold.classList.contains("ov-fold")) {
    try { fold.open = localStorage.getItem("ov:open") === "1"; } catch (e) { /* egal */ }
    fold.addEventListener("toggle", () => {
      try { localStorage.setItem("ov:open", fold.open ? "1" : "0"); } catch (e) { /* egal */ }
    });
  }
  if (typeof lastWarm !== "undefined" && typeof stdVoiceKey !== "undefined") {
    window.overviewSetWarm(lastWarm, (document.getElementById("voice") || {}).dataset?.active || "", stdVoiceKey);
  }
  fold.addEventListener("toggle", () => { if (fold.open) load(); });
  if (fold.open) load();
  // offen: regelmäßig auffrischen (Bewertungen der anderen Instanz)
  setInterval(() => { if (fold.open && !document.hidden) load(); }, 60000);
  window.overviewReload = () => { if (fold.open) load(); };
})();
