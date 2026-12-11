"""Mehrere Qwen-Rechenprozesse parallel (nur CPU).

Messung R740 (Sockel 0, 18 Kerne, Qwen 0.6B Base, candy-lang):
  1 Prozess  18 Threads: RTF 2,7  -> Durchsatz 0,37x Echtzeit
  3 Prozesse je 6:       RTF 4,4  -> Durchsatz 0,68x
  4 Prozesse je 4:       RTF 5,3  -> Durchsatz 0,75x
Die Schritte von Qwen sind auf der CPU klein (Verwaltungsaufwand statt
Rechenleistung) – ein Prozess lastet 18 Kerne nicht aus. Getrennte Prozesse
umgehen außerdem die Python-Sperre (GIL), die Threads im selben Prozess
ausbremsen würde.

Jede Anfrage geht an einen freien Prozess. Die Threads werden laufend nach
Last verteilt: rechnet ein Prozess allein, bekommt er alle QWEN_THREADS;
kommen weitere dazu, geben die laufenden beim nächsten Rechenschritt ab
(und holen sich die Threads zurück, sobald andere fertig sind).
Stürzt ein Prozess ab (z. B. Speicher), wird seine Anfrage mit Fehler
beendet und der Prozess neu gestartet.

Einschalten: in der Oberfläche unter "Rechenprozesse" (je Engine 1–6) oder
als Startwert QWEN_WORKERS=4 (Standard 1 = aus, alles im Hauptprozess).
Speicher: je Prozess ca. 3 GB (0.6B) bzw. 7–8 GB (1.7B). Große Modelle
laufen deshalb nur auf QWEN_WORKERS_BIG Prozessen (Standard: automatisch
nach Arbeitsspeicher, ~8 GB je Prozess).

Dieselbe Mechanik gibt es auch für Pocket TTS (engine="pocket"): Ein
Prozess rechnet dort mit POCKET_THREADS Threads, mehrere Prozesse rechnen
mehrere Nachrichten gleichzeitig.
"""

from __future__ import annotations

import logging
import multiprocessing as mp
import os
import queue
import threading
import time
import contextvars
from concurrent.futures import Future

# Reihenfolge der Aufträge: Wer wartet, kommt nach PRIORITY dran (kleiner =
# früher), sonst nach Eingang. Der Player setzt (Eingang der Nachricht,
# Abschnittsnummer) – so rechnet ein frei werdender Prozess immer den als
# Nächstes benötigten Satz. asyncio.to_thread übernimmt den Wert in den Thread.
# Sammelfenster vor der Vergabe eines freien Prozesses (siehe submit)
SUBMIT_GRACE_S = 0.05

PRIORITY: contextvars.ContextVar = contextvars.ContextVar("tts_priority", default=None)


def with_priority(prio, fn, *args, **kwargs):
    """fn im aktuellen Thread mit gesetzter Priorität aufrufen."""
    PRIORITY.set(prio)
    return fn(*args, **kwargs)

log = logging.getLogger(__name__)

QWEN_WORKERS = int(os.environ.get("QWEN_WORKERS", "1") or 1)
def _mem_total_gb() -> float:
    """Arbeitsspeicher, den der Container sieht (im LXC: dessen Grenze)."""
    try:
        limit = open("/sys/fs/cgroup/memory.max").read().strip()
        if limit.isdigit():
            return int(limit) / 2**30
    except OSError:
        pass
    try:
        for line in open("/proc/meminfo"):
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) / 2**20
    except OSError:
        pass
    return 0.0


def _big_workers_default() -> int:
    """Wie viele Prozesse dürfen 1.7B laden? ~8 GB je Prozess, ~6 GB Reserve
    für App, Kokoro & Co. 24 GB -> 2, 32 GB -> 3, 64 GB -> 7."""
    gb = _mem_total_gb()
    return max(1, int((gb - 6) // 8)) if gb else 2


def voice_fingerprint(args: dict) -> tuple:
    """Kennung einer vorbereiteten Stimme: Modell, Sprecher bzw. Vorlage samt
    Änderungszeit (neue Vorlage -> nicht mehr warm)."""
    def stamp(path):
        try:
            return os.path.getmtime(path) if path else None
        except OSError:
            return None

    return (args.get("repo") or args.get("language"), args.get("speaker") or args.get("voice"),
            args.get("ref_wav"), stamp(args.get("ref_wav")), stamp(args.get("ref_txt")))


def _mem_available_gb() -> float | None:
    try:
        for line in open("/proc/meminfo"):
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 2**20
    except OSError:
        pass
    return None


# Speicherbedarf je geladenem Modell und Prozess (Schätzung, GB) – für den
# RAM-Wächter beim Warmhalten mehrerer Modelle
def model_gb(model) -> float:
    m = str(model or "")
    if "1.7B" in m:
        return 10.0
    if "0.6B" in m:
        return 3.5
    return 2.0  # Pocket


# Budget für alle Rechenprozesse zusammen: QWEN_RAM_GB (z. B. 190), sonst
# erkannter Arbeitsspeicher; RAM_RESERVE_GB bleibt frei für App & Co.
RAM_RESERVE_GB = float(os.environ.get("RAM_RESERVE_GB", "10") or 10)


def ram_budget_gb() -> float:
    return float(os.environ.get("QWEN_RAM_GB", "0") or 0) or _mem_total_gb()


# Leer/0 = automatisch nach Arbeitsspeicher
QWEN_WORKERS_BIG = int(os.environ.get("QWEN_WORKERS_BIG", "0") or 0) or _big_workers_default()


def _worker_main(idx: int, inq, outq, share, engine_name: str = "qwen") -> None:
    """Läuft im eigenen Prozess: Anfragen holen, rechnen, Ergebnis zurück.
    share: vom Hauptprozess laufend angepasster Thread-Anteil – wird vor
    jedem Rechenschritt übernommen (live umverteilen, wenn Nachrichten
    dazukommen oder fertig werden)."""
    logging.basicConfig(level=logging.INFO,
                        format=f"%(asctime)s %(levelname)s {engine_name}-{idx + 1} %(name)s: %(message)s")
    if engine_name == "pocket":
        _pocket_worker(inq, outq)
        return
    import torch

    from .tts import QwenEngine

    # Mehrere Modelle je Prozess möglich (Einstellung "Modelle warm halten"):
    # je Modell eine eigene Engine. Welche bleiben, entscheidet der
    # Hauptprozess – zum Freigeben startet er den Prozess neu.
    engines: dict = {}
    current = [0]
    wrapped: set = set()

    def follow_share() -> None:
        n = share.value
        if n != current[0]:
            torch.set_num_threads(n)
            current[0] = n

    def wrap_model(engine) -> None:
        """Vor jedem Schritt von Talker und Code-Predictor den Anteil prüfen."""
        model = engine._model
        if model is None or id(model) in wrapped:
            return
        talker = model.model.talker
        for mod in (talker.model, talker.code_predictor.model):
            original = mod.forward

            def forward(*a, _orig=original, **k):
                follow_share()
                return _orig(*a, **k)

            mod.forward = forward
        wrapped.add(id(model))
    while True:
        job = inq.get()
        if job is None:
            return
        jid, args = job
        if "_forget" in args:  # Stimme / Modell entladen (keine Antwort nötig)
            _forget_qwen(engines, args["_forget"])
            outq.put((jid, True, None))
            continue
        try:
            t0 = time.perf_counter()
            engine = engines.get(args["repo"])
            if engine is None:
                engine = engines[args["repo"]] = QwenEngine()
            engine.load(args["repo"])
            wrap_model(engine)
            load_s = time.perf_counter() - t0
            follow_share()
            t1 = time.perf_counter()
            samples = engine.synthesize(
                args["text"], args["repo"], args.get("speaker"), args.get("ref_wav"),
                args.get("ref_txt"), args.get("temperature"), args.get("instruct"),
                args.get("lang", "de"),
            )
            outq.put((jid, True, (samples, time.perf_counter() - t1, load_s,
                                  engine.last_decode_s)))
        except Exception as exc:  # Fehler zurückmelden statt Prozess sterben lassen
            outq.put((jid, False, f"{type(exc).__name__}: {exc}"))


def _free_memory() -> None:
    import gc

    from .tts import release_memory

    gc.collect()
    release_memory()


def _forget_qwen(engines: dict, f: dict) -> None:
    """Im Rechenprozess: Vorlage einer Stimme verwerfen, mit drop das ganze Modell."""
    engine = engines.get(f.get("repo"))
    if engine is None:
        return
    if f.get("drop"):
        engines.pop(f["repo"], None)
        engine._clone_prompts.clear()
        engine._model = None
        del engine
        _free_memory()
        logging.getLogger(__name__).info("Modell %s entladen", f["repo"])
    elif f.get("ref_wav"):
        for key in [k for k in engine._clone_prompts if k[1] == f["ref_wav"]]:
            engine._clone_prompts.pop(key, None)


def _forget_pocket(engines: dict, f: dict) -> None:
    engine = engines.get(f.get("language"))
    if engine is None:
        return
    if f.get("drop"):
        engines.pop(f["language"], None)
        engine._models.clear()
        engine._states.clear()
        del engine
        _free_memory()
        logging.getLogger(__name__).info("Pocket %s entladen", f["language"])
    elif f.get("ref_wav"):
        engine.forget(f["ref_wav"])
    else:
        engine._states.pop((f["language"], f.get("voice")), None)


def _pocket_worker(inq, outq) -> None:
    """Pocket TTS in einem eigenen Prozess."""
    from .pocket import PocketEngine

    engines: dict = {}  # je Modell (Sprache) eine Engine, siehe oben
    while True:
        job = inq.get()
        if job is None:
            return
        jid, args = job
        if "_forget" in args:
            _forget_pocket(engines, args["_forget"])
            outq.put((jid, True, None))
            continue
        try:
            t0 = time.perf_counter()
            engine = engines.get(args["language"])
            if engine is None:
                engine = engines[args["language"]] = PocketEngine()
            engine.load(args["language"])
            load_s = time.perf_counter() - t0
            t1 = time.perf_counter()
            samples, sr = engine.synthesize(args["text"], args["language"], args.get("voice"),
                                            args.get("ref_wav"))
            outq.put((jid, True, (samples, time.perf_counter() - t1, load_s, 0.0, sr)))
        except Exception as exc:
            outq.put((jid, False, f"{type(exc).__name__}: {exc}"))


class QwenPool:
    """Mehrere Rechenprozesse für eine Engine ("qwen" oder "pocket")."""

    def __init__(self, workers: int, total_threads: int, engine: str = "qwen") -> None:
        self.engine = engine
        self._closed = False
        self.workers = workers
        self.total_threads = max(1, total_threads)
        self._ctx = mp.get_context("spawn")  # kein fork: Torch/Threads im Elternprozess
        self._cond = threading.Condition()
        self._idle: set[int] = set(range(workers))
        self._procs: list = [None] * workers
        self._inqs: list = [None] * workers
        self._shares: list = [None] * workers  # Thread-Anteil je Prozess (geteilt)
        self._outq = None
        self._futures: dict[int, tuple[Future, int]] = {}
        self._next_id = 0
        self._waiting: list[tuple] = []  # (Priorität, Ticket, erlaubte Prozesse)
        self._ticket = 0
        self._started = False
        # welche Modelle (Qwen: Repo, Pocket: Sprache) jeder Prozess geladen
        # hat – zuletzt benutztes am Ende
        self._loaded: list[list] = [[] for _ in range(workers)]
        # welche Stimmen (Modell + Vorlage) jeder Prozess schon vorbereitet hat
        self._warm: list[set] = [set() for _ in range(workers)]
        self._recycling: set[int] = set()
        # Modelle je Prozess warm halten (1 = wie früher: nur eins)
        self.keep = 1
        # Modell der Standardstimme: wird als Letztes verdrängt und nach einem
        # Neustart des Prozesses im Hintergrund wieder geladen
        self.pinned = None
        self.pin_args: dict | None = None
        # alle Pools teilen sich den RAM -> von außen gesetzt (tts)
        self.ram_used_other = lambda: 0.0

    # ------------------------------------------------------------ Verwaltung
    def start(self) -> None:
        with self._cond:
            if self._started:
                return
            self._outq = self._ctx.Queue()
            for i in range(self.workers):
                self._spawn(i)
            self._started = True
        threading.Thread(target=self._reader, name=f"{self.engine}-pool-reader", daemon=True).start()
        log.info("%s: %d Rechenprozesse gestartet (zusammen %d Threads, 1.7B auf bis zu %d, RAM %.0f GB)",
                 self.engine, self.workers, self.total_threads,
                 min(self.workers, QWEN_WORKERS_BIG), _mem_total_gb())

    def kill(self) -> None:
        """Not-Aus: alle Prozesse sofort beenden, ohne auf laufende
        Berechnungen zu warten. Wartende/laufende Anfragen enden mit Fehler."""
        with self._cond:
            self._closed = True
            for jid, (fut, _wi) in list(self._futures.items()):
                self._futures.pop(jid, None)
                if not fut.done():
                    fut.set_exception(RuntimeError("Not-Aus"))
            self._cond.notify_all()
            procs = list(self._procs)
        for p in procs:
            if p is not None and p.is_alive():
                p.kill()
        for p in procs:
            if p is not None:
                p.join(timeout=3)
        log.warning("%s: Not-Aus – %d Rechenprozesse sofort beendet", self.engine, self.workers)

    def kill_worker(self, i: int, reason: str) -> None:
        """Einen hängenden Rechenprozess hart beenden; der Leser startet ihn neu
        und lässt seinen laufenden Auftrag mit Fehler enden."""
        with self._cond:
            p = self._procs[i] if 0 <= i < len(self._procs) else None
        if p is not None and p.is_alive():
            log.warning("%s-Rechenprozess %d wird beendet: %s", self.engine, i + 1, reason)
            p.kill()

    def shutdown(self) -> None:
        """Alle Prozesse beenden (z. B. vor dem Umstellen der Anzahl). Laufende
        Anfragen enden mit Fehler, wartende werden abgewiesen."""
        with self._cond:
            self._closed = True
            for jid, (fut, _wi) in list(self._futures.items()):
                self._futures.pop(jid, None)
                if not fut.done():
                    fut.set_exception(RuntimeError("Rechenprozesse werden neu gestartet"))
            self._cond.notify_all()
            procs, inqs = list(self._procs), list(self._inqs)
        for q in inqs:
            try:
                if q is not None:
                    q.put(None)
            except Exception:
                pass
        for p in procs:
            if p is None:
                continue
            p.join(timeout=5)
            if p.is_alive():
                p.terminate()
                p.join(timeout=5)
        log.info("%s: %d Rechenprozesse beendet", self.engine, self.workers)

    def _spawn(self, i: int) -> None:
        q = self._ctx.Queue()
        share = self._ctx.Value("i", self.total_threads, lock=False)
        self._shares[i] = share
        p = self._ctx.Process(target=_worker_main, args=(i, q, self._outq, share, self.engine),
                              name=f"{self.engine}-{i + 1}", daemon=True)
        p.start()
        self._inqs[i], self._procs[i] = q, p

    def _reader(self) -> None:
        last_check = time.monotonic()
        while not self._closed:
            # Abgestürzte Prozesse regelmäßig suchen – auch wenn die anderen
            # laufend Ergebnisse liefern (vorher nur bei 2 s Funkstille: im
            # vollen Chat hing der Auftrag eines abgestürzten Prozesses ewig).
            if time.monotonic() - last_check >= 2:
                self._check_dead()
                last_check = time.monotonic()
            try:
                jid, ok, payload = self._outq.get(timeout=2)
            except queue.Empty:
                continue
            except (EOFError, OSError):
                return
            with self._cond:
                entry = self._futures.pop(jid, None)
            if entry is None:
                continue
            fut = entry[0]
            if ok:
                fut.set_result(payload)
            else:
                fut.set_exception(RuntimeError(payload))

    def _check_dead(self) -> None:
        with self._cond:
            if self._closed:
                return
            for i, p in enumerate(self._procs):
                if p is None or p.is_alive() or i in self._recycling:
                    continue
                self._loaded[i] = []
                self._warm[i] = set()
                log.error("%s-Rechenprozess %d beendet (Code %s) – wird neu gestartet",
                          self.engine, i + 1, p.exitcode)
                for jid, (fut, wi) in list(self._futures.items()):
                    if wi == i:
                        self._futures.pop(jid, None)
                        fut.set_exception(RuntimeError(
                            f"Rechenprozess {i + 1} abgestürzt (zu wenig Speicher?)"))
                self._spawn(i)

    def _recycle(self, i: int, new_model) -> None:
        """Prozess i beenden und frisch starten (gehört gerade dem Aufrufer).
        Nur so wird der Speicher eines entladenen Modells sicher frei – im
        Prozess selbst behielten PyTorch/glibc ihn (Modellwechsel 1.7B -> 0.6B,
        Pocket german -> 24L: RAM wuchs bei jedem Wechsel)."""
        old_model = ", ".join(map(str, self._loaded[i])) or None
        p, q = self._procs[i], self._inqs[i]
        try:
            q.put(None)
            p.join(timeout=10)
            if p.is_alive():
                p.terminate()
                p.join(timeout=5)
        except Exception as exc:
            log.warning("%s-Rechenprozess %d ließ sich nicht sauber beenden: %s",
                        self.engine, i + 1, exc)
        with self._cond:
            self._loaded[i] = []
            self._warm[i] = set()
            self._spawn(i)
            self._recycling.discard(i)
        log.info("%s-Rechenprozess %d neu gestartet für Modellwechsel (%s -> %s), Speicher frei",
                 self.engine, i + 1, old_model, new_model)

    def is_warm(self, args: dict, workers) -> bool:
        """Haben alle diese Prozesse die Stimme schon vorbereitet (Modell
        geladen, Vorlage verarbeitet)? Dann ist kein Aufwärmen nötig."""
        fp = voice_fingerprint(args)
        with self._cond:
            return bool(workers) and all(fp in self._warm[i] and not (i in self._recycling)
                                         for i in workers)

    def unload(self, args: dict) -> int:
        """Vorbereitete Stimme in allen Prozessen verwerfen. Hat ein Prozess
        danach keine warme Stimme dieses Modells mehr, wird das Modell dort
        entladen (außer dem der Standardstimme). Liefert die Zahl der Prozesse."""
        fp = voice_fingerprint(args)
        model = fp[0]
        hit = 0
        with self._cond:
            if not self._started:
                return 0
            # Qwen-Preset (ohne Vorlage) gilt als warm, solange sein Modell geladen ist
            preset = self.engine == "qwen" and not args.get("ref_wav")
            for i in range(self.workers):
                if fp not in self._warm[i] and not (preset and model in self._loaded[i]):
                    continue
                self._warm[i].discard(fp)
                # Modell mit entladen, wenn keine andere warme Stimme mehr darauf läuft
                # (Qwen: Presets zählen nicht – die hängen nur am Modell selbst)
                drop = (model in self._loaded[i] and model != self.pinned
                        and not any(w[0] == model and (w[2] or not preset and self.engine != "qwen")
                                    for w in self._warm[i]))
                if drop:
                    self._loaded[i].remove(model)
                key = "repo" if self.engine == "qwen" else "language"
                msg = {key: model, "ref_wav": args.get("ref_wav"),
                       "voice": args.get("voice"), "drop": drop}
                jid = self._next_id
                self._next_id += 1
                self._inqs[i].put((jid, {"_forget": msg}))
                hit += 1
        return hit

    def ram_used(self) -> float:
        return sum(model_gb(m) for lst in self._loaded for m in lst)

    def _fits(self, model) -> bool:
        """Passt ein weiteres Modell in den RAM? (Schätzung + freier Speicher)"""
        if self.keep <= 1:
            return False
        need = model_gb(model)
        budget = ram_budget_gb()
        if budget and self.ram_used() + self.ram_used_other() + need + RAM_RESERVE_GB > budget:
            return False
        avail = _mem_available_gb()
        return avail is None or avail >= need + 2

    def _repin_later(self, i: int, model) -> None:
        """Nach dem Neustart eines Prozesses die Standardstimme dort wieder
        laden (im Hintergrund, hinter allen anderen Aufträgen)."""
        if self.keep <= 1 or not self.pin_args or self.pinned in (None, model):
            return
        args = dict(self.pin_args, _pin=True)

        def run() -> None:
            try:
                # gleich als Nächstes (nicht hinter allen Aufträgen): die
                # Standardstimme soll beim Wählen nie erst aufwärmen müssen
                with_priority((time.monotonic(), 0), self.submit, args, i)
            except Exception as exc:
                log.info("%s: Standardstimme in Prozess %d nicht wieder geladen: %s",
                         self.engine, i + 1, exc)

        threading.Thread(target=run, name=f"{self.engine}-repin-{i + 1}", daemon=True).start()

    def _rebalance(self) -> None:
        """Threads auf die gerade rechnenden Prozesse verteilen (unter _cond)."""
        busy = [i for i in range(self.workers) if i not in self._idle]
        if not busy:
            return
        share = max(2, self.total_threads // len(busy))
        for i in busy:
            if self._shares[i] is not None:
                self._shares[i].value = share

    # ------------------------------------------------------------- Anfragen
    def _allowed(self, repo: str | None) -> set[int]:
        if repo and "1.7B" in repo:
            return set(range(min(self.workers, max(1, QWEN_WORKERS_BIG))))
        return set(range(self.workers))

    def submit(self, args: dict, worker: int | None = None):
        """Blockierend (im Thread aufrufen): wartet auf einen freien Prozess,
        rechnet dort und liefert (samples, Rechenzeit, Ladezeit, Decoder)."""
        self.start()
        # Aufwärmen: abbrechbar, solange der Auftrag noch wartet (Event, nicht
        # an den Rechenprozess weitergeben)
        cancel = args.pop("_cancel", None)
        allowed = {worker} if worker is not None else self._allowed(args.get("repo"))
        prio = PRIORITY.get()
        with self._cond:
            self._ticket += 1
            me = ((prio if prio is not None else (time.monotonic(), 0)), self._ticket, frozenset(allowed))
            self._waiting.append(me)
            try:
                # Kurz sammeln, bevor vergeben wird: Kommen viele Aufträge
                # gleichzeitig (alle Abschnitte eines Textes), schnappte sich
                # sonst der zufällig schnellste Thread den freien Prozess –
                # Abschnitt 9 rechnete vor Abschnitt 1, die Wiedergabe wartete.
                deadline = time.monotonic() + SUBMIT_GRACE_S
                while (left := deadline - time.monotonic()) > 0 and not self._closed:
                    self._cond.wait(left)
                    if cancel is not None and cancel.is_set():
                        return None
                # Feste Reihenfolge: dran ist der wartende Auftrag mit der
                # kleinsten Priorität, für den gerade ein passender Prozess frei ist
                while True:
                    if self._closed:
                        raise RuntimeError("Rechenprozesse werden neu gestartet")
                    if cancel is not None and cancel.is_set():
                        return None  # finally räumt die Warteliste auf
                    servable = [w for w in self._waiting if self._idle & w[2]]
                    if servable and min(servable) is me:
                        break
                    self._cond.wait(0.5 if cancel is not None else None)
            finally:
                self._waiting.remove(me)
                self._cond.notify_all()
            model = args.get("repo") or args.get("language")
            free = self._idle & allowed
            same = {w for w in free if model in self._loaded[w]}
            # lieber einen Prozess, der das Modell schon hat; sonst einen leeren;
            # sonst einen mit Platz für ein weiteres Modell (Warmhalten, wenn
            # der RAM reicht); sonst neu starten – bevorzugt einen Prozess
            # ohne die Standardstimme
            empty = {w for w in free if not self._loaded[w]}
            room = {w for w in free if 0 < len(self._loaded[w]) < self.keep} if self._fits(model) else set()
            unpinned = {w for w in free if self.pinned not in self._loaded[w]}
            i = min(same or empty or room or unpinned or free)
            self._idle.discard(i)
            recycle = model is not None and model not in self._loaded[i] and bool(self._loaded[i]) \
                and i not in room
            if recycle and args.get("_pin"):
                # Standardstimme nachladen nur, wenn sie dazupasst – nie dafür
                # das gerade gebrauchte Modell wieder verdrängen
                self._idle.add(i)
                self._cond.notify_all()
                return None
            if recycle:
                self._recycling.add(i)
            self._rebalance()
        try:
            if recycle:
                self._recycle(i, model)
                self._repin_later(i, model)
            with self._cond:
                lst = self._loaded[i]
                if model in lst:
                    lst.remove(model)
                if model is not None:
                    lst.append(model)
                jid = self._next_id
                self._next_id += 1
                fut: Future = Future()
                self._futures[jid] = (fut, i)
            self._inqs[i].put((jid, dict(args)))
            result = fut.result()
            with self._cond:
                self._warm[i].add(voice_fingerprint(args))
            return result
        finally:
            with self._cond:
                self._idle.add(i)
                self._rebalance()
                self._cond.notify_all()
