from pathlib import Path
from types import SimpleNamespace

from typer.testing import CliRunner

from letterboxd_recs import cli
from letterboxd_recs.db import repo
from letterboxd_recs.db.conn import ensure_db
from letterboxd_recs.ingest.letterboxd import ingest
from letterboxd_recs.models.social_simple import SocialScore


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
            html += """<p class="text-footer">100 mins</p><div id="tab-panel-details"><a href="/films/language/english/">English</a></div>"""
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
