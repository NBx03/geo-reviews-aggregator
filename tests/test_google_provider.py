"""Offline unit tests for GoogleMapsProvider RPC parsing and normalization."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from reviews_agg.providers.base import ProviderParseError
from reviews_agg.providers.google import (
    finalize_reviews,
    parse_listugcposts_payload,
    strip_xssi_prefix,
)

FIXTURES_DIR = Path(__file__).parent / "fixtures"


def _make_synthetic_google_review(
    review_id: str,
    *,
    rating: int = 5,
    published_us: int = 1770000000000000,
    edited_us: int | None = None,
    text: str | None = "Отлично",
    author_name: str = "Иван Иванов",
    avatar_url: str = "https://lh3.googleusercontent.com/avatar.jpg",
    author_reviews_count: int = 3,
    is_local_guide: bool = False,
    local_guide_level: int | None = None,
    badge_text: str = "3 отзыва",
    photos: list[Any] | None = None,
    reply_block: list[Any] | None = None,
) -> list[Any]:
    author_arr: list[Any] = [None] * 11
    author_arr[0] = author_name
    author_arr[1] = avatar_url
    author_arr[3] = "1000000000001"
    author_arr[5] = author_reviews_count
    author_arr[6] = len(photos or [])
    author_arr[8] = [is_local_guide, local_guide_level, True]
    author_arr[10] = [badge_text]

    meta_arr: list[Any] = [None] * 5
    meta_arr[0] = "0x0:0x1234"
    meta_arr[2] = published_us
    meta_arr[3] = edited_us if edited_us is not None else published_us
    meta_arr[4] = [None, None, None, None, None, author_arr]

    rating_block: list[Any] = [None] * 16
    rating_block[0] = [rating]
    rating_block[2] = photos
    rating_block[15] = [[text, None, [0, len(text)]]] if text is not None else None

    raw_review = [
        review_id,
        meta_arr,
        rating_block,
        reply_block if reply_block is not None else [],
    ]
    return [raw_review]


class TestGoogleRpcFixtureParsing:
    """Tests parsing real captured Google Maps reviews RPC payload."""

    def test_parses_real_fixture(self) -> None:
        raw_json = (FIXTURES_DIR / "google_listugcposts_sample.json").read_text(encoding="utf-8")
        reviews, next_token = parse_listugcposts_payload(raw_json)

        assert next_token is None
        assert len(reviews) == 5

        first = reviews[0]
        assert first.external_review_id == (
            "Ci9DQUlRQUNvZENodHljRjlvT21KYWRHVTBSMk5pYlROcFJrYzVSRFJhZFVOd1FVRRAB"
        )
        assert first.rating == 1
        assert first.text is not None and "ситуация смешная" in first.text
        assert first.published_at == datetime.fromtimestamp(1783196626639148 / 1_000_000, tz=UTC)
        assert first.published_at.tzinfo == UTC
        assert first.edited_at is None
        assert first.author_name == "ППС Кирова"
        assert first.author_avatar_url is not None and first.author_avatar_url.startswith(
            "https://lh3.googleusercontent.com/"
        )
        assert first.author_meta.source_platform == "google"
        assert first.author_meta.reviews_count == 1

        edited_review = next(r for r in reviews if r.author_name == "Olga Nikolaevna")
        assert edited_review.edited_at == datetime.fromtimestamp(
            1793702408445152 / 1_000_000, tz=UTC
        )


class TestXssiPrefixAndErrors:
    """Tests XSSI prefix removal, batchexecute unwrapping, and error handling."""

    def test_strip_xssi_prefix_and_parse_with_prefix(self) -> None:
        sample = (FIXTURES_DIR / "google_listugcposts_sample.json").read_text(encoding="utf-8")
        prefixed = ")]}'\n" + sample
        assert strip_xssi_prefix(prefixed).startswith("[")

        reviews, next_token = parse_listugcposts_payload(prefixed)
        assert len(reviews) == 5
        assert next_token is None

    def test_parses_batchexecute_qv9egd_envelope(self) -> None:
        inner_payload = json.dumps(
            [
                None,
                "NEXT_TOKEN_123",
                [_make_synthetic_google_review("rev-batch-1", rating=4)],
            ]
        )
        chunk = json.dumps([["wrb.fr", "qv9Egd", inner_payload, None, None, None, "generic"]])
        envelope = ")]}'\n1234\n" + chunk
        reviews, next_token = parse_listugcposts_payload(envelope)

        assert next_token == "NEXT_TOKEN_123"
        assert len(reviews) == 1
        assert reviews[0].external_review_id == "rev-batch-1"
        assert reviews[0].rating == 4

    @pytest.mark.parametrize(
        "bad_payload",
        [
            "",
            ")]}'\n",
            ")]}'\n{not-valid-json",
            '{"unexpected": "dict"}',
        ],
    )
    def test_malformed_payload_raises_provider_parse_error(self, bad_payload: str) -> None:
        with pytest.raises(ProviderParseError) as exc_info:
            parse_listugcposts_payload(bad_payload)
        assert exc_info.value.code == "PARSE_ERROR"


class TestGoogleSyntheticEdgeCases:
    """Tests stars-only reviews, photos, official replies, Local Guide, and delta/limits."""

    def test_stars_only_review_without_text(self) -> None:
        payload = json.dumps(
            [None, None, [_make_synthetic_google_review("stars-only", rating=5, text=None)]]
        )
        reviews, _ = parse_listugcposts_payload(payload)

        assert len(reviews) == 1
        assert reviews[0].rating == 5
        assert reviews[0].text is None

    def test_review_with_photos_official_reply_and_local_guide(self) -> None:
        photo_entry = [
            "CIHM0ogKEICAgIDNsrDPRA",
            [
                "CIHM0ogKEICAgIDNsrDPRA",
                10,
                12,
                None,
                None,
                None,
                ["https://lh3.googleusercontent.com/grass-cs/sample-photo=k-no", None, [1000, 800]],
            ],
        ]
        reply_arr: list[Any] = [None] * 15
        reply_arr[0] = "Владелец"
        reply_arr[1] = 1770100000000000
        reply_arr[2] = 1770100000000000
        reply_arr[14] = [["Спасибо за отзыв!"]]

        payload = json.dumps(
            [
                None,
                "PAGE_2_TOKEN",
                [
                    _make_synthetic_google_review(
                        "rich-rev",
                        rating=5,
                        text="Супер роллы!",
                        author_reviews_count=16,
                        is_local_guide=True,
                        local_guide_level=6,
                        badge_text="Местный эксперт · 16 отзывов",
                        photos=[photo_entry],
                        reply_block=reply_arr,
                    )
                ],
            ]
        )
        reviews, next_token = parse_listugcposts_payload(payload)

        assert next_token == "PAGE_2_TOKEN"
        rev = reviews[0]
        assert rev.author_meta.badges == ["Local Guide"]
        assert rev.author_meta.level == "Local Guide (level 6)"
        assert rev.author_meta.reviews_count == 16
        assert len(rev.photos) == 1
        assert rev.photos[0].url == "https://lh3.googleusercontent.com/grass-cs/sample-photo=k-no"
        assert rev.official_reply is not None
        assert rev.official_reply.text == "Спасибо за отзыв!"
        assert rev.official_reply.author_name == "Владелец"
        assert rev.official_reply.replied_at == datetime.fromtimestamp(
            1770100000000000 / 1_000_000, tz=UTC
        )

    def test_finalize_reviews_deduplicates_filters_since_dt_and_limits(self) -> None:
        dt_new = 1780000000000000
        dt_mid = 1770000000000000
        dt_old = 1760000000000000

        payload = json.dumps(
            [
                None,
                None,
                [
                    _make_synthetic_google_review("r1", published_us=dt_new),
                    _make_synthetic_google_review("r1", published_us=dt_new),  # duplicate
                    _make_synthetic_google_review("r2", published_us=dt_mid),
                    _make_synthetic_google_review("r3", published_us=dt_old),
                ],
            ]
        )
        parsed, _ = parse_listugcposts_payload(payload)

        since_dt = datetime.fromtimestamp(dt_mid / 1_000_000, tz=UTC)
        filtered = finalize_reviews(parsed, since_dt=since_dt)
        assert [r.external_review_id for r in filtered] == ["r1", "r2"]

        limited = finalize_reviews(parsed, max_reviews=1)
        assert [r.external_review_id for r in limited] == ["r1"]
