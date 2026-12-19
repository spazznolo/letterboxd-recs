from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable
from letterboxd_recs.availability.providers import (
    RENTAL_PROVIDER_PRIORITY,
    STREAMING_PROVIDER_PRIORITY,
)


@dataclass(frozen=True)
class ExportFilm:
    title: str
    year: int | None
    genres: list[str]
    score: float
    score_scaled: float
    letterboxd_url: str | None
    providers: dict[str, bool]
    stream: bool
    current_rank: int | None = None
    previous_rank: int | None = None
    rank_change: int | None = None
    weekly_pick: bool = False
    streaming: tuple[str, ...] | None = None
    rentals: tuple[str, ...] | None = None
    runtime_minutes: int | None = None
    languages: str | None = None
    original_language: str | None = None
    showtimes_url: str | None = None
    showtimes_until: str | None = None


def render_recs_html(
    username: str,
    films: Iterable[ExportFilm],
    provider_columns: list[str],
    out_path: Path,
) -> None:
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "username": username,
        "providers": provider_columns,
        "provider_priority": {
            "stream": STREAMING_PROVIDER_PRIORITY,
            "rent": RENTAL_PROVIDER_PRIORITY,
        },
        "films": [film.__dict__ for film in films],
    }
    data_json = json.dumps(payload, ensure_ascii=True).replace("<", "\\u003c")
    html = _HTML_TEMPLATE.replace("/*__DATA__*/", data_json)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html, encoding="utf-8")


def load_previous_rankings(out_path: Path) -> dict[tuple[str, str], int]:
    if not out_path.exists():
        return {}
    try:
        html = out_path.read_text(encoding="utf-8")
    except OSError:
        return {}
    match = re.search(
        r'<script id="recs-data" type="application/json">(.*?)</script>',
        html,
        re.DOTALL,
    )
    if match is None:
        return {}
    try:
        payload = json.loads(match.group(1))
    except json.JSONDecodeError:
        return {}

    rankings: dict[tuple[str, str], int] = {}
    for idx, film in enumerate(payload.get("films", []), start=1):
        key = film_identity_key(film)
        if key is None or key in rankings:
            continue
        rankings[key] = film.get("current_rank") or idx
    return rankings


def film_identity_key(film: ExportFilm | dict[str, Any]) -> tuple[str, str] | None:
    if isinstance(film, ExportFilm):
        letterboxd_url = film.letterboxd_url
        title = film.title
        year = film.year
    else:
        letterboxd_url = film.get("letterboxd_url")
        title = film.get("title")
        year = film.get("year")

    if isinstance(letterboxd_url, str) and letterboxd_url:
        return ("url", letterboxd_url.rstrip("/"))
    if isinstance(title, str) and title:
        year_text = "" if year is None else str(year)
        return ("title-year", f"{title.strip().lower()}::{year_text}")
    return None


_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
  <head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1.0" />
    <title>Letterboxd Recs</title>
    <style>
      :root {
        --bg: #0d0f11;
        --panel: #14181c;
        --text: #f3f3f3;
        --muted: #9aa3ad;
        --rule: #252a30;
        --accent: #f3f3f3;
        --mono: "SF Mono", ui-monospace, SFMono-Regular, Menlo, monospace;
      }

      * { box-sizing: border-box; }

      body {
        margin: 0;
        font-family: "Graphik", "Helvetica Neue", Arial, sans-serif;
        background: var(--bg);
        color: var(--text);
        min-height: 100vh;
      }

      .toolbar {
        padding: 28px clamp(20px, 6vw, 96px) 14px;
      }

      .subtitle {
        color: var(--muted);
        font-size: 12px;
        font-family: var(--mono);
        letter-spacing: 0.06em;
        text-transform: uppercase;
      }

      .content {
        padding: 0 clamp(20px, 6vw, 96px) 60px;
      }

      .grid {
        display: grid;
        gap: 0;
        border-top: 1px solid var(--rule);
      }

      .row,
      .controls-row {
        display: grid;
        grid-template-columns: 44px 58px 52px minmax(0, 1.8fr) 50px 66px minmax(0, 1fr) minmax(0, .9fr) minmax(0, 1.2fr) 90px;
        gap: 8px;
        align-items: center;
        padding: 10px 4px;
        border-bottom: 1px solid var(--rule);
        font-size: 14px;
      }

      .row { height: 38px; }
      .language-short { display: none; }

      .row > * {
        min-width: 0;
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
      }

      .controls-row > * { min-width: 0; }

      .controls-row {
        font-family: var(--mono);
        font-size: 12px;
        color: var(--muted);
        text-transform: uppercase;
        letter-spacing: 0.08em;
      }

      .controls-row button {
        appearance: none;
        background: none;
        border: 0;
        color: inherit;
        cursor: pointer;
        font: inherit;
        letter-spacing: inherit;
        padding: 0;
        text-align: left;
        text-transform: inherit;
      }

      .controls-row button:hover {
        color: var(--text);
      }

      .controls-row button.active {
        color: var(--text);
      }

      .toolbar select,
      .controls-row select,
      .controls-row input {
        max-width: 100%;
        background: var(--panel);
        border: 1px solid var(--rule);
        padding: 6px 8px;
        color: var(--text);
        font-size: 12px;
        font-family: var(--mono);
      }

      .controls-row input[type="number"] {
        max-width: 72px;
      }

      .controls-row .toggle {
        display: flex;
        align-items: center;
        gap: 8px;
        font-size: 11px;
        text-transform: none;
        letter-spacing: 0.02em;
      }

      .row span {
        font-family: var(--mono);
      }

      .row .title {
        font-family: "Tiempos Headline", "Times New Roman", serif;
        font-size: 16px;
        font-weight: 600;
      }

      .row .title-link {
        color: var(--text);
        text-decoration: none;
      }

      .row .title-link:hover {
        text-decoration: underline;
      }

      .row .genres {
        color: var(--muted);
        font-size: 13px;
      }

      .row .availability {
        text-transform: uppercase;
        letter-spacing: 0.08em;
        font-size: 11px;
        color: var(--muted);
      }

      .row .availability strong {
        color: var(--accent);
      }

      .row .movement {
        font-size: 12px;
        letter-spacing: 0.04em;
        text-transform: uppercase;
      }

      .row .movement.up {
        color: #7dd3a0;
      }

      .row .movement.down {
        color: #f59e8b;
      }

      .row .movement.flat,
      .row .movement.new {
        color: var(--muted);
      }

      @media (max-width: 900px) {
        .row,
        .controls-row {
          grid-template-columns: 38px 46px minmax(0, 1.75fr) 47px 60px minmax(0, 1fr) minmax(0, 1fr) 76px;
          font-size: 13px;
        }
        .controls-row input[type="number"] {
          max-width: 64px;
        }
        .row > :nth-child(2), .controls-row > :nth-child(2),
        .row > :nth-child(8), .controls-row > :nth-child(8) { display: none; }
        .row span { font-family: "Tiempos Headline", "Times New Roman", serif; }
      }

      @media (max-width: 640px) {
        .row,
        .controls-row {
          grid-template-columns: minmax(0, 1.6fr) 38px minmax(0, .95fr) minmax(0, 1.15fr) 52px;
          gap: 5px;
          font-size: 12px;
        }
        .row > :nth-child(1), .controls-row > :nth-child(1),
        .row > :nth-child(3), .controls-row > :nth-child(3),
        .row > :nth-child(5), .controls-row > :nth-child(5) { display: none; }
        .controls-row select, .controls-row input { padding: 4px 2px; }
        .row { height: 35px; padding: 7px 4px; }
        .language-full { display: none; }
        .language-short { display: inline; }
        .row .availability { font-size: 10px; letter-spacing: 0; }
      }
    </style>
  </head>
  <body>
    <section class="toolbar">
      <div class="subtitle" id="subtitle"></div>
      <label class="subtitle">Animation <select id="animation"><option value="">Any</option><option value="only">Only</option><option value="exclude">Exclude</option></select></label>
    </section>

    <section class="content">
      <div class="grid" id="grid">
        <div class="controls-row">
          <span><button id="sort-rank" type="button">Rank</button></span>
          <span><button id="sort-movement" type="button">Movement</button></span>
          <span>Score</span>
          <span>Title</span>
          <span>Min Year <input id="minYear" type="number" placeholder="min" /></span>
          <span>Min <input id="maxRuntime" type="number" min="1" placeholder="max" aria-label="Maximum runtime in minutes" /></span>
          <span><span class="language-full">Language</span><span class="language-short">Lang</span> <select id="language"></select></span>
          <span>Genre <select id="genre"></select></span>
          <span>Provider <select id="provider"></select></span>
          <span>Available <select id="availability"><option value="">Any</option><option value="stream">Stream</option><option value="rent">Rent</option><option value="theatre">Theatres</option></select></span>
        </div>
        <div id="rows"></div>
      </div>
    </section>

    <script id="recs-data" type="application/json">/*__DATA__*/</script>
    <script>
      window.addEventListener("DOMContentLoaded", () => {
        let data;
        try {
          const raw = document.getElementById("recs-data").textContent || "{}";
          data = JSON.parse(raw);
        } catch (err) {
          console.error("Failed to parse recs data", err);
          data = { username: "unknown", generated_at: "", providers: [], films: [] };
        }
        const subtitle = document.getElementById("subtitle");
        if (subtitle) {
          subtitle.textContent = `Last Updated: ${data.generated_at}`;
        }

        const providerSelect = document.getElementById("provider");
        const genreSelect = document.getElementById("genre");
        const animationSelect = document.getElementById("animation");
        const minYearInput = document.getElementById("minYear");
        const availabilitySelect = document.getElementById("availability");
        const maxRuntimeInput = document.getElementById("maxRuntime");
        const languageSelect = document.getElementById("language");
        const sortRankButton = document.getElementById("sort-rank");
        const sortMovementButton = document.getElementById("sort-movement");
        const rows = document.getElementById("rows");

        if (!providerSelect || !genreSelect || !minYearInput || !availabilitySelect || !sortRankButton || !sortMovementButton || !rows) return;

        let sortKey = "rank";
        let sortDirection = "asc";

        const filmGenres = film => (film.genres || []).map(genre => /^(animation|animated)$/i.test(genre.trim()) ? "Animation" : genre);
        const isAnimated = film => filmGenres(film).includes("Animation");
        const allGenres = new Set();
        data.films.forEach((film) => {
          filmGenres(film).forEach((g) => allGenres.add(g));
        });

        const addOption = (select, value, label) => {
          const option = document.createElement("option");
          option.value = value;
          option.textContent = label;
          select.appendChild(option);
        };

        addOption(genreSelect, "", "All");
        [...allGenres].sort().forEach((g) => addOption(genreSelect, g, g));
        addOption(languageSelect, "", "All");
        [...new Set(data.films.map(film => film.original_language).filter(Boolean))].sort().forEach(name => addOption(languageSelect, name, name));
        const today = new Intl.DateTimeFormat("sv-SE", {timeZone: "America/Vancouver"}).format(new Date());
        const showtimePrefixes = ["https://www.cinemaclock.com/vancouver-bc/movie-times/", "https://www.cineplex.com/movie/"];
        const showtimes = film => film.showtimes_until >= today && showtimePrefixes.some(prefix => (film.showtimes_url || "").startsWith(prefix));
        const escapeHtml = value => String(value ?? "").replace(/[&<>"']/g, char => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"})[char]);
        const providerLabel = name => ({apple_itunes: "Apple TV Store", amazon: "Amazon Video", apple_tv_plus: "Apple TV+", disney_plus: "Disney+", prime_video: "Prime Video", mubi: "MUBI", paramount_plus: "Paramount+", youtube: "YouTube"})[name] || name.replaceAll("_", " ").split(" ").map(word => word.charAt(0).toUpperCase() + word.slice(1)).join(" ");
        const availableProviders = (film, method) => {
          if (method === "stream") return film.streaming || [];
          if (method === "rent") return film.rentals || [];
          if (method === "theatre") return [];
          return [...new Set([...(film.streaming || []), ...(film.rentals || [])])];
        };
        const orderedProviders = (names, method = "") => {
          const priorities = data.provider_priority || {};
          const stream = priorities.stream || [], rent = priorities.rent || [];
          const priority = method === "rent" ? [...rent, ...stream] : [...stream, ...rent];
          return [...priority.filter(name => names.includes(name)), ...names.filter(name => !priority.includes(name)).sort((a, b) => a.localeCompare(b))];
        };
        const viewingOption = (film, requestedMethod = "", requestedProvider = "") => {
          const methods = requestedMethod ? [requestedMethod] : ["stream", "rent", "theatre"];
          for (const method of methods) {
            if (method === "theatre") {
              if (!requestedProvider && showtimes(film)) return {method, provider: ""};
              continue;
            }
            const names = availableProviders(film, method);
            const provider = requestedProvider ? names.find(name => name === requestedProvider) : orderedProviders(names, method)[0];
            if (provider) return {method, provider};
          }
          return {method: "", provider: ""};
        };
        const refreshProviders = () => {
          const selected = providerSelect.value;
          const names = orderedProviders([...new Set(data.films.flatMap(film => availableProviders(film, availabilitySelect.value)))], availabilitySelect.value);
          providerSelect.replaceChildren();
          addOption(providerSelect, "", "All");
          names.forEach(name => addOption(providerSelect, name, providerLabel(name)));
          providerSelect.value = names.includes(selected) ? selected : "";
        };
        refreshProviders();

        const formatMovement = (rankChange, previousRank) => {
          if (previousRank === null || previousRank === undefined) {
            return '<span class="movement new">NEW</span>';
          }
          if (!Number.isFinite(Number(rankChange)) || Number(rankChange) === 0) {
            return '<span class="movement flat">-</span>';
          }
          if (Number(rankChange) > 0) {
            return `<span class="movement up">↑${Number(rankChange)}</span>`;
          }
          return `<span class="movement down">↓${Math.abs(Number(rankChange))}</span>`;
        };

        const sortValue = (film, key, fallbackRank) => {
          if (key === "rank") {
            const currentRank = Number(film.current_rank);
            return Number.isFinite(currentRank) ? currentRank : fallbackRank;
          }
          if (key === "movement") {
            if (film.previous_rank === null || film.previous_rank === undefined) {
              return Number.NEGATIVE_INFINITY;
            }
            const rankChange = Number(film.rank_change);
            return Number.isFinite(rankChange) ? rankChange : 0;
          }
          return fallbackRank;
        };

        const updateSortButtons = () => {
          const rankLabel = sortKey === "rank"
            ? `Rank ${sortDirection === "asc" ? "↑" : "↓"}`
            : "Rank";
          const movementLabel = sortKey === "movement"
            ? `Movement ${sortDirection === "asc" ? "↑" : "↓"}`
            : "Movement";
          sortRankButton.textContent = rankLabel;
          sortMovementButton.textContent = movementLabel;
          sortRankButton.classList.toggle("active", sortKey === "rank");
          sortMovementButton.classList.toggle("active", sortKey === "movement");
        };

        const render = () => {
          const provider = providerSelect.value;
          const genre = genreSelect.value;
          const animation = animationSelect.value;
          const minYear = parseInt(minYearInput.value, 10);
          const method = availabilitySelect.value;
          const maxRuntime = parseInt(maxRuntimeInput.value, 10);
          const language = languageSelect.value;

          const filtered = data.films.filter((film) => {
            if (!viewingOption(film, method, provider).method) return false;
            if (genre && !filmGenres(film).includes(genre)) return false;
            if (animation === "only" && !isAnimated(film)) return false;
            if (animation === "exclude" && isAnimated(film)) return false;
            if (!isNaN(minYear) && film.year && film.year < minYear) return false;
            if (Number.isFinite(maxRuntime) && (!film.runtime_minutes || film.runtime_minutes > maxRuntime)) return false;
            if (language && film.original_language !== language) return false;
            return true;
          });

          const sorted = [...filtered].sort((left, right) => {
            const leftIndex = data.films.indexOf(left) + 1;
            const rightIndex = data.films.indexOf(right) + 1;
            const leftValue = sortValue(left, sortKey, leftIndex);
            const rightValue = sortValue(right, sortKey, rightIndex);
            if (leftValue === rightValue) {
              return leftIndex - rightIndex;
            }
            return sortDirection === "asc" ? leftValue - rightValue : rightValue - leftValue;
          });

          rows.innerHTML = "";
          updateSortButtons();

          if (!sorted.length) {
            const empty = document.createElement("div");
            empty.className = "row";
            empty.innerHTML = '<span class="genres">No films match the current filters.</span>';
            rows.appendChild(empty);
            return;
          }

          sorted.forEach((film, idx) => {
            const row = document.createElement("div");
            row.className = "row";
            if (film.weekly_pick) {
              row.title = "Weekly pick. Social score and ratings by genre select the rotating picks.";
            }
            const genres = isAnimated(film) ? "Animation" : filmGenres(film)[0] || "";
            const option = viewingOption(film, method, provider);
            const providerName = option.provider ? escapeHtml(providerLabel(option.provider)) : "";
            const availability = option.method === "theatre"
              ? `<a title="Vancouver showtimes" href="${escapeHtml(film.showtimes_url)}" target="_blank" rel="noopener noreferrer">Theatres</a>`
              : option.method;
            const rawScore = Number.isFinite(Number(film.score_scaled))
              ? Number(film.score_scaled)
              : Number(film.score);
            const displayScore = Number.isFinite(rawScore) ? rawScore : 0;
            const displayRank = Number.isFinite(Number(film.current_rank))
              ? Number(film.current_rank)
              : idx + 1;
            const titleHtml = film.letterboxd_url
              ? `<a class="title title-link" title="${escapeHtml(film.title)}" href="${escapeHtml(film.letterboxd_url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(film.title)}</a>`
              : `<span class="title" title="${escapeHtml(film.title)}">${escapeHtml(film.title)}</span>`;
            row.innerHTML = `
              <span>${displayRank}</span>
              <span>${formatMovement(film.rank_change, film.previous_rank)}</span>
              <span>${displayScore.toFixed(2)}</span>
              ${titleHtml}
              <span>${film.year || "-"}</span>
              <span>${film.runtime_minutes || "—"}</span>
              <span title="${escapeHtml(film.original_language)}">${escapeHtml(film.original_language)}</span>
              <span class="genres">${escapeHtml(genres)}</span>
              <span title="${providerName}">${providerName}</span>
              <span class="availability">${availability}</span>
            `;
            rows.appendChild(row);
          });
        };

        providerSelect.addEventListener("change", render);
        genreSelect.addEventListener("change", render);
        animationSelect.addEventListener("change", render);
        minYearInput.addEventListener("input", render);
        availabilitySelect.addEventListener("change", () => { refreshProviders(); render(); });
        maxRuntimeInput.addEventListener("input", render);
        languageSelect.addEventListener("change", render);
        sortRankButton.addEventListener("click", () => {
          if (sortKey === "rank") {
            sortDirection = sortDirection === "asc" ? "desc" : "asc";
          } else {
            sortKey = "rank";
            sortDirection = "asc";
          }
          render();
        });
        sortMovementButton.addEventListener("click", () => {
          if (sortKey === "movement") {
            sortDirection = sortDirection === "asc" ? "desc" : "asc";
          } else {
            sortKey = "movement";
            sortDirection = "desc";
          }
          render();
        });

        render();
      });
    </script>
  </body>
</html>
"""
