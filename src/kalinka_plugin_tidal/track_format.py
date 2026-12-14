"""The format TIDAL keeps a track in, as far as a listing says it."""

import tidalapi

# TIDAL grades a track without giving figures. Its lossless grade is 16-bit
# at 44.1 kHz; its hi-res FLAC is 24-bit at a rate a listing does not name.
_HI_RES = {"audio_codec": "flac", "bits_per_sample": 24}
_LOSSLESS = {"audio_codec": "flac", "sample_rate": 44100, "bits_per_sample": 16}
_AAC = {"audio_codec": "aac"}

_HI_RES_GRADES = frozenset({"HIRES_LOSSLESS", "HI_RES_LOSSLESS"})
# HI_RES was MQA, which TIDAL has since replaced with its lossless files.
_LOSSLESS_GRADES = _HI_RES_GRADES | {"LOSSLESS", "HI_RES"}
_AAC_GRADES = frozenset({"LOW", "HIGH"})


def listed_format(track, quality) -> dict:
    """What TIDAL's grades say of a track, under the names ``Track`` gives it.

    @param track A ``tidalapi.Track``.
    @param quality The highest quality the session asks TIDAL for.
    @return The format of the best grade the track has within ``quality``,
        empty where TIDAL names no grade. A stream may still be lower: TIDAL
        chooses it by the account when the track plays.
    """
    grades = {*(track.media_metadata_tags or ()), track.audio_quality}
    if grades & _HI_RES_GRADES and quality == tidalapi.Quality.hi_res_lossless:
        return dict(_HI_RES)
    if grades & _LOSSLESS_GRADES:
        return dict(_LOSSLESS)
    if grades & _AAC_GRADES:
        return dict(_AAC)
    return {}
