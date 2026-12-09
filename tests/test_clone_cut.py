"""Vorlage nur in echten Pausen schneiden (kein halbes Wort am Rand)."""
from types import SimpleNamespace as W

import numpy as np

from app.voice_clone import Envelope, pick_windows

SR = 24000


def _audio(tmp_path, segments, total):
    x = np.zeros(int(total * SR), np.float32)
    for a, b in segments:
        t = np.arange(int((b - a) * SR)) / SR
        x[int(a * SR):int(a * SR) + len(t)] = 0.3 * np.sin(2 * np.pi * 200 * t)
    return Envelope(x, SR)


def _w(word, a, b):
    return W(word=word, start=a, end=b, probability=0.9)


def test_last_word_cut_by_recording_end(tmp_path):
    # Sprechen bis zum letzten Sample: letztes Wort ist abgeschnitten
    env = _audio(tmp_path, [(0.5, 2.0), (2.3, 4.0), (4.3, 6.0)], total=6.0)
    words = [_w("Eins.", 0.5, 2.0), _w("Zwei.", 2.3, 4.0), _w("Drei", 4.3, 6.0)]
    assert env.end_of(words, 1) is not None
    assert env.end_of(words, 2) is None
    assert env.start_of(words, 0) is not None


def test_whisper_end_too_early_is_extended(tmp_path):
    # Whisper sagt Ende 1.8 s, gesprochen wird aber bis 2.0 s
    env = _audio(tmp_path, [(0.5, 2.0), (2.6, 4.0)], total=5.0)
    words = [_w("Hallo.", 0.5, 1.8), _w("Welt.", 2.6, 4.0)]
    end = env.end_of(words, 0)
    assert end is not None and 1.98 <= end <= 2.1


def test_pick_prefers_clean_windows(tmp_path):
    env = _audio(tmp_path, [(0.5, 3.0), (3.4, 6.0), (6.4, 9.0)], total=9.0)
    words = [_w("A.", 0.5, 3.0), _w("B.", 3.4, 6.0), _w("C", 6.4, 9.0)]
    wins = pick_windows(words, 5.0, count=1, env=env)
    assert wins == [(0, 1)]  # nicht bis zum abgeschnittenen "C"
