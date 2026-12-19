import json
import re
from datetime import date
from pathlib import Path
from types import SimpleNamespace

from letterboxd_recs import cli
from letterboxd_recs.availability.providers import Showtime, showtime_key
from letterboxd_recs.db import repo
from letterboxd_recs.db.conn import ensure_db
from letterboxd_recs.ingest.letterboxd.parse import FilmDetails
from letterboxd_recs.models.social_simple import SocialScore


def _extract_payload(out_path: Path) -> dict:
    html = out_path.read_text(encoding="utf-8")
    match = re.search(
        r'<script id="recs-data" type="application/json">(.*?)</script>',
        html,
        re.DOTALL,
    )
    assert match is not None
    return json.loads(match.group(1))


class _FakeConn:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return None


def test_export_html_includes_movement_from_previous_publish(
    tmp_path, monkeypatch
) -> None:
    out_path = tmp_path / "index.html"
    cli.render_recs_html(
        "spazznolo",
        [
            cli.ExportFilm(
                title="Movie A",
                year=2020,
                genres=["Drama"],
                score=1.0,
                score_scaled=8.5,
                letterboxd_url="https://letterboxd.com/film/movie-a/",
                providers={"netflix": True},
                stream=True,
            ),
            cli.ExportFilm(
                title="Movie B",
                year=2021,
                genres=["Comedy"],
                score=0.9,
                score_scaled=7.0,
                letterboxd_url="https://letterboxd.com/film/movie-b/",
                providers={"netflix": False},
                stream=False,
            ),
        ],
        ["netflix"],
        out_path,
    )

    cfg = SimpleNamespace(
        database_path=str(tmp_path / "test.sqlite"), app=SimpleNamespace(region="CA")
    )
    results = [
        SimpleNamespace(
            film_id=2,
            title="Movie B",
            year=2021,
            genres="Comedy",
            score=0.9,
        ),
        SimpleNamespace(
            film_id=1,
            title="Movie A",
            year=2020,
            genres="Drama",
            score=0.8,
        ),
        SimpleNamespace(
            film_id=3,
            title="Movie C",
            year=2022,
            genres="Sci-Fi",
            score=0.7,
        ),
    ]

    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    monkeypatch.setattr(cli, "ensure_db", lambda path: None)
    monkeypatch.setattr(cli, "_base_recommendations", lambda *args, **kwargs: results)
    monkeypatch.setattr(
        cli,
        "_scaled_scores",
        lambda _results: {2: 9.0, 1: 8.0, 3: 7.0},
    )
    monkeypatch.setattr(
        cli.repo,
        "connect",
        lambda path: _FakeConn(),
    )
    monkeypatch.setattr(
        cli.repo,
        "select_film_slugs",
        lambda conn, film_ids: {
            1: "movie-a",
            2: "movie-b",
            3: "movie-c",
        },
    )
    monkeypatch.setattr(
        cli.repo,
        "select_verified_offers",
        lambda *args: {
            1: {"streaming_providers": '["netflix"]', "rental_providers": "[]"},
            2: {"streaming_providers": "[]", "rental_providers": '["apple_itunes"]'},
            3: {"streaming_providers": '["netflix"]', "rental_providers": "[]"},
        },
    )
    monkeypatch.setattr(cli.repo, "select_film_details", lambda *args: {})

    cli._export_html("spazznolo", limit=3, out=str(out_path), showtimes={})
    payload = _extract_payload(out_path)

    assert "Movement" in out_path.read_text(encoding="utf-8")
    assert [film["title"] for film in payload["films"]] == ["Movie B", "Movie A", "Movie C"]
    assert payload["films"][0]["previous_rank"] == 2
    assert payload["films"][0]["rank_change"] == 1
    assert payload["films"][1]["previous_rank"] == 1
    assert payload["films"][1]["rank_change"] == -1
    assert payload["films"][2]["previous_rank"] is None
    assert payload["films"][2]["rank_change"] is None


def test_export_html_preserves_raw_scores_in_payload(tmp_path, monkeypatch) -> None:
    out_path = tmp_path / "index.html"

    cfg = SimpleNamespace(
        database_path=str(tmp_path / "test.sqlite"), app=SimpleNamespace(region="CA")
    )
    results = [
        SimpleNamespace(
            film_id=1,
            title="Movie A",
            year=2020,
            genres="Drama",
            score=0.912345,
        ),
    ]

    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    monkeypatch.setattr(cli, "ensure_db", lambda path: None)
    monkeypatch.setattr(cli, "_base_recommendations", lambda *args, **kwargs: results)
    monkeypatch.setattr(
        cli.repo,
        "connect",
        lambda path: _FakeConn(),
    )
    monkeypatch.setattr(
        cli.repo,
        "select_film_slugs",
        lambda conn, film_ids: {1: "movie-a"},
    )
    monkeypatch.setattr(
        cli.repo,
        "select_verified_offers",
        lambda *args: {
            1: {"streaming_providers": '["netflix"]', "rental_providers": "[]"}
        },
    )
    monkeypatch.setattr(cli.repo, "select_film_details", lambda *args: {})

    cli._export_html("spazznolo", limit=1, out=str(out_path), showtimes={})
    payload = _extract_payload(out_path)

    assert payload["films"][0]["score"] == 0.912345
    assert payload["films"][0]["score_scaled"] == 0.912345


def test_export_requires_verified_offers_or_local_showtimes(
    tmp_path, monkeypatch
) -> None:
    db_path = str(tmp_path / "test.sqlite")
    cfg = SimpleNamespace(database_path=db_path, app=SimpleNamespace(region="CA"))
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    ensure_db(db_path)
    titles = ["Unknown", "Rental", "Theatre", "Stream", "Legacy", "Purchase only"]
    with repo.connect(db_path) as conn:
        films = []
        for rank, name in enumerate(titles, 1):
            repo.upsert_film_metadata(conn, f"film-{rank}", name, 2026, "Drama")
            film_id = conn.execute(
                "SELECT id FROM films WHERE letterboxd_id = ?", (f"film-{rank}",)
            ).fetchone()[0]
            films.append(SocialScore(film_id, name, 2026, "Drama", 10 - rank))
            repo.save_film_details(
                conn,
                film_id,
                FilmDetails(100, "French, English", original_language="French"),
            )
        repo.upsert_film_availability_flags(
            conn,
            films[1].film_id,
            "CA",
            {"apple_itunes": True},
            streaming=set(),
            rentals={"apple_itunes"},
        )
        repo.upsert_film_availability_flags(
            conn,
            films[3].film_id,
            "CA",
            {"netflix": True},
            True,
            streaming={"netflix"},
            rentals=set(),
        )
        repo.upsert_film_availability_flags(
            conn, films[4].film_id, "CA", {"netflix": True}, True
        )
        repo.upsert_film_availability_flags(
            conn, films[5].film_id, "CA", {}, streaming=set(), rentals=set()
        )

    url = "https://www.cinemaclock.com/vancouver-bc/movie-times/theatre-2026"
    showtimes = {
        showtime_key("Theatre", 2026): Showtime(url=url, until=date(2027, 1, 1))
    }
    out = tmp_path / "index.html"
    cli._export_html("root", 6, str(out), ranked=films, showtimes=showtimes)
    records = _extract_payload(out)["films"]
    assert [film["title"] for film in records] == ["Rental", "Theatre", "Stream"]
    assert [film["current_rank"] for film in records] == [2, 3, 4]
    assert records[0]["rentals"] == ["apple_itunes"]
    assert records[1]["showtimes_url"] == url
    assert records[2]["streaming"] == ["netflix"]
    assert all(
        film["runtime_minutes"] == 100 and film["original_language"] == "French"
        for film in records
    )
    priority = _extract_payload(out)["provider_priority"]
    assert priority["stream"][:3] == ["netflix", "disney_plus", "prime_video"]
    assert priority["rent"][:3] == ["amazon", "apple_itunes", "google_play_movies"]


def test_export_html_includes_sortable_rank_and_movement_controls(tmp_path) -> None:
    out_path = tmp_path / "index.html"

    cli.render_recs_html(
        "spazznolo",
        [
            cli.ExportFilm(
                title="Movie A",
                year=2020,
                genres=["Drama"],
                score=1.0,
                score_scaled=8.5,
                letterboxd_url="https://letterboxd.com/film/movie-a/",
                providers={"netflix": True},
                stream=True,
                current_rank=1,
                previous_rank=3,
                rank_change=2,
            ),
        ],
        ["netflix"],
        out_path,
    )

    html = out_path.read_text(encoding="utf-8")

    assert 'id="sort-rank"' in html
    assert 'id="sort-movement"' in html
    assert 'let sortKey = "rank";' in html
    assert 'let sortDirection = "asc";' in html
    assert "sortKey === \"movement\"" in html
    assert "sortDirection = sortDirection === \"asc\" ? \"desc\" : \"asc\";" in html


def test_export_html_does_not_clamp_scores_to_zero_to_ten(tmp_path) -> None:
    out_path = tmp_path / "index.html"

    cli.render_recs_html(
        "spazznolo",
        [
            cli.ExportFilm(
                title="Movie A",
                year=2020,
                genres=["Drama"],
                score=18.23687,
                score_scaled=18.23687,
                letterboxd_url="https://letterboxd.com/film/movie-a/",
                providers={"netflix": True},
                stream=True,
                current_rank=1,
            ),
        ],
        ["netflix"],
        out_path,
    )

    html = out_path.read_text(encoding="utf-8")

    assert "Math.max(0, Math.min(10" not in html


def test_weekly_exports_top_5000_movies(monkeypatch) -> None:
    called: dict[str, int] = {}
    cfg = SimpleNamespace(database_path="ignored.sqlite")

    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    monkeypatch.setattr(cli, "ensure_db", lambda path: None)
    monkeypatch.setattr(cli, "_refresh_similar_users", lambda *args, **kwargs: (0, 0))
    monkeypatch.setattr(cli, "_refresh_similarity_pool", lambda *args, **kwargs: [])
    monkeypatch.setattr(cli, "_base_recommendations", lambda *args, **kwargs: [])
    monkeypatch.setattr(cli, "_weekly_genre_affinity", lambda *args, **kwargs: {})
    monkeypatch.setattr(cli, "_vancouver_showtimes", lambda *args, **kwargs: {})
    monkeypatch.setattr(
        cli,
        "_update_top_availability",
        lambda *args, **kwargs: cli.AvailabilityUpdate(
            updated=0, skipped_without_slug=0, cached=0
        ),
    )

    def _fake_export_html(username, limit, out, **kwargs):
        called["limit"] = limit

    monkeypatch.setattr(cli, "_export_html", _fake_export_html)

    cli.weekly()

    assert called["limit"] == 5000
