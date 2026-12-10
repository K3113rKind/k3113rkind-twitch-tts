"""FastAPI-Anwendung: REST-API, Audio-Stream, WebSocket-Status, statische GUI."""

from __future__ import annotations

import asyncio
import hmac
import logging
from pathlib import Path

from fastapi import File, Form, FastAPI, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import ratings as ratings_mod
from . import remote
from . import voices as voices_module
from .config import INTERNAL_KEYS, ConfigStore
from .player import Broadcaster, ChatSpeaker
from .textread import MAX_CHARS, TextReader
from .stream import AudioStream
from .tts import TTS
from .twitch import TwitchChatClient
from .voices import DEFAULT_VOICE, available_voices, is_available, preview_text

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

app = FastAPI(title="K3113rkind's Twitch TTS")

config = ConfigStore()
tts = TTS()
broadcaster = Broadcaster()
audio_stream = AudioStream(config)
speaker = ChatSpeaker(config, tts, broadcaster, audio_stream)
remote.REGISTRY = remote.RemoteVoices(config)
voices_module.COMMENTS = lambda: config.get("voice_comments")  # Kommentare hinter dem Namen
ratings = ratings_mod.Ratings(config.path.with_name("ratings.json"))


def _ratings_peer():
    """Gegenseite für den Abgleich der Bewertungen: die Administrativ-Instanz."""
    url, key = (config.get("remote_url") or "").rstrip("/"), config.get("remote_key")
    return (url + "/api/share/ratings", {"Authorization": f"Bearer {key}"}) if url and key else None


# Aufgewärmte Stimmen (grün in der Liste): lokale Kokoro-Stimmen mit geladenem
# Stimmpaket, freigegebene laut Administrativ-Instanz (alle 5 s abgefragt)
remote_warm: dict = {"list": [], "kick": None}


def _warm_list() -> list[dict]:
    out = [{"key": k, "warm": 1, "of": 1} for k in list(tts._packs)]
    out += [{**w, "key": remote.PREFIX + w["key"]} for w in remote_warm["list"]]
    return out


async def _remote_warm_loop() -> None:
    import httpx

    while True:
        url, key = (config.get("remote_url") or "").rstrip("/"), config.get("remote_key")
        if url and key:
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(5, connect=3)) as client:
                    r = await client.get(url + "/api/share/warm", headers={"Authorization": f"Bearer {key}"})
                remote_warm["list"] = r.json().get("warm", []) if r.status_code == 200 else []
            except Exception:
                remote_warm["list"] = []
        # alle 5 s, nach einer Hörprobe sofort (siehe _kick_remote_warm)
        kick = remote_warm["kick"] = remote_warm["kick"] or asyncio.Event()
        try:
            await asyncio.wait_for(kick.wait(), timeout=5)
        except asyncio.TimeoutError:
            pass
        kick.clear()


def _kick_remote_warm() -> None:
    if remote_warm["kick"] is not None:
        remote_warm["kick"].set()


@app.on_event("startup")
async def _start_ratings_sync():
    asyncio.create_task(ratings_mod.sync_loop(ratings, _ratings_peer))
    asyncio.create_task(_remote_warm_loop())
reader = TextReader(config, tts, broadcaster, audio_stream)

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


def _status() -> dict:
    twitch: TwitchChatClient | None = state["twitch"]
    return {
        "running": twitch is not None,
        "connected": bool(twitch and twitch.connected),
        "channel": twitch.channel if twitch else None,
        "loading": state["loading"],
        "error": state["error"],
        "voices": available_voices(),
        "voice": config.get("voice"),
        "warm": _warm_list(),
        "queue_size": speaker.queue_size,
        "listeners": broadcaster.count,
        "stream_listeners": audio_stream.listener_count,
        "paused": audio_stream.paused,
    }


def _public_config() -> dict:
    """Konfiguration für die GUI – ohne die Kopplung zur Administrativ-Instanz."""
    data = config.as_dict()
    for key in INTERNAL_KEYS:
        data.pop(key, None)
    return data


@app.get("/api/config")
async def get_config():
    return _public_config()


@app.put("/api/config")
async def put_config(changes: dict):
    try:
        config.update(changes)
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, f"Ungültiger Wert: {exc}")
    return _public_config()


# ------------------------------------------------- Stimmenübersicht
@app.get("/api/voices/overview")
async def voices_overview(rater: str = ""):
    """Alle Stimmen mit Kommentar und Sterne-Bewertung (Schnitt beider Instanzen)."""
    voices = await asyncio.to_thread(available_voices)
    comments = config.get("voice_comments") or {}
    return {"voices": [
        {"key": v["key"], "name": v["name"], "comment": comments.get(v["key"], ""),
         **ratings.summary(v["key"], rater)}
        for v in voices]}


def _known_voice(voice: str) -> bool:
    return any(v["key"] == voice for v in available_voices())


@app.post("/api/voices/rate")
async def voices_rate(body: dict):
    voice, rater = str(body.get("voice") or ""), str(body.get("rater") or "")
    if not _known_voice(voice):
        raise HTTPException(404, "Unbekannte Stimme.")
    try:
        ratings.rate(voice, rater, int(body.get("stars") or 0))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    asyncio.create_task(ratings_mod.push(ratings, _ratings_peer))
    return ratings.summary(voice, rater)


@app.post("/api/voices/comment")
async def voices_comment(body: dict):
    """Eigener Kommentar je Stimme (nur diese Instanz, leer = entfernen)."""
    voice = str(body.get("voice") or "")
    if not _known_voice(voice):
        raise HTTPException(404, "Unbekannte Stimme.")
    notes = dict(config.get("voice_comments") or {})
    text = str(body.get("comment") or "").strip()[:60]
    if text:
        notes[voice] = text
    else:
        notes.pop(voice, None)
    config.update({"voice_comments": notes})
    await broadcaster.send({"type": "status", **_status()})
    return {"ok": True, "comment": text}


def _check_remote_key(request: Request) -> None:
    auth = request.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not token or not hmac.compare_digest(token, config.get("remote_key") or ""):
        raise HTTPException(401, "Ungültiger Schlüssel.")


@app.get("/api/remote/ratings")
async def remote_ratings_get(request: Request):
    _check_remote_key(request)
    return {"ratings": ratings.own}


@app.post("/api/remote/ratings")
async def remote_ratings_put(request: Request, body: dict):
    _check_remote_key(request)
    ratings.set_peer(body.get("ratings"))
    return {"ok": True}


@app.post("/api/remote/sync")
async def remote_sync(request: Request, body: dict):
    """Die Administrativ-Instanz überträgt ihre freigegebenen Stimmen
    (Schlüssel: remote_key dieser Instanz). Leere Liste = keine mehr."""
    auth = request.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not token or not hmac.compare_digest(token, config.get("remote_key") or ""):
        raise HTTPException(401, "Ungültiger Schlüssel.")
    url = str(body.get("url") or "").strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        raise HTTPException(400, "Adresse der Administrativ-Instanz fehlt.")
    voices = remote.clean_voices(body.get("voices"))
    config.set_internal({"remote_url": url, "remote_voices": voices})
    # Gewählte Stimme nicht mehr freigegeben -> zurück zur Standardstimme
    if remote.is_remote(config.get("voice")) and not is_available(config.get("voice")):
        config.update({"voice": DEFAULT_VOICE})
        speaker.skip()
    log.info("Freigegebene Stimmen übernommen: %d von %s", len(voices), url)
    await broadcaster.send({"type": "status", **_status()})
    return {"ok": True, "count": len(voices)}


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

    await reader.cancel()  # Textbox endet, sobald der Chat vorgelesen wird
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
    # Stimme der Administrativ-Instanz: dort gleich aufwärmen lassen
    if remote.is_remote(voice):
        asyncio.create_task(_remote_warmup(voice))
    return _status()


async def _remote_warmup(voice: str) -> None:
    if await asyncio.to_thread(remote.REGISTRY.warmup, voice):
        _kick_remote_warm()


preview_lock = asyncio.Lock()


@app.post("/api/preview")
async def preview(request: Request):
    """Hörprobe: fester Satz mit der eingestellten Stimme (oder {"voice": …}
    aus der Stimmenübersicht), ohne Twitch-Chat."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    if state["twitch"] is not None:
        raise HTTPException(409, "Hörprobe geht nur, solange der Chat nicht vorgelesen wird.")
    if preview_lock.locked():
        raise HTTPException(409, "Hörprobe läuft bereits.")
    async with preview_lock:
        voice = str((body or {}).get("voice") or "") or config.get("voice")
        if not is_available(voice):
            raise HTTPException(400, "Diese Stimme ist gerade nicht verfügbar.")
        try:
            await _ensure_loaded(voice)
            result = await asyncio.to_thread(
                tts.synthesize, preview_text(voice), voice, config.get("speed"), False)
        except Exception as exc:
            raise HTTPException(500, f"Hörprobe fehlgeschlagen: {exc}")
        await broadcaster.send({"type": "speak", "id": 0, "username": "Hörprobe",
                                "text": preview_text(voice)})
        _kick_remote_warm()  # Stimme ist jetzt auf der Administrativ-Instanz warm
        await audio_stream.play(result.samples)
        await broadcaster.send({"type": "done", "id": 0})
    return _status()


@app.post("/api/say")
async def say(body: dict):
    """Textbox vorlesen (höchstens 1000 Zeichen, nur ohne laufenden Chat).
    prebuffer: "direct" = sofort, 1–6 = so viele Abschnitte vorab, "all" = alles."""
    text = str(body.get("text") or "").strip()
    if not text:
        raise HTTPException(400, "Bitte einen Text eingeben.")
    if len(text) > MAX_CHARS:
        raise HTTPException(400, f"Höchstens {MAX_CHARS} Zeichen.")
    if state["twitch"] is not None:
        raise HTTPException(409, "Die Textbox geht nur, solange der Chat nicht vorgelesen wird.")
    raw = str(body.get("prebuffer") or "direct").lower()
    if raw in ("all", "kplt", "-1"):
        prebuffer = -1
    elif raw == "direct":
        prebuffer = 0
    else:
        try:
            prebuffer = max(0, min(6, int(raw)))
        except ValueError:
            raise HTTPException(400, "Ungültiger Wert für den Vorlauf.")
    voice = config.get("voice")
    if not is_available(voice):
        raise HTTPException(400, "Diese Stimme ist gerade nicht verfügbar.")
    try:
        await _ensure_loaded(voice)
    except Exception as exc:
        raise HTTPException(500, f"Stimme konnte nicht geladen werden: {exc}")
    try:
        n = await reader.start(text, prebuffer)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True, "sections": n}


@app.post("/api/say/cancel")
async def say_cancel():
    await reader.cancel()
    return {"ok": True}


# ------------------------------------------------ YouTube neu vertonen
# Gerechnet wird auf der Administrativ-Instanz (eigener Platz für diese
# Instanz, höchstens 720p und 20 Minuten, nach 12 h gelöscht). Hier wird nur
# weitergereicht – mit dem Schlüssel aus der Stimmen-Freigabe.
def _admin() -> tuple[str, dict]:
    url = (config.get("remote_url") or "").rstrip("/")
    if not url or not config.get("remote_key"):
        raise HTTPException(503, "YouTube ist noch nicht eingerichtet (keine Verbindung zur Administrativ-Instanz).")
    return url, {"Authorization": f"Bearer {config.get('remote_key')}"}


async def _admin_call(method: str, path: str, json_body: dict | None = None) -> dict:
    import httpx

    url, headers = _admin()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(30, connect=5)) as client:
            r = await client.request(method, f"{url}{path}", headers=headers, json=json_body)
    except Exception as exc:
        raise HTTPException(502, f"Administrativ-Instanz nicht erreichbar: {exc}")
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.status_code != 200:
        raise HTTPException(r.status_code if r.status_code < 500 else 502,
                            data.get("detail") or f"Administrativ-Instanz: Fehler {r.status_code}")
    return data


# ------------------------------------------------ Eigene Stimme aufnehmen
# 12 s Mikrofon -> Administrativ-Instanz legt sie als ZONOS3-Stimme an und
# gibt sie frei (taucht danach hier in der Stimmenliste auf). Löschen nur
# mit dem Löschschlüssel, den der Browser des aufnehmenden Geräts behält.
@app.post("/api/own_voice")
async def own_voice(file: UploadFile = File(...), name: str = Form(...), consent: bool = Form(False)):
    import httpx

    if not consent:
        raise HTTPException(400, "Bitte erst das Einverständnis bestätigen.")
    data = await file.read(5 * 1024 * 1024 + 1)
    if len(data) > 5 * 1024 * 1024:
        raise HTTPException(413, "Aufnahme zu groß.")
    url, headers = _admin()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(180, connect=5)) as client:
            r = await client.post(f"{url}/api/share/own_voice", headers=headers,
                                  data={"name": name, "consent": "true"},
                                  files={"file": (file.filename or "aufnahme.webm", data,
                                                  file.content_type or "application/octet-stream")})
    except Exception as exc:
        raise HTTPException(502, f"Administrativ-Instanz nicht erreichbar: {exc}")
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code != 200:
        raise HTTPException(r.status_code if r.status_code < 500 else 502,
                            body.get("detail") or f"Administrativ-Instanz: Fehler {r.status_code}")
    log.info("Eigene Stimme %s auf der Administrativ-Instanz angelegt", body.get("name"))
    return {**body, "key": remote.PREFIX + body["key"]}


@app.post("/api/own_voice/delete")
async def own_voice_delete(body: dict):
    return await _admin_call("POST", "/api/share/own_voice/delete",
                             {"name": str(body.get("name") or ""), "delete_key": str(body.get("delete_key") or "")})


@app.post("/api/youtube/prepare")
async def youtube_prepare(body: dict):
    voice = config.get("voice")
    if not is_available(voice):
        raise HTTPException(400, "Die eingestellte Stimme ist gerade nicht verfügbar.")
    spec = remote.REGISTRY.get(voice) if remote.is_remote(voice) else None
    admin_voice = spec["key"] if spec else voice
    try:
        height = min(int(body.get("height") or 720), 720)
    except (TypeError, ValueError):
        height = 720
    payload = {"url": str(body.get("url") or "").strip(), "start": body.get("start") or "",
               "end": body.get("end") or "", "height": height,
               "original_level": body.get("original_level") or 0, "voice": admin_voice}
    return await _admin_call("POST", "/api/share/youtube/prepare", payload)


@app.get("/api/youtube/job")
async def youtube_job():
    return await _admin_call("GET", "/api/share/youtube/job")


@app.post("/api/youtube/eject")
async def youtube_eject():
    return await _admin_call("POST", "/api/share/youtube/eject")


@app.get("/api/youtube/video")
async def youtube_video(request: Request):
    """Video von der Administrativ-Instanz durchreichen (mit Range -> spulen)."""
    import httpx

    url, headers = _admin()
    if request.headers.get("range"):
        headers["Range"] = request.headers["range"]
    client = httpx.AsyncClient(timeout=httpx.Timeout(60, connect=5))
    try:
        req = client.build_request("GET", f"{url}/api/share/youtube/video", headers=headers)
        r = await client.send(req, stream=True)
    except Exception as exc:
        await client.aclose()
        raise HTTPException(502, f"Administrativ-Instanz nicht erreichbar: {exc}")
    if r.status_code not in (200, 206):
        await r.aclose()
        await client.aclose()
        raise HTTPException(404 if r.status_code == 404 else 502, "Kein fertiges Video vorhanden.")
    out = {k: r.headers[k] for k in ("content-length", "content-range", "accept-ranges", "last-modified", "etag")
           if k in r.headers}
    out["Content-Disposition"] = "inline"
    out["Cache-Control"] = "no-store"

    async def body():
        try:
            async for chunk in r.aiter_raw():
                yield chunk
        finally:
            await r.aclose()
            await client.aclose()

    return StreamingResponse(body(), status_code=r.status_code, media_type="video/mp4", headers=out)


@app.post("/api/skip")
async def skip():
    speaker.skip()
    return {"ok": True}


@app.post("/api/pause")
async def pause(body: dict | None = None):
    """Vorlesen anhalten/fortsetzen. Ohne "paused" im Körper wird umgeschaltet.
    Neue Nachrichten werden weiter angenommen (Warteschlangen-Grenze gilt)."""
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
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/overlay")
async def overlay():
    """Schlanke Seite für OBS-Browserquellen: nur Anzeige und Ton, keine
    Bedienelemente. Mit ?text=0 wird auch die Textanzeige ausgeblendet."""
    return FileResponse(STATIC_DIR / "overlay.html")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
