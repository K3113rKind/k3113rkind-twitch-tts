"""Rechenprozess für Engines mit eigener Python-Umgebung bzw. eigenem Dienst.

Läuft NICHT im App-Interpreter, sondern mit dem Python der jeweiligen venv
(z. B. /opt/NAME) – deren Abhängigkeiten (Torch-, Transformers-
Versionen) vertragen sich nicht mit Kokoro/Qwen/Pocket. Deshalb nur
Standardbibliothek + Engine-Pakete, keine Importe aus app/.

Protokoll (eine JSON-Zeile je Auftrag auf stdin):
  {"id": 1, "text": "...", "ref_wav": "/ref/x.wav", "ref_txt": "/ref/x.txt"}
Antwort auf stdout (Bibliotheks-Ausgaben gehen nach stderr):
  @@RESULT {"id": 1, "ok": true, "npy": "/tmp/…npy", "sr": 24000,
            "compute": 1.2, "load": 0.0}
Beim Start wird das Modell sofort geladen und "@@READY" gemeldet.

Aufruf: /opt/NAME/bin/python app/ext_worker.py NAME
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import traceback

_REAL_STDOUT = sys.stdout
sys.stdout = sys.stderr  # print() der Bibliotheken nicht ins Protokoll


def _send(prefix: str, payload: dict | None = None) -> None:
    line = prefix if payload is None else f"{prefix} {json.dumps(payload)}"
    _REAL_STDOUT.write(line + "\n")
    _REAL_STDOUT.flush()


def _log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


# Engine-Klassen: __init__ lädt das Modell, synthesize(job) -> (samples, sr).
# Entfernt: NeuTTS, Chatterbox, VoxCPM2, OmniVoice.


class ZonosEngine:
    """ZONOS3-Mini über HTTP (Dienst "zonos", docker/zonos). Eigene Stimmen
    werden einmal hochgeladen und dann per ID verwendet."""

    SESSION = "k3113rkind-tts"

    def __init__(self) -> None:
        self.url = os.environ["ZONOS_URL"].rstrip("/")
        self.mode = os.environ.get("ZONOS_SPEAKER_MODE", "reference")
        self.seed = int(os.environ.get("ZONOS_SEED", "1234"))
        self._ids: dict[tuple, str] = {}
        # Warten, bis der Dienst läuft (erster Start lädt die Modelle)
        deadline = time.time() + 1800
        while True:
            try:
                self._req("GET", "/v2/capabilities", timeout=10)
                break
            except Exception as exc:
                if time.time() > deadline:
                    raise RuntimeError(f"ZONOS3-Dienst nicht erreichbar: {exc}")
                time.sleep(5)

    def _req(self, method: str, path: str, body: dict | None = None, timeout: float = 600):
        import urllib.request

        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.url + path, data=data, method=method, headers={
            "Content-Type": "application/json", "X-TTS-Session-ID": self.SESSION})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()

    def _speaker(self, ref_wav: str, fresh: bool = False) -> str:
        import base64

        key = (ref_wav, os.path.getmtime(ref_wav))
        if fresh or key not in self._ids:
            with open(ref_wav, "rb") as f:
                audio = base64.b64encode(f.read()).decode()
            res = json.loads(self._req("POST", "/v2/speakers", {
                "label": os.path.basename(ref_wav), "speaker_audio_base64": audio,
                "speaker_audio_name": os.path.basename(ref_wav)}))
            self._ids[key] = res["id"]
        return self._ids[key]

    def _generate(self, text: str, speaker_id: str, lang: str = "de") -> bytes:
        return self._req("POST", "/v2/generate", {
            "text": text, "language": "en_us" if lang == "en" else "de", "stream": False, "format": "wav",
            "seed": self.seed, "speaker_embedding_id": speaker_id, "speaker_mode": self.mode})

    def forget(self, job: dict) -> None:
        ref = job.get("ref_wav")
        for key in [k for k in self._ids if k[0] == ref]:
            self._ids.pop(key, None)

    def synthesize(self, job: dict):
        import io
        import urllib.error
        import wave

        import numpy as np

        if job.get("ref_wav"):
            sid = self._speaker(job["ref_wav"])
            try:
                raw = self._generate(job["text"], sid, job.get("lang", "de"))
            except urllib.error.HTTPError as exc:
                if exc.code not in (400, 404):
                    raise
                # Dienst neu gestartet -> Stimme ist dort vergessen
                raw = self._generate(job["text"], self._speaker(job["ref_wav"], fresh=True), job.get("lang", "de"))
        else:
            raw = self._generate(job["text"], job["speaker_id"], job.get("lang", "de"))
        with wave.open(io.BytesIO(raw)) as w:
            sr = w.getframerate()
            pcm = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
        return pcm.astype(np.float32) / 32767.0, sr


ENGINES: dict = {"zonos": ZonosEngine}


def main() -> None:
    import numpy as np

    name = sys.argv[1]
    t0 = time.perf_counter()
    try:
        engine = ENGINES[name]()
    except Exception as exc:
        traceback.print_exc()
        _send("@@FAILED", {"error": f"{type(exc).__name__}: {exc}"})
        sys.exit(1)
    _log(f"{name}: Modell geladen in {time.perf_counter() - t0:.0f} s")
    _send("@@READY")
    tmpdir = os.environ.get("EXT_TMP", "/dev/shm" if os.path.isdir("/dev/shm") else tempfile.gettempdir())
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        job = json.loads(line)
        if job.get("_forget"):  # Stimme vergessen, keine Antwort
            if hasattr(engine, "forget"):
                engine.forget(job)
            continue
        try:
            t1 = time.perf_counter()
            samples, sr = engine.synthesize(job)
            compute = time.perf_counter() - t1
            fd, path = tempfile.mkstemp(suffix=".npy", dir=tmpdir)
            os.close(fd)
            np.save(path, np.asarray(samples, dtype=np.float32).reshape(-1))
            _send("@@RESULT", {"id": job["id"], "ok": True, "npy": path, "sr": sr,
                               "compute": compute, "load": 0.0})
        except Exception as exc:
            traceback.print_exc()
            _send("@@RESULT", {"id": job.get("id"), "ok": False,
                               "error": f"{type(exc).__name__}: {exc}"})


if __name__ == "__main__":
    main()
