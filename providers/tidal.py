"""Tidal provider: lossless / hi-res FLAC via the optional `tidalapi` package.

Needs a Tidal account. The admin links it once (POST /admin/tidal/login); the
OAuth session is stored in the server_settings table under `tidal_session`.
If tidalapi isn't installed or no session is linked, available() is False and
downloader.py silently falls through to the next provider (yt-dlp).
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime
from typing import Optional

import requests

from . import lyrics as lyrics_mod
from .base import (DownloadResult, Provider, ProgressFn, ProviderUnavailable,
                   TrackNotFound, TrackRequest)

log = logging.getLogger("downloader")

SESSION_KEY = "tidal_session"
_DURATION_TOLERANCE = 3  # seconds


def _norm(s: str) -> str:
    s = re.sub(r"[\(\[].*?[\)\]]", "", (s or "").lower())
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def load_session():
    """A logged-in tidalapi.Session, or None."""
    try:
        import tidalapi
    except ImportError:
        return None
    from settings import get_setting
    raw = get_setting(SESSION_KEY)
    if not raw:
        return None
    try:
        data = json.loads(raw)
        session = tidalapi.Session()
        expiry = datetime.fromisoformat(data["expiry_time"]) if data.get("expiry_time") else None
        ok = session.load_oauth_session(
            data["token_type"], data["access_token"], data.get("refresh_token"), expiry
        )
        if not ok or not session.check_login():
            return None
        save_session(session)  # persist a refreshed token if tidalapi rotated it
        return session
    except Exception as e:
        log.warning("Tidal session load failed: %s", e)
        return None


def save_session(session) -> None:
    from settings import set_setting
    set_setting(SESSION_KEY, json.dumps({
        "token_type": session.token_type,
        "access_token": session.access_token,
        "refresh_token": session.refresh_token,
        "expiry_time": session.expiry_time.isoformat() if session.expiry_time else None,
    }))


class TidalProvider(Provider):
    name = "tidal"
    lossless = True

    def available(self) -> bool:
        try:
            import tidalapi  # noqa: F401
        except ImportError:
            return False
        from settings import get_setting
        return bool(get_setting(SESSION_KEY))

    def download(self, req: TrackRequest, dest_dir: str, progress: ProgressFn) -> DownloadResult:
        import tidalapi
        session = load_session()
        if session is None:
            raise ProviderUnavailable("Tidal isn't linked (or the session expired)")
        try:
            session.audio_quality = tidalapi.Quality.hi_res_lossless
        except AttributeError:  # older tidalapi
            session.audio_quality = tidalapi.Quality.lossless

        track = self._find(session, req)
        progress(10)

        tmp = os.path.join(dest_dir, f"{req.youtube_id}.download.flac")
        try:
            self._fetch_stream(track, tmp, progress)
            # Reject anything that isn't actually FLAC (e.g. a lossy fallback
            # stream when the account tier lacks lossless) -- let ytdlp take it.
            from audio_quality import probe
            q = probe(tmp)
            if not q or q["codec"] != "FLAC":
                raise TrackNotFound("Tidal returned a non-lossless stream")
            progress(92)

            artist = track.artist.name if track.artist else req.artist
            album = track.album.name if track.album else req.album
            title = track.full_name if hasattr(track, "full_name") else track.name
            self._tag(tmp, track, title, artist, album)
            lyr = lyrics_mod.fetch(track.name, artist, track.duration)
            if lyr:
                self._embed_lyrics(tmp, lyr)

            final = os.path.join(dest_dir, f"{req.youtube_id}.flac")
            os.replace(tmp, final)
            if lyr and lyr["synced"]:
                lyrics_mod.write_sidecar(final, lyr["synced"])
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass

        return DownloadResult(path=final, provider=self.name, duration=track.duration,
                              artist=artist, title=title, album=album,
                              extra={"lyrics": bool(lyr)})

    # -- helpers ---------------------------------------------------------

    def _find(self, session, req: TrackRequest):
        if not req.title:
            raise TrackNotFound("No title to search Tidal with")
        import tidalapi
        res = session.search(f"{req.artist} {req.title}".strip(), models=[tidalapi.media.Track], limit=10)
        want_title, want_artist = _norm(req.title), _norm(req.artist)
        best, best_diff = None, None
        for t in res.get("tracks", []):
            if want_artist and want_artist not in _norm(t.artist.name if t.artist else ""):
                continue
            if _norm(t.name) != want_title and want_title not in _norm(t.name):
                continue
            diff = abs((t.duration or 0) - req.duration) if req.duration else 0
            if req.duration and diff > _DURATION_TOLERANCE:
                continue
            if best is None or diff < best_diff:
                best, best_diff = t, diff
        if best is None:
            raise TrackNotFound(f"No Tidal match for {req.artist} - {req.title}")
        return best

    def _fetch_stream(self, track, out_path: str, progress: ProgressFn) -> None:
        stream = track.get_stream()
        manifest = stream.get_stream_manifest()
        if getattr(stream, "is_mpd", False) or getattr(manifest, "is_MPD", False):
            self._fetch_dash(stream, out_path)
            return
        urls = manifest.get_urls()
        urls = [urls] if isinstance(urls, str) else list(urls)
        written = 0
        total = None
        with open(out_path, "wb") as out:
            for u in urls:
                with requests.get(u, stream=True, timeout=30) as r:
                    r.raise_for_status()
                    if total is None and len(urls) == 1:
                        total = int(r.headers.get("content-length") or 0) or None
                    for chunk in r.iter_content(chunk_size=256 * 1024):
                        out.write(chunk)
                        written += len(chunk)
                        if total:
                            progress(10 + int(written / total * 80))
        # A non-FLAC container (e.g. an MP4 with FLAC inside) needs remuxing.
        if not self._is_flac_container(out_path):
            self._remux(out_path)

    @staticmethod
    def _is_flac_container(path: str) -> bool:
        with open(path, "rb") as f:
            return f.read(4) == b"fLaC"

    @staticmethod
    def _remux(path: str) -> None:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise ProviderUnavailable("ffmpeg is required to remux Tidal streams")
        remuxed = path + ".remux.flac"
        subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-i", path, "-vn", "-c:a", "copy", remuxed],
                       check=True, timeout=300)
        os.replace(remuxed, path)

    def _fetch_dash(self, stream, out_path: str) -> None:
        """Hi-res streams come as a DASH manifest; ffmpeg stitches the segments."""
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise ProviderUnavailable("ffmpeg is required for Tidal hi-res (DASH) streams")
        with tempfile.TemporaryDirectory() as td:
            mpd = os.path.join(td, "manifest.mpd")
            with open(mpd, "w", encoding="utf-8") as f:
                f.write(stream.get_manifest_data())
            subprocess.run(
                [ffmpeg, "-y", "-loglevel", "error",
                 "-protocol_whitelist", "file,https,tls,tcp,crypto,data",
                 "-i", mpd, "-vn", "-c:a", "copy", "-f", "flac", out_path],
                check=True, timeout=600)

    def _tag(self, path: str, track, title: str, artist: str, album: str) -> None:
        from mutagen.flac import FLAC, Picture
        f = FLAC(path)
        f["title"] = title
        f["artist"] = artist
        if album:
            f["album"] = album
        album_obj = getattr(track, "album", None)
        album_artist = getattr(getattr(album_obj, "artist", None), "name", None)
        if album_artist:
            f["albumartist"] = album_artist
        if getattr(track, "track_num", None):
            f["tracknumber"] = str(track.track_num)
        if getattr(track, "volume_num", None):
            f["discnumber"] = str(track.volume_num)
        if getattr(track, "isrc", None):
            f["isrc"] = track.isrc
        year = getattr(album_obj, "year", None)
        if year:
            f["date"] = str(year)
        cover = self._cover(album_obj)
        if cover:
            pic = Picture()
            pic.type, pic.mime, pic.data = 3, "image/jpeg", cover
            f.clear_pictures()
            f.add_picture(pic)
        f.save()

    @staticmethod
    def _cover(album_obj) -> Optional[bytes]:
        try:
            url = album_obj.image(1280)
            r = requests.get(url, timeout=15)
            if r.status_code == 200 and r.content:
                return r.content
        except Exception as e:
            log.debug("Tidal cover fetch failed: %s", e)
        return None

    @staticmethod
    def _embed_lyrics(path: str, lyr: dict) -> None:
        from mutagen.flac import FLAC
        f = FLAC(path)
        # Synced (LRC) preferred; players that only understand plain text
        # still show it as lines with timestamps, which beats nothing.
        f["lyrics"] = lyr["synced"] or lyr["plain"]
        if lyr["synced"] and lyr["plain"]:
            f["unsyncedlyrics"] = lyr["plain"]
        f.save()
