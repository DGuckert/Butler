"""Provider interface for Butler's downloader.

A provider knows how to turn a song (youtube_id + whatever metadata we have)
into an audio file inside MUSIC_DIR. downloader.py walks an ordered list of
providers and uses the first one that delivers, so a lossless source can be
tried first and a high-bitrate fallback (yt-dlp) is always available.
"""
from __future__ import annotations

import os
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Callable, Optional


@dataclass
class TrackRequest:
    """What we know about the song we're trying to fetch."""
    youtube_id: str
    title: str = ""
    artist: str = ""
    album: str = ""
    duration: Optional[int] = None  # seconds, used to reject wrong-version matches


@dataclass
class DownloadResult:
    """What a provider produced. `path` must be the final, complete file."""
    path: str
    provider: str
    duration: Optional[int] = None
    artist: Optional[str] = None
    title: Optional[str] = None
    album: Optional[str] = None
    extra: dict = field(default_factory=dict)

    @property
    def ext(self) -> str:
        return os.path.splitext(self.path)[1].lstrip(".").lower()


class ProviderUnavailable(RuntimeError):
    """The provider can't run right now (not installed / not logged in)."""


class TrackNotFound(RuntimeError):
    """The provider works, but has no acceptable match for this track.
    Not an error worth retrying -- the caller just moves to the next provider."""


ProgressFn = Callable[[int], None]


class Provider(ABC):
    name: str = ""
    lossless: bool = False

    def available(self) -> bool:
        """Cheap check: can this provider attempt a download at all?"""
        return True

    @abstractmethod
    def download(self, req: TrackRequest, dest_dir: str, progress: ProgressFn) -> DownloadResult:
        """Download `req` into `dest_dir` and return the finished file.

        Raise TrackNotFound when there's simply no match, ProviderUnavailable
        when the provider can't run, anything else for transient failures.
        Must not leave partial files at the final path.
        """
