"""Prüft per Spracherkennung, ob das letzte Wort eines Satzes vollständig
gesprochen wurde (Qwen verschluckt manchmal die letzte Silbe: „Danke“ ->
„Dank“). Die Pegel-Prüfung (klang.abrupt_end) erkennt das nicht, wenn der
Rest leise endet – hier wird das Ende des Audios abgeschrieben und mit dem
letzten Wort des Textes verglichen.

faster-whisper (im Image), Modell aus dem HF-Cache (QWEN_END_ASR, Standard
"small" – wird auch für YouTube genutzt). Fehlt es, ist die Prüfung aus.
"""

from __future__ import annotations

import difflib
import logging
import os
import re
import threading

import numpy as np

log = logging.getLogger(__name__)

MODEL = os.environ.get("QWEN_END_ASR", "small").strip()
TAIL_S = 2.5  # nur das Ende abschreiben – schnell, Anfang ist nie das Problem
_WORD = re.compile(r"[0-9a-zäöüß]+")

_model = None
_failed = False
_lock = threading.Lock()


def enabled() -> bool:
    return bool(MODEL) and MODEL.lower() not in ("0", "off", "aus", "false") and not _failed


def _load():
    global _model, _failed
    with _lock:
        if _model is None and not _failed:
            log.info("Satzende-Prüfung: lade Whisper-Modell %s …", MODEL)
            try:
                from faster_whisper import WhisperModel

                threads = int(os.environ.get("QWEN_END_ASR_THREADS", "2") or 2)
                _model = WhisperModel(MODEL, device="cpu", compute_type="int8", cpu_threads=threads)
                log.info("Satzende-Prüfung aktiv (faster-whisper %s)", MODEL)
            except Exception as exc:
                _failed = True
                log.warning("Satzende-Prüfung aus – Whisper-Modell %s nicht ladbar: %s", MODEL, exc)
    return _model


def words(text: str) -> list[str]:
    return _WORD.findall(text.lower())


def last_word_ok(expected: str, heard: str) -> bool:
    """Ist das gehörte letzte Wort das erwartete – inklusive Wortende?
    Abgeschnitten fehlt typischerweise das Ende („danke“ -> „dank“), deshalb
    zählt das Ende mehr als die bloße Ähnlichkeit."""
    if heard == expected:
        return True
    # Länger gehört ist kein Abschneiden: Whisper ergänzt gern ein Ende
    # („vorlese“ -> „vorlesen“), abgeschnitten wird nur kürzer
    if heard.startswith(expected) and len(heard) - len(expected) <= 2:
        return True
    if len(expected) < 4 or len(heard) < 3:
        return False
    ratio = difflib.SequenceMatcher(None, expected, heard).ratio()
    return heard[-2:] == expected[-2:] and ratio >= 0.6


def complete(samples, sr: int, text: str, lang: str = "de") -> bool | None:
    """True = letztes Wort vollständig, False = fehlt/abgeschnitten, None =
    nicht prüfbar (aus, Zahl am Ende, zu kurz)."""
    exp = words(text)
    if not exp or not enabled():
        return None
    target = exp[-1]
    if any(c.isdigit() for c in target) or len(target) < 2:
        return None  # Zahlen schreibt Whisper anders – nicht vergleichbar
    model = _load()
    if model is None:
        return None
    x = np.asarray(samples, dtype=np.float32).reshape(-1)
    nz = np.nonzero(np.abs(x) > 1e-4)[0]
    if len(nz) == 0:
        return False
    x = x[: nz[-1] + 1][-int(TAIL_S * sr):]
    if sr != 16000:
        n = int(len(x) * 16000 / sr)
        x = np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x).astype(np.float32)
    # etwas Stille dahinter: Whisper schneidet sonst selbst gern das Ende ab
    x = np.concatenate([x, np.zeros(8000, dtype=np.float32)])
    try:
        segments, _ = model.transcribe(x, language=lang, beam_size=1, vad_filter=False,
                                       condition_on_previous_text=False, without_timestamps=True)
        heard = words(" ".join(s.text for s in segments))
    except Exception as exc:
        log.info("Satzende-Prüfung fehlgeschlagen: %s", exc)
        return None
    if not heard:
        return False
    ok = last_word_ok(target, heard[-1])
    if not ok:
        log.info("Satzende unvollständig? erwartet »%s«, gehört »…%s«", target, " ".join(heard[-3:]))
    return ok


# ---------------------------------------------------------------------------
# Füllsatz abschneiden: Qwen bekommt hinter den echten Satz einen kurzen
# Füllsatz („… Alles klar.“). Das echte letzte Wort liegt dann nicht mehr am
# Ende, wo Qwen abbricht oder Silben verschluckt. Hier wird der Füllsatz
# wieder entfernt – an der Pause zwischen echtem Satz und Füllsatz.

def _silence_gaps(x: np.ndarray, sr: int, min_gap_s: float = 0.08) -> list[tuple[int, int]]:
    """Pausen (Start, Ende in Samples): 10-ms-Fenster deutlich unter dem
    Sprechpegel, mindestens min_gap_s lang."""
    win = max(1, int(0.01 * sr))
    n = len(x) // win
    if n < 3:
        return []
    rms = np.sqrt(np.mean(x[: n * win].reshape(n, win) ** 2, axis=1))
    voiced = rms[rms > rms.max() * 0.05]
    level = float(np.percentile(voiced, 60)) if len(voiced) else float(rms.max())
    quiet = rms < level * 0.06  # ca. -24 dB unter dem Sprechpegel
    gaps, start = [], None
    for i, q in enumerate(list(quiet) + [False]):
        if q and start is None:
            start = i
        elif not q and start is not None:
            if (i - start) * win >= min_gap_s * sr:
                gaps.append((start * win, i * win))
            start = None
    return gaps


def cut_filler(samples, sr: int, text: str, filler: str, lang: str = "de") -> np.ndarray | None:
    """Audio bis zum Ende des echten Satzes (ohne Füllsatz), oder None, wenn
    die Stelle nicht sicher zu finden ist. Bevorzugt Whisper-Wortzeiten,
    sonst die letzte Pause vor dem Füllsatz."""
    x = np.asarray(samples, dtype=np.float32).reshape(-1)
    if len(x) == 0:
        return None
    nz = np.nonzero(np.abs(x) > 1e-4)[0]
    if len(nz) == 0:
        return None
    x_end = int(nz[-1]) + 1
    gaps = [g for g in _silence_gaps(x[:x_end], sr) if g[0] > int(0.3 * sr)]
    cut = None
    exp, fill = words(text), words(filler)
    model = _load() if (enabled() and exp) else None
    if model is not None:
        tail_s = 5.0
        off = max(0, x_end - int(tail_s * sr))
        y = x[off:x_end]
        if sr != 16000:
            m = int(len(y) * 16000 / sr)
            y = np.interp(np.linspace(0, len(y) - 1, m), np.arange(len(y)), y).astype(np.float32)
        try:
            segs, _ = model.transcribe(np.concatenate([y, np.zeros(8000, np.float32)]), language=lang,
                                       beam_size=1, vad_filter=False, word_timestamps=True,
                                       condition_on_previous_text=False)
            heard = [(words(w.word), w.start, w.end) for s in segs for w in (s.words or [])]
            heard = [(ws[0], a, b) for ws, a, b in heard if ws]
        except Exception as exc:
            log.info("Füllsatz: Wortzeiten nicht ermittelbar: %s", exc)
            heard = []
        # erstes Wort des Füllsatzes von hinten suchen; davor endet der echte Satz
        if len(heard) > len(fill):
            k = len(heard) - len(fill)
            if all(difflib.SequenceMatcher(None, a, b).ratio() >= 0.6
                   for a, (b, _, _) in zip(fill, heard[k:])):
                fill_start = off + int(heard[k][1] * sr)
                word_end = off + int(heard[k - 1][2] * sr)
                # in der Pause dazwischen schneiden (falls vorhanden), sonst knapp vor dem Füllsatz
                inside = [g for g in gaps if g[0] < fill_start and g[1] > word_end - int(0.05 * sr)]
                cut = inside[-1][0] + int(0.04 * sr) if inside else max(word_end, fill_start - int(0.03 * sr))
    if cut is None and gaps:
        # ohne Spracherkennung: letzte Pause, nach der noch etwa der Füllsatz kommt
        # die letzte Pause, nach der nur noch etwa so viel kommt wie der Füllsatz
        rest = [g for g in gaps if 0.25 <= (x_end - g[1]) / sr <= 0.5 + 0.09 * len(filler)]
        if rest:
            cut = rest[-1][0] + int(0.04 * sr)
    if cut is None or cut < int(0.2 * sr):
        return None
    out = x[:cut].copy()
    ramp = min(len(out), int(0.012 * sr))
    out[-ramp:] *= (0.5 + 0.5 * np.cos(np.linspace(0, np.pi, ramp))).astype(np.float32)
    return out
