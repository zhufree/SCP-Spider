from dataclasses import dataclass, field
import json
from pathlib import Path

from .links import canonical_link
from .spiders.constants import ADDON_TAG_SOURCE


TYPE11_SOURCE = "/series-archive"
LEGACY_SOURCE = "legacy"
TYPE11_LEGACY_PATH = Path(__file__).resolve().parents[1] / "legacy" / "type11_legacy.json"


@dataclass
class CatalogSource:
    scp_type: int
    expected: set = field(default_factory=set)
    fetched: set = field(default_factory=set)
    anomalies: set = field(default_factory=set)
    pager_totals: dict = field(default_factory=dict)
    index_page_counts: dict = field(default_factory=dict)


def load_type11_legacy():
    entries = json.loads(TYPE11_LEGACY_PATH.read_text(encoding="utf-8"))["entries"]
    seen = set()
    for entry in entries:
        link = entry["link"]
        if (not link or canonical_link(link) != link or link in seen
                or entry["sub_scp_type"] != "" or not entry["title"].strip()):
            raise ValueError(f"Invalid legacy type 11 entry: {entry!r}")
        seen.add(link)
    return entries


def _keep_legacy_type11(connection, run_id, now):
    has_live_membership = """EXISTS (SELECT 1 FROM catalog_membership AS m
        WHERE m.entry_id=catalog_entry.id AND m.source!=? AND m.removed_at IS NULL)"""
    start, = connection.execute(f"""SELECT coalesce(max(sort_key), -1) + 1 FROM catalog_entry
        WHERE scp_type=11 AND {has_live_membership}""", (LEGACY_SOURCE,)).fetchone()
    for sort_key, entry in enumerate(load_type11_legacy(), start):
        link = entry["link"]
        connection.execute(f"""INSERT INTO catalog_entry(link, scp_type, sub_scp_type, title, sort_key,
            source, first_seen_run, last_seen_run) VALUES (?, 11, '', ?, ?, ?, ?, ?)
            ON CONFLICT(link, scp_type, sub_scp_type) DO UPDATE SET
                title=excluded.title, sort_key=excluded.sort_key, source=excluded.source,
                last_seen_run=excluded.last_seen_run, removed_at=NULL,
                author=NULL, created_time=NULL, created_at=NULL
            WHERE NOT {has_live_membership}""",
            (link, entry["title"], sort_key, LEGACY_SOURCE, run_id, run_id, LEGACY_SOURCE))
        connection.execute("""INSERT INTO catalog_membership(entry_id, source, last_seen_run)
            SELECT id, ?, ? FROM catalog_entry WHERE link=? AND scp_type=11 AND sub_scp_type=''
            ON CONFLICT(source, entry_id) DO UPDATE SET last_seen_run=excluded.last_seen_run, removed_at=NULL""",
            (LEGACY_SOURCE, run_id, link))
        connection.execute("""INSERT OR IGNORE INTO page(link, kind, first_seen_at, next_check_at)
            VALUES (?, 'article', ?, ?)""", (link, now, now))


def finish_sources(connection, sources, run_id, now, interrupted=False):
    anomalies = {}
    for source, state in sorted(sources.items()):
        fetched = len(state.expected & state.fetched)
        expected = len(state.expected)
        count = connection.execute("""SELECT count(*) FROM catalog_membership
            WHERE source=? AND last_seen_run=?""", (source, run_id)).fetchone()[0]
        key = f"source_baseline:{source}"
        baseline = connection.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        baseline = int(baseline[0]) if baseline else 0
        reasons = set(state.anomalies)
        if not expected or state.expected != state.fetched:
            reasons.add("missing_pages")
        if not count or count * 10 < baseline * 9:
            reasons.add("item_count_drop" if baseline else "no_items")
        if baseline and count * 10 > baseline * 11:
            reasons.add("item_count_increase")
        index_baselines = []
        for (kind, path), page_count in state.index_page_counts.items():
            page_key = f"source_{kind}_count:{source}:{path}"
            previous = connection.execute("SELECT value FROM meta WHERE key=?", (page_key,)).fetchone()
            if previous and page_count * 10 < int(previous[0]) * 9:
                reasons.add(f"{kind}_item_count_drop:{path}")
            index_baselines.append((page_key, str(page_count)))
        if interrupted:
            reasons.add("interrupted")
        complete = not (reasons - {"item_count_increase"})
        connection.execute("""INSERT INTO catalog_source VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source) DO UPDATE SET scp_type=excluded.scp_type, run_id=excluded.run_id,
            expected_pages=excluded.expected_pages, fetched_pages=excluded.fetched_pages,
            item_count=excluded.item_count, complete=excluded.complete""",
            (source, state.scp_type, run_id, expected, fetched, count, int(complete)))
        if complete:
            connection.execute("""UPDATE catalog_membership SET removed_at=?
                WHERE source=? AND last_seen_run!=? AND removed_at IS NULL""", (now, source, run_id))
            connection.execute("""INSERT INTO meta VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                               (key, str(count)))
            connection.executemany("INSERT OR IGNORE INTO meta VALUES (?, '1')",
                                   ((f"source_page:{source}:{path}",) for path in state.fetched))
            connection.executemany("INSERT INTO meta VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                                   index_baselines)
        if reasons:
            anomalies[source] = {"complete": complete, "reasons": sorted(reasons),
                                 "expected_pages": expected, "fetched_pages": fetched,
                                 "item_count": count, "previous_count": baseline}
    if TYPE11_SOURCE in sources:
        _keep_legacy_type11(connection, run_id, now)
    if sources:
        connection.execute("""UPDATE catalog_entry SET removed_at=? WHERE removed_at IS NULL
            AND NOT EXISTS (SELECT 1 FROM catalog_membership WHERE entry_id=catalog_entry.id AND removed_at IS NULL)""", (now,))
        # Keep tag memberships for completeness checks even when a curated entry covers the page.
        connection.execute("""UPDATE catalog_entry AS addon SET removed_at=CASE
            WHEN EXISTS (SELECT 1 FROM catalog_membership AS curated
                WHERE curated.entry_id=addon.id AND curated.source!=? AND curated.removed_at IS NULL)
              OR NOT EXISTS (SELECT 1 FROM catalog_entry AS other
                WHERE other.link=addon.link AND other.id!=addon.id AND other.removed_at IS NULL)
            THEN NULL ELSE coalesce(addon.removed_at, ?) END
            WHERE addon.id IN (SELECT entry_id FROM catalog_membership
                WHERE source=? AND removed_at IS NULL)""", (ADDON_TAG_SOURCE, now, ADDON_TAG_SOURCE))
    return anomalies
