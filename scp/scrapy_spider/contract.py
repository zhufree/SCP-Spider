import re
from collections import defaultdict
from heapq import heapify, heappop, heappush
from string import ascii_uppercase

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


PARTS_VERSION = 2
PART_SIZE_LIMIT = 200 * 1024 * 1024
UNOWNED_PART = "library"

# Insertion order defines both the export and cold-start crawl order.
_PARTS = {
    "scp-en": ("英文 SCP", (1,)),
    "tales-cn": ("中文故事", (8,)),
    "scp-cn": ("中文 SCP", (2,)),
    "creative": ("英文故事与其他创作", (3, 4, 5, 6, 7, 9, 10, 11, 12, 21, 22)),
    "library": ("资料、竞赛与国际分部", (*range(13, 21), 23, 24)),
}
PART_IDS = tuple(_PARTS)
_PART_BY_TYPE = {scp_type: part_id for part_id, (_, types) in _PARTS.items() for scp_type in types}


def part_spec(part_id):
    """Return the crawl order and metadata for a part ID."""
    if part_id not in _PARTS:
        raise ValueError(f"Unknown part ID: {part_id}")
    label, types = _PARTS[part_id]
    return PART_IDS.index(part_id), {"label": label, "scp_types": list(types), "range": {}}


def catalog_part(scp_type):
    return _PART_BY_TYPE.get(scp_type, UNOWNED_PART)


def page_owners(catalog, children):
    """Resolve active roots and descendants, including shared or cyclic child links."""
    roots = {}
    for link, scp_type, _ in sorted(catalog, key=lambda row: (row[1], row[2], row[0])):
        if scp_type != 100:
            roots.setdefault(link, (scp_type, catalog_part(scp_type)))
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
