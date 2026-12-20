from datetime import datetime
from pathlib import Path
from shutil import copyfile
from statistics import mean
from time import perf_counter
from typing import NamedTuple
from urllib.parse import quote
from zoneinfo import ZoneInfo

import math
import json
import random
import requests
import sqlite3
import typer
from rich.console import Console

from letterboxd_recs.availability import (
    extract_availability_csi_url,
    provider_column_from_arg,
)
from letterboxd_recs.availability.providers import (
    Showtime,
    ShowtimeKey,
    VANCOUVER_SHOWTIMES_URL,
    fetch_cineplex_showtimes,
    parse_availability_offers,
    parse_cineplex_showtimes,
    parse_vancouver_showtimes,
    showtime_key,
    availability_region,
)
from letterboxd_recs.config import load_config
from letterboxd_recs.db import repo
from letterboxd_recs.db.conn import ensure_db
from letterboxd_recs.export.html import (
    ExportFilm,
    film_identity_key,
    load_previous_rankings,
    render_recs_html,
)
from letterboxd_recs.ingest.letterboxd.browser import fetch_html as browser_fetch
from letterboxd_recs.ingest.letterboxd.ingest import ingest_user, recent_rated_films
from letterboxd_recs.ingest.letterboxd.parse import (
    is_challenge_page,
    parse_film_details,
)
from letterboxd_recs.ingest.letterboxd.social import (
    FolloweeSummary,
    parse_following_entries,
)
from letterboxd_recs.graph.ingest import ingest_follow_graph
from letterboxd_recs.models.social_simple import (
    SocialScore,
    compute_social_scores,
    compute_similarity_scores,
)
from letterboxd_recs.util.retry import retry
from letterboxd_recs.util.cache import FileCache

app = typer.Typer(add_completion=False)
console = Console()
DEFAULT_AVAILABILITY_CANDIDATES = 500
WEEKLY_AVAILABILITY_TTL_DAYS = 8
WEEKLY_RECENT_RATING_LIMIT = 24
WEEKLY_FIXED_PICKS = 7
WEEKLY_ROTATING_PICKS = 3
WEEKLY_CANDIDATE_LIMIT = 16
WEEKLY_GENRE_PRIOR_COUNT = 4
WEEKLY_GENRE_WEIGHT = 0.15


class AvailabilityUpdate(NamedTuple):
    updated: int
    skipped_without_slug: int
    cached: int


def _sort_results(results, sort: str):
    sort_val = sort.lower()
    if sort_val in ("asc", "ascending", "low", "bottom"):
        return sorted(results, key=lambda item: item.score)
    return sorted(results, key=lambda item: item.score, reverse=True)


def _base_recommendations(
    cfg,
    username: str,
    sort: str,
    similar_user_limit: int | None = None,
):
    results = compute_social_scores(
        cfg.database_path,
        username,
        weights=cfg.social,
        rating_weights=cfg.social_ratings,
        similarity=cfg.social_similarity,
        normalize=cfg.social_normalize,
        limit=None,
        similar_user_limit=similar_user_limit,
    )
    return _sort_results(results, sort)


def _refresh_usernames(
    cfg, usernames: list[str], *, reuse_profiles: bool = False
) -> tuple[int, int]:
    ok = 0
    failed = 0
    for username in usernames:
        try:
            ingest_user(
                username,
                cfg,
                refresh=True,
                include_diary=False,
                include_films=True,
                include_likes=False,
                include_watchlist=True,
                reuse_profile=reuse_profiles,
            )
            ok += 1
        except Exception as exc:  # noqa: BLE001
            failed += 1
            console.print(f"[red]Refresh failed for {username}: {exc}[/red]")
    return ok, failed


def _refresh_all_users(cfg) -> tuple[int, int]:
    with repo.connect(cfg.database_path) as conn:
        usernames = repo.select_all_usernames(conn)
    return _refresh_usernames(cfg, usernames)


def _refresh_similar_users(
    cfg,
    username: str,
    similar_user_limit: int,
    *,
    reuse_profiles: bool = False,
) -> tuple[int, int]:
    scores = compute_similarity_scores(
        cfg.database_path,
        username,
        similarity=cfg.social_similarity,
        normalize_top=False,
    )
    usernames = [entry.username for entry in scores[:similar_user_limit]]
    root_ok, root_failed = _refresh_usernames(cfg, [username])
    peer_ok, peer_failed = _refresh_usernames(
        cfg, usernames, reuse_profiles=reuse_profiles
    )
    return root_ok + peer_ok, root_failed + peer_failed


def _weekly_genre_affinity(cfg, username: str) -> dict[str, float]:
    recent = recent_rated_films(username, cfg, WEEKLY_RECENT_RATING_LIMIT)
    with repo.connect(cfg.database_path) as conn:
        rows = repo.select_rated_film_genres(
            conn, username, [item.slug for item in recent]
        )
    if not rows:
        return {}

    recent_mean = mean(row["rating"] for row in rows)
    deviations: dict[str, list[float]] = {}
    for row in rows:
        if row["genres"]:
            for genre in row["genres"].split(","):
                deviations.setdefault(genre.strip(), []).append(
                    row["rating"] - recent_mean
                )
    return {
        genre: sum(values) / (len(values) + WEEKLY_GENRE_PRIOR_COUNT)
        for genre, values in deviations.items()
    }


def _rotate_weekly_picks(
    ranked: list[SocialScore], genre_affinity: dict[str, float], week: int
) -> list[SocialScore]:
    """Alternate three picks below the seven highest social scores."""
    if len(ranked) < WEEKLY_CANDIDATE_LIMIT:
        return ranked

    def adjusted_score(item: SocialScore) -> float:
        genres = item.genres.split(",") if item.genres else []
        affinity = (
            mean(genre_affinity.get(genre.strip(), 0.0) for genre in genres)
            if genres
            else 0.0
        )
        return item.score + abs(item.score) * WEEKLY_GENRE_WEIGHT * affinity

    candidates = ranked[WEEKLY_FIXED_PICKS:WEEKLY_CANDIDATE_LIMIT]
    candidates = sorted(candidates, key=adjusted_score, reverse=True)
    rotating = candidates[week % 2 :: 2][:WEEKLY_ROTATING_PICKS]
    picked = {item.film_id for item in rotating}
    remaining = [
        item for item in ranked[WEEKLY_FIXED_PICKS:] if item.film_id not in picked
    ]
    return ranked[:WEEKLY_FIXED_PICKS] + rotating + remaining


def _vancouver_showtimes(cfg, *, refresh: bool = False) -> dict[ShowtimeKey, Showtime]:
    if cfg.app.region != "CA":
        return {}
    today = datetime.now(ZoneInfo("America/Vancouver")).date()
    cache = FileCache(Path(cfg.app.cache_dir))
    entry = cache.entry("showtimes", "vancouver.html")
    screenings = {}
    if refresh:
        try:
            html = browser_fetch(
                VANCOUVER_SHOWTIMES_URL, user_agent=cfg.app.user_agent
            ).content
            screenings = parse_vancouver_showtimes(html, today)
            if screenings:
                entry.write_text(html)
        except (RuntimeError, ValueError, OSError) as exc:
            console.print(f"[yellow]Vancouver showtimes refresh failed: {exc}[/yellow]")
    if not screenings and entry.is_fresh(7):
        try:
            screenings = parse_vancouver_showtimes(entry.read_text(), today)
        except (ValueError, OSError) as exc:
            console.print(
                f"[yellow]Cached Vancouver showtimes could not be read: {exc}[/yellow]"
            )

    cineplex_entry = cache.entry("showtimes", "vancouver-cineplex.json")
    cineplex = None
    if refresh:
        try:
            payload = fetch_cineplex_showtimes(today, cfg.app.user_agent)
            cineplex = parse_cineplex_showtimes(payload, today)
            cineplex_entry.write_text(payload)
        except (requests.RequestException, ValueError, OSError, KeyError, TypeError) as exc:
            console.print(f"[yellow]Cineplex showtimes refresh failed: {exc}[/yellow]")
    if cineplex is None and cineplex_entry.is_fresh(7):
        try:
            cineplex = parse_cineplex_showtimes(cineplex_entry.read_text(), today)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            console.print(f"[yellow]Cached Cineplex showtimes could not be read: {exc}[/yellow]")
    for key, screening in (cineplex or {}).items():
        if key not in screenings or screening.until > screenings[key].until:
            screenings[key] = screening
    return screenings


def _availability_html(url: str, user_agent: str) -> str | None:
    try:
        html = browser_fetch(url, user_agent=user_agent).content
    except RuntimeError as exc:
        console.print(f"[yellow]Availability fetch failed for {url}: {exc}[/yellow]")
        return None
    if is_challenge_page(html):
        console.print(f"[yellow]Availability blocked for {url}[/yellow]")
        return None
    return html


def _update_top_availability(
    cfg,
    username: str,
    top_n: int = DEFAULT_AVAILABILITY_CANDIDATES,
    similar_user_limit: int | None = 100,
    *,
    ranked: list[SocialScore] | None = None,
    ttl_days: int | None = None,
    showtimes: dict[ShowtimeKey, Showtime] | None = None,
) -> AvailabilityUpdate:
    if ranked is None:
        ranked = _base_recommendations(cfg, username, "desc", similar_user_limit)
    top = list(ranked[:top_n])
    if showtimes:
        top.extend(
            item
            for item in ranked[top_n:5000]
            if showtime_key(item.title, item.year) in showtimes
        )
    if not top:
        return AvailabilityUpdate(updated=0, skipped_without_slug=0, cached=0)
    region = cfg.app.region
    screenings = showtimes or {}
    cache = FileCache(Path(cfg.app.cache_dir))
    with repo.connect(cfg.database_path) as conn:
        slugs = repo.select_film_slugs(conn, [r.film_id for r in top])
        details = repo.select_film_details(conn, [r.film_id for r in top])
        fresh = (
            repo.select_verified_offers(conn, region, ttl_days)
            if ttl_days is not None
            else {}
        )
        updated = 0
        skipped = 0
        cached = 0
        for item in top:
            slug = slugs.get(item.film_id)
            if not slug:
                skipped += 1
                continue
            detail = details.get(item.film_id)
            has_details = bool(
                detail
                and detail["runtime_minutes"]
                and detail["original_language"]
                and detail["genres"]
            )
            existing = fresh.get(item.film_id)
            if existing is not None:
                has_offer = bool(
                    json.loads(existing["streaming_providers"])
                    or json.loads(existing["rental_providers"])
                )
                has_screening = showtime_key(item.title, item.year) in screenings
                if has_details or not (has_offer or has_screening):
                    cached += 1
                    continue

            url = f"https://letterboxd.com/film/{slug}/"
            entry = cache.entry("availability", f"{quote(slug, safe='')}.url")
            cached_url = None
            cached_html = None
            offers = None
            if ttl_days is not None and has_details and entry.exists():
                try:
                    cached_url = entry.read_text().strip()
                except OSError:
                    pass
                expected = f"https://letterboxd.com/csi/film/{slug}/availability/"
                if cached_url and cached_url.startswith(expected):
                    cached_html = _availability_html(cached_url, cfg.app.user_agent)
                    if cached_html is None:
                        continue
                    cached_offers = parse_availability_offers(cached_html, region)
                    if "watch-panel" in cached_html and (
                        cached_offers.flags
                        or cached_offers.streaming
                        or cached_offers.rentals
                    ):
                        offers = cached_offers
                    elif "watch-panel" not in cached_html:
                        cached_html = None

            if offers is None:
                html = _availability_html(url, cfg.app.user_agent)
                if html is None:
                    continue
                repo.save_film_details(conn, item.film_id, parse_film_details(html))
                detected_region = availability_region(html)
                if detected_region and detected_region != region:
                    console.print(
                        f"[yellow]Availability region mismatch for {slug}: {detected_region}[/yellow]"
                    )
                    continue
                offers = parse_availability_offers(html, region)
                csi_url = extract_availability_csi_url(html)
                if csi_url:
                    csi_html = cached_html if csi_url == cached_url else None
                    if csi_html is None:
                        csi_html = _availability_html(csi_url, cfg.app.user_agent)
                    if csi_html is None:
                        continue
                    csi_offers = parse_availability_offers(csi_html, region)
                    if (
                        detected_region == region
                        and "watch-panel" in csi_html
                        and offers.streaming <= csi_offers.streaming
                        and offers.rentals <= csi_offers.rentals
                    ):
                        entry.write_text(csi_url)
                    elif entry.exists():
                        entry.path.unlink(missing_ok=True)
                    for key, val in csi_offers.flags.items():
                        offers.flags[key] = offers.flags.get(key, False) or val
                    offers.streaming.update(csi_offers.streaming)
                    offers.rentals.update(csi_offers.rentals)
                elif entry.exists():
                    entry.path.unlink(missing_ok=True)

            repo.upsert_film_availability_flags(
                conn,
                item.film_id,
                region,
                offers.flags,
                has_stream=bool(offers.streaming),
                streaming=offers.streaming,
                rentals=offers.rentals,
            )
            conn.commit()
            updated += 1
        conn.commit()
    return AvailabilityUpdate(updated=updated, skipped_without_slug=skipped, cached=cached)


def _scaled_scores(results):
    if not results:
        return {}
    scores = [item.score for item in results]
    min_score = min(scores)
    max_score = max(scores)
    span = max_score - min_score
    scaled = {}
    for item in results:
        if span > 0:
            value = (item.score - min_score) / span
        else:
            value = 0.0
        scaled[item.film_id] = value * 10.0
    return scaled


@app.command()
def ingest(
    username: str,
    refresh: bool = False,
    max_depth: int | None = None,
    graph: bool = True,
    graph_interactions: bool = False,
    graph_only: bool = False,
) -> None:
    """Ingest Letterboxd profile data for a user."""
    cfg = load_config()
    ensure_db(cfg.database_path)
    if not graph_only:
        console.print(f"Ingesting user: {username} (refresh={refresh})")
        result = ingest_user(username, cfg, refresh=refresh)
        console.print(
            f"Ingested: watched={result.films_seen} liked={result.likes} watchlist={result.watchlist}"
        )
    if graph:
        console.print("Ingesting follow graph...")
        graph_result = ingest_follow_graph(
            username,
            cfg,
            refresh=refresh,
            max_depth=max_depth,
            ingest_interactions=graph_interactions,
        )
        console.print(f"Graph: nodes={graph_result.nodes} edges={graph_result.edges}")


@app.command()
def ingest_user_only(
    username: str,
    refresh: bool = False,
    include_diary: bool = False,
    include_films: bool = True,
    include_likes: bool = False,
    include_watchlist: bool = True,
) -> None:
    """Ingest only the user's interactions (no graph edges)."""
    cfg = load_config()
    ensure_db(cfg.database_path)
    console.print(f"Ingesting interactions for: {username} (refresh={refresh})")
    result = ingest_user(
        username,
        cfg,
        refresh=refresh,
        include_diary=include_diary,
        include_films=include_films,
        include_likes=include_likes,
        include_watchlist=include_watchlist,
    )
    console.print(
        f"Ingested: watched={result.films_seen} liked={result.likes} watchlist={result.watchlist}"
    )


@app.command()
def ingest_interactions(
    username: str,
    refresh: bool = False,
    include_likes: bool = False,
) -> None:
    """Ingest a user's watched/watchlist interactions only (no graph)."""
    cfg = load_config()
    ensure_db(cfg.database_path)
    console.print(f"Ingesting interactions for: {username} (refresh={refresh})")
    result = ingest_user(
        username,
        cfg,
        refresh=refresh,
        include_diary=False,
        include_films=True,
        include_likes=include_likes,
        include_watchlist=True,
    )
    console.print(
        f"Ingested: watched={result.films_seen} liked={result.likes} watchlist={result.watchlist}"
    )


@app.command()
def graph_ingest(
    username: str,
    max_depth: int = 1,
    ingest_missing_interactions: bool = True,
) -> None:
    """Ingest follow graph and (optionally) scrape missing followee interactions."""
    cfg = load_config()
    ensure_db(cfg.database_path)
    console.print(f"Ingesting follow graph for: {username} (max_depth={max_depth})")
    graph_result = ingest_follow_graph(
        username,
        cfg,
        refresh=False,
        max_depth=max_depth,
        ingest_interactions=False,
    )
    console.print(f"Graph: nodes={graph_result.nodes} edges={graph_result.edges}")
    if not ingest_missing_interactions:
        return
    with repo.connect(cfg.database_path) as conn:
        missing = repo.select_missing_followees(conn, username, 100, 100)
    if not missing:
        console.print("No missing followees to ingest.")
        return
    console.print(f"Ingesting interactions for {len(missing)} missing followees...")
    ok = 0
    failed = 0
    for followee in missing:
        try:
            ingest_user(
                followee,
                cfg,
                refresh=False,
                include_diary=False,
                include_films=True,
                include_likes=False,
                include_watchlist=True,
            )
            ok += 1
        except Exception as exc:  # noqa: BLE001
            failed += 1
            console.print(f"[red]Failed {followee}: {exc}[/red]")
    console.print(f"Graph interaction ingest complete: ok={ok} failed={failed}")


@app.command()
def refresh() -> None:
    """Refresh first page of watched/watchlist for every user in DB."""
    cfg = load_config()
    ensure_db(cfg.database_path)
    ok, failed = _refresh_all_users(cfg)
    console.print(f"Refresh complete: ok={ok} failed={failed}")


@app.command()
def update_availability(
    username: str = "spazznolo",
    top_n: int = DEFAULT_AVAILABILITY_CANDIDATES,
    similar_users: int | None = 100,
) -> None:
    """Scrape where-to-watch providers for the top-N recommended films."""
    cfg = load_config()
    ensure_db(cfg.database_path)
    showtimes = _vancouver_showtimes(cfg, refresh=True)
    availability = _update_top_availability(
        cfg,
        username=username,
        top_n=top_n,
        similar_user_limit=similar_users,
        showtimes=showtimes,
    )
    console.print(
        f"Availability update complete: updated={availability.updated} "
        f"skipped_without_slug={availability.skipped_without_slug}"
    )


@app.command()
def weekly(
    username: str = "spazznolo",
    top_n: int = DEFAULT_AVAILABILITY_CANDIDATES,
    new_users: int = 20,
    similar_users: int = 100,
    out: str = "docs/index.html",
    mirror_out: str | None = None,
    full_refresh: bool = False,
) -> None:
    """Refresh and export the weekly feed. Use --full-refresh to refetch cached data."""
    cfg = load_config()
    ensure_db(cfg.database_path)
    started = perf_counter()
    ok, failed = _refresh_similar_users(
        cfg, username, similar_users, reuse_profiles=not full_refresh
    )
    console.print(
        f"Refresh active similar users complete: ok={ok} failed={failed} "
        f"(limit={similar_users}, elapsed={perf_counter() - started:.1f}s)"
    )
    started = perf_counter()
    added_users = _refresh_similarity_pool(
        cfg,
        username,
        sample_count=new_users,
        base_user_limit=similar_users,
    )
    if added_users:
        console.print(f"Similarity pool: added={len(added_users)} -> {', '.join(added_users)}")
    else:
        console.print("Similarity pool: added=0")
    console.print(f"Discovery elapsed: {perf_counter() - started:.1f}s")

    started = perf_counter()
    base_ranked = _base_recommendations(cfg, username, "desc", similar_users)
    affinity = _weekly_genre_affinity(cfg, username)
    week = datetime.now(ZoneInfo("America/Vancouver")).date().toordinal() // 7
    ranked = _rotate_weekly_picks(base_ranked, affinity, week)
    console.print(f"Ranking elapsed: {perf_counter() - started:.1f}s")

    started = perf_counter()
    showtimes = _vancouver_showtimes(cfg, refresh=True)
    availability = _update_top_availability(
        cfg,
        username=username,
        top_n=top_n,
        ranked=ranked,
        ttl_days=None if full_refresh else WEEKLY_AVAILABILITY_TTL_DAYS,
        showtimes=showtimes,
    )
    console.print(
        f"Availability update complete: updated={availability.updated} cached={availability.cached} "
        f"skipped_without_slug={availability.skipped_without_slug} "
        f"elapsed={perf_counter() - started:.1f}s"
    )
    started = perf_counter()
    _export_html(
        username=username,
        limit=5000,
        out=out,
        similar_user_limit=similar_users,
        ranked=ranked,
        weekly_picks=len(base_ranked) >= WEEKLY_CANDIDATE_LIMIT,
        showtimes=showtimes,
    )
    if ranked and mirror_out is not None:
        mirror_path = Path(mirror_out)
        mirror_path.parent.mkdir(parents=True, exist_ok=True)
        copyfile(out, mirror_path)
    console.print(f"Export elapsed: {perf_counter() - started:.1f}s")


@app.command()
def recommend(
    username: str,
    sort: str = "desc",
    genre: str | None = None,
    provider: str | None = None,
    stream: bool = False,
    min_year: int | None = None,
    recommend_ten: bool = False,
    social_only: bool = True,
    limit: int = 50,
    explain_top: int = 0,
    contributors: int = 5,
    similar_users: int | None = 100,
) -> None:
    """Generate recommendations for a user."""
    cfg = load_config()
    ensure_db(cfg.database_path)
    console.print(f"Recommending for: {username} (sort={sort})")
    if social_only:
        results = _base_recommendations(
            cfg,
            username,
            sort=sort,
            similar_user_limit=similar_users,
        )
        display_rank = 0
        genre_filter = genre.lower() if genre else None
        provider_column = provider_column_from_arg(provider) if provider else None
        if provider and provider_column is None:
            console.print(f"[red]Unknown provider: {provider}[/red]")
            raise typer.Exit(code=2)
        if results:
            all_scores = [item.score for item in results]
            min_score = min(all_scores)
            max_score = max(all_scores)
            score_range = max_score - min_score
        else:
            min_score = 0.0
            score_range = 0.0
        filtered: list = []
        for item in results:
            if min_year is not None and (item.year is None or item.year < min_year):
                continue
            if genre_filter:
                genres_val = (item.genres or "").lower()
                if genre_filter not in genres_val:
                    continue
            filtered.append(item)
        if provider_column or stream:
            with repo.connect(cfg.database_path) as conn:
                film_ids = [item.film_id for item in filtered]
                available_sets: list[set[int]] = []
                if provider_column:
                    try:
                        available_sets.append(
                            repo.select_available_film_ids(
                                conn,
                                film_ids,
                                provider_column=provider_column,
                                region=cfg.app.region,
                            )
                        )
                    except ValueError:
                        console.print(
                            f"[yellow]Provider column not found yet: {provider_column}[/yellow]"
                        )
                        available_sets.append(set())
                if stream:
                    available_sets.append(
                        repo.select_available_film_ids(
                            conn,
                            film_ids,
                            provider_column="stream",
                            region=cfg.app.region,
                        )
                    )
            if available_sets:
                allowed = available_sets[0]
                for subset in available_sets[1:]:
                    allowed = allowed.intersection(subset)
                filtered = [item for item in filtered if item.film_id in allowed]
        if recommend_ten:
            import random

            candidates = filtered[:]
            if not candidates:
                return
            weights = [max(0.0, item.score) for item in candidates]
            if all(w == 0 for w in weights):
                weights = [1.0 for _ in candidates]
            chosen = []
            for _ in range(min(10, len(candidates))):
                total = sum(weights)
                r = random.random() * total
                upto = 0.0
                idx = 0
                for i, w in enumerate(weights):
                    upto += w
                    if upto >= r:
                        idx = i
                        break
                chosen.append(candidates.pop(idx))
                weights.pop(idx)
            filtered = chosen
        for item in filtered[:limit]:
            display_rank += 1
            if score_range > 0:
                scaled_score = (item.score - min_score) / score_range
            else:
                scaled_score = 0.0
            scaled_score *= 10
            year = f" ({item.year})" if item.year else ""
            genres = f" [{item.genres}]" if item.genres else ""
            console.print(f"{display_rank:>3}. {scaled_score:.2f}  {item.title}{year}{genres}")
        if explain_top > 0:
            from letterboxd_recs.models.social_simple import (
                compute_social_contributions,
                compute_social_contributions_normalized,
            )

            explain_ids = [item.film_id for item in results[:explain_top]]
            if cfg.social_normalize.enabled:
                contrib = compute_social_contributions_normalized(
                    cfg.database_path,
                    username,
                    explain_ids,
                    cfg.social,
                    cfg.social_ratings,
                    cfg.social_similarity,
                    cfg.social_normalize,
                )
            else:
                contrib = compute_social_contributions(
                    cfg.database_path,
                    username,
                    explain_ids,
                    cfg.social,
                    cfg.social_ratings,
                    cfg.social_similarity,
                )
            for item in results[:explain_top]:
                console.print(f"\nTop contributors for {item.title}:")
                entries = contrib.get(item.film_id, [])
                if cfg.social_normalize.enabled:
                    console.print(
                        "  score    user           "
                        "sim        inter (z)    time"
                    )
                    for entry in entries[:contributors]:
                        console.print(
                            f"  {entry['contribution']:+7.4f}  {entry['username']:<14} "
                            f"{entry['similarity']:.4f}  "
                            f"{entry['interaction_weight']:.4f} ({entry['interaction_z']:+.3f})  "
                            f"{entry['time_weight']:.4f}"
                        )
                else:
                    for entry in entries[:contributors]:
                        console.print(
                            f"  {entry['contribution']:.4f}  {entry['username']}"
                        )
        return
    console.print("Recommender not implemented yet beyond social_only.")


@app.command()
def export_html(
    username: str,
    limit: int = 5000,
    out: str = "docs/index.html",
    similar_users: int | None = 100,
) -> None:
    """Export static HTML recommendations for GitHub Pages."""
    _export_html(
        username=username,
        limit=limit,
        out=out,
        similar_user_limit=similar_users,
    )


def _export_html(
    username: str,
    limit: int,
    out: str,
    similar_user_limit: int | None = 100,
    *,
    ranked: list[SocialScore] | None = None,
    weekly_picks: bool = False,
    showtimes: dict[ShowtimeKey, Showtime] | None = None,
) -> None:
    cfg = load_config()
    ensure_db(cfg.database_path)
    results = ranked
    if results is None:
        results = _base_recommendations(cfg, username, "desc", similar_user_limit)
    if not results:
        console.print("[yellow]No recommendations to export.[/yellow]")
        return
    results = results[:limit]
    previous_rankings = load_previous_rankings(Path(out))
    film_ids = [item.film_id for item in results]
    if showtimes is None:
        showtimes = _vancouver_showtimes(cfg)
    with repo.connect(cfg.database_path) as conn:
        slug_map = repo.select_film_slugs(conn, film_ids)
        availability = repo.select_verified_offers(
            conn, cfg.app.region, WEEKLY_AVAILABILITY_TTL_DAYS
        )
        details = repo.select_film_details(conn, film_ids)
    films: list[ExportFilm] = []
    provider_columns: set[str] = set()
    for current_rank, item in enumerate(results, start=1):
        slug = slug_map.get(item.film_id)
        letterboxd_url = f"https://letterboxd.com/film/{slug}/" if slug else None
        offers = availability.get(item.film_id)
        streaming = tuple(json.loads(offers["streaming_providers"])) if offers else ()
        rentals = tuple(json.loads(offers["rental_providers"])) if offers else ()
        screening = showtimes.get(showtime_key(item.title, item.year))
        if not streaming and not rentals and screening is None:
            continue
        provider_flags = dict.fromkeys(streaming + rentals, True)
        provider_columns.update(provider_flags)
        detail = details.get(item.film_id)
        source_genres = detail["genres"] if detail else None
        genres = [
            genre.strip()
            for genre in (source_genres or item.genres or "").split(",")
            if genre.strip()
        ]
        identity = film_identity_key(
            {
                "title": item.title,
                "year": item.year,
                "letterboxd_url": letterboxd_url,
            }
        )
        previous_rank = previous_rankings.get(identity) if identity is not None else None
        rank_change = (
            previous_rank - current_rank if previous_rank is not None else None
        )
        films.append(
            ExportFilm(
                title=item.title,
                year=item.year,
                genres=genres,
                score=item.score,
                score_scaled=item.score,
                letterboxd_url=letterboxd_url,
                providers=provider_flags,
                stream=bool(streaming),
                streaming=streaming,
                rentals=rentals,
                showtimes_url=screening.url if screening else None,
                showtimes_until=screening.until.isoformat() if screening else None,
                runtime_minutes=detail["runtime_minutes"] if detail else None,
                languages=detail["languages"] if detail else None,
                original_language=detail["original_language"] if detail else None,
                current_rank=current_rank,
                previous_rank=previous_rank,
                rank_change=rank_change,
                weekly_pick=weekly_picks
                and WEEKLY_FIXED_PICKS
                < current_rank
                <= WEEKLY_FIXED_PICKS + WEEKLY_ROTATING_PICKS,
            )
        )
    render_recs_html(username, films, sorted(provider_columns), Path(out))
    console.print(f"Exported {len(films)} films to {out}")


def _refresh_similarity_pool(
    cfg,
    username: str,
    sample_count: int = 10,
    base_user_limit: int | None = None,
) -> list[str]:
    scores = compute_similarity_scores(
        cfg.database_path,
        username,
        similarity=cfg.social_similarity,
        normalize_top=False,
    )
    if not scores:
        return []

    remaining = list(scores[:base_user_limit] if base_user_limit is not None else scores)
    if not remaining:
        return []

    weights = [max(0.0, s.similarity) for s in remaining]
    if all(w == 0 for w in weights):
        weights = [1.0 for _ in remaining]

    added = 0
    added_usernames: list[str] = []
    attempts = 0
    max_attempts = sample_count * 6
    following_pages: dict[str, list[FolloweeSummary]] = {}
    while added < sample_count and attempts < max_attempts:
        attempts += 1
        base = random.choices(remaining, weights=weights, k=1)[0]
        followee = _random_followee(base.username, cfg, following_pages)
        if not followee:
            continue
        try:
            already_known = _record_similarity_followee(cfg, base.username, followee)
        except sqlite3.OperationalError as exc:
            console.print(
                f"[yellow]Skipping followee metadata write for {followee.username}: {exc}[/yellow]"
            )
            continue
        if already_known:
            continue
        try:
            ingest_user(
                followee.username,
                cfg,
                refresh=True,
                include_diary=False,
                include_films=True,
                include_likes=False,
                include_watchlist=True,
            )
            added += 1
            added_usernames.append(followee.username)
        except Exception as exc:  # noqa: BLE001
            console.print(f"[yellow]Failed ingest for {followee.username}: {exc}[/yellow]")

    return added_usernames


def _record_similarity_followee(cfg, base_username: str, followee) -> bool:
    for attempt in range(1, 4):
        try:
            with repo.connect(cfg.database_path) as conn:
                if repo.select_user_id(conn, followee.username):
                    return True
                src_id = repo.ensure_user(conn, base_username)
                dst_id = repo.upsert_user_stats(
                    conn,
                    followee.username,
                    followee.display_name,
                    followee.followers,
                    followee.following,
                    followee.watched,
                )
                repo.upsert_graph_edge(conn, src_id, dst_id, 1)
                conn.commit()
                return False
        except sqlite3.OperationalError as exc:
            if "database is locked" not in str(exc).lower() or attempt == 3:
                raise
            console.print(
                f"[yellow]Retry {attempt} for similarity-pool DB write ({followee.username}): "
                f"{exc}[/yellow]"
            )
    return False


def _random_followee(
    username: str, cfg, following_pages: dict[str, list[FolloweeSummary]]
) -> FolloweeSummary | None:
    with repo.connect(cfg.database_path) as conn:
        following_count = repo.select_following_count(conn, username)
    pages = max(1, math.ceil(following_count / 10)) if following_count > 0 else 1
    page = random.randint(1, pages)
    if page == 1:
        url = f"https://letterboxd.com/{username}/following/"
    else:
        url = f"https://letterboxd.com/{username}/following/page/{page}/"

    if url in following_pages:
        entries = following_pages[url]
        return random.choice(entries) if entries else None

    def fetch_entries():
        html = browser_fetch(url, user_agent=cfg.app.user_agent).content
        if is_challenge_page(html):
            return None
        return parse_following_entries(html)

    def on_error(exc: Exception, attempt: int) -> None:
        console.print(f"[yellow]Retry {attempt} for followees of {username}: {exc}[/yellow]")

    entries = retry(fetch_entries, attempts=3, delay_seconds=2.0, on_error=on_error)
    if entries is not None:
        following_pages[url] = entries
    if not entries:
        return None
    return random.choice(entries)


@app.command()
def status(username: str) -> None:
    """Show ingestion status for a user."""
    cfg = load_config()
    ensure_db(cfg.database_path)
    console.print(f"Status for: {username}")
    console.print("Status not implemented yet. This is a scaffold.")


@app.command()
def similarities(username: str, limit: int = 25, normalize_top: bool = True) -> None:
    """Print followee similarity scores for a user."""
    cfg = load_config()
    ensure_db(cfg.database_path)
    scores = compute_similarity_scores(
        cfg.database_path,
        username,
        similarity=cfg.social_similarity,
        normalize_top=normalize_top,
    )
    console.print(f"Similarities for: {username}")
    for entry in scores[:limit]:
        name = entry.display_name or entry.username
        avg_diff = f"{entry.avg_diff:.2f}" if entry.avg_diff is not None else "-"
        console.print(
            f"{entry.similarity:.3f}  {name} ({entry.username})  "
            f"j_norm={entry.jaccard:.3f} r_norm={entry.rating_similarity:.3f} "
            f"overlap={entry.overlap} rated={entry.rated_overlap} avg_diff={avg_diff}"
        )


@app.command()
def similarity_explain(username: str, followee: str, limit: int = 10) -> None:
    """Explain similarity between two users using rating z-scores."""
    cfg = load_config()
    ensure_db(cfg.database_path)
    with repo.connect(cfg.database_path) as conn:
        root_id = conn.execute(
            "SELECT id FROM users WHERE username = ?",
            (username,),
        ).fetchone()
        followee_id = conn.execute(
            "SELECT id FROM users WHERE username = ?",
            (followee,),
        ).fetchone()
        if not root_id or not followee_id:
            console.print("User not found.")
            return
        root_id = root_id[0]
        followee_id = followee_id[0]
        rating_stats = repo.select_user_rating_stats(conn, [root_id, followee_id])
        shared = repo.select_shared_rated_films(conn, root_id, followee_id)

    root_stats = rating_stats.get(root_id)
    followee_stats = rating_stats.get(followee_id)
    if not shared:
        console.print("No shared rated films.")
        return

    def zscore(rating: float, stats: tuple[float, float] | None):
        if not stats:
            return None
        mean, std = stats
        if std == 0:
            return None
        return (rating - mean) / std

    disagreements = []
    for title, year, r1, r2 in shared:
        z1 = zscore(r1, root_stats)
        z2 = zscore(r2, followee_stats)
        if z1 is None or z2 is None:
            continue
        disagreements.append((abs(z1 - z2), title, year, r1, r2, z1, z2))

    if not disagreements:
        console.print("Not enough rating data to compute z-score disagreements.")
        return

    disagreements.sort(key=lambda x: x[0], reverse=True)
    console.print(
        f"Top {min(limit, len(disagreements))} disagreements (z-score) "
        f"between {username} and {followee}:"
    )
    for diff, title, year, r1, r2, z1, z2 in disagreements[:limit]:
        year_str = f" ({year})" if year else ""
        console.print(
            f"{diff:.2f}  {title}{year_str}  "
            f"{username}={r1:.1f} (z={z1:+.2f})  {followee}={r2:.1f} (z={z2:+.2f})"
        )
