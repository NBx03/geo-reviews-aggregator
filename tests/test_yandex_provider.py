"""Offline unit tests for YandexMapsProvider signature, state-view, and review parsers."""

import json
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl, quote, urlencode, urlparse

import pytest

from reviews_agg.db.models import ProviderType
from reviews_agg.providers.base import CaptchaRequiredError, ProviderParseError
from reviews_agg.providers.yandex import (
    YandexMapsProvider,
    build_fetch_reviews_url,
    compute_yandex_signature,
    extract_rotated_csrf_token,
    filter_yandex_reviews_page,
    has_yandex_profile_cookies,
    parse_yandex_review,
    parse_yandex_reviews_response,
    parse_yandex_state_view,
)


class TestYandexSignatureAndUrl:
    """Tests for deterministic DJB2 XOR signing and fetchReviews URL construction."""

    def test_compute_yandex_signature_matches_live_captured_request(self) -> None:
        params = {
            "s": "999999999",
            "sessionId": "1796195369131128-235469157467069132-bpbvtzv33waftdvs-BAL",
            "ajax": "1",
            "businessId": "209669242317",
            "csrfToken": "d4e30203f910f25987de5e5067e4633785b1d9cd:1796195369",
            "locale": "ru_RU",
            "page": "1",
            "pageSize": "50",
            "ranking": "by_time",
            "reqId": "1796195369207113-1405499731-addrs-upper-yp-103",
        }
        sig = compute_yandex_signature(params)
        assert sig == "1872726401"
        assert compute_yandex_signature(dict(reversed(list(params.items())))) == sig

    def test_build_fetch_reviews_url_clamps_page_size_and_recomputes_signature(self) -> None:
        base_params = {
            "ajax": "1",
            "businessId": "209669242317",
            "csrfToken": "token:123",
            "locale": "ru_RU",
            "page": "1",
            "pageSize": "50",
            "ranking": "by_relevance_org",
            "s": "old_sig",
        }
        built = build_fetch_reviews_url(
            "https://yandex.ru/maps/api/business/fetchReviews",
            base_params,
            page=3,
            page_size=100,
            ranking="by_time",
        )
        parsed = urlparse(built)
        q = dict(parse_qsl(parsed.query))

        assert q["page"] == "3"
        assert q["pageSize"] == "50"
        assert q["ranking"] == "by_time"
        assert q["s"] != "old_sig"
        assert q["s"] == compute_yandex_signature(q)

    def test_compute_yandex_signature_encodes_spaces_as_percent20_not_plus(self) -> None:
        params = {"q": "Суши Восток", "note": "hello world"}
        expected_encoded = urlencode(sorted(params.items()), quote_via=quote)
        assert "%20" in expected_encoded
        assert "+" not in expected_encoded

        h = 5381
        for ch in expected_encoded:
            h = ((h << 5) + h ^ ord(ch)) & 0xFFFFFFFF

        assert compute_yandex_signature(params) == str(h)

        plus_encoded = urlencode(sorted(params.items()))
        h_plus = 5381
        for ch in plus_encoded:
            h_plus = ((h_plus << 5) + h_plus ^ ord(ch)) & 0xFFFFFFFF
        assert str(h) != str(h_plus)


class TestYandexStateViewParser:
    """Tests for SSR `<script class='state-view'>` parsing."""

    def test_parses_html_state_view_with_lon_lat_inversion_aspects_and_bill(self) -> None:
        state_payload = {
            "stack": [
                {
                    "results": {
                        "items": [
                            {
                                "id": "67009334690",
                                "title": "Суши Восток",
                                "address": "ул. Никитина, 62, Новосибирск",
                                "fullAddress": "Новосибирск, улица Никитина, 62",
                                "coordinates": [82.960539, 55.011985],
                                "ratingData": {
                                    "ratingCount": 459,
                                    "ratingValue": 4.800000190734863,
                                    "reviewCount": 198,
                                },
                                # Hourly visitor traffic histogram (must NOT become star ratings).
                                "histogramData": {
                                    "monday": [0.004, 0.003, 0.002],
                                    "1": 999,
                                },
                                "aspects": [
                                    {
                                        "id": "3502043738",
                                        "text": "Еда",
                                        "count": 169,
                                        "positive": 127,
                                        "neutral": 6,
                                        "negative": 36,
                                    },
                                    {
                                        "id": "12345",
                                        "text": "Обслуживание",
                                        "count": 49,
                                        "positive": 30,
                                        "negative": 13,
                                    },
                                ],
                                "features": [
                                    {
                                        "id": "average_bill2",
                                        "value": "500–1000 ₽",
                                        "name": "средний счёт",
                                    },
                                    {
                                        "id": "price_category",
                                        "value": [
                                            {"id": "price_expensive", "name": "выше среднего"}
                                        ],
                                        "name": "цены",
                                    },
                                ],
                                "categories": [
                                    {"name": "Магазин суши и роллов"},
                                    {"name": "суши-бар"},
                                ],
                                "workingTimeText": "ежедневно, 10:30–04:00",
                                "chain": {
                                    "id": "163676367134",
                                    "name": "Суши Восток",
                                    "seoname": "sushi_vostok",
                                    "quantityInCity": 43,
                                },
                            }
                        ]
                    }
                }
            ]
        }
        state_json = json.dumps(state_payload)
        html = (
            "<html><head>"
            f'<script type="application/json" class="state-view">{state_json}</script>'
            "</head><body></body></html>"
        )

        summary = parse_yandex_state_view(html)
        assert summary.provider == ProviderType.YANDEX
        assert summary.external_place_id == "67009334690"
        assert summary.rating == Decimal("4.80")
        assert summary.ratings_count == 459
        assert summary.reviews_count == 198
        assert summary.parsed_address == "Новосибирск, улица Никитина, 62"
        assert summary.latitude == pytest.approx(55.011985)
        assert summary.longitude == pytest.approx(82.960539)
        assert summary.rating_breakdown == {}

        assert summary.metadata.average_check_text == "500–1000 ₽"
        assert summary.metadata.average_check_rub == 750
        assert summary.metadata.rubrics == ["Магазин суши и роллов", "суши-бар"]
        assert summary.metadata.schedule_summary == "ежедневно, 10:30–04:00"
        assert summary.metadata.external_org_id == "163676367134"
        assert summary.metadata.org_name == "Суши Восток"
        assert summary.metadata.branch_count == 43
        assert summary.metadata.extra["chain_seoname"] == "sushi_vostok"
        assert summary.metadata.extra["price_category"] == "выше среднего"

        assert len(summary.metadata.facts) == 2
        assert summary.metadata.facts[0].name == "Еда"
        assert summary.metadata.facts[0].positive_count == 127
        assert summary.metadata.facts[0].negative_count == 36
        assert summary.metadata.facts[0].total_count == 169

    def test_parses_single_value_range_average_bill(self) -> None:
        payload = {
            "stack": [
                {
                    "results": {
                        "items": [
                            {
                                "id": "209669242317",
                                "ratingData": {
                                    "ratingValue": 5,
                                    "ratingCount": 7066,
                                    "reviewCount": 2718,
                                },
                                "features": [{"id": "average_bill2", "value": "2800–2800 ₽"}],
                            }
                        ]
                    }
                }
            ]
        }
        summary = parse_yandex_state_view(payload)
        assert summary.rating == Decimal("5.00")
        assert summary.metadata.average_check_rub == 2800
        assert summary.metadata.average_check_text == "2800–2800 ₽"

    def test_invalid_state_view_raises_parse_error(self) -> None:
        with pytest.raises(ProviderParseError):
            parse_yandex_state_view("<html><body>no state</body></html>")


class TestYandexReviewParser:
    """Tests for individual review parsing, photos, official replies, and captcha detection."""

    def test_parses_rich_review_with_photos_reply_and_reactions(self) -> None:
        raw = {
            "reviewId": "SV4k9V3Lj51LoXlsHlJgmmhbFj59_v",
            "businessId": "209669242317",
            "author": {
                "name": "Наталья Федорова @fedoren0k",
                "avatarUrl": "https://avatars.mds.yandex.net/get-yapic/63256/PzYACL/{size}",
                "professionLevel": "Дегустатор 6 уровня",
                "rtb": "Дегустатор 6 уровня",
                "rtbType": "ACHIEVEMENT",
                "publicId": "uzw20xqm0uxzbjv8w19wk9u8c8",
            },
            "text": "Вкусно и уютно.",
            "textLanguage": "ru",
            "textTranslations": {"tr": "Lezzetli."},
            "rating": 5,
            "updatedTime": "2026-10-04T14:21:07.735Z",
            "pinned": False,
            "reactions": {"likes": 3, "dislikes": 1, "userReaction": "NONE"},
            "businessComment": {
                "text": "Спасибо за тёплые слова!",
                "updatedTime": "2026-10-10T17:25:09.009Z",
            },
            "photos": [
                {
                    "id": "17771550_2a",
                    "urlTemplate": "https://avatars.mds.yandex.net/get-altay/17771550/2a/{size}",
                }
            ],
        }

        rev = parse_yandex_review(raw)
        assert rev.external_review_id == "SV4k9V3Lj51LoXlsHlJgmmhbFj59_v"
        assert rev.rating == 5
        assert rev.text == "Вкусно и уютно."
        assert rev.published_at == datetime(2026, 10, 4, 14, 21, 7, 735000, tzinfo=UTC)
        assert rev.author_name == "Наталья Федорова @fedoren0k"
        assert rev.author_avatar_url == (
            "https://avatars.mds.yandex.net/get-yapic/63256/PzYACL/islands-200"
        )
        assert rev.author_meta.level == "Дегустатор 6 уровня"
        assert rev.author_meta.source_platform == "yandex"
        assert rev.author_meta.extra["public_id"] == "uzw20xqm0uxzbjv8w19wk9u8c8"
        assert rev.official_reply is not None
        assert rev.official_reply.text == "Спасибо за тёплые слова!"
        assert rev.official_reply.replied_at == datetime(2026, 10, 10, 17, 25, 9, 9000, tzinfo=UTC)
        assert len(rev.photos) == 1
        assert rev.photos[0].url == "https://avatars.mds.yandex.net/get-altay/17771550/2a/XL"
        assert rev.photos[0].preview_url == "https://avatars.mds.yandex.net/get-altay/17771550/2a/M"
        assert rev.raw_payload["extracted_details"]["reactions"] == {"likes": 3, "dislikes": 1}
        assert rev.raw_payload["extracted_details"]["text_language"] == "ru"
        assert rev.raw_payload["extracted_details"]["has_translations"] is True

    def test_captcha_payload_raises_captcha_required_error(self) -> None:
        captcha_payload = {
            "type": "captcha",
            "captcha": {"img-url": "http://yandex.ru/captchaimg?invalid_url", "status": "failed"},
        }
        with pytest.raises(CaptchaRequiredError) as exc_info:
            parse_yandex_reviews_response(captcha_payload)
        assert exc_info.value.code == "CAPTCHA_REQUIRED"

    def test_parses_reviews_response_and_error_signal(self) -> None:
        ok_payload = {
            "data": {
                "reviews": [
                    {
                        "reviewId": "r1",
                        "rating": 4,
                        "text": "Хорошо",
                        "updatedTime": "2026-11-01T10:00:00.000Z",
                    }
                ],
                "params": {"page": 1, "totalPages": 4, "count": 198, "offset": 0},
            }
        }
        reviews, params = parse_yandex_reviews_response(ok_payload)
        assert len(reviews) == 1
        assert reviews[0].external_review_id == "r1"
        assert params["totalPages"] == 4

        err_reviews, err_params = parse_yandex_reviews_response(
            {"error": {"code": 500, "message": "Internal error in /business/fetchReviews"}}
        )
        assert err_reviews == []
        assert err_params["error"]["code"] == 500


class TestYandexHardeningFeatures:
    """Tests for pinned-review delta guard, CSRF rotation, translations, and profile cookies."""

    def test_delta_filter_ignores_old_pinned_review_and_keeps_fresh_ones(self) -> None:
        since_dt = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
        raw_items = [
            {
                "reviewId": "pinned-old",
                "rating": 5,
                "text": "Закреплённый старый отзыв",
                "updatedTime": "2024-05-01T10:00:00.000Z",
                "pinned": True,
            },
            {
                "reviewId": "fresh-1",
                "rating": 4,
                "text": "Свежий отзыв",
                "updatedTime": "2026-11-20T12:00:00.000Z",
                "pinned": False,
            },
            {
                "reviewId": "old-stop",
                "rating": 3,
                "text": "Старый обычный отзыв",
                "updatedTime": "2026-10-15T09:00:00.000Z",
                "pinned": False,
            },
        ]
        parsed_page = [parse_yandex_review(item) for item in raw_items]
        seen: set[str] = set()

        filtered, reached_cutoff, hit_max = filter_yandex_reviews_page(
            parsed_page,
            since_dt=since_dt,
            seen_review_ids=seen,
        )

        assert [r.external_review_id for r in filtered] == ["fresh-1"]
        assert reached_cutoff is True
        assert hit_max is False

    def test_delta_filter_pinned_only_old_on_page_does_not_stop_pagination(self) -> None:
        since_dt = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
        parsed_page = [
            parse_yandex_review(
                {
                    "reviewId": "pinned-old",
                    "rating": 5,
                    "text": "Старый пин",
                    "updatedTime": "2023-01-01T00:00:00.000Z",
                    "pinned": True,
                }
            ),
            parse_yandex_review(
                {
                    "reviewId": "fresh-2",
                    "rating": 5,
                    "text": "Свежий",
                    "updatedTime": "2026-11-10T00:00:00.000Z",
                    "pinned": False,
                }
            ),
        ]
        filtered, reached_cutoff, _ = filter_yandex_reviews_page(
            parsed_page,
            since_dt=since_dt,
            seen_review_ids=set(),
        )
        assert [r.external_review_id for r in filtered] == ["fresh-2"]
        assert reached_cutoff is False

    def test_parses_ru_translation_and_preserves_original_text(self) -> None:
        raw = {
            "reviewId": "tr-1",
            "rating": 5,
            "text": "Harika restoran!",
            "textLanguage": "tr",
            "textTranslations": {"ru": "Замечательный ресторан!"},
            "updatedTime": "2026-11-01T10:00:00.000Z",
            "videos": [{"id": "vid-1", "videoUrl": "https://example.com/v.mp4"}],
        }
        rev = parse_yandex_review(raw)
        assert rev.text == "Замечательный ресторан!"
        assert rev.raw_payload["extracted_details"]["original_text"] == "Harika restoran!"
        assert rev.raw_payload["extracted_details"]["videos"] == [
            {"id": "vid-1", "videoUrl": "https://example.com/v.mp4"}
        ]

    async def test_csrf_rotation_retries_with_new_token_and_signature(self) -> None:
        assert extract_rotated_csrf_token({"csrfToken": "new_tok:2"}) == "new_tok:2"
        assert (
            extract_rotated_csrf_token(
                {"csrfToken": "same:1", "data": {"reviews": []}}
            )
            is None
        )

        provider = YandexMapsProvider(use_persistent_profile=False)
        calls: list[str] = []

        class _FakeResp:
            def __init__(self, url: str, body: dict) -> None:
                self.url = url
                self.status = 200
                self.headers = {}
                self._text = json.dumps(body)

            async def text(self) -> str:
                return self._text

        class _FakeRequest:
            async def get(self, url: str, **_kwargs):
                calls.append(url)
                if len(calls) == 1:
                    return _FakeResp(url, {"csrfToken": "rotated:999"})
                return _FakeResp(
                    url,
                    {
                        "data": {
                            "reviews": [
                                {
                                    "reviewId": "ok-after-csrf",
                                    "rating": 5,
                                    "text": "Работает",
                                    "updatedTime": "2026-11-01T10:00:00.000Z",
                                }
                            ],
                            "params": {"page": 2, "totalPages": 2, "count": 60},
                        }
                    },
                )

        fake_ctx = SimpleNamespace(request=_FakeRequest())
        fake_page = SimpleNamespace(url="https://yandex.com/maps/org/209669242317/reviews/")
        base_params = {
            "ajax": "1",
            "businessId": "209669242317",
            "csrfToken": "initial:111",
            "locale": "ru_RU",
        }

        payload = await provider._fetch_page_with_csrf_retry(
            fake_ctx,
            fake_page,
            "https://yandex.com/maps/api/business/fetchReviews",
            base_params,
            page_num=2,
            ranking="by_time",
        )

        assert len(calls) == 2
        assert base_params["csrfToken"] == "rotated:999"
        q2 = dict(parse_qsl(urlparse(calls[1]).query))
        assert q2["csrfToken"] == "rotated:999"
        assert q2["s"] == compute_yandex_signature(q2)
        assert payload["data"]["reviews"][0]["reviewId"] == "ok-after-csrf"

    def test_has_yandex_profile_cookies_checks_sqlite(self, tmp_path: Path) -> None:
        db_path = tmp_path / "Default" / "Network" / "Cookies"
        db_path.parent.mkdir(parents=True)
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE cookies (host_key TEXT, name TEXT, value TEXT)")
        conn.execute("INSERT INTO cookies VALUES ('.google.com', 'NID', '1')")
        conn.commit()
        conn.close()

        assert has_yandex_profile_cookies(tmp_path) is False

        conn = sqlite3.connect(db_path)
        conn.execute("INSERT INTO cookies VALUES ('.yandex.ru', 'yandexuid', '123')")
        conn.commit()
        conn.close()

        assert has_yandex_profile_cookies(tmp_path) is True
