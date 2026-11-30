"""Probe an audio file's real quality (codec, bit depth, sample rate, bitrate)
and turn it into the badge text shown in the player bar."""
from __future__ import annotations

import logging
from typing import Optional

from mutagen import File as MutagenFile

log = logging.getLogger("audio_quality")

_LOSSLESS_CODECS = {"FLAC", "ALAC", "WAV", "AIFF", "WAVPACK", "APE"}


_EXT_CODEC = {
    "webm": "OPUS", "opus": "OPUS", "m4a": "AAC", "mp4": "AAC", "aac": "AAC",
    "mp3": "MP3", "ogg": "OGG", "flac": "FLAC", "wav": "WAV", "alac": "ALAC",
}


def probe(path: str) -> Optional[dict]:
    """Return {codec, bit_depth, sample_rate, bitrate} for a file, or None.
    mutagen can't read some containers yt-dlp produces (notably .webm), so
    fall back to a guess from the extension -- codec only, no bit depth."""
    result = _probe_mutagen(path)
    if result:
        return result
    codec = _EXT_CODEC.get(path.rsplit(".", 1)[-1].lower())
    if codec:
        return {"codec": codec, "bit_depth": None, "sample_rate": None, "bitrate": None}
    return None


def _probe_mutagen(path: str) -> Optional[dict]:
    """Return {codec, bit_depth, sample_rate, bitrate} for a file, or None
    if it can't be read. bit_depth is None for lossy codecs."""
    try:
        audio = MutagenFile(path)
        if audio is None or audio.info is None:
            return None
        info = audio.info
        cls = type(audio).__name__.upper()
        mime = (getattr(audio, "mime", None) or [""])[0].lower()
        mp4_codec = (getattr(info, "codec", "") or "").lower()

        if "FLAC" in cls:
            codec = "FLAC"
        elif cls == "MP4":
            codec = "ALAC" if mp4_codec == "alac" else "AAC"
        elif "OPUS" in cls:
            codec = "OPUS"
        elif "VORBIS" in cls or "OGG" in cls:
            codec = "OGG"
        elif "MP3" in cls:
            codec = "MP3"
        elif "WAVE" in cls or "WAV" in cls:
            codec = "WAV"
        elif "AIFF" in cls:
            codec = "AIFF"
        elif "WAVPACK" in cls:
            codec = "WAVPACK"
        elif "WEBM" in mime or "MATROSKA" in cls:
            codec = "OPUS"
        else:
            codec = cls.replace("MUTAGEN", "") or "UNKNOWN"

        bit_depth = getattr(info, "bits_per_sample", None) if codec in _LOSSLESS_CODECS else None
        sample_rate = getattr(info, "sample_rate", None)
        bitrate = getattr(info, "bitrate", None)
        return {
            "codec": codec,
            "bit_depth": int(bit_depth) if bit_depth else None,
            "sample_rate": int(sample_rate) if sample_rate else None,
            "bitrate": int(bitrate) if bitrate else None,
        }
    except Exception as e:
        log.debug("probe failed for %s: %s", path, e)
        return None


def _khz(sample_rate: int) -> str:
    k = sample_rate / 1000
    return f"{k:g}kHz"


def build(codec, bit_depth, sample_rate, bitrate) -> Optional[dict]:
    """Quality dict. `label` is the short badge text ("Lossless", "Hi-Res
    Lossless", or the codec for lossy files); `detail` is the technical
    string ("24-BIT / 96kHz FLAC"); `tier` is hires / lossless / lossy."""
    if not codec:
        return None
    codec = codec.upper()
    lossless = codec in _LOSSLESS_CODECS
    if lossless:
        hires = bool(bit_depth and sample_rate and (bit_depth > 16 or sample_rate > 44100))
        label = "Hi-Res Lossless" if hires else "Lossless"
        tier = "hires" if hires else "lossless"
        if bit_depth and sample_rate:
            detail = f"{bit_depth}-BIT / {_khz(sample_rate)}" + (f" {codec}" if hires else "")
        else:
            detail = codec
    else:
        tier = "lossy"
        label = detail = f"MP3 {round(bitrate / 1000)}kbps" if codec == "MP3" and bitrate else codec
    return {
        "codec": codec, "bit_depth": bit_depth, "sample_rate": sample_rate,
        "bitrate": bitrate, "lossless": lossless, "tier": tier,
        "label": label, "detail": detail,
    }
