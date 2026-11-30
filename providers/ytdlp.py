"""yt-dlp provider: YouTube audio, always available, never truly lossless."""
from __future__ import annotations

import logging
import os
import re
import time

import yt_dlp

from .base import DownloadResult, Provider, ProgressFn, TrackRequest

log = logging.getLogger("downloader")

_MAX_ATTEMPTS = 3


def clean_artist(entry: dict) -> str:
    raw = entry.get("artist") or entry.get("creator") or entry.get("uploader") or ""
    for suffix in [" - Topic", "VEVO", " Official", " official", " Music", " Records",
                   " and Nuclear Blast Records", " Nuclear Blast", "Nuclear Blast Records",
                   " TV", " YouTube", " Channel"]:
        raw = raw.replace(suffix, "")
    return raw.strip() or entry.get("uploader", "")


def clean_title(entry: dict) -> str:
    title = entry.get("title") or ""
    title = re.sub(r'\s*[\(\[](Official\s*(Video|Audio|Music\s*Video|Lyric\s*Video)?|Lyrics?|HD|HQ|4K|Remastered.*?|Live.*?|Audio.*?)[\)\]]', '', title, flags=re.IGNORECASE)
    title = re.sub(r'\s*[–—]\s*[A-Z][^–—]{2,}$', '', title)
    return title.strip()


class YtDlpProvider(Provider):
    name = "ytdlp"
    lossless = False

    def download(self, req: TrackRequest, dest_dir: str, progress: ProgressFn) -> DownloadResult:
        last_error = None
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            try:
                return self._attempt(req, dest_dir, progress)
            except Exception as e:
                last_error = e
                log.warning("yt-dlp attempt %d/%d failed for %s: %s", attempt, _MAX_ATTEMPTS, req.youtube_id, e)
                if attempt < _MAX_ATTEMPTS:
                    # most failures are transient network/rate-limit blips
                    time.sleep(2 * attempt)
        raise last_error

    def _attempt(self, req: TrackRequest, dest_dir: str, progress: ProgressFn) -> DownloadResult:
        from settings import get_bool_setting
        keep_original = get_bool_setting("lossless_downloads")
        youtube_id = req.youtube_id

        # Download under a temp name and rename once complete so the final
        # path is atomic: the stream endpoint never sees a half-written file.
        tmp_id = f"{youtube_id}.download"

        def hook(d):
            if d.get("status") == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                done = d.get("downloaded_bytes") or 0
                if total > 0:
                    progress(int((done / total) * 90))
            elif d.get("status") == "finished":
                progress(95)

        ydl_opts = {
            "quiet": True,
            "format": "bestaudio/best",
            "outtmpl": os.path.join(dest_dir, f"{tmp_id}.%(ext)s"),
            "progress_hooks": [hook],
            "retries": 5,
            "fragment_retries": 5,
            "extractor_retries": 3,
            "socket_timeout": 30,
        }
        if not keep_original:
            ydl_opts["postprocessors"] = [
                {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "320"}
            ]
        # else: keep whatever YouTube serves as best audio (opus/m4a), no re-encode.

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(f"https://www.youtube.com/watch?v={youtube_id}", download=True)
                duration = info.get("duration")
                artist = clean_artist(info)
                title = clean_title(info)

            produced = [f for f in os.listdir(dest_dir) if f.startswith(f"{tmp_id}.")]
            if not produced:
                raise RuntimeError(f"yt-dlp reported success but no output file for {tmp_id} exists")
            ext = produced[0].rsplit(".", 1)[-1]
            final = os.path.join(dest_dir, f"{youtube_id}.{ext}")
            os.replace(os.path.join(dest_dir, produced[0]), final)
        finally:
            for f in os.listdir(dest_dir):
                if f.startswith(f"{tmp_id}."):
                    try:
                        os.remove(os.path.join(dest_dir, f))
                    except OSError:
                        pass

        return DownloadResult(path=final, provider=self.name, duration=duration, artist=artist, title=title)
