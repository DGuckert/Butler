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

DEFAULT_ORDER = "local,tidal,ytdlp"


def get_provider(name: str) -> Provider:
    return _PROVIDERS[name]


def provider_chain(order: str = "") -> List[Provider]:
    """Providers in the configured order. yt-dlp is always appended last as the
    guaranteed fallback, even if the admin's list omits it."""
    names = [n.strip().lower() for n in (order or DEFAULT_ORDER).split(",") if n.strip()]
    chain = [_PROVIDERS[n] for n in dict.fromkeys(names) if n in _PROVIDERS]
    if _PROVIDERS["ytdlp"] not in chain:
        chain.append(_PROVIDERS["ytdlp"])
    return chain


__all__ = ["DownloadResult", "Provider", "ProviderUnavailable", "TrackNotFound",
           "TrackRequest", "get_provider", "provider_chain", "DEFAULT_ORDER"]
