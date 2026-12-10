import numpy as np

from app import sprecher


class W:
    def __init__(self, word, start, end):
        self.word, self.start, self.end, self.probability = word, start, end, 0.9


def _conversation():
    """A und B wechseln sich ab, je ein ganzer Satz (~2 s), A tief, B hoch."""
    sr, words, audio = 24000, [], []
    t = 0.0
    for k in range(10):
        who = "A" if k % 2 == 0 else "B"
        freq = 140 if who == "A" else 320
        n = int(2.0 * sr)
        audio.append(0.2 * np.sin(2 * np.pi * freq * np.arange(n) / sr).astype(np.float32))
        audio.append(np.zeros(int(0.3 * sr), np.float32))
        for m in range(4):
            words.append(W(f"{who}{k}w{m}" + ("." if m == 3 else ""), t + m * 0.5, t + m * 0.5 + 0.45))
        t += 2.3
    return np.concatenate(audio), words


class FakeEncoder:
    """Fingerabdruck = Energie in Frequenzbändern (reicht für Sinus-Sprecher)."""

    def __call__(self, x):
        spec = np.abs(np.fft.rfft(x[:24000]))
        bands = np.array_split(spec[:1000], 20)
        v = np.array([b.sum() for b in bands]) + 1e-3
        return v / np.linalg.norm(v)


def test_utterances_split_at_sentence_end():
    _, words = _conversation()
    utts = sprecher.utterances(words)
    assert len(utts) == 10
    assert utts[0].text.endswith("A0w3.") and utts[1].text.startswith("B1")


def test_diarize_two_speakers_and_sets():
    audio, words = _conversation()
    speakers = sprecher.diarize(audio, words, FakeEncoder())
    assert [s.label for s in speakers] == ["A", "B"]
    for s in speakers:
        first = {u.text[0] for u in s.utts}
        assert len(first) == 1  # nur Sätze einer Person
    sets = sprecher.pick_sets(speakers[0], ideal=6)
    assert sets and 4 <= sum(u.dur for u in sets[0]) <= 10
    assert all(a.start < b.start for a, b in zip(sets[0], sets[0][1:]))  # zeitlich sortiert
    if len(sets) > 1:
        assert not {id(u) for u in sets[0]} & {id(u) for u in sets[1]}


def test_single_speaker_stays_one():
    audio, words = _conversation()
    enc = lambda x: np.ones(20)  # noqa: E731 – alle gleich
    speakers = sprecher.diarize(audio, words, enc)
    assert len(speakers) == 1
