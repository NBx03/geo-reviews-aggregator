"""URL validation, short-link expansion, and canonical parser for map providers."""

import contextlib
import re
from urllib.parse import parse_qs, parse_qsl, unquote, urlencode, urlparse, urlunparse

import httpx

from reviews_agg.config import settings
from reviews_agg.db.models import ProviderType
from reviews_agg.providers.base import (
    InvalidUrlError,
    ResolvedLocationUrl,
    UrlResolutionError,
)

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_TWOGIS_HOST_RE = re.compile(r"^(?:www\.)?2gis\.[a-z]{2,}(?:\.[a-z]{2,})?$")
_TWOGIS_FIRM_RE = re.compile(r"/firm/(\d+)")
_TWOGIS_FIRM_COORDS_RE = re.compile(r"/firm/\d+/(-?\d+\.\d+),(-?\d+\.\d+)")

_GOOGLE_HOST_RE = re.compile(r"^(?:www\.|maps\.)?google\.[a-z]{2,}(?:\.[a-z]{2,})?$")
_GOOGLE_COORDS_RE = re.compile(r"!3d(-?\d+\.\d+)!4d(-?\d+\.\d+)")
_GOOGLE_CHIJ_PARAM_RE = re.compile(r"^(ChIJ[A-Za-z0-9_-]+)$")
_GOOGLE_CHIJ_DATA_RE = re.compile(r"!19s(ChIJ[A-Za-z0-9_-]+)")
_GOOGLE_FTID_RE = re.compile(r"!1s(0x[0-9a-fA-F]+:0x[0-9a-fA-F]+)")
_GOOGLE_EXACT_FTID_RE = re.compile(r"^0x[0-9a-fA-F]+:(0x[0-9a-fA-F]+)$")
_NUMERIC_ID_RE = re.compile(r"^(\d+)$")


def ftid_to_cid(ftid: str) -> str | None:
    """Convert a Google Maps ftid ('0xpart1:0xpart2') into exact 64-bit decimal CID."""
    match = _GOOGLE_EXACT_FTID_RE.match(ftid.strip())
    if not match:
        return None
    return str(int(match.group(1), 16))


def build_google_place_url(
    external_place_id: str,
    canonical_url: str,
    *,
    locale: str = "ru",
    gl: str = "ru",
) -> str:
    """Build a direct Google Maps place URL preferring exact 64-bit CID with hl/gl params."""
    clean_id = external_place_id.strip()
    cid = ftid_to_cid(clean_id)
    if cid is not None:
        return f"https://www.google.com/maps?cid={cid}&hl={locale}&gl={gl}"
    if clean_id.startswith("cid:") and clean_id[4:].isdigit():
        return f"https://www.google.com/maps?cid={clean_id[4:]}&hl={locale}&gl={gl}"

    parsed = urlparse(canonical_url)
    params = [
        (k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k not in {"hl", "gl"}
    ]
    params.extend([("hl", locale), ("gl", gl)])
    return urlunparse(parsed._replace(query=urlencode(params)))


_YANDEX_HOSTS = frozenset({"yandex.ru", "yandex.com", "yandex.by", "yandex.kz"})
_YANDEX_ORG_RE = re.compile(r"/org/(?:[^/]+/)?(\d+)")
_YANDEX_POI_OID_RE = re.compile(r"(?:^|[?&])oid=(\d+)(?:&|$)")
_YANDEX_LL_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$")


def _normalize_host(netloc: str) -> str:
    host = netloc.lower().split(":", 1)[0]
    return host.removeprefix("www.")


def _validate_http_url(url: str) -> tuple[str, str]:
    cleaned = url.strip()
    if not cleaned:
        raise InvalidUrlError("URL must not be empty.")
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise InvalidUrlError(f"Invalid HTTP(S) URL: {url!r}")
    return cleaned, _normalize_host(parsed.netloc)


def is_short_url(url: str) -> bool:
    """Return True if the URL is a known short/redirect link for 2GIS, Google, or Yandex."""
    cleaned, host = _validate_http_url(url)
    parsed = urlparse(cleaned)
    path = parsed.path

    if host == "go.2gis.com":
        return True
    if host in {"maps.app.goo.gl", "g.page"}:
        return True
    if host == "goo.gl" and path.startswith("/maps"):
        return True
    if host == "ya.cc":
        return True

    base_yandex_host = host.removeprefix("maps.")
    if base_yandex_host in _YANDEX_HOSTS and (path.startswith("/maps/-/") or path == "/maps/-"):
        return True

    return False


def _is_yandex_short_url(url: str) -> bool:
    _, host = _validate_http_url(url)
    path = urlparse(url).path
    if host == "ya.cc":
        return True
    base_yandex_host = host.removeprefix("maps.")
    return base_yandex_host in _YANDEX_HOSTS and (path.startswith("/maps/-/") or path == "/maps/-")


async def _expand_yandex_short_url_playwright(url: str, *, timeout_sec: float) -> str:
    """Resolve a Yandex Maps short link via headless Chromium when httpx hits 403/captcha."""
    from playwright.async_api import async_playwright

    timeout_ms = max(5000, int(timeout_sec * 1000))
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        try:
            context = await browser.new_context(
                user_agent=DEFAULT_USER_AGENT,
                locale="ru-RU",
            )
            page = await context.new_page()
            response = await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            if "/maps/-" in page.url:
                with contextlib.suppress(Exception):
                    await page.wait_for_url(lambda u: "/maps/-" not in u, timeout=5000)
            final_url = page.url
            status = response.status if response is not None else None
            if (
                "showcaptcha" in final_url
                or is_short_url(final_url)
                or (status is not None and status >= 400)
            ):
                raise UrlResolutionError(
                    f"Failed to expand Yandex short URL {url!r} via Playwright "
                    f"(status={status}, url={final_url!r})."
                )
            return final_url
        except UrlResolutionError:
            raise
        except Exception as exc:
            raise UrlResolutionError(
                f"Failed to expand Yandex short URL {url!r} via Playwright: {exc}"
            ) from exc
        finally:
            await browser.close()


async def expand_short_url(
    url: str,
    *,
    client: httpx.AsyncClient | None = None,
    timeout_sec: float | None = None,
) -> str:
    """Follow HTTP redirects via streaming GET and return the final resolved URL."""
    cleaned, _ = _validate_http_url(url)
    effective_timeout = (
        timeout_sec if timeout_sec is not None else settings.DEFAULT_REQUEST_TIMEOUT_SEC
    )
    headers = {"User-Agent": DEFAULT_USER_AGENT}
    is_yandex_short = _is_yandex_short_url(cleaned)

    try:
        if client is not None:
            async with client.stream(
                "GET",
                cleaned,
                headers=headers,
                follow_redirects=True,
            ) as response:
                response.raise_for_status()
                final_url = str(response.url)
        else:
            async with httpx.AsyncClient(
                follow_redirects=True,
                timeout=effective_timeout,
            ) as owned_client:
                async with owned_client.stream("GET", cleaned, headers=headers) as response:
                    response.raise_for_status()
                    final_url = str(response.url)

        if is_yandex_short and ("showcaptcha" in final_url or is_short_url(final_url)):
            return await _expand_yandex_short_url_playwright(
                cleaned, timeout_sec=effective_timeout
            )
        return final_url
    except httpx.HTTPStatusError as exc:
        if is_yandex_short and exc.response.status_code in {403, 429}:
            return await _expand_yandex_short_url_playwright(
                cleaned, timeout_sec=effective_timeout
            )
        raise UrlResolutionError(f"Failed to expand short URL {cleaned!r}: {exc}") from exc
    except httpx.HTTPError as exc:
        raise UrlResolutionError(f"Failed to expand short URL {cleaned!r}: {exc}") from exc


def _parse_2gis(canonical_url: str, raw_url: str) -> ResolvedLocationUrl:
    parsed = urlparse(canonical_url)
    unquoted_path = unquote(parsed.path)
    match = _TWOGIS_FIRM_RE.search(unquoted_path)
    if not match:
        raise InvalidUrlError(f"Could not extract 2GIS firm ID from URL: {canonical_url!r}")
    if len(match.group(1)) > 255:
        raise InvalidUrlError("2GIS firm ID exceeds maximum length of 255 characters.")

    latitude: float | None = None
    longitude: float | None = None
    coords_match = _TWOGIS_FIRM_COORDS_RE.search(unquoted_path)
    if coords_match:
        longitude = float(coords_match.group(1))
        latitude = float(coords_match.group(2))

    return ResolvedLocationUrl(
        provider=ProviderType.TWOGIS,
        raw_url=raw_url,
        canonical_url=canonical_url,
        external_place_id=match.group(1),
        latitude=latitude,
        longitude=longitude,
    )


def _parse_google(canonical_url: str, raw_url: str) -> ResolvedLocationUrl:
    parsed = urlparse(canonical_url)
    unquoted = unquote(canonical_url)
    query_params = parse_qs(parsed.query)

    place_id: str | None = None

    for candidate in query_params.get("query_place_id", []):
        chij_match = _GOOGLE_CHIJ_PARAM_RE.match(candidate)
        if chij_match:
            place_id = chij_match.group(1)
            break

    if place_id is None:
        chij_data_match = _GOOGLE_CHIJ_DATA_RE.search(unquoted)
        if chij_data_match:
            place_id = chij_data_match.group(1)

    if place_id is None:
        ftid_match = _GOOGLE_FTID_RE.search(unquoted)
        if ftid_match:
            place_id = ftid_match.group(1)

    if place_id is None:
        for candidate in query_params.get("cid", []):
            cid_match = _NUMERIC_ID_RE.match(candidate)
            if cid_match:
                place_id = f"cid:{cid_match.group(1)}"
                break

    if place_id is None:
        raise InvalidUrlError(f"Could not extract Google Maps place ID from URL: {canonical_url!r}")
    if len(place_id) > 255:
        raise InvalidUrlError("Google Maps place ID exceeds maximum length of 255 characters.")

    latitude: float | None = None
    longitude: float | None = None
    coords_match = _GOOGLE_COORDS_RE.search(unquoted)
    if coords_match:
        latitude = float(coords_match.group(1))
        longitude = float(coords_match.group(2))

    return ResolvedLocationUrl(
        provider=ProviderType.GOOGLE,
        raw_url=raw_url,
        canonical_url=canonical_url,
        external_place_id=place_id,
        latitude=latitude,
        longitude=longitude,
    )


def _extract_yandex_oid_from_poi_uri(poi_uri: str) -> str | None:
    decoded = unquote(poi_uri).strip()
    if not decoded:
        return None
    inner_query = urlparse(decoded).query
    for candidate in parse_qs(inner_query).get("oid", []):
        oid_match = _NUMERIC_ID_RE.match(candidate)
        if oid_match:
            return oid_match.group(1)
    regex_match = _YANDEX_POI_OID_RE.search(decoded)
    return regex_match.group(1) if regex_match else None


def _parse_yandex(canonical_url: str, raw_url: str) -> ResolvedLocationUrl:
    parsed = urlparse(canonical_url)
    query_params = parse_qs(parsed.query)

    org_id: str | None = None
    org_match = _YANDEX_ORG_RE.search(parsed.path)
    if org_match:
        org_id = org_match.group(1)

    if org_id is None:
        for poi_candidate in query_params.get("poi[uri]", []):
            extracted = _extract_yandex_oid_from_poi_uri(poi_candidate)
            if extracted is not None:
                org_id = extracted
                break

    if org_id is None:
        for candidate in query_params.get("oid", []):
            oid_match = _NUMERIC_ID_RE.match(candidate)
            if oid_match:
                org_id = oid_match.group(1)
                break

    if org_id is None:
        raise InvalidUrlError(
            f"Could not extract Yandex Maps organization ID from URL: {canonical_url!r}"
        )
    if len(org_id) > 255:
        raise InvalidUrlError(
            "Yandex Maps organization ID exceeds maximum length of 255 characters."
        )

    latitude: float | None = None
    longitude: float | None = None
    for ll_candidate in query_params.get("ll", []):
        ll_match = _YANDEX_LL_RE.match(ll_candidate)
        if ll_match:
            longitude = float(ll_match.group(1))
            latitude = float(ll_match.group(2))
            break

    normalized_canonical = f"https://yandex.ru/maps/org/{org_id}/"
    return ResolvedLocationUrl(
        provider=ProviderType.YANDEX,
        raw_url=raw_url,
        canonical_url=normalized_canonical,
        external_place_id=org_id,
        latitude=latitude,
        longitude=longitude,
    )


def parse_canonical_url(
    canonical_url: str,
    raw_url: str | None = None,
) -> ResolvedLocationUrl:
    """Parse provider, place ID, and optional pin coordinates from a canonical map URL."""
    cleaned_canonical, host = _validate_http_url(canonical_url)
    effective_raw = raw_url.strip() if raw_url is not None else cleaned_canonical
    parsed = urlparse(cleaned_canonical)

    if _TWOGIS_HOST_RE.match(host):
        return _parse_2gis(cleaned_canonical, effective_raw)

    if _GOOGLE_HOST_RE.match(host) and (
        host.startswith("maps.google.") or parsed.path.startswith("/maps")
    ):
        return _parse_google(cleaned_canonical, effective_raw)

    base_yandex_host = host.removeprefix("maps.")
    if base_yandex_host in _YANDEX_HOSTS and (
        host.startswith("maps.yandex.") or parsed.path.startswith("/maps")
    ):
        return _parse_yandex(cleaned_canonical, effective_raw)

    raise InvalidUrlError(f"Unsupported map provider URL: {canonical_url!r}")


async def resolve_url(
    raw_url: str,
    *,
    client: httpx.AsyncClient | None = None,
    timeout_sec: float | None = None,
) -> ResolvedLocationUrl:
    """Resolve a raw (possibly shortened) map URL into a canonical ResolvedLocationUrl."""
    cleaned_raw, _ = _validate_http_url(raw_url)
    canonical_url = (
        await expand_short_url(cleaned_raw, client=client, timeout_sec=timeout_sec)
        if is_short_url(cleaned_raw)
        else cleaned_raw
    )
    return parse_canonical_url(canonical_url, raw_url=cleaned_raw)
