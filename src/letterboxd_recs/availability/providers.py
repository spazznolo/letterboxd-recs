from __future__ import annotations

import re
import json
from dataclasses import dataclass
from datetime import date, timedelta
from typing import NamedTuple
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


CARED_PROVIDER_COLUMNS: tuple[str, ...] = (
    # Streaming subscriptions/ad-supported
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
    # Transactional stores
    "amazon",
    "apple_itunes",
    "google_play_movies",
    "cineplex",
    "cosmogo",
)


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
    dates = [today + timedelta(days=offset) for offset in range(7)]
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
