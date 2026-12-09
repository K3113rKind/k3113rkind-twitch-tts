import numpy as np

from app.klang import abrupt_end

SR = 24000


def _voice(seconds, decay=True):
    t = np.arange(int(SR * seconds)) / SR
    x = 0.3 * np.sin(2 * np.pi * 180 * t) * (1 + 0.3 * np.sin(2 * np.pi * 3 * t))
    if decay:  # natürliches Ausklingen über 150 ms
        n = int(0.15 * SR)
        x[-n:] *= np.linspace(1, 0, n) ** 2
    return x.astype(np.float32)


def test_natural_end_is_fine():
    x = np.concatenate([_voice(2.0), np.zeros(int(0.15 * SR), np.float32)])
    assert not abrupt_end(x, SR)


def test_cut_end_detected():
    x = np.concatenate([_voice(2.0, decay=False), np.zeros(int(0.15 * SR), np.float32)])
    assert abrupt_end(x, SR)


def test_short_or_silent():
    assert not abrupt_end(np.zeros(SR, np.float32), SR)
    assert not abrupt_end(_voice(0.1, decay=False), SR)
