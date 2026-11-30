"""Download providers and the ordered fallback chain."""
from __future__ import annotations

import logging
from typing import Dict, List

from .base import (DownloadResult, Provider, ProviderUnavailable, TrackNotFound,
                   TrackRequest)
from .local import LocalProvider
from .tidal import TidalProvider
from .ytdlp import YtDlpProvider

log = logging.getLogger("downloader")

_PROVIDERS: Dict[str, Provider] = {
    "local": LocalProvider(),
    "tidal": TidalProvider(),
    "ytdlp": YtDlpProvider(),
}

# Lossless-only by default. "tidal,ytdlp" adds a YouTube fallback; "ytdlp" is
# YouTube only. Admin chooses under Server Settings -> Download source.
DEFAULT_ORDER = "tidal"


def get_provider(name: str) -> Provider:
    return _PROVIDERS[name]


def provider_chain(order: str = "") -> List[Provider]:
    """Providers in exactly the configured order -- no hidden fallbacks, so
    "tidal" really means Tidal only."""
    names = [n.strip().lower() for n in (order or DEFAULT_ORDER).split(",") if n.strip()]
    return [_PROVIDERS[n] for n in dict.fromkeys(names) if n in _PROVIDERS]


__all__ = ["DownloadResult", "Provider", "ProviderUnavailable", "TrackNotFound",
           "TrackRequest", "get_provider", "provider_chain", "DEFAULT_ORDER"]
