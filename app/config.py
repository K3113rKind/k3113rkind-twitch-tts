"""Persistente Konfiguration in einer gemounteten Datei.

Wird beim Start geladen und bei jeder Änderung in der GUI sofort
gespeichert (atomar per Temp-Datei + rename), überlebt also
Container-Updates.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import tempfile
import threading
from pathlib import Path
from typing import Any

from .remote import is_remote
from .voices import DEFAULT_VOICE, VOICES

log = logging.getLogger(__name__)

DEFAULTS: dict[str, Any] = {
    "channel": "",
    "voice": DEFAULT_VOICE,
    "volume": 1.0,          # 0.0-2.0, als Gain im Audio-Stream angewandt
    "speed": 1.0,           # Kokoro-Speed-Parameter
    "read_username": True,  # Namen vor der Nachricht vorlesen
    # Wie der Name angekündigt wird: "doppelpunkt" -> "Peter: hallo",
    # "sagt" -> "Peter sagt hallo" (bei englischen Stimmen "says").
    "username_style": "doppelpunkt",
    "read_emotes": False,   # Emote-Codes mitlesen statt entfernen
    "read_mentions": True,  # Nachrichten mit @Erwähnung vorlesen
    "read_smileys": True,   # Text-Smileys und Emojis mitlesen
    # Regelmäßiger kurzer Impuls, damit Lautsprecher/Bluetooth-Boxen bei
    # längerer Stille nicht in den Standby gehen.
    "keep_speakers_awake": True,
    # alle Stimmen auf einheitliche Lautstärke bringen (app/loudness.py)
    "loudness_norm": True,
    # Stimmen-Wechsel im Chat: jeder Name bekommt fest eine Stimme aus voice_pool
    "voice_pool": [],
    "voice_pool_chat": False,
    # Pegel des durchgehenden Hintergrundtons. Zweck: Der Browser stuft den
    # Tab dann als tonausgebend ein und drosselt ihn im Hintergrund nicht.
    # Die nötige Stärke ist je nach Browser verschieden, deshalb einstellbar.
    "keepalive_level": 0.003,
    # Freigegebene Stimmen der Administrativ-Instanz – nicht über die GUI
    # änderbar, nur per /api/remote/sync (siehe remote.py). remote_key wird
    # beim ersten Start erzeugt und dort in "Stimmen verwalten" eingetragen.
    # eigene Kommentare je Stimme, stehen in Klammern hinter dem Namen
    "voice_comments": {},
    "remote_key": "",
    "remote_url": "",
    "remote_voices": [],
    "cooldown_seconds": 10, # Mindestabstand zwischen zwei Nachrichten je User
    "queue_limit": 10,      # max. wartende Nachrichten; ältere werden verworfen
    "bot_blocklist": [
        "nightbot",
        "streamelements",
        "streamlabs",
        "moobot",
        "fossabot",
    ],
}


INTERNAL_KEYS = ("remote_key", "remote_url", "remote_voices")


class ConfigStore:
    def __init__(self, path: str | None = None) -> None:
        self.path = Path(path or os.environ.get("CONFIG_PATH", "/config/config.json"))
        self._lock = threading.Lock()
        self._data: dict[str, Any] = dict(DEFAULTS)
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as fh:
                loaded = json.load(fh)
            self._data = {**DEFAULTS, **{k: v for k, v in loaded.items() if k in DEFAULTS}}
            log.info("Konfiguration geladen: %s", self.path)
            if not self._data.get("remote_key"):
                self._data["remote_key"] = secrets.token_urlsafe(24)
                self.save()
        except FileNotFoundError:
            log.info("Keine Konfiguration gefunden, schreibe Defaults nach %s", self.path)
            self._data["remote_key"] = secrets.token_urlsafe(24)
            self.save()
        except (json.JSONDecodeError, OSError) as exc:
            log.error("Konfiguration unlesbar (%s) – nutze Defaults", exc)

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(self._data, fh, indent=2, ensure_ascii=False)
                os.replace(tmp, self.path)
            except OSError:
                try:
                    os.unlink(tmp)
                finally:
                    raise

    def get(self, key: str) -> Any:
        return self._data[key]

    def as_dict(self) -> dict[str, Any]:
        return dict(self._data)

    def set_internal(self, changes: dict[str, Any]) -> None:
        """Werte setzen, die die GUI nicht ändern darf (bereits geprüft)."""
        self._data.update({k: v for k, v in changes.items() if k in DEFAULTS})
        self.save()

    def update(self, changes: dict[str, Any]) -> dict[str, Any]:
        cleaned: dict[str, Any] = {}
        for key, value in changes.items():
            if key not in DEFAULTS:
                continue
            if key in ("cooldown_seconds", "queue_limit"):
                value = max(0, int(value))
                if key == "queue_limit":
                    value = max(1, value)
            elif key == "keepalive_level":
                value = min(max(float(value), 0.0), 0.05)
            elif key in ("volume", "speed"):
                value = min(max(float(value), 0.0), 3.0)
            elif key in ("read_username", "read_emotes", "read_mentions", "read_smileys",
                         "keep_speakers_awake", "loudness_norm", "voice_pool_chat"):
                value = bool(value)
            elif key == "voice_comments":
                if not isinstance(value, dict):
                    continue
                value = {str(k): str(v).strip()[:60] for k, v in value.items() if str(v).strip()}
            elif key == "voice_pool":
                if not isinstance(value, list):
                    continue
                value = [str(v) for v in value if str(v) in VOICES or is_remote(str(v))][:12]
            elif key == "bot_blocklist":
                value = sorted({str(v).strip().lower() for v in value if str(v).strip()})
            elif key == "channel":
                value = str(value).strip().lstrip("#").lower()
            elif key == "username_style":
                value = str(value).strip()
                if value not in ("doppelpunkt", "sagt"):
                    continue
            elif key == "voice":
                value = str(value).strip()
                if value not in VOICES and not is_remote(value):
                    continue  # unbekannte Stimme ignorieren
            elif key in INTERNAL_KEYS:
                continue  # nur über set_internal()
            else:
                value = str(value).strip()
            cleaned[key] = value
        self._data.update(cleaned)
        self.save()
        return self.as_dict()
