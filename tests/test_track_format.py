from types import SimpleNamespace

import pytest
import tidalapi
from kalinka_plugin_sdk.datamodel import Track

from kalinka_plugin_tidal.track_format import listed_format

MAX = tidalapi.Quality.hi_res_lossless
LOSSLESS = tidalapi.Quality.high_lossless
HI_RES = {"audio_codec": "flac", "bits_per_sample": 24}
CD = {"audio_codec": "flac", "sample_rate": 44100, "bits_per_sample": 16}
AAC = {"audio_codec": "aac"}


def graded(audio_quality=None, tags=None):
    return SimpleNamespace(audio_quality=audio_quality, media_metadata_tags=tags)


@pytest.mark.parametrize(
    "track, quality, stored",
    [
        (graded("HI_RES_LOSSLESS", ["LOSSLESS", "HIRES_LOSSLESS"]), MAX, HI_RES),
        (graded("LOSSLESS", ["LOSSLESS", "HIRES_LOSSLESS"]), MAX, HI_RES),
        # An unavailable track carries no tags, only its quality.
        (graded("HI_RES_LOSSLESS"), MAX, HI_RES),
        (graded("HI_RES_LOSSLESS", ["LOSSLESS", "HIRES_LOSSLESS"]), LOSSLESS, CD),
        (graded("LOSSLESS", ["LOSSLESS"]), MAX, CD),
        (graded("LOSSLESS", ["LOSSLESS", "DOLBY_ATMOS"]), MAX, CD),
        (graded("HI_RES", ["LOSSLESS"]), MAX, CD),
        (graded("HIGH", []), MAX, AAC),
        (graded("LOW", {}), LOSSLESS, AAC),
        (graded(), MAX, {}),
        (graded("SOMETHING_NEW", ["SOMETHING_NEW"]), MAX, {}),
    ],
)
def test_a_track_is_listed_in_its_best_grade_within_the_quality_asked_for(
    track, quality, stored
):
    assert listed_format(track, quality) == stored


def test_one_tracks_format_is_not_anothers_to_change():
    first = listed_format(graded("LOSSLESS"), MAX)
    first["sample_rate"] = 96000

    assert listed_format(graded("LOSSLESS"), MAX) == CD


@pytest.mark.skipif(
    "audio_codec" not in Track.model_fields, reason="Track has no format before SDK 3.28"
)
@pytest.mark.parametrize(
    "quality, stored",
    [
        (MAX, ("flac", None, 24)),
        (LOSSLESS, ("flac", 44100, 16)),
    ],
)
def test_a_listed_track_says_the_format_tidal_keeps_it_in(
    module, session, track_json, album, quality, stored
):
    session.config.quality = quality
    track_json = {
        **track_json,
        "audioQuality": "HI_RES_LOSSLESS",
        "mediaMetadata": {"tags": ["LOSSLESS", "HIRES_LOSSLESS"]},
    }

    listed = module._item(session.parse_track(track_json, album=album)).track

    assert (listed.audio_codec, listed.sample_rate, listed.bits_per_sample) == stored


def test_a_track_tidal_does_not_grade_is_listed_all_the_same(module, track):
    listed = module._item(track).track

    assert listed.title == "A Song (Live)"
    assert listed.model_dump().get("audio_codec") is None
