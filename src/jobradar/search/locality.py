"""Compare explicitly identified cities without inferring geographic hierarchy."""

import re
import unicodedata


_CITY_PREFIX = re.compile(r"^(?:г\.\s*|город\s*:\s*|город\s+)", re.IGNORECASE)
_CITY_NAME = re.compile(r"[^\W\d_]+(?:[ -][^\W\d_]+)*")
_ALTERNATIVE = re.compile(r"\s+(?:и|или|либо|and|or)\s+")
_WORK_CITY = re.compile(r"^[ \t]*место работы[ \t]*:[ \t]*(г\.[^\n]+)$", re.I | re.M)
REMOTE = {"удаленно", "удаленка", "удаленная работа", "remote"}


def city_label(value):
    """Return the city name only when the field explicitly identifies a city."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    prefix = _CITY_PREFIX.match(value)
    if prefix:
        name = clean_place(value[prefix.end():])
        normalized = normalize_place(name)
        if _CITY_NAME.fullmatch(normalized) and not _ALTERNATIVE.search(normalized):
            return name
    return None


def clean_place(value):
    text = unicodedata.normalize("NFC", value)
    text = re.sub(r"\s*[-‐‑–—]\s*", "-", text)
    return " ".join(text.split())


def normalize_place(value):
    return clean_place(value).casefold().replace("ё", "е")


def city_match(criteria, card=None, raw=None):
    """Return match/conflict/unknown, or None when city comparison is inapplicable."""
    places = [value for value in (criteria.get("locations") or [])
              if isinstance(value, str) and normalize_place(value) not in REMOTE]
    requested = [city_label(value) for value in places]
    if not any(requested):
        return None
    formats = criteria.get("work_formats") or []
    remote_allowed = "remote" in formats or any(
        isinstance(value, str) and normalize_place(value) in REMOTE
        for value in (criteria.get("locations") or [])
    )
    card = card or {}
    work_format = card.get("work_format")
    requested_keys = {normalize_place(value) for value in requested if value}
    raw = raw or {}
    source_cities = raw.get("source_work_cities")
    if source_cities is not None:
        # Typed locations from the job page outrank inferred LLM card data.
        observed = {normalize_place(value) for value in source_cities}
    else:
        area = card.get("area")
        candidate = city_label(area)
        explicit = _WORK_CITY.findall(raw.get("description") or "")
        locations = [city_label(value) for value in explicit]
        if explicit and not all(locations):
            return "unknown"
        observed = {normalize_place(value) for value in locations}
        if candidate:
            observed.add(normalize_place(candidate))
        if len(observed) > 1:
            return "unknown"
        if not observed and isinstance(area, str) and normalize_place(area) in requested_keys:
            return "match"
    if observed & requested_keys:
        return "match"
    # A remote role may have its own geographic limits. An office address
    # outside the city does not prove a remote role can or cannot be done there.
    if not observed or not all(requested) or (remote_allowed and work_format in (None, "unknown", "remote")):
        return "unknown"
    return "conflict"
