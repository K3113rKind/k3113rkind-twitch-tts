"""Sterne-Bewertung der Stimmen (1–5), abgeglichen zwischen Admin- und
Freunde-Instanz. Gleiche Datei in beiden Zweigen.

Jeder Browser bewertet unter einer eigenen, zufälligen Kennung (rater).
Jede Instanz speichert nur die Bewertungen ihrer eigenen Besucher ("own")
und hält eine Kopie der Gegenseite ("peer"). Angezeigt wird der
Durchschnitt aus beiden. Abgleich: nach jeder Bewertung wird die eigene
Liste zur Gegenseite geschickt, außerdem holt jede Seite regelmäßig die
der anderen (falls sie zwischendurch nicht erreichbar war).

Schlüssel: der Stimmen-Schlüssel der Admin-Instanz – auf der Freunde-
Instanz ohne das Präfix "remote-" der freigegebenen Stimmen.
Gespeichert in config/ratings.json (nicht in config.json: ändert sich oft).
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

RATER = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
KEY = re.compile(r"^[A-Za-z0-9_.:-]{1,120}$")
SYNC_INTERVAL_S = 600


def canon(voice_key: str) -> str:
    return str(voice_key).removeprefix("remote-")


def _clean(data) -> dict[str, dict[str, int]]:
    """Fremde Daten prüfen: {Stimme: {Kennung: 1..5}}."""
    out: dict[str, dict[str, int]] = {}
    if not isinstance(data, dict):
        return out
    for key, raters in data.items():
        if not KEY.match(str(key)) or not isinstance(raters, dict):
            continue
        good = {str(r): int(s) for r, s in raters.items()
                if RATER.match(str(r)) and isinstance(s, (int, float)) and 1 <= int(s) <= 5}
        if good:
            out[str(key)] = good
    return out


class Ratings:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self.own: dict[str, dict[str, int]] = {}
        self.peer: dict[str, dict[str, int]] = {}
        self.peer_at = 0.0
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.own, self.peer = _clean(data.get("own")), _clean(data.get("peer"))
            self.peer_at = float(data.get("peer_at") or 0)
        except FileNotFoundError:
            pass
        except Exception as exc:
            log.warning("Bewertungen nicht lesbar (%s) – beginne leer", exc)

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"own": self.own, "peer": self.peer, "peer_at": self.peer_at}),
                       encoding="utf-8")
        os.replace(tmp, self.path)

    def rate(self, voice_key: str, rater: str, stars: int) -> None:
        """stars 1–5 setzen, 0 = eigene Bewertung entfernen."""
        key = canon(voice_key)
        if not KEY.match(key) or not RATER.match(rater):
            raise ValueError("Ungültige Stimme oder Kennung")
        stars = int(stars)
        if not 0 <= stars <= 5:
            raise ValueError("Sterne 0–5")
        with self._lock:
            raters = self.own.setdefault(key, {})
            if stars:
                raters[rater] = stars
            else:
                raters.pop(rater, None)
                if not raters:
                    self.own.pop(key, None)
            self._save()

    def set_peer(self, data) -> None:
        with self._lock:
            self.peer = _clean(data)
            self.peer_at = time.time()
            self._save()

    def summary(self, voice_key: str, rater: str | None = None) -> dict:
        key = canon(voice_key)
        with self._lock:
            allr = {**self.peer.get(key, {}), **self.own.get(key, {})}
        n = len(allr)
        return {"avg": round(sum(allr.values()) / n, 2) if n else 0, "count": n,
                "mine": allr.get(rater, 0) if rater else 0}


# ---------------------------------------------------------------- Abgleich
async def push(store: Ratings, peer) -> None:
    """Eigene Bewertungen zur Gegenseite schicken. peer() -> (url, headers) oder None."""
    import httpx

    target = peer()
    if not target:
        return
    url, headers = target
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10, connect=5)) as client:
            r = await client.post(url, headers=headers, json={"ratings": store.own})
        if r.status_code != 200:
            log.info("Bewertungen nicht übertragen: Gegenseite antwortet %s", r.status_code)
    except Exception as exc:
        log.info("Bewertungen nicht übertragen: %s", exc)


async def pull(store: Ratings, peer) -> None:
    import httpx

    target = peer()
    if not target:
        return
    url, headers = target
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10, connect=5)) as client:
            r = await client.get(url, headers=headers)
        if r.status_code == 200:
            store.set_peer(r.json().get("ratings"))
    except Exception as exc:
        log.debug("Bewertungen der Gegenseite nicht abrufbar: %s", exc)


async def sync_loop(store: Ratings, peer) -> None:
    import asyncio

    await asyncio.sleep(20)
    while True:
        await pull(store, peer)
        await push(store, peer)
        await asyncio.sleep(SYNC_INTERVAL_S)
