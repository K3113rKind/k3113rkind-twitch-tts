import numpy as np

from app import endcheck


def _speech(sec, sr, seed):
    rng = np.random.default_rng(seed)
    t = np.arange(int(sec * sr))
    return (0.2 * np.sin(t / 7) * (0.6 + 0.4 * rng.random(len(t)))).astype(np.float32)


def test_cut_at_pause_before_filler(monkeypatch):
    monkeypatch.setattr(endcheck, "_load", lambda: None)  # ohne Whisper: Pausen-Rückfall
    sr = 24000
    sentence = np.concatenate([_speech(0.8, sr, 1), np.zeros(int(0.12 * sr), np.float32), _speech(0.7, sr, 2)])
    filler = _speech(0.6, sr, 3)
    audio = np.concatenate([sentence, np.zeros(int(0.25 * sr), np.float32), filler,
                            np.zeros(int(0.3 * sr), np.float32)])
    out = endcheck.cut_filler(audio, sr, "Okay. Danke.", " Alles klar.")
    assert out is not None
    # Satz (inkl. innerer Pause) komplett drin, Füllsatz weg
    assert len(sentence) <= len(out) < len(sentence) + int(0.25 * sr)


class _W:
    def __init__(self, word, start, end):
        self.word, self.start, self.end = word, start, end


class _Seg:
    def __init__(self, ws):
        self.words = ws


def test_cut_with_word_times(monkeypatch):
    sr = 24000
    sentence = _speech(1.0, sr, 1)
    filler = _speech(0.6, sr, 3)
    gap = int(0.2 * sr)
    audio = np.concatenate([sentence, np.zeros(gap, np.float32), filler])

    class Fake:
        def transcribe(self, x, **k):  # Zeiten relativ zum Ausschnitt (hier ganzes Audio < 5 s)
            return [_Seg([_W(" Okay.", 0.0, 0.4), _W(" Danke.", 0.45, 1.0),
                          _W(" Alles", 1.2, 1.5), _W(" klar.", 1.5, 1.8)])], None

    monkeypatch.setattr(endcheck, "_load", lambda: Fake())
    monkeypatch.setattr(endcheck, "enabled", lambda: True)
    out = endcheck.cut_filler(audio, sr, "Okay. Danke.", " Alles klar.")
    assert out is not None
    assert len(sentence) <= len(out) <= len(sentence) + gap
