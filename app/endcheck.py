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


def complete(samples, sr: int, text: str) -> bool | None:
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
        segments, _ = model.transcribe(x, language="de", beam_size=1, vad_filter=False,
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
