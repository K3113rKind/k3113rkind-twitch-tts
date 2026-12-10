"""Stimme von Musik/Geräuschen trennen – läuft in eigener venv (/opt/separator).

Schritt 1 – Modell: BS-RoFormer (model_bs_roformer_ep_317_sdr_12.9755.ckpt) über
python-audio-separator (MIT). Stimmen-SDR 12,9 – deutlich sauberer als
Demucs htdemucs: weniger Musikreste, weniger verlorene Höhen/Zischlaute.
Gesang (SEPARATOR_KARAOKE gesetzt): zwischendurch Hauptstimme von Chor/
Hintergrundgesang trennen (Mel-Band-RoFormer-Karaoke aufr33/viperx, Stamm
„Vocals“ = Hauptstimme, „Instrumental“ = Rest inkl. Begleitgesang).
Schritt 2 – Raumhall entfernen (Mel-Band-RoFormer-Dereverb von anvuew), siehe
DEREVERB unten. Eigene venv, weil audio-separator eigene Torch-/ONNX-Versionen mitbringt.
Nur Standardbibliothek + audio_separator, keine Importe aus app/.

Aufruf: /opt/separator/bin/python app/separate_worker.py EINGABE.wav AUSGABE.wav MODELLORDNER
Gibt bei Erfolg den Pfad der Stimmspur aus (letzte Zeile).
"""

import os
import shutil
import sys

MODEL = os.environ.get("SEPARATOR_MODEL", "model_bs_roformer_ep_317_sdr_12.9755.ckpt")
# Zweiter Schritt: Raumhall aus der Stimme entfernen (Qwen kopiert ihn sonst
# mit). Leer = aus. Schlägt er fehl, bleibt die Stimmspur ohne Enthallung.
# Nur im Gesang-Modus gesetzt (app/voice_clone.py --gesang)
KARAOKE = os.environ.get("SEPARATOR_KARAOKE", "")
DEREVERB = os.environ.get("SEPARATOR_DEREVERB", "dereverb_mel_band_roformer_anvuew_sdr_19.1729.ckpt")


# Roformer-Modelle rechnen jedes Stück so oft versetzt, wie „overlap“ sagt
# (audio-separator-Standard 8). 2 ist auf der CPU ~4x schneller, der Unterschied
# in der Stimmspur ist für eine Klon-Vorlage nicht hörbar relevant.
MDXC_PARAMS = {"segment_size": 256, "override_model_segment_size": False, "batch_size": 1,
               "overlap": int(os.environ.get("SEPARATOR_OVERLAP", "2") or 2), "pitch_shift": 0}


def main() -> None:
    threads = int(os.environ.get("CLONE_THREADS", "0") or 0)
    if threads:  # sonst nimmt torch alle sichtbaren Kerne (im LXC mehr als der CT hat)
        try:
            import torch

            torch.set_num_threads(threads)
        except Exception:
            pass
    src, dst, model_dir = sys.argv[1], sys.argv[2], sys.argv[3]
    from audio_separator.separator import Separator

    out_dir = os.path.dirname(os.path.abspath(dst))
    import time

    t0 = time.perf_counter()
    sep = Separator(output_dir=out_dir, model_file_dir=model_dir,
                    output_single_stem="Vocals", output_format="WAV", mdxc_params=MDXC_PARAMS)
    sep.load_model(model_filename=MODEL)
    files = sep.separate(src)
    print(f"Getrennt in {time.perf_counter() - t0:.0f} s (Überlappung {MDXC_PARAMS['overlap']})",
          file=sys.stderr, flush=True)
    if not files:
        sys.exit("audio-separator hat keine Stimmspur geliefert")
    vocals = files[0] if os.path.isabs(files[0]) else os.path.join(out_dir, files[0])
    shutil.move(vocals, dst)
    if KARAOKE:
        lead_vocals(dst, out_dir, model_dir)
    if DEREVERB:
        dereverb(dst, out_dir, model_dir)
    print(dst, flush=True)


def lead_vocals(path: str, out_dir: str, model_dir: str) -> None:
    """Nur die Hauptstimme behalten (Chor/Begleitgesang weg); ersetzt path nur bei Erfolg."""
    from audio_separator.separator import Separator

    import time

    t0 = time.perf_counter()
    try:
        sep = Separator(output_dir=out_dir, model_file_dir=model_dir, output_single_stem="Vocals",
                        output_format="WAV", mdxc_params=MDXC_PARAMS)
        sep.load_model(model_filename=KARAOKE)
        files = [f if os.path.isabs(f) else os.path.join(out_dir, f) for f in sep.separate(path)]
    except Exception as exc:
        print(f"Hauptstimme übersprungen: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        return
    if not files:
        print("Hauptstimme übersprungen: keine Spur geliefert", file=sys.stderr, flush=True)
        return
    shutil.move(files[0], path)
    for f in files[1:]:
        if os.path.exists(f):
            os.remove(f)
    print(f"Hauptstimme freigestellt in {time.perf_counter() - t0:.0f} s ({KARAOKE})",
          file=sys.stderr, flush=True)


def dereverb(path: str, out_dir: str, model_dir: str) -> None:
    """Hall entfernen; ersetzt path nur bei Erfolg."""
    from audio_separator.separator import Separator

    try:
        sep = Separator(output_dir=out_dir, model_file_dir=model_dir, output_format="WAV",
                        mdxc_params=MDXC_PARAMS)
        sep.load_model(model_filename=DEREVERB)
        files = [f if os.path.isabs(f) else os.path.join(out_dir, f) for f in sep.separate(path)]
    except Exception as exc:  # Modell nicht verfügbar o. Ä. -> ohne Enthallung weiter
        print(f"Enthallung übersprungen: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        return
    def key(f: str) -> str:
        return os.path.basename(f).lower().replace(" ", "").replace("-", "").replace("_", "")
    dry = [f for f in files if any(k in key(f) for k in ("noreverb", "dry", "noecho"))]
    if not dry:
        print("Enthallung übersprungen: keine hallfreie Spur unter "
              + ", ".join(os.path.basename(f) for f in files), file=sys.stderr, flush=True)
    else:
        shutil.move(dry[0], path)
        print(f"Enthallt mit {DEREVERB}", file=sys.stderr, flush=True)
    for f in files:
        if os.path.exists(f) and f != path:
            os.remove(f)


if __name__ == "__main__":
    main()
