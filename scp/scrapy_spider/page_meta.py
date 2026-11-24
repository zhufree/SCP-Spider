# -*- coding: utf-8 -*-
"""Fields the Android list can use without opening the article HTML."""
import re
from datetime import datetime, timezone

# Wikidot list cells look like "21 Jun 2026 15:00". Stored timestamps are UTC.
_MONTHS = {month: index for index, month in enumerate(
    "jan feb mar apr may jun jul aug sep oct nov dec".split(), 1
)}
_ENGLISH_DATE = re.compile(r"(\d{1,2})\s+([a-z]{3})\s+(\d{4}),?\s+(\d{2}:\d{2})", re.I)

# First match wins. Tags on the CN wiki are usually the English class name.
OBJECT_CLASSES = (
    "safe",
    "euclid",
    "keter",
    "thaumiel",
    "apollyon",
    "archon",
    "ticonderoga",
    "neutralized",
    "decommissioned",
    "explained",
    "pending",
)

_RATING_RE = re.compile(
    r'class="page-rate-widget-box".*?class="number[^"]*">\s*([+-]?\d+)',
    re.S,
)
_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")
SNIPPET_LIMIT = 140


def parse_created_at(text):
    text = (text or "").strip()
    if not text:
        return None
    match = _ENGLISH_DATE.fullmatch(text)
    if match:
        day, month, year, clock = match.groups()
        text = f"{year}-{_MONTHS.get(month.lower(), 0):02d}-{day.zfill(2)} {clock}"
    try:
        return int(datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc).timestamp())
    except ValueError:
        return None


def split_tags(tags):
    if not tags:
        return []
    return [part.strip() for part in str(tags).split(",") if part.strip()]


def object_class_from_tags(tags):
    found = {tag.lower() for tag in split_tags(tags)}
    for name in OBJECT_CLASSES:
        if name in found:
            return name
    return None


def parse_rating(html):
    """Net rating from the Wikidot widget. It sits outside ``#page-content``."""
    match = _RATING_RE.search(html or "")
    if not match:
        return None
    return int(match.group(1))


def snippet_from_html(html, limit=SNIPPET_LIMIT):
    text = re.sub(r"<script[\s\S]*?</script>", " ", html or "", flags=re.I)
    text = re.sub(r"<style[\s\S]*?</style>", " ", text, flags=re.I)
    text = _TAG_RE.sub(" ", text)
    text = _SPACE_RE.sub(" ", text).strip()
    return text[:limit]
