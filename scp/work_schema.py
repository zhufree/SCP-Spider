from contextlib import closing
from hashlib import sha1
from pathlib import Path
import json
import sqlite3
import time

if __package__:
    from .scrapy_spider.contract import INTERNATIONAL_BRANCH_LABELS, letter_group, source_for
    from .scrapy_spider.change_feed import PRIORITY_PREFIX
    from .scrapy_spider.links import canonical_link, child_links
    from .scrapy_spider.page_meta import parse_created_at, split_tags
else:
    from scrapy_spider.contract import INTERNATIONAL_BRANCH_LABELS, letter_group, source_for
    from scrapy_spider.change_feed import PRIORITY_PREFIX
    from scrapy_spider.links import canonical_link, child_links
    from scrapy_spider.page_meta import parse_created_at, split_tags


DAY = 86400
WORK_VERSION = 3
SCHEMA = (
    """CREATE TABLE crawl_run (
          id INTEGER PRIMARY KEY, spider TEXT NOT NULL, started_at INTEGER NOT NULL,
          finished_at INTEGER, status TEXT NOT NULL, stats_json TEXT)""",
    """CREATE TABLE catalog_entry (
          id INTEGER PRIMARY KEY, link TEXT NOT NULL, scp_type INTEGER NOT NULL,
          sub_scp_type TEXT NOT NULL DEFAULT '', title TEXT NOT NULL, author TEXT,
          created_time TEXT, created_at INTEGER, sort_key INTEGER NOT NULL, source TEXT NOT NULL,
          first_seen_run INTEGER NOT NULL, last_seen_run INTEGER NOT NULL, removed_at INTEGER,
          UNIQUE(link, scp_type, sub_scp_type))""",
    """CREATE TABLE catalog_source (
          source TEXT PRIMARY KEY NOT NULL, scp_type INTEGER NOT NULL, run_id INTEGER NOT NULL,
          expected_pages INTEGER NOT NULL, fetched_pages INTEGER NOT NULL, item_count INTEGER NOT NULL,
          complete INTEGER NOT NULL CHECK(complete IN (0, 1)))""",
    """CREATE TABLE catalog_membership (
          entry_id INTEGER NOT NULL, source TEXT NOT NULL, last_seen_run INTEGER NOT NULL,
          removed_at INTEGER, PRIMARY KEY(source, entry_id))""",
    """CREATE TABLE page (
          link TEXT PRIMARY KEY NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('article', 'child')),
          fetch_status TEXT NOT NULL DEFAULT 'pending'
              CHECK(fetch_status IN ('pending','ok','not_found','no_content','error','gone')),
          http_status INTEGER, detail TEXT, content_hash TEXT, tags TEXT, rating INTEGER,
          revision INTEGER, last_edited_at INTEGER, first_seen_at INTEGER NOT NULL,
          last_fetched_at INTEGER, last_changed_at INTEGER, next_check_at INTEGER,
          fail_count INTEGER NOT NULL DEFAULT 0, miss_count INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE page_child (
          parent TEXT NOT NULL, child TEXT NOT NULL, position INTEGER NOT NULL,
          PRIMARY KEY(parent, child))""",
    """CREATE TABLE page_tag (link TEXT NOT NULL, tag TEXT NOT NULL, PRIMARY KEY(link, tag))""",
    """CREATE TABLE meta (key TEXT PRIMARY KEY NOT NULL, value TEXT NOT NULL)""",
    "CREATE INDEX catalog_source_members ON catalog_entry(source, removed_at, last_seen_run)",
    "CREATE INDEX catalog_membership_entry ON catalog_membership(entry_id)",
    "CREATE INDEX page_due ON page(next_check_at) WHERE next_check_at IS NOT NULL",
)


def content_hash(detail, tags):
    return sha1(json.dumps([detail, tags], ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def readonly(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)


def legacy_rows(path, table, order):
    if path is None or not Path(path).exists():
        return
    with closing(readonly(path)) as connection:
        connection.row_factory = sqlite3.Row
        if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            yield from map(dict, connection.execute(f"SELECT * FROM {table} ORDER BY {order}"))


def ensure_page(connection, link, kind, now):
    connection.execute("""INSERT INTO page(link, kind, first_seen_at, next_check_at) VALUES (?, ?, ?, ?)
        ON CONFLICT(link) DO UPDATE SET kind='article' WHERE excluded.kind='article' AND page.kind='child'""",
        (link, kind, now, now))


def replace_tags(connection, link, tags):
    connection.execute("DELETE FROM page_tag WHERE link=?", (link,))
    connection.executemany("INSERT INTO page_tag VALUES (?, ?)",
                           ((link, tag) for tag in dict.fromkeys(split_tags(tags))))


def replace_children(connection, link, children, now):
    connection.execute("DELETE FROM page_child WHERE parent=?", (link,))
    for position, child in enumerate(dict.fromkeys(children)):
        ensure_page(connection, child, "child", now)
        connection.execute("INSERT INTO page_child VALUES (?, ?, ?)", (link, child, position))


def _import_v1(connection, category, detail, now):
    run_id = connection.execute("""INSERT INTO crawl_run(spider, started_at, finished_at, status)
        VALUES ('import', ?, ?, 'ok')""", (now, now)).lastrowid
    ratings = {}
    seen_keys = set()
    catalog_key_collisions = 0
    for row in legacy_rows(category, "scps", "_index, _id"):
        link = canonical_link(row["link"])
        scp_type = row["scp_type"]
        if not link or scp_type not in (*range(1, 25), 100):
            continue
        subtype = row.get("sub_scp_type") or ""
        if scp_type in (21, 22) and not subtype:
            subtype = letter_group(link.split(":")[-1])
        key = (link, scp_type, subtype)
        catalog_key_collisions += int(key in seen_keys)
        seen_keys.add(key)
        sort_key = row.get("sort_key", row["_index"])
        author = row.get("author")
        created = row.get("created_time")
        if scp_type not in (7, 8, 11, 12):
            author, created = author or None, created or None
        connection.execute("""INSERT INTO catalog_entry(link, scp_type, sub_scp_type, title, author,
            created_time, created_at, sort_key, source, first_seen_run, last_seen_run)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(link, scp_type, sub_scp_type) DO UPDATE SET
            title=excluded.title, author=excluded.author, created_time=excluded.created_time,
            created_at=excluded.created_at, sort_key=excluded.sort_key
            WHERE excluded.sort_key < catalog_entry.sort_key""",
            (link, scp_type, subtype, row["title"], author, created, parse_created_at(created),
             sort_key, source_for(link, scp_type), run_id, run_id))
        ensure_page(connection, link, "child" if scp_type == 100 else "article", now)
        if row.get("rating") is not None:
            ratings.setdefault(link, row["rating"])
    connection.execute("""INSERT INTO catalog_membership(entry_id, source, last_seen_run)
        SELECT id, source, last_seen_run FROM catalog_entry""")
    connection.execute("""INSERT INTO meta SELECT 'source_baseline:' || source, count(*)
        FROM catalog_membership GROUP BY source""")
    for row in legacy_rows(category, "scp_page", "link"):
        link = canonical_link(row["link"])
        if link:
            ratings[link] = row["rating"]
    for row in legacy_rows(detail, "scp_detail", "link"):
        link = canonical_link(row["link"])
        if not link:
            continue
        is_child = "/offset/" in link or link.startswith("/fragment:")
        ensure_page(connection, link, "child" if is_child else "article", now)
        html = row["detail"]
        if html is None and row["not_found"] != 1:
            continue
        missing = html == "null" or row["not_found"] == 1
        html = "null" if missing else html
        tags = "" if missing else ",".join(split_tags(row.get("tags"))) if row.get("tags") is not None else None
        changed = row.get("updated_at") or now
        connection.execute("""UPDATE page SET fetch_status=?, http_status=?, detail=?, tags=?, rating=?,
            content_hash=?, last_changed_at=?, last_fetched_at=?, miss_count=?, next_check_at=?
            WHERE link=? AND last_fetched_at IS NULL""",
            ("not_found" if missing else "ok", 404 if missing else 200, html, tags,
             None if missing else ratings.get(link), content_hash(html, tags), changed, changed,
             int(missing), now + DAY, link))
        if connection.execute("SELECT changes()").fetchone()[0]:
            replace_tags(connection, link, tags)
            if not missing and not is_child:
                replace_children(connection, link, child_links(link, html), now)
    links = connection.execute("SELECT link FROM page WHERE fetch_status='ok' ORDER BY link").fetchall()
    connection.executemany("UPDATE page SET next_check_at=? WHERE link=?",
        ((now + 1 + index * (30 * DAY - 1) // max(1, len(links)), link)
         for index, (link,) in enumerate(links)))
    catalog_count, = connection.execute("SELECT count(*) FROM catalog_entry").fetchone()
    page_counts = dict(connection.execute("SELECT fetch_status, count(*) FROM page GROUP BY fetch_status"))
    connection.execute("UPDATE crawl_run SET stats_json=? WHERE id=?",
                       (json.dumps({"catalog_entries": catalog_count, "catalog_key_collisions": catalog_key_collisions,
                                    "page_statuses": page_counts}), run_id))
    connection.execute("INSERT INTO meta VALUES ('last_import_run_id', ?)", (str(run_id),))


def _merge_catalog_entries(connection, winner, duplicate, first_seen, last_seen, removed):
    connection.execute("""UPDATE catalog_entry SET first_seen_run=min(first_seen_run, ?),
        last_seen_run=max(last_seen_run, ?),
        removed_at=CASE WHEN removed_at IS NULL OR ? IS NULL THEN NULL ELSE max(removed_at, ?) END
        WHERE id=?""", (first_seen, last_seen, removed, removed, winner))
    connection.execute("""INSERT INTO catalog_membership(entry_id, source, last_seen_run, removed_at)
        SELECT ?, source, last_seen_run, removed_at FROM catalog_membership WHERE entry_id=?
        ON CONFLICT(source, entry_id) DO UPDATE SET
            last_seen_run=max(catalog_membership.last_seen_run, excluded.last_seen_run),
            removed_at=CASE WHEN catalog_membership.removed_at IS NULL OR excluded.removed_at IS NULL
                THEN NULL ELSE max(catalog_membership.removed_at, excluded.removed_at) END""", (winner, duplicate))


def _normalize_work_links(connection):
    for (raw,) in connection.execute("SELECT source FROM catalog_source UNION SELECT source FROM catalog_entry "
                                     "UNION SELECT source FROM catalog_membership").fetchall():
        source = canonical_link(raw)
        if not source or source == raw:
            continue
        connection.execute("UPDATE catalog_entry SET source=? WHERE source=?", (source, raw))
        connection.execute("""INSERT INTO catalog_source
            SELECT ?, scp_type, run_id, expected_pages, fetched_pages, item_count, complete
            FROM catalog_source WHERE source=?
            ON CONFLICT(source) DO UPDATE SET scp_type=excluded.scp_type, run_id=excluded.run_id,
                expected_pages=excluded.expected_pages, fetched_pages=excluded.fetched_pages,
                item_count=excluded.item_count, complete=excluded.complete
            WHERE excluded.run_id > catalog_source.run_id""", (source, raw))
        connection.execute("DELETE FROM catalog_source WHERE source=?", (raw,))
        connection.execute("""INSERT INTO catalog_membership
            SELECT entry_id, ?, last_seen_run, removed_at FROM catalog_membership WHERE source=?
            ON CONFLICT(source, entry_id) DO UPDATE SET
                last_seen_run=max(catalog_membership.last_seen_run, excluded.last_seen_run),
                removed_at=CASE WHEN catalog_membership.removed_at IS NULL OR excluded.removed_at IS NULL
                    THEN NULL ELSE max(catalog_membership.removed_at, excluded.removed_at) END""", (source, raw))
        connection.execute("DELETE FROM catalog_membership WHERE source=?", (raw,))

    for prefix in ("source_baseline:", PRIORITY_PREFIX):
        keys = connection.execute("SELECT key, value FROM meta WHERE key GLOB ?", (prefix + "*",)).fetchall()
        for key, value in keys:
            link = canonical_link(key[len(prefix):])
            if not link or prefix + link == key:
                continue
            connection.execute("DELETE FROM meta WHERE key=?", (key,))
            connection.execute("""INSERT INTO meta VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET
                value=excluded.value WHERE CAST(excluded.value AS INTEGER) > CAST(meta.value AS INTEGER)""",
                (prefix + link, value))

    entries = connection.execute("""SELECT id, link, scp_type, sub_scp_type, first_seen_run,
        last_seen_run, removed_at FROM catalog_entry ORDER BY sort_key, id""").fetchall()
    winners = {}
    duplicates = []
    for entry_id, raw, scp_type, subtype, first_seen, last_seen, removed in entries:
        link = canonical_link(raw)
        key = link, scp_type, subtype
        if key not in winners:
            winners[key] = (entry_id, raw)
            continue
        winner, _ = winners[key]
        _merge_catalog_entries(connection, winner, entry_id, first_seen, last_seen, removed)
        duplicates.append((entry_id,))
    connection.executemany("DELETE FROM catalog_membership WHERE entry_id=?", duplicates)
    connection.executemany("DELETE FROM catalog_entry WHERE id=?", duplicates)
    connection.executemany("UPDATE catalog_entry SET link=? WHERE id=?",
        ((link, entry_id) for (link, _, _), (entry_id, raw) in winners.items() if link != raw))

    pages = connection.execute("""SELECT link, kind FROM page
        ORDER BY detail IS NOT NULL DESC, last_fetched_at DESC, link""").fetchall()
    page_winners = {}
    page_duplicates = []
    for raw, kind in pages:
        link = canonical_link(raw)
        if link not in page_winners:
            page_winners[link] = raw
            continue
        if kind == "article":
            connection.execute("UPDATE page SET kind='article' WHERE link=?", (page_winners[link],))
        page_duplicates.append((raw,))
    connection.executemany("DELETE FROM page WHERE link=?", page_duplicates)
    connection.executemany("UPDATE page SET link=? WHERE link=?",
        ((link, raw) for link, raw in page_winners.items() if link != raw))

    tags = connection.execute("SELECT link, tag FROM page_tag").fetchall()
    connection.execute("DELETE FROM page_tag")
    connection.executemany("INSERT OR IGNORE INTO page_tag VALUES (?, ?)",
        ((link, tag) for raw, tag in tags
         if page_winners.get(link := canonical_link(raw), raw) == raw))
    children = connection.execute("SELECT parent, child, position FROM page_child ORDER BY position").fetchall()
    connection.execute("DELETE FROM page_child")
    connection.executemany("INSERT OR IGNORE INTO page_child VALUES (?, ?, ?)",
        ((parent, child, position) for raw_parent, raw_child, position in children
         if (parent := canonical_link(raw_parent)) != (child := canonical_link(raw_child))))


def _normalize_international_branch_labels(connection):
    for site_label, contract_label in INTERNATIONAL_BRANCH_LABELS.items():
        entries = connection.execute("""SELECT id, link, sub_scp_type, first_seen_run, last_seen_run, removed_at
            FROM catalog_entry WHERE scp_type=23 AND sub_scp_type GLOB ?""", (site_label + "-*",)).fetchall()
        for entry_id, link, subtype, first_seen, last_seen, removed in entries:
            canonical = contract_label + subtype[len(site_label):]
            existing = connection.execute("""SELECT id, first_seen_run, last_seen_run, removed_at
                FROM catalog_entry WHERE link=? AND scp_type=23 AND sub_scp_type=?""", (link, canonical)).fetchone()
            winner = entry_id
            if existing:
                existing_id, existing_first, existing_last, existing_removed = existing
                if (removed is None, last_seen) > (existing_removed is None, existing_last):
                    duplicate = existing_id
                    _merge_catalog_entries(connection, winner, duplicate, existing_first, existing_last, existing_removed)
                else:
                    winner, duplicate = existing_id, entry_id
                    _merge_catalog_entries(connection, winner, duplicate, first_seen, last_seen, removed)
                connection.execute("DELETE FROM catalog_membership WHERE entry_id=?", (duplicate,))
                connection.execute("DELETE FROM catalog_entry WHERE id=?", (duplicate,))
            connection.execute("UPDATE catalog_entry SET sub_scp_type=? WHERE id=?", (canonical, winner))


def migrate_work(connection, category=None, detail=None, now=None):
    now = int(time.time()) if now is None else now
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if not 0 <= version <= WORK_VERSION:
            raise ValueError(f"Unsupported work database version: {version}")
        if version == 0:
            for statement in SCHEMA:
                connection.execute(statement)
            _import_v1(connection, category, detail, now)
        if version == 1:
            _normalize_work_links(connection)
        if version < 3:
            _normalize_international_branch_labels(connection)
        if version < WORK_VERSION:
            connection.execute(f"PRAGMA user_version={WORK_VERSION}")
