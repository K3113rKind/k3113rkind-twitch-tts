import numpy as np

from app.tts import _fade_speech_end


def test_click_before_silent_tail_is_faded():
    sr = 24000
    speech = 0.2 * np.sin(np.arange(sr) / 5).astype(np.float32)
    speech[-300:] = 0.11  # Knackser am Sprachende
    audio = np.concatenate([speech, np.zeros(sr // 2, dtype=np.float32) + 1e-5])
    out = _fade_speech_end(audio, int(0.06 * sr))
    end = len(speech)
    assert abs(out[end - 20]) < 0.01      # Knackser weich ausgeblendet
    assert np.all(out[end:] == 0)          # danach Stille
    assert abs(out[end - 3000]) == abs(audio[end - 3000])  # vorher unverändert
