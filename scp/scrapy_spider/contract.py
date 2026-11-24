import re
from collections import defaultdict
from heapq import heapify, heappop, heappush
from string import ascii_uppercase

from .links import LOST_SERIES_LINK, series_index


LETTER_LIST = (*ascii_uppercase, "0-9")
REPORT_SUBTYPES = ("lab_record", "discovery_report", "event_report", "interview", "addon")
# Keep the old Android label and its country prefix consistent with other branches.
# Android's international catalog DAO matches the prefix with LIKE.
INTERNATIONAL_BRANCH_LABELS = {"德语分部": "德国分部"}

SOURCE_BY_TYPE = {
    1: "/scp-series", 2: "/scp-series-cn", 3: "/joke-scps", 4: "/joke-scps-cn",
    5: "/scp-ex", 6: "/scp-ex-cn", 7: "/tales-by-page-name", 8: "/tales-cn-by-page-name",
    9: "/canon-hub", 10: "/canon-hub-cn", 11: "/series-archive", 12: "/series-archive-cn",
    13: "/incident-reports-eye-witness-interviews-and-personal-logs",
    14: "/log-of-anomalous-items-cn", 15: "/short-stories", 17: "/goi-formats",
    18: "/scp-artwork-hub", 19: "/contest-archive", 20: "/contest-archive-cn",
    21: "/wanderers:the-index", 22: "/wanderers:the-index-cn", 23: "/scp-international",
    100: "child",
}


def source_for(link, scp_type):
    if scp_type == 1 and re.fullmatch(r"/scp-l\d+", link):
        return "/lost-scp-series"
    return SOURCE_BY_TYPE.get(scp_type, re.sub(r"/p/\d+$", "", link))


def letter_group(text):
    first = (text or "").strip()[:1].upper()
    return first if first in LETTER_LIST else "0-9"


def valid_subtype(scp_type, subtype):
    if scp_type in (7, 8, 21, 22):
        return subtype in LETTER_LIST
    if scp_type == 13:
        return subtype in REPORT_SUBTYPES
    if scp_type == 23:
        return bool(re.fullmatch(r"\S(?:.*\S)?-(series|joke|arc|tale|other)", subtype))
    return scp_type in (*range(1, 25), 100) and subtype == ""


PARTS_VERSION = 1

# The order within each type is also the cold-start crawl order.
_LETTER_PARTS = (
    ("a-f", tuple("ABCDEF")),
    ("g-l", tuple("GHIJKL")),
    ("m-r", tuple("MNOPQR")),
    ("s-z", (*"STUVWXYZ", "0-9")),
)
_TYPE_PARTS = (
    ("scp-extra", "Joke and explained SCPs", (3, 4, 5, 6)),
    ("canon-series", "Canons and series", (9, 10, 11, 12)),
    ("library", "Library and site pages", (*range(13, 21), 24)),
    ("wanderers", "Wanderers’ Library", (21, 22)),
    ("international", "International SCPs", (23,)),
)


def part_spec(part_id):
    """Return the stable boundaries, label and crawl order for a part ID."""
    numbered = re.fullmatch(r"scp-(en|cn)-([1-9][0-9]*)", part_id)
    if numbered:
        language, segment = numbered.groups()
        scp_type, label = (1, "SCP-EN") if language == "en" else (2, "SCP-CN")
        segment = int(segment)
        first = (segment - 1) * 2000
        last = first + 1999
        return (scp_type, segment), {
            "label": f"{label} {first}–{last}", "scp_types": [scp_type],
            "range": {"first": first, "last": last},
        }
    if part_id == "scp-en-lost":
        return (1, float("inf")), {
            "label": "Lost SCP series", "scp_types": [1], "range": {"series": "lost"},
        }
    for scp_type, language in ((7, "en"), (8, "cn")):
        for index, (suffix, letters) in enumerate(_LETTER_PARTS):
            if part_id == f"tales-{language}-{suffix}":
                return (scp_type, index), {
                    "label": f"Tales {language.upper()} {suffix.upper()}"
                             + (" / 0–9" if suffix == "s-z" else ""),
                    "scp_types": [scp_type], "range": {"sub_scp_types": list(letters)},
                }
    for name, label, types in _TYPE_PARTS:
        if part_id == name:
            return (types[0], 0), {"label": label, "scp_types": list(types), "range": {}}
    if part_id == "misc":
        return (101, 0), {"label": "Miscellaneous", "scp_types": [], "range": {}}
    raise ValueError(f"Unknown part ID: {part_id}")


def catalog_part(link, scp_type, subtype):
    """Map one catalog membership to a part. Type 100 has no catalog ownership."""
    if scp_type in (1, 2):
        if scp_type == 1 and LOST_SERIES_LINK.fullmatch(link):
            return "scp-en-lost"
        number = series_index(link, scp_type)
        if number is not None:
            language = "en" if scp_type == 1 else "cn"
            return f"scp-{language}-{number // 2000 + 1}"
    if scp_type in (7, 8):
        for suffix, letters in _LETTER_PARTS:
            if subtype in letters:
                return f"tales-{'en' if scp_type == 7 else 'cn'}-{suffix}"
    for name, _, types in _TYPE_PARTS:
        if scp_type in types:
            return name
    return "misc"


def page_owners(catalog, children):
    """Resolve active roots and descendants, including shared or cyclic child links."""
    roots = {}
    for link, scp_type, subtype in sorted(catalog, key=lambda row: (row[1], row[2], row[0])):
        if scp_type != 100:
            roots.setdefault(link, (scp_type, catalog_part(link, scp_type, subtype)))
    edges = defaultdict(list)
    for parent, child in children:
        edges[parent].append(child)
    owners = {}
    queue = [(scp_type, link, link, part_id) for link, (scp_type, part_id) in roots.items()]
    heapify(queue)
    while queue:
        scp_type, root, link, part_id = heappop(queue)
        if link in owners or (link in roots and link != root):
            continue
        owners[link] = (scp_type, part_id)
        for child in edges[link]:
            heappush(queue, (scp_type, root, child, part_id))
    return owners
