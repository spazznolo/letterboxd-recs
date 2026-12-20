from datetime import datetime, timedelta
import json
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from typer.testing import CliRunner

from letterboxd_recs import cli
from letterboxd_recs.availability.providers import showtime_key
from letterboxd_recs.db import repo
from letterboxd_recs.db.conn import ensure_db
from letterboxd_recs.ingest.letterboxd import ingest
from letterboxd_recs.models.social_simple import SocialScore


def test_vancouver_showtimes_combines_sources_and_reuses_cache(
    tmp_path, monkeypatch
) -> None:
    today = datetime.now(ZoneInfo("America/Vancouver")).date()
    tomorrow = today + timedelta(days=1)
    html = f"""<script>aMd("t12d{today:%m%d}",["one","two"]);</script>
    <div class="movieblock" id="one"><h3 class="movietitle"><a href="/movies/film-2026">Film</a></h3></div>
    <div class="movieblock" id="two"><h3 class="movietitle"><a href="/movies/classic-1990">Classic</a></h3></div>"""
    catalog = [
        {"id": 1, "name": "Film", "releaseDate": "2026-12-01", "filmUrl": "film"},
        {
            "id": 2,
            "name": "Club Kid",
            "releaseDate": "2026-11-13",
            "filmUrl": "club-kid",
        },
        {
            "id": 3,
            "name": "Sold Out",
            "releaseDate": "2026-12-01",
            "filmUrl": "sold-out",
        },
    ]
    movies = []
    for entry in catalog:
        sessions = [
            {"showStartDateTime": f"{tomorrow}T15:00:00", "isSoldOut": entry["id"] == 3}
        ]
        sessions.append(
            {"showStartDateTime": f"{tomorrow + timedelta(days=7)}T15:00:00"}
        )
        movies.append({"id": entry["id"], "experiences": [{"sessions": sessions}]})
    payload = json.dumps(
        {
            "movies": catalog,
            "theatres": [{"theatreId": 1147, "dates": [{"movies": movies}]}],
        }
    )
    cfg = SimpleNamespace(
        app=SimpleNamespace(region="CA", cache_dir=str(tmp_path), user_agent="test")
    )
    monkeypatch.setattr(
        cli, "browser_fetch", lambda *args, **kwargs: SimpleNamespace(content=html)
    )
    monkeypatch.setattr(cli, "fetch_cineplex_showtimes", lambda *args, **kwargs: payload)

    screenings = cli._vancouver_showtimes(cfg, refresh=True)
    assert set(screenings) == {
        showtime_key("Film", 2026),
        showtime_key("Club Kid", 2026),
        showtime_key("Classic", 1990),
    }
    assert screenings[showtime_key("Film", 2026)].until == tomorrow
    assert screenings[showtime_key("Club Kid", 2026)].url == (
        "https://www.cineplex.com/movie/club-kid"
    )
    assert screenings[showtime_key("Classic", 1990)].url.startswith(
        "https://www.cinemaclock.com/"
    )
    assert cli._vancouver_showtimes(cfg) == screenings

    def unavailable(*args, **kwargs):
        raise ValueError("Cineplex unavailable")

    monkeypatch.setattr(cli, "fetch_cineplex_showtimes", unavailable)
    assert cli._vancouver_showtimes(cfg, refresh=True) == screenings


def test_expired_availability_reuses_verified_source_and_full_refresh(
    tmp_path, monkeypatch
) -> None:
    db_path = str(tmp_path / "test.sqlite")
    cfg = SimpleNamespace(
        database_path=db_path,
        app=SimpleNamespace(region="CA", cache_dir=str(tmp_path), user_agent="test"),
    )
    ensure_db(db_path)
    with repo.connect(db_path) as conn:
        repo.upsert_film_metadata(conn, "candidate", "Candidate", 2020, "Drama")
        film_id = conn.execute(
            "SELECT id FROM films WHERE letterboxd_id = 'candidate'"
        ).fetchone()[0]
    ranked = [SocialScore(film_id, "Candidate", 2020, "Drama", 1.0)]
    url = "https://letterboxd.com/film/candidate/"
    csi_url = "https://letterboxd.com/csi/film/candidate/availability/?esiAllowCountry=true"
    film_html = """<script>geolocation.country = 'CA';</script>
        <p class="text-footer">100 mins</p>
        <div id="tab-panel-details"><h3>Language</h3><div><a href="/films/language/english/">English</a></div></div>
        <a id="tab-genres">Genres</a><div id="tab-panel-genres"><a href="/films/genre/drama/">Drama</a></div>
        <div data-src="/csi/film/candidate/availability/?esiAllowCountry=true"></div>"""
    offer_html = """<section class="watch-panel"><p class="service" id="source-netflix"><a class="label"><span class="locale">CA</span></a><span class="options"><a class="-stream">Stream</a></span></p></section>"""
    fetched_urls = []

    def fetch(request_url, user_agent):
        fetched_urls.append(request_url)
        return SimpleNamespace(content=film_html if request_url == url else offer_html)

    monkeypatch.setattr(cli, "browser_fetch", fetch)
    first = cli._update_top_availability(cfg, "root", ranked=ranked, ttl_days=8)
    assert first.updated == 1
    assert fetched_urls == [url, csi_url]
    fetched_urls.clear()
    warm = cli._update_top_availability(cfg, "root", ranked=ranked, ttl_days=8)
    assert warm.cached == 1 and fetched_urls == []

    with repo.connect(db_path) as conn:
        conn.execute("UPDATE film_availability_flags SET last_updated = '2000-01-01'")
    second = cli._update_top_availability(cfg, "root", ranked=ranked, ttl_days=8)
    assert second.updated == 1
    assert fetched_urls == [csi_url]
    with repo.connect(db_path) as conn:
        assert repo.select_verified_offers(conn, "CA", 8)[film_id]["streaming_providers"] == '["netflix"]'
        assert repo.select_film_details(conn, [film_id])[film_id]["original_language"] == "English"
        conn.execute("UPDATE film_availability_flags SET last_updated = '2000-01-01'")
    fetched_urls.clear()
    offer_html = '<section class="watch-panel"></section>'
    cli._update_top_availability(cfg, "root", ranked=ranked, ttl_days=8)
    assert fetched_urls == [csi_url, url]
    with repo.connect(db_path) as conn:
        assert repo.select_verified_offers(conn, "CA", 8)[film_id]["streaming_providers"] == "[]"
    fetched_urls.clear()
    cli._update_top_availability(cfg, "root", ranked=ranked, ttl_days=None)
    assert fetched_urls == [url, csi_url]


def test_refresh_similarity_pool_uses_shallow_ingest_and_skips_failures(
    tmp_path, monkeypatch
) -> None:
    db_path = tmp_path / "test.sqlite"
    ensure_db(str(db_path))

    with repo.connect(str(db_path)) as conn:
        repo.ensure_user(conn, "base-user")
        conn.commit()

    cfg = SimpleNamespace(
        database_path=str(db_path),
        social_similarity=SimpleNamespace(),
    )
    scores = [SimpleNamespace(username="base-user", similarity=1.0)]
    followees = iter(
        [
            SimpleNamespace(
                username="blocked-user",
                display_name="Blocked User",
                followers=10,
                following=10,
                watched=10,
            ),
            SimpleNamespace(
                username="good-user",
                display_name="Good User",
                followers=10,
                following=10,
                watched=10,
            ),
        ]
    )
    ingest_calls: list[tuple[str, bool]] = []

    monkeypatch.setattr(cli, "compute_similarity_scores", lambda *args, **kwargs: scores)
    monkeypatch.setattr(cli, "_random_followee", lambda *args: next(followees, None))

    def fake_ingest_user(username, cfg, refresh, **kwargs):
        ingest_calls.append((username, refresh))
        if username == "blocked-user":
            raise RuntimeError("blocked")
        return SimpleNamespace()

    monkeypatch.setattr(cli, "ingest_user", fake_ingest_user)

    added = cli._refresh_similarity_pool(
        cfg,
        username="root",
        sample_count=1,
        base_user_limit=1,
    )

    assert added == ["good-user"]
    assert ingest_calls == [
        ("blocked-user", True),
        ("good-user", True),
    ]


def test_weekly_command_reuses_profiles_and_availability(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    fixture_dir = Path(__file__).parent / "fixtures"
    config_path = Path(__file__).parents[1] / "config.toml"
    config = config_path.read_text().replace(
        "rate_limit_seconds = 2.0", "rate_limit_seconds = 0.0"
    )
    Path("config.toml").write_text(config)
    cfg = cli.load_config()
    ensure_db(cfg.database_path)
    with repo.connect(cfg.database_path) as conn:
        repo.ensure_user(conn, "root")
        repo.ensure_user(conn, "peer")
        repo.upsert_film_metadata(conn, "candidate", "Candidate", 2020, "Drama")
        film_id = conn.execute(
            "SELECT id FROM films WHERE letterboxd_id = 'candidate'"
        ).fetchone()[0]

    fetches = []

    def fetch(url, user_agent):
        fetches.append(url)
        fixture = "profile.html"
        if "/films/" in url:
            fixture = "films.html"
        elif "/watchlist/" in url:
            fixture = "watchlist.html"
        elif "/film/" in url:
            fixture = "film_page.html"
        html = (fixture_dir / fixture).read_text()
        if fixture == "film_page.html":
            html = html.replace("/films/genre/comedy/", "/films/genre/animation/")
            html = html.replace(">Comedy<", ">Animation<")
            html += """<p class="text-footer">100 mins</p><div id="tab-panel-details"><h3>Language</h3><div><a href="/films/language/english/">English</a></div></div>"""
            html += """<p class="service" id="source-netflix"><a class="label"><span class="locale">CA</span></a><span class="options"><a class="-stream">Stream</a></span></p>"""
        return SimpleNamespace(content=html)

    monkeypatch.setattr(ingest, "browser_fetch", fetch)
    monkeypatch.setattr(cli, "browser_fetch", fetch)
    monkeypatch.setattr(cli, "_vancouver_showtimes", lambda *args, **kwargs: {})
    monkeypatch.setattr(
        cli,
        "compute_similarity_scores",
        lambda *args, **kwargs: [SimpleNamespace(username="peer", similarity=1.0)],
    )
    ranked = [SocialScore(film_id, "Candidate", 2020, "Drama", 1.0)]
    monkeypatch.setattr(cli, "_base_recommendations", lambda *args: ranked)
    args = [
        "weekly",
        "--username",
        "root",
        "--new-users",
        "0",
        "--out",
        "one.html",
        "--mirror-out",
        "two.html",
    ]

    cold = CliRunner().invoke(cli.app, args)
    assert cold.exit_code == 0, cold.exception
    assert len(fetches) == 6
    fetches.clear()

    incremental = CliRunner().invoke(cli.app, args)
    assert incremental.exit_code == 0, incremental.exception
    assert len(fetches) == 5
    assert "cached=1" in incremental.output
    assert Path("one.html").read_bytes() == Path("two.html").read_bytes()
    html = Path("one.html").read_text()
    assert '"runtime_minutes": 100' in html
    assert '"streaming": ["netflix"]' in html
    assert '"languages": "English"' in html
    assert '"original_language": "English"' in html
    assert '"genres": ["Drama", "Animation"]' in html
    fetches.clear()

    full = CliRunner().invoke(cli.app, args + ["--full-refresh"])
    assert full.exit_code == 0, full.exception
    assert len(fetches) == 7


def test_weekly_rotation_keeps_strongest_picks_and_uses_recent_ratings() -> None:
    ranked = [
        SocialScore(rank, f"Film {rank}", 2020, "Drama" if rank % 2 else "Horror", 1.0)
        for rank in range(1, 20)
    ]
    first = cli._rotate_weekly_picks(ranked, {"Horror": 0.5}, week=0)
    second = cli._rotate_weekly_picks(ranked, {"Horror": 0.5}, week=1)
    drama = cli._rotate_weekly_picks(ranked, {"Drama": 0.5}, week=0)

    assert first[:7] == second[:7] == ranked[:7]
    assert not set(first[7:10]) & set(second[7:10])
    assert {item.genres for item in first[7:10]} == {"Horror"}
    assert drama[7].genres == "Drama"
    assert drama[7:10] != first[7:10]
    assert set(ranked) == set(first) == set(second)
