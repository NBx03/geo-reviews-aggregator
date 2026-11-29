"""Typer CLI with Rich output for managing and syncing geo-review locations."""

import asyncio
import json
import logging
from collections.abc import Coroutine
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID

import typer
from rich.console import Console
from rich.logging import RichHandler
from rich.panel import Panel
from rich.table import Table

from reviews_agg.config import settings
from reviews_agg.db.models import ProviderType, SyncMode, SyncStatus
from reviews_agg.db.session import async_session_factory, engine
from reviews_agg.providers.base import ProviderError
from reviews_agg.repositories import (
    get_location_with_sources,
    list_locations,
    list_reviews,
    list_sync_runs,
)
from reviews_agg.services import SyncService

app = typer.Typer(
    name="reviews-agg",
    help="Aggregate and inspect reviews across 2GIS, Google Maps, and Yandex Maps.",
    no_args_is_help=True,
)
console = Console()
err_console = Console(stderr=True)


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
        rating_str = f"{loc.weighted_rating:.2f}" if loc.weighted_rating is not None else "-"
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
            f"{src.error_code}: {src.error_message}"
            if src.error_code or src.error_message
            else "-"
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
        warning_lines = "\n".join(
            f"- [{w.code}] {w.message}" for w in report.warnings
        )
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
            f"{run.error_code}: {run.error_message}"
            if run.error_code or run.error_message
            else "-"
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
