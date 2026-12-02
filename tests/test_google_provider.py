"""Offline unit tests for GoogleMapsProvider RPC parsing and normalization."""

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import pytest

from reviews_agg.providers.base import ProviderParseError
from reviews_agg.providers.google import (
    aggregate_review_insights,
    build_qv9egd_replay_body,
    finalize_reviews,
    has_saved_auth_session,
    is_limited_view_response,
    parse_listugcposts_payload,
    parse_preview_place_payload,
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


class TestGoogleRichMetadataAndReplay:
    """Offline tests for preview/place, Guided Dining sub-ratings, auto-translation, and replay."""

    def test_parse_preview_place_payload(self) -> None:
        place_block: list[Any] = [None] * 180
        rating_meta: list[Any] = [None] * 9
        rating_meta[7] = 3.4
        rating_meta[8] = 22
        place_block[4] = rating_meta
        place_block[11] = "Восток Суши"
        place_block[13] = ["Суши", "Доставка готовой еды"]
        place_block[18] = "Восток Суши, ул. Никитина, 62, Новосибирск"
        hist_block: list[Any] = [None] * 4
        hist_block[3] = [8, 0, 1, 1, 12]
        place_block[175] = hist_block

        root: list[Any] = [None] * 7
        root[6] = place_block
        raw = ")]}'\n" + json.dumps(root, ensure_ascii=False)

        parsed = parse_preview_place_payload(raw)
        assert parsed["name"] == "Восток Суши"
        assert parsed["rubrics"] == ["Суши", "Доставка готовой еды"]
        assert parsed["parsed_address"] == "Восток Суши, ул. Никитина, 62, Новосибирск"
        assert parsed["rating"] == Decimal("3.4")
        assert parsed["ratings_count"] == 22
        assert parsed["rating_breakdown"] == {"1": 8, "2": 0, "3": 1, "4": 1, "5": 12}

    def test_guided_dining_subratings_price_visit_details_and_aggregation(self) -> None:
        def _aspect_entry(tag: str, label: str, score: int) -> list[Any]:
            arr: list[Any] = [None] * 12
            arr[0] = [tag]
            arr[5] = label
            arr[11] = [score]
            return arr

        def _choice_entry(tag: str, label: str, value: str) -> list[Any]:
            arr: list[Any] = [None] * 6
            arr[0] = [tag]
            arr[2] = [[[[tag], value]], 1]
            arr[5] = label
            return arr

        rev1 = _make_synthetic_google_review("gd-1", rating=5, text="Отлично")
        while len(rev1[0][2]) <= 6:
            rev1[0][2].append(None)
        rev1[0][2][6] = [
            _aspect_entry("GUIDED_DINING_FOOD_ASPECT", "Еда", 5),
            _aspect_entry("GUIDED_DINING_SERVICE_ASPECT", "Сервис", 4),
            _aspect_entry("GUIDED_DINING_ATMOSPHERE_ASPECT", "Атмосфера", 5),
            _choice_entry(
                "GUIDED_DINING_PRICE_RANGE", "Цена на человека", "1\xa0000–2\xa0000\xa0₽"
            ),
            _choice_entry("GUIDED_DINING_MEAL_TYPE", "Время посещения", "Ужин"),
        ]

        rev2 = _make_synthetic_google_review("gd-2", rating=4, text="Хорошо")
        while len(rev2[0][2]) <= 6:
            rev2[0][2].append(None)
        rev2[0][2][6] = [
            _aspect_entry("GUIDED_DINING_FOOD_ASPECT", "Еда", 4),
            _choice_entry("GUIDED_DINING_PRICE_RANGE", "Цена на человека", "4\xa0000\xa0₽+"),
        ]

        payload = json.dumps([None, None, [rev1, rev2]], ensure_ascii=False)
        reviews, _ = parse_listugcposts_payload(payload)

        details1 = reviews[0].raw_payload["extracted_details"]
        assert details1["sub_ratings"] == {"Еда": 5, "Сервис": 4, "Атмосфера": 5}
        assert details1["price_per_person"] == "1\xa0000–2\xa0000\xa0₽"
        assert details1["visit_details"] == {"Время посещения": "Ужин"}

        avg_check, avg_text, sub_avgs = aggregate_review_insights(reviews)
        # Prices are 1500 and 4000 -> median is 2750
        assert avg_check == 2750
        assert avg_text == "~2750 ₽ (2 отзыва)"
        assert sub_avgs == {"Еда": 4.5, "Сервис": 4.0, "Атмосфера": 5.0}

    def test_auto_translated_review_and_grass_cs_photo(self) -> None:
        rev = _make_synthetic_google_review("tr-1", rating=4, text=None)
        content = rev[0][2]
        while len(content) <= 15:
            content.append(None)
        content[14] = ["it", "ru", "итальянский", "русский", True]
        content[15] = [
            ["Pizza buona, una normale slice americana.", None, [0, 41]],
            ["Хорошая пицца, обычный американский кусок.", None, [0, 42]],
        ]
        photo_entry = [
            "CIHM0ogKEICAgID_sample",
            [
                "CIHM0ogKEICAgID_sample",
                10,
                12,
                None,
                None,
                None,
                ["https://lh3.googleusercontent.com/grass-cs/AABkmLtest=k-no", None, [3024, 4032]],
            ],
        ]
        content[2] = [photo_entry]

        reviews, _ = parse_listugcposts_payload(json.dumps([None, None, [rev]], ensure_ascii=False))
        parsed = reviews[0]
        assert parsed.text == "Хорошая пицца, обычный американский кусок."
        assert len(parsed.photos) == 1
        assert parsed.photos[0].url == "https://lh3.googleusercontent.com/grass-cs/AABkmLtest=k-no"
        details = parsed.raw_payload["extracted_details"]
        assert details["original_language"] == "it"
        assert details["translated_language"] == "ru"
        assert details["is_translated"] is True
        assert details["original_text"] == "Pizza buona, una normale slice americana."
        assert details["translated_text"] == "Хорошая пицца, обычный американский кусок."

    def test_build_qv9egd_replay_body_rewrites_pagination_and_sort(self) -> None:
        from urllib.parse import urlencode

        inner_payload = json.dumps(
            [
                [["0x42dfe6053ac00eed:0xdc1b695ea2566660"], None, None],
                [10, ""],
                None,
                [1],
            ]
        )
        template_body = urlencode(
            {
                "f.req": json.dumps([[["qv9Egd", inner_payload, None, "generic"]]]),
                "at": "AF123_TOKEN",
            }
        )

        rewritten = build_qv9egd_replay_body(
            template_body,
            page_size=20,
            cursor="TOKEN_PAGE_2",
            sort_code=2,
        )
        assert rewritten is not None
        qs = parse_qs(rewritten)
        assert qs["at"] == ["AF123_TOKEN"]
        outer = json.loads(qs["f.req"][0])
        modified_inner = json.loads(outer[0][0][1])
        assert modified_inner[1] == [20, "TOKEN_PAGE_2"]
        assert modified_inner[-1] == [2]
        assert build_qv9egd_replay_body("invalid=1") is None

    def test_has_saved_auth_session_checks_cookies(self, tmp_path: Path) -> None:
        import sqlite3

        assert has_saved_auth_session(tmp_path) is False
        cookie_file = tmp_path / "Default" / "Network" / "Cookies"
        cookie_file.parent.mkdir(parents=True, exist_ok=True)

        # Anonymous Google cookies (SOCS, NID) -> False
        conn = sqlite3.connect(cookie_file)
        conn.execute("CREATE TABLE cookies (host_key TEXT, name TEXT, value TEXT)")
        conn.execute(
            "INSERT INTO cookies VALUES "
            "('.google.com', 'SOCS', 'anon'), ('.google.com', 'NID', '1')"
        )
        conn.commit()
        conn.close()
        assert has_saved_auth_session(tmp_path) is False

        # Real Google auth cookie -> True
        conn = sqlite3.connect(cookie_file)
        conn.execute("INSERT INTO cookies VALUES ('.google.com', '__Secure-1PSID', 'auth-token')")
        conn.commit()
        conn.close()
        assert has_saved_auth_session(tmp_path) is True

    def test_limited_view_response_catches_truncated_ten_review_cutoff(self) -> None:
        assert is_limited_view_response(10, None, 1174) is True
        assert is_limited_view_response(5, None, 22) is True
        assert is_limited_view_response(10, "TOKEN_PAGE_2", 1174) is False
        assert is_limited_view_response(8, None, 8) is False
        assert is_limited_view_response(20, None, 200, dom_limited=True) is True

    def test_empty_qv9egd_replay_envelope_returns_empty_and_no_token(self) -> None:
        empty_rpc = (
            ")]}'\n136\n"
            '[["wrb.fr","qv9Egd","[null,null,null,null,null,true]",null,null,null,"generic"]]\n'
        )
        reviews, token = parse_listugcposts_payload(empty_rpc)
        assert reviews == []
        assert token is None
