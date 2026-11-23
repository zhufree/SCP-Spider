# -*- coding: utf-8 -*-
"""Fields the Android list can use without opening the article HTML."""
import re
from datetime import datetime, timezone

# Wikidot list cells look like "21 Jun 2026 15:00". Stored timestamps are UTC.
_TIME_FORMATS = (
    "%d %b %Y %H:%M",
    "%d %b %Y, %H:%M",
    "%Y-%m-%d %H:%M",
)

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
    for fmt in _TIME_FORMATS:
        try:
            parsed = datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        return int(parsed.timestamp())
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
