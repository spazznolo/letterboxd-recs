from __future__ import annotations

import re
import json
from dataclasses import dataclass
from datetime import date, timedelta
from typing import NamedTuple
import requests
from bs4 import BeautifulSoup

SOURCE_ALIASES: dict[str, str] = {
    "apple_tv_store": "apple_itunes",
    "amazon_ca": "amazon",
    "amazon_video": "amazon",
    "amazon_prime_video": "prime_video",
    "amazon_prime": "prime_video",
    "amazonprimevideo": "prime_video",
    "amazonprimevideowithads": "prime_video",
    "amazon_prime_video_with_ads": "prime_video",
    "prime_video": "prime_video",
    "disney_plus": "disney_plus",
    "disneyplus": "disney_plus",
    "apple_tv_plus": "apple_tv_plus",
    "appletvplus": "apple_tv_plus",
    "criterion_channel": "criterion_channel",
    "criterionchannel": "criterion_channel",
    "paramount_plus": "paramount_plus",
    "paramountplus": "paramount_plus",
    "google_play": "google_play_movies",
    "cosmogo_ca": "cosmogo",
    "tubi_tv": "tubi",
    "netflixbasicwithads": "netflix",
    "paramountplusbasicwithads": "paramount_plus",
}

STREAM_MARKERS = ("stream", "play", "flatrate", "free", "ads")
RENT_MARKERS = ("rent",)
NEGATIVE_ONLY_MARKERS = ("buy", "disc")
VANCOUVER_SHOWTIMES_URL = "https://www.cinemaclock.com/vancouver-bc/now-playing"
CINEPLEX_API_URL = "https://apis.cineplex.com/prod/cpx/theatrical/api/v1"
CINEPLEX_VANCOUVER_THEATRES = (1145, 1147, 1149, 1422)
CINEPLEX_PUBLIC_WEB_KEY = "dcdac5601d864addbc2675a2e96cb1f8"
SHOWTIME_WINDOW_DAYS = 7


@dataclass(frozen=True)
class AvailabilityOffers:
    flags: dict[str, bool]
    streaming: set[str]
    rentals: set[str]


class ShowtimeKey(NamedTuple):
    title: str
    year: int


@dataclass(frozen=True)
class Showtime:
    url: str
    until: date


STREAMING_PROVIDER_PRIORITY: tuple[str, ...] = (
    "netflix",
    "disney_plus",
    "prime_video",
    "apple_tv_plus",
    "crave",
    "mubi",
    "criterion_channel",
    "max",
    "hulu",
    "paramount_plus",
    "peacock",
    "tubi",
    "youtube",
    "plex",
)

RENTAL_PROVIDER_PRIORITY: tuple[str, ...] = (
    "amazon",
    "apple_itunes",
    "google_play_movies",
    "cineplex",
    "cosmogo",
)

CARED_PROVIDER_COLUMNS = STREAMING_PROVIDER_PRIORITY + RENTAL_PROVIDER_PRIORITY


def provider_columns() -> tuple[str, ...]:
    return CARED_PROVIDER_COLUMNS


def source_to_column(source: str) -> str:
    value = source.strip().lower()
    if value.startswith("source-"):
        value = value[len("source-") :]
    value = value.replace("+", "plus")
    value = re.sub(r"[^a-z0-9]+", "_", value)
    value = value.strip("_")
    if not value:
        return "unknown_source"
    if value[0].isdigit():
        value = f"s_{value}"
    return value


def provider_column_from_arg(value: str) -> str | None:
    if not value or not value.strip():
        return None
    normalized = source_to_column(value)
    normalized = SOURCE_ALIASES.get(normalized, normalized)
    if normalized in CARED_PROVIDER_COLUMNS or normalized == "stream":
        return normalized
    return None


def parse_availability_offers(
    html: str, region: str | None = None
) -> AvailabilityOffers:
    soup = BeautifulSoup(html, "lxml")
    flags: dict[str, bool] = {}
    streaming: set[str] = set()
    rentals: set[str] = set()

    for node in soup.select("p[id^='source-'].service"):
        if region:
            locale = node.select_one(".label .locale")
            if locale is None or locale.get_text(strip=True).upper() != region.upper():
                continue
        source = str(node.get("id", ""))[len("source-") :].strip()
        if not source:
            continue
        column = SOURCE_ALIASES.get(source_to_column(source), source_to_column(source))
        option_nodes = node.select(".options a")
        option_tokens: set[str] = set()
        for option in option_nodes:
            text = option.get_text(" ", strip=True).lower()
            classes = " ".join(option.get("class", [])).lower()
            blob = f"{text} {classes}"
            for marker in STREAM_MARKERS + RENT_MARKERS + NEGATIVE_ONLY_MARKERS:
                if re.search(rf"\b{marker}\b", blob):
                    option_tokens.add(marker)

        source_has_stream = any(marker in option_tokens for marker in STREAM_MARKERS)
        source_has_rent = any(marker in option_tokens for marker in RENT_MARKERS)
        if column in CARED_PROVIDER_COLUMNS:
            flags[column] = (
                flags.get(column, False) or source_has_stream or source_has_rent
            )
            provider = column
        else:
            name = node.select_one(".label .name")
            provider = name.get_text(" ", strip=True) if name else column
        if source_has_stream:
            streaming.add(provider)
        if source_has_rent:
            rentals.add(provider)

    return AvailabilityOffers(flags=flags, streaming=streaming, rentals=rentals)


def parse_availability_sources(html: str) -> tuple[dict[str, bool], bool]:
    offers = parse_availability_offers(html)
    return offers.flags, bool(offers.streaming)


def showtime_key(title: str, year: int | None) -> ShowtimeKey | None:
    if year is None:
        return None
    return ShowtimeKey(re.sub(r"[\W_]+", "", title.casefold()), year)


def parse_vancouver_showtimes(html: str, today: date) -> dict[ShowtimeKey, Showtime]:
    """Match Vancouver screenings by title and release year for seven days."""
    dates = [today + timedelta(days=offset) for offset in range(SHOWTIME_WINDOW_DAYS)]
    dates_by_key = {day.strftime("%m%d"): day for day in dates}
    last_screenings: dict[str, date] = {}
    for match in re.finditer(r'aMd\("t\d+d(\d{4})",\s*(\[[^\]]*\])\)', html):
        day = dates_by_key.get(match[1])
        if day is None:
            continue
        for movie_id in json.loads(match[2]):
            last_screenings[movie_id] = max(day, last_screenings.get(movie_id, day))

    result: dict[ShowtimeKey, Showtime] = {}
    soup = BeautifulSoup(html, "lxml")
    for card in soup.select(".movieblock[id]"):
        until = last_screenings.get(card["id"])
        link = card.select_one("h3.movietitle a[href]")
        if until is None or link is None:
            continue
        slug = re.fullmatch(r"/movies/([a-z0-9-]+)-(\d{4})", link["href"])
        if slug is None:
            continue
        key = showtime_key(link.get_text(" ", strip=True), int(slug[2]))
        url = (
            f"https://www.cinemaclock.com/vancouver-bc/movie-times/{slug[1]}-{slug[2]}"
        )
        if key not in result or result[key].until < until:
            result[key] = Showtime(url=url, until=until)
    return result


def fetch_cineplex_showtimes(today: date, user_agent: str) -> str:
    """Fetch the Cineplex film catalog and Vancouver sessions."""
    theatres = []
    with requests.Session() as session:
        session.headers.update(
            {
                "Ocp-Apim-Subscription-Key": CINEPLEX_PUBLIC_WEB_KEY,
                "User-Agent": user_agent,
                "Accept": "application/json",
            }
        )
        response = session.get(
            f"{CINEPLEX_API_URL}/movies", params={"language": "en-us"}, timeout=10
        )
        response.raise_for_status()
        catalog = response.json()
        if len(catalog["items"]) != catalog["totalCount"]:
            raise ValueError("Incomplete Cineplex film catalog")
        for offset in range(SHOWTIME_WINDOW_DAYS):
            day = today + timedelta(days=offset)
            for theatre_id in CINEPLEX_VANCOUVER_THEATRES:
                response = session.get(
                    f"{CINEPLEX_API_URL}/showtimes",
                    params={
                        "language": "en-us",
                        "locationId": theatre_id,
                        "date": day.isoformat(),
                    },
                    timeout=10,
                )
                response.raise_for_status()
                if not response.content.strip():
                    continue
                try:
                    theatres.extend(response.json() or [])
                except ValueError as exc:
                    raise ValueError(
                        f"Invalid Cineplex sessions for theatre {theatre_id} on {day}"
                    ) from exc
    return json.dumps({"movies": catalog["items"], "theatres": theatres})


def parse_cineplex_showtimes(payload: str, today: date) -> dict[ShowtimeKey, Showtime]:
    """Match Cineplex screenings to the catalog title and release year."""
    data = json.loads(payload)
    catalog = {movie["id"]: movie for movie in data["movies"]}
    end = today + timedelta(days=SHOWTIME_WINDOW_DAYS - 1)
    result: dict[ShowtimeKey, Showtime] = {}
    for theatre in data["theatres"]:
        if theatre["theatreId"] not in CINEPLEX_VANCOUVER_THEATRES:
            continue
        for day in theatre["dates"]:
            for movie in day["movies"]:
                entry = catalog.get(movie["id"])
                if not entry or not entry.get("releaseDate") or not entry.get("name"):
                    continue
                slug = entry.get("filmUrl") or ""
                if not re.fullmatch(r"[a-z0-9-]+", slug):
                    continue
                year = date.fromisoformat(entry["releaseDate"][:10]).year
                key = showtime_key(entry["name"], year)
                for experience in movie["experiences"]:
                    for session in experience["sessions"]:
                        if session.get("isSoldOut") or session.get("isInThePast"):
                            continue
                        screening = date.fromisoformat(session["showStartDateTime"][:10])
                        if not today <= screening <= end:
                            continue
                        if key not in result or screening > result[key].until:
                            result[key] = Showtime(
                                url=f"https://www.cineplex.com/movie/{slug}",
                                until=screening,
                            )
    return result


def extract_availability_csi_url(html: str) -> str | None:
    soup = BeautifulSoup(html, "lxml")
    node = soup.select_one("[data-src*='/csi/film/'][data-src*='/availability/']")
    if not node:
        return None
    data_src = str(node.get("data-src", "")).strip()
    if not data_src:
        return None
    data_src = data_src.replace("&amp;", "&")
    if data_src.startswith("/"):
        return f"https://letterboxd.com{data_src}"
    return data_src


def availability_region(html: str) -> str | None:
    match = re.search(r"geolocation\.country\s*=\s*['\"]([A-Z]{2})['\"]", html)
    return match[1] if match else None


def parse_where_to_watch_flags(html: str) -> set[str]:
    # Backward-compatible wrapper used by older code/tests.
    flags, _ = parse_availability_sources(html)
    return {key for key, val in flags.items() if val}
