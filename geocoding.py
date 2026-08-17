"""v6's own Persian address-resolution core — no dependency on v5-chatbot.

Vendored from v5-chatbot/backend/maps.py rather than imported: v6 is a
standalone project (its own venv, its own deploy) and must not reach across
into v5's package to run.

Only the "geocoding + labelling" slice of v5's maps.py is kept here — the
parts reachable from `canonical_city`, `search_addresses`, `route_path`,
`local_label`, and `spoken_label`. v5's hierarchy widening
(`search_address_hierarchy`), geometric ambiguity scoring
(`geographic_summary`), reverse-geocode cross-check (`reverse_geocode`), and
TTS pronunciation shaping (`with_pronunciation_hints`) are conversational-
agent-only layers built on top of this core; v6's MCP tools do not use them,
so they were not copied. If v6 ever needs one of those, copy it over from
v5-chatbot/backend/maps.py rather than reintroducing the import — the two
projects deliberately do not share code at runtime.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import time

import httpx

from .models import Coordinates, PlaceCandidate

logger = logging.getLogger("v6.geocoding")

DIGIKALA_GEO_URL = "https://api.digikala.com/v1/map/geo/"
DIGIKALA_HEADERS = {
    "Accept": "application/json",
    "User-Agent": "Mozilla/5.0",
    "Origin": "https://www.digikala.com",
    "Referer": "https://www.digikala.com/",
    "x-web-client": "desktop",
    "x-web-client-id": "web",
    "x-web-optimize-response": "1",
}


def _digikala_request_headers() -> dict[str, str]:
    """Attach a personal Digikala session cookie, if configured, to raise
    the anonymous rate limit on this unofficial endpoint during dev/testing.
    """
    cookie = os.getenv("DIGIKALA_COOKIE", "").strip()
    if not cookie:
        return DIGIKALA_HEADERS
    return {**DIGIKALA_HEADERS, "Cookie": cookie}


NESHAN_ROUTE_URL = "https://api.neshan.org/v4/direction"
NESHAN_SEARCH_URL = "https://api.neshan.org/v1/search"
PARSIMAP_URL = "https://api.parsimap.ir/geocode/forward"

CITY_CENTERS: dict[str, Coordinates] = {
    "تهران": Coordinates(lat=35.6892, lng=51.3890),
    "کرج": Coordinates(lat=35.8400, lng=50.9391),
    "مشهد": Coordinates(lat=36.2605, lng=59.6168),
    "اصفهان": Coordinates(lat=32.6546, lng=51.6680),
    "شیراز": Coordinates(lat=29.5918, lng=52.5837),
    "تبریز": Coordinates(lat=38.0800, lng=46.2919),
    "اهواز": Coordinates(lat=31.3183, lng=48.6706),
    "قم": Coordinates(lat=34.6416, lng=50.8746),
    "رشت": Coordinates(lat=37.2808, lng=49.5832),
}

# Digikala's `state` query param expects the province name, not the city
# name. Passing the city name for both silently breaks every city whose
# province name differs from the city (i.e. everything except تهران/
# اصفهان/قم) — the API doesn't error, it just falls back to an unrelated
# single bogus result instead of the real matches.
CITY_PROVINCES: dict[str, str] = {
    "تهران": "تهران",
    "کرج": "البرز",
    "مشهد": "خراسان رضوی",
    "اصفهان": "اصفهان",
    "شیراز": "فارس",
    "تبریز": "آذربایجان شرقی",
    "اهواز": "خوزستان",
    "قم": "قم",
    "رشت": "گیلان",
}

CITY_SEARCH_RADIUS_KM: dict[str, float] = {
    "تهران": 70.0,
    "کرج": 45.0,
    "مشهد": 45.0,
    "اصفهان": 40.0,
    "شیراز": 40.0,
    "تبریز": 40.0,
    "اهواز": 40.0,
    "قم": 35.0,
    "رشت": 30.0,
}

_SEARCH_CACHE: dict[str, tuple[float, list[PlaceCandidate]]] = {}
_SEARCH_CACHE_HITS = 0
_SEARCH_CACHE_TTL_SECONDS = 300.0
_ROUTE_CACHE: dict[str, tuple[float, list[Coordinates]]] = {}
_ROUTE_CACHE_HITS = 0


def search_cache_hits() -> int:
    return _SEARCH_CACHE_HITS


def route_cache_hits() -> int:
    return _ROUTE_CACHE_HITS


_COLLOQUIAL_STREET_WORDS: dict[str, str] = {
    "میدون": "میدان",
    "خیابون": "خیابان",
}


def normalize(text: str) -> str:
    normalized = (
        text.replace("ي", "ی")
        .replace("ك", "ک")
        .replace("‌", " ")
        .replace("ولی عصر", "ولیعصر")
    )
    normalized = re.sub(
        r"\b(" + "|".join(_COLLOQUIAL_STREET_WORDS) + r")\b",
        lambda match: _COLLOQUIAL_STREET_WORDS[match.group(1)],
        normalized,
    )
    return re.sub(
        r"\s+",
        " ",
        normalized.translate(str.maketrans("", "", "،,؛;:()[]{}")),
    ).strip().lower()


# Speech recognition splits and joins Persian compounds by sound, and a place
# name is exactly where it has least context to get that right. «قصرالدشت» is
# one street but comes back as «قصر و دشت», because the unstressed «ال» is
# indistinguishable from the conjunction «و». «سه‌راه» elides to «سراه». The
# geocoder then searches a phrase that does not exist and finds nothing.
#
# These are ASR artefacts, not things a person would ever type, so they are
# repaired here rather than in `normalize` — which serves typed input too and
# should not silently rewrite what a user deliberately wrote.
#
# Each entry is (pattern, replacement) applied to already-normalized text.
_ASR_REPAIRS: tuple[tuple[re.Pattern[str], str], ...] = (
    # «قصر و دشت» / «قصر دشت» → «قصرالدشت»
    (re.compile(r"(?<![\wآ-ی])قصر\s+(?:و\s+)?دشت(?![\wآ-ی])"), "قصرالدشت"),
    # «سراه» → «سه راه»; the digit form «۳ راه» is spoken the same way. Both
    # digit shapes are matched in place rather than normalizing the whole
    # string, which would rewrite alley numbers the rest of the pipeline and
    # the user-facing labels still expect in Persian form.
    (re.compile(r"(?<![\wآ-ی])سراه(?![\wآ-ی])"), "سه راه"),
    (re.compile(r"(?<![\wآ-ی])[3۳]\s*راه(?![\wآ-ی])"), "سه راه"),
    # «چارراه» / «چهارراه» spoken forms → the indexed «چهار راه».
    (re.compile(r"(?<![\wآ-ی])چار\s*راه(?![\wآ-ی])"), "چهار راه"),
    (re.compile(r"(?<![\wآ-ی])[4۴]\s*راه(?![\wآ-ی])"), "چهار راه"),
    # «شهر آرا» is indexed as one word.
    (re.compile(r"(?<![\wآ-ی])شهر\s+ا?آ?را(?![\wآ-ی])"), "شهرآرا"),
    # «ونک» is often heard as «و نک».
    (re.compile(r"(?<![\wآ-ی])و\s+نک(?![\wآ-ی])"), "ونک"),
    # «تجریش» heard as «تج ریش».
    (re.compile(r"(?<![\wآ-ی])تج\s+ریش(?![\wآ-ی])"), "تجریش"),
    # «سعادت آباد» / «سعادتآباد» → the spaced form the maps index.
    (re.compile(r"(?<![\wآ-ی])سعادت\s*آباد(?![\wآ-ی])"), "سعادت آباد"),
    # «امیر آباد» likewise.
    (re.compile(r"(?<![\wآ-ی])امیر\s*آباد(?![\wآ-ی])"), "امیرآباد"),
    # A trailing «ه» on «سه راه» when the next word starts a name.
    (re.compile(r"(?<![\wآ-ی])سه\s*راهی(?![\wآ-ی])"), "سه راه"),
)


def repair_asr_artifacts(text: str) -> str:
    """Undo the compound splits and elisions speech recognition introduces.

    Applied to place names before they reach a geocoder. Every rule here fixes
    a form that a recogniser produces but the map does not index, so the repair
    can only turn a guaranteed miss into a possible hit.
    """
    value = text
    for pattern, replacement in _ASR_REPAIRS:
        value = pattern.sub(replacement, value)
    return re.sub(r"\s+", " ", value).strip()


def normalize_address_query(text: str) -> str:
    """Normalize colloquial Persian address forms for map search."""
    value = repair_asr_artifacts(normalize(text))
    value = re.sub(
        r"^(?:مقصد(?:م|\s+من)?(?:\s+(?:هست|است))?|"
        r"(?:من\s+)?می\s*(?:خوام|خام|خواهم)\s+(?:برم|بروم))\s+",
        "",
        value,
    )
    # In colloquial destination speech, «کوروش ماله» means Kourosh Mall.
    value = re.sub(r"(?<=\S)\s+ماله$", " مال", value)
    return re.sub(r"\s+", " ", value).strip()


# Persian ordinals <-> digits. Map search engines are inconsistent about which
# form they index ("گلبرگ دوم" vs "گلبرگ ۲"), so every ordinal address is
# searched in both forms.
_ORDINAL_WORDS: dict[str, int] = {
    "اول": 1,
    "یکم": 1,
    "دوم": 2,
    "سوم": 3,
    "چهارم": 4,
    "پنجم": 5,
    "ششم": 6,
    "شیشم": 6,
    "هفتم": 7,
    "هشتم": 8,
    "نهم": 9,
    "دهم": 10,
    "یازدهم": 11,
    "دوازدهم": 12,
    "سیزدهم": 13,
    "چهاردهم": 14,
    "پانزدهم": 15,
    "شانزدهم": 16,
    "هفدهم": 17,
    "هجدهم": 18,
    "نوزدهم": 19,
    "بیستم": 20,
}

# Spoken addresses give floors and units as words as often as digits — «طبقه
# دوم», not «طبقه ۲» — so both forms have to be recognised or the word form
# stays in the query and makes the phrase rarer than any map record.
_UNIT_NUMBER = r"(?:\d+|" + "|".join(_ORDINAL_WORDS) + r")"

_FINE_DETAIL_STRIP_PATTERN = re.compile(
    r"\b(?:پلاک|پ\.?)\s*" + _UNIT_NUMBER + r"[\wآ-ی]*|"
    r"\b(?:طبقه|ط\.?)\s*" + _UNIT_NUMBER + r"|"
    r"\b(?:واحد|واح\.?)\s*" + _UNIT_NUMBER + r"|"
    r"\bورودی(?:\s+اصلی)?\b|"
    r"\bخروجی\b|"
    r"\bدرب\b|"
    r"\bرو(?:برو|به\s*رو)(?:ی)?\b|"
    r"\bسمت\s+(?:راست|چپ)\b"
)


def strip_fine_details(text: str) -> str:
    """Drop unit/entrance-level detail that only confuses map search."""
    stripped = _FINE_DETAIL_STRIP_PATTERN.sub(" ", text)
    return re.sub(r"\s+", " ", stripped).strip(" ،,").strip()


_DIGIT_TO_ORDINAL: dict[int, str] = {
    number: word
    for word, number in reversed(list(_ORDINAL_WORDS.items()))
}
_PERSIAN_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def to_western_digits(text: str) -> str:
    return text.translate(_PERSIAN_DIGITS)


def _ordinal_variants(query: str) -> list[str]:
    """Swap Persian ordinal words with digits and vice versa."""
    variants: list[str] = []
    worded = to_western_digits(query)

    def word_to_digit(match: re.Match[str]) -> str:
        return str(_ORDINAL_WORDS[match.group(0)])

    digit_form = re.sub(
        r"(?<![\wآ-ی])(" + "|".join(_ORDINAL_WORDS) + r")(?![\wآ-ی])",
        word_to_digit,
        worded,
    )
    if digit_form != worded:
        variants.append(digit_form)

    def digit_to_word(match: re.Match[str]) -> str:
        return _DIGIT_TO_ORDINAL.get(int(match.group(0)), match.group(0))

    word_form = re.sub(r"(?<![\wآ-ی])(\d{1,2})(?![\wآ-ی])", digit_to_word, worded)
    if word_form != worded:
        variants.append(word_form)
    return variants


# Digikala stores addresses parent-first («شیراز،عفیف آباد،ک. 12»), and its
# matching follows that order: «عفیف آباد کوچه ۱۲» returns the exact alley,
# while «کوچه ۱۲ عفیف آباد» degrades to unrelated alleys off the same street.
# Measured on عفیف‌آباد/شیراز, فرهنگ‌شهر/شیراز, and قصرالدشت/تهران.
_CHILD_LEAD_PATTERN = re.compile(
    r"^\s*(?P<child>(?:کوچه|ک\.?|بن\s*بست|بن\.?|پلاک|پ\.?)\s+\S+)\s+(?P<parent>.+)$"
)


def parent_first_variant(query: str) -> str | None:
    """Reorder a child-leading address to the parent-first form Digikala wants.

    «کوچه ۱۲ عفیف آباد» → «عفیف آباد کوچه ۱۲». Returns None when the query does
    not lead with a child segment, so callers can skip a duplicate search.
    """
    match = _CHILD_LEAD_PATTERN.match(normalize(query))
    if not match:
        return None
    parent = match.group("parent").strip()
    child = match.group("child").strip()
    if not parent or not child:
        return None
    return f"{parent} {child}"


def rewrite_address_queries(
    address: str,
    limit: int = 6,
    extra_spellings: list[str] | None = None,
) -> list[str]:
    """Expand one spoken address into the spellings a map API may index.

    Only two mechanical transforms are applied here, because both are true of
    the *data format* rather than of Persian: digits ↔ ordinals («گلبرگ ۲» vs
    «گلبرگ دوم»), and parent-first word order. Judging which words form a
    compound («گل برگ») and which are merely adjacent («شهر کوچه») is a
    language question, so alternate spellings come from the model via
    `extra_spellings` instead of a hardcoded morpheme list.
    """
    base = normalize_address_query(address)
    if not base:
        return []
    # Lead with the parent-first ordering when the phrase starts with a child
    # segment — it is the form the provider actually indexes, so it becomes the
    # primary query and the spoken order is kept only as a fallback.
    reordered = parent_first_variant(base)
    queries = [reordered, base] if reordered else [base]
    for spelling in extra_spellings or []:
        candidate = normalize_address_query(spelling)
        if candidate and candidate not in queries:
            queries.append(candidate)
    for variant in list(queries):
        for combined in _ordinal_variants(variant):
            if combined not in queries:
                queries.append(combined)
    return queries[:limit]


def canonical_city(text: str) -> str | None:
    value = normalize(text)
    return next(
        (city for city in CITY_CENTERS if normalize(city) in value),
        None,
    )


_ADDRESS_ABBREVIATIONS: dict[str, str] = {
    "خ": "خیابان",
    "خ.": "خیابان",
    "م": "میدان",
    "م.": "میدان",
    "ب": "بلوار",
    "ب.": "بلوار",
    "بل": "بلوار",
    "ک": "کوچه",
    "ک.": "کوچه",
    "کوی": "کوچه",
    "پ": "پلاک",
    "پ.": "پلاک",
    "ط": "طبقه",
    "ط.": "طبقه",
    "واح": "واحد",
    # Map labels abbreviate these too, and read aloud they are unintelligible:
    # «بن.» is a dead-end and «فلک.» a truncated «فلکه». Only the dotted forms
    # are listed — bare «بن» and «فلک» appear inside real names («بن بست»,
    # «فلک الافلاک»), so expanding those would corrupt a correct label.
    "بن.": "بن بست",
    "فلک.": "فلکه",
    "تقا.": "تقاطع",
    "بزرگ.": "بزرگراه",
}


def _expand_address_abbreviations(text: str) -> str:
    def expand_token(match: re.Match[str]) -> str:
        return _ADDRESS_ABBREVIATIONS[match.group(0)]

    pattern = r"(?<![\wآ-ی])(" + "|".join(
        re.escape(key) for key in sorted(_ADDRESS_ABBREVIATIONS, key=len, reverse=True)
    ) + r")(?![\wآ-ی])"
    return re.sub(pattern, expand_token, text)


# Searches to spend on the primary geocoder before consulting the others even
# though it is answering. Set so an ordinary address (found first or second
# try) never pays for extra providers, while a circling conversation does.
FALLBACK_AFTER_ATTEMPTS = 3


def _covers_query(candidate: PlaceCandidate, query: str) -> bool:
    """True when the candidate's text contains every word the user asked for.

    A result that is missing one of the asked-for words is a weaker match, not
    a rival reading of the same name — «خ. فرهنگ» does not answer a request for
    «فرهنگ شهر». Comparing token coverage keeps that distinction language-
    agnostic: no vocabulary list, just which of the user's own words appear.
    """
    # Map labels abbreviate the road word («ک.» for «کوچه»), so both sides are
    # expanded before comparison or the user's own word looks missing.
    haystack = normalize(
        to_western_digits(
            _expand_address_abbreviations(f"{candidate.title} {candidate.address}")
        )
    )
    # Numbers (alley/plaque numbers) are frequently absent from a map's own
    # label even when the record is the right street, so coverage is measured
    # over the name words only.
    wanted = [
        word
        for word in normalize(to_western_digits(query)).split()
        if len(word) > 1 and not word.isdigit()
    ]
    return bool(wanted) and all(word in haystack for word in wanted)


def query_numbers_present(candidates: list[PlaceCandidate], query: str) -> bool:
    """True when a number the user gave appears in at least one result.

    An alley number the provider never returns is simply not in its index, so
    no further question can surface it — «کوچه ۳۳ فرهنگ شهر» comes back as the
    parent street no matter how the user rephrases. Detecting that lets the
    agent settle on the parent instead of interrogating for detail the map
    cannot hold.
    """
    wanted = re.findall(r"\d+", to_western_digits(query))
    if not wanted:
        return True
    haystack = " ".join(
        to_western_digits(f"{item.title} {item.address}") for item in candidates
    )
    found = set(re.findall(r"\d+", haystack))
    return any(number in found for number in wanted)


# Truncated road-type words as they appear in map labels, when followed by the
# name they qualify. «فلک دوم» is «فلکه دوم»; «فلک» alone could be part of a
# real name, so the following word is required.
_SPOKEN_WORD_FIXES: tuple[tuple[re.Pattern[str], str], ...] = (
    # «فلک دوم» → «فلکه دوم». Excludes «فلک الافلاک», a real place whose first
    # word genuinely is «فلک»; expanding that would invent a different name.
    (re.compile(r"(?<![\wآ-ی])فلک(?=\s+(?!الافلاک)[^\s])"), "فلکه"),
    (re.compile(r"(?<![\wآ-ی])میدون(?![\wآ-ی])"), "میدان"),
    (re.compile(r"(?<![\wآ-ی])خیابون(?![\wآ-ی])"), "خیابان"),
    (re.compile(r"(?<![\wآ-ی])تقاط(?=\s+[^\s])"), "تقاطع"),
    (re.compile(r"(?<![\wآ-ی])بزرگرا(?=\s+[^\s])"), "بزرگراه"),
    (re.compile(r"(?<![\wآ-ی])سراه(?![\wآ-ی])"), "سه راه"),
    (re.compile(r"(?<![\wآ-ی])چارراه(?![\wآ-ی])"), "چهار راه"),
)


def speakable(text: str) -> str:
    """Rewrite one map-record fragment so it can be read aloud.

    Map records are written for a screen, not a voice: they abbreviate road
    types («بن.», «ک.»), truncate words («فلک» for «فلکه»), and carry dots that
    a synthesiser reads as full stops. Spoken verbatim, the caller hears «بن.
    فلک دوم» — fragments that are not Persian words — and cannot tell whether
    the agent understood them.
    """
    value = _expand_address_abbreviations(text.strip())
    for pattern, replacement in _SPOKEN_WORD_FIXES:
        value = pattern.sub(replacement, value)
    # A dot inside a label is an abbreviation mark, never a sentence end; read
    # aloud it becomes a pause in the middle of a place name.
    value = re.sub(r"(?<=[آ-ی])\.(?=\s|$)", "", value)
    return re.sub(r"\s+", " ", value).strip(" ،,")


def spoken_label(candidate: PlaceCandidate, city: str) -> str:
    """A full map label rewritten so it can be read aloud to a passenger."""
    return speakable(local_label(candidate, city))


def local_label(candidate: PlaceCandidate, city: str) -> str:
    city_key = normalize(city)
    seen: set[str] = set()
    parts: list[str] = []
    for part in re.split(r"[،,]", f"{candidate.title}، {candidate.address}"):
        clean = part.strip()
        key = normalize(clean)
        if not key or key == city_key or key.startswith("استان ") or key in seen:
            continue
        seen.add(key)
        parts.append(_expand_address_abbreviations(clean))
    return "، ".join(parts)


def _candidate_id(title: str, lat: float, lng: float) -> str:
    return f"{title}:{lat:.5f}:{lng:.5f}"


class ProviderUnavailable(RuntimeError):
    """A map provider refused the request (throttling, outage).

    Distinct from "no results": the address may well exist, so the agent must
    not tell the passenger it does not.
    """


def _cache_get(key: str) -> list[PlaceCandidate] | None:
    global _SEARCH_CACHE_HITS
    cached = _SEARCH_CACHE.get(key)
    if cached and time.monotonic() - cached[0] <= _SEARCH_CACHE_TTL_SECONDS:
        _SEARCH_CACHE_HITS += 1
        return [candidate.model_copy(deep=True) for candidate in cached[1]]
    return None


def _cache_put(key: str, candidates: list[PlaceCandidate]) -> None:
    _SEARCH_CACHE[key] = (
        time.monotonic(),
        [candidate.model_copy(deep=True) for candidate in candidates],
    )
    if len(_SEARCH_CACHE) > 512:
        oldest = min(_SEARCH_CACHE, key=lambda key: _SEARCH_CACHE[key][0])
        _SEARCH_CACHE.pop(oldest, None)


def _within_city(coordinates: Coordinates, city: str) -> bool:
    """Reject results that belong to a different city.

    Providers bias toward the requested city but don't hard-filter it: with no
    good local match they fall back to same-named places elsewhere. A plain
    radius check is not enough, because Tehran's radius reaches Karaj — so a
    point that sits closer to another supported city is rejected as well.
    """
    city_center = CITY_CENTERS.get(city)
    if not city_center:
        return True
    distance_km = haversine_km(city_center, coordinates)
    if distance_km > CITY_SEARCH_RADIUS_KM.get(city, 45.0):
        return False
    return not any(
        other != city and haversine_km(center, coordinates) < distance_km
        for other, center in CITY_CENTERS.items()
    )


async def _search_digikala_once(
    client: httpx.AsyncClient,
    query: str,
    city: str,
) -> list[PlaceCandidate]:
    """Geocode one already-rewritten query via the Digikala map API."""
    if not query:
        return []
    cache_key = f"digikala:{normalize(city)}:{normalize(query)}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    try:
        response = await client.get(
            DIGIKALA_GEO_URL,
            params={
                "address": query,
                "city": city,
                "state": CITY_PROVINCES.get(city, city),
            },
            headers=_digikala_request_headers(),
        )
        # This unofficial endpoint answers a throttled caller with HTTP 400
        # «بیش از حد مجاز تلاش کرده‌اید». That is the provider refusing us,
        # not the address failing to exist, so it must not be cached or
        # reported as "no such place".
        if response.status_code == 400:
            raise ProviderUnavailable("digikala rate limit")
        response.raise_for_status()
        payload = response.json() or {}
    except ProviderUnavailable:
        raise
    except (httpx.HTTPError, ValueError):
        return []
    candidates: list[PlaceCandidate] = []
    for rank, item in enumerate((payload.get("data") or {}).get("addresses") or []):
        lat, lng = item.get("latitude"), item.get("longitude")
        if lat is None or lng is None:
            continue
        coordinates = Coordinates(lat=float(lat), lng=float(lng))
        if not _within_city(coordinates, city):
            continue
        title = str(item.get("title") or "").strip()
        distance_m = item.get("distance_m")
        candidates.append(
            PlaceCandidate(
                id=_candidate_id(title, coordinates.lat, coordinates.lng),
                title=title,
                address=str(item.get("address") or "").strip(),
                coordinates=coordinates,
                source="digikala",
                score=round(1.0 - rank * 0.08, 3),
                distanceM=float(distance_m) if distance_m is not None else None,
            )
        )
    _cache_put(cache_key, candidates)
    return candidates


async def _search_neshan_once(
    client: httpx.AsyncClient,
    query: str,
    city: str,
) -> list[PlaceCandidate]:
    """Search well-known POIs (سینما آزادی, malls, stations) via Neshan.

    Digikala's geocoder is address-oriented and often misses named venues,
    so Neshan backfills the POI half of the problem.
    """
    key = os.getenv("NESHAN_API_KEY", "")
    anchor = CITY_CENTERS.get(city)
    if not key or not query or not anchor:
        return []
    cache_key = f"neshan:{normalize(city)}:{normalize(query)}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    try:
        response = await client.get(
            NESHAN_SEARCH_URL,
            params={"term": query, "lat": anchor.lat, "lng": anchor.lng},
            headers={"Api-Key": key},
        )
        # 481 is Neshan's "API Key limit exceeded"; 485 is "Api Key services
        # not match", i.e. this key is not licensed for the Search API at all.
        # Both mean we were not allowed to look, so the place may well exist —
        # and 485 in particular is a permanent misconfiguration that would
        # otherwise look exactly like "no such place" forever, while still
        # costing a full round trip on every single search.
        if response.status_code in {481, 485}:
            logger.warning(
                "neshan search unavailable (HTTP %s): %s",
                response.status_code,
                "key not licensed for Search"
                if response.status_code == 485
                else "quota exhausted",
            )
            raise ProviderUnavailable(f"neshan http {response.status_code}")
        response.raise_for_status()
        payload = response.json() or {}
    except ProviderUnavailable:
        raise
    except (httpx.HTTPError, ValueError):
        return []
    # Neshan reports quota exhaustion as HTTP 481 and, on some paths, as a
    # 200 carrying {"status": "ERROR"}. Either way `items` is absent, which is
    # indistinguishable from "no such place" unless it is checked explicitly —
    # so the POI provider would silently contribute nothing for days.
    if str(payload.get("status", "")).upper() == "ERROR":
        logger.warning(
            "neshan search unavailable: %s", payload.get("message") or "unknown"
        )
        raise ProviderUnavailable(f"neshan: {payload.get('message') or 'error'}")
    candidates: list[PlaceCandidate] = []
    for rank, item in enumerate(payload.get("items") or []):
        location = item.get("location") or {}
        if location.get("x") is None or location.get("y") is None:
            continue
        coordinates = Coordinates(
            lat=float(location["y"]),
            lng=float(location["x"]),
        )
        if not _within_city(coordinates, city):
            continue
        title = str(item.get("title") or "").strip()
        candidates.append(
            PlaceCandidate(
                id=_candidate_id(title, coordinates.lat, coordinates.lng),
                title=title,
                address=str(item.get("address") or "").strip(),
                coordinates=coordinates,
                source="neshan",
                kind=str(item.get("type") or ""),
                score=round(1.0 - rank * 0.08, 3),
            )
        )
    _cache_put(cache_key, candidates)
    return candidates


async def _search_parsimap_once(
    client: httpx.AsyncClient,
    query: str,
    city: str,
) -> list[PlaceCandidate]:
    """Third opinion on an address, used only after the first two miss.

    Parsimap indexes alley-level records the other providers sometimes lack
    («شیراز،عفیف آباد،ک. 12»), so it is worth one call before declaring a
    numbered address unfindable. The city name is appended because this
    endpoint takes a single free-text field with no city parameter.
    """
    key = os.getenv("PARSIMAP_API_KEY", "")
    if not key or not query:
        return []
    search_text = f"{query} {city}".strip()
    cache_key = f"parsimap:{normalize(city)}:{normalize(query)}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    try:
        response = await client.get(
            PARSIMAP_URL,
            params={
                "key": key,
                "search_text": search_text,
                "subdivision": "false",
                "plate": "false",
                "search_precision": "simple",
            },
        )
        response.raise_for_status()
        payload = response.json() or {}
    except (httpx.HTTPError, ValueError):
        return []
    if payload.get("status") != "OK":
        return []
    candidates: list[PlaceCandidate] = []
    for rank, item in enumerate(payload.get("results") or []):
        geo = item.get("geo_location") or {}
        center = geo.get("center") or {}
        if center.get("lat") is None or center.get("lng") is None:
            continue
        coordinates = Coordinates(lat=float(center["lat"]), lng=float(center["lng"]))
        if not _within_city(coordinates, city):
            continue
        title = str(geo.get("title") or "").strip()
        candidates.append(
            PlaceCandidate(
                id=_candidate_id(title, coordinates.lat, coordinates.lng),
                title=title,
                address=str(item.get("description") or "").strip(),
                coordinates=coordinates,
                source="parsimap",
                kind=str(geo.get("type") or ""),
                score=round(1.0 - rank * 0.08, 3),
            )
        )
    _cache_put(cache_key, candidates)
    return candidates


def _merge_candidates(batches: list[list[PlaceCandidate]]) -> list[PlaceCandidate]:
    """Deduplicate by rounded coordinate, keeping the best-scoring variant.

    Results for «گلبرگ دوم» and «گلبرگ ۲» are the same physical place; the
    query that ranked it highest wins.
    """
    merged: dict[str, PlaceCandidate] = {}
    for batch in batches:
        for candidate in batch:
            key = (
                f"{candidate.coordinates.lat:.4f}:"
                f"{candidate.coordinates.lng:.4f}"
            )
            existing = merged.get(key)
            if existing is None or candidate.score > existing.score:
                merged[key] = candidate
    return sorted(merged.values(), key=lambda item: item.score, reverse=True)


_PROVIDER_SEARCHES = {
    "neshan": _search_neshan_once,
    "parsimap": _search_parsimap_once,
    "digikala": _search_digikala_once,
}

# Consulted in order. Whichever provider PRIMARY_GEOCODER names is lifted to
# the front and the rest keep their relative order, so every provider is still
# asked exactly once no matter which one leads.
_PROVIDER_ORDER = ("neshan", "parsimap", "digikala")


def _provider_chain() -> tuple[str, str, str]:
    """Provider names in the order this deployment consults them.

    Parsimap leads by default. Neshan is the better-known service, but its
    Search API needs a separately licensed key: an ordinary key answers
    HTTP 485 «Api Key services not match» for every query. Set
    PRIMARY_GEOCODER=neshan once a Search-licensed key is configured.
    """
    preferred = os.getenv("PRIMARY_GEOCODER", "parsimap").strip().lower()
    if preferred not in _PROVIDER_SEARCHES:
        preferred = _PROVIDER_ORDER[0]
    rest = [name for name in _PROVIDER_ORDER if name != preferred]
    return (preferred, *rest)  # type: ignore[return-value]


async def _search_primary(
    client: httpx.AsyncClient, query: str, city: str
) -> list[PlaceCandidate]:
    """The geocoder consulted first for every address."""
    return await _PROVIDER_SEARCHES[_provider_chain()[0]](client, query, city)


async def _search_secondary(
    client: httpx.AsyncClient, query: str, city: str
) -> list[PlaceCandidate]:
    """The second opinion, merged with the primary's candidates."""
    return await _PROVIDER_SEARCHES[_provider_chain()[1]](client, query, city)


async def _search_tertiary(
    client: httpx.AsyncClient, query: str, city: str
) -> list[PlaceCandidate]:
    """The last provider asked, once the first two have not answered."""
    return await _PROVIDER_SEARCHES[_provider_chain()[2]](client, query, city)


async def search_addresses(
    address: str,
    city: str,
    spellings: list[str] | None = None,
    attempt: int = 0,
) -> list[PlaceCandidate]:
    """Resolve a spoken Persian address to ranked map candidates.

    `attempt` is how many searches this address slot has already cost. Once it
    reaches FALLBACK_AFTER_ATTEMPTS the other providers are consulted even if
    the primary returned results, because several unproductive rounds mean its
    confident answers are wrong rather than merely incomplete.

    Every spelling variant of the address is searched on Digikala first.
    Neshan is queried when Digikala comes back empty or thin — and also when
    Digikala answered but never returned the number the user asked for, since
    a second provider often indexes alley numbers the first one lacks. Only
    after both have missed is the address treated as unfindable.
    """
    queries = rewrite_address_queries(
        strip_fine_details(address), extra_spellings=spellings
    )
    if not queries:
        return []
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
        # Try the address as spoken first, then spend the spelling variants
        # only if it comes back thin.
        primary_down = False
        try:
            candidates = await _search_primary(client, queries[0], city)
        except ProviderUnavailable:
            primary_down = True
            candidates = []
        if not primary_down and len(candidates) < 2 and len(queries) > 1:
            variants = await asyncio.gather(
                *[_search_primary(client, query, city) for query in queries[1:]],
                return_exceptions=True,
            )
            primary_down = any(
                isinstance(batch, ProviderUnavailable) for batch in variants
            )
            candidates = _merge_candidates(
                [
                    candidates,
                    *[batch for batch in variants if isinstance(batch, list)],
                ]
            )
        # A plausible-looking result set that is missing the requested number
        # is still a miss for this address: the provider returned the parent
        # street instead of the alley. Fall through rather than settling.
        number_found = query_numbers_present(candidates, address)
        # After several unproductive rounds on the same address the primary
        # provider has demonstrably not understood the request, and its
        # confident-looking results are what keep the conversation circling.
        # Consult the other providers even though it answered — a named venue
        # carries no digits, so the number check alone never triggers here.
        exhausted = attempt >= FALLBACK_AFTER_ATTEMPTS
        if len(candidates) >= 2 and number_found and not exhausted:
            return candidates
        # The second provider in the chain, never the primary again: asking the
        # same geocoder twice spends quota and latency on an answer we already
        # have.
        secondary = await asyncio.gather(
            *[_search_secondary(client, query, city) for query in queries],
            return_exceptions=True,
        )
        merged = _merge_candidates(
            [
                candidates,
                *[batch for batch in secondary if isinstance(batch, list)],
            ]
        )
        # Third opinion, for the records the first two lack — asked while the
        # requested number is still missing, or once the primary has spent its
        # attempts without satisfying the passenger.
        #
        # `query_numbers_present` answers "are the digits the caller asked for
        # here?", and for a landmark carrying no digits («ونک») an empty result
        # set satisfies it vacuously. Nothing found is always a reason to ask
        # the next provider, whether or not the address had a number in it.
        if exhausted or not merged or not query_numbers_present(merged, address):
            try:
                tertiary = await _search_tertiary(client, queries[0], city)
            except ProviderUnavailable:
                # A throttled last-resort provider is not fatal — whatever the
                # first two found still stands.
                tertiary = []
            if tertiary:
                merged = _merge_candidates([merged, tertiary])
        if (not number_found or exhausted) and merged:
            # A fallback record that actually covers what was asked for — the
            # requested alley number, or every word of a named venue — answers
            # the question, and must outrank the primary provider's
            # confident-but-wrong results whatever their raw score.
            wanted = set(re.findall(r"\d+", to_western_digits(address)))
            merged.sort(
                key=lambda item: (
                    _covers_query(item, address),
                    bool(
                        wanted
                        & set(
                            re.findall(
                                r"\d+",
                                to_western_digits(f"{item.title} {item.address}"),
                            )
                        )
                    ),
                ),
                reverse=True,
            )
        if not merged and primary_down:
            # Nothing came back and the primary provider never actually
            # answered; say so rather than claim the place does not exist.
            raise ProviderUnavailable("primary geocoder unavailable, no fallback results")
        return merged


def haversine_km(a: Coordinates, b: Coordinates) -> float:
    radius_km = 6371.0
    lat1, lat2 = math.radians(a.lat), math.radians(b.lat)
    dlat = math.radians(b.lat - a.lat)
    dlng = math.radians(b.lng - a.lng)
    sin_lat = math.sin(dlat / 2) ** 2
    sin_lng = math.sin(dlng / 2) ** 2
    value = sin_lat + math.cos(lat1) * math.cos(lat2) * sin_lng
    return 2 * radius_km * math.asin(min(1.0, value**0.5))


def _decode_polyline(encoded: str) -> list[Coordinates]:
    points: list[Coordinates] = []
    index = lat = lng = 0
    length = len(encoded)
    while index < length:
        for is_lat in (True, False):
            shift = result = 0
            while True:
                byte = ord(encoded[index]) - 63
                index += 1
                result |= (byte & 0x1F) << shift
                shift += 5
                if byte < 0x20:
                    break
            delta = ~(result >> 1) if result & 1 else (result >> 1)
            if is_lat:
                lat += delta
            else:
                lng += delta
        points.append(Coordinates(lat=lat / 1e5, lng=lng / 1e5))
    return points


async def route_path(
    pickup: PlaceCandidate,
    dropoff: PlaceCandidate,
) -> list[Coordinates]:
    """Fetch the road polyline between two points, falling back to a straight line."""
    global _ROUTE_CACHE_HITS
    route_key = (
        f"{pickup.coordinates.lat:.5f},{pickup.coordinates.lng:.5f}:"
        f"{dropoff.coordinates.lat:.5f},{dropoff.coordinates.lng:.5f}"
    )
    cached = _ROUTE_CACHE.get(route_key)
    ttl = float(os.getenv("ROUTE_CACHE_TTL_SECONDS", "600"))
    if cached and time.monotonic() - cached[0] <= ttl:
        _ROUTE_CACHE_HITS += 1
        return [point.model_copy(deep=True) for point in cached[1]]
    key = os.getenv("NESHAN_API_KEY", "")
    if key:
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                response = await client.get(
                    NESHAN_ROUTE_URL,
                    params={
                        "origin": (
                            f"{pickup.coordinates.lat},{pickup.coordinates.lng}"
                        ),
                        "destination": (
                            f"{dropoff.coordinates.lat},{dropoff.coordinates.lng}"
                        ),
                        "type": "car",
                    },
                    headers={"Api-Key": key},
                )
                response.raise_for_status()
                selected = ((response.json() or {}).get("routes") or [])[0]
                encoded = (selected.get("overview_polyline") or {}).get("points")
                if encoded:
                    route = _decode_polyline(encoded)
                    _ROUTE_CACHE[route_key] = (
                        time.monotonic(),
                        [point.model_copy(deep=True) for point in route],
                    )
                    return route
        except (httpx.HTTPError, ValueError, TypeError, IndexError, KeyError):
            pass
    route = [pickup.coordinates, dropoff.coordinates]
    _ROUTE_CACHE[route_key] = (
        time.monotonic(),
        [point.model_copy(deep=True) for point in route],
    )
    return route
