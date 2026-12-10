"""Mehrere Sprecher in einer Aufnahme auseinanderhalten (für „Stimme aus
Video“ bei Gesprächen).

Ablauf: Whisper-Wörter -> Äußerungen (zwischen Pausen bzw. Satzenden) ->
Stimm-Fingerabdruck je Äußerung mit dem Sprecher-Encoder des Qwen-Base-
Modells (derselbe, mit dem Qwen später klont; nur dieser kleine Teil wird
geladen) -> Gruppieren nach Ähnlichkeit -> Sprecher A, B, C …

Danach werden je Sprecher ganze Sätze zu einer Vorlage aneinandergereiht
(kurze Stille dazwischen) – passend für Gespräche, in denen niemand lange am
Stück redet.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

import numpy as np

# Mindest-Trennschärfe (Silhouette), ab der mehrere Sprecher angenommen werden
MIN_SEPARATION = float(os.environ.get("CLONE_SPK_MIN_SEP", "0.08") or 0.08)
MIN_UTT_S = 0.8  # kürzere Äußerungen: Fingerabdruck zu unsicher
MIN_SPEAKER_S = 5.0  # Sprecher mit weniger Sprechzeit nicht anbieten
MAX_SPEAKERS = 4
GAP_S = 0.25  # Stille zwischen aneinandergereihten Sätzen


@dataclass
class Utt:
    i: int  # erstes Wort
    j: int  # letztes Wort
    start: float
    end: float
    text: str
    emb: np.ndarray | None = None
    speaker: int = -1

    @property
    def dur(self) -> float:
        return self.end - self.start


@dataclass
class Speaker:
    label: str
    utts: list = field(default_factory=list)

    @property
    def seconds(self) -> float:
        return sum(u.dur for u in self.utts)


def utterances(words, pause: float = 0.4, sentence_gap: float = 0.15) -> list[Utt]:
    """Wörter zu Äußerungen: Trennung an Pausen ab `pause` s, an Satzenden
    schon ab `sentence_gap` s (Sprecherwechsel in Gesprächen sind oft fast
    nahtlos; 0 = an jedem Satzende trennen)."""
    out, i = [], 0
    for k in range(len(words)):
        last = k == len(words) - 1
        gap = None if last else words[k + 1].start - words[k].end
        sentence_end = words[k].word.endswith((".", "!", "?", "…"))
        if last or gap >= pause or (sentence_end and gap >= sentence_gap):
            out.append(Utt(i, k, words[i].start, words[k].end,
                           " ".join(w.word for w in words[i:k + 1])))
            i = k + 1
    return out


def split_speaker_change(utts, words, audio, sr: int, enc, min_side: float = 1.5,
                         max_sim: float = 0.5) -> list[Utt]:
    """Lange Äußerungen an einem Sprecherwechsel teilen, den Whisper nicht
    als Satzende erkannt hat: an Wortgrenzen beide Hälften per Fingerabdruck
    vergleichen; ist die unähnlichste Stelle deutlich verschieden (Kosinus
    unter max_sim), dort teilen (rekursiv)."""

    def emb(a: float, b: float):
        v = np.asarray(enc(audio[int(a * sr):int(b * sr)]), dtype=np.float32)
        return v / max(float(np.linalg.norm(v)), 1e-9)

    def text(i: int, j: int) -> str:
        return " ".join(w.word for w in words[i:j + 1])

    out = []
    todo = list(utts)
    while todo:
        u = todo.pop(0)
        if u.dur < 2 * min_side:
            out.append(u)
            continue
        cuts = [k for k in range(u.i, u.j)
                if words[k].end - u.start >= min_side and u.end - words[k + 1].start >= min_side]
        if len(cuts) > 8:  # nicht jede Wortgrenze rechnen: bevorzugt Pausen, sonst gleichmäßig
            by_gap = sorted(cuts, key=lambda k: words[k + 1].start - words[k].end, reverse=True)[:4]
            step = len(cuts) / 4
            cuts = sorted(set(by_gap) | {cuts[int(n * step)] for n in range(4)})
        best, best_sim = None, 1.0
        for k in cuts:
            try:
                sim = float(emb(u.start, words[k].end) @ emb(words[k + 1].start, u.end))
            except Exception:
                continue
            if sim < best_sim:
                best, best_sim = k, sim
        if best is None or best_sim >= max_sim:
            out.append(u)
            continue
        todo[:0] = [Utt(u.i, best, u.start, words[best].end, text(u.i, best)),
                    Utt(best + 1, u.j, words[best + 1].start, u.end, text(best + 1, u.j))]
    return out


def _silhouette(dist: np.ndarray, label: list[int]) -> float:
    lab = np.asarray(label)
    ks = sorted(set(label))
    if len(ks) < 2:
        return -1.0
    sc = []
    for i in range(len(lab)):
        own = lab == lab[i]
        if own.sum() <= 1:
            sc.append(0.0)
            continue
        a = dist[i, own].sum() / (own.sum() - 1)
        b = min(dist[i, lab == k].mean() for k in ks if k != lab[i])
        sc.append((b - a) / max(a, b, 1e-9))
    return float(np.mean(sc))


def cluster(embs: np.ndarray, weights: np.ndarray, max_k: int = MAX_SPEAKERS,
            min_score: float = MIN_SEPARATION, info: dict | None = None) -> list[int]:
    """Agglomeratives Gruppieren (Average Linkage, Kosinus). Die Zahl der
    Sprecher wird nicht über eine feste Schwelle bestimmt (die hängt stark
    vom Fingerabdruck-Modell ab), sondern über die beste Trennschärfe
    (Silhouette) für 2..max_k Gruppen; zu unscharf -> ein Sprecher.
    Gruppennummer 0 = größte Gruppe nach Gewicht."""
    n = len(embs)
    if n == 0:
        return []
    x = embs / np.maximum(np.linalg.norm(embs, axis=1, keepdims=True), 1e-9)
    sim = x @ x.T
    dist = 1.0 - sim
    groups = [[k] for k in range(n)]
    g = sim.copy()
    np.fill_diagonal(g, -np.inf)
    size = np.ones(n)
    alive = np.ones(n, dtype=bool)
    snapshots: dict[int, list[list[int]]] = {}
    while alive.sum() > 1:
        k_now = int(alive.sum())
        if k_now <= max_k:
            snapshots[k_now] = [list(grp) for grp in groups if grp]
        idx = np.argmax(np.where(alive[:, None] & alive[None, :], g, -np.inf))
        a, b = divmod(int(idx), n)
        g[a, :] = (g[a, :] * size[a] + g[b, :] * size[b]) / (size[a] + size[b])
        g[:, a] = g[a, :]
        g[a, a] = -np.inf
        size[a] += size[b]
        alive[b] = False
        groups[a] += groups[b]
        groups[b] = []
    best_k, best_s, scores = 1, min_score, {}
    for k, grps in sorted(snapshots.items()):
        lab = [0] * n
        for c, grp in enumerate(grps):
            for m in grp:
                lab[m] = c
        # Gruppen mit nur einer Äußerung zählen nicht als Sprecher
        if min(len(grp) for grp in grps) < 2:
            continue
        s = _silhouette(dist, lab)
        scores[k] = round(s, 3)
        if s > best_s:
            best_k, best_s = k, s
    if info is not None:
        off = sim[~np.eye(n, dtype=bool)]
        info.update(scores=scores, k=best_k, sim_mean=float(off.mean()) if n > 1 else 1.0)
    live = snapshots.get(best_k) if best_k > 1 else [list(range(n))]
    live = sorted(live, key=lambda grp: -float(weights[grp].sum()))
    label = [0] * n
    for c, grp in enumerate(live):
        for k in grp:
            label[k] = c
    return label


class SpeakerEncoder:
    """Nur der Sprecher-Encoder aus dem Qwen-Base-Modell (wenige MB statt
    des ganzen Sprachmodells)."""

    def __init__(self, repo: str) -> None:
        import glob

        import torch
        from huggingface_hub import snapshot_download
        from qwen_tts.core.models.configuration_qwen3_tts import Qwen3TTSConfig
        from qwen_tts.core.models.modeling_qwen3_tts import Qwen3TTSSpeakerEncoder, mel_spectrogram
        from safetensors import safe_open

        path = snapshot_download(repo)
        cfg = Qwen3TTSConfig.from_pretrained(path)
        enc = Qwen3TTSSpeakerEncoder(cfg.speaker_encoder_config)
        state = {}
        for f in glob.glob(os.path.join(path, "*.safetensors")):
            with safe_open(f, framework="pt") as st:
                for key in st.keys():
                    if key.startswith("speaker_encoder."):
                        state[key[len("speaker_encoder."):]] = st.get_tensor(key)
        if not state:
            raise RuntimeError("Sprecher-Encoder nicht im Modell gefunden")
        enc.load_state_dict(state)
        self.enc = enc.float().eval()
        self.mel = mel_spectrogram
        self.torch = torch

    def __call__(self, audio24k: np.ndarray) -> np.ndarray:
        torch = self.torch
        with torch.inference_mode():
            mels = self.mel(torch.from_numpy(audio24k.astype(np.float32)).unsqueeze(0), n_fft=1024,
                            num_mels=128, sampling_rate=24000, hop_size=256, win_size=1024,
                            fmin=0, fmax=12000).transpose(1, 2)
            return self.enc(mels.float())[0].float().cpu().numpy().reshape(-1)


def diarize(audio24k: np.ndarray, words, encoder, info: dict | None = None) -> list[Speaker]:
    """Sprecher in der Aufnahme (größter zuerst). Ein Eintrag = nur einer."""
    utts = [u for u in utterances(words) if u.dur >= MIN_UTT_S]
    if len(utts) < 2:
        return [Speaker("A", utts)] if utts else []
    for u in utts:
        a, b = int(u.start * 24000), int(u.end * 24000)
        u.emb = encoder(audio24k[a:b])
    labels = cluster(np.stack([u.emb for u in utts]), np.array([u.dur for u in utts]), info=info)
    if info is not None:
        info["utts"] = len(utts)
    groups: dict[int, list[Utt]] = {}
    for u, c in zip(utts, labels):
        u.speaker = c
        groups.setdefault(c, []).append(u)
    speakers = [Speaker("", groups[c]) for c in sorted(groups)]
    speakers = [s for s in speakers if s.seconds >= MIN_SPEAKER_S][:MAX_SPEAKERS]
    for k, s in enumerate(speakers):
        s.label = "ABCDEFGH"[k]
    return speakers


def pick_sets(speaker: Speaker, ideal: float, count: int = 2) -> list[list[Utt]]:
    """Bis zu `count` verschiedene Satz-Sammlungen eines Sprechers mit etwa
    `ideal` Sekunden: bevorzugt lange, typische Sätze (nah am Durchschnitts-
    Fingerabdruck), in zeitlicher Reihenfolge."""
    utts = list(speaker.utts)
    if not utts:
        return []
    if utts[0].emb is not None:
        c = np.mean([u.emb / np.linalg.norm(u.emb) for u in utts], axis=0)
        typ = {id(u): float(u.emb @ c / (np.linalg.norm(u.emb) * np.linalg.norm(c) + 1e-9)) for u in utts}
    else:
        typ = {id(u): 1.0 for u in utts}
    order = sorted(utts, key=lambda u: -(typ[id(u)] * 2 + min(u.dur, 6) / 6))
    sets, used = [], set()
    for _ in range(count):
        chosen, total = [], 0.0
        for u in order:
            if id(u) in used or u.dur > ideal + 4:
                continue
            if total + u.dur > ideal + 3 and chosen:
                continue
            chosen.append(u)
            total += u.dur + GAP_S
            if total >= ideal:
                break
        if not chosen:
            break
        used.update(id(u) for u in chosen)
        sets.append(sorted(chosen, key=lambda u: u.start))
    return sets
