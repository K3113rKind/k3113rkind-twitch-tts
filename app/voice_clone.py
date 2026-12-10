"""Eigene Stimme aus Video-Link oder Audiodatei erzeugen (Qwen-Stimmklonen).

Läuft als eigener Prozess (python -m app.voice_clone …), gestartet von der
Weboberfläche: Speicher von Demucs/Whisper ist danach sofort wieder frei, und
ein Absturz trifft nicht die App. Ablauf:

  1. Ton holen: YouTube-/Twitch-Link per yt-dlp (mit Deno), oder Datei
  2. Stimme von Musik trennen (BS-RoFormer, Rückfall Demucs htdemucs; CPU)
  3. Mit Wort-Zeitstempeln abschreiben (faster-whisper, CPU)
  4. Besten Abschnitt der gewünschten Länge wählen (Satzgrenzen, keine langen
     Pausen, sicher erkannte Wörter)
  5. NAME.wav (24 kHz mono) + NAME.txt in den Referenzordner
  6. Qwen-Base-Modelle in den HF-Cache laden, falls sie fehlen

Fortschritt geht zeilenweise als "SCHRITT: …" auf stdout, das Ergebnis als
letzte Zeile "ERGEBNIS {json}".
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from .voices import QWEN_BASE_MODELS, ref_dir

# large-v3: deutlich genauere Abschrift. Qwen klont aus Ton UND Text der
# Referenz – jedes falsch erkannte Wort verschlechtert den Klon.
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "large-v3")
CANDIDATES = 3  # so viele Ausschnitte zur Auswahl
MIN_SHIFT_S = 2.5  # Kandidaten unterscheiden sich in Anfang oder Ende um mindestens so viel
PAD_S = 0.15  # Luft vor/nach dem Abschnitt


def _hf_cached(repo: str) -> bool:
    """Liegt das Hugging-Face-Modell schon im Cache (kein Download nötig)?"""
    try:
        from huggingface_hub import snapshot_download

        snapshot_download(repo, local_files_only=True)
        return True
    except Exception:
        return False


def step(text: str) -> None:
    print(f"SCHRITT: {text}", flush=True)


def run(*cmd: str) -> None:
    subprocess.run(cmd, check=True)


# ------------------------------------------------------------------ 1. Ton
def _hms(sec: float) -> str:
    sec = int(round(sec))
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}" if sec >= 3600 else f"{sec // 60}:{sec % 60:02d}"


def fetch(source: str, work: Path, start: float | None = None, end: float | None = None) -> Path:
    """start/end (Sekunden): nur diesen Ausschnitt verwenden – z. B. die
    Stelle im Video, an der genau die gewünschte Person spricht."""
    part = start is not None or end is not None
    span = f"{_hms(start or 0)}–{_hms(end) if end else 'Ende'}"
    if source.startswith(("http://", "https://")):
        step(f"Ton aus dem Video laden (yt-dlp){' – Ausschnitt ' + span if part else ''} …")
        section = ["--download-sections", f"*{start or 0}-{end if end else 'inf'}"] if part else []
        run("yt-dlp", "--no-playlist", "--quiet", "--no-warnings", "-f", "bestaudio/best", *section,
            "-x", "--audio-format", "wav", "-o", str(work / "quelle.%(ext)s"), source)
        found = sorted(work.glob("quelle.*"))
        if not found:
            raise RuntimeError("yt-dlp hat keine Audiodatei geliefert.")
        return found[0]
    path = Path(source)
    if not path.is_file():
        raise RuntimeError(f"Datei nicht gefunden: {source}")
    if part:
        step(f"Ausschnitt {span} aus der Datei schneiden …")
        out = work / "quelle_ausschnitt.wav"
        run("ffmpeg", "-loglevel", "error", "-y", *(["-ss", str(start)] if start else []),
            *(["-to", str(end)] if end else []), "-i", str(path), "-vn", str(out))
        return out
    return path


def limit_length(path: Path, work: Path, no_end: bool) -> Path:
    """Lange Aufnahmen begrenzen (Trennung und Abschrift dauern sonst ewig,
    und hunderte Sätze will niemand durchhören)."""
    if not no_end or MAX_SOURCE_S <= 0:
        return path
    res = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                          "default=nw=1:nk=1", str(path)], capture_output=True, text=True)
    try:
        dur = float(res.stdout.strip())
    except ValueError:
        return path
    if dur <= MAX_SOURCE_S + 5:
        return path
    step(f"Aufnahme ist {_hms(dur)} lang – nehme die ersten {_hms(MAX_SOURCE_S)} "
         "(mit Start/Ende lässt sich eine andere Stelle wählen)")
    out = work / "quelle_begrenzt.wav"
    run("ffmpeg", "-loglevel", "error", "-y", "-t", str(MAX_SOURCE_S), "-i", str(path), "-vn", str(out))
    return out


def to_wav(src: Path, dst: Path, rate: int, channels: int) -> None:
    run("ffmpeg", "-loglevel", "error", "-y", "-i", str(src), "-ac", str(channels),
        "-ar", str(rate), str(dst))


def describe(path: Path, label: str) -> None:
    """Länge und Pegel in den Status schreiben – damit man ohne Shell sieht,
    ob die Aufnahme zu kurz oder zu leise war."""
    try:
        import numpy as np
        import soundfile as sf

        tmp = path.parent / f".{label}-pruefen.wav"
        to_wav(path, tmp, 16000, 1)
        audio, rate = sf.read(tmp, dtype="float32")
        tmp.unlink(missing_ok=True)
        if not len(audio):
            step(f"{label}: leer!")
            return
        peak = float(np.max(np.abs(audio)))
        rms = float(np.sqrt(np.mean(audio ** 2)))
        db = lambda v: 20 * np.log10(max(v, 1e-9))  # noqa: E731
        hint = " – sehr leise!" if db(peak) < -25 else ""
        step(f"{label}: {len(audio) / rate:.1f} s, Spitze {db(peak):.0f} dB, "
             f"Mittel {db(rms):.0f} dB{hint}".replace(".", ","))
    except Exception as exc:  # nur Anzeige, nie ein Abbruchgrund
        step(f"{label}: nicht prüfbar ({str(exc)[:80]})")


# ------------------------------------------------------------ 2. Trennen
SEPARATOR_PYTHON = os.environ.get("SEPARATOR_PYTHON", "/opt/separator/bin/python")
SEPARATOR_MODELS = os.environ.get("SEPARATOR_MODELS", "/hf/audio-separator")


KARAOKE_MODEL = os.environ.get("SEPARATOR_KARAOKE_MODEL",
                               "mel_band_roformer_karaoke_aufr33_viperx_sdr_10.1956.ckpt")


def separate(source: Path, work: Path, singing: bool = False) -> Path:
    """Stimme freistellen. Bevorzugt BS-RoFormer (eigene venv, siehe
    app/separate_worker.py), Rückfall auf Demucs htdemucs, falls die venv
    fehlt oder das Modell nicht geladen werden kann."""
    stereo = work / "stereo.wav"
    to_wav(source, stereo, 44100, 2)
    vocals = work / "stimme_stereo.wav"
    if Path(SEPARATOR_PYTHON).is_file():
        os.makedirs(SEPARATOR_MODELS, exist_ok=True)
        model = os.environ.get("SEPARATOR_MODEL", "model_bs_roformer_ep_317_sdr_12.9755.ckpt")
        first = not (Path(SEPARATOR_MODELS) / model).is_file()
        step("Stimme von Musik trennen (BS-RoFormer" + (", lade Modell einmalig herunter" if first else "")
             + ") …")
        worker = Path(__file__).with_name("separate_worker.py")
        env = dict(os.environ)
        if singing:
            env["SEPARATOR_KARAOKE"] = KARAOKE_MODEL
            if not env.get("SEPARATOR_DEREVERB", "x"):  # abgeschaltet? Gesang trotzdem enthallen
                env["SEPARATOR_DEREVERB"] = "dereverb_mel_band_roformer_anvuew_sdr_19.1729.ckpt"
            step("Gesang-Modus: danach Hauptstimme von Chor/Begleitgesang trennen und Hall entfernen"
                 + (" (lade Modell einmalig herunter)" if not (Path(SEPARATOR_MODELS) / KARAOKE_MODEL).is_file()
                    else ""))
        res = subprocess.run([SEPARATOR_PYTHON, str(worker), str(stereo), str(vocals),
                              SEPARATOR_MODELS], capture_output=True, text=True, env=env)
        if res.returncode == 0 and vocals.is_file():
            for line in res.stderr.splitlines():
                if line.startswith(("Enthallt", "Enthallung übersprungen", "Getrennt in",
                                    "Hauptstimme")):
                    step(line.strip()[:200])
            out = work / "stimme_komplett.wav"
            to_wav(vocals, out, 24000, 1)
            return out
        print("BS-RoFormer fehlgeschlagen, nehme Demucs:", res.stderr.strip()[-600:], flush=True)
    return separate_demucs(stereo, work)


def separate_demucs(stereo: Path, work: Path) -> Path:
    """Demucs über die Python-API; Ein-/Ausgabe per ffmpeg/soundfile statt
    torchaudio (dessen Speicherfunktionen wurden in neuen Versionen umgebaut)."""
    step("Stimme von Musik trennen (Demucs) …")
    import soundfile as sf
    import torch
    from demucs.apply import apply_model
    from demucs.pretrained import get_model

    audio, _ = sf.read(stereo, dtype="float32", always_2d=True)
    wav = torch.from_numpy(audio.T.copy())
    ref = wav.mean(0)
    mean, std = ref.mean(), ref.std() + 1e-8
    model = get_model("htdemucs")
    model.eval()
    with torch.no_grad():
        sources = apply_model(model, ((wav - mean) / std)[None], device="cpu",
                              split=True, overlap=0.25, progress=False)[0]
    vocals = (sources[model.sources.index("vocals")] * std + mean).numpy()
    sf.write(work / "stimme_stereo.wav", vocals.T, 44100)
    out = work / "stimme_komplett.wav"
    to_wav(work / "stimme_stereo.wav", out, 24000, 1)
    del model, sources
    return out


# ---------------------------------------------------------- 3. Abschrift
def transcribe(path: Path, work: Path):
    first = "/" not in WHISPER_MODEL and not _hf_cached(f"Systran/faster-whisper-{WHISPER_MODEL}")
    step(f"Abschreiben (Whisper {WHISPER_MODEL}" + (", lade Modell einmalig herunter" if first else "")
         + ") …")
    import soundfile as sf
    from faster_whisper import WhisperModel

    w16 = work / "whisper.wav"
    to_wav(path, w16, 16000, 1)
    audio, _ = sf.read(w16, dtype="float32")
    model = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8",
                         cpu_threads=int(os.environ.get("CLONE_THREADS", "0") or 0))
    # Sprache erkennen statt fest Deutsch: Die Abschrift muss wortgenau zur
    # Aufnahme passen – bei einem englischen Video also englisch. Unsichere
    # Erkennung (Musik, Lärm) -> wie bisher Deutsch.
    language = "de"
    try:
        lang, prob, _all = model.detect_language(audio)
        if lang != "de" and prob >= 0.7:
            language = lang
        step(f"Sprache erkannt: {lang} ({prob:.0%})".replace(".", ",")
             + ("" if language == lang else " – unsicher, nehme Deutsch"))
    except Exception as exc:  # ältere faster-whisper ohne detect_language
        step(f"Spracherkennung nicht möglich ({str(exc)[:60]}) – nehme Deutsch")
    segments, _ = model.transcribe(audio, language=language, beam_size=5, word_timestamps=True)
    words = [w for s in segments for w in (s.words or [])]
    for w in words:
        w.word = w.word.strip()
    transcribe.language = language
    return [w for w in words if w.word]


transcribe.language = "de"


# ------------------------------------------------- 4. Abschnitt auswählen
def ends_sentence(word: str) -> bool:
    return word.endswith((".", "!", "?", "…"))


class Envelope:
    """Pegelverlauf der Stimmspur (10-ms-Raster) – um Schnitte nur in echte
    Sprechpausen zu legen. Whispers Wortzeiten sind oft um 50–200 ms daneben;
    ein Schnitt dort trennt den letzten Laut ab oder beginnt mitten im Wort.
    Eine Vorlage, die mitten im Wort endet, bringt Qwen/Pocket bei, ebenfalls
    abgehackt zu enden."""

    STEP = 0.01

    @classmethod
    def from_file(cls, path: Path) -> "Envelope":
        import soundfile as sf

        audio, sr = sf.read(path, dtype="float32", always_2d=True)
        return cls(audio.mean(axis=1), sr)

    def __init__(self, x, sr: int) -> None:
        import numpy as np

        win = max(1, int(sr * self.STEP))
        n = len(x) // win
        self.rms = np.sqrt(np.mean(x[: n * win].reshape(n, win) ** 2, axis=1)) if n else np.zeros(1)
        self.length = len(x) / sr
        voiced = self.rms[self.rms > self.rms.max() * 0.05] if n else self.rms
        level = float(np.percentile(voiced, 75)) if len(voiced) else 0.0
        self.quiet_level = level * 0.12  # ~ -18 dB unter dem Sprechpegel

    def _i(self, t: float) -> int:
        return max(0, min(len(self.rms) - 1, int(t / self.STEP)))

    def quiet_after(self, t: float, limit: float, need: float = 0.03) -> float | None:
        """Beginn der ersten ruhigen Stelle (mind. need s) zwischen t und
        limit, sonst None (Sprechen läuft durch = Wort geht weiter)."""
        run_len, need_n = 0, max(1, int(need / self.STEP))
        for k in range(self._i(t), self._i(min(limit, self.length)) + 1):
            if self.rms[k] < self.quiet_level:
                run_len += 1
                if run_len >= need_n:
                    return (k - need_n + 1) * self.STEP
            else:
                run_len = 0
        return None

    def quiet_before(self, t: float, limit: float, need: float = 0.03) -> float | None:
        """Ende der letzten ruhigen Stelle zwischen limit und t (rückwärts)."""
        run_len, need_n = 0, max(1, int(need / self.STEP))
        for k in range(self._i(t), self._i(max(limit, 0.0)) - 1, -1):
            if self.rms[k] < self.quiet_level:
                run_len += 1
                if run_len >= need_n:
                    return (k + need_n) * self.STEP
            else:
                run_len = 0
        return None

    def start_of(self, words, i: int) -> float | None:
        """Sauberer Anfang vor Wort i oder None (beginnt mitten im Wort)."""
        lo = max(words[i - 1].end - 0.05 if i > 0 else 0.0, words[i].start - 0.4)
        return self.quiet_before(words[i].start + 0.03, lo)

    def end_of(self, words, j: int) -> float | None:
        """Sauberes Ende nach Wort j oder None (endet mitten im Wort, z. B.
        weil die Aufnahme dort aufhört). Bevorzugt eine längere Ruhe: die
        kurze Stille vor einem Verschlusslaut am Wortende („Lap-top“, „ha-t“)
        ist sonst schon „ruhig“ und der letzte Laut fiele weg."""
        hi = min(words[j + 1].start + 0.05 if j + 1 < len(words) else self.length,
                 words[j].end + 0.8)
        lo = max(words[j].end - 0.05, words[j].start)
        for need in (0.15, 0.08, 0.03):
            q = self.quiet_after(lo, hi, need)
            if q is not None:
                return q
        return None


def pick_windows(words, ideal: float, count: int = CANDIDATES,
                 env: Envelope | None = None) -> list[tuple[int, int]]:
    """Die besten, hörbar verschiedenen Abschnitte (bester zuerst).
    Bewertung wie bisher: Satzgrenzen, Länge nahe am Ziel, keine langen
    Pausen, sicher erkannte Wörter. Mit env nur Abschnitte, die in einer
    echten Pause beginnen und enden (kein halbes Wort am Rand)."""
    lo, hi = max(ideal - 2, 3.0), ideal + 2
    ok_start = [env.start_of(words, k) is not None for k in range(len(words))] if env else None
    ok_end = [env.end_of(words, k) is not None for k in range(len(words))] if env else None
    scored = []
    for i in range(len(words)):
        for j in range(i, len(words)):
            dur = words[j].end - words[i].start
            if dur > hi:
                break
            if dur < lo:
                continue
            seq = words[i:j + 1]
            gaps = [b.start - a.end for a, b in zip(seq, seq[1:])]
            score = 3.0 if i == 0 or ends_sentence(words[i - 1].word) else 0.0
            score += 3 if ends_sentence(words[j].word) else (1 if words[j].word.endswith(",") else 0)
            score -= abs(dur - ideal) * 0.5
            score -= sum(max(0.0, g - 0.6) for g in gaps) * 2
            score += 4 * (sum(w.probability for w in seq) / len(seq))
            if env is not None and not (ok_start[i] and ok_end[j]):
                score -= 100  # nur, wenn es gar nicht anders geht
            scored.append((score, i, j))
    scored.sort(reverse=True)
    # Überschneiden ist erlaubt (bei kurzen Videos sonst nur ein Kandidat),
    # aber die Kandidaten sollen sich hörbar unterscheiden: Anfang oder Ende
    # mindestens MIN_SHIFT_S auseinander.
    picked: list[tuple[int, int]] = []
    for _score, i, j in scored:
        a, b = words[i].start, words[j].end
        if all(abs(a - words[pi].start) >= MIN_SHIFT_S or abs(b - words[pj].end) >= MIN_SHIFT_S
               for pi, pj in picked):
            picked.append((i, j))
            if len(picked) >= count:
                break
    if not picked:  # zu wenig Sprache oder keine passende Länge
        j = max((k for k in range(len(words)) if words[k].end - words[0].start <= hi), default=len(words) - 1)
        picked = [(0, j)]
    return picked


def candidates_dir(name: str) -> Path:
    return ref_dir() / ".kandidaten" / name


def cut(vocals: Path, words, i: int, j: int, dst: Path, env: Envelope | None = None) -> dict:
    """Abschnitt i..j als dst.wav (24 kHz mono, Lautheit angeglichen) + dst.txt.
    Schnitte liegen in der nächsten echten Pause (env), nicht stur auf
    Whispers Wortzeiten – so bleibt der letzte Laut vollständig."""
    prev_end = words[i - 1].end if i > 0 else 0.0
    next_start = words[j + 1].start if j + 1 < len(words) else words[j].end + PAD_S
    start = max(prev_end, words[i].start - PAD_S, 0.0)
    end = min(next_start, words[j].end + PAD_S)
    if env is not None:
        q0, q1 = env.start_of(words, i), env.end_of(words, j)
        if q0 is not None:
            start = max(0.0, q0 - 0.06)
        if q1 is not None:
            end = min(env.length, q1 + 0.08)
    dur = end - start
    text = " ".join(w.word for w in words[i:j + 1])

    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_wav = dst.parent / f".{dst.name}.wav.tmp"
    fade = f"afade=t=in:d=0.03,afade=t=out:st={max(dur - 0.05, 0):.3f}:d=0.05,loudnorm=I=-20:TP=-2"
    run("ffmpeg", "-loglevel", "error", "-y", "-ss", f"{start:.3f}", "-t", f"{dur:.3f}",
        "-i", str(vocals), "-af", fade, "-ac", "1", "-ar", "24000", "-f", "wav", str(tmp_wav))
    dst.with_suffix(".txt").write_text(text + "\n", encoding="utf-8")
    os.replace(tmp_wav, dst.with_suffix(".wav"))  # erst jetzt sichtbar -> nie halbfertig
    return {"start": round(start, 1), "end": round(end, 1), "seconds": round(dur, 1), "text": text}


def cut_candidates(vocals: Path, words, windows, name: str, env: Envelope | None = None) -> dict:
    """Alle Kandidaten nach .kandidaten/NAME/1..n, Kandidat 1 (der beste)
    zusätzlich als NAME.wav/.txt – die Stimme ist also sofort nutzbar und
    lässt sich in der Oberfläche auf einen anderen Kandidaten umstellen."""
    folder = candidates_dir(name)
    if folder.is_dir():
        shutil.rmtree(folder, ignore_errors=True)
    cands = []
    for n, (i, j) in enumerate(windows, 1):
        info = cut(vocals, words, i, j, folder / str(n), env)
        cands.append({"idx": n, **info})
    best = folder / "1"
    tmp = ref_dir() / f".{name}.wav.tmp"
    shutil.copyfile(best.with_suffix(".wav"), tmp)
    shutil.copyfile(best.with_suffix(".txt"), ref_dir() / f"{name}.txt")
    os.replace(tmp, ref_dir() / f"{name}.wav")
    (folder / "gewaehlt").write_text("1\n", encoding="utf-8")
    return {"name": name, **cands[0], "candidates": cands, "chosen": 1}


# ------------------------------------------- 4b. Satzliste zum Auswählen
MAX_SENTENCES = int(os.environ.get("CLONE_MAX_SENTENCES", "40") or 40)
MIN_SENTENCE_S, MAX_SENTENCE_S = 1.5, 15.0
MAX_SOURCE_S = float(os.environ.get("CLONE_MAX_SOURCE_S", "300") or 300)


def sentences_dir(name: str) -> Path:
    return ref_dir() / ".saetze" / name


def sung_share(words) -> float:
    """Wie „gesungen“ wirkt ein Satz (0–1)? Gesungen werden Silben gedehnt:
    viele lange Wörter und wenige Wörter je Sekunde. Grobe Schätzung aus den
    Whisper-Zeitstempeln – nur zum Sortieren, nicht zum Aussortieren."""
    if not words:
        return 0.0
    dur = max(0.1, words[-1].end - words[0].start)
    long_words = sum(1 for w in words if (w.end - w.start) >= 0.45) / len(words)
    rate = len(words) / dur  # Sprechen ~2,5–4 Wörter/s, Gesang oft < 2
    slow = min(1.0, max(0.0, (2.6 - rate) / 1.4))
    return round(min(1.0, 0.6 * long_words / 0.4 + 0.4 * slow), 2)


def build_sentence_list(vocals: Path, words, name: str, work: Path, env: Envelope | None,
                        singing: bool = False) -> dict:
    """Erkannte Sätze einzeln speichern (Hörprobe + Text) – die Vorlage stellt
    man danach selbst aus angehakten Sätzen zusammen. Höchstens MAX_SENTENCES,
    die besten nach Länge, sicherer Erkennung und sauberen Rändern; ganz
    kurze („Yeah.“) und überlange fallen weg. Je Satz ein Stimm-Fingerabdruck
    für „Ähnliche markieren“."""
    import numpy as np
    import soundfile as sf

    from . import sprecher

    step("Sätze heraussuchen …")
    v24 = work / "stimme24.wav"
    to_wav(vocals, v24, 24000, 1)
    audio, _ = sf.read(v24, dtype="float32")
    try:
        enc = sprecher.SpeakerEncoder(QWEN_BASE_MODELS["0.6b"])
    except Exception as exc:  # nur „Ähnliche markieren“/Sprecherwechsel fehlen dann
        step(f"Stimm-Fingerabdruck nicht verfügbar ({str(exc)[:80]}) – „Ähnliche markieren“ geht dann nicht")
        enc = None
    # an jedem Satzende trennen – ein Eintrag = ein Satz, nie zwei Sprecher
    utts = sprecher.utterances(words, sentence_gap=0.0)
    if enc is not None:
        n_before = len(utts)
        utts = sprecher.split_speaker_change(utts, words, audio, 24000, enc,
                                             max_sim=float(os.environ.get("CLONE_SPLIT_SIM", "0.5")))
        if len(utts) > n_before:
            step(f"{len(utts) - n_before} Sprecherwechsel mitten im Satz erkannt – dort geteilt")
    utts = [u for u in utts if MIN_SENTENCE_S <= u.dur <= MAX_SENTENCE_S]
    if not utts:
        raise RuntimeError("Keine brauchbaren Sätze gefunden (zu kurz oder keine Sprache).")

    def score(u) -> float:
        prob = sum(w.probability for w in words[u.i:u.j + 1]) / (u.j - u.i + 1)
        clean = env is None or (env.start_of(words, u.i) is not None and env.end_of(words, u.j) is not None)
        length = 1.0 - min(abs(u.dur - 5.0), 5.0) / 5.0  # 2,5–9 s am besten
        spoken = (1.0 - sung_share(words[u.i:u.j + 1])) * 2 if singing else 0.0
        return prob * 2 + length + (1.0 if clean else 0.0) + spoken

    dropped = max(0, len(utts) - MAX_SENTENCES)
    utts = sorted(sorted(utts, key=score, reverse=True)[:MAX_SENTENCES], key=lambda u: u.start)
    folder = sentences_dir(name)
    if folder.is_dir():
        shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True, exist_ok=True)
    items = []
    for n, u in enumerate(utts, 1):
        a = env.start_of(words, u.i) if env else None
        b = env.end_of(words, u.j) if env else None
        a = max(0.0, (a - 0.06) if a is not None else u.start - 0.05)
        # Ende: etwas Ausklang, aber nie ins nächste Wort hinein
        nxt = words[u.j + 1].start - 0.02 if u.j + 1 < len(words) else len(audio) / 24000
        b = (b + 0.2) if b is not None else u.end + 0.25  # leise Auslaute (s, f, ch) nicht kappen
        b = min(len(audio) / 24000, max(min(b, nxt), u.end))
        piece = audio[int(a * 24000):int(b * 24000)].copy()
        ramp = min(len(piece) // 4, int(0.02 * 24000))
        if ramp > 1:
            piece[:ramp] *= np.linspace(0, 1, ramp)
            piece[-ramp:] *= np.linspace(1, 0, ramp)
        sf.write(folder / f"{n}.wav", piece, 24000)
        emb = None
        if enc is not None:
            try:
                emb = [round(float(v), 5) for v in enc(audio[int(u.start * 24000):int(u.end * 24000)])]
            except Exception:
                emb = None
        items.append({"idx": n, "start": round(a, 2), "end": round(b, 2),
                      "seconds": round(len(piece) / 24000, 1), "text": u.text, "emb": emb,
                      "sung": sung_share(words[u.i:u.j + 1]), "chosen": False})
    # ganze Stimmspur aufheben: Sätze lassen sich später vorn/hinten verlängern
    sf.write(folder / "stimme.wav", audio, 24000, subtype="PCM_16")
    meta = {"name": name, "language": transcribe.language, "singing": singing, "items": items}
    (folder / "saetze.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    step(f"{len(items)} Sätze zur Auswahl" + (f" ({dropped} weitere weggelassen)" if dropped else "")
         + (" – gesprochene Stellen stehen oben, ♪ = eher gesungen" if singing else "")
         + " – unten anhören, anhaken und „Vorlage bauen“")
    return {"name": name, "mode": "saetze", "sentences": len(items), "language": transcribe.language}


# ---------------------------------------------------- 6. Base-Modelle
def ensure_models() -> None:
    from huggingface_hub import snapshot_download

    for repo in QWEN_BASE_MODELS.values():
        if _hf_cached(repo):
            continue  # schon da – nichts anzeigen
        step(f"Lade Modell {repo.split('/')[-1]} einmalig herunter (~2–4 GB) …")
        snapshot_download(repo)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--quelle", required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--sekunden", type=float, default=20)
    ap.add_argument("--arbeit", required=True)
    ap.add_argument("--start", type=float, default=None, help="Ausschnitt ab Sekunde")
    ap.add_argument("--ende", type=float, default=None, help="Ausschnitt bis Sekunde")
    ap.add_argument("--direkt", action="store_true",
                    help="eigene Mikrofonaufnahme: keine Musik drin, nicht trennen/enthallen")
    ap.add_argument("--gesang", action="store_true",
                    help="Lied: Hauptstimme von Chor trennen, Hall entfernen, gesprochene Stellen bevorzugen")
    args = ap.parse_args()

    threads = int(os.environ.get("CLONE_THREADS", "0") or 0)
    if threads:
        try:
            import torch

            torch.set_num_threads(threads)
            torch.set_num_interop_threads(max(1, min(4, threads // 4)))
        except Exception:
            pass
    work = Path(args.arbeit)
    work.mkdir(parents=True, exist_ok=True)
    try:
        source = fetch(args.quelle, work, args.start, args.ende)
        source = limit_length(source, work, args.ende is None)
        describe(source, "Quelle")
        if args.direkt:
            # Trennung/Enthallung frisst bei leisen, trockenen Handyaufnahmen
            # leicht Teile der Stimme – hier gibt es nichts zu trennen
            step("Eigene Aufnahme – ohne Stimmtrennung")
            vocals = work / "stimme_komplett.wav"
            to_wav(source, vocals, 24000, 1)
        else:
            vocals = separate(source, work, args.gesang)
            describe(vocals, "Stimme")
        words = transcribe(vocals, work)
        if not words:
            raise RuntimeError("Whisper hat keine Sprache gefunden – ist in der Aufnahme jemand zu hören?")
        heard = " ".join(w.word for w in words)
        step(f"Erkannt ({len(words)} Wörter, {words[-1].end - words[0].start:.1f} s): "
             f"{heard[:160]}{'…' if len(heard) > 160 else ''}")
        env = Envelope.from_file(vocals)
        if not args.direkt:
            # Link/Datei: Satzliste zum Selbst-Auswählen statt fertiger Vorlage
            ensure_models()  # der Stimm-Fingerabdruck steckt im Qwen-Base-Modell
            result = build_sentence_list(vocals, words, args.name, work, env, args.gesang)
            print("ERGEBNIS " + json.dumps(result, ensure_ascii=False), flush=True)
            return
        step("Beste Abschnitte wählen …")
        windows = pick_windows(words, args.sekunden, env=env)
        clean = sum(1 for i, j in windows if env.start_of(words, i) is not None
                    and env.end_of(words, j) is not None)
        if clean < len(windows):
            step(f"Hinweis: {len(windows) - clean} Ausschnitt(e) ohne saubere Pause am Rand – "
                 "die Aufnahme ist dafür zu knapp geschnitten.")
        result = cut_candidates(vocals, words, windows, args.name, env)
        result["language"] = transcribe.language
        ensure_models()
        print("ERGEBNIS " + json.dumps(result, ensure_ascii=False), flush=True)
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
