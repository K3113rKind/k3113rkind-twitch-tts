"""Kokoro-TTS – Sprachsynthese anhand eines Stimmen-Schlüssels.

Vereinfachte Fassung: keine Engine-/Modellauswahl nach außen. Der Aufrufer
übergibt nur einen Schlüssel aus voices.VOICES; Backbone, Voicepack und
Sprachcode ergeben sich daraus.

Benötigt die semidark-Forks von `kokoro` (lang_code "d" für Deutsch,
upstream nur als offener PR hexgrad/kokoro#317) und `misaki[de]` (DEG2P) –
siehe requirements.txt. Mit den PyPI-Standardpaketen erzeugen die
kikiri-Checkpoints nur Rauschen.

Die Synthese delegiert vollständig an KPipeline (G2P, Chunking,
Style-Vector-Indizierung), wie im Referenzskript von semidark/kikiri-tts.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
import re
import threading
import time

from . import endcheck, klang
from . import voices as voices_mod

log = logging.getLogger(__name__)

SAMPLE_RATE = 24000
REPO_ID = "hexgrad/Kokoro-82M"  # Architektur-Referenz; Gewichte kommen lokal


class SynthesisResult:
    """Rohe Samples (float32, mono, SAMPLE_RATE) – kodiert wird erst im
    Audio-Stream (stream.py)."""

    __slots__ = ("samples", "duration_seconds", "sample_rate", "compute_seconds",
                 "load_seconds", "cached", "decode_seconds", "batch")

    def __init__(self, samples, duration_seconds: float, sample_rate: int,
                 compute_seconds: float = 0.0, load_seconds: float = 0.0,
                 cached: bool = False, decode_seconds: float = 0.0, batch: int = 1):
        self.samples = samples
        self.duration_seconds = duration_seconds
        self.sample_rate = sample_rate
        self.compute_seconds = compute_seconds  # reine Sprachberechnung
        self.load_seconds = load_seconds        # Modell laden (nur beim ersten Mal)
        self.cached = cached                    # aus dem Zwischenspeicher, nicht neu berechnet
        self.decode_seconds = decode_seconds    # davon Klangerzeugung (Qwen-Decoder)
        self.batch = batch                      # mit so vielen Nachrichten gemeinsam berechnet


def _resample(samples, sr_in: int, sr_out: int):
    """Lineare Umrechnung – reicht für Sprache, vermeidet weitere Pakete."""
    import numpy as np

    if sr_in == sr_out or len(samples) == 0:
        return samples
    n_out = int(round(len(samples) * sr_out / sr_in))
    x_old = np.linspace(0.0, 1.0, num=len(samples), endpoint=False)
    x_new = np.linspace(0.0, 1.0, num=n_out, endpoint=False)
    return np.interp(x_new, x_old, samples).astype(np.float32)


# Qwen erzeugt 12,5 Audio-Schritte pro Sekunde und hört erst auf, wenn es
# das Satzende selbst erkennt – sonst bis 2048 Schritte (~2,7 min Audio,
# auf CPU über 10 min Rechenzeit). Passierte z. B. mit int8-Quantisierung (verworfen).
# Obergrenze: sehr langsames Sprechtempo (6 Zeichen/s) plus
# 5 s Puffer – normale Sätze erreichen sie nie.
QWEN_STEPS_PER_SECOND = 12.5


def _qwen_token_budget(text: str) -> int:
    seconds = len(text) / 6 + 5
    return min(2048, int(seconds * QWEN_STEPS_PER_SECOND))


# Längere Texte rechnet Qwen abschnittsweise: Pro Durchgang schafft es
# höchstens 2048 Schritte (~2,7 min Audio), und kürzere Abschnitte halten
# das Modell stabil. 300 Zeichen sind gut 20 s Sprache – weit unter dem
# Limit. Kokoro teilt selbst auf und braucht das nicht.
QWEN_CHUNK_CHARS = 300
QWEN_CHUNK_PAUSE_S = 0.25


# Der erste Abschnitt eines langen Texts ist kürzer, damit der Ton schneller
# startet; die übrigen rechnen, während er läuft. Danach wachsen die
# Abschnitte schrittweise (x1,4): Ein Abschnitt ist dann fertig, bevor der
# vorherige zu Ende gesprochen ist (bei RTF bis ~0,7) – keine Pause nach dem
# ersten Satz. Ein großer Sprung von 120 auf 300 Zeichen verursachte eine.
QWEN_FIRST_CHUNK_CHARS = 120
QWEN_CHUNK_GROWTH = 1.4


def split_for_qwen(text: str, max_chars: int = QWEN_CHUNK_CHARS,
                   first_max: int | None = None) -> list[str]:
    """Text in Abschnitte aus GANZEN Sätzen teilen – ein Satz wird nie
    zerschnitten, egal wie lang er ist (ein Wechsel mitten im Satz klingt
    unnatürlich). Kurze Sätze werden zusammengefasst, solange der Abschnitt
    max_chars nicht überschreitet; der erste Abschnitt bis first_max (für
    einen schnellen Start), danach wachsen die Abschnitte."""
    text = re.sub(r"[ \t]+", " ", text).strip()
    if not text:
        return []
    sentences = _sentences(text)
    chunks: list[str] = []
    limit = first_max or max_chars
    for sentence in sentences:
        if chunks and len(chunks[-1]) + 1 + len(sentence) <= limit:
            chunks[-1] += " " + sentence
            continue
        if chunks:
            # nächster Abschnitt darf größer werden (Vorlauf wächst mit)
            limit = min(max_chars, max(int(limit * 1.2), int(len(chunks[-1]) * QWEN_CHUNK_GROWTH)))
        chunks.append(sentence)
    # winzigen Rest an den vorletzten Abschnitt hängen
    if len(chunks) > 1 and len(chunks[-1]) < 40:
        tail = chunks.pop()
        chunks[-1] += " " + tail
    return chunks


# Punkt ist kein Satzende hinter einer Zahl (Ordnungszahl/Datum: "am 7.
# November", "der 3. Platz", "07.11.") oder hinter einer Abkürzung.
_ABBREV = ("z. B", "z.B", "d. h", "d.h", "u. a", "u.a", "o. Ä", "u. U", "bzw", "ca", "evtl",
           "ggf", "inkl", "exkl", "vgl", "Nr", "Dr", "Prof", "Str", "mind", "max", "min", "etc",
           "sog", "bzgl", "bspw", "usw", "St", "Mio", "Mrd", "Tsd", "Jh", "Abs", "Kap", "Std", "Min",
           "Sek", "Hr", "Fr", "geb", "gest", "ugs", "allg", "zzgl", "Tel")
_NO_SENTENCE_END = re.compile(
    r"(?:(?<![\w])\d+\.?|(?<![\w'’])[^\W\d_]\.?"  # Zahl oder einzelner Buchstabe (z. B.)
    r"|(?<![\w])(?:" + "|".join(re.escape(a) for a in _ABBREV) + r")\.?)$")
_SENTENCE_END = re.compile(r"(?<=[.!?…])[\"“”»«'’)\]]*\s+|\n+")


def _sentences(text: str) -> list[str]:
    """Text in ganze Sätze teilen (nur an . ! ? … und Zeilenumbrüchen –
    nie an Komma, Semikolon oder Doppelpunkt). Anführungszeichen/Klammern
    hinter dem Satzende bleiben beim Satz."""
    parts, pos = [], 0
    for m in _SENTENCE_END.finditer(text):
        end = m.start() + len(m.group(0).rstrip())
        if "\n" not in m.group(0) and _NO_SENTENCE_END.search(text[pos:m.start()]):
            continue  # "7. November", "1. FC", "z. B.", "Nr." – kein Satzende
        piece = text[pos:end].strip()
        if piece:
            parts.append(piece)
        pos = m.end()
    tail = text[pos:].strip()
    if tail:
        parts.append(tail)
    return parts


# Qwen würfelt bei jeder Erzeugung (Sampling, Temperatur 0.9) – derselbe Satz
# klang deshalb jedes Mal anders betont. Mit festem Startwert vor jedem Satz
# ist das Ergebnis für denselben Text und dieselbe Stimme immer gleich;
# verschiedene Sätze klingen trotzdem natürlich unterschiedlich.
# Qwen verschluckt am Ende gern den letzten Laut. Kniff aus der
# Qwen3-TTS-Community: Füllzeichen hinter das Satzende. Auf Deutsch erzeugt
# das aber gelegentlich Fantasie-Silben ("plili") -> standardmäßig aus,
# QWEN_END_FIX=1 schaltet es ein.
QWEN_END_FIX = os.environ.get("QWEN_END_FIX", "0").strip() not in ("0", "false", "no", "")
QWEN_END_TAIL = " ^."


# Hauptursache der abgeschnittenen letzten Wörter: Qwen wählt das Ende-Token
# (Codec-EOS) oft genau auf dem Frame, auf dem der letzte Laut noch voll
# klingt – das Modell ist sich dabei sicher (>99 %), es ist kein Zufall.
# Abhilfe (wie mlx-audio PR #1167, dort 10/42 -> 1/42 abgehackte Takes):
# Will das Modell enden, wird das Ende-Token für QWEN_EOS_HOLD Frames
# gesperrt – das Modell spricht den Laut aus und klingt ab, danach darf es
# enden. 0 = aus.
QWEN_EOS_HOLD = int(os.environ.get("QWEN_EOS_HOLD", "1") or 0)
# Neuversuche, wenn das letzte Wort fehlt (Pegel- oder Spracherkennungs-Prüfung)
# Eigene Stimmen (Base-Modell): Text komplett vorab geben statt Token für
# Token mitlaufend („simuliertes Streaming“ – Standard von qwen_tts nur beim
# Klonen; Presets/VoiceDesign bekommen den ganzen Satz). Mit dem ganzen Satz
# weiß das Modell, wo er endet. 0 = Verhalten wie bisher.
# Füllsatz hinter jedem Abschnitt, der danach wieder abgeschnitten wird (leer = aus)
QWEN_FILLER = (" " + os.environ.get("QWEN_FILLER", "Alles klar.").strip()).rstrip()
QWEN_CLONE_NONSTREAM = os.environ.get("QWEN_CLONE_NONSTREAM", "1").strip() not in ("0", "false", "no", "")
# Aufwärmen je Rechenprozess: länger hängt nur ein kaputter Prozess -> beenden
WARM_JOB_TIMEOUT_S = float(os.environ.get("WARM_JOB_TIMEOUT_S", "300") or 300)
QWEN_END_RETRIES = max(0, int(os.environ.get("QWEN_END_RETRIES", "2") or 0))
# Weiches Ende jedes Abschnitts (ms), gegen das harte Abschalten am Satzende
QWEN_FADE_MS = float(os.environ.get("QWEN_FADE_MS", "15") or 0)


def _install_eos_hold(model) -> None:
    """talker.generate so umhüllen, dass jeder Aufruf einen frischen
    EOS-Hold-Prozessor bekommt (Zustand je Satz und Zeile)."""
    if QWEN_EOS_HOLD <= 0:
        return
    import torch
    from transformers import LogitsProcessor, LogitsProcessorList

    talker = model.model.talker
    eos = int(model.model.config.talker_config.codec_eos_token_id)

    class EosHold(LogitsProcessor):
        def __init__(self) -> None:
            self.left = None  # je Zeile: noch zu haltende Frames (-1 = noch nicht ausgelöst)

        def __call__(self, input_ids, scores):
            if self.left is None:
                self.left = torch.full((scores.shape[0],), -1, dtype=torch.long, device=scores.device)
            p_eos = torch.softmax(scores.float(), dim=-1)[:, eos]
            trigger = (self.left < 0) & (p_eos > 0.3)
            if bool(trigger.any()):
                log.info("EOS-Hold: Modell will enden (p=%.2f) – Ende um %d Frame(s) verschoben",
                         float(p_eos.max()), QWEN_EOS_HOLD)
            self.left = torch.where(trigger, torch.full_like(self.left, QWEN_EOS_HOLD), self.left)
            hold = self.left > 0
            if bool(hold.any()):
                scores = scores.clone()
                scores[hold, eos] = float("-inf")
                self.left = torch.where(hold, self.left - 1, self.left)
            return scores

    original = talker.generate

    def generate(*args, **kwargs):
        procs = LogitsProcessorList(kwargs.pop("logits_processor", None) or [])
        procs.append(EosHold())
        return original(*args, logits_processor=procs, **kwargs)

    talker.generate = generate
    log.info("EOS-Hold aktiv (%d Frame)", QWEN_EOS_HOLD)


# Aufwärmen im Hintergrund (Neustart, Häkchen): höchstens so viele Prozesse
# gleichzeitig – die übrigen bleiben für den Chat frei. Ein Aufwärm-Satz
# belegt einen Prozess sonst ~10 s (lange Vorlage, siehe RTF im Log).
WARM_BG_PARALLEL = max(1, int(os.environ.get("WARM_BG_PARALLEL", "2") or 2))


def _fade_speech_end(audio, fade: int, floor: float = 0.002):
    """Hartes Sprachende glätten, ohne den letzten Laut zu kürzen.

    Am Ende der Sprache (letzte Stelle über `floor`) setzt Qwen oft einen
    kurzen Knackser (~15 ms, deutlich lauter als das Ausklingen davor) –
    der wird abgeschnitten. Danach nur eine kurze Rampe (`fade` Samples) und
    Stille. Das Ausklingen des letzten Vokals bleibt erhalten."""
    import numpy as np

    if fade <= 1 or len(audio) == 0:
        return audio
    loud = np.nonzero(np.abs(audio) > floor)[0]
    if len(loud) == 0:
        return audio
    end = int(loud[-1]) + 1
    out = audio.astype(np.float32, copy=True)
    sr = SAMPLE_RATE
    burst, before = int(0.025 * sr), int(0.05 * sr)
    if end > burst + before:
        tail = np.abs(out[end - burst:end])
        prev = float(np.abs(out[end - burst - before:end - burst]).max())
        if prev > 0 and float(tail.max()) > 1.8 * prev:
            # Knackser: ab der ersten Stelle, die deutlich über dem Ausklingen liegt, weg
            end = end - burst + int(np.argmax(tail > 1.2 * prev))
    start = max(0, end - fade)
    out[start:end] *= (0.5 + 0.5 * np.cos(np.linspace(0, np.pi, end - start))).astype(np.float32)
    out[end:] = 0.0
    return out


def _low(fn, *args, **kwargs):
    """Aufwärm-Auftrag mit niedrigster Priorität: wartende Chat-Abschnitte
    bekommen einen frei werdenden Rechenprozess immer zuerst."""
    from .qwen_pool import with_priority

    return with_priority((time.monotonic() + 86400, 0), fn, *args, **kwargs)


# Ausgabesprache (Schalter DE/EN oben in der Oberfläche): gilt für Qwen und
# ZONOS3; Kokoro und Pocket haben hier nur deutsche Modelle. Im Hauptprozess
# gesetzt und je Auftrag an die Rechenprozesse mitgegeben.
OUTPUT = {"lang": "de"}
QWEN_LANG_NAMES = {"de": "German", "en": "English"}
QWEN_FILLER_EN = " All right."


import contextvars

_LANG_OVERRIDE: contextvars.ContextVar = contextvars.ContextVar("tts_lang", default=None)


def output_lang() -> str:
    return _LANG_OVERRIDE.get() or OUTPUT["lang"]


def with_lang(lang: str, fn, *args, **kwargs):
    """fn in einer festen Sprache rechnen (z. B. englische Vorlagen erzeugen),
    unabhängig vom Schalter DE/EN."""
    token = _LANG_OVERRIDE.set(lang)
    try:
        return fn(*args, **kwargs)
    finally:
        _LANG_OVERRIDE.reset(token)


def set_output_lang(lang: str) -> None:
    OUTPUT["lang"] = lang if lang in QWEN_LANG_NAMES else "de"


def _qwen_text(chunk: str) -> str:
    chunk = chunk.rstrip()
    if not chunk:
        return chunk
    if chunk[-1] not in ".!?…:":  # ":" = Namensansage, Stimme bleibt "offen"
        chunk += "."
    return chunk + QWEN_END_TAIL if QWEN_END_FIX else chunk


# Schnelles Klonen: nur der Stimm-Fingerabdruck (x-vector) statt der ganzen
# Referenzaufnahme als Kontext. Kürzerer Kontext -> schneller, aber die
# Stimme trifft weniger genau. QWEN_CLONE_FAST=1 schaltet es ein.
QWEN_CLONE_FAST = os.environ.get("QWEN_CLONE_FAST", "0").strip() in ("1", "true", "yes")

# Stimm-Prüfung für eigene Stimmen: unter dieser Ähnlichkeit zur Vorlage
# wird neu erzeugt (0 = Prüfung aus), höchstens QWEN_SPK_RETRIES Mal.
QWEN_SPK_MIN = float(os.environ.get("QWEN_SPK_MIN", "0.75") or 0)
QWEN_SPK_RETRIES = int(os.environ.get("QWEN_SPK_RETRIES", "2") or 0)

QWEN_SEED = int(os.environ.get("QWEN_SEED", "1234") or 1234)

# Fertige Qwen-Ausgaben merken: Ein wiederholter Text (Testsatz, "Hallo")
# kommt dann sofort statt nach 10–20 s Rechenzeit.
QWEN_CACHE_SIZE = 64

# Dauerhafter Zwischenspeicher auf der Platte (übersteht Neustarts): fertige
# Sätze/Namensansagen der neuronalen Stimmen. Schlüssel = Stimme + Referenz-
# Änderungszeit + Einstellungen + Text -> neu geklonte Stimme oder geänderte
# Betonung erzeugen automatisch neue Einträge. Älteste fliegen raus, wenn
# TTS_CACHE_MAX_MB überschritten wird. 0 = aus.
DISK_CACHE_DIR = Path(os.environ.get(
    "TTS_CACHE_DIR",
    str(Path(os.environ.get("CONFIG_PATH", "/config/config.json")).parent / "tts-cache")))
DISK_CACHE_MAX_MB = int(os.environ.get("TTS_CACHE_MAX_MB", "2048") or 0)


def release_memory() -> None:
    """Freigegebenen Speicher wirklich ans System zurückgeben. glibc behält
    sonst die Seiten eines entladenen Modells im Prozess: Nach einem Wechsel
    1.7B -> 0.6B belegte jeder Rechenprozess beide Modelle, der Container lief
    voll (96 % RAM) und alles wurde 20- bis 50-mal langsamer (das System warf
    ständig Datei-Cache weg und las ihn neu)."""
    try:
        import ctypes

        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass


class DiskCache:
    def __init__(self, folder: Path, max_mb: int) -> None:
        self.folder, self.max_bytes = folder, max_mb * 2**20
        self._puts = 0
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self.max_bytes > 0

    def _path(self, key: tuple) -> Path:
        import hashlib

        h = hashlib.sha1(repr(key).encode("utf-8")).hexdigest()
        return self.folder / h[:2] / f"{h}.npy"

    def has(self, key: tuple) -> bool:
        return self.enabled and self._path(key).is_file()

    def get(self, key: tuple):
        if not self.enabled:
            return None
        path = self._path(key)
        try:
            import numpy as np

            data = np.load(path)
            os.utime(path)  # zuletzt benutzt -> fliegt als Letztes raus
            return data.astype(np.float32) / 32767.0
        except FileNotFoundError:
            return None
        except Exception as exc:  # kaputte Datei (z. B. Absturz beim Schreiben) -> neu rechnen
            log.warning("Zwischenspeicher: %s unlesbar (%s) – wird neu berechnet", path.name, exc)
            path.unlink(missing_ok=True)
            return None

    def put(self, key: tuple, samples) -> None:
        if not self.enabled or samples is None or len(samples) == 0:
            return
        import numpy as np

        path = self._path(key)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # eigener Name je Thread: gleicher Text kann parallel fertig werden
            tmp = path.with_name(f"{path.stem}.{threading.get_ident()}.tmp")
            with open(tmp, "wb") as fh:
                np.save(fh, (np.clip(samples, -1.0, 1.0) * 32767).astype(np.int16))
            os.replace(tmp, path)
        except OSError as exc:
            log.warning("Zwischenspeicher: Schreiben fehlgeschlagen: %s", exc)
            return
        with self._lock:
            self._puts += 1
            if self._puts % 50 == 0:
                try:  # Aufräumen darf das Ergebnis nie kosten
                    self._prune()
                except Exception as exc:
                    log.warning("Zwischenspeicher: Aufräumen fehlgeschlagen: %s", exc)

    def _prune(self) -> None:
        files = []
        for f in self.folder.glob("*/*.npy"):
            try:
                st = f.stat()
            except OSError:
                continue  # gerade ersetzt/gelöscht
            files.append((st.st_mtime, st.st_size, f))
        total = sum(size for _, size, _ in files)
        if total <= self.max_bytes:
            return
        for _, size, f in sorted(files):
            f.unlink(missing_ok=True)
            total -= size
            if total <= self.max_bytes * 0.9:
                break
        log.info("Zwischenspeicher aufgeräumt: %.0f MB", total / 2**20)

# Eigene Stimmen: Qwen wandelt bei jedem Satz die komplette Referenz (~10 s)
# erneut mit in Ton um und schneidet sie danach ab – nur für einen sauberen
# Übergang. Gemessen kostete das ein Drittel der Rechenzeit. Als Übergang
# reichen die letzten Sekunden; der Rest wird durch Stille gleicher Länge
# ersetzt, damit Qwens eigener Schnitt an derselben Stelle landet.
# QWEN_REF_DECODE_S=0 schaltet die Kürzung ab (volle Referenz wie bisher).
QWEN_REF_DECODE_S = float(os.environ.get("QWEN_REF_DECODE_S", "2") or 2)


def _qwen_device():
    """GPU nutzen, wenn eine da ist (NVIDIA per CUDA oder AMD per ROCm – beide
    erscheinen in Torch als "cuda"), sonst CPU. QWEN_DEVICE=cpu erzwingt CPU."""
    import torch

    wanted = os.environ.get("QWEN_DEVICE", "auto").strip().lower()
    if wanted != "cpu" and torch.cuda.is_available():
        if torch.version.hip and os.environ.get("QWEN_MIOPEN", "0") != "1":
            # AMD: MIOpen sucht für jede neue Eingabelänge erst einen Rechenweg
            # und landete dabei auf einem langsamen Notweg – der Klang-Decoder
            # brauchte so 65 s für 9 s Audio, der Desktop fror ein. PyTorchs
            # eigene GPU-Faltungen umgehen das. QWEN_MIOPEN=1 schaltet es zurück.
            torch.backends.cudnn.enabled = False
            log.info("ROCm: MIOpen für Faltungen abgeschaltet (QWEN_MIOPEN=1 zum Testen)")
        # Genauigkeit auf der GPU (QWEN_GPU_DTYPE): Standard float32 wie auf
        # der CPU. bfloat16 spart Speicher, klang aber hörbar anders (Betonung,
        # teils abgeschnittene Satzenden); da Qwen hier ohnehin vom Verwaltungs-
        # aufwand gebremst wird, kostet float32 kaum Tempo.
        dtypes = {"float32": torch.float32, "bfloat16": torch.bfloat16, "float16": torch.float16}
        name = os.environ.get("QWEN_GPU_DTYPE", "float32").strip().lower()
        dtype = dtypes.get(name, torch.float32)
        return "cuda:0", dtype, torch.cuda.get_device_name(0)
    return "cpu", torch.float32, "CPU"


# Experiment (nur GPU): torch.compile fasst die vielen kleinen Rechenschritte
# von Qwen zu größeren zusammen. QWEN_COMPILE: 0/aus (Standard), 1 = normal,
# overhead = "reduce-overhead" (GPU-Graphen), max = "max-autotune-no-cudagraphs".
# Erster Satz nach dem Start kompiliert (Minuten); scheitert es, schaltet die
# App für diesen Lauf automatisch zurück auf ohne.
_COMPILE_MODES = {"1": "default", "on": "default", "overhead": "reduce-overhead",
                  "max": "max-autotune-no-cudagraphs"}


def _compile_mode() -> str | None:
    return _COMPILE_MODES.get(os.environ.get("QWEN_COMPILE", "0").strip().lower())


class QwenEngine:
    """Qwen3-TTS auf CPU – Preset-Stimmen (CustomVoice-Modelle) und eigene
    Stimmen (Base-Modelle mit Referenzaufnahme). Hält nur ein Modell im RAM –
    beim Wechsel wird das vorherige freigegeben.

    Stellschraube QWEN_THREADS (Umgebungsvariable, .env): Anzahl
    Torch-Threads; 0 = alle sichtbaren Kerne. Oft schneller: nur echte Kerne
    eines CPU-Sockels statt Hyper-Threads über beide Sockel verteilt.

    int8-Quantisierung wurde getestet und verworfen: Auf dem Xeon Gold 6150
    (Skylake, ohne VNNI) fand das Modell damit das Satzende nicht mehr.
    """

    def __init__(self) -> None:
        self._repo: str | None = None
        self._model = None
        self._lock = threading.Lock()
        # Vorberechnete Referenzen fürs Klonen: (Modell, wav, Änderungszeit)
        self._clone_prompts: dict[tuple, object] = {}
        self._decode_s = 0.0
        self.last_decode_s = 0.0
        self._trim_codes = 0  # beim Klonen: so viele Referenz-Schritte nicht decodieren
        self.device_name = None  # "CPU" oder Name der Grafikkarte, sobald geladen
        self._compiled: list = []  # (Modul, ursprüngliches forward) bei torch.compile

    def _uncompile(self, exc: Exception) -> None:
        log.warning("torch.compile fehlgeschlagen (%s) – rechne ab jetzt ohne", exc)
        for mod, original in self._compiled:
            mod.forward = original
        self._compiled = []
        if self.device_name:
            self.device_name = self.device_name.split(" · compile")[0] + " · compile fehlgeschlagen"

    @staticmethod
    def _decode_trimmed(original_decode, encoded, trim, *args, **kwargs):
        """Nur das Ende der Referenz + die neue Ausgabe decodieren und vorne
        mit Stille auf die volle Länge auffüllen."""
        import numpy as np

        totals = [len(item["audio_codes"]) for item in encoded]
        shortened = [{**item, "audio_codes": item["audio_codes"][trim:]} for item in encoded]
        wavs, fs = original_decode(shortened, *args, **kwargs)
        padded = []
        for wav, total in zip(wavs, totals):
            kept = max(total - trim, 1)
            pad = int(round(len(wav) * trim / kept))
            padded.append(np.concatenate([np.zeros(pad, dtype=wav.dtype), wav]))
        return padded, fs

    def load(self, repo_id: str) -> None:
        with self._lock:
            if self._repo == repo_id:
                return
            snapshot = voices_mod.hf_snapshot(repo_id)
            if snapshot is None:
                raise FileNotFoundError(
                    f"Qwen-Modell {repo_id} nicht im Hugging-Face-Cache gefunden (HF_HOME)."
                )
            import gc

            import torch
            from qwen_tts import Qwen3TTSModel

            self._model = None
            self._clone_prompts.clear()
            gc.collect()
            release_memory()
            threads = int(os.environ.get("QWEN_THREADS", "0") or 0)
            if threads > 0:
                torch.set_num_threads(threads)
            device, dtype, device_name = _qwen_device()
            log.info(
                "Lade Qwen3-TTS: %s auf %s (%s)", repo_id, device_name,
                f"{torch.get_num_threads()} Threads" if device == "cpu" else str(dtype),
            )
            model = Qwen3TTSModel.from_pretrained(str(snapshot), device_map=device, dtype=dtype)
            self.device_name = device_name if device == "cpu" else (
                f"{device_name} · {str(dtype).replace('torch.', '')}"
            )
            self._compiled = []
            mode = _compile_mode()
            if mode and device != "cpu":
                # Nur die reinen Transformer-Blöcke kompilieren – die
                # Generierungsschleifen drumherum bleiben normales Python.
                talker = model.model.talker
                for mod in (talker.model, talker.code_predictor.model):
                    original = mod.forward
                    mod.forward = torch.compile(original, mode=mode, dynamic=True)
                    self._compiled.append((mod, original))
                self.device_name = f"{self.device_name} · compile {mode}"
                log.info("torch.compile aktiv (%s) – erster Satz dauert länger", mode)
            # Zeit des Klang-Decoders mitmessen (Diagnose: Anteil an der Rechenzeit)
            tokenizer = model.model.speech_tokenizer
            original_decode = tokenizer.decode

            def timed_decode(encoded, *args, **kwargs):
                t = time.perf_counter()
                try:
                    trim = self._trim_codes
                    if trim > 0 and isinstance(encoded, list):
                        return self._decode_trimmed(original_decode, encoded, trim, *args, **kwargs)
                    return original_decode(encoded, *args, **kwargs)
                finally:
                    self._decode_s += time.perf_counter() - t

            tokenizer.decode = timed_decode
            try:
                _install_eos_hold(model)
            except Exception as exc:  # ohne Hold läuft es wie bisher
                log.warning("EOS-Hold nicht aktiv: %s", exc)
            self._model = model
            self._repo = repo_id

    def _speaker_similarity(self, item, wav, sr: int) -> float | None:
        """Kosinus-Ähnlichkeit zwischen Stimm-Fingerabdruck der Vorlage und
        dem erzeugten Audio (Sprecher-Encoder des Qwen-Modells, 24 kHz)."""
        try:
            import torch

            ref = getattr(item, "ref_spk_embedding", None)
            if ref is None or len(wav) < sr // 4:
                return None
            audio = _resample(wav.astype("float32"), sr, 24000)
            with torch.inference_mode():
                emb = self._model.model.extract_speaker_embedding(audio=audio, sr=24000)
                a = emb.float().flatten()
                b = ref.to(emb.device).float().flatten()
                return float(torch.nn.functional.cosine_similarity(a, b, dim=0))
        except Exception as exc:  # Prüfung darf die Ausgabe nie verhindern
            log.warning("Stimm-Prüfung nicht möglich: %s", exc)
            return None

    def _clone_prompt(self, ref_wav: str, ref_txt: str):
        """Referenz einmal vorberechnen (spart das bei jedem Satz)."""
        from pathlib import Path

        key = (self._repo, ref_wav, Path(ref_wav).stat().st_mtime, Path(ref_txt).stat().st_mtime,
               QWEN_CLONE_FAST)
        if key not in self._clone_prompts:
            text = Path(ref_txt).read_text(encoding="utf-8").strip()
            t0 = time.perf_counter()
            self._clone_prompts[key] = self._model.create_voice_clone_prompt(
                ref_audio=ref_wav, ref_text=text, x_vector_only_mode=QWEN_CLONE_FAST
            )
            log.info("Referenz %s vorbereitet in %.1f s%s", Path(ref_wav).name,
                     time.perf_counter() - t0, " (schnell: nur Stimm-Fingerabdruck)" if QWEN_CLONE_FAST else "")
        return self._clone_prompts[key]

    def synthesize(self, text: str, repo_id: str, speaker: str | None = None,
                   ref_wav: str | None = None, ref_txt: str | None = None,
                   temperature: float | None = None, instruct: str | None = None,
                   lang: str = "de"):
        import numpy as np
        import torch

        self.load(repo_id)
        chunks = split_for_qwen(text)
        parts = []
        self._decode_s = 0.0
        t0 = time.perf_counter()
        label = speaker or (ref_wav and ref_wav.rsplit("/", 1)[-1].removesuffix(".wav"))
        for i, chunk in enumerate(chunks, 1):
            with self._lock:
                trim = 0
                prompt = None
                # mit Füllsatz: das echte letzte Wort liegt nicht mehr am Ende
                filler = (QWEN_FILLER_EN if lang == "en" else QWEN_FILLER) if QWEN_FILLER else ""
                qtext = _qwen_text(chunk) + filler
                if ref_wav:
                    prompt = self._clone_prompt(ref_wav, ref_txt)
                    ref_code = getattr(prompt[0], "ref_code", None) if prompt else None
                    keep = int(QWEN_REF_DECODE_S * QWEN_STEPS_PER_SECOND)
                    if QWEN_REF_DECODE_S > 0 and ref_code is not None:
                        trim = max(0, int(ref_code.shape[0]) - keep)
                    gen = lambda: self._model.generate_voice_clone(  # noqa: E731
                        text=qtext, language=QWEN_LANG_NAMES.get(lang, "German"),
                        voice_clone_prompt=prompt,
                        non_streaming_mode=QWEN_CLONE_NONSTREAM,
                        max_new_tokens=_qwen_token_budget(qtext),
                        temperature=temperature,
                    )
                else:
                    gen = lambda: self._model.generate_custom_voice(  # noqa: E731
                        text=qtext, language=QWEN_LANG_NAMES.get(lang, "German"), speaker=speaker,
                        max_new_tokens=_qwen_token_budget(qtext),
                        temperature=temperature,
                        instruct=instruct or None,
                    )

                def run(seed: int):
                    self._trim_codes = trim
                    try:
                        torch.manual_seed(seed)
                        try:
                            return gen()
                        except Exception as exc:
                            if not self._compiled:
                                raise
                            self._uncompile(exc)
                            torch.manual_seed(seed)
                            return gen()
                    finally:
                        self._trim_codes = 0

                wavs, sr = run(QWEN_SEED)
                # Eigene Stimme: prüfen, ob das Ergebnis nach der Vorlage klingt.
                # Das Base-Modell greift selten komplett daneben (andere Stimme,
                # z. B. männlich) – dann mit anderem Startwert neu würfeln.
                if prompt and QWEN_SPK_MIN > 0:
                    sim = self._speaker_similarity(prompt[0], wavs[0], int(sr))
                    best = (sim, wavs, sr)
                    attempt = 0
                    while sim is not None and sim < QWEN_SPK_MIN and attempt < QWEN_SPK_RETRIES:
                        attempt += 1
                        log.warning("Abschnitt %d/%d klingt nicht nach der Vorlage (Ähnlichkeit %.2f "
                                    "< %.2f) – neuer Versuch %d", i, len(chunks), sim, QWEN_SPK_MIN, attempt)
                        wavs, sr = run(QWEN_SEED + attempt)
                        sim = self._speaker_similarity(prompt[0], wavs[0], int(sr))
                        if sim is not None and sim > best[0]:
                            best = (sim, wavs, sr)
                    sim, wavs, sr = best
                    if sim is not None:
                        log.info("Abschnitt %d/%d: Stimm-Ähnlichkeit %.2f", i, len(chunks), sim)
                # Letztes Wort abgeschnitten? Zwei Prüfungen: endet auf vollem
                # Pegel (klang) oder fehlt laut Spracherkennung das Wortende
                # („Danke“ -> „Dank“, app/endcheck.py). Dann neu rechnen – mit
                # Füllzeichen hinter dem Satzende und/oder anderem Startwert –
                # und den ersten vollständigen Versuch nehmen.
                filler_done = False
                if filler and os.environ.get("QWEN_FILLER_KEEP") == "1":
                    filler_done = True  # Diagnose: Füllsatz drinlassen und mithören
                elif filler:
                    cut = endcheck.cut_filler(wavs[0], int(sr), chunk, filler, lang)
                    if cut is not None:
                        log.info("Abschnitt %d/%d: Füllsatz abgeschnitten (%.2f s -> %.2f s)",
                                 i, len(chunks), len(wavs[0]) / sr, len(cut) / sr)
                        wavs, filler_done = [cut], True
                    else:  # Schnittstelle nicht sicher gefunden: ohne Füllsatz neu
                        log.warning("Abschnitt %d/%d: Füllsatz nicht sicher trennbar – neu ohne",
                                    i, len(chunks))
                        qtext = _qwen_text(chunk)
                        wavs, sr = run(QWEN_SEED)

                def ending_ok(w, r) -> bool:
                    dur = len(w[0]) / int(r)
                    if dur >= _qwen_token_budget(chunk) / QWEN_STEPS_PER_SECOND - 0.5:
                        log.info("Satzende: Versuch lief bis zum Zeitlimit (%.1f s) – verworfen", dur)
                        return False  # Kauderwelsch statt Ende, nie nehmen
                    # Spracherkennung entscheidet; nur ohne sie zählt der Pegel
                    # (ein lautes Ende ist durchs Ausblenden kein Problem mehr)
                    res = endcheck.complete(w[0], int(r), chunk, lang)
                    if res is not None:
                        log.info("Satzende-Prüfung (Spracherkennung): %s",
                                 "vollständig" if res else "unvollständig")
                        return res
                    if klang.abrupt_end(w[0], int(r)):
                        log.info("Satzende: endet auf vollem Pegel (%.1f s)", dur)
                        return False
                    return True

                if not QWEN_END_FIX and not filler_done and not ending_ok(wavs, sr):
                    log.warning("Abschnitt %d/%d: letztes Wort unvollständig (»…%s«) – neu",
                                i, len(chunks), chunk[-30:])
                    tries = [(chunk.rstrip() + QWEN_END_TAIL, QWEN_SEED),
                             (_qwen_text(chunk), QWEN_SEED + 101),
                             (chunk.rstrip() + QWEN_END_TAIL, QWEN_SEED + 101)][:QWEN_END_RETRIES]
                    for n, (qtext, seed) in enumerate(tries, 1):
                        wavs2, sr2 = run(seed)
                        if ending_ok(wavs2, sr2):
                            wavs, sr = wavs2, sr2
                            log.info("Abschnitt %d/%d: Satzende vollständig nach Versuch %d", i, len(chunks), n)
                            break
                    else:
                        log.warning("Abschnitt %d/%d: Satzende auch nach %d Versuchen unsicher",
                                    i, len(chunks), len(tries))
            audio = _resample(wavs[0].astype("float32"), int(sr), SAMPLE_RATE)
            # Ausblenden: Der Klang-Decoder hört nach dem letzten Frame hart auf –
            # klang wie „Lautsprecher aus“. Weiches Ende über QWEN_FADE_MS.
            # Wichtig: am Ende der *Sprache* ausblenden, nicht am Ende der Datei –
            # der Decoder hängt oft noch fast stille Frames an, das harte Ende
            # (mit kurzem Knackser) sitzt davor (gemessen an einer Hörprobe).
            audio = _fade_speech_end(audio, int(QWEN_FADE_MS / 1000 * SAMPLE_RATE))
            # 0,15 s Stille anhängen: kein hartes Ende direkt nach dem letzten Laut
            audio = np.concatenate([audio, np.zeros(int(0.15 * SAMPLE_RATE), dtype=np.float32)])
            dur = len(audio) / SAMPLE_RATE
            log.info("Abschnitt %d/%d: %d Zeichen -> %.1f s Audio, Ende: »…%s«",
                     i, len(chunks), len(chunk), dur, chunk[-40:])
            if dur >= _qwen_token_budget(chunk) / QWEN_STEPS_PER_SECOND - 0.5:
                log.warning(
                    "Qwen hat das Satzende nicht gefunden, Abschnitt %d/%d nach %.0f s "
                    "Audio abgeschnitten.", i, len(chunks), dur,
                )
            if parts:
                parts.append(np.zeros(int(QWEN_CHUNK_PAUSE_S * SAMPLE_RATE), dtype=np.float32))
            parts.append(audio)
        took = time.perf_counter() - t0
        samples = np.concatenate(parts) if parts else np.zeros(0, dtype=np.float32)
        dur = len(samples) / SAMPLE_RATE
        self.last_decode_s = self._decode_s
        log.info(
            "Qwen %s/%s: %.1f s Rechenzeit für %.1f s Audio (RTF %.2f, %d Abschnitt%s), "
            "davon Klang-Decoder %.1f s",
            repo_id.split("-12Hz-")[-1], label, took, dur, took / dur if dur else 0.0,
            len(chunks), "" if len(chunks) == 1 else "e", self._decode_s,
        )
        return samples


WARMUP_TEXTS = [
    "Hallo.",
    "Das ist ein kurzer Satz zum Aufwärmen.",
    "Und hier kommt ein etwas längerer Satz, damit auch größere Längen schon "
    "einmal durchgerechnet sind, bevor die erste echte Nachricht kommt.",
]


class TTS:
    def __init__(self) -> None:
        # Pipelines pro (Backbone, Sprache) – Laden kostet Zeit/RAM,
        # deshalb einmalig und gecacht.
        self._pipelines: dict[tuple[str, str], object] = {}
        self._packs: dict[str, object] = {}
        self._pack_mtime: dict[str, float | None] = {}
        self._lock = threading.Lock()
        self._ready = False
        self._qwen = QwenEngine()
        from .pocket import PocketEngine

        self._pocket = PocketEngine()
        # Mehrere Rechenprozesse je Engine (CPU), siehe pool_for. Anzahl kommt
        # aus der Konfiguration (set_workers), Startwert für Qwen QWEN_WORKERS.
        self._pools: dict[str, object] = {}
        from .qwen_pool import QWEN_WORKERS

        self._workers: dict[str, int] = {"qwen": QWEN_WORKERS, "pocket": 1}
        self._pool_lock = threading.Lock()
        # Modelle je Rechenprozess warm halten (Einstellung "warm_models") und
        # Standardstimme, die im Hintergrund warm bleibt (je Engine: Modell, Auftrag)
        self.keep_models = 2
        self._pins: dict[str, tuple] = {}
        from collections import OrderedDict

        self._qwen_cache: OrderedDict = OrderedDict()
        self._disk = DiskCache(DISK_CACHE_DIR, DISK_CACHE_MAX_MB)
        # Gruppenberechnung (Batching): fertige Ergebnisse warten hier auf
        # ihre Nachricht; laufende Gruppen melden sich über ein Event.
        self._prefetched: OrderedDict = OrderedDict()
        self._epoch = 0  # zählt Not-Aus hoch
        self._inflight: dict[tuple, threading.Event] = {}
        self._batch_lock = threading.Lock()

    def is_ready(self) -> bool:
        return self._ready

    @staticmethod
    def _qwen_key(voice_key: str, spec: dict, temperature, instruct, text: str) -> tuple:
        # Änderungszeit der Referenz im Schlüssel: neu erzeugte Stimme oder
        # korrigierter Text -> alter Eintrag gilt nicht mehr.
        ref_stamp = tuple(
            os.path.getmtime(spec[k]) for k in ("ref_wav", "ref_txt") if k in spec
        )
        if spec.get("engine") != "qwen":
            instruct = None  # nur Preset-Stimmen verstehen Anweisungen
        if voices_mod.is_pocket(voice_key):
            from .pocket import POCKET_PARAMS

            # Qwen-Temperatur gilt hier nicht – dafür Pockets eigene Einstellungen

            # "v4": ältere Ergebnisse (Kauderwelsch, Zahlen, Vorlage ohne Pausenende) verwerfen
            temperature = ("pocket-v4",) + POCKET_PARAMS
        elif voices_mod.is_ext(voice_key):
            temperature = None  # nutzen weder Temperatur noch Anweisung
        # "ende2": Ergebnisse vor der Prüfung auf abgehackte Enden verwerfen;
        # "ende3": Qwen-Ergebnisse vor dem EOS-Hold (abgeschnittene Wörter) verwerfen
        marker = f"ende9-f{QWEN_FILLER.strip()!r}-n{int(QWEN_CLONE_NONSTREAM)}-h{QWEN_EOS_HOLD}-a{int(endcheck.enabled())}-f{QWEN_FADE_MS:g}" if voices_mod.is_qwen(voice_key) else "ende2"
        if output_lang() != "de" and not voices_mod.is_pocket(voice_key):
            marker += "-" + output_lang()  # englisch gesprochen = eigener Eintrag
        return (voice_key, ref_stamp, QWEN_SEED, QWEN_REF_DECODE_S, temperature, instruct, text, marker)

    def _cached_path(self, voice_key: str) -> bool:
        """Läuft diese Stimme über Zwischenspeicher/Vorab-Berechnung? Qwen
        immer, Pocket nur mit mehreren Rechenprozessen."""
        return (voices_mod.is_qwen(voice_key) or voices_mod.is_ext(voice_key)
                or (voices_mod.is_pocket(voice_key) and self.parallel(voice_key)))

    def has_result(self, text: str, voice_key: str, temperature=None, instruct=None) -> bool:
        """Liegt für diesen Text schon fertiges Audio bereit (Gruppe oder Cache)?"""
        from . import pronounce

        if output_lang() == "de":  # Aussprache-Liste ist für deutsches Vorlesen
            text = pronounce.apply(text)  # gleicher Schlüssel wie in synthesize()
        spec = voices_mod.VOICES.get(voice_key)
        if spec is None or not self._cached_path(voice_key):
            return False
        try:
            key = self._qwen_key(voice_key, spec, temperature, instruct, text)
        except OSError:
            return False
        with self._batch_lock:
            if key in self._prefetched or key in self._qwen_cache:
                return True
        return self._disk.has(key)

    def _pocket_compute(self, voice_key: str, spec: dict, text: str) -> SynthesisResult:
        """Pocket rechnen – im Hauptprozess oder in einem freien Rechenprozess."""
        pool = self.pool_for("pocket")
        t_load = time.perf_counter()
        if pool is None:
            self.load(voice_key)
        t0 = time.perf_counter()
        if pool is not None:
            samples, compute_s, load_s, _dec, sr = pool.submit(dict(
                text=text, language=spec["language"], voice=spec.get("voice"),
                ref_wav=spec.get("ref_wav")))
        else:
            samples, sr = self._pocket.synthesize(text, spec["language"], spec.get("voice"),
                                                  spec.get("ref_wav"))
            compute_s, load_s = time.perf_counter() - t0, t0 - t_load
        samples = _resample(samples, sr, SAMPLE_RATE)
        if len(samples) == 0:
            raise ValueError("Kein Audio erzeugt.")
        return SynthesisResult(
            samples=samples, duration_seconds=len(samples) / SAMPLE_RATE,
            sample_rate=SAMPLE_RATE, compute_seconds=compute_s, load_seconds=load_s,
        )

    def _ext_compute(self, voice_key: str, spec: dict, text: str) -> SynthesisResult:
        """Engines mit eigener venv: immer in eigenen Rechenprozessen."""
        pool = self.pool_for(spec["engine"])
        samples, compute_s, load_s, _dec, sr = pool.submit(dict(
            text=text, ref_wav=spec.get("ref_wav"), ref_txt=spec.get("ref_txt"),
            ref_codes=spec.get("ref_codes"), speaker_id=spec.get("speaker_id"), lang=output_lang()))
        samples = _resample(samples, sr, SAMPLE_RATE)
        if len(samples) == 0:
            raise ValueError("Kein Audio erzeugt.")
        return SynthesisResult(
            samples=samples, duration_seconds=len(samples) / SAMPLE_RATE,
            sample_rate=SAMPLE_RATE, compute_seconds=compute_s, load_seconds=load_s,
        )

    def _qwen_compute(self, voice_key: str, spec: dict, text: str,
                      temperature=None, instruct=None) -> SynthesisResult:
        """Qwen (oder Pocket mit Rechenprozessen) rechnen – im Hauptprozess
        oder in einem freien Rechenprozess."""
        if voices_mod.is_pocket(voice_key):
            return self._pocket_compute(voice_key, spec, text)
        if voices_mod.is_ext(voice_key):
            return self._ext_compute(voice_key, spec, text)
        instruct = instruct if spec.get("engine") == "qwen" else None
        t_load = time.perf_counter()
        self.load(voice_key)
        t0 = time.perf_counter()
        if self.pool_active:
            samples, compute_s, load_s, decode_s = self._pools["qwen"].submit(dict(
                repo=spec["model"], speaker=spec.get("speaker"), ref_wav=spec.get("ref_wav"),
                ref_txt=spec.get("ref_txt"), temperature=temperature, instruct=instruct,
                text=text, lang=output_lang(),
            ))
        else:
            samples = self._qwen.synthesize(
                text, spec["model"], spec.get("speaker"),
                spec.get("ref_wav"), spec.get("ref_txt"), temperature, instruct, output_lang(),
            )
            compute_s, load_s, decode_s = (time.perf_counter() - t0, t0 - t_load,
                                           self._qwen.last_decode_s)
        if len(samples) == 0:
            raise ValueError("Kein Audio erzeugt.")
        return SynthesisResult(
            samples=samples, duration_seconds=len(samples) / SAMPLE_RATE,
            sample_rate=SAMPLE_RATE, compute_seconds=compute_s, load_seconds=load_s,
            decode_seconds=decode_s,
        )

    def prefetch_one(self, text: str, voice_key: str,
                     temperature: float | None = None, instruct: str | None = None) -> bool:
        """Text vorab berechnen (blockierend, im Thread aufrufen) – für die
        parallelen Rechenprozesse. synthesize() holt das Ergebnis später ab
        oder wartet, bis es fertig ist."""
        from . import pronounce

        if output_lang() == "de":  # Aussprache-Liste ist für deutsches Vorlesen
            text = pronounce.apply(text)  # gleicher Schlüssel wie in synthesize()
        if voice_key not in voices_mod.VOICES or not self._cached_path(voice_key):
            return False
        spec = voices_mod.VOICES[voice_key]
        key = self._qwen_key(voice_key, spec, temperature, instruct, text)
        with self._batch_lock:
            if (key in self._qwen_cache or key in self._prefetched or key in self._inflight
                    or self._disk.has(key)):
                return False
            event = self._inflight[key] = threading.Event()
        try:
            result = self._qwen_compute(voice_key, spec, text, temperature, instruct)
            self._disk.put(key, result.samples)
            with self._batch_lock:
                self._prefetched[key] = result
                while len(self._prefetched) > QWEN_CACHE_SIZE:
                    self._prefetched.popitem(last=False)
            return True
        except Exception as exc:  # die Nachricht rechnet dann beim Abspielen einzeln
            log.warning("Vorab-Berechnung fehlgeschlagen: %s", exc)
            return False
        finally:
            with self._batch_lock:
                self._inflight.pop(key, None)
            event.set()

    def _remember_locked(self, key: tuple, samples) -> None:
        """Ergebnis im RAM-Zwischenspeicher ablegen (Aufrufer hält _batch_lock)."""
        self._qwen_cache[key] = samples
        self._qwen_cache.move_to_end(key)
        while len(self._qwen_cache) > QWEN_CACHE_SIZE:
            self._qwen_cache.popitem(last=False)

    def forget_clone(self, name: str) -> None:
        """Nach dem Löschen einer eigenen Stimme: vorberechnete Referenz und
        zwischengespeicherte Sätze aus dem RAM werfen."""
        keys = voices_mod.clone_keys(name)
        with self._batch_lock:
            for store in (self._qwen_cache, self._prefetched):
                for key in [k for k in list(store) if k[0] in keys]:
                    store.pop(key, None)
        self._pocket.forget(str(voices_mod.ref_dir() / f"{name}.wav"))
        prompts = self._qwen._clone_prompts
        for key in [k for k in prompts if Path(k[1]).stem == name]:
            prompts.pop(key, None)

    @property
    def qwen_device(self) -> str | None:
        if self.pool_active:
            return f"CPU · {self._pools['qwen'].workers} Prozesse"
        return self._qwen.device_name

    # ------------------------------------------------ Rechenprozesse je Engine
    POOL_ENGINES = {"qwen": "Qwen", "pocket": "Pocket TTS", **voices_mod.EXT_LABELS}

    @staticmethod
    def _engine_of(voice_key: str) -> str | None:
        if voices_mod.is_qwen(voice_key):
            return "qwen"
        if voices_mod.is_pocket(voice_key):
            return "pocket"
        if voices_mod.is_ext(voice_key):
            return voices_mod.engine(voice_key)
        return None

    def _qwen_on_gpu(self) -> bool:
        try:
            import torch

            return torch.cuda.is_available() and os.environ.get("QWEN_DEVICE", "auto") != "cpu"
        except Exception:
            return False

    def pool_for(self, engine: str):
        """Rechenprozesse dieser Engine, oder None (alles im Hauptprozess)."""
        with self._pool_lock:
            pool = self._pools.get(engine)
            if pool is not None:
                return pool
            n = self._workers.get(engine, 1)
            if engine in voices_mod.EXT_ENGINES:  # laufen immer in eigenen Prozessen
                from .ext_pool import ExtPool

                pool = self._pools[engine] = ExtPool(engine, n, voices_mod.EXT_PYTHON[engine])
                return pool
            if n <= 1:
                return None
            from .qwen_pool import QwenPool

            if engine == "qwen":
                if self._qwen_on_gpu():
                    return None  # GPU: ein Prozess ist schneller
                try:
                    import torch

                    threads = int(os.environ.get("QWEN_THREADS", "0") or 0) or torch.get_num_threads()
                except Exception:
                    return None
            else:
                from .pocket import POCKET_THREADS

                threads = POCKET_THREADS
            pool = self._pools[engine] = QwenPool(n, threads, engine=engine)
            self._setup_pool(engine, pool)
            return pool

    def _setup_pool(self, engine: str, pool) -> None:
        pool.keep = self.keep_models
        pool.pinned, pool.pin_args = self._pins.get(engine, (None, None))
        pool.ram_used_other = lambda me=pool: sum(
            p.ram_used() for p in list(self._pools.values()) if p is not me and hasattr(p, "ram_used"))

    def _pool_args(self, voice_key: str):
        """(Pool, Stimm-Argumente) einer Qwen-/Pocket-Stimme, sonst (None, None)."""
        spec = voices_mod.VOICES[voice_key]
        if voices_mod.is_pocket(voice_key):
            return self._pools.get("pocket"), dict(
                language=spec["language"], voice=spec.get("voice"), ref_wav=spec.get("ref_wav"))
        if voices_mod.is_qwen(voice_key):
            return self._pools.get("qwen"), dict(
                repo=spec["model"], speaker=spec.get("speaker"),
                ref_wav=spec.get("ref_wav"), ref_txt=spec.get("ref_txt"))
        if voices_mod.is_ext(voice_key):
            return self._pools.get(spec["engine"]), dict(
                ref_wav=spec.get("ref_wav"), speaker_id=spec.get("speaker_id"))
        return None, None

    def kokoro_loaded(self, voice_key: str) -> bool:
        return voice_key in self._packs

    def unload_voice(self, voice_key: str) -> int:
        """Stimme in allen Rechenprozessen entladen (Modell mit, wenn es dort
        sonst keine warme Stimme mehr hat). Liefert die Zahl der Prozesse."""
        if voice_key in self._packs and voices_mod.engine(voice_key) == "kokoro":
            with self._lock:
                self._packs.pop(voice_key, None)  # Kokoro: nur das Stimmpaket (klein)
            return 1
        pool, args = self._pool_args(voice_key)
        if pool is None or not hasattr(pool, "unload"):
            return 0
        return pool.unload(args)

    def warm_state(self, voice_key: str) -> tuple[int, int] | None:
        """In wie vielen der zuständigen Rechenprozesse ist diese Stimme schon
        vorbereitet? (warm, zuständig) – None ohne Rechenprozesse."""
        try:
            spec = voices_mod.VOICES[voice_key]
            if voices_mod.is_ext(voice_key):
                pool, args = self._pool_args(voice_key)
                if pool is None or not hasattr(pool, "warm_count"):
                    return None
                return pool.warm_count(args), pool.workers
            if voices_mod.is_pocket(voice_key):
                pool = self._pools.get("pocket")
                if pool is None or not hasattr(pool, "_warm"):
                    return None
                args = dict(language=spec["language"], voice=spec.get("voice"), ref_wav=spec.get("ref_wav"))
                workers = list(range(pool.workers))
            elif voices_mod.is_qwen(voice_key):
                pool = self._pools.get("qwen")
                if pool is None or not hasattr(pool, "_warm"):
                    return None
                args = dict(repo=spec["model"], speaker=spec.get("speaker"),
                            ref_wav=spec.get("ref_wav"), ref_txt=spec.get("ref_txt"))
                workers = sorted(pool._allowed(spec["model"]))
                if not spec.get("ref_wav"):
                    # Preset-Stimme: braucht keine Vorlage – bereit, sobald das Modell geladen ist
                    with pool._cond:
                        return sum(1 for i in workers if spec["model"] in pool._loaded[i]), len(workers)
            else:
                return None
            from .qwen_pool import voice_fingerprint

            fp = voice_fingerprint(args)
            return sum(1 for i in workers if fp in pool._warm[i]), len(workers)
        except Exception:
            return None

    def set_keep_models(self, n: int, all_models: bool = False) -> None:
        """Wie viele Modelle je Rechenprozess warm bleiben (1–3, mit
        all_models: alle). Weniger als vorher: überzählige verschwinden beim
        nächsten Modellwechsel. Die RAM-Grenze (QWEN_RAM_GB) gilt weiter."""
        self.keep_models = 8 if all_models else max(1, min(3, int(n)))
        with self._pool_lock:
            for engine, pool in self._pools.items():
                if hasattr(pool, "keep"):
                    pool.keep = self.keep_models

    def set_standard_voice(self, voice_key: str | None) -> None:
        """Standardstimme: ihr Modell wird als Letztes verdrängt und nach einem
        Prozess-Neustart im Hintergrund wieder geladen."""
        self._pins = {}
        try:
            if voice_key and voices_mod.is_available(voice_key):
                spec = voices_mod.VOICES[voice_key]
                if voices_mod.is_pocket(voice_key):
                    self._pins["pocket"] = (spec["language"], dict(
                        text="Hallo.", language=spec["language"], voice=spec.get("voice"),
                        ref_wav=spec.get("ref_wav")))
                elif voices_mod.is_qwen(voice_key):
                    self._pins["qwen"] = (spec["model"], dict(
                        repo=spec["model"], speaker=spec.get("speaker"), ref_wav=spec.get("ref_wav"),
                        ref_txt=spec.get("ref_txt"), text=WARMUP_TEXTS[0]))
        except Exception as exc:
            log.warning("Standardstimme %s nicht nutzbar: %s", voice_key, exc)
        with self._pool_lock:
            for engine, pool in self._pools.items():
                if hasattr(pool, "pinned"):
                    pool.pinned, pool.pin_args = self._pins.get(engine, (None, None))

    def set_workers(self, engine: str, count: int, restart: bool = True) -> None:
        """Anzahl der Rechenprozesse setzen; laufende Prozesse werden beendet
        und beim nächsten Auftrag mit der neuen Anzahl gestartet."""
        if engine not in self.POOL_ENGINES:
            raise ValueError(f"Unbekannte Engine: {engine}")
        count = min(max(int(count), 1), 6)
        with self._pool_lock:
            self._workers[engine] = count
            old = self._pools.pop(engine, None) if restart else None
        if old is not None:
            old.shutdown()

    def kill_pools(self) -> int:
        """Not-Aus: alle Rechenprozesse sofort beenden. Beim nächsten Auftrag
        starten sie frisch (Modell wird dann neu geladen)."""
        with self._pool_lock:
            pools = list(self._pools.values())
            self._pools.clear()
        for pool in pools:
            try:
                pool.kill()
            except Exception as exc:
                log.warning("Not-Aus: %s", exc)
        # Alles, was vor dem Not-Aus angefragt wurde, nicht neu anstoßen
        self._epoch += 1
        return len(pools)

    def workers_state(self) -> dict:
        out = {}
        for engine, label in self.POOL_ENGINES.items():
            pool = self._pools.get(engine)
            note = ""
            if engine in voices_mod.EXT_ENGINES and not Path(voices_mod.EXT_PYTHON[engine]).is_file():
                continue  # nicht im Image installiert
            if engine == "qwen" and self._qwen_on_gpu():
                note = "GPU erkannt – Qwen rechnet dort immer in einem Prozess."
            out[engine] = {"label": label, "count": self._workers.get(engine, 1),
                           "running": pool.workers if pool is not None and pool._started else 0,
                           "note": note}
        return out

    def parallel(self, voice_key: str) -> bool:
        """Rechnet diese Stimme mit mehreren Prozessen?"""
        engine = self._engine_of(voice_key) if voice_key in voices_mod.VOICES else None
        return (engine is not None and self._workers.get(engine, 1) > 1
                and self.pool_for(engine) is not None)

    def workers_for(self, voice_key: str) -> int:
        engine = self._engine_of(voice_key) if voice_key in voices_mod.VOICES else None
        pool = self.pool_for(engine) if engine else None
        return pool.workers if pool is not None else 1

    @property
    def pool_active(self) -> bool:
        """Mehrere Qwen-Rechenprozesse aktiv?"""
        return self.pool_for("qwen") is not None

    @property
    def _pool(self):
        return self._pools.get("qwen")

    @property
    def pool_workers(self) -> int:
        return self._pool.workers if self.pool_active else 1

    warming = False
    # „Aufwärmen abbrechen“: stoppt jedes Aufwärmen – noch wartende Aufträge
    # fallen sofort weg, gerade rechnende laufen noch zu Ende.
    warm_cancel = threading.Event()
    # zählt jedes Abbrechen hoch: wartende Aufwärm-Aufträge (z. B. „nach dem
    # laufenden Aufwärmen nachholen“) erkennen daran, dass sie verfallen sind
    warm_gen = 0

    def cancel_warm(self, hard: bool = False) -> int:
        """Aufwärmen abbrechen. hard: Qwen-/Pocket-Rechenprozesse sofort
        beenden (laufende Sätze inklusive); sie starten beim nächsten Auftrag
        frisch. Rückgabe: Anzahl beendeter Prozessgruppen."""
        self.warm_cancel.set()
        self.warm_gen += 1
        if not hard:
            return 0
        with self._pool_lock:
            pools = [p for e, p in self._pools.items() if e in ("qwen", "pocket")]
            for e in ("qwen", "pocket"):
                self._pools.pop(e, None)
        for pool in pools:
            try:
                pool.kill()
            except Exception as exc:
                log.warning("Aufwärmen hart abbrechen: %s", exc)
        self._epoch += 1
        self.warming = False
        return len(pools)

    def _bg_submit(self, background: bool, fn, *args, **kwargs):
        if self.warm_cancel.is_set():
            return None  # abgebrochen: diesen Prozess nicht mehr aufwärmen
        from .qwen_pool import QwenPool

        if args and isinstance(args[0], dict) and isinstance(getattr(fn, "__self__", None), QwenPool):
            args[0]["_cancel"] = self.warm_cancel
        return _low(fn, *args, **kwargs)
    warming_voice = ""

    def warmup(self, voice_key: str, background: bool = False, gen: int | None = None) -> None:
        """Nach dem Start: Qwen-Modell laden und auf der GPU mit ein paar
        Probesätzen verschiedener Länge aufwärmen (torch.compile kompiliert
        dabei), damit der erste echte Satz nicht warten muss. gen: Stand von
        warm_gen beim Auftrag – wurde seitdem abgebrochen, entfällt er."""
        if gen is not None and gen != self.warm_gen:
            log.info("Aufwärmen von %s entfällt (inzwischen abgebrochen)", voice_key)
            return
        if not background:
            self.warm_cancel.clear()  # neuer, ausdrücklicher Auftrag
        # Reihenfolge wichtig: is_available liest eigene Stimmen erst ein –
        # vorher kennt is_qwen "klon-…"-Schlüssel noch nicht (KeyError, das
        # Aufwärmen fiel dadurch stillschweigend aus).
        try:
            if not voices_mod.is_available(voice_key):
                return
            if voices_mod.is_pocket(voice_key):
                self._warmup_pocket(voice_key, background)
                return
            if voices_mod.is_ext(voice_key):
                self._warmup_ext(voice_key, background)
                return
            if not voices_mod.is_qwen(voice_key):
                log.info("Kein Aufwärmen: gewählte Stimme %s ist keine Qwen-/Pocket-Stimme", voice_key)
                return
        except Exception as exc:
            log.warning("Aufwärmen übersprungen: %s", exc)
            return
        if self.pool_active:
            spec = voices_mod.VOICES[voice_key]
            args = dict(repo=spec["model"], speaker=spec.get("speaker"),
                        ref_wav=spec.get("ref_wav"), ref_txt=spec.get("ref_txt"),
                        text=WARMUP_TEXTS[0])
            allowed = sorted(self._pool._allowed(spec["model"]))
            if self._pool.is_warm(args, allowed):
                log.info("Stimme %s ist schon warm – kein Aufwärmen nötig", voice_key)
                return
            st = self.warm_state(voice_key)
            if st:  # Diagnose: wo fehlt sie?
                log.info("Stimme %s warm in %d von %d Prozessen – wärme den Rest auf", voice_key, *st)
        self.warming, self.warming_voice = True, voice_key
        t0 = time.perf_counter()
        log.info("Aufwärmen: lade %s …", voice_key)
        try:
            if self.pool_active:
                from concurrent.futures import ThreadPoolExecutor

                # Gleichzeitig laden: beim Laden braucht ein Modell kurzzeitig
                # deutlich mehr Speicher. 0.6B ist klein -> alle auf einmal;
                # 1.7B höchstens 3 gleichzeitig (QWEN_LOAD_PARALLEL überschreibt)
                par = int(os.environ.get("QWEN_LOAD_PARALLEL", "0") or 0) or (
                    len(allowed) if "0.6B" in spec["model"] else 3)
                if background:  # im Hintergrund: Prozesse für den Chat frei lassen
                    par = min(par, WARM_BG_PARALLEL)
                pool = self._pool

                def one(i: int):
                    # Wächter: hängt ein Prozess beim Aufwärmen, hart beenden
                    # (wird neu gestartet) statt ewig zu warten
                    timer = threading.Timer(WARM_JOB_TIMEOUT_S, pool.kill_worker, (i, (
                        f"Aufwärmen hängt seit {WARM_JOB_TIMEOUT_S:.0f} s")))
                    timer.daemon = True
                    timer.start()
                    try:
                        return self._bg_submit(background, pool.submit, dict(args), worker=i)
                    finally:
                        timer.cancel()

                with ThreadPoolExecutor(max(1, min(par, len(allowed)))) as ex:
                    list(ex.map(one, allowed))
                log.info("Qwen in %d Rechenprozessen geladen in %.0f s",
                         len(allowed), time.perf_counter() - t0)
                return
            self.load(voice_key)
            if (self._qwen.device_name or "CPU") == "CPU":
                log.info("Qwen-Modell vorgeladen (CPU, kein Aufwärmen nötig)")
                return
            log.info("Aufwärmen der GPU mit Probesätzen …")
            spec = voices_mod.VOICES[voice_key]
            for text in WARMUP_TEXTS:
                self._qwen.synthesize(text, spec["model"], spec.get("speaker"),
                                      spec.get("ref_wav"), spec.get("ref_txt"))
            log.info("Aufwärmen fertig in %.0f s", time.perf_counter() - t0)
        except Exception as exc:  # Aufwärmen darf den Betrieb nie verhindern
            log.warning("Aufwärmen fehlgeschlagen: %s", exc)
        finally:
            self.warming = False

    def _warmup_ext(self, voice_key: str, background: bool = False) -> None:
        """Engines im eigenen Dienst (ZONOS3): Stimme in jedem Rechenprozess
        einmal vorbereiten (eigene Stimmen werden dabei hochgeladen)."""
        pool, args = self._pool_args(voice_key)
        if pool is None:
            pool = self.pool_for(voices_mod.VOICES[voice_key]["engine"])
        if pool.is_warm(args):
            log.info("Stimme %s ist schon warm – kein Aufwärmen nötig", voice_key)
            return
        self.warming, self.warming_voice = True, voice_key
        t0 = time.perf_counter()
        try:
            from concurrent.futures import ThreadPoolExecutor

            job = dict(args, text="Hallo.", ref_txt=None, ref_codes=None)
            with ThreadPoolExecutor(min(pool.workers, WARM_BG_PARALLEL) if background else pool.workers) as ex:
                list(ex.map(lambda i: self._bg_submit(background, pool.submit, dict(job), worker=i),
                            range(pool.workers)))
            log.info("%s in %d Rechenprozess(en) vorbereitet in %.0f s", voice_key, pool.workers,
                     time.perf_counter() - t0)
        except Exception as exc:  # Aufwärmen darf den Betrieb nie verhindern
            log.warning("Aufwärmen fehlgeschlagen: %s", exc)
        finally:
            self.warming = False

    def _warmup_pocket(self, voice_key: str, background: bool = False) -> None:
        """Pocket: Modell und Stimm-Vorlage in allen Rechenprozessen vorab laden
        (beides ist langsam und passierte sonst beim ersten Text in jedem
        Prozess einzeln)."""
        spec = voices_mod.VOICES[voice_key]
        args = dict(text="Hallo.", language=spec["language"], voice=spec.get("voice"),
                    ref_wav=spec.get("ref_wav"))
        existing = self._pools.get("pocket")
        if existing is not None and hasattr(existing, "is_warm") and existing.is_warm(
                args, range(existing.workers)):
            log.info("Stimme %s ist schon warm – kein Aufwärmen nötig", voice_key)
            return
        self.warming, self.warming_voice = True, voice_key
        t0 = time.perf_counter()
        try:
            pool = self.pool_for("pocket")
            if pool is None:
                self._pocket.synthesize(args["text"], args["language"], args["voice"], args["ref_wav"])
                n = 1
            else:
                from concurrent.futures import ThreadPoolExecutor

                n = pool.workers
                with ThreadPoolExecutor(min(n, WARM_BG_PARALLEL) if background else n) as ex:
                    list(ex.map(lambda i: self._bg_submit(background, pool.submit, dict(args), worker=i),
                                range(n)))
            log.info("Pocket %s in %d Rechenprozess%s vorgeladen in %.0f s", voice_key, n,
                     "" if n == 1 else "en", time.perf_counter() - t0)
        except Exception as exc:  # Aufwärmen darf den Betrieb nie verhindern
            log.warning("Pocket-Aufwärmen fehlgeschlagen: %s", exc)
        finally:
            self.warming = False

    def load(self, voice_key: str) -> None:
        """Pipeline + Voicepack für eine Stimme laden (blockierend)."""
        spec = voices_mod.VOICES[voice_key]
        if voices_mod.is_ext(voice_key):
            if not voices_mod.is_available(voice_key):
                raise FileNotFoundError(
                    f"Für die Stimme '{spec['label']}' fehlt die Engine im Image oder die Referenz.")
            self.pool_for(spec["engine"]).start()  # Prozesse laden ihr Modell sofort
            self._ready = True
            return
        if voices_mod.is_pocket(voice_key):
            if not voices_mod.is_available(voice_key):
                raise FileNotFoundError("Pocket TTS ist nicht installiert (Paket pocket-tts).")
            if self.pool_for("pocket") is None:  # sonst laden die Rechenprozesse selbst
                self._pocket.load(spec["language"])
            self._ready = True
            return
        if voices_mod.is_qwen(voice_key):
            if not voices_mod.is_available(voice_key):
                raise FileNotFoundError(
                    f"Für die Stimme '{spec['label']}' fehlt das Qwen-Modell oder das Paket qwen-tts."
                )
            if self.pool_active:
                self._pool.start()  # Prozesse laden ihr Modell beim ersten Auftrag
            else:
                self._qwen.load(spec["model"])
            self._ready = True
            return

        cache_key = (spec["backbone"], spec["lang"])

        with self._lock:
            if cache_key not in self._pipelines:
                if not voices_mod.is_available(voice_key):
                    raise FileNotFoundError(
                        f"Für die Stimme '{spec['label']}' fehlen Modelldateien. "
                        "Bitte install.sh erneut ausführen."
                    )

                from kokoro import KModel, KPipeline

                weights = voices_mod.backbone_path(voice_key)
                log.info("Lade Stimm-Modell: %s (%s)", spec["label"], weights.name)
                kmodel = KModel(
                    repo_id=REPO_ID,
                    config=str(voices_mod.config_path()),
                    model=str(weights),
                ).eval()
                self._pipelines[cache_key] = KPipeline(
                    lang_code=spec["lang"], repo_id=REPO_ID, model=kmodel
                )

            if voice_key not in self._packs:
                import torch

                self._packs[voice_key] = torch.load(
                    voices_mod.voicepack_path(voice_key),
                    map_location="cpu",
                    weights_only=True,
                )

        self._ready = True

    def synthesize(self, text: str, voice_key: str, speed: float = 1.0,
                   temperature: float | None = None,
                   instruct: str | None = None, cache: bool = True) -> SynthesisResult:
        from . import pronounce

        if output_lang() == "de":
            text = pronounce.apply(text)  # Aussprache-Liste – für alle Engines und Wege
        if voice_key.startswith("klon-"):
            voices_mod.sync_clone_voices()
        if voice_key not in voices_mod.VOICES:
            voice_key = voices_mod.DEFAULT_VOICE

        spec = voices_mod.VOICES[voice_key]
        if voices_mod.is_pocket(voice_key) and not self.parallel(voice_key):
            t_load = time.perf_counter()
            self.load(voice_key)
            t0 = time.perf_counter()
            samples, sr = self._pocket.synthesize(text, spec["language"], spec.get("voice"),
                                                  spec.get("ref_wav"))
            samples = _resample(samples, sr, SAMPLE_RATE)
            if len(samples) == 0:
                raise ValueError("Kein Audio erzeugt.")
            return SynthesisResult(
                samples=samples,
                duration_seconds=len(samples) / SAMPLE_RATE,
                sample_rate=SAMPLE_RATE,
                compute_seconds=time.perf_counter() - t0,
                load_seconds=t0 - t_load,
            )
        if self._cached_path(voice_key) and not cache:
            # Hörprobe: immer frisch rechnen, nichts speichern
            return self._qwen_compute(voice_key, spec, text, temperature, instruct)
        if self._cached_path(voice_key):
            # Qwen kennt keine Sprechgeschwindigkeit – der Regler wirkt hier nicht.
            # Cache-Schlüssel enthält bei eigenen Stimmen die Änderungszeit der
            # Referenz – wird sie neu erzeugt oder der Text korrigiert, gilt der
            # alte Eintrag nicht mehr.
            key = self._qwen_key(voice_key, spec, temperature, instruct, text)
            epoch = self._epoch
            # Läuft für diesen Text gerade eine Berechnung (Vorab oder ein
            # anderer Abschnitt mit gleichem Text)? Dann darauf warten statt
            # doppelt zu rechnen. Alles unter _batch_lock – synthesize läuft in
            # mehreren Threads gleichzeitig.
            while True:
                with self._batch_lock:
                    event = self._inflight.get(key)
                    if event is None:
                        ready = self._prefetched.pop(key, None)
                        if ready is not None:
                            self._remember_locked(key, ready.samples)
                            return ready
                        samples = self._qwen_cache.get(key)
                        if samples is not None:
                            self._qwen_cache.move_to_end(key)
                            return SynthesisResult(
                                samples=samples, duration_seconds=len(samples) / SAMPLE_RATE,
                                sample_rate=SAMPLE_RATE, cached=True,
                            )
                        if epoch != self._epoch:
                            raise RuntimeError("Abgebrochen (Not-Aus)")
                        mine = self._inflight[key] = threading.Event()
                        break
                event.wait()
                if epoch != self._epoch:
                    raise RuntimeError("Abgebrochen (Not-Aus)")
            try:
                samples = self._disk.get(key)
                if samples is not None:
                    with self._batch_lock:
                        self._remember_locked(key, samples)
                    return SynthesisResult(
                        samples=samples, duration_seconds=len(samples) / SAMPLE_RATE,
                        sample_rate=SAMPLE_RATE, cached=True,
                    )
                result = self._qwen_compute(voice_key, spec, text, temperature, instruct)
                self._disk.put(key, result.samples)
                with self._batch_lock:
                    self._remember_locked(key, result.samples)
                return result
            finally:
                with self._batch_lock:
                    self._inflight.pop(key, None)
                mine.set()

        t_load = time.perf_counter()
        cache_key = (spec["backbone"], spec["lang"])
        if spec.get("voicepack_file"):
            # eigenes Stimmpaket: wird während der Suche ersetzt -> neu laden
            try:
                mtime = os.path.getmtime(spec["voicepack_file"])
            except OSError:
                mtime = None
            if self._pack_mtime.get(voice_key) != mtime:
                self._packs.pop(voice_key, None)
                self._pack_mtime[voice_key] = mtime
        if cache_key not in self._pipelines or voice_key not in self._packs:
            self.load(voice_key)
        t0 = time.perf_counter()

        import numpy as np

        pipeline = self._pipelines[cache_key]
        pack = self._packs[voice_key]

        chunks = []
        for _graphemes, _phonemes, audio in pipeline(text, voice=pack, speed=float(speed)):
            chunks.append(audio.detach().cpu().numpy() if hasattr(audio, "detach") else audio)

        if not chunks:
            raise ValueError("Kein Audio erzeugt (leerer Text nach Phonemisierung?).")

        samples = np.concatenate(chunks).astype(np.float32)
        return SynthesisResult(
            samples=samples,
            duration_seconds=len(samples) / SAMPLE_RATE,
            sample_rate=SAMPLE_RATE,
            compute_seconds=time.perf_counter() - t0,
            load_seconds=t0 - t_load,
        )
