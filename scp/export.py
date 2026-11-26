from collections import Counter
from contextlib import ExitStack, closing
import hashlib
from pathlib import Path
import json
import os
import sqlite3
import tempfile
import time
from uuid import uuid4

if __package__:
    from .parts import DETAIL_QUERY, PARTS_VERSION, UNOWNED, hash_row, json_data, ownership, part_metadata, plan_parts
    from .scrapy_spider.contract import valid_subtype
    from .scrapy_spider.links import canonical_link, series_index
    from .scrapy_spider.page_meta import object_class_from_tags, snippet_from_html
    from .work_schema import WORK_VERSION, readonly
else:
    from parts import DETAIL_QUERY, PARTS_VERSION, UNOWNED, hash_row, json_data, ownership, part_metadata, plan_parts
    from scrapy_spider.contract import valid_subtype
    from scrapy_spider.links import canonical_link, series_index
    from scrapy_spider.page_meta import object_class_from_tags, snippet_from_html
    from work_schema import WORK_VERSION, readonly


CATEGORY_SQL = """CREATE TABLE scps (
    _id INTEGER PRIMARY KEY AUTOINCREMENT NOT NULL, _index INTEGER NOT NULL,
    title TEXT NOT NULL, link TEXT NOT NULL, scp_type INTEGER NOT NULL,
    author TEXT, created_time TEXT, sub_scp_type TEXT)"""
DETAIL_SQL = """CREATE TABLE scp_detail (
    link TEXT NOT NULL PRIMARY KEY, detail TEXT, not_found INTEGER, tags TEXT)"""
META_SQL = "CREATE TABLE spider_meta (key TEXT PRIMARY KEY NOT NULL, value TEXT NOT NULL)"
FIXTURES = Path(__file__).with_name("fixtures")


def validate_release(connection, table, fixture, *, part=False):
    if connection.execute("PRAGMA user_version").fetchone() != (0,):
        raise ValueError("Release database must have user_version=0")
    if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("Release database failed integrity_check")
    entity, = json.loads((FIXTURES / fixture).read_text())["database"]["entities"]
    with closing(sqlite3.connect(":memory:")) as expected:
        expected.execute(entity["createSql"].replace("${TABLE_NAME}", table))
        actual_columns = connection.execute(f"PRAGMA table_info({table})").fetchall()
        expected_columns = expected.execute(f"PRAGMA table_info({table})").fetchall()
        if {row[1:] for row in actual_columns} != {row[1:] for row in expected_columns}:
            raise ValueError(f"Room column mismatch: {table}")
        if part and actual_columns != expected_columns:
            raise ValueError(f"Unexpected part column order: {table}")
        for pragma in ("index_list", "foreign_key_list"):
            if connection.execute(f"PRAGMA {pragma}({table})").fetchall() != expected.execute(
                f"PRAGMA {pragma}({table})"
            ).fetchall():
                raise ValueError(f"Room {pragma} mismatch: {table}")
    allowed = {"scps", "scp_page", "scp_tag", "spider_meta"} if table == "scps" else {"scp_detail", "spider_meta"}
    objects = connection.execute("SELECT type, name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
    if set(objects) != {("table", name) for name in allowed}:
        raise ValueError("Unexpected release objects")
    for link_table in sorted(allowed - {"spider_meta"}):
        for (link,) in connection.execute(f"SELECT DISTINCT link FROM {link_table}"):
            if not link or canonical_link(link) != link:
                raise ValueError(f"Noncanonical link (expected lowercase path) in {link_table}: {link!r}")
    if part:
        return part_metadata(connection)


def _catalog_rows(source):
    counters = Counter()
    rows = []
    for link, scp_type, subtype, title, author, created in source.execute("""
        SELECT link, scp_type, sub_scp_type, title, author, created_time FROM catalog_entry
        WHERE removed_at IS NULL ORDER BY scp_type, sort_key, link, sub_scp_type"""):
        if not valid_subtype(scp_type, subtype) or canonical_link(link) != link:
            raise ValueError(f"Invalid catalog entry: {link}, {scp_type}, {subtype!r}")
        if scp_type in (1, 2):
            index = series_index(link, scp_type)
            if index is None:
                raise ValueError(f"Invalid numbered SCP path: {link}")
        else:
            index = counters[scp_type]
            counters[scp_type] += 1
        rows.append((index, title, link, scp_type, author, created, subtype))
    return sorted(rows, key=lambda row: (row[3], row[0], row[2], row[6]))


def _write_category(source, output):
    output.execute(CATEGORY_SQL)
    output.execute("""CREATE TABLE scp_page (link TEXT PRIMARY KEY NOT NULL, rating INTEGER,
        object_class TEXT, snippet TEXT, tags TEXT, updated_at INTEGER)""")
    output.execute("CREATE TABLE scp_tag (link TEXT NOT NULL, tag TEXT NOT NULL, PRIMARY KEY(link, tag))")
    output.executemany("""INSERT INTO scps(_index, title, link, scp_type, author, created_time, sub_scp_type)
        VALUES (?, ?, ?, ?, ?, ?, ?)""", _catalog_rows(source))
    output.executemany("INSERT INTO scp_page VALUES (?, ?, ?, ?, ?, ?)", (
        (link, rating, object_class_from_tags(tags), snippet_from_html(html) if html != "null" else None, tags, changed)
        for link, rating, html, tags, changed in source.execute("""
            SELECT link, rating, detail, tags, last_changed_at FROM page
            WHERE detail IS NOT NULL AND fetch_status != 'gone'""")))
    output.executemany("INSERT INTO scp_tag VALUES (?, ?)", source.execute("""
        SELECT page_tag.link, tag FROM page_tag JOIN page USING(link)
        WHERE detail IS NOT NULL AND fetch_status != 'gone'"""))


def _write_detail(source, output):
    output.execute(DETAIL_SQL)
    output.executemany("INSERT INTO scp_detail VALUES (?, ?, ?, ?)", source.execute(DETAIL_QUERY))


def _write_parts(source, staging, metadata):
    owners = ownership(source)
    plan = plan_parts(source, owners)
    with ExitStack() as cleanup:
        outputs = {}
        for info in plan:
            part_id = info["part_id"]
            output = cleanup.enter_context(closing(sqlite3.connect(staging / f"detail-{part_id}.db")))
            output.execute(DETAIL_SQL)
            output.execute(META_SQL)
            outputs[part_id] = (output, hashlib.sha256())
        for row in source.execute(DETAIL_QUERY + " ORDER BY link"):
            part_id = owners.get(row[0], UNOWNED)[1]
            output, digest = outputs[part_id]
            output.execute("INSERT INTO scp_detail VALUES (?, ?, ?, ?)", row)
            hash_row(digest, row)
        for info in plan:
            part_id = info["part_id"]
            output, digest = outputs[part_id]
            part_meta = {
                **metadata,
                **{key: str(info[key]) for key in ("part_id", "label", "rows")},
                **{key: json_data(info[key]) for key in ("scp_types", "range", "coverage")},
                "part_count": str(len(plan)), "parts_version": str(PARTS_VERSION),
                "content_digest": digest.hexdigest(),
            }
            output.executemany("INSERT INTO spider_meta VALUES (?, ?)", part_meta.items())
            output.commit()
            validate_release(output, "scp_detail", "DetailDatabase-2.json", part=True)


def export_release(work, category, detail, now=None, *, parts_dir=None, full_detail=False):
    destinations = [Path(path).resolve() for path in (category, detail)]
    if len({Path(work).resolve(), *destinations}) != 3:
        raise ValueError("Work and release databases must be distinct")
    if parts_dir is not None:
        parts_dir = Path(parts_dir).resolve()
        if any(path.parent == parts_dir and path.match("detail-*.db")
               for path in (Path(work).resolve(), *destinations)):
            raise ValueError("Part outputs and standalone databases must be distinct")
    if parts_dir is not None and not full_detail:
        destinations = destinations[:1]
    export_id = uuid4().hex
    with closing(readonly(work)) as source, ExitStack() as cleanup:
        source.execute("BEGIN")
        if source.execute("PRAGMA user_version").fetchone() != (WORK_VERSION,):
            raise ValueError(f"Expected a version {WORK_VERSION} work database. Run init first.")
        run_id, = source.execute("SELECT MAX(id) FROM crawl_run WHERE finished_at IS NOT NULL").fetchone()
        metadata = {
            "contract_version": "1", "export_id": export_id,
            "exported_at": str(int(time.time()) if now is None else now),
            "source_run_id": str(run_id or 0),
        }
        staged = []
        for path, writer, table, fixture in zip(
            destinations, (_write_category, _write_detail), ("scps", "scp_detail"),
            ("ScpDatabase-2.json", "DetailDatabase-2.json"),
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
            os.close(descriptor)
            temporary = Path(temporary)
            cleanup.callback(temporary.unlink, missing_ok=True)
            with closing(sqlite3.connect(temporary)) as output:
                with output:
                    writer(source, output)
                    output.execute(META_SQL)
                    output.executemany("INSERT INTO spider_meta VALUES (?, ?)", metadata.items())
                output.execute("VACUUM")
                validate_release(output, table, fixture)
            staged.append((temporary, path))
        if parts_dir is not None:
            parts_dir.mkdir(parents=True, exist_ok=True)
            staging = Path(cleanup.enter_context(tempfile.TemporaryDirectory(dir=parts_dir)))
            _write_parts(source, staging, metadata)
            paths = sorted(staging.glob("detail-*.db"))
            old = set(parts_dir.glob("detail-*.db")) - {parts_dir / path.name for path in paths}
            staged.extend((path, parts_dir / path.name) for path in paths)
        for temporary, path in staged:
            os.replace(temporary, path)
        if parts_dir is not None:
            for path in old:
                path.unlink()
    return export_id
