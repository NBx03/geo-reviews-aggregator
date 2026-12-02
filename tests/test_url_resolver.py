"""Unit tests for map URL validation, short-link expansion, and canonical parsing."""

import httpx
import pytest

from reviews_agg.db.models import ProviderType
from reviews_agg.providers.base import InvalidUrlError, UrlResolutionError
from reviews_agg.providers.url_resolver import (
    build_google_place_url,
    ftid_to_cid,
    is_short_url,
    parse_canonical_url,
    resolve_url,
)


class TestParseCanonicalUrl:
    """Tests for synchronous canonical URL parsing across 2GIS, Google, and Yandex."""

    def test_2gis_full_url_with_tab_and_camera(self) -> None:
        url = "https://2gis.ru/novosibirsk/firm/141265769336625/tab/reviews?m=83.10,54.84/16"
        resolved = parse_canonical_url(url)

        assert resolved.provider == ProviderType.TWOGIS
        assert resolved.external_place_id == "141265769336625"
        assert resolved.canonical_url == url
        assert resolved.raw_url == url
        assert resolved.latitude is None
        assert resolved.longitude is None

    def test_2gis_kz_without_city_segment(self) -> None:
        url = "https://2gis.kz/firm/70000001055123456"
        resolved = parse_canonical_url(url)

        assert resolved.provider == ProviderType.TWOGIS
        assert resolved.external_place_id == "70000001055123456"

    def test_2gis_extracts_lon_lat_from_path_and_ignores_m_param(self) -> None:
        url = (
            "https://2gis.ru/novosibirsk/firm/70000001097251498/"
            "82.942606%2C55.010652/tab/reviews?m=82.941935%2C55.010307%2F17.08"
        )
        resolved = parse_canonical_url(url)

        assert resolved.provider == ProviderType.TWOGIS
        assert resolved.external_place_id == "70000001097251498"
        assert resolved.longitude == pytest.approx(82.942606)
        assert resolved.latitude == pytest.approx(55.010652)

    def test_google_prefers_pin_3d_4d_over_camera_at_coords_and_extracts_ftid(self) -> None:
        url = (
            "https://www.google.com/maps/place/Skuratov+Coffee/@54.8400,83.0900,17z/"
            "data=!3m1!4b1!4m6!3m5!1s0x42dfed1234567890:0xabcdef1234567890"
            "!8m2!3d54.845123!4d83.098765!16s%2Fg%2F11c5_test"
        )
        resolved = parse_canonical_url(url)

        assert resolved.provider == ProviderType.GOOGLE
        assert resolved.external_place_id == "0x42dfed1234567890:0xabcdef1234567890"
        assert resolved.latitude == pytest.approx(54.845123)
        assert resolved.longitude == pytest.approx(83.098765)

    def test_google_never_uses_camera_at_coords_when_3d_4d_missing(self) -> None:
        url = "https://www.google.ru/maps/place/Cafe/@55.7558,37.6173,17z?cid=123456789012345"
        resolved = parse_canonical_url(url)

        assert resolved.provider == ProviderType.GOOGLE
        assert resolved.external_place_id == "cid:123456789012345"
        assert resolved.latitude is None
        assert resolved.longitude is None

    def test_google_direct_cid_url_parsed_without_place_path(self) -> None:
        url = "https://www.google.com/maps?cid=15860386367886747232"
        resolved = parse_canonical_url(url)

        assert resolved.provider == ProviderType.GOOGLE
        assert resolved.external_place_id == "cid:15860386367886747232"

    def test_ftid_to_cid_preserves_64bit_precision(self) -> None:
        assert ftid_to_cid("0x42dfe6053ac00eed:0xdc1b695ea2566660") == "15860386367886747232"
        assert ftid_to_cid("ChIJ7Q7AOgXm30IRYGZWol5pG9w") is None
        assert ftid_to_cid("invalid") is None

    def test_build_google_place_url_uses_cid_and_locale_params(self) -> None:
        ftid_url = build_google_place_url(
            "0x42dfe6053ac00eed:0xdc1b695ea2566660",
            "https://www.google.com/maps/place/Old",
            locale="ru",
            gl="ru",
        )
        assert ftid_url == "https://www.google.com/maps?cid=15860386367886747232&hl=ru&gl=ru"

        cid_url = build_google_place_url(
            "cid:15860386367886747232",
            "https://www.google.com/maps?cid=15860386367886747232",
            locale="en",
            gl="us",
        )
        assert cid_url == "https://www.google.com/maps?cid=15860386367886747232&hl=en&gl=us"

        chij_url = build_google_place_url(
            "ChIJN1t_tDeuEmsRUsoyG83frY4",
            "https://www.google.com/maps/search/?api=1&query=Coffee&query_place_id=ChIJN1t_tDeuEmsRUsoyG83frY4&hl=en",
            locale="ru",
            gl="ru",
        )
        assert "hl=ru" in chij_url
        assert "gl=ru" in chij_url
        assert "query_place_id=ChIJN1t_tDeuEmsRUsoyG83frY4" in chij_url

    def test_google_chij_query_place_id_has_highest_priority(self) -> None:
        url = (
            "https://www.google.com/maps/search/?api=1&query=Coffee&"
            "query_place_id=ChIJN1t_tDeuEmsRUsoyG83frY4&cid=99999"
        )
        resolved = parse_canonical_url(url)

        assert resolved.provider == ProviderType.GOOGLE
        assert resolved.external_place_id == "ChIJN1t_tDeuEmsRUsoyG83frY4"

    def test_google_chij_19s_priority_over_ftid(self) -> None:
        url = (
            "https://maps.google.com/maps/place/Test/"
            "data=!4m6!3m5!1s0x42df0001:0x0002!8m2!3d54.845123!4d83.098765"
            "!19sChIJd8BlQ2BZwokRAFUEcm_qrcA"
        )
        resolved = parse_canonical_url(url)

        assert resolved.provider == ProviderType.GOOGLE
        assert resolved.external_place_id == "ChIJd8BlQ2BZwokRAFUEcm_qrcA"
        assert resolved.latitude == pytest.approx(54.845123)
        assert resolved.longitude == pytest.approx(83.098765)

    @pytest.mark.parametrize(
        ("url", "expected_id", "expected_lat", "expected_lon"),
        [
            (
                "https://yandex.ru/maps/org/skuratov_coffee/1234567890/reviews/",
                "1234567890",
                None,
                None,
            ),
            (
                "https://yandex.com/maps/org/1234567890/",
                "1234567890",
                None,
                None,
            ),
            (
                "https://yandex.kz/maps/213/moscow/?ll=37.61,55.75&oid=1234567890&z=16",
                "1234567890",
                55.75,
                37.61,
            ),
            (
                "https://yandex.by/maps/org/cafe/987654321/",
                "987654321",
                None,
                None,
            ),
            (
                "https://yandex.ru/maps/org/sushi_vostok/67009334690/?ll=82.960539%2C55.011985&z=15",
                "67009334690",
                55.011985,
                82.960539,
            ),
            (
                "https://maps.yandex.ru/?ll=82.960539%2C55.011985"
                "&poi%5Buri%5D=ymapsbm1%3A%2F%2Forg%3Foid%3D67009334690&z=16",
                "67009334690",
                55.011985,
                82.960539,
            ),
            (
                "https://yandex.com/maps/65/novosibirsk/?ll=82.904440,55.029952"
                "&poi[uri]=ymapsbm1://org?oid=209669242317",
                "209669242317",
                55.029952,
                82.904440,
            ),
            (
                "https://yandex.kz/maps/org/67009334690/",
                "67009334690",
                None,
                None,
            ),
        ],
    )
    def test_yandex_canonical_variants(
        self,
        url: str,
        expected_id: str,
        expected_lat: float | None,
        expected_lon: float | None,
    ) -> None:
        resolved = parse_canonical_url(url)

        assert resolved.provider == ProviderType.YANDEX
        assert resolved.external_place_id == expected_id
        assert resolved.canonical_url == f"https://yandex.ru/maps/org/{expected_id}/"
        assert resolved.latitude == (
            pytest.approx(expected_lat) if expected_lat is not None else None
        )
        assert resolved.longitude == (
            pytest.approx(expected_lon) if expected_lon is not None else None
        )

    @pytest.mark.parametrize(
        "bad_url",
        [
            "",
            "not-a-url",
            "ftp://2gis.ru/firm/12345",
            "https://example.com/firm/12345",
            "https://2gis.ru/novosibirsk/search/coffee",
            "https://www.google.com/maps/@55.75,37.61,15z",
            "https://www.google.com/search?q=coffee",
            "https://yandex.ru/maps/213/moscow/?ll=37.61,55.75&z=14",
        ],
    )
    def test_invalid_urls_raise_invalid_url_error(self, bad_url: str) -> None:
        with pytest.raises(InvalidUrlError) as exc_info:
            parse_canonical_url(bad_url)
        assert exc_info.value.code == "INVALID_URL"


class TestShortUrlDetectionAndResolution:
    """Tests for short URL detection and async redirect expansion with MockTransport."""

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://go.2gis.com/abc123", True),
            ("https://maps.app.goo.gl/xyz789", True),
            ("https://goo.gl/maps/xyz789", True),
            ("https://g.page/skuratov-coffee", True),
            ("https://yandex.ru/maps/-/CDuVz2N2", True),
            ("https://yandex.kz/maps/-/CDuVz2N2", True),
            ("https://ya.cc/t/abc123", True),
            ("https://2gis.ru/novosibirsk/firm/141265769336625", False),
            ("https://yandex.ru/maps/org/skuratov_coffee/1234567890/", False),
            ("https://www.google.com/maps/place/Test/?cid=123", False),
        ],
    )
    def test_is_short_url(self, url: str, expected: bool) -> None:
        assert is_short_url(url) is expected

    @pytest.mark.parametrize(
        ("short_url", "target_url", "expected_provider", "expected_id"),
        [
            (
                "https://go.2gis.com/short1",
                "https://2gis.ru/novosibirsk/firm/141265769336625/tab/reviews",
                ProviderType.TWOGIS,
                "141265769336625",
            ),
            (
                "https://maps.app.goo.gl/short2",
                "https://www.google.com/maps/place/Coffee/@54.84,83.09,17z/data=!3m1!4b1!4m6!3m5!1s0x42df:0x1234!8m2!3d54.845123!4d83.098765",
                ProviderType.GOOGLE,
                "0x42df:0x1234",
            ),
            (
                "https://yandex.ru/maps/-/CDuVz2N2",
                "https://yandex.ru/maps/org/skuratov_coffee/1234567890/reviews/",
                ProviderType.YANDEX,
                "1234567890",
            ),
        ],
    )
    async def test_resolve_short_urls_via_mock_redirect(
        self,
        short_url: str,
        target_url: str,
        expected_provider: ProviderType,
        expected_id: str,
    ) -> None:
        observed_methods: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            observed_methods.append(request.method)
            if str(request.url) == short_url:
                return httpx.Response(302, headers={"Location": target_url})
            if str(request.url) == target_url:
                return httpx.Response(200, text="ok")
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            resolved = await resolve_url(short_url, client=client)

        assert observed_methods == ["GET", "GET"]
        assert resolved.provider == expected_provider
        assert resolved.external_place_id == expected_id
        assert resolved.raw_url == short_url
        if expected_provider == ProviderType.YANDEX:
            assert resolved.canonical_url == f"https://yandex.ru/maps/org/{expected_id}/"
        else:
            assert resolved.canonical_url == target_url

    async def test_resolve_short_url_network_error_raises_url_resolution_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("Connection failed", request=request)

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            with pytest.raises(UrlResolutionError) as exc_info:
                await resolve_url("https://go.2gis.com/broken", client=client)

        assert exc_info.value.code == "URL_RESOLUTION_FAILED"

    async def test_resolve_short_url_http_error_raises_url_resolution_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, request=request)

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            with pytest.raises(UrlResolutionError) as exc_info:
                await resolve_url("https://maps.app.goo.gl/unavailable", client=client)

        assert exc_info.value.code == "URL_RESOLUTION_FAILED"

    async def test_yandex_short_url_403_falls_back_to_playwright(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from reviews_agg.providers import url_resolver

        short_url = "https://yandex.ru/maps/-/CXwENFLh"
        expanded = (
            "https://yandex.ru/maps/org/sushi_vostok/67009334690/"
            "?ll=82.960539%2C55.011985&utm_source=share&z=15"
        )

        async def _fake_pw(url: str, *, timeout_sec: float) -> str:
            assert url == short_url
            return expanded

        monkeypatch.setattr(url_resolver, "_expand_yandex_short_url_playwright", _fake_pw)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403, request=request)

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            resolved = await resolve_url(short_url, client=client)

        assert resolved.provider == ProviderType.YANDEX
        assert resolved.external_place_id == "67009334690"
        assert resolved.latitude == pytest.approx(55.011985)
        assert resolved.longitude == pytest.approx(82.960539)
