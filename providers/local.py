"""Local provider: reuses a file already on disk (manual upload, previous
download, or an indexed library track) instead of hitting the network."""
from __future__ import annotations

import os

from .base import DownloadResult, Provider, ProgressFn, TrackNotFound, TrackRequest


class LocalProvider(Provider):
    name = "local"
    lossless = False  # depends on the file; quality is probed after the fact

    def download(self, req: TrackRequest, dest_dir: str, progress: ProgressFn) -> DownloadResult:
        for f in os.listdir(dest_dir):
            if f.startswith(f"{req.youtube_id}.") and not f.endswith(".part") and ".download." not in f:
                progress(100)
                return DownloadResult(path=os.path.join(dest_dir, f), provider=self.name)
        raise TrackNotFound(f"No local file for {req.youtube_id}")
