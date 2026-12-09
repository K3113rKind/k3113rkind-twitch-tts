"""Feste Stimmen-Liste – die einzige Stelle, an der Modelldateien vorkommen.

Bewusst hartkodiert: Diese Version soll ohne Modell-, Engine- oder
Download-Auswahl auskommen. Der Nutzer sieht nur Klarnamen ("Victoria"),
nie Dateinamen oder Backbone-Begriffe.

Kokoro-Namenskonvention beim Voicepack: erster Buchstabe = Sprache
(d = Deutsch, a = American English), zweiter = Geschlecht. Der Sprachcode
muss zum Backbone passen – deutsche Stimmen laufen auf den kikiri-
Fine-Tunes, englische auf dem offiziellen Kokoro-82M.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from . import remote

# Reihenfolge = Reihenfolge im Dropdown.
VOICES: dict[str, dict] = {
    "victoria": {
        "label": "Victoria – Deutsch, weiblich",
        "backbone": "kikiri_german_victoria_ep10",
        "voicepack": "df_victoria",
        "lang": "d",
    },
    "martin": {
        "label": "Martin – Deutsch, männlich",
        "backbone": "kikiri_german_martin_ep10",
        "voicepack": "dm_martin",
        "lang": "d",
    },
    "heart": {
        "label": "Heart – Englisch, weiblich",
        "backbone": "kokoro-v1_0",
        "voicepack": "af_heart",
        "lang": "a",
    },
    "michael": {
        "label": "Michael – Englisch, männlich",
        "backbone": "kokoro-v1_0",
        "voicepack": "am_michael",
        "lang": "a",
    },
}

DEFAULT_VOICE = "victoria"


def models_dir() -> Path:
    return Path(os.environ.get("MODELS_DIR", "/models"))


def backbone_path(voice_key: str) -> Path:
    return models_dir() / "backbone" / f"{VOICES[voice_key]['backbone']}.pth"


def voicepack_path(voice_key: str) -> Path:
    return models_dir() / "voices" / f"{VOICES[voice_key]['voicepack']}.pt"


def config_path() -> Path:
    return models_dir() / "backbone" / "config.json"


def is_available(voice_key: str) -> bool:
    """Alle Dateien vorhanden, die diese Stimme braucht?
    Freigegebene Stimmen: von der Administrativ-Instanz übertragen?"""
    if remote.is_remote(voice_key):
        return bool(remote.REGISTRY and remote.REGISTRY.get(voice_key))
    if voice_key not in VOICES:
        return False
    return (
        backbone_path(voice_key).is_file()
        and voicepack_path(voice_key).is_file()
        and config_path().is_file()
    )


def lang_of(voice_key: str) -> str:
    """Sprachcode ("d" = Deutsch) – entscheidet "sagt" oder "says"."""
    if remote.is_remote(voice_key):
        return remote.REGISTRY.lang(voice_key) if remote.REGISTRY else "d"
    return VOICES.get(voice_key, VOICES[DEFAULT_VOICE])["lang"]


# Eigene Kommentare je Stimme (Config "voice_comments"), von main.py gesetzt
COMMENTS = lambda: {}  # noqa: E731

# Alte Zusätze aus Namen der Administrativ-Instanz (bis zur nächsten Freigabe)
_OLD_TAGS = re.compile(r" \((?:Test|Test, langsam)\)|, Test(?=\)|$)|(?<=Katalogstimme), Test")


def available_voices() -> list[dict]:
    """Nur Stimmen, deren Dateien tatsächlich da sind (für das Dropdown),
    danach die freigegebenen Stimmen der Administrativ-Instanz. label mit
    Kommentar in Klammern, name ohne."""
    local = [
        {"key": key, "label": data["label"], "local": True}
        for key, data in VOICES.items()
        if is_available(key)
    ]
    notes = COMMENTS() or {}
    out = []
    for v in local + (remote.REGISTRY.voices() if remote.REGISTRY else []):
        name = _OLD_TAGS.sub("", v["label"])
        note = notes.get(v["key"])
        out.append({**v, "name": name, "label": f"{name} ({note})" if note else name})
    return out


# Fester Satz für den Knopf "Hörprobe" – je nach Sprache der Stimme
PREVIEW_TEXT = {
    "d": "Hallo! Das ist eine Hörprobe. So klinge ich, wenn ich euren Chat vorlese.",
    "en": "Hi there! This is a voice preview. This is how I sound when I read your chat.",
}


def preview_text(voice_key: str) -> str:
    return PREVIEW_TEXT["d"] if lang_of(voice_key) == "d" else PREVIEW_TEXT["en"]


def pool_voices(cfg: dict) -> list[str]:
    """Stimmen-Wechsel im Chat: die ausgewählten Stimmen, die es gibt – lokale
    und von der Administrativen Instanz freigegebene."""
    return [v for v in cfg.get("voice_pool") or [] if is_available(v)]
