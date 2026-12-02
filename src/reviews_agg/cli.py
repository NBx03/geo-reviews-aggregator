"""Typer CLI with Rich output for managing and syncing geo-review locations."""

import asyncio
import json
import logging
import os
import shutil
from collections.abc import Coroutine
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlparse
from uuid import UUID

import httpx
import typer
from rich.console import Console
from rich.logging import RichHandler
from rich.panel import Panel
from rich.table import Table
from sqlalchemy import func, select, text

from reviews_agg.config import settings
from reviews_agg.db.models import (
    Location,
    Organization,
    ProviderType,
    Review,
    SyncMode,
    SyncStatus,
)
from reviews_agg.db.session import async_session_factory, engine
from reviews_agg.providers.base import ProviderError
from reviews_agg.providers.google import has_saved_auth_session
from reviews_agg.providers.url_resolver import DEFAULT_USER_AGENT
from reviews_agg.providers.yandex import has_yandex_profile_cookies
from reviews_agg.repositories import (
    get_location_with_sources,
    list_locations,
    list_reviews,
    list_sync_runs,
)
from reviews_agg.services import AnalyticsService, SyncService

app = typer.Typer(
    name="reviews-agg",
    help="Aggregate and inspect reviews across 2GIS, Google Maps, and Yandex Maps.",
    no_args_is_help=True,
)
auth_app = typer.Typer(
    name="auth",
    help="Manage persistent browser authentication profiles.",
    no_args_is_help=True,
)
app.add_typer(auth_app, name="auth")
console = Console()
err_console = Console(stderr=True)


def _detect_system_browser_channel() -> str | None:
    """Detect installed Chrome or Edge channel for Google sign-in."""
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    chrome_candidates = [
        shutil.which("chrome"),
        shutil.which("google-chrome"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        str(Path(local_app_data) / "Google" / "Chrome" / "Application" / "chrome.exe")
        if local_app_data
        else "",
    ]
    for path in chrome_candidates:
        if path and Path(path).is_file():
            return "chrome"

    edge_candidates = [
        shutil.which("msedge"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    for path in edge_candidates:
        if path and Path(path).is_file():
            return "msedge"

    return None


def _resolve_google_channel(explicit_channel: str | None = None) -> tuple[str | None, str]:
    if explicit_channel is not None:
        normalized = explicit_channel.strip().lower()
        if normalized == "chromium":
            return None, "explicit: bundled chromium"
        if normalized in {"chrome", "msedge"}:
            return normalized, f"explicit: {normalized}"
        raise typer.BadParameter("Channel must be one of: chrome, msedge, chromium.")

    if settings.GOOGLE_PLAYWRIGHT_CHANNEL:
        return (
            settings.GOOGLE_PLAYWRIGHT_CHANNEL,
            f"configured: {settings.GOOGLE_PLAYWRIGHT_CHANNEL}",
        )

    detected = _detect_system_browser_channel()
    if detected:
        return detected, f"auto-detected: {detected}"
    return None, "auto-detected: bundled chromium"


def _configure_logging(verbose: bool) -> None:
    level_name = "DEBUG" if verbose else settings.LOG_LEVEL.upper()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(message)s",
        datefmt="[%X]",
        handlers=[RichHandler(console=err_console, rich_tracebacks=True)],
        force=True,
    )
    if not verbose:
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)


def _run_async[T](coro: Coroutine[Any, Any, T]) -> T:
    async def _runner() -> T:
        try:
            return await coro
        finally:
            await engine.dispose()

    return asyncio.run(_runner())


def _parse_uuid(value: str) -> UUID:
    try:
        return UUID(value)
    except ValueError as exc:
        err_console.print(f"[red]Invalid location UUID:[/red] {value}")
        raise typer.Exit(code=1) from exc


def _status_style(status: SyncStatus | None) -> str:
    if status == SyncStatus.SUCCESS:
        return "[green]success[/green]"
    if status == SyncStatus.PARTIAL:
        return "[yellow]partial[/yellow]"
    if status == SyncStatus.FAILED:
        return "[red]failed[/red]"
    return "[dim]-[/dim]"


@app.callback()
def main(
    verbose: Annotated[
        bool,
        typer.Option("--verbose", "-v", help="Enable DEBUG logging output."),
    ] = False,
) -> None:
    """Configure CLI logging."""
    _configure_logging(verbose)


@app.command("add-location")
def add_location(
    org: Annotated[str, typer.Option("--org", help="Organization name.")],
    name: Annotated[str, typer.Option("--name", help="Location/branch name.")],
    urls: Annotated[
        list[str],
        typer.Option("--url", help="Map listing URL (can be passed multiple times)."),
    ],
    address: Annotated[
        str | None,
        typer.Option("--address", help="Optional street address."),
    ] = None,
) -> None:
    """Create a location and attach resolved map provider URLs."""

    async def _op() -> tuple[Any, list[Any]]:
        service = SyncService(async_session_factory)
        return await service.add_location_with_urls(
            org_name=org,
            location_name=name,
            urls=urls,
            address=address,
        )

    try:
        location, sources = _run_async(_op())
    except (ProviderError, ValueError) as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    console.print(
        Panel(
            f"[bold]Location ID:[/bold] {location.id}\n"
            f"[bold]Name:[/bold] {location.name}\n"
            f"[bold]Address:[/bold] {location.address or '-'}",
            title="Location Added",
            border_style="green",
        )
    )

    table = Table(title="Attached Sources")
    table.add_column("Provider", style="cyan")
    table.add_column("External Place ID")
    table.add_column("Coordinates")
    table.add_column("Canonical URL")
    for src in sources:
        coords = (
            f"{src.latitude:.6f}, {src.longitude:.6f}"
            if src.latitude is not None and src.longitude is not None
            else "-"
        )
        table.add_row(
            src.provider.value,
            src.external_place_id or "-",
            coords,
            src.canonical_url or src.raw_url,
        )
    console.print(table)


@app.command("list-locations")
def list_locations_cmd() -> None:
    """List all registered locations and their aggregate metrics."""

    async def _op() -> list[Any]:
        async with async_session_factory() as session:
            return await list_locations(session)

    locations = _run_async(_op())
    table = Table(title="Locations")
    table.add_column("ID", style="bold")
    table.add_column("Organization")
    table.add_column("Location")
    table.add_column("Weighted Rating", justify="right")
    table.add_column("Ratings / Reviews", justify="right")
    table.add_column("Providers")
    table.add_column("Warnings", justify="right")

    for loc in locations:
        providers_str = ", ".join(sorted(src.provider.value for src in loc.sources)) or "-"
        is_synced = bool(loc.sources) and not all(src.last_synced_at is None for src in loc.sources)
        if not is_synced:
            rating_str = "[yellow]not synced[/yellow]"
        elif loc.weighted_rating is not None:
            rating_str = f"{loc.weighted_rating:.2f}"
        else:
            rating_str = "-"
        warn_count = len(loc.validation_warnings)
        warn_str = f"[yellow]{warn_count}[/yellow]" if warn_count else "0"
        table.add_row(
            str(loc.id),
            loc.organization.name,
            loc.name,
            rating_str,
            f"{loc.total_ratings_count} / {loc.total_reviews_count}",
            providers_str,
            warn_str,
        )
    console.print(table)


@app.command("sync")
def sync_cmd(
    location_id: Annotated[str, typer.Argument(help="Location UUID.")],
    mode: Annotated[SyncMode, typer.Option("--mode", help="Sync mode.")] = SyncMode.DELTA,
    providers: Annotated[
        list[ProviderType] | None,
        typer.Option("--provider", help="Filter specific providers to sync."),
    ] = None,
    max_reviews: Annotated[
        int | None,
        typer.Option("--max-reviews", min=1, help="Max reviews per provider."),
    ] = None,
    time_budget: Annotated[
        float | None,
        typer.Option("--time-budget", min=0.1, help="Soft per-source time budget in seconds."),
    ] = None,
) -> None:
    """Synchronize reviews and ratings for a location."""
    loc_uuid = _parse_uuid(location_id)

    async def _op() -> Any:
        service = SyncService(async_session_factory)
        return await service.sync_location(
            loc_uuid,
            providers=providers,
            mode=mode,
            max_reviews=max_reviews,
            time_budget_sec=time_budget,
        )

    try:
        report = _run_async(_op())
    except ValueError as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    table = Table(title=f"Sync Report ({report.location_id})")
    table.add_column("Provider", style="cyan")
    table.add_column("Status")
    table.add_column("Rating", justify="right")
    table.add_column("Ratings / Reviews", justify="right")
    table.add_column("Fetched / Ins / Upd", justify="right")
    table.add_column("Pages / Stop")
    table.add_column("Duration", justify="right")
    table.add_column("Error")

    for src in report.sources:
        rating_str = f"{src.rating}" if src.rating is not None else "-"
        counts_str = (
            f"{src.ratings_count if src.ratings_count is not None else '-'} / "
            f"{src.reviews_count if src.reviews_count is not None else '-'}"
        )
        delta_str = f"{src.fetched} / {src.inserted} / {src.updated}"
        pages_stop = (
            f"{src.pages_processed} ({src.stop_reason or '-'})"
            if src.pages_processed or src.stop_reason
            else "-"
        )
        error_str = (
            f"{src.error_code}: {src.error_message}" if src.error_code or src.error_message else "-"
        )
        table.add_row(
            src.provider.value,
            _status_style(src.status),
            rating_str,
            counts_str,
            delta_str,
            pages_stop,
            f"{src.duration_ms} ms",
            error_str,
        )
    console.print(table)

    weighted_str = f"{report.weighted_rating:.2f}" if report.weighted_rating is not None else "-"
    console.print(
        Panel(
            f"[bold]Overall Status:[/bold] {_status_style(report.overall_status)}\n"
            f"[bold]Weighted Rating:[/bold] {weighted_str}\n"
            f"[bold]Total Ratings / Reviews:[/bold] "
            f"{report.total_ratings_count} / {report.total_reviews_count}",
            title="Location Summary",
            border_style="blue",
        )
    )

    if report.warnings:
        warning_lines = "\n".join(f"- [{w.code}] {w.message}" for w in report.warnings)
        console.print(
            Panel(
                warning_lines,
                title="Geo Validation Warnings",
                border_style="yellow",
            )
        )


@app.command("show")
def show_cmd(
    location_id: Annotated[str, typer.Argument(help="Location UUID.")],
    limit: Annotated[
        int,
        typer.Option("--limit", min=1, help="Number of reviews to display."),
    ] = 10,
    provider: Annotated[
        ProviderType | None,
        typer.Option("--provider", help="Filter reviews by provider."),
    ] = None,
    min_rating: Annotated[
        int | None,
        typer.Option("--min-rating", min=1, max=5, help="Minimum star rating (1-5)."),
    ] = None,
    has_reply: Annotated[
        bool,
        typer.Option("--has-reply", help="Show only reviews with official replies."),
    ] = False,
) -> None:
    """Display location summary and formatted reviews."""
    loc_uuid = _parse_uuid(location_id)

    async def _op() -> tuple[Any, list[Any], int]:
        async with async_session_factory() as session:
            loc = await get_location_with_sources(session, loc_uuid)
            if loc is None:
                raise ValueError(f"Location {loc_uuid} was not found.")
            items, total = await list_reviews(
                session,
                loc_uuid,
                provider=provider,
                rating_min=min_rating,
                has_reply=True if has_reply else None,
                limit=limit,
            )
            return loc, items, total

    try:
        location, items, total_count = _run_async(_op())
    except ValueError as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    weighted_str = (
        f"{location.weighted_rating:.2f}" if location.weighted_rating is not None else "-"
    )
    console.print(
        Panel(
            f"[bold]Organization:[/bold] {location.organization.name}\n"
            f"[bold]Location:[/bold] {location.name}\n"
            f"[bold]Weighted Rating:[/bold] {weighted_str} "
            f"({location.total_ratings_count} ratings, {location.total_reviews_count} reviews)\n"
            f"[bold]Matching Reviews:[/bold] {total_count}",
            title=f"Location {location.id}",
            border_style="cyan",
        )
    )

    if not items:
        console.print("[dim]No reviews match the selected filters.[/dim]")
        return

    for review, rev_provider in items:
        stars = "★" * review.rating + "☆" * (5 - review.rating)
        dt_str = (
            review.published_at.strftime("%Y-%m-%d %H:%M")
            if review.published_at is not None
            else "-"
        )
        badges = review.author_meta.get("badges") or []
        level = review.author_meta.get("level")
        meta_parts = [p for p in [level, *badges] if p]
        meta_str = f" [dim]({', '.join(meta_parts)})[/dim]" if meta_parts else ""
        author_display = (review.author_name or "Anonymous") + meta_str

        lines = [
            f"[bold cyan]{rev_provider.value}[/bold cyan] | [yellow]{stars}[/yellow] | "
            f"[dim]{dt_str}[/dim]",
            f"[bold]Author:[/bold] {author_display}",
            review.text or "[dim]<no text>[/dim]",
        ]
        if review.photos:
            lines.append(f"[dim]Photos: {len(review.photos)}[/dim]")
        if review.official_reply:
            reply_author = review.official_reply.get("author_name") or "Business reply"
            reply_text = review.official_reply.get("text") or ""
            lines.append(f"[green]Reply ({reply_author}):[/green] {reply_text}")

        console.print(Panel("\n".join(lines), border_style="dim"))


@app.command("history")
def history_cmd(
    location_id: Annotated[str, typer.Argument(help="Location UUID.")],
    limit: Annotated[int, typer.Option("--limit", min=1, help="Max runs to show.")] = 10,
) -> None:
    """Show recent synchronization runs for a location."""
    loc_uuid = _parse_uuid(location_id)

    async def _op() -> list[Any]:
        async with async_session_factory() as session:
            loc = await get_location_with_sources(session, loc_uuid)
            if loc is None:
                raise ValueError(f"Location {loc_uuid} was not found.")
            return await list_sync_runs(session, loc_uuid, limit=limit)

    try:
        runs = _run_async(_op())
    except ValueError as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    table = Table(title=f"Sync History ({loc_uuid})")
    table.add_column("Started At")
    table.add_column("Provider", style="cyan")
    table.add_column("Mode")
    table.add_column("Status")
    table.add_column("Fetched / Ins / Upd", justify="right")
    table.add_column("Duration", justify="right")
    table.add_column("Error")

    for run, rev_provider in runs:
        err = (
            f"{run.error_code}: {run.error_message}" if run.error_code or run.error_message else "-"
        )
        table.add_row(
            run.started_at.strftime("%Y-%m-%d %H:%M:%S"),
            rev_provider.value,
            run.mode.value,
            _status_style(run.status),
            f"{run.fetched_count} / {run.inserted_count} / {run.updated_count}",
            f"{run.duration_ms} ms",
            err,
        )
    console.print(table)


@app.command("export")
def export_cmd(
    location_id: Annotated[str, typer.Argument(help="Location UUID.")],
    output: Annotated[
        Path | None,
        typer.Option("--output", "-o", help="Write JSON output to file instead of stdout."),
    ] = None,
    limit: Annotated[int, typer.Option("--limit", min=1, help="Max reviews to export.")] = 100,
) -> None:
    """Export normalized location summary and reviews as JSON."""
    loc_uuid = _parse_uuid(location_id)

    async def _op() -> dict[str, Any]:
        service = SyncService(async_session_factory)
        return await service.export_location_payload(loc_uuid, limit=limit)

    try:
        payload = _run_async(_op())
    except ValueError as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    serialized = json.dumps(payload, ensure_ascii=False, indent=2)
    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(serialized, encoding="utf-8")
        console.print(f"[green]Exported JSON to[/green] {output}")
    else:
        print(serialized)


@app.command("doctor")
def doctor_cmd() -> None:
    """Run environment, database, configuration, and 2GIS API diagnostics."""
    parsed_db = urlparse(settings.DATABASE_URL)
    db_target = f"{parsed_db.hostname or 'localhost'}:{parsed_db.port or 5432}"

    async def _run_checks() -> tuple[list[tuple[str, str, str]], bool]:
        rows: list[tuple[str, str, str]] = []
        db_ok = False

        try:
            async with async_session_factory() as session:
                await session.execute(text("SELECT 1"))
                rev = (
                    await session.execute(text("SELECT version_num FROM alembic_version LIMIT 1"))
                ).scalar_one_or_none()
                org_cnt = int(
                    (await session.execute(select(func.count(Organization.id)))).scalar_one()
                )
                loc_cnt = int((await session.execute(select(func.count(Location.id)))).scalar_one())
                rev_cnt = int((await session.execute(select(func.count(Review.id)))).scalar_one())
            db_ok = True
            rows.append(("PostgreSQL", "[green]OK[/green]", f"Connected ({db_target})"))
            rows.append(
                (
                    "Alembic Revision",
                    "[green]OK[/green]" if rev else "[yellow]WARN[/yellow]",
                    str(rev or "not initialized"),
                )
            )
            rows.append(
                (
                    "Database Records",
                    "[green]OK[/green]",
                    f"orgs={org_cnt}, locations={loc_cnt}, reviews={rev_cnt}",
                )
            )
        except Exception as exc:
            rows.append(("PostgreSQL", "[red]FAIL[/red]", f"{db_target}: {exc}"))

        catalog_status = "configured" if settings.TWOGIS_CATALOG_API_KEY else "not set"
        rows.append(
            (
                "TWOGIS_CATALOG_API_KEY",
                "[green]OK[/green]" if settings.TWOGIS_CATALOG_API_KEY else "[yellow]WARN[/yellow]",
                catalog_status,
            )
        )
        rows.append(
            (
                "GEO_MISMATCH_THRESHOLD_METERS",
                "[green]OK[/green]",
                f"{settings.GEO_MISMATCH_THRESHOLD_METERS:g} m",
            )
        )

        profile_dir = Path(settings.GOOGLE_PLAYWRIGHT_PROFILE_DIR)
        if has_saved_auth_session(profile_dir):
            rows.append(
                (
                    "Google Playwright Profile",
                    "[green]OK[/green]",
                    f"session saved in {settings.GOOGLE_PLAYWRIGHT_PROFILE_DIR}",
                )
            )
        else:
            rows.append(
                (
                    "Google Playwright Profile",
                    "[yellow]WARN[/yellow]",
                    "anonymous mode — Limited View caps reviews to 5; "
                    "run 'reviews-agg auth google'",
                )
            )

        _, channel_desc = _resolve_google_channel()
        rows.append(("Google Browser Channel", "[green]OK[/green]", channel_desc))
        yandex_profile_dir = Path(settings.YANDEX_PLAYWRIGHT_PROFILE_DIR)
        if has_yandex_profile_cookies(yandex_profile_dir):
            rows.append(
                (
                    "Yandex Maps Provider",
                    "[green]OK[/green]",
                    f"persistent profile ready ({settings.YANDEX_PLAYWRIGHT_PROFILE_DIR})",
                )
            )
        else:
            rows.append(
                (
                    "Yandex Maps Provider",
                    "[green]OK[/green]",
                    "fresh profile — run 'reviews-agg auth yandex' if SmartCaptcha appears",
                )
            )

        try:
            from reviews_agg.providers import TwoGisProvider

            public_key = TwoGisProvider().api_key
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(
                    "https://public-api.reviews.2gis.com/2.0/objects/70000001097251498/ratings",
                    params={"locale": "ru_RU", "key": public_key},
                )
            if resp.status_code == 200:
                rows.append(("2GIS Public Reviews API", "[green]OK[/green]", "HTTP 200"))
            else:
                rows.append(
                    ("2GIS Public Reviews API", "[yellow]WARN[/yellow]", f"HTTP {resp.status_code}")
                )
        except Exception as exc:
            rows.append(("2GIS Public Reviews API", "[yellow]WARN[/yellow]", str(exc)))

        return rows, db_ok

    check_rows, db_ok = _run_async(_run_checks())
    table = Table(title="Environment Diagnostics")
    table.add_column("Check", style="cyan")
    table.add_column("Status")
    table.add_column("Details")
    for name, status_text, details in check_rows:
        table.add_row(name, status_text, details)
    console.print(table)
    if not db_ok:
        raise typer.Exit(code=1)


@app.command("discover-branches")
def discover_branches_cmd(
    target: Annotated[str, typer.Argument(help="Existing location UUID or 2GIS firm URL.")],
    add: Annotated[bool, typer.Option("--add", help="Persist missing branches to DB.")] = False,
    limit: Annotated[int, typer.Option("--limit", min=1, max=50, help="Max branches.")] = 20,
) -> None:
    """Discover sibling 2GIS branches of the same organization."""
    if not settings.TWOGIS_CATALOG_API_KEY:
        console.print(
            "[yellow]Hint:[/yellow] TWOGIS_CATALOG_API_KEY is not set in .env; "
            "branch discovery requires a 2GIS Places API key."
        )

    async def _op():
        service = SyncService(async_session_factory)
        return await service.discover_branches(target, add_missing=add, limit=limit)

    try:
        org_name, candidates, created = _run_async(_op())
    except (ValueError, ProviderError) as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    table = Table(title=f"Discovered Branches ({org_name or '2GIS'})")
    table.add_column("Name", style="cyan")
    table.add_column("Address")
    table.add_column("Rating", justify="right")
    table.add_column("Reviews", justify="right")
    table.add_column("External ID")
    table.add_column("Coordinates")

    for cand in candidates:
        coords = (
            f"{cand.latitude:.5f}, {cand.longitude:.5f}"
            if cand.latitude is not None and cand.longitude is not None
            else "-"
        )
        table.add_row(
            cand.name,
            cand.address or "-",
            f"{cand.rating:.2f}" if cand.rating is not None else "-",
            str(cand.reviews_count) if cand.reviews_count is not None else "-",
            cand.external_place_id,
            coords,
        )
    console.print(table)

    if add:
        if created:
            console.print(f"[green]Added {len(created)} new branch(es):[/green]")
            for loc in created:
                console.print(f"  - {loc.id} | {loc.name} ({loc.address or '-'})")
        else:
            console.print(
                "[dim]No new branches added (all discovered branches already exist).[/dim]"
            )


@app.command("org-summary")
def org_summary_cmd(
    org_name_or_id: Annotated[str, typer.Argument(help="Organization name or UUID.")],
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON output.")] = False,
) -> None:
    """Show aggregated rating and branch comparison across an organization."""

    async def _op():
        service = AnalyticsService(async_session_factory)
        return await service.get_organization_summary(org_name_or_id)

    try:
        summary = _run_async(_op())
    except ValueError as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if as_json:
        print(summary.model_dump_json(indent=2))
        return

    check_range = "-"
    if summary.average_check_min_rub is not None and summary.average_check_max_rub is not None:
        if summary.average_check_min_rub == summary.average_check_max_rub:
            check_range = f"{summary.average_check_min_rub} ₽"
        else:
            check_range = f"{summary.average_check_min_rub}–{summary.average_check_max_rub} ₽"

    net_rating = (
        f"{summary.network_weighted_rating:.2f}"
        if summary.network_weighted_rating is not None
        else "N/A"
    )
    panel_lines = [
        f"Network Weighted Rating: {net_rating}",
        f"Branches: {summary.branches_count}",
        (
            f"Total Ratings / Reviews: "
            f"{summary.network_total_ratings_count} / {summary.network_total_reviews_count}"
        ),
        f"Average Check Range: {check_range}",
        f"Unanswered 1–3★ Reviews: {summary.total_unanswered_negative_count}",
        f"Best Branch: {summary.best_branch_name or '-'} | "
        f"Lowest Rated Branch: {summary.worst_branch_name or '-'}",
    ]
    console.print(
        Panel("\n".join(panel_lines), title=f"Organization Summary: {summary.organization_name}")
    )

    table = Table(title="Branch Comparison")
    table.add_column("ID", style="cyan", no_wrap=True)
    table.add_column("Branch")
    table.add_column("Address")
    table.add_column("Rating", justify="right")
    table.add_column("Ratings/Reviews", justify="right")
    table.add_column("Avg Check", justify="right")
    table.add_column("Unanswered 1-3★", justify="right")
    table.add_column("Providers")
    table.add_column("Warnings", justify="right")

    for row in summary.branches:
        rating_cell = (
            "[yellow]not synced[/yellow]"
            if not row.is_synced
            else (f"{row.weighted_rating:.2f}" if row.weighted_rating is not None else "-")
        )
        table.add_row(
            str(row.location_id)[:8],
            row.location_name,
            row.address or "-",
            rating_cell,
            f"{row.total_ratings_count} / {row.total_reviews_count}",
            f"{row.average_check_rub} ₽" if row.average_check_rub is not None else "-",
            str(row.unanswered_negative_count),
            ", ".join(p.value for p in row.providers) or "-",
            str(row.warnings_count),
        )
    console.print(table)


@app.command("insights")
def insights_cmd(
    location_id: Annotated[str, typer.Argument(help="Location UUID.")],
    attention_limit: Annotated[
        int, typer.Option("--attention-limit", min=1, help="Max unanswered negative reviews.")
    ] = 5,
    history_limit: Annotated[
        int, typer.Option("--history-limit", min=1, help="Max review history entries.")
    ] = 10,
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON output.")] = False,
) -> None:
    """Show business insights, rating breakdown, dynamics, and attention reviews for a location."""
    loc_uuid = _parse_uuid(location_id)

    async def _op():
        service = AnalyticsService(async_session_factory)
        return await service.get_location_insights(
            loc_uuid,
            attention_limit=attention_limit,
            history_limit=history_limit,
        )

    try:
        insights = _run_async(_op())
    except ValueError as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if as_json:
        print(insights.model_dump_json(indent=2))
        return

    delta_parts: list[str] = []
    for prov, delta in insights.dynamics.items():
        if delta.rating_delta is not None or delta.ratings_count_delta is not None:
            r_diff = f"{delta.rating_delta:+.2f}" if delta.rating_delta is not None else "0.00"
            c_diff = (
                f"{delta.ratings_count_delta:+d}" if delta.ratings_count_delta is not None else "0"
            )
            delta_parts.append(f"{prov.value}: rating {r_diff}, ratings {c_diff}")

    avg_check = insights.average_check_text or (
        f"{insights.average_check_rub} ₽" if insights.average_check_rub is not None else "-"
    )
    rating_str = (
        f"{insights.weighted_rating:.2f}" if insights.weighted_rating is not None else "N/A"
    )
    if delta_parts:
        rating_str = f"{rating_str} ({'; '.join(delta_parts)})"

    profile_lines = [
        f"Organization: {insights.organization_name}",
        f"Branch: {insights.location_name}",
        f"Address: {insights.address or '-'}",
        f"Weighted Rating: {rating_str}",
        f"Totals: {insights.total_ratings_count} ratings / {insights.total_reviews_count} reviews",
        f"Average Check: {avg_check} | Schedule: {insights.schedule_summary or '-'}",
        f"Rubrics: {', '.join(insights.rubrics) or '-'}",
        f"Network Branches at Source: {insights.branch_count_at_source or '-'}",
    ]
    if insights.ai_summary:
        profile_lines.append(f"AI Summary: {insights.ai_summary}")
    console.print(Panel("\n".join(profile_lines), title=f"Location Insights ({loc_uuid})"))

    if insights.sources:
        src_table = Table(title="Sources Comparison")
        src_table.add_column("Provider", style="cyan")
        src_table.add_column("Rating", justify="right")
        src_table.add_column("Ratings / Reviews", justify="right")
        src_table.add_column("Avg Check", justify="right")
        src_table.add_column("Sub-Ratings")
        src_table.add_column("Sync / Backfill")
        src_table.add_column("Notes")
        for src in insights.sources:
            src_check = src.average_check_text or (
                f"{src.average_check_rub} ₽" if src.average_check_rub is not None else "-"
            )
            sub_str = (
                ", ".join(f"{k}: {v:g}" for k, v in src.sub_ratings_avg.items())
                if src.sub_ratings_avg
                else "-"
            )
            backfill_str = "done" if src.backfill_completed else f"offset={src.backfill_offset}"
            sync_str = f"{src.last_sync_status or 'not synced'} | {backfill_str}"
            notes_parts: list[str] = []
            if src.limited_view:
                notes_parts.append("[yellow]Limited View (run: reviews-agg auth google)[/yellow]")
            if src.history_capped:
                cap_val = src.history_cap_limit or 600
                notes_parts.append(f"[yellow]Capped at {cap_val} reviews[/yellow]")
            notes_str = "; ".join(notes_parts) if notes_parts else "-"
            src_table.add_row(
                src.provider.value,
                f"{src.rating:.2f}" if src.rating is not None else "-",
                f"{src.ratings_count if src.ratings_count is not None else '-'} / "
                f"{src.reviews_count if src.reviews_count is not None else '-'}",
                src_check,
                sub_str,
                sync_str,
                notes_str,
            )
        console.print(src_table)

    dist_title = "Rating Distribution (1–5★)"
    if insights.rating_breakdown_providers and (
        len(insights.rating_breakdown_providers) < len(insights.sources)
        or insights.rating_breakdown_total != insights.total_ratings_count
    ):
        provs = ", ".join(p.value for p in insights.rating_breakdown_providers)
        dist_title = (
            f"Rating Distribution (1–5★) — {provs} "
            f"({insights.rating_breakdown_total} of {insights.total_ratings_count} ratings)"
        )

    dist_table = Table(title=dist_title)
    dist_table.add_column("Stars", justify="right")
    dist_table.add_column("Distribution")
    dist_table.add_column("Count", justify="right")
    dist_table.add_column("Share", justify="right")
    for bar in insights.rating_distribution:
        bar_len = int(round(bar.share_percent / 5.0)) if bar.count > 0 else 0
        blocks = "█" * max(1, bar_len) if bar.count > 0 else ""
        dist_table.add_row(
            f"{bar.stars}★",
            blocks,
            str(bar.count),
            f"{bar.share_percent:.1f}%",
        )
    console.print(dist_table)

    if insights.facts:
        facts_table = Table(title="Review Topics (Facts)")
        facts_table.add_column("Topic", style="cyan")
        facts_table.add_column("Positive", justify="right", style="green")
        facts_table.add_column("Neutral", justify="right", style="dim")
        facts_table.add_column("Negative", justify="right", style="red")
        facts_table.add_column("Total", justify="right")
        for fact in insights.facts:
            neutral_val = fact.total_count - fact.positive_count - fact.negative_count
            neutral_str = str(neutral_val) if fact.total_count > 0 and neutral_val >= 0 else "-"
            facts_table.add_row(
                fact.name,
                str(fact.positive_count),
                neutral_str,
                str(fact.negative_count),
                str(fact.total_count),
            )
        console.print(facts_table)

    if insights.emojis:
        tags = ", ".join(f"{k}: {v}" for k, v in insights.emojis.items())
        console.print(Panel(tags, title="Reactions"))

    console.print(
        f"[bold yellow]Needs Attention:[/bold yellow] "
        f"{insights.unanswered_negative_count} unanswered 1–3★ review(s)"
    )
    if insights.attention_reviews:
        att_table = Table(title="Top Unanswered Negative Reviews")
        att_table.add_column("Provider", style="cyan")
        att_table.add_column("Rating", justify="right")
        att_table.add_column("Date")
        att_table.add_column("Author")
        att_table.add_column("Text")
        for item in insights.attention_reviews:
            snippet = (item.text or "-").replace("\n", " ")
            if len(snippet) > 120:
                snippet = f"{snippet[:117]}..."
            att_table.add_row(
                item.provider.value,
                f"{item.rating}★",
                item.published_at.strftime("%Y-%m-%d") if item.published_at else "-",
                item.author_name or "Аноним",
                snippet,
            )
        console.print(att_table)

    cp_lines = [
        f"{prov.value}: completed={st.get('completed')}, "
        f"offset={st.get('offset')}, status={st.get('last_sync_status') or '-'}"
        for prov, st in insights.backfill_status.items()
    ]
    cp_lines.append(f"Deleted at source: {insights.deleted_reviews_count}")
    console.print(Panel("\n".join(cp_lines), title="Sync Checkpoints & Deletions"))

    if insights.recent_history:
        hist_table = Table(title="Recent Review History")
        hist_table.add_column("Recorded At")
        hist_table.add_column("Provider", style="cyan")
        hist_table.add_column("Review ID")
        hist_table.add_column("Change")
        hist_table.add_column("Fields")
        for entry in insights.recent_history:
            hist_table.add_row(
                entry.recorded_at.strftime("%Y-%m-%d %H:%M"),
                entry.provider.value,
                entry.external_review_id,
                entry.change_type,
                ", ".join(entry.changed_fields) or "-",
            )
        console.print(hist_table)


@auth_app.command("google")
def auth_google_cmd(
    channel: Annotated[
        str | None,
        typer.Option("--channel", help="Browser channel: chrome, msedge, or chromium."),
    ] = None,
) -> None:
    """Open a persistent browser window to sign into Google Maps for full review history."""
    resolved_channel, channel_desc = _resolve_google_channel(channel)
    profile_dir = Path(settings.GOOGLE_PLAYWRIGHT_PROFILE_DIR)
    profile_dir.mkdir(parents=True, exist_ok=True)

    async def _interactive_login() -> bool:
        from playwright.async_api import async_playwright

        async with async_playwright() as pw:
            context = await pw.chromium.launch_persistent_context(
                user_data_dir=str(profile_dir),
                headless=False,
                channel=resolved_channel,
                viewport={"width": 1280, "height": 900},
                locale="ru-RU",
                args=["--disable-blink-features=AutomationControlled"],
            )
            try:
                page = context.pages[0] if context.pages else await context.new_page()
                await page.goto(
                    "https://www.google.com/maps?hl=ru&gl=ru",
                    wait_until="domcontentloaded",
                    timeout=30000,
                )
                console.print(
                    Panel(
                        "\n".join(
                            [
                                f"Browser Channel: {channel_desc}",
                                f"Profile Directory: {profile_dir}",
                                "",
                                "1. Sign in to your Google account in the opened browser window.",
                                "2. Open any place card and verify Limited View is gone.",
                                "3. Return to this terminal and press Enter to save & close.",
                            ]
                        ),
                        title="Google Maps Authentication",
                    )
                )
                await asyncio.to_thread(input, "Press Enter after completing Google sign-in...")
            finally:
                await context.close()
        return has_saved_auth_session(profile_dir)

    saved = _run_async(_interactive_login())
    if saved:
        console.print(f"[green]Google session saved[/green] in {profile_dir}")
    else:
        console.print(f"[yellow]No cookie file detected[/yellow] in {profile_dir}")


@auth_app.command("yandex")
def auth_yandex_cmd(
    channel: Annotated[
        str | None,
        typer.Option("--channel", help="Browser channel: chrome, msedge, or chromium."),
    ] = None,
) -> None:
    """Open a persistent browser window to warm Yandex Maps cookies or pass SmartCaptcha."""
    if channel is not None:
        resolved_channel, channel_desc = _resolve_google_channel(channel)
    elif settings.YANDEX_PLAYWRIGHT_CHANNEL:
        resolved_channel = settings.YANDEX_PLAYWRIGHT_CHANNEL
        channel_desc = f"configured: {resolved_channel}"
    else:
        resolved_channel = None
        channel_desc = "default: bundled chromium"

    profile_dir = Path(settings.YANDEX_PLAYWRIGHT_PROFILE_DIR)
    profile_dir.mkdir(parents=True, exist_ok=True)

    async def _interactive_yandex_session() -> bool:
        from playwright.async_api import async_playwright

        async with async_playwright() as pw:
            context = await pw.chromium.launch_persistent_context(
                user_data_dir=str(profile_dir),
                headless=False,
                channel=resolved_channel,
                user_agent=DEFAULT_USER_AGENT,
                viewport={"width": 1280, "height": 900},
                locale="ru-RU",
                args=["--disable-blink-features=AutomationControlled"],
            )
            try:
                page = context.pages[0] if context.pages else await context.new_page()
                await page.goto(
                    "https://yandex.ru/maps/",
                    wait_until="domcontentloaded",
                    timeout=30000,
                )
                console.print(
                    Panel(
                        "\n".join(
                            [
                                f"Browser Channel: {channel_desc}",
                                f"Profile Directory: {profile_dir}",
                                "",
                                "1. Complete SmartCaptcha (or optionally sign into Yandex ID) "
                                "in the opened window.",
                                "2. Open any place card and make sure reviews load normally.",
                                "3. Return to this terminal and press Enter to save & close.",
                            ]
                        ),
                        title="Yandex Maps Session Warm-Up",
                    )
                )
                await asyncio.to_thread(input, "Press Enter after completing Yandex Maps check...")
            finally:
                await context.close()
        return has_yandex_profile_cookies(profile_dir)

    saved = _run_async(_interactive_yandex_session())
    if saved:
        console.print(f"[green]Yandex session cookies saved[/green] in {profile_dir}")
    else:
        console.print(f"[yellow]No Yandex cookies detected[/yellow] in {profile_dir}")


@app.command("add-source")
def add_source_cmd(
    location_id: Annotated[str, typer.Argument(help="Existing location UUID.")],
    url: Annotated[str, typer.Option("--url", help="Map provider URL to attach.")],
) -> None:
    """Attach or update a map provider source on an existing location."""
    loc_uuid = _parse_uuid(location_id)

    async def _op():
        service = SyncService(async_session_factory)
        return await service.add_source_to_location(loc_uuid, url)

    try:
        source, warnings = _run_async(_op())
    except (ValueError, ProviderError) as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    coords = (
        f"{source.latitude:.6f}, {source.longitude:.6f}"
        if source.latitude is not None and source.longitude is not None
        else "-"
    )
    console.print(
        Panel(
            "\n".join(
                [
                    f"Provider: {source.provider.value}",
                    f"External Place ID: {source.external_place_id or '-'}",
                    f"Coordinates: {coords}",
                    f"Canonical URL: {source.canonical_url or source.raw_url}",
                ]
            ),
            title=f"Source Attached ({loc_uuid})",
        )
    )
    if warnings:
        warn_lines = [
            f"{w.code}: {w.provider_a.value} vs {w.provider_b.value} — "
            f"{w.distance_meters:.1f} m (threshold {w.threshold_meters:.1f} m)"
            for w in warnings
        ]
        console.print(
            Panel(
                "\n".join(warn_lines),
                title="[yellow]Geo Mismatch Warnings[/yellow]",
                border_style="yellow",
            )
        )


@app.command("sync-org")
def sync_org_cmd(
    org_name_or_id: Annotated[str, typer.Argument(help="Organization name or UUID.")],
    mode: Annotated[SyncMode, typer.Option("--mode", help="Sync mode.")] = SyncMode.DELTA,
    providers: Annotated[
        list[ProviderType] | None,
        typer.Option("--provider", help="Filter specific providers to sync."),
    ] = None,
    max_reviews: Annotated[
        int | None,
        typer.Option("--max-reviews", min=1, help="Max reviews per provider."),
    ] = None,
    time_budget: Annotated[
        float | None,
        typer.Option("--time-budget", min=0.1, help="Soft per-source time budget in seconds."),
    ] = None,
    only_unsynced: Annotated[
        bool,
        typer.Option("--only-unsynced", help="Sync only branches that have never been synced."),
    ] = False,
) -> None:
    """Synchronize all (or only unsynced) branches of an organization sequentially."""

    async def _op():
        service = SyncService(async_session_factory)
        return await service.sync_organization(
            org_name_or_id,
            providers=providers,
            mode=mode,
            max_reviews=max_reviews,
            time_budget_sec=time_budget,
            only_unsynced=only_unsynced,
        )

    try:
        results = _run_async(_op())
    except ValueError as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if not results:
        if only_unsynced:
            console.print(f"[dim]No unsynced branches found for '{org_name_or_id}'.[/dim]")
        else:
            console.print(f"[dim]No matching branches found for '{org_name_or_id}'.[/dim]")
        return

    table = Table(title=f"Organization Sync ({org_name_or_id})")
    table.add_column("Branch", style="cyan")
    table.add_column("Status")
    table.add_column("Weighted Rating", justify="right")
    table.add_column("Fetched / Ins / Upd", justify="right")
    table.add_column("Stop Reason / Notes")

    for loc, report in results:
        fetched = sum(s.fetched for s in report.sources)
        inserted = sum(s.inserted for s in report.sources)
        updated = sum(s.updated for s in report.sources)
        notes = ", ".join(
            f"{s.provider.value}: {s.stop_reason or s.error_code or s.status.value}"
            for s in report.sources
        )
        table.add_row(
            loc.name,
            _status_style(report.overall_status),
            f"{report.weighted_rating:.2f}" if report.weighted_rating is not None else "-",
            f"{fetched} / {inserted} / {updated}",
            notes or "-",
        )
    console.print(table)


@app.command("serve")
def serve_cmd(
    host: Annotated[str, typer.Option("--host", help="Bind host address.")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", min=1, max=65535, help="Bind port.")] = 8000,
    reload: Annotated[
        bool, typer.Option("--reload", help="Enable auto-reload for development.")
    ] = False,
) -> None:
    """Start the FastAPI HTTP server with Uvicorn."""
    import uvicorn

    console.print(
        Panel(
            "\n".join(
                [
                    f"[bold]Listening on:[/bold] http://{host}:{port}",
                    f"[bold]Swagger UI:[/bold]  http://{host}:{port}/docs",
                    f"[bold]ReDoc:[/bold]       http://{host}:{port}/redoc",
                    f"[bold]Health:[/bold]      http://{host}:{port}/health",
                ]
            ),
            title="Geo Reviews Aggregator API",
            border_style="cyan",
        )
    )
    uvicorn.run("reviews_agg.api.app:app", host=host, port=port, reload=reload)
