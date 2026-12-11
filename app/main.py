"""FastAPI-Anwendung: REST-API, Audio-Stream, WebSocket-Status, statische GUI."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import io
import json
import logging
import os
import threading
import time
import re
import shutil
import sys
import tempfile
import wave
from collections import deque
from pathlib import Path

from fastapi import (FastAPI, File, Form, HTTPException, Request, UploadFile, WebSocket,
                     WebSocketDisconnect)
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import pronounce
from . import tts as tts_module
from . import voices as voices_module
from .config import ConfigStore
from .player import PAUSE_BETWEEN_CHUNKS_S, Broadcaster, ChatSpeaker
from .stream import AudioStream
from .tts import TTS
from .twitch import TwitchChatClient
from .voices import (pool_voices, DEFAULT_VOICE, KOKORO_STOCK_REPO, VOICES, available_voices, clone_keys, CLONE_PREFIXES,
                     is_available, is_ext, is_pocket, is_qwen, needs_download, ref_dir, sync_clone_voices,
                     display_name, preview_text, speed_instruct, voice_catalog)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")


class _QuietPolling(logging.Filter):
    """Die Oberfläche fragt alle paar Sekunden /api/status ab – diese Zeilen
    verdecken im Terminal sonst alles Wichtige."""

    def filter(self, record: logging.LogRecord) -> bool:
        return "/api/status" not in record.getMessage()


logging.getLogger("uvicorn.access").addFilter(_QuietPolling())

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

# Oberfläche immer frisch prüfen lassen (mit ETag kostet das nur ein 304).
# Ohne diesen Header schätzt der Browser die Gültigkeit anhand des
# Dateialters – nach einem Update zeigte er so tagelang die alte Seite.
NO_CACHE = {"Cache-Control": "no-cache"}


class FreshStaticFiles(StaticFiles):
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers.update(NO_CACHE)
        return response

app = FastAPI(title="K3113rkind's Twitch TTS")

config = ConfigStore()
pronounce.CONFIG = config  # Aussprache-Liste
voices_module.COMMENTS = lambda: config.get("voice_comments")  # Kommentare hinter dem Namen
from . import ratings as ratings_mod  # noqa: E402

ratings = ratings_mod.Ratings(config.path.with_name("ratings.json"))


def _ratings_peer(path: str = "/api/remote/ratings"):
    """Gegenseite für den Abgleich der Bewertungen: die Freunde-Instanz."""
    prod, token = (config.get("prod_url") or "").rstrip("/"), config.get("share_token")
    return (prod + path, {"Authorization": f"Bearer {token}"}) if prod and token else None
tts = TTS()
for _engine, _count in (config.get("workers") or {}).items():
    if _engine in tts.POOL_ENGINES:
        tts.set_workers(_engine, _count, restart=False)
broadcaster = Broadcaster()
audio_stream = AudioStream(config)
speaker = ChatSpeaker(config, tts, broadcaster, audio_stream)

state: dict = {"twitch": None, "error": None, "loading": False}

# Serialisiert Start/Stopp/Kanalwechsel. Ohne Lock konnten zwei gleichzeitige
# Aufrufe (z. B. Desktop + iPhone, oder Doppelklick) beide die "läuft schon?"-
# Prüfung passieren, während die Stimme lädt. Dann entstanden zwei IRC-Clients;
# der erste wurde überschrieben, aber nie gestoppt und las den alten Kanal
# weiter – auch nach Stopp und Kanalwechsel.
control_lock = asyncio.Lock()


async def _ensure_loaded(voice: str) -> None:
    if state["loading"]:
        return
    state["loading"] = True
    state["error"] = None
    try:
        await asyncio.to_thread(tts.load, voice)
    except Exception as exc:
        state["error"] = str(exc)
        raise
    finally:
        state["loading"] = False


def _warm_list(voices: list[dict]) -> list[dict]:
    """Aktuell aufgewärmte Qwen-/Pocket-Stimmen (für die Anzeige oben)."""
    out = []
    for v in voices:
        if not (v.get("qwen") or v.get("pocket") or v.get("ext")):
            if tts.kokoro_loaded(v["key"]):  # Kokoro: Stimmpaket geladen = sofort bereit
                out.append({"key": v["key"], "label": v["label"], "warm": 1, "of": 1})
            continue
        st = tts.warm_state(v["key"])
        if st and st[0] > 0:
            out.append({"key": v["key"], "label": v["label"], "warm": st[0], "of": st[1]})
    return out


def _status() -> dict:
    twitch: TwitchChatClient | None = state["twitch"]
    voices = available_voices(config.get("voice_labels"), config.get("voice_visibility"))
    return {
        "running": twitch is not None,
        "connected": bool(twitch and twitch.connected),
        "channel": twitch.channel if twitch else None,
        "loading": state["loading"],
        "warming": tts.warming,
        "output_lang": tts_module.output_lang(),
        "warm_paused": getattr(tts, "warm_paused", False),
        "warm_bg": _warm_bg_lock.locked(),
        "warming_voice": (display_name(tts.warming_voice, config.get("voice_labels"))
                          if tts.warming and tts.warming_voice in VOICES else ""),
        "voice": config.get("voice"),
        "standard_voice": config.get("standard_voice") or "",
        "error": state["error"],
        "voices": voices,
        "warm": _warm_list(voices),
        "queue_size": speaker.queue_size,
        "test_active": speaker.test_active,
        "listeners": broadcaster.count,
        "stream_listeners": audio_stream.listener_count,
        "paused": audio_stream.paused,
        "last_perf": speaker.last_perf,
        "workers": tts.workers_state(),
    }


def _public_config() -> dict:
    """Konfiguration für die GUI – den Schlüssel der Produktiv-Instanz nie ausliefern."""
    data = config.as_dict()
    data["share_token_set"] = bool(data.pop("share_token", ""))
    data.pop("friend_voices", None)
    return data


@app.get("/api/config")
async def get_config():
    return _public_config()


@app.put("/api/config")
async def put_config(changes: dict):
    try:
        before = (config.get("warm_models"), config.get("standard_voice"), config.get("warm_all"))
        config.update(changes)
        after = (config.get("warm_models"), config.get("standard_voice"), config.get("warm_all"))
        if after[0] != before[0] or after[2] != before[2]:
            tts.set_keep_models(after[0], bool(after[2]))
        if after != before:
            tts.set_standard_voice(after[1])
        if after[2] and not before[2] and os.environ.get("QWEN_WARMUP", "1") != "0":
            asyncio.create_task(asyncio.to_thread(_warm_defaults, False))
        return _public_config()
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, f"Ungültiger Wert: {exc}")


@app.post("/api/unload")
async def unload_voice(body: dict):
    """Aufgewärmte Stimme entladen ({"voice": key}) oder alle außer der
    Standardstimme ({"all": true}). Das Modell geht mit, wenn in einem
    Prozess keine andere warme Stimme mehr darauf läuft."""
    std = config.get("standard_voice") or ""
    if body.get("all"):
        voices = available_voices(config.get("voice_labels"), config.get("voice_visibility"))
        keys = [w["key"] for w in _warm_list(voices) if w["key"] != std]
    else:
        voice = str(body.get("voice") or "")
        if voice not in VOICES:
            raise HTTPException(404, "Unbekannte Stimme.")
        if voice == std:
            raise HTTPException(400, "Die Standardstimme bleibt immer warm – erst eine andere festlegen.")
        keys = [voice]
    n = 0
    for key in keys:
        n += await asyncio.to_thread(tts.unload_voice, key)
    return {"ok": True, "voices": len(keys), "processes": n}


@app.post("/api/output_lang")
async def set_output_lang(body: dict):
    """Schalter DE/EN: Qwen und ZONOS3 sprechen deutsch oder englisch."""
    lang = "en" if str(body.get("lang", "")).lower().startswith("en") else "de"
    config.update({"output_lang": lang})
    tts_module.set_output_lang(lang)
    await broadcaster.send({"type": "status", **_status()})
    return {"ok": True, "lang": lang}


@app.post("/api/standard_voice")
async def apply_standard_voice(body: dict):
    """Standardstimme übernehmen und gleich aufwärmen (leer = keine)."""
    voice = str(body.get("voice") or "").strip()
    if voice and not is_available(voice):
        raise HTTPException(400, "Diese Stimme ist gerade nicht verfügbar.")
    if voice and not (is_qwen(voice) or is_pocket(voice)):
        raise HTTPException(400, "Als Standardstimme gehen Qwen- und Pocket-Stimmen (Kokoro ist ohnehin sofort bereit).")
    config.update({"standard_voice": voice})
    tts.set_standard_voice(voice)
    if not voice:
        return {"ok": True, "warming": False}

    gen = tts.warm_gen

    def warm() -> None:
        for _ in range(600):  # läuft gerade ein anderes Aufwärmen: danach
            if not tts.warming or tts.warm_gen != gen:
                break
            time.sleep(1)
        tts.warmup(voice, False, gen)
        if config.get("warm_all"):  # „Alle Modelle warm halten“: den Rest gleich mit
            _warm_defaults(False)

    asyncio.create_task(asyncio.to_thread(warm))
    note = "" if tts.keep_models > 1 else (
        "Hinweis: Bei „Modelle warm halten: 1“ verdrängt das Aufwärmen die aktive Stimme, "
        "wenn sie ein anderes Modell nutzt.")
    return {"ok": True, "warming": True, "note": note}


@app.get("/api/status")
async def get_status():
    return _status()


@app.post("/api/start")
async def start():
    async with control_lock:
        return await _start_locked()


async def _stop_client_locked() -> None:
    client: TwitchChatClient | None = state["twitch"]
    state["twitch"] = None
    if client is not None:
        await client.stop()
    await speaker.stop()


async def _start_locked():
    if state["twitch"] is not None:
        raise HTTPException(409, "Läuft bereits.")
    channel = config.get("channel")
    if not channel:
        raise HTTPException(400, "Bitte zuerst einen Twitch-Kanal eintragen.")

    voice = config.get("voice")
    if not is_available(voice):
        usable = available_voices()
        if not usable:
            raise HTTPException(
                400, "Keine Stimmen installiert – bitte install.sh erneut ausführen."
            )
        voice = usable[0]["key"]

    try:
        await _ensure_loaded(voice)
    except Exception as exc:
        raise HTTPException(500, f"Stimme konnte nicht geladen werden: {exc}")

    speaker.start()
    client = TwitchChatClient(channel, speaker.on_message)
    client.start()
    state["twitch"] = client
    log.info("Gestartet für Kanal #%s", channel)
    return _status()


@app.post("/api/stop")
async def stop():
    async with control_lock:
        if state["twitch"] is None:
            raise HTTPException(409, "Läuft nicht.")
        await _stop_client_locked()
        log.info("Gestoppt")
        return _status()


@app.post("/api/apply/channel")
async def apply_channel():
    """Kanal übernehmen: läuft gerade eine Verbindung, wird sie auf den in
    der Konfiguration hinterlegten Kanal umgehängt (stoppen + neu starten).
    Läuft keine, wird einfach gestartet – der Knopf tut also immer das,
    was der Nutzer erwartet."""
    async with control_lock:
        channel = config.get("channel")
        if not channel:
            raise HTTPException(400, "Bitte zuerst einen Twitch-Kanal eintragen.")

        client: TwitchChatClient | None = state["twitch"]
        if client is not None:
            if client.channel == channel.lstrip("#").lower():
                return _status()  # nichts zu tun
            old = client.channel
            await _stop_client_locked()
            log.info("Kanalwechsel: #%s -> #%s", old, channel)

        return await _start_locked()


@app.post("/api/apply/voice")
async def apply_voice():
    """Stimme sofort übernehmen: vorladen (damit die erste Nachricht nicht
    verzögert kommt) und die gerade laufende Ausgabe abbrechen."""
    voice = config.get("voice")
    if not is_available(voice):
        raise HTTPException(400, "Diese Stimme ist nicht installiert.")
    try:
        await _ensure_loaded(voice)
    except Exception as exc:
        raise HTTPException(500, f"Stimme konnte nicht geladen werden: {exc}")
    speaker.skip()
    # Gewählte Stimme gleich aufwärmen (Modell + Vorlage in allen Prozessen),
    # nicht erst bei den ersten Nachrichten (je ~10 s Wartezeit). Läuft gerade
    # ein anderes Aufwärmen oder „Stimme erstellen“, danach nachholen.
    if is_qwen(voice) or is_pocket(voice) or is_ext(voice):
        asyncio.create_task(_warm_selected(voice))
    return _status()


async def _warm_selected(voice: str, max_wait_s: float = 900, local: bool = True) -> None:
    """local: hier gewählt – entfällt, wenn inzwischen eine andere Stimme
    gewählt wurde. Sonst (Freunde-Instanz) immer nachholen. Entfällt auch,
    wenn zwischendurch „Aufwärmen abbrechen“ gedrückt wurde."""
    gen = tts.warm_gen
    waited = 0.0
    while tts.warming or clone_job.get("running"):
        if waited == 0:
            log.info("Gewählte Stimme %s: aufwärmen, sobald %s fertig ist", voice,
                     "das laufende Aufwärmen" if tts.warming else "„Stimme erstellen“")
        if waited >= max_wait_s or (local and config.get("voice") != voice) or tts.warm_gen != gen:
            return  # inzwischen andere Stimme gewählt oder zu lange belegt
        await asyncio.sleep(2)
        waited += 2
    if not local or config.get("voice") == voice:
        await asyncio.to_thread(tts.warmup, voice, False, gen)


@app.post("/api/warmup")
async def warmup_voice(body: dict):
    """Qwen-Stimme schon beim Auswählen im Dropdown vorladen (vor "Wechseln").
    Läuft der Chat mit einem anderen Qwen-Modell, wird nicht umgeladen – das
    würde die laufende Ausgabe ausbremsen."""
    voice = str(body.get("voice", ""))
    if not is_available(voice) or tts.warming:
        return {"ok": False}
    if is_pocket(voice):  # eigene Prozesse, stört eine laufende Qwen-Ausgabe kaum
        asyncio.create_task(asyncio.to_thread(tts.warmup, voice))
        return {"ok": True}
    if not is_qwen(voice):
        return {"ok": False}
    current = config.get("voice")
    # Mehrere Modelle warm: zusätzliches Laden verdrängt das laufende nicht
    if (tts.keep_models <= 1 and state["twitch"] is not None and is_available(current) and is_qwen(current)
            and VOICES[current].get("model") != VOICES[voice].get("model")):
        return {"ok": False, "reason": "chat"}
    asyncio.create_task(asyncio.to_thread(tts.warmup, voice))
    return {"ok": True}


@app.get("/api/last_audio.wav")
async def last_audio():
    """Zuletzt gesprochene Nachricht bzw. Hörprobe als WAV – genau so, wie sie
    in den Stream ging (Diagnose, z. B. hartes Satzende)."""
    import numpy as np

    if not speaker.last_audio:
        raise HTTPException(404, "Noch nichts gesprochen.")
    x = np.concatenate(speaker.last_audio)
    pcm = (np.clip(x, -1, 1) * 32767).astype("<i2").tobytes()
    buf = io.BytesIO()
    import wave

    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(int(speaker.last_audio_sr))
        w.writeframes(pcm)
    return Response(buf.getvalue(), media_type="audio/wav",
                    headers={"Content-Disposition": 'attachment; filename="letzte-ausgabe.wav"'})


def _preview(voice: str) -> str:
    """Testsatz in der Ausgabesprache (Englisch nur, wo die Engine es kann)."""
    from .voices import PREVIEW_TEXT

    if tts_module.output_lang() == "en" and (is_qwen(voice) or is_ext(voice)):
        return PREVIEW_TEXT["en"]
    return preview_text(voice)


@app.post("/api/preview")
async def preview(request: Request):
    """Hörprobe: fester Satz mit der eingestellten Stimme (oder {"voice": …}
    aus der Stimmenübersicht), ohne Twitch-Chat."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    asked = str((body or {}).get("voice") or "")
    if asked:
        sync_clone_voices()
        if asked not in VOICES:
            raise HTTPException(404, "Unbekannte Stimme.")
    voice = asked or config.get("voice")
    if voice not in VOICES:
        voice = DEFAULT_VOICE
    if asked:
        if not is_available(voice):
            raise HTTPException(400, "Diese Stimme ist gerade nicht verfügbar.")
        return await say({"text": _preview(voice), "voice": voice, "nocache": True})
    return await say({"text": _preview(voice), "nocache": True})


# ------------------------------------------------- Stimmenübersicht
@app.get("/api/voices/overview")
async def voices_overview(rater: str = ""):
    """Sichtbare Stimmen mit Kommentar und Sterne-Bewertung (Schnitt beider Instanzen)."""
    voices = await asyncio.to_thread(available_voices, config.get("voice_labels"),
                                     config.get("voice_visibility"))
    comments = config.get("voice_comments") or {}
    marked = set(config.get("warm_voices") or [])
    return {"voices": [
        {"key": v["key"], "name": v["name"], "comment": comments.get(v["key"], ""),
         "custom": v["custom"], "marked": v["key"] in marked, **ratings.summary(v["key"], rater)}
        for v in voices]}


@app.post("/api/voices/mark")
async def voices_mark(body: dict):
    """Stimme zum Aufwärmen markieren ({"voice": key, "on": bool})."""
    voice = str(body.get("voice") or "")
    if voice not in VOICES:
        raise HTTPException(404, "Unbekannte Stimme.")
    marked = set(config.get("warm_voices") or [])
    (marked.add if body.get("on") else marked.discard)(voice)
    config.update({"warm_voices": sorted(marked)})
    return {"ok": True, "count": len(marked)}


@app.post("/api/warm_cancel")
async def warm_cancel(body: dict | None = None):
    """Aufwärmen abbrechen. Normal: nichts Neues mehr aufwärmen (wartende
    Aufträge verfallen), laufende Sätze rechnen zu Ende. hard: Qwen-/Pocket-
    Rechenprozesse sofort beenden – für hängendes Aufwärmen."""
    hard = bool((body or {}).get("hard"))
    pools = await asyncio.to_thread(tts.cancel_warm, hard)
    if hard:
        log.warning("Aufwärmen hart abgebrochen (%d Prozessgruppen beendet)", pools)
        await broadcaster.send({"type": "status", **_status()})
    return {"ok": True, "hard": hard}


@app.post("/api/restart_app")
async def restart_app():
    """Letzter Ausweg: Dienst beenden – Docker startet den Container neu
    (restart: unless-stopped). Twitch verbindet sich danach wieder."""
    log.warning("Dienst-Neustart über die Oberfläche angefordert")
    asyncio.get_running_loop().call_later(0.5, os._exit, 3)
    return {"ok": True}


@app.post("/api/warm_apply")
async def warm_apply():
    """Häkchen „warm“ übernehmen: markierte aufwärmen, aufgewärmte ohne
    Häkchen entladen (Standardstimme und aktive Stimme bleiben)."""
    marked = set(_marked_voices())
    keep = marked | {config.get("standard_voice") or "", config.get("voice") or ""}
    voices = await asyncio.to_thread(available_voices, config.get("voice_labels"),
                                     config.get("voice_visibility"))
    drop = [w["key"] for w in _warm_list(voices) if w["key"] not in keep]
    for key in drop:
        await asyncio.to_thread(tts.unload_voice, key)
    if marked:
        asyncio.create_task(asyncio.to_thread(_warm_voices, sorted(marked)))
    return {"ok": True, "warm": len(marked), "unloaded": len(drop)}


@app.post("/api/warm_marked")
async def warm_marked():
    """Markierte Stimmen jetzt aufwärmen (im Hintergrund, nacheinander)."""
    keys = _marked_voices()
    if not keys:
        raise HTTPException(400, "Keine Stimme markiert – Häkchen „warm“ in der Liste setzen.")
    asyncio.create_task(asyncio.to_thread(_warm_voices, keys))
    return {"ok": True, "count": len(keys)}


@app.post("/api/voices/rate")
async def voices_rate(body: dict):
    voice, rater = str(body.get("voice") or ""), str(body.get("rater") or "")
    if voice not in VOICES:
        raise HTTPException(404, "Unbekannte Stimme.")
    try:
        ratings.rate(voice, rater, int(body.get("stars") or 0))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    asyncio.create_task(ratings_mod.push(ratings, _ratings_peer))
    return ratings.summary(voice, rater)


@app.post("/api/voices/comment")
async def voices_comment(body: dict):
    """Eigener Kommentar je Stimme (leer = entfernen), steht hinter dem Namen."""
    voice = str(body.get("voice") or "")
    if voice not in VOICES:
        raise HTTPException(404, "Unbekannte Stimme.")
    notes = dict(config.get("voice_comments") or {})
    text = str(body.get("comment") or "").strip()[:60]
    if text:
        notes[voice] = text
    else:
        notes.pop(voice, None)
    config.update({"voice_comments": notes})
    return {"ok": True, "comment": text}


@app.get("/api/share/warm")
async def share_warm(request: Request):
    """Welche freigegebenen Stimmen hier gerade aufgewärmt sind (für die
    grüne Markierung in der Freunde-Instanz)."""
    _check_share_token(request)
    shared = set(config.get("shared_published") or [])
    voices = await asyncio.to_thread(available_voices, config.get("voice_labels"), {k: True for k in shared})
    return {"warm": [{"key": w["key"], "warm": w["warm"], "of": w["of"]}
                     for w in _warm_list(voices) if w["key"] in shared]}


@app.post("/api/share/warmup")
async def share_warmup(request: Request, body: dict):
    """Freunde-Instanz hat eine freigegebene Stimme gewählt: hier aufwärmen
    (sofort oder nach dem laufenden Aufwärmen/„Stimme erstellen“)."""
    _check_share_token(request)
    voice = str(body.get("voice") or "")
    if voice not in (config.get("shared_published") or []) or not is_available(voice):
        raise HTTPException(403, "Diese Stimme ist nicht freigegeben.")
    if is_qwen(voice) or is_pocket(voice) or is_ext(voice):
        asyncio.create_task(_warm_selected(voice, local=False))
    return {"ok": True}


@app.get("/api/share/ratings")
async def share_ratings_get(request: Request):
    _check_share_token(request)
    return {"ratings": ratings.own}


@app.post("/api/share/ratings")
async def share_ratings_put(request: Request, body: dict):
    _check_share_token(request)
    ratings.set_peer(body.get("ratings"))
    return {"ok": True}


# ------------------------------------------------------- YouTube vorlesen
# Je Platz ein Video zur Zeit: herunterladen, Text besorgen und übersetzen
# (app/youtube_prep.py als eigener Prozess), vertonen und die deutsche Spur
# ins Video setzen. "Auswerfen" löscht alles. Zwei getrennte Plätze: einer für
# diese Instanz, einer für die Freunde-Instanz (über /api/share/youtube/*,
# höchstens 720p und 20 Minuten, wird nach 12 h automatisch gelöscht).
YT_DIR = Path(os.environ.get("CONFIG_PATH", "/config/config.json")).parent / "youtube"
FRIENDS_MAX_SECONDS = 20 * 60
FRIENDS_MAX_HEIGHT = 720
FRIENDS_KEEP_SECONDS = 12 * 3600
# Kokoro-Standardstimmen, die es auf der Freunde-Instanz selbst gibt
FRIENDS_LOCAL_VOICES = {"victoria", "martin", "heart", "michael"}


class YtSlot:
    def __init__(self, name: str, folder: Path, max_seconds: float | None = None,
                 max_height: int = 2160) -> None:
        self.name, self.dir = name, folder
        self.max_seconds, self.max_height = max_seconds, max_height
        self.job: dict = {"running": False, "log": deque(maxlen=12), "error": None,
                          "proc": None, "url": "", "task": None}

    def meta(self) -> dict | None:
        try:
            return json.loads((self.dir / "meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def final_path(self) -> Path | None:
        meta = self.meta()
        path = self.dir / (meta or {}).get("final", "video_de.mp4")
        return path if meta is not None and meta.get("final") and path.is_file() else None

    def wipe(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)

    async def kill(self) -> None:
        """Laufende Vorbereitung/Vertonung abbrechen (inkl. yt-dlp/ffmpeg)."""
        import signal

        task = self.job.get("task")
        if task is not None and not task.done():
            task.cancel()
        proc = self.job.get("proc")
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            await asyncio.sleep(0.3)

    def status(self) -> dict:
        job = self.job
        meta = None if job["running"] else self.meta()
        if meta is not None and not meta.get("final"):
            meta = None  # nur fertig vertonte Videos anbieten
        return {"running": job["running"], "log": list(job["log"]), "error": job["error"],
                "meta": meta, "url": job.get("url", "")}


YT_ADMIN = YtSlot("admin", YT_DIR)
YT_FRIENDS = YtSlot("freunde", YT_DIR.parent / "youtube-freunde",
                    max_seconds=FRIENDS_MAX_SECONDS, max_height=FRIENDS_MAX_HEIGHT)
yt_job = YT_ADMIN.job  # bisheriger Name


async def _run_yt(slot: YtSlot, url: str, original_level: float = 0.0, height: int = 720,
                  start: float | None = None, end: float | None = None,
                  voice: str | None = None, pool: list[str] | None = None) -> None:
    job = slot.job
    env = {**os.environ, "HF_HUB_OFFLINE": "0", "PYTHONUNBUFFERED": "1"}
    last = ""
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "app.youtube_prep", "--url", url, "--out", str(slot.dir),
            "--height", str(height),
            *(["--start", str(start)] if start is not None else []),
            *(["--end", str(end)] if end is not None else []),
            *(["--max-seconds", str(slot.max_seconds)] if slot.max_seconds else []),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, env=env,
            start_new_session=True,  # eigene Prozessgruppe: Auswerfen beendet auch yt-dlp/ffmpeg
        )
        job["proc"] = proc
        async for raw in proc.stdout:
            line = raw.decode(errors="replace").rstrip()
            if not line:
                continue
            log.info("YouTube (%s): %s", slot.name, line)
            if line.startswith("SCHRITT: "):
                job["log"].append(line[len("SCHRITT: "):])
            elif not line.startswith("ERGEBNIS "):
                last = line[-300:]
        code = await proc.wait()
        job["proc"] = None
        meta = slot.meta()
        if code != 0 or meta is None:
            job["error"] = last or f"Abbruch mit Code {code}"
            return
        await _yt_dub(slot, meta, original_level, voice, pool)
    except asyncio.CancelledError:
        job["error"] = None
    except Exception as exc:
        log.exception("YouTube (%s): Vertonen fehlgeschlagen", slot.name)
        job["error"] = str(exc)
    finally:
        job["running"] = False
        job["proc"] = None


def _yt_say(slot: YtSlot, msg: str) -> None:
    slot.job["log"].append(msg)
    log.info("YouTube (%s): %s", slot.name, msg)


async def _yt_dub(slot: YtSlot, meta: dict, original_level: float,
                  voice: str | None = None, pool: list[str] | None = None) -> None:
    """Alle Sätze vertonen (parallele Prozesse, hinter allen Chat-Nachrichten
    eingereiht), Tonspur bauen, ins Video setzen. voice/pool: fest vorgegeben
    (Freunde-Instanz), sonst aus den Einstellungen dieser Instanz."""
    from . import klang, youtube_dub
    from .qwen_pool import with_priority

    cfg = config.as_dict()
    if voice is None:
        voice = speaker._voice(cfg)
        pool = pool_voices(cfg) if cfg.get("voice_pool_youtube") else []
    # Beim Vertonen bestimmt das Video das Tempo, nicht der Regler: jeder Satz
    # wird in Normaltempo gerechnet und nur so weit beschleunigt, wie er in
    # seine Lücke passen muss (youtube_dub.build_track) – ein Bearbeitungs-
    # schritt statt zwei (Regler + Anpassung) und keine unnötig gedehnten Sätze.
    _speed, temperature, instruct = speaker._gen_params({**cfg, "speed": 1.0})
    speed = 1.0
    sentences = meta["sentences"]
    n = len(sentences)
    # Stimmen-Wechsel bei erkannten Sprecherwechseln (">>" in den Untertiteln)
    pool = list(pool or [])
    speakers = len({s.get("sp", 0) for s in sentences})
    if pool and speakers > 1:
        _yt_say(slot, f"{speakers} Sprecherwechsel-Abschnitte erkannt – wechsle zwischen {len(pool)} Stimmen")
    else:
        pool = []

    def voice_of(i: int) -> str:
        return pool[sentences[i].get("sp", 0) % len(pool)] if pool else voice
    _yt_say(slot, f"Vertone {n} Sätze mit {VOICES.get(voice, {}).get('label', voice)} …")
    base = time.monotonic() + 7200  # Chat und Testtexte gehen immer vor
    sem = asyncio.Semaphore(max(2, tts.workers_for(voice) * 2))
    serial = asyncio.Lock()
    audios: list = [None] * n
    done = 0

    async def one(i: int) -> None:
        nonlocal done
        v = voice_of(i)
        # Engines ohne eigene Rechenprozesse (Kokoro) laufen im Hauptprozess:
        # dort nacheinander statt gleichzeitig
        lock = serial if not tts.parallel(v) else contextlib.nullcontext()
        async with sem:
            async with lock:
                r = await asyncio.to_thread(with_priority, (base, i), tts.synthesize,
                                            sentences[i]["text"], v, speed, temperature, instruct)
        samples = r.samples
        if cfg.get("loudness_norm", True) or slot is YT_FRIENDS:
            samples = klang.normalize_loudness(samples, r.sample_rate)
        audios[i] = (samples, r.sample_rate)
        done += 1
        if done % max(1, n // 20) == 0 or done == n:
            slot.job["log"].append(f"Vertone … {done} von {n} Sätzen")

    t0 = time.monotonic()
    await asyncio.gather(*(one(i) for i in range(n)))
    _yt_say(slot, f"Vertont in {(time.monotonic() - t0) / 60:.1f} min – baue deutsche Tonspur …")
    track, stats = await asyncio.to_thread(youtube_dub.build_track, sentences, audios, meta.get("duration"))
    dub = slot.dir / "deutsch.wav"
    await asyncio.to_thread(youtube_dub.write_wav, dub, track)
    _yt_say(slot, "Setze Tonspur ins Video ein …")
    final = slot.dir / "video_de.mp4"
    await asyncio.to_thread(youtube_dub.mux, slot.dir / meta.get("video", "video.mp4"), dub, final, original_level)
    dub.unlink(missing_ok=True)
    (slot.dir / meta.get("video", "video.mp4")).unlink(missing_ok=True)  # Platz sparen: Original steckt als 2. Spur drin
    meta.update(final="video_de.mp4", voice=voice, sped_up=stats["sped_up"],
                max_delay=round(stats["max_delay"], 1), original_level=original_level,
                finished=time.time())
    (slot.dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    _yt_say(slot, f"Fertig: {n} Sätze, {stats['sped_up']} beschleunigt, "
                  f"höchstens {stats['max_delay']:.1f} s Versatz")


def _yt_time(value) -> float | None:
    """'1:23', '01:02:03', '83' oder '83.5' -> Sekunden; leer -> None."""
    text = str(value or "").strip().replace(",", ".")
    if not text:
        return None
    try:
        parts = [float(p) for p in text.split(":")]
    except ValueError:
        raise HTTPException(400, f"Zeit „{text}“ nicht lesbar – bitte z. B. 1:30 oder 1:02:30.")
    if len(parts) > 3 or any(p < 0 for p in parts):
        raise HTTPException(400, f"Zeit „{text}“ nicht lesbar – bitte z. B. 1:30 oder 1:02:30.")
    sec = 0.0
    for p in parts:
        sec = sec * 60 + p
    return sec


def _yt_wipe() -> None:
    YT_ADMIN.wipe()


def _slot(name: str | None) -> YtSlot:
    return YT_FRIENDS if (name or "") == "freunde" else YT_ADMIN


async def _yt_start(slot: YtSlot, body: dict, voice: str | None = None,
                    pool: list[str] | None = None) -> dict:
    url = str(body.get("url", "")).strip()
    if not url:
        raise HTTPException(400, "Bitte einen YouTube-Link eingeben.")
    if slot.job["running"]:
        raise HTTPException(409, "Es wird gerade schon ein Video vorbereitet.")
    # erst alle Eingaben prüfen, dann erst Altes löschen und starten
    try:
        level = max(0.0, min(0.5, float(body.get("original_level", 0) or 0)))
    except (TypeError, ValueError):
        level = 0.0
    try:
        height = int(body.get("height", 720) or 720)
    except (TypeError, ValueError):
        height = 720
    height = height if height in (360, 480, 720, 1080, 1440, 2160) else 720
    height = min(height, slot.max_height)
    start, end = _yt_time(body.get("start")), _yt_time(body.get("end"))
    if start is not None and end is not None and end <= start:
        raise HTTPException(400, "Die Endzeit muss nach der Startzeit liegen.")
    if slot.max_seconds and start is not None and end is not None and end - start > slot.max_seconds:
        raise HTTPException(400, f"Höchstens {slot.max_seconds // 60:.0f} Minuten pro Video bzw. Ausschnitt.")
    if slot is YT_ADMIN:
        await speaker.cancel_test()
    slot.wipe()  # je Platz immer nur ein Video auf dem Server
    slot.dir.mkdir(parents=True, exist_ok=True)
    slot.job.update(running=True, error=None, url=url)
    slot.job["log"].clear()
    slot.job["task"] = asyncio.create_task(_run_yt(slot, url, level, height, start, end, voice, pool))
    return {"ok": True}


async def _yt_eject(slot: YtSlot) -> dict:
    await slot.kill()
    if slot is YT_ADMIN:
        await speaker.cancel_test()
    slot.wipe()
    slot.job.update(error=None, url="")
    slot.job["log"].clear()
    return {"ok": True}


def _yt_file(slot: YtSlot, download: bool):
    path = slot.final_path()
    if path is None:
        raise HTTPException(404, "Kein fertiges Video vorhanden.")
    if not download:
        # FileResponse beherrscht Range-Anfragen -> Spulen im Browser
        return FileResponse(path, media_type="video/mp4")
    title = re.sub(r"[^\w\-. ]+", "", slot.meta().get("title") or "video").strip()[:80] or "video"
    return FileResponse(path, media_type="video/mp4", filename=f"{title} (Deutsch KI).mp4")


@app.post("/api/youtube/prepare")
async def youtube_prepare(body: dict):
    return await _yt_start(YT_ADMIN, body)


# slot=freunde: Video der Freunde-Instanz ansehen/exportieren/löschen
@app.get("/api/youtube/job")
async def youtube_job(slot: str = ""):
    s = _slot(slot)
    out = s.status()
    if s is YT_FRIENDS and out["meta"] and out["meta"].get("finished"):
        out["expires_in"] = max(0, int(out["meta"]["finished"] + FRIENDS_KEEP_SECONDS - time.time()))
    return out


@app.get("/api/youtube/video")
async def youtube_video(slot: str = ""):
    return _yt_file(_slot(slot), download=False)


@app.get("/api/youtube/export")
async def youtube_export(slot: str = ""):
    """Fertiges Video mit deutscher Tonspur herunterladen."""
    return _yt_file(_slot(slot), download=True)


@app.post("/api/youtube/eject")
async def youtube_eject(slot: str = ""):
    """Video samt Übersetzung verwerfen und vom Server löschen."""
    return await _yt_eject(_slot(slot))


# ------------------------------------- YouTube für die Freunde-Instanz
def _friends_voice(key: str) -> str:
    sync_clone_voices()
    key = str(key or "")
    ok = key in FRIENDS_LOCAL_VOICES or key in (config.get("shared_published") or [])
    if not ok or key not in VOICES or not is_available(key):
        raise HTTPException(403, "Diese Stimme ist für YouTube nicht freigegeben.")
    return key


@app.post("/api/share/youtube/prepare")
async def share_youtube_prepare(request: Request, body: dict):
    _check_share_token(request)
    voice = _friends_voice(body.get("voice"))
    pool = []
    for k in (body.get("pool") or [])[:12]:
        try:
            pool.append(_friends_voice(k))
        except HTTPException:
            pass
    return await _yt_start(YT_FRIENDS, body, voice, pool)


@app.get("/api/share/youtube/job")
async def share_youtube_job(request: Request):
    _check_share_token(request)
    out = YT_FRIENDS.status()
    if out["meta"]:  # nur was die Anzeige braucht
        m = out["meta"]
        out["meta"] = {k: m.get(k) for k in ("id", "title", "channel", "duration", "language",
                                              "source", "sped_up", "max_delay", "finished")}
        out["meta"]["sentences"] = len(m.get("sentences") or [])
    return out


@app.get("/api/share/youtube/video")
async def share_youtube_video(request: Request):
    _check_share_token(request)
    return _yt_file(YT_FRIENDS, download=False)


@app.post("/api/share/youtube/eject")
async def share_youtube_eject(request: Request):
    _check_share_token(request)
    return await _yt_eject(YT_FRIENDS)


async def _friends_cleanup_loop() -> None:
    """Videos der Freunde-Instanz nach 12 h löschen."""
    while True:
        await asyncio.sleep(600)
        try:
            meta = YT_FRIENDS.meta()
            if (not YT_FRIENDS.job["running"] and meta and meta.get("finished")
                    and time.time() - meta["finished"] > FRIENDS_KEEP_SECONDS):
                YT_FRIENDS.wipe()
                YT_FRIENDS.job["log"].clear()
                YT_FRIENDS.job["url"] = ""
                log.info("YouTube (freunde): Video nach 12 h gelöscht")
        except Exception as exc:
            log.warning("YouTube (freunde): Aufräumen fehlgeschlagen: %s", exc)


@app.post("/api/emergency_stop")
async def emergency_stop():
    """Not-Aus: alles Laufende sofort abbrechen – YouTube-Vorbereitung bzw.
    -Vertonung (beide Plätze), Testtexte, wartende Chat-Nachrichten, laufende
    Ansage – und die Rechenprozesse frisch starten. Der Twitch-Chat bleibt
    verbunden; neue Nachrichten werden danach normal vorgelesen."""
    for slot in (YT_ADMIN, YT_FRIENDS):
        was_running = slot.job.get("running")
        await slot.kill()
        if was_running:
            slot.wipe()  # halbfertiges Video verwerfen
        slot.job.update(running=False, error=None, proc=None)
        slot.job["log"].clear()
    await speaker.emergency_clear()
    pools = await asyncio.to_thread(tts.kill_pools)

    async def rewarm() -> None:  # Standardstimme gleich wieder bereithalten
        await asyncio.sleep(3)
        await asyncio.to_thread(_warm_defaults, False)
    if config.get("standard_voice") and os.environ.get("QWEN_WARMUP", "1") != "0":
        asyncio.create_task(rewarm())
    audio_stream.paused = False
    await broadcaster.send({"type": "paused", "paused": False})
    log.warning("Not-Aus ausgelöst (%d Prozessgruppen beendet)", pools)
    return {"ok": True}


@app.post("/api/youtube/say")
async def youtube_say(body: dict):
    text = str(body.get("text", "")).strip()
    if not text:
        return {"ok": False}
    if state["twitch"] is not None:
        raise HTTPException(409, "YouTube vorlesen ist gesperrt, solange der Chat vorgelesen wird.")
    if not is_available(config.get("voice")):
        raise HTTPException(400, "Die eingestellte Stimme ist nicht verfügbar.")
    await speaker.say_youtube(text)
    return {"ok": True}


@app.post("/api/youtube/prefetch")
async def youtube_prefetch(body: dict):
    texts = [str(t).strip() for t in (body.get("texts") or []) if str(t).strip()][:8]
    if state["twitch"] is not None or not texts:
        return {"started": 0}
    return {"started": speaker.prefetch_texts(texts)}


@app.post("/api/youtube/clear")
async def youtube_clear():
    """Gespult/gestoppt: wartende und laufende Sätze verwerfen."""
    await speaker.cancel_test()
    return {"ok": True}


@app.post("/api/say")
async def say(body: dict):
    """Testtext vorlesen, ohne dass ein Twitch-Chat laufen muss. Nutzt die
    gerade eingestellte Stimme und Geschwindigkeit."""
    text = str(body.get("text", "")).strip()
    if not text:
        raise HTTPException(400, "Bitte einen Text eingeben.")
    if state["twitch"] is not None:
        raise HTTPException(409, "Testtext ist gesperrt, solange der Chat vorgelesen wird.")

    # "voice" im Auftrag: Hörprobe einer anderen Stimme aus der Stimmenübersicht
    voice = str(body.get("voice") or "") or config.get("voice")
    if not is_available(voice):
        usable = available_voices()
        if not usable:
            raise HTTPException(400, "Keine Stimmen installiert – bitte install.sh erneut ausführen.")
        voice = usable[0]["key"]
    try:
        await _ensure_loaded(voice)
    except Exception as exc:
        raise HTTPException(500, f"Stimme konnte nicht geladen werden: {exc}")

    # "direct"/0 = sofort, 1–6 = so viele Abschnitte vorab, "all"/-1 = komplett
    raw_pb = body.get("prebuffer")
    if raw_pb in (None, ""):
        prebuffer = None
    elif str(raw_pb).lower() in ("all", "kplt", "-1"):
        prebuffer = -1
    elif str(raw_pb).lower() == "direct":
        prebuffer = 0
    else:
        try:
            prebuffer = max(0, min(6, int(raw_pb)))
        except (TypeError, ValueError):
            raise HTTPException(400, "Ungültiger Wert für den Vorlauf.")
    await speaker.say_text(text, prebuffer, voice if body.get("voice") else None,
                           nocache=bool(body.get("nocache")))
    return {"ok": True, "queue_size": speaker.queue_size}


@app.post("/api/say/cancel")
async def say_cancel():
    """Testtexte abbrechen (laufenden und wartende); Twitch bleibt unberührt."""
    await speaker.cancel_test()
    return {"ok": True}


@app.on_event("startup")
async def warmup_on_start():
    """Gewählte Qwen-Stimme gleich nach dem Start laden und auf der GPU
    aufwärmen (QWEN_WARMUP=0 schaltet das ab)."""
    # Jeder Abschnitt wartet in einem eigenen Thread auf einen freien
    # Rechenprozess. Der Standard-Threadpool (32) war bei langen Texten voll –
    # andere Aufrufe (Stimmenliste, Laden) standen dann dahinter an.
    from concurrent.futures import ThreadPoolExecutor

    asyncio.get_running_loop().set_default_executor(
        ThreadPoolExecutor(max_workers=int(os.environ.get("APP_THREADS", "128") or 128)))
    asyncio.create_task(_friends_cleanup_loop())
    asyncio.create_task(ratings_mod.sync_loop(ratings, _ratings_peer))
    tts.set_keep_models(config.get("warm_models") or 2, bool(config.get("warm_all")))
    tts_module.set_output_lang(config.get("output_lang") or "de")
    if os.environ.get("QWEN_WARMUP", "1") == "0":
        return
    asyncio.create_task(asyncio.to_thread(_warm_defaults, True))


def _marked_voices() -> list[str]:
    """In der Stimmenliste zum Aufwärmen markierte Stimmen, die es gibt."""
    return [k for k in config.get("warm_voices") or [] if k in VOICES and is_available(k)]


WARM_PAUSE_IDLE_S = float(os.environ.get("WARM_PAUSE_IDLE_S", "4") or 4)


def _wait_chat_pause() -> None:
    """Vorlesen hat Vorrang: vor jeder Stimme warten, bis der Chat (bzw.
    Testtext) eine Pause von WARM_PAUSE_IDLE_S Sekunden macht."""
    if speaker.idle_for() >= WARM_PAUSE_IDLE_S:
        return
    tts.warm_paused = True
    try:
        while speaker.idle_for() < WARM_PAUSE_IDLE_S and not tts.warm_cancel.is_set():
            time.sleep(0.5)
    finally:
        tts.warm_paused = False


_warm_bg_lock = threading.Lock()


def _warm_voices(keys: list[str]) -> None:
    """Nacheinander aufwärmen; Kokoro lädt nur sein Stimmpaket (klein).
    Pausiert, solange vorgelesen wird. Mehrere Anstöße (Neustart, Übernehmen,
    Standardstimme) laufen nacheinander statt gleichzeitig – sonst rechnen
    alle Prozesse gleichzeitig Aufwärm-Sätze und der Chat wird langsam."""
    with _warm_bg_lock:
        tts.warm_cancel.clear()
        _warm_voices_locked(keys)


def _warm_voices_locked(keys: list[str]) -> None:
    for n, key in enumerate(keys):
        if tts.warm_cancel.is_set():
            log.info("Aufwärmen abgebrochen – %d Stimme(n) übersprungen", len(keys) - n)
            break
        _wait_chat_pause()
        try:
            if is_qwen(key) or is_pocket(key) or is_ext(key):
                tts.warmup(key, background=True)
            else:
                tts.load(key)
        except Exception as exc:
            log.info("Aufwärmen von %s nicht möglich: %s", key, exc)


def _warm_defaults(with_current: bool) -> None:
    """Zuerst die Standardstimme (bleibt im Hintergrund warm), dann die
    markierten Stimmen, nach dem Start zuletzt die zuletzt gewählte – damit
    sie bei nur einem warmen Modell die aktive ist."""
    std = config.get("standard_voice") or ""
    tts.set_standard_voice(std)
    current = config.get("voice")
    order = []
    if std and is_available(std) and (tts.keep_models > 1 or not with_current or std == current):
        order.append(std)
    if config.get("warm_all"):  # markierte Stimmen nach dem Neustart mit aufwärmen
        order += [k for k in _marked_voices() if k not in (std, current)]
    if with_current and current and current not in order:
        order.append(current)
    _warm_voices(order)



# ------------------------------------------------- eigene Stimme erzeugen
CLONE_NAME = re.compile(r"^[a-z0-9_-]{1,40}$")
UPLOAD_TYPES = {".wav", ".mp3", ".m4a", ".ogg", ".flac", ".mp4", ".webm", ".mkv"}
clone_job: dict = {"running": False, "name": None, "log": deque(maxlen=40),
                   "result": None, "error": None}


async def _run_clone(source: str, name: str, seconds: float, root: str, direct: bool = False,
                     start: float | None = None, end: float | None = None, singing: bool = False) -> None:
    """Pipeline als eigener Prozess (app/voice_clone.py); Ausgabe -> Job-Log.
    root: temporärer Ordner (Upload + Arbeitsdateien), wird danach gelöscht."""
    work = str(Path(root) / "arbeit")
    # Threads begrenzen: ohne Vorgabe nimmt torch/onnx alle Kerne, die es
    # sieht – im LXC oft mehr als der CT hat. Mit Rechenprozessen und ZONOS3
    # nebenher drehten die Threads dann fast nur noch im Leerlauf (2400 % CPU,
    # 23 % Systemzeit, Trennung von 60 s Audio > 12 min).
    try:
        cores = len(os.sched_getaffinity(0))
    except Exception:
        cores = os.cpu_count() or 4
    threads = str(int(os.environ.get("CLONE_THREADS", "0") or 0) or max(2, cores // 2))
    env = {**os.environ, "HF_HUB_OFFLINE": "0", "TORCH_HOME": "/hf/torch",
           "PYTHONUNBUFFERED": "1", "OMP_NUM_THREADS": threads, "MKL_NUM_THREADS": threads,
           "OPENBLAS_NUM_THREADS": threads, "CLONE_THREADS": threads}
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "app.voice_clone", "--quelle", source, "--name", name,
            "--sekunden", str(seconds), "--arbeit", work, *(["--direkt"] if direct else []),
            *(["--gesang"] if singing and not direct else []),
            *(["--start", str(start)] if start is not None else []),
            *(["--ende", str(end)] if end is not None else []),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, env=env,
        )
        async for raw in proc.stdout:
            line = raw.decode(errors="replace").rstrip()
            if not line:
                continue
            log.info("Klonen: %s", line)
            if line.startswith("ERGEBNIS "):
                clone_job["result"] = json.loads(line[len("ERGEBNIS "):])
            elif line.startswith("SCHRITT: "):
                clone_job["log"].append(line[len("SCHRITT: "):])
            else:
                clone_job["last_line"] = line[-300:]
        code = await proc.wait()
        if code != 0 or not clone_job["result"]:
            clone_job["error"] = clone_job.get("last_line") or f"Abbruch mit Code {code}"
        elif (clone_job["result"] or {}).get("mode") == "saetze":
            # Satzliste: die Stimme entsteht erst mit „Vorlage bauen“
            clone_job["log"].append("Fertig – unten Sätze anhören, anhaken und „Vorlage bauen“.")
        else:
            clone_job["log"].append("Fertig – die Stimme steht jetzt im Dropdown.")
            sync_clone_voices()
            await broadcaster.send({"type": "voices_changed"})
            lang = (clone_job["result"] or {}).get("language", "de")
            if lang != "de":
                # Fremdsprachige Vorlage: gleich deutsche Vorlagen dazu erzeugen
                if state["twitch"] is not None:
                    clone_job["log"].append(
                        f"Vorlage ist nicht deutsch ({lang}) – „Deutsche Vorlagen erzeugen“ "
                        "geht, sobald der Chat gestoppt ist.")
                else:
                    await _clone_germanize(name)
    except Exception as exc:
        clone_job["error"] = str(exc)
    finally:
        clone_job["running"] = False
        shutil.rmtree(root, ignore_errors=True)


GERMANIZE_COUNT = 6         # so viele Varianten zur Auswahl
# Je Variante eine andere Temperatur (gleicher Text): niedrig = glatt und
# sicher, hoch = mehr Textur (Rauheit, Hauchen), aber mehr Ausreißer
VARIANT_TEMPS = [0.6, 0.8, 1.0, 1.2, 1.4, 1.6]
GERMANIZE_SENTENCES = 3     # Sätze je Vorlage (~10–15 s)


def _germanize_texts(count: int, lang: str = "de") -> list[str]:
    """Abwechslungsreiche Sätze (Fragen, Ausrufe, Zahlen, Umlaute) zu
    Vorlagen von ~10–15 s bündeln, jedes Mal etwas anders gemischt."""
    import random

    from .training_texts import TRAINING_TEXTS, TRAINING_TEXTS_EN

    pool = [t for t in (TRAINING_TEXTS_EN if lang == "en" else TRAINING_TEXTS) if 25 <= len(t) <= 110]
    random.shuffle(pool)
    out = []
    for k in range(count):
        part = pool[k * GERMANIZE_SENTENCES:(k + 1) * GERMANIZE_SENTENCES]
        if len(part) < GERMANIZE_SENTENCES:
            break
        out.append(" ".join(part))
    return out


LANG_WORD = {"de": ("deutsche", "DE"), "en": ("englische", "EN")}


async def _clone_germanize(name: str, lang: str = "de", model: str | None = None) -> int:
    """Zweistufig eindeutschen: Mit der (z. B. englischen) Vorlage deutsche
    Sätze sprechen lassen und als weitere Ausschnitte speichern. Der beste
    davon wird – per Ohr ausgewählt – zur neuen, deutschen Vorlage: gleiche
    Stimme, aber deutsche Sprechweise, die sich nicht weiter vererbt."""
    import soundfile as sf

    from . import klang
    from .qwen_pool import with_priority

    sync_clone_voices()
    if model in ("0.6b", "1.7b"):  # ausdrücklich gewählt
        voice = f"klon-{model}-{name}"
        if not is_available(voice):
            raise RuntimeError(f"Qwen {model.upper()} ist für diese Stimme nicht verfügbar.")
    else:
        voice = f"klon-1.7b-{name}"
        if not is_available(voice):
            voice = f"klon-0.6b-{name}"
    if not is_available(voice):
        raise RuntimeError("Für diese Stimme gibt es keine Qwen-Variante.")
    size = "1.7b" if voice.startswith("klon-1.7b-") else "0.6b"
    folder = _cand_dir(name)
    folder.mkdir(parents=True, exist_ok=True)
    # Text der gebauten Vorlage, wenn sie schon in der Zielsprache ist – so
    # lassen sich Varianten direkt mit der Vorlage vergleichen; sonst Übungstext
    text, from_tpl = "", False
    try:
        meta = _sent_meta(name)
    except HTTPException:
        meta = None
    if meta and meta.get("language", "de") == lang:
        src = _sent_dir(name) / "gebaut.txt"
        if not src.is_file():
            src = ref_dir() / f"{name}.txt"
        text = src.read_text(encoding="utf-8").strip() if src.is_file() else ""
        from_tpl = bool(text)
    if not text:
        text = _germanize_texts(1, lang)[0]
    temps = VARIANT_TEMPS[:GERMANIZE_COUNT]
    texts = [text] * len(temps)  # gleicher Text: Unterschiede kommen nur von der Temperatur
    first = max([int(p.stem) for p in folder.glob("*.wav") if p.stem.isdigit()] or [0]) + 1
    word, tag = LANG_WORD[lang]
    clone_job["log"].append(f"Erzeuge {len(texts)} {word} Varianten mit {VOICES[voice]['label']} "
                            f"(Temperatur {temps[0]:g}–{temps[-1]:g}, ".replace(".", ",")
                            + ("Text der Vorlage)" if from_tpl else "Übungstext – Vorlage ist in anderer Sprache)")
                            + " – danach die beste übernehmen …")
    base = time.monotonic() + 3600  # Chat/Testtexte gehen vor
    done = 0

    async def one(k: int, text: str) -> None:
        nonlocal done
        r = await asyncio.to_thread(with_priority, (base, k), tts_module.with_lang, lang,
                                    tts.synthesize, text, voice, 1.0, temps[k], None,
                                    cache=False)
        samples = klang.normalize_loudness(r.samples, r.sample_rate)
        idx = first + k
        sf.write(folder / f".{idx}.wav.tmp", samples, r.sample_rate, subtype="PCM_16", format="WAV")
        (folder / f"{idx}.txt").write_text(text + "\n", encoding="utf-8")
        (folder / f"{idx}.{lang}").write_text(f"{temps[k]:g} {size}\n", encoding="utf-8")  # Temperatur Modell
        os.replace(folder / f".{idx}.wav.tmp", folder / f"{idx}.wav")
        done += 1
        clone_job["log"].append(f"{word.capitalize()} Variante {done} von {len(texts)} fertig")

    await asyncio.gather(*(one(k, t) for k, t in enumerate(texts)))
    clone_job["log"].append(f"Fertig – unter ④ die {word}n Varianten ({tag}) anhören und "
                            "die beste mit „Übernehmen“ zur Vorlage machen.")
    return len(texts)


@app.post("/api/clone/candidates/{name}/englisch")
async def clone_englishize(name: str, model: str | None = None):
    """Englische Vorlagen erzeugen – gezielt englisch sprechend (z. B. eine
    deutsche Stimme mit deutschem Akzent auf Englisch)."""
    return await clone_germanize(name, "en", model)


@app.post("/api/clone/candidates/{name}/deutsch")
async def clone_germanize(name: str, lang: str = "de", model: str | None = None):
    """Deutsche Vorlagen für eine eigene Stimme erzeugen (nur bei gestopptem
    Chat – rechnet mit Qwen 1.7B und würde die Ausgabe sonst ausbremsen)."""
    name = name.strip().lower()
    if not CLONE_NAME.match(name) or not (ref_dir() / f"{name}.wav").exists():
        raise HTTPException(404, "Diese eigene Stimme gibt es nicht.")
    if clone_job["running"]:
        raise HTTPException(409, f"Es wird gerade „{clone_job['name']}“ bearbeitet.")
    if state["twitch"] is not None:
        raise HTTPException(409, "Bitte erst den Chat stoppen – das Erzeugen rechnet mit Qwen 1.7B.")

    async def run() -> None:
        try:
            await _clone_germanize(name, lang, model)
        except Exception as exc:
            log.exception("Vorlagen (%s) für %s fehlgeschlagen", lang, name)
            clone_job["error"] = str(exc)
        finally:
            clone_job["running"] = False
            if paused_warm:  # unterbrochenes Aufwärmen der gewählten Stimme nachholen
                asyncio.create_task(_warm_selected(config.get("voice")))

    clone_job.update(running=True, name=name, error=None, last_line=None)
    clone_job["log"].clear()
    # Laufendes Aufwärmen stoppen: es konkurriert um dieselben Rechenprozesse,
    # und 0.6B-Aufwärmen + 1.7B-Varianten luden die Modelle ständig gegenseitig um
    paused_warm = bool(tts.warming or _warm_bg_lock.locked())
    if paused_warm:
        tts.warm_cancel.set()
        clone_job["log"].append("Aufwärmen pausiert – wird nach den Varianten nachgeholt")
    asyncio.create_task(run())
    return _clone_status()


@app.post("/api/clone")
async def clone_start(
    name: str = Form(...),
    seconds: float = Form(20),
    url: str = Form(""),
    overwrite: bool = Form(False),
    direct: bool = Form(False),
    singing: bool = Form(False),
    start: str = Form(""),
    end: str = Form(""),
    file: UploadFile | None = File(None),
):
    """Neue eigene Stimme aus Video-Link (YouTube/Twitch) oder Audiodatei."""
    name = name.strip().lower()
    if not CLONE_NAME.match(name):
        raise HTTPException(400, "Name bitte nur aus a–z, 0–9, - und _ (max. 40 Zeichen).")
    if clone_job["running"]:
        raise HTTPException(409, f"Es wird gerade schon „{clone_job['name']}“ erstellt.")
    if (ref_dir() / f"{name}.wav").exists() and not overwrite:
        raise HTTPException(409, "EXISTS")
    url = url.strip()
    has_file = file is not None and file.filename
    if bool(url) == bool(has_file):
        raise HTTPException(400, "Bitte entweder einen Video-Link oder eine Datei angeben.")
    if url and not re.match(r"^https?://", url):
        raise HTTPException(400, "Der Link muss mit http:// oder https:// beginnen.")
    seconds = min(max(float(seconds), 5.0), 30.0)
    t_start, t_end = _yt_time(start), _yt_time(end)  # leer = ganzes Video
    if t_start is not None and t_start <= 0:
        t_start = None
    if t_start is not None and t_end is not None and t_end <= t_start:
        raise HTTPException(400, "Die Endzeit muss nach der Startzeit liegen.")

    work = tempfile.mkdtemp(prefix="klon-")
    source = url
    if has_file:
        suffix = Path(file.filename).suffix.lower()
        if suffix not in UPLOAD_TYPES:
            raise HTTPException(400, "Bitte eine Audio- oder Videodatei (.wav, .mp3, …) hochladen.")
        source = str(Path(work) / f"upload{suffix}")
        with open(source, "wb") as fh:
            shutil.copyfileobj(file.file, fh)

    clone_job.update(running=True, name=name, result=None, error=None, last_line=None)
    clone_job["log"].clear()
    clone_job["log"].append("Gestartet …")
    asyncio.create_task(_run_clone(source, name, seconds, work, direct and bool(has_file), t_start, t_end,
                                   singing))
    return _clone_status()


def _clone_status() -> dict:
    return {k: (list(v) if isinstance(v, deque) else v)
            for k, v in clone_job.items() if k != "last_line"}


@app.get("/api/clone")
async def clone_status():
    return _clone_status()


@app.put("/api/clone/text")
async def clone_text(body: dict):
    """Abschrift einer eigenen Stimme korrigieren (muss wortgenau stimmen)."""
    name = str(body.get("name", "")).strip().lower()
    text = str(body.get("text", "")).strip()
    if not CLONE_NAME.match(name) or not (ref_dir() / f"{name}.wav").exists():
        raise HTTPException(404, "Diese eigene Stimme gibt es nicht.")
    if not text:
        raise HTTPException(400, "Der Text darf nicht leer sein.")
    (ref_dir() / f"{name}.txt").write_text(text + "\n", encoding="utf-8")
    # Korrektur auch beim gewählten Ausschnitt merken (falls später neu gewählt)
    chosen = _cand_dir(name) / "gewaehlt"
    if chosen.exists():
        idx = chosen.read_text().strip() or "1"
        if (_cand_dir(name) / f"{idx}.txt").exists():
            (_cand_dir(name) / f"{idx}.txt").write_text(text + "\n", encoding="utf-8")
    if clone_job.get("result") and clone_job["result"].get("name") == name:
        clone_job["result"]["text"] = text
    return {"ok": True}


def _sent_dir(name: str) -> Path:
    return ref_dir() / ".saetze" / name


def _sent_meta(name: str) -> dict:
    name = name.strip().lower()
    if not CLONE_NAME.match(name):
        raise HTTPException(400, "Ungültiger Name.")
    f = _sent_dir(name) / "saetze.json"
    if not f.is_file():
        raise HTTPException(404, "Keine Satzliste für diese Stimme.")
    return json.loads(f.read_text(encoding="utf-8"))


@app.get("/api/clone/sentences/{name}")
async def clone_sentences(name: str):
    """Satzliste einer Stimme (aus „Stimme erstellen“) – ohne Fingerabdrücke."""
    try:
        meta = _sent_meta(name)
    except HTTPException:
        return {"name": name, "items": []}
    items = [{k: v for k, v in it.items() if k != "emb"} | {"similar_ok": bool(it.get("emb"))}
             for it in meta["items"]]
    if meta.get("singing"):  # Lied: gesprochene Stellen zuerst
        items.sort(key=lambda it: (it.get("sung", 0) >= 0.5, it["start"]))
    n = meta["name"]
    chosen_f = _cand_dir(n) / "gewaehlt"
    return {"name": n, "language": meta.get("language", "de"),
            "singing": bool(meta.get("singing")), "items": items,
            "template": (ref_dir() / f"{n}.wav").is_file(),
            "backup": (_sent_dir(n) / "gebaut.wav").is_file(),
            "variant_active": chosen_f.is_file()}


@app.post("/api/clone/sentences/{name}/{idx}/trim")
async def clone_sentence_trim(name: str, idx: int, body: dict):
    """Satzgrenzen vorn/hinten verschieben: body {"side": "start"|"end",
    "amount": +0.1 (länger) | -0.1 (kürzer)} oder {"reset": true}.
    Neu geschnitten wird aus der aufgehobenen Stimmspur (stimme.wav); ältere
    Satzlisten ohne sie können nur kürzen."""
    import numpy as np
    import soundfile as sf

    meta = _sent_meta(name)
    folder = _sent_dir(meta["name"])
    it = next((x for x in meta["items"] if int(x["idx"]) == int(idx)), None)
    wav = folder / f"{int(idx)}.wav"
    if it is None or not wav.is_file():
        raise HTTPException(404, "Satz nicht gefunden.")
    src = folder / "stimme.wav"
    orig = folder / f"{int(idx)}.orig.wav"
    it.setdefault("orig", [it["start"], it["end"]])

    def ramp_edges(x, sr):
        r = min(len(x) // 4, int(0.015 * sr))
        if r > 1:
            x[:r] *= np.linspace(0, 1, r, dtype=np.float32)
            x[-r:] *= np.linspace(1, 0, r, dtype=np.float32)
        return x

    if body.get("reset"):
        start, end = it["orig"]
    else:
        side = body.get("side")
        if side not in ("start", "end"):
            raise HTTPException(400, "side muss start oder end sein.")
        amount = max(-1.0, min(1.0, float(body.get("amount", -0.1))))
        start, end = it["start"], it["end"]
        if side == "start":
            start -= amount
        else:
            end += amount
    if src.is_file():
        info = sf.info(src)
        total = info.frames / info.samplerate
        start = round(max(0.0, start), 2)
        end = round(min(total, end), 2)
        if end - start < 0.5:
            raise HTTPException(400, "Kürzer geht nicht – der Satz wäre unter 0,5 s.")
        a, b = int(start * info.samplerate), int(end * info.samplerate)
        audio, sr = sf.read(src, dtype="float32", start=a, stop=b)
        audio = ramp_edges(audio, sr)
    else:  # alte Satzliste: nur kürzen, aus dem Satz selbst
        if body.get("reset"):
            if orig.is_file():
                os.replace(orig, wav)
            audio = None
        else:
            if start < it["start"] or end > it["end"]:
                raise HTTPException(400, "Verlängern geht erst bei neu erstellten Satzlisten "
                                         "(diese ist älter) – „Stimme erstellen“ nochmal laufen lassen.")
            cur, sr = sf.read(wav, dtype="float32")
            n_a = int(round((start - it["start"]) * sr))
            n_b = len(cur) - int(round((it["end"] - end) * sr))
            if n_b - n_a < int(0.5 * sr):
                raise HTTPException(400, "Kürzer geht nicht – der Satz wäre unter 0,5 s.")
            if not orig.is_file():
                shutil.copyfile(wav, orig)
            audio = ramp_edges(cur[n_a:n_b].copy(), sr)
    if audio is not None:
        tmp = folder / f".{int(idx)}.wav.tmp"
        sf.write(tmp, audio, sr, format="WAV")
        os.replace(tmp, wav)
    it["start"], it["end"] = round(start, 2), round(end, 2)
    info = sf.info(wav)
    it["seconds"] = round(info.frames / info.samplerate, 1)
    o = it["orig"]
    it["trim"] = [round(o[0] - it["start"], 2), round(it["end"] - o[1], 2)]  # + = länger
    tmpj = folder / ".saetze.json.tmp"
    tmpj.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    os.replace(tmpj, folder / "saetze.json")
    return {"idx": int(idx), "seconds": it["seconds"], "trim": it["trim"], "start": it["start"]}


@app.get("/api/clone/sentences/{name}/{idx}.wav")
async def clone_sentence_wav(name: str, idx: int):
    meta = _sent_meta(name)
    f = _sent_dir(meta["name"]) / f"{int(idx)}.wav"
    if not f.is_file():
        raise HTTPException(404, "Satz nicht gefunden.")
    return FileResponse(f, media_type="audio/wav")


@app.post("/api/clone/sentences/{name}/similar")
async def clone_sentences_similar(name: str, body: dict):
    """„Ähnliche markieren“: Sätze, deren Stimm-Fingerabdruck den angehakten
    gleicht (mindestens so ähnlich wie der unähnlichste angehakte)."""
    import numpy as np

    meta = _sent_meta(name)
    chosen = {int(i) for i in body.get("selected") or []}
    items = [it for it in meta["items"] if it.get("emb")]
    sel = [it for it in items if it["idx"] in chosen]
    if not sel:
        raise HTTPException(400, "Erst mindestens einen Satz anhaken (am besten 2–3).")
    x = {it["idx"]: np.asarray(it["emb"], dtype=np.float32) for it in items}
    for k in x:
        x[k] /= max(float(np.linalg.norm(x[k])), 1e-9)
    c = np.mean([x[it["idx"]] for it in sel], axis=0)
    c /= max(float(np.linalg.norm(c)), 1e-9)
    sim = {k: float(v @ c) for k, v in x.items()}
    thr = min(sim[it["idx"]] for it in sel) - 0.03
    if len(sel) == 1:
        thr = max(thr, float(np.percentile(list(sim.values()), 60)))
    return {"similar": sorted(k for k, v in sim.items() if v >= thr),
            "scores": {k: round(v, 3) for k, v in sim.items()}}


@app.post("/api/clone/sentences/{name}/build")
async def clone_sentences_build(name: str, body: dict):
    """Vorlage aus angehakten Sätzen: in zeitlicher Reihenfolge mit kurzer
    Pause aneinander, Lautheit angeglichen -> NAME.wav/.txt (die Stimme)."""
    import numpy as np
    import soundfile as sf

    meta = _sent_meta(name)
    name = meta["name"]
    picks = {int(p["idx"]): str(p.get("text") or "").strip() for p in body.get("items") or []}
    if not picks:
        raise HTTPException(400, "Keine Sätze angehakt.")
    if (ref_dir() / f"{name}.wav").exists() and not body.get("overwrite", True):
        raise HTTPException(409, "Stimme existiert schon.")
    parts, texts = [], []
    for it in sorted(meta["items"], key=lambda it: it["start"]):
        if it["idx"] not in picks:
            it["chosen"] = False
            continue
        it["chosen"] = True
        if picks[it["idx"]]:
            it["text"] = picks[it["idx"]]  # im Text korrigiert
        audio, sr = sf.read(_sent_dir(name) / f"{it['idx']}.wav", dtype="float32")
        parts += [audio, np.zeros(int(0.25 * sr), np.float32)]
        texts.append(it["text"])
    raw = _sent_dir(name) / ".bau.wav"
    sf.write(raw, np.concatenate(parts[:-1]), 24000)
    tmp = ref_dir() / f".{name}.wav.tmp"
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-loglevel", "error", "-y", "-i", str(raw), "-af", "loudnorm=I=-20:TP=-2",
        "-ac", "1", "-ar", "24000", "-f", "wav", str(tmp))
    if await proc.wait() != 0 or not tmp.exists():
        raise HTTPException(500, "Vorlage konnte nicht gebaut werden (ffmpeg).")
    text = " ".join(texts)
    (ref_dir() / f"{name}.txt").write_text(text + "\n", encoding="utf-8")
    os.replace(tmp, ref_dir() / f"{name}.wav")
    raw.unlink(missing_ok=True)
    # gebaute Vorlage sichern: nach dem Ausprobieren einer Variante zurückholbar
    shutil.copyfile(ref_dir() / f"{name}.wav", _sent_dir(name) / "gebaut.wav")
    (_sent_dir(name) / "gebaut.txt").write_text(text + "\n", encoding="utf-8")
    (_cand_dir(name) / "gewaehlt").unlink(missing_ok=True)  # keine Variante mehr aktiv
    tts.forget_clone(name)
    (_sent_dir(name) / "saetze.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    sync_clone_voices()
    await broadcaster.send({"type": "voices_changed"})
    seconds = sum(len(p) for p in parts[:-1]) / 24000
    return {"ok": True, "name": name, "seconds": round(seconds, 1), "sentences": len(texts), "text": text,
            "language": meta.get("language", "de")}


def _variant_model(name: str) -> str:
    """Womit „Varianten erzeugen“ rechnet (wie _clone_germanize)."""
    return "Qwen 1.7B" if is_available(f"klon-1.7b-{name}") else "Qwen 0.6B"


def _variant_info(wav: Path) -> tuple[float | None, str]:
    """Temperatur und Modell einer erzeugten Variante (IDX.de/IDX.en: „1.1 1.7b“;
    ältere: nur Temperatur oder leer)."""
    for suf in (".de", ".en"):
        f = wav.with_suffix(suf)
        if f.exists():
            parts = f.read_text(encoding="utf-8").split()
            try:
                temp = float(parts[0]) if parts else None
            except ValueError:
                temp = None
            return temp, parts[1] if len(parts) > 1 else ""
    return None, ""


@app.post("/api/clone/sentences/{name}/restore")
async def clone_sentences_restore(name: str):
    """Zurück zur aus den Sätzen gebauten Vorlage (nach einer Variante)."""
    meta = _sent_meta(name)
    name = meta["name"]
    wav, txt = _sent_dir(name) / "gebaut.wav", _sent_dir(name) / "gebaut.txt"
    if not wav.is_file():
        raise HTTPException(404, "Keine gebaute Vorlage gesichert – erst „Vorlage bauen“.")
    if clone_job.get("running") and clone_job.get("name") == name:
        raise HTTPException(409, "Diese Stimme wird gerade bearbeitet.")
    tmp = ref_dir() / f".{name}.wav.tmp"
    shutil.copyfile(wav, tmp)
    text = txt.read_text(encoding="utf-8").strip() if txt.exists() else ""
    (ref_dir() / f"{name}.txt").write_text(text + "\n", encoding="utf-8")
    os.replace(tmp, ref_dir() / f"{name}.wav")
    (_cand_dir(name) / "gewaehlt").unlink(missing_ok=True)
    tts.forget_clone(name)
    sync_clone_voices()
    await broadcaster.send({"type": "voices_changed"})
    return {"ok": True, "name": name, "text": text}


def _cand_dir(name: str) -> Path:
    return ref_dir() / ".kandidaten" / name


@app.get("/api/clone/candidates/{name}")
async def clone_candidates(name: str):
    """Ausschnitte, die beim Erstellen zur Auswahl gespeichert wurden."""
    name = name.strip().lower()
    folder = _cand_dir(name)
    if not CLONE_NAME.match(name):
        return {"name": name, "chosen": None, "candidates": []}
    if not folder.is_dir():
        # ältere Stimme ohne Ausschnitte: die aktuelle Vorlage als einzigen
        # Eintrag (Nr. 0) anbieten – zum Anhören und Prüfen des Textes
        ref = ref_dir() / f"{name}.wav"
        if not ref.is_file():
            return {"name": name, "chosen": None, "candidates": []}
        try:
            import wave

            with wave.open(str(ref)) as w:
                seconds = w.getnframes() / float(w.getframerate())
        except Exception:
            seconds = 0.0
        txt = ref.with_suffix(".txt")
        return {"name": name, "chosen": 0, "candidates": [{
            "idx": 0, "seconds": round(seconds, 1), "german": False,
            "text": txt.read_text(encoding="utf-8").strip() if txt.exists() else ""}]}
    chosen_file = folder / "gewaehlt"
    chosen = int(chosen_file.read_text().strip() or 1) if chosen_file.exists() else None
    out = []
    for wav in sorted(folder.glob("*.wav"), key=lambda p: int(p.stem) if p.stem.isdigit() else 99):
        if not wav.stem.isdigit():
            continue
        txt = wav.with_suffix(".txt")
        seconds = max(0.0, (wav.stat().st_size - 44) / (24000 * 2))  # 24 kHz, 16 Bit mono
        spk = wav.with_suffix(".spk")
        out.append({"idx": int(wav.stem), "seconds": round(seconds, 1),
                    "speaker": spk.read_text(encoding="utf-8").strip() if spk.exists() else "",
                    "text": txt.read_text(encoding="utf-8").strip() if txt.exists() else "",
                    "german": wav.with_suffix(".de").exists(),
                    "english": wav.with_suffix(".en").exists(),
                    "temp": _variant_info(wav)[0], "model": _variant_info(wav)[1]})
    return {"name": name, "chosen": chosen, "candidates": out, "variant_model": _variant_model(name),
            "models": [m for m in ("0.6b", "1.7b") if is_available(f"klon-{m}-{name}")]}


@app.get("/api/clone/template/{name}.wav")
async def clone_template_audio(name: str):
    """Die aktuelle Vorlage der Stimme (z. B. frisch aus der Satzliste gebaut)."""
    name = name.strip().lower()
    wav = ref_dir() / f"{name}.wav"
    if not CLONE_NAME.match(name) or not wav.is_file():
        raise HTTPException(404, "Noch keine Vorlage – erst „Vorlage bauen“.")
    return FileResponse(wav, media_type="audio/wav", headers=NO_CACHE)


@app.get("/api/clone/candidates/{name}/{idx}.wav")
async def clone_candidate_audio(name: str, idx: int):
    name = name.strip().lower()
    wav = _cand_dir(name) / f"{idx}.wav"
    if idx == 0 and not wav.is_file():
        wav = ref_dir() / f"{name}.wav"  # Stimme ohne Ausschnitte: die Vorlage selbst
    if not CLONE_NAME.match(name) or not wav.is_file():
        raise HTTPException(404, "Ausschnitt nicht gefunden.")
    return FileResponse(wav, media_type="audio/wav", headers=NO_CACHE)


@app.delete("/api/clone/candidates/{name}/{idx}")
async def clone_candidate_delete(name: str, idx: int):
    """Erzeugte Variante wegwerfen (nicht die gerade aktive)."""
    name = name.strip().lower()
    folder = _cand_dir(name)
    wav = folder / f"{int(idx)}.wav"
    if not CLONE_NAME.match(name) or not wav.is_file():
        raise HTTPException(404, "Variante nicht gefunden.")
    if not (wav.with_suffix(".de").exists() or wav.with_suffix(".en").exists()):
        raise HTTPException(400, "Nur erzeugte Varianten lassen sich löschen.")
    chosen = folder / "gewaehlt"
    if chosen.exists() and chosen.read_text().strip() == str(int(idx)):
        raise HTTPException(409, "Diese Variante ist gerade die Vorlage – erst eine andere übernehmen.")
    for suf in (".wav", ".txt", ".de", ".en", ".spk"):
        wav.with_suffix(suf).unlink(missing_ok=True)
    return {"ok": True}


@app.post("/api/clone/candidates/{name}/{idx}")
async def clone_choose(name: str, idx: int):
    """Anderen Ausschnitt als Vorlage der eigenen Stimme übernehmen. Alle
    Engines merken das an der geänderten Datei und bereiten neu vor."""
    name = name.strip().lower()
    folder = _cand_dir(name)
    wav, txt = folder / f"{idx}.wav", folder / f"{idx}.txt"
    if not CLONE_NAME.match(name) or not wav.is_file():
        raise HTTPException(404, "Ausschnitt nicht gefunden.")
    if clone_job.get("running") and clone_job.get("name") == name:
        raise HTTPException(409, "Diese Stimme wird gerade erstellt.")
    tmp = ref_dir() / f".{name}.wav.tmp"
    shutil.copyfile(wav, tmp)
    if txt.exists():
        shutil.copyfile(txt, ref_dir() / f"{name}.txt")
    os.replace(tmp, ref_dir() / f"{name}.wav")
    (folder / "gewaehlt").write_text(f"{idx}\n", encoding="utf-8")
    tts.forget_clone(name)
    sync_clone_voices()
    text = txt.read_text(encoding="utf-8").strip() if txt.exists() else ""
    res = clone_job.get("result")
    if res and res.get("name") == name:
        # Ergebnis der letzten Erstellung mitziehen – sonst zeigt die Seite
        # (z. B. nach Neuladen) weiter Text und Zeiten von Ausschnitt 1, und
        # „Text speichern“ würde diesen alten Text wieder hineinschreiben
        res["chosen"] = idx
        for c in res.get("candidates") or []:
            if c.get("idx") == idx:
                res.update({k: c[k] for k in ("start", "end", "seconds") if k in c})
        res["text"] = text
    log.info("Eigene Stimme %s: Ausschnitt %d übernommen", name, idx)
    await broadcaster.send({"type": "voices_changed"})
    return {"ok": True, "chosen": idx, "text": text}


@app.get("/api/clone/voices")
async def clone_voices():
    """Eigene Stimmen im Referenzordner (Name, Größe, Text)."""
    folder = ref_dir()
    out = []
    if folder.is_dir():
        for wav in sorted(folder.glob("*.wav")):
            txt = wav.with_suffix(".txt")
            size = wav.stat().st_size + (txt.stat().st_size if txt.exists() else 0)
            out.append({"name": wav.stem, "kb": round(size / 1024),
                        "text": txt.read_text(encoding="utf-8").strip() if txt.exists() else ""})
    return out


@app.get("/api/clone/voices/{name}/export")
async def clone_export(name: str):
    """Eigene Stimme als ZIP: NAME.wav + NAME.txt (Referenz, so wie Qwen und
    Pocket sie nutzen), dazu das Kokoro-Paket kokoro/NAME.pt, falls vorhanden."""
    import io
    import zipfile

    name = name.strip().lower()
    folder = ref_dir()
    if not CLONE_NAME.match(name) or not (folder / f"{name}.wav").exists():
        raise HTTPException(404, "Diese eigene Stimme gibt es nicht.")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for path, arc in ((folder / f"{name}.wav", f"{name}.wav"),
                          (folder / f"{name}.txt", f"{name}.txt"),
                          (folder / "kokoro" / f"{name}.pt", f"kokoro/{name}.pt")):
            if path.is_file():
                zf.write(path, arc)
    return Response(buf.getvalue(), media_type="application/zip",
                    headers={**NO_CACHE, "Content-Disposition": f'attachment; filename="stimme-{name}.zip"'})


IMPORT_MAX_BYTES = 80 * 1024 * 1024  # ZIP und je enthaltene Datei


@app.post("/api/clone/import")
async def clone_import(file: UploadFile = File(...), name: str = Form(""),
                       overwrite: bool = Form(False)):
    """Eigene Stimme aus einem Export-ZIP (NAME.wav + NAME.txt, optional
    kokoro/NAME.pt) übernehmen. Nur genau diese Dateien werden gelesen und
    selbst geschrieben (kein Entpacken von Pfaden aus dem ZIP). Die Aufnahme
    wird auf 24 kHz mono gebracht; ein Kokoro-Paket nur, wenn es sich als
    reine Tensor-Datei laden lässt (keine fremden Python-Objekte)."""
    import io
    import tempfile
    import zipfile

    data = await file.read(IMPORT_MAX_BYTES + 1)
    if len(data) > IMPORT_MAX_BYTES:
        raise HTTPException(413, "ZIP ist zu groß (max. 80 MB).")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise HTTPException(400, "Keine gültige ZIP-Datei – bitte ein Export-ZIP einer Stimme wählen.")
    members = {i.filename: i for i in zf.infolist() if not i.is_dir()}
    wavs = [n for n in members if "/" not in n and n.lower().endswith(".wav")]
    if len(wavs) != 1:
        raise HTTPException(400, "Im ZIP muss genau eine Aufnahme NAME.wav liegen (wie beim Export).")
    src = wavs[0][:-4]
    txt_name = f"{src}.txt"
    if txt_name not in members:
        raise HTTPException(400, f"{txt_name} fehlt im ZIP – Qwen braucht den Text zur Aufnahme.")
    for n in (wavs[0], txt_name, f"kokoro/{src}.pt"):
        if n in members and members[n].file_size > IMPORT_MAX_BYTES:
            raise HTTPException(413, f"{n} ist zu groß.")
    new = (name or src).strip().lower()
    if not CLONE_NAME.match(new):
        raise HTTPException(400, f"„{new}“ ist kein gültiger Name (a–z, 0–9, - und _, max. 40 Zeichen).")
    folder = ref_dir()
    if (folder / f"{new}.wav").exists() and not overwrite:
        raise HTTPException(409, "EXISTS")
    if clone_job.get("running") and clone_job.get("name") == new:
        raise HTTPException(409, "Diese Stimme wird gerade bearbeitet.")
    text = zf.read(txt_name).decode("utf-8", errors="replace").strip()
    if not text:
        raise HTTPException(400, f"{txt_name} ist leer.")
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmpd:
        raw = Path(tmpd) / "in.wav"
        raw.write_bytes(zf.read(wavs[0]))
        out = Path(tmpd) / "out.wav"
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-loglevel", "error", "-y", "-i", str(raw), "-ac", "1", "-ar", "24000",
            "-c:a", "pcm_s16le", "-f", "wav", str(out))
        if await proc.wait() != 0 or not out.is_file():
            raise HTTPException(400, "Die Aufnahme im ZIP lässt sich nicht lesen.")
        pt_bytes, pt_note = None, ""
        if f"kokoro/{src}.pt" in members:
            pt_bytes = zf.read(f"kokoro/{src}.pt")

            def _check_pt(b: bytes) -> bool:
                import torch

                try:
                    torch.load(io.BytesIO(b), map_location="cpu", weights_only=True)
                    return True
                except Exception:
                    return False

            if not await asyncio.to_thread(_check_pt, pt_bytes):
                pt_bytes, pt_note = None, " (Kokoro-Paket übersprungen: keine reine Tensor-Datei)"
        if overwrite:  # Satzliste/Varianten gehörten zur alten Aufnahme
            shutil.rmtree(_cand_dir(new), ignore_errors=True)
            shutil.rmtree(_sent_dir(new), ignore_errors=True)
        tmp = folder / f".{new}.wav.tmp"
        shutil.copyfile(out, tmp)
        (folder / f"{new}.txt").write_text(text + "\n", encoding="utf-8")
        os.replace(tmp, folder / f"{new}.wav")
        if pt_bytes is not None:
            (folder / "kokoro").mkdir(exist_ok=True)
            tmp_pt = folder / "kokoro" / f".{new}.pt.tmp"
            tmp_pt.write_bytes(pt_bytes)
            os.replace(tmp_pt, folder / "kokoro" / f"{new}.pt")
    tts.forget_clone(new)
    sync_clone_voices()
    await broadcaster.send({"type": "voices_changed"})
    log.info("Stimme %s importiert (aus %s)%s", new, file.filename, pt_note)
    return {"ok": True, "name": new, "kokoro": pt_bytes is not None, "note": pt_note.strip(" ()")}


@app.post("/api/clone/voices/{name}/rename")
async def clone_rename(name: str, body: dict):
    """Eigene Stimme richtig umbenennen: Referenz (wav/txt), Kokoro-Paket,
    Ausschnitte und alle Einstellungen, die auf die Stimme zeigen (Auswahl,
    Anzeigenamen, Sichtbarkeit, Stimmen-Wechsel, Freigaben)."""
    old = name.strip().lower()
    new = str(body.get("new", "")).strip().lower()
    folder = ref_dir()
    if not CLONE_NAME.match(old) or not (folder / f"{old}.wav").exists():
        raise HTTPException(404, "Diese eigene Stimme gibt es nicht.")
    if not CLONE_NAME.match(new):
        raise HTTPException(400, "Name bitte nur aus a–z, 0–9, - und _ (max. 40 Zeichen).")
    if new == old:
        return {"ok": True, "name": new, "voice": config.get("voice")}
    if ((folder / f"{new}.wav").exists() or (folder / "kokoro" / f"{new}.pt").exists()
            or _cand_dir(new).exists() or _sent_dir(new).exists()):
        raise HTTPException(409, f"Den Namen „{new}“ gibt es schon.")
    if clone_job.get("running") and clone_job.get("name") in (old, new):
        raise HTTPException(409, "Diese Stimme wird gerade erstellt.")

    tts.forget_clone(old)  # vor dem Umbenennen: kennt die alten Pfade
    for suffix in (".wav", ".txt"):
        if (folder / f"{old}{suffix}").exists():
            os.replace(folder / f"{old}{suffix}", folder / f"{new}{suffix}")
    if (folder / "kokoro" / f"{old}.pt").exists():
        os.replace(folder / "kokoro" / f"{old}.pt", folder / "kokoro" / f"{new}.pt")
    if _cand_dir(old).is_dir():
        os.replace(_cand_dir(old), _cand_dir(new))
    if _sent_dir(old).is_dir():
        os.replace(_sent_dir(old), _sent_dir(new))
        meta_f = _sent_dir(new) / "saetze.json"
        if meta_f.is_file():
            meta = json.loads(meta_f.read_text(encoding="utf-8"))
            meta["name"] = new
            meta_f.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    sync_clone_voices()

    def key(k: str) -> str:
        for prefix in CLONE_PREFIXES:
            if k == f"klon-{prefix}-{old}":
                return f"klon-{prefix}-{new}"
        return k

    changes: dict = {}
    if config.get("voice") != key(config.get("voice") or ""):
        changes["voice"] = key(config.get("voice"))
    for field in ("voice_labels", "voice_visibility", "voice_comments"):
        d = dict(config.get(field) or {})
        moved = {key(k): v for k, v in d.items()}
        if moved != d:
            changes[field] = moved
    for field in ("voice_pool", "shared_voices", "shared_published"):
        lst = list(config.get(field) or [])
        moved = [key(k) for k in lst]
        if moved != lst:
            changes[field] = moved
    if changes:
        config.update(changes)
    if clone_job.get("result") and clone_job["result"].get("name") == old:
        clone_job["result"]["name"] = new
    log.info("Eigene Stimme %s umbenannt in %s", old, new)
    await broadcaster.send({"type": "voices_changed"})
    return {"ok": True, "name": new, "voice": config.get("voice"),
            "was_shared": "shared_published" in changes}


@app.delete("/api/clone/voices/{name}")
async def clone_delete(name: str):
    """Eigene Stimme löschen: Dateien, Umbenennungen, RAM-Cache. War sie
    ausgewählt, wird auf die Standardstimme umgeschaltet."""
    name = name.strip().lower()
    folder = ref_dir()
    if not CLONE_NAME.match(name) or not (folder / f"{name}.wav").exists():
        raise HTTPException(404, "Diese eigene Stimme gibt es nicht.")
    if clone_job.get("running") and clone_job.get("name") == name:
        raise HTTPException(409, "Diese Stimme wird gerade erstellt.")
    keys = clone_keys(name)
    changes = {}
    if config.get("voice") in keys:
        changes["voice"] = DEFAULT_VOICE
        speaker.skip()
    labels = dict(config.get("voice_labels") or {})
    if any(k in labels for k in keys):
        changes["voice_labels"] = {k: v for k, v in labels.items() if k not in keys}
    notes = dict(config.get("voice_comments") or {})
    if any(k in notes for k in keys):
        changes["voice_comments"] = {k: v for k, v in notes.items() if k not in keys}
    vis = dict(config.get("voice_visibility") or {})
    if any(k in vis for k in keys):
        changes["voice_visibility"] = {k: v for k, v in vis.items() if k not in keys}
    if changes:
        config.update(changes)
    for suffix in (".wav", ".txt"):
        (folder / f"{name}{suffix}").unlink(missing_ok=True)
    (folder / "kokoro" / f"{name}.pt").unlink(missing_ok=True)
    shutil.rmtree(_cand_dir(name), ignore_errors=True)
    shutil.rmtree(_sent_dir(name), ignore_errors=True)
    sync_clone_voices()
    tts.forget_clone(name)
    log.info("Eigene Stimme %s gelöscht", name)
    await _unshare_keys(keys)
    friends = dict(config.get("friend_voices") or {})
    if friends.pop(name, None) is not None:
        config.update({"friend_voices": friends})
    await broadcaster.send({"type": "voices_changed"})
    return {"ok": True, "voice": config.get("voice")}


async def _unshare_keys(keys) -> None:
    """Gelöschte Stimme aus der Freigabe nehmen und – war sie übertragen –
    die Produktiv-Instanz gleich aktualisieren (sonst zeigt sie sie weiter)."""
    keys = set(keys)
    shared = set(config.get("shared_voices") or [])
    published = set(config.get("shared_published") or [])
    if shared & keys:
        config.update({"shared_voices": sorted(shared - keys)})
    if published & keys:
        try:
            await _publish_shared()
        except Exception as exc:
            log.warning("Freigabe nach dem Löschen nicht übertragen: %s", exc)


# ------------------------------------------ Eigene Stimmen der Freunde-Instanz
# Freunde nehmen sich dort selbst auf (12 s Mikrofon); die Aufnahme kommt mit
# dem Freigabe-Schlüssel hierher, wird als eigene Stimme „f-NAME“ angelegt,
# als ZONOS3-Stimme freigegeben und sofort an die Produktiv-Instanz übertragen.
# Löschen: mit dem Löschschlüssel, den nur das aufnehmende Gerät bekommt
# (hier liegt nur sein SHA-256), oder hier in der Stimmenliste.
FRIEND_PREFIX = "f-"
FRIEND_MAX_BYTES = 5 * 1024 * 1024


def _hash_key(k: str) -> str:
    import hashlib

    return hashlib.sha256(k.encode()).hexdigest()


def _transcribe_short(path: Path) -> str:
    """Kurze Abschrift (Whisper small, wie die Satzende-Prüfung) – der Text
    gehört zur Referenz; ZONOS3 braucht ihn nicht, Qwen schon."""
    try:
        from . import endcheck

        model = endcheck._load()
        if model is None:
            return ""
        segs, _ = model.transcribe(str(path), language="de", beam_size=1)
        return " ".join(s.text.strip() for s in segs).strip()
    except Exception as exc:
        log.warning("Abschrift der Freunde-Aufnahme fehlgeschlagen: %s", exc)
        return ""


@app.post("/api/share/own_voice")
async def share_own_voice(request: Request, file: UploadFile = File(...), name: str = Form(...),
                          consent: bool = Form(False)):
    """Aufnahme aus der Freunde-Instanz als eigene ZONOS3-Stimme anlegen und freigeben."""
    import secrets
    import tempfile

    _check_share_token(request)
    if not consent:
        raise HTTPException(400, "Ohne Einverständnis keine Stimme.")
    base = re.sub(r"[^a-z0-9_-]", "", name.strip().lower().replace(" ", "-"))[:30]
    if not base:
        raise HTTPException(400, "Bitte einen Namen angeben (Buchstaben/Ziffern).")
    data = await file.read(FRIEND_MAX_BYTES + 1)
    if len(data) > FRIEND_MAX_BYTES:
        raise HTTPException(413, "Aufnahme zu groß.")
    folder = ref_dir()
    folder.mkdir(parents=True, exist_ok=True)
    stem = FRIEND_PREFIX + base
    n = 2
    while (folder / f"{stem}.wav").exists():
        stem = f"{FRIEND_PREFIX}{base}-{n}"
        n += 1
    with tempfile.TemporaryDirectory() as tmpd:
        raw = Path(tmpd) / "in"
        raw.write_bytes(data)
        out = Path(tmpd) / "out.wav"
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-loglevel", "error", "-y", "-i", str(raw), "-ac", "1", "-ar", "24000",
            "-af", "loudnorm=I=-20:TP=-2", "-c:a", "pcm_s16le", "-f", "wav", str(out))
        if await proc.wait() != 0 or not out.is_file():
            raise HTTPException(400, "Aufnahme lässt sich nicht lesen.")
        seconds = (out.stat().st_size - 44) / (24000 * 2)
        if seconds < 4 or seconds > 30:
            raise HTTPException(400, f"Aufnahme ist {seconds:.0f} s lang – bitte 4–30 s.")
        text = await asyncio.to_thread(_transcribe_short, out)
        tmp = folder / f".{stem}.wav.tmp"
        shutil.copyfile(out, tmp)
    (folder / f"{stem}.txt").write_text((text or "-") + "\n", encoding="utf-8")
    os.replace(tmp, folder / f"{stem}.wav")
    sync_clone_voices()
    key = f"klon-zonos-{stem}"
    if key not in VOICES:
        (folder / f"{stem}.wav").unlink(missing_ok=True)
        (folder / f"{stem}.txt").unlink(missing_ok=True)
        sync_clone_voices()
        raise HTTPException(503, "ZONOS3 ist auf der Administrativ-Instanz nicht eingerichtet.")
    delete_key = secrets.token_urlsafe(24)
    friends = dict(config.get("friend_voices") or {})
    friends[stem] = {"del": _hash_key(delete_key), "created": int(time.time())}
    config.update({"friend_voices": friends,
                   "shared_voices": sorted(set(config.get("shared_voices") or []) | {key})})
    await broadcaster.send({"type": "voices_changed"})
    try:
        await _publish_shared()
        published = True
    except Exception as exc:
        log.warning("Freunde-Stimme %s angelegt, Übertragung fehlgeschlagen: %s", stem, exc)
        published = False
    log.info("Freunde-Stimme %s angelegt (%.1f s)", stem, seconds)
    return {"ok": True, "name": stem, "key": key, "delete_key": delete_key, "seconds": round(seconds, 1),
            "published": published}


@app.post("/api/share/own_voice/delete")
async def share_own_voice_delete(request: Request, body: dict):
    _check_share_token(request)
    stem = str(body.get("name") or "").strip().lower()
    entry = (config.get("friend_voices") or {}).get(stem)
    if not entry or not stem.startswith(FRIEND_PREFIX):
        raise HTTPException(404, "Diese Stimme gibt es nicht (mehr).")
    if not hmac.compare_digest(entry.get("del", ""), _hash_key(str(body.get("delete_key") or ""))):
        raise HTTPException(403, "Falscher Löschschlüssel.")
    return await clone_delete(stem)


# ------------------------------------------------- Rechenprozesse
@app.post("/api/workers")
async def set_workers(body: dict):
    """Anzahl der Rechenprozesse einer Engine setzen und Prozesse neu starten."""
    engine = str(body.get("engine", ""))
    if engine not in tts.POOL_ENGINES:
        raise HTTPException(400, "Unbekannte Engine.")
    try:
        count = min(max(int(body.get("count", 1)), 1), 6)
    except (TypeError, ValueError):
        raise HTTPException(400, "Ungültige Anzahl.")
    config.update({"workers": {engine: count}})
    speaker.skip()  # laufende Nachricht hätte sonst einen Fehler
    await asyncio.to_thread(tts.set_workers, engine, count)
    voice = config.get("voice")
    # Qwen-Prozesse gleich wieder hochfahren (Modell laden), sonst wartet die
    # erste Nachricht darauf
    if (is_available(voice) and not tts.warming
            and ((engine == "qwen" and is_qwen(voice)) or (engine == "pocket" and is_pocket(voice)))):
        asyncio.create_task(asyncio.to_thread(tts.warmup, voice))
    log.info("Rechenprozesse %s: %d", engine, count)
    return {"ok": True, "workers": tts.workers_state()}


# ------------------------------------------------- Stimmen verwalten
downloads: dict[str, str] = {}  # Stimmen-Schlüssel -> "läuft" / Fehlertext


@app.get("/api/voices/catalog")
async def voices_catalog():
    groups = await asyncio.to_thread(voice_catalog, config.get("voice_labels"),
                                     config.get("voice_visibility"),
                                     config.get("shared_voices"))
    for g in groups:
        for v in g["voices"]:
            if v["key"] in downloads:
                v["download_state"] = downloads[v["key"]]
    return groups


async def _download_voicepack(key: str) -> None:
    """Kokoro-Original-Stimmpaket einmalig in den HF-Cache laden (eigener
    Prozess mit Internetzugang, der Container läuft sonst offline)."""
    pack = VOICES[key]["voicepack"]
    downloads[key] = "läuft"
    code = ("import sys; from huggingface_hub import hf_hub_download; "
            "print(hf_hub_download(sys.argv[1], f'voices/{sys.argv[2]}.pt'))")
    env = {**os.environ, "HF_HUB_OFFLINE": "0"}
    env.pop("HF_TOKEN", None)  # öffentliches Repo
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", code, KOKORO_STOCK_REPO, pack,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env)
        out, err = await asyncio.wait_for(proc.communicate(), timeout=300)
        if proc.returncode != 0:
            raise RuntimeError(err.decode(errors="replace").strip()[-300:])
        downloads.pop(key, None)
        log.info("Stimmpaket %s geladen: %s", pack, out.decode().strip().splitlines()[-1])
    except Exception as exc:
        downloads[key] = f"Download fehlgeschlagen: {exc}"
        log.warning("Stimmpaket %s nicht ladbar: %s", pack, exc)
    await broadcaster.send({"type": "voices_changed"})


@app.put("/api/voices/visibility")
async def voices_visibility(body: dict):
    """Stimmen ein-/ausblenden ({Schlüssel: true/false}). Aktivierte
    Kokoro-Katalogstimmen werden dabei nachgeladen. Wird die gewählte Stimme
    ausgeblendet, springt die Auswahl auf die erste sichtbare Stimme."""
    sync_clone_voices()
    vis = dict(config.get("voice_visibility") or {})
    for key, on in body.items():
        if key in VOICES:
            vis[key] = bool(on)
            if on and needs_download(key) and downloads.get(key) != "läuft":
                asyncio.create_task(_download_voicepack(key))
    changes: dict = {"voice_visibility": vis}
    if not vis.get(config.get("voice"), True):
        usable = available_voices(None, vis)
        if usable:
            changes["voice"] = DEFAULT_VOICE if any(v["key"] == DEFAULT_VOICE for v in usable) \
                else usable[0]["key"]
            speaker.skip()
    config.update(changes)
    await broadcaster.send({"type": "voices_changed"})
    return {"ok": True, "voice": config.get("voice")}


# ------------------------------------- Freigabe für die Produktiv-Instanz
# Die Produktiv-Instanz ("Freunde") bekommt nur die ausdrücklich freigegebenen
# und übernommenen Stimmen (zweites Häkchen in "Stimmen verwalten", dann "Für
# Produktiv übernehmen"). Alles andere – Klonen, Training, nicht freigegebene
# eigene Stimmen – bleibt unerreichbar.
share_lock = asyncio.Lock()  # eine Anfrage nach der anderen, schont die CPU


def _check_share_token(request: Request) -> None:
    auth = request.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    expected = config.get("share_token") or ""
    if not token or not expected or not hmac.compare_digest(token, expected):
        raise HTTPException(401, "Ungültiger Schlüssel.")


def _voice_list(keys) -> list[dict]:
    sync_clone_voices()
    labels = config.get("voice_labels")
    out = []
    for key in keys or []:
        if key in VOICES and is_available(key):
            out.append({"key": key, "label": display_name(key, labels, comment=False),
                        "lang": VOICES[key].get("lang", "d")})
    return out


def _share_state() -> dict:
    draft = sorted(config.get("shared_voices") or [])
    published = sorted(config.get("shared_published") or [])
    return {"draft": len(draft), "published": len(published), "pending": draft != published,
            "configured": bool(config.get("prod_url") and config.get("share_token"))}


@app.put("/api/voices/shared")
async def voices_shared(body: dict):
    """Häkchen "Freigeben" setzen ({Schlüssel: true/false}) – wirkt erst
    nach "Für Produktiv übernehmen"."""
    sync_clone_voices()
    shared = set(config.get("shared_voices") or [])
    for key, on in body.items():
        if key in VOICES and on:
            shared.add(key)
        else:
            shared.discard(key)
    config.update({"shared_voices": sorted(shared)})
    return {"ok": True, **_share_state()}


@app.get("/api/share/state")
async def share_state():
    return _share_state()


@app.post("/api/share/publish")
async def share_publish(body: dict):
    """Freigegebene Stimmen an die Produktiv-Instanz übertragen. body.self_url:
    Adresse dieser Instanz aus Sicht der Produktiv-Instanz."""
    import httpx

    self_url = str(body.get("self_url") or "").strip().rstrip("/")
    if self_url:
        config.update({"share_self_url": self_url})
    await _publish_shared()
    return {"ok": True, **_share_state()}


async def _publish_shared() -> None:
    """Freigabe-Liste (shared_voices) an die Produktiv-Instanz übertragen."""
    import httpx

    prod, token, self_url = config.get("prod_url"), config.get("share_token"), config.get("share_self_url")
    if not (prod and token and self_url):
        raise HTTPException(400, "Bitte Adresse der Produktiv-Instanz, Schlüssel und eigene Adresse eintragen.")
    keys = sorted(config.get("shared_voices") or [])
    voices = await asyncio.to_thread(_voice_list, keys)
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(f"{prod}/api/remote/sync",
                                  headers={"Authorization": f"Bearer {token}"},
                                  json={"url": self_url, "voices": voices})
    except Exception as exc:
        raise HTTPException(502, f"Produktiv-Instanz nicht erreichbar: {exc}")
    if r.status_code == 401:
        raise HTTPException(502, "Produktiv-Instanz lehnt den Schlüssel ab.")
    if r.status_code == 404:
        raise HTTPException(502, "Produktiv-Instanz kennt die Freigabe noch nicht – bitte dort aktualisieren.")
    if r.status_code != 200:
        raise HTTPException(502, f"Produktiv-Instanz: Fehler {r.status_code}")
    config.update({"shared_published": [v["key"] for v in voices]})
    log.info("Freigabe übernommen: %d Stimmen an %s", len(voices), prod)


@app.get("/api/share/voices")
async def share_voices(request: Request):
    _check_share_token(request)
    return {"voices": await asyncio.to_thread(_voice_list, config.get("shared_published"))}


@app.post("/api/share/synthesize")
async def share_synthesize(request: Request, body: dict):
    """Text mit einer freigegebenen Stimme erzeugen, Antwort: WAV (mono, 16 bit)."""
    _check_share_token(request)
    voice = str(body.get("voice") or "")
    text = str(body.get("text") or "").strip()[:1000]
    speed = min(max(float(body.get("speed") or 1.0), 0.5), 2.0)
    if not text:
        raise HTTPException(400, "Kein Text.")
    if voice not in (config.get("shared_published") or []):
        raise HTTPException(403, "Diese Stimme ist nicht freigegeben.")
    # Hörprobe der Freunde-Instanz (fester Satz): nie in den Zwischenspeicher
    from .voices import PREVIEW_TEXT

    return await _synthesize_wav(voice, text, speed, "Freigabe",
                                 cache=text not in PREVIEW_TEXT.values())


async def _synthesize_wav(voice: str, text: str, speed: float, source: str,
                          cache: bool = True) -> Response:
    """Text komplett erzeugen und als WAV (mono, 16 bit) liefern."""
    sync_clone_voices()
    if voice not in VOICES or not is_available(voice):
        raise HTTPException(404, "Stimme hier nicht verfügbar.")

    import numpy as np

    # Neutraler Stil für die Freunde – Sprechtempo bei Qwen-Presets per Anweisung
    temperature = config.get("qwen_temperature")
    instruct = speed_instruct(None, speed)
    chunks = ChatSpeaker._chunks(text, voice)
    t0 = time.perf_counter()
    async with share_lock:
        try:
            jobs = [asyncio.to_thread(tts.synthesize, c, voice, speed, temperature, instruct, cache)
                    for c in chunks]
            if tts.parallel(voice):
                results = await asyncio.gather(*jobs)
            else:
                results = [await j for j in jobs]
        except Exception as exc:
            log.warning("%s: %s fehlgeschlagen: %s", source, voice, exc)
            raise HTTPException(500, f"Erzeugung fehlgeschlagen: {exc}")
    sr = results[0].sample_rate
    gap = np.zeros(int(sr * PAUSE_BETWEEN_CHUNKS_S), dtype=np.float32)
    parts = []
    for i, r in enumerate(results):
        if i:
            parts.append(gap)
        parts.append(np.asarray(r.samples, dtype=np.float32))
    pcm = (np.clip(np.concatenate(parts), -1.0, 1.0) * 32767).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())
    log.info("%s: %s, %d Zeichen in %.1f s", source, voice, len(text), time.perf_counter() - t0)
    return Response(buf.getvalue(), media_type="audio/wav")


# ------------------------------------- Zugang für tts-chat (eigenes Projekt)
# Eigener Schlüssel (Umgebungsvariable CHAT_TOKEN), getrennt von der Freigabe
# für die Freunde-Instanz. Erlaubt ALLE hier verfügbaren Stimmen, auch private
# – deshalb nur im LAN und nur für das eigene tts-chat verwenden.
def _check_chat_token(request: Request) -> None:
    auth = request.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    expected = os.environ.get("CHAT_TOKEN", "")
    if not token or not expected or not hmac.compare_digest(token, expected):
        raise HTTPException(401, "Ungültiger Schlüssel.")


@app.get("/api/chat-tts/voices")
async def chat_tts_voices(request: Request):
    _check_chat_token(request)
    return {"voices": await asyncio.to_thread(_voice_list, sorted(VOICES))}


@app.post("/api/chat-tts/synthesize")
async def chat_tts_synthesize(request: Request, body: dict):
    """Text mit beliebiger verfügbarer Stimme erzeugen, Antwort: WAV (mono, 16 bit)."""
    _check_chat_token(request)
    voice = str(body.get("voice") or "")
    text = str(body.get("text") or "").strip()[:4000]
    speed = min(max(float(body.get("speed") or 1.0), 0.5), 2.0)
    if not text:
        raise HTTPException(400, "Kein Text.")
    return await _synthesize_wav(voice, text, speed, "tts-chat")


training_job: dict = {"running": False, "name": None, "done": 0, "total": 0, "error": None}


@app.post("/api/training/{name}")
async def training_start(name: str, size: str = "0.6b"):
    """Trainingsmaterial für eine eigene Stimme mit Qwen erzeugen
    (/config/training/NAME/NNN.wav + .txt) – Grundlage für ein eigenes
    Kokoro-Stimmpaket (app/kokoro_walk.py). Nur bei gestopptem Chat."""
    from .training_texts import TRAINING_TEXTS

    name = name.strip().lower()
    voice = f"klon-{size}-{name}"
    sync_clone_voices()
    if not CLONE_NAME.match(name) or not is_available(voice):
        raise HTTPException(404, f"Eigene Stimme {name} ({size}) nicht verfügbar.")
    if state["twitch"] is not None:
        raise HTTPException(409, "Bitte erst „Vorlesen stoppen“.")
    if training_job["running"]:
        raise HTTPException(409, "Es läuft schon eine Erzeugung.")
    out = Path(os.environ.get("CONFIG_PATH", "/config/config.json")).parent / "training" / name
    out.mkdir(parents=True, exist_ok=True)
    training_job.update(running=True, name=name, done=0, total=len(TRAINING_TEXTS), error=None)
    temperature = config.get("qwen_temperature")

    async def one(i: int, text: str) -> None:
        import soundfile as sf

        result = await asyncio.to_thread(tts.synthesize, text, voice, 1.0, temperature, None)
        sf.write(out / f"{i:03d}.wav", result.samples, result.sample_rate)
        (out / f"{i:03d}.txt").write_text(text + "\n", encoding="utf-8")
        training_job["done"] += 1
        log.info("Trainingsmaterial %s: %d/%d", name, training_job["done"], training_job["total"])

    async def run() -> None:
        t0 = time.monotonic()
        try:
            await asyncio.gather(*(one(i, t) for i, t in enumerate(TRAINING_TEXTS, 1)))
            log.info("Trainingsmaterial %s fertig in %.0f s: %s", name, time.monotonic() - t0, out)
        except Exception as exc:
            training_job["error"] = str(exc)
            log.error("Trainingsmaterial %s fehlgeschlagen: %s", name, exc)
        finally:
            training_job["running"] = False

    asyncio.create_task(run())
    return training_job


@app.get("/api/training")
async def training_status():
    return training_job


@app.post("/api/skip")
async def skip():
    speaker.skip()
    return {"ok": True}


@app.post("/api/pause")
async def pause(body: dict | None = None):
    """Vorlesen anhalten/fortsetzen (Chat und Testtext). Ohne "paused" im
    Körper wird umgeschaltet. Neue Nachrichten werden weiter angenommen und
    vorab gerechnet; die Warteschlangen-Grenze gilt wie sonst."""
    want = (body or {}).get("paused")
    audio_stream.paused = (not audio_stream.paused) if want is None else bool(want)
    await broadcaster.send({"type": "paused", "paused": audio_stream.paused})
    return {"paused": audio_stream.paused}


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    broadcaster.add(ws)
    try:
        await ws.send_json({"type": "status", **_status()})
        await broadcaster.replay(ws)  # aktueller Stand nach Tab neu öffnen
        while True:
            msg = await ws.receive_json()
            kind = msg.get("type")
            if kind == "skip":
                speaker.skip()
            elif kind == "ping":
                # Lebenszeichen der Browser-Seite, damit Reverse-Proxys die
                # Verbindung nicht wegen Untätigkeit kappen.
                await ws.send_json({"type": "pong"})
    except WebSocketDisconnect:
        pass
    finally:
        broadcaster.remove(ws)


STREAM_HEADERS = {
    # Live-Stream: nichts zwischenspeichern, nichts umkodieren/puffern lassen
    "Cache-Control": "no-cache, no-store, must-revalidate",
    "Pragma": "no-cache",
    "X-Content-Type-Options": "nosniff",
    "X-Accel-Buffering": "no",
    "icy-name": "K3113rkind's Twitch TTS",
}


@app.api_route("/stream", methods=["GET", "HEAD"])
async def stream(request: Request):
    """Endloser MP3-Stream mit allen Ansagen (Webradio-Prinzip).

    Wird von der GUI und dem Overlay per <audio> abgespielt. Anders als
    WebAudio hält ein laufendes Media-Element auf dem iPhone auch im
    Hintergrund und bei gesperrtem Display die Wiedergabe am Leben.
    Range-Anfragen werden bewusst ignoriert (200 statt 206), wie bei
    Icecast – einen Live-Stream kann man nicht spulen."""
    if request.method == "HEAD":
        return Response(media_type="audio/mpeg", headers=STREAM_HEADERS)
    return StreamingResponse(
        audio_stream.listen(), media_type="audio/mpeg", headers=STREAM_HEADERS
    )


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html", headers=NO_CACHE)


@app.get("/overlay")
async def overlay():
    """Schlanke Seite für OBS-Browserquellen: nur Anzeige und Ton, keine
    Bedienelemente. Mit ?text=0 wird auch die Textanzeige ausgeblendet."""
    return FileResponse(STATIC_DIR / "overlay.html", headers=NO_CACHE)


app.mount("/static", FreshStaticFiles(directory=STATIC_DIR), name="static")
