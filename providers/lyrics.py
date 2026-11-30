"""Lyrics for embedding: fetch from lrclib, embed in the audio file's tags and
write a sidecar .lrc next to it."""
from __future__ import annotations

import logging
import os
from typing import Optional

import requests

log = logging.getLogger("downloader")


def fetch(title: str, artist: str, duration: Optional[int], tolerance: int = 3) -> Optional[dict]:
    """Return {"plain", "synced"} from lrclib, or None. Rejects results whose
    duration is off, since lyrics are timed against one specific version."""
    if not title or not artist:
        return None
    try:
        r = requests.get(
            "https://lrclib.net/api/get",
            params={"track_name": title, "artist_name": artist,
                    **({"duration": int(duration)} if duration else {})},
            headers={"User-Agent": "Butler (self-hosted music server)"},
            timeout=10,
        )
        if r.status_code != 200:
            return None
        d = r.json()
        if duration and d.get("duration") and abs(d["duration"] - duration) > tolerance:
            return None
        plain, synced = d.get("plainLyrics") or "", d.get("syncedLyrics") or ""
        if not plain and not synced:
            return None
        return {"plain": plain, "synced": synced}
    except Exception as e:
        log.debug("lrclib lookup failed for %s - %s: %s", artist, title, e)
        return None


def write_sidecar(audio_path: str, synced: str) -> None:
    base = os.path.splitext(audio_path)[0]
    with open(base + ".lrc", "w", encoding="utf-8") as f:
        f.write(synced)
