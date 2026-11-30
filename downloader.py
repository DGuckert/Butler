import os
import re
import asyncio
import yt_dlp
from config import MUSIC_DIR, DATABASE_URL
from providers import (provider_chain, TrackRequest, TrackNotFound, ProviderUnavailable)
from providers.ytdlp import clean_artist, clean_title

_downloading = {}
_progress = {}  # youtube_id -> 0-100
_failed = {}  # youtube_id -> error message from the last failed download

def get_download_error(youtube_id: str):
    return _failed.get(youtube_id)

def clear_download_error(youtube_id: str):
    _failed.pop(youtube_id, None)

def get_download_progress(youtube_id: str) -> int:
    return _progress.get(youtube_id, 0)

_clean_artist = clean_artist
_clean_title = clean_title

def search_youtube(query: str, max_results: int = 10):
    # Use music-specific search to avoid reaction videos, covers etc
    ydl_opts = {"quiet": True, "skip_download": True, "extract_flat": True}
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        results = ydl.extract_info(f"ytsearch{max_results}:music {query}", download=False)
        entries = results.get("entries", [])
        return [
            {
                "youtube_id": e.get("id"),
                "title": _clean_title(e),
                "artist": _clean_artist(e),
                "duration": e.get("duration"),
                "thumbnail": f"https://img.youtube.com/vi/{e.get('id')}/mqdefault.jpg",
            }
            for e in entries if e.get("id")
        ]

import logging

log = logging.getLogger("downloader")


def _track_request(youtube_id: str) -> TrackRequest:
    """Whatever metadata the DB already has, so lossless providers can search by it."""
    try:
        import sqlite3
        conn = sqlite3.connect(DATABASE_URL)
        row = conn.execute(
            "SELECT title, artist, album, duration FROM songs WHERE youtube_id=?", (youtube_id,)
        ).fetchone()
        conn.close()
        if row:
            return TrackRequest(youtube_id, row[0] or "", row[1] or "", row[2] or "", row[3])
    except Exception:
        pass
    return TrackRequest(youtube_id)


def download_song(youtube_id: str) -> str:
    existing = local_file_path(youtube_id)
    if os.path.exists(existing):
        # Make sure downloaded flag is set even for already-existing files
        _mark_downloaded(youtube_id, None)
        return existing
    if is_library_song(youtube_id):
        raise LibraryFileMissingError(f"Library file for {youtube_id} is missing; Butler never downloads over a library track")

    from settings import get_setting
    req = _track_request(youtube_id)
    progress = lambda p: _progress.__setitem__(youtube_id, p)

    # Walk the provider chain (default: tidal -> ytdlp). A lossless provider
    # that is unavailable, has no match, or errors out is never fatal: we
    # fall through to the next one, ending at high-bitrate yt-dlp.
    _failed.pop(youtube_id, None)
    last_error = None
    skipped = []
    for provider in provider_chain(get_setting("download_provider_order")):
        if provider.name == "local":
            continue
        if not provider.available():
            skipped.append(provider.name)
            continue
        try:
            result = provider.download(req, MUSIC_DIR, progress)
        except (TrackNotFound, ProviderUnavailable) as e:
            log.info("%s skipped for %s: %s", provider.name, youtube_id, e)
            last_error = e
            continue
        except Exception as e:
            log.warning("%s failed for %s, trying next provider: %s", provider.name, youtube_id, e)
            last_error = e
            continue
        log.info("Downloaded %s via %s (%s)", youtube_id, provider.name, result.ext)
        _mark_downloaded(youtube_id, result.duration, result.artist, result.title,
                         file_ext=result.ext, path=result.path, album=result.album,
                         provider=result.provider)
        return result.path

    if last_error is None:
        if "tidal" in skipped:
            last_error = RuntimeError("Tidal isn't linked. Link it, or change Download source, in Family / Admin.")
        else:
            last_error = RuntimeError("No download source is enabled. Check Download source in Family / Admin.")
    elif isinstance(last_error, TrackNotFound):
        last_error = RuntimeError(f"Not available as lossless: {last_error}. Change Download source in Family / Admin to allow a YouTube fallback.")
    log.error("All providers failed for %s: %s", youtube_id, last_error)
    _failed[youtube_id] = str(last_error)
    raise last_error


def _mark_downloaded(youtube_id: str, duration, artist=None, title=None, file_ext=None,
                     path=None, album=None, provider=None):
    try:
        import sqlite3
        conn = sqlite3.connect(DATABASE_URL)
        sets, params = ["downloaded=1"], []
        if duration:
            sets.append("duration=?"); params.append(int(duration))
        if artist and title:
            sets.append("artist=?"); params.append(artist)
            sets.append("title=?"); params.append(title)
        if album:
            sets.append("album=?"); params.append(album)
        if file_ext:
            sets.append("file_ext=?"); params.append(file_ext)
        if provider:
            sets.append("source_provider=?"); params.append(provider)
        if path:
            from audio_quality import probe
            q = probe(path)
            if q:
                sets += ["audio_codec=?", "bit_depth=?", "sample_rate=?", "bitrate=?"]
                params += [q["codec"], q["bit_depth"], q["sample_rate"], q["bitrate"]]
        params.append(youtube_id)
        conn.execute(f"UPDATE songs SET {', '.join(sets)} WHERE youtube_id=?", params)
        conn.commit()
        conn.close()
    except Exception:
        pass


def get_quality(youtube_id: str):
    """Quality dict for a local song (see audio_quality.build) plus `source`
    and `size`, or None. Probes the file on first request for songs that
    predate quality tracking, and caches the result."""
    import sqlite3
    from audio_quality import build, probe
    try:
        conn = sqlite3.connect(DATABASE_URL)
        row = conn.execute(
            "SELECT audio_codec, bit_depth, sample_rate, bitrate, source_provider, library_path "
            "FROM songs WHERE youtube_id=?", (youtube_id,)).fetchone()
        conn.close()
    except Exception:
        return None
    path = local_file_path(youtube_id)
    if not os.path.exists(path):
        return None
    if row and row[0]:
        info = build(row[0], row[1], row[2], row[3])
    else:
        q = probe(path)
        if not q:
            return None
        try:
            conn = sqlite3.connect(DATABASE_URL)
            conn.execute("UPDATE songs SET audio_codec=?, bit_depth=?, sample_rate=?, bitrate=? WHERE youtube_id=?",
                         (q["codec"], q["bit_depth"], q["sample_rate"], q["bitrate"], youtube_id))
            conn.commit(); conn.close()
        except Exception:
            pass
        info = build(q["codec"], q["bit_depth"], q["sample_rate"], q["bitrate"])
    provider = row[4] if row else None
    if provider == "tidal": source = "Tidal"
    elif provider == "ytdlp": source = "YouTube"
    elif row and row[5]: source = "Library"
    elif youtube_id.startswith(("local_", "lib_")): source = "Upload"
    else: source = "YouTube"
    info["source"] = source
    try:
        info["size"] = os.path.getsize(path)
    except OSError:
        info["size"] = None
    return info


def _song_location(youtube_id: str):
    """(file_ext, library_path) for a song, from the DB."""
    try:
        import sqlite3
        conn = sqlite3.connect(DATABASE_URL)
        row = conn.execute("SELECT file_ext, library_path FROM songs WHERE youtube_id=?", (youtube_id,)).fetchone()
        conn.close()
        if row:
            return row[0] or "mp3", row[1]
    except Exception:
        pass
    return "mp3", None


def _known_file_ext(youtube_id: str) -> str:
    """The extension a song was actually saved with, so callers don't have
    to guess/hardcode .mp3 -- lossless downloads can be .opus, .m4a, etc."""
    return _song_location(youtube_id)[0]


def is_library_song(youtube_id: str) -> bool:
    """True for tracks indexed in place from LIBRARY_DIR (see library.py).
    Those are read-only: never downloaded, never deleted by Butler."""
    return _song_location(youtube_id)[1] is not None


class LibraryFileMissingError(FileNotFoundError):
    """A library track's source file isn't there (moved, deleted, or the
    share is unmounted). Butler never tries to re-download these."""


def local_file_path(youtube_id: str) -> str:
    """Resolves a song's actual on-disk path regardless of format -- checks
    the known extension first, then falls back to scanning MUSIC_DIR for
    any file matching {youtube_id}.* in case the DB record is stale."""
    ext, library_path = _song_location(youtube_id)
    if library_path is not None:
        import library
        # Streamed straight from where it lives; no MUSIC_DIR fallback scan.
        return library.resolve(library_path) or os.path.join(MUSIC_DIR, f"{youtube_id}.{ext}")
    path = os.path.join(MUSIC_DIR, f"{youtube_id}.{ext}")
    if os.path.exists(path):
        return path
    for f in os.listdir(MUSIC_DIR):
        if f.startswith(f"{youtube_id}.") and not f.endswith(".part") and ".download." not in f:
            return os.path.join(MUSIC_DIR, f)
    return path  # doesn't exist yet -- caller's existence check will catch that

class DownloadsDisabledError(RuntimeError):
    """Raised by ensure_downloaded when the admin has turned off automatic
    yt-dlp downloads and the requested song isn't already local. Callers
    that await this directly (like the Subsonic stream handler) can catch
    it specifically to return a clean, honest error instead of a generic
    500; fire-and-forget callers (asyncio.create_task) just let it fail
    quietly, same as any other download failure they don't currently
    handle."""
    pass


async def ensure_downloaded(youtube_id: str) -> str:
    existing = local_file_path(youtube_id)
    if os.path.exists(existing):
        _mark_downloaded(youtube_id, None)
        return existing
    if is_library_song(youtube_id):
        raise LibraryFileMissingError(f"Library file for {youtube_id} is missing; Butler never downloads over a library track")

    from settings import get_bool_setting
    if not get_bool_setting("ytdlp_downloads_enabled"):
        raise DownloadsDisabledError(
            "Automatic downloads are disabled by the server admin, and this song isn't downloaded yet."
        )

    if youtube_id in _downloading:
        while youtube_id in _downloading:
            await asyncio.sleep(0.5)
        return local_file_path(youtube_id)
    _downloading[youtube_id] = True
    try:
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(None, download_song, youtube_id)
    except Exception as e:
        _downloading.pop(youtube_id, None)
        raise e
    finally:
        _downloading.pop(youtube_id, None)
    return result

def is_downloading(youtube_id: str) -> bool:
    return youtube_id in _downloading


def pick_best_match(candidates: list, expected_duration=None, tolerance: int = 2):
    """Pick the best YouTube search result for a song we already know the
    real duration of (from Spotify, iTunes, or our local metadata catalog).

    YouTube search for "<title> <artist>" often surfaces extended mixes,
    live versions, full-album uploads, or a completely different song that
    happens to share a title -- any of which throws off both playback
    length and (critically) synced lyric timing, since lyrics are timed
    against the *real* track. Comparing candidate durations against a known
    expected duration and preferring the closest one catches most of these.

    Returns (best_candidate, matched) where matched is True if the best
    candidate's duration is within `tolerance` seconds of expected_duration.
    With no expected_duration (nothing to compare against), just returns
    the top search result as before.
    """
    if not candidates:
        return None, False
    if not expected_duration:
        return candidates[0], False

    scored = [
        (abs((c.get("duration") or 0) - expected_duration), c)
        for c in candidates if c.get("duration")
    ]
    if not scored:
        return candidates[0], False

    scored.sort(key=lambda x: x[0])
    best_diff, best = scored[0]
    return best, best_diff <= tolerance
