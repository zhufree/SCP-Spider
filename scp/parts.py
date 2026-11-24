"""Read-only part assignment, planning and snapshot validation."""
from collections import Counter
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile

if __package__:
    from .scrapy_spider.contract import PARTS_VERSION, catalog_part, page_owners, part_spec
    from .work_schema import readonly
else:
    from scrapy_spider.contract import PARTS_VERSION, catalog_part, page_owners, part_spec
    from work_schema import readonly


DETAIL_QUERY = """SELECT link, detail, detail='null', tags FROM page
    WHERE detail IS NOT NULL AND fetch_status != 'gone'"""
COMMON_META = ("contract_version", "export_id", "exported_at", "source_run_id")
MIN_COVERAGE = 95


def json_data(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def hash_row(digest, row):
    digest.update(json_data(row).encode("utf-8"))
    digest.update(b"\n")


def ownership(source):
    catalog = source.execute("""SELECT link, scp_type, sub_scp_type FROM catalog_entry
        WHERE removed_at IS NULL""")
    return page_owners(catalog, source.execute("SELECT parent, child FROM page_child"))


def page_inventory(source):
    """Eligible population and present rows, with missing child records included."""
    pages = {link: (kind, available) for link, kind, available in source.execute("""
        SELECT link, kind, detail IS NOT NULL FROM page WHERE fetch_status != 'gone'
        UNION ALL
        SELECT DISTINCT pc.child, 'child', 0 FROM page_child pc
        JOIN page parent ON parent.link=pc.parent AND parent.fetch_status='ok'
        WHERE NOT EXISTS (SELECT 1 FROM page WHERE link=pc.child)""")}
    active = source.execute("SELECT DISTINCT link FROM catalog_entry WHERE removed_at IS NULL AND scp_type != 100")
    for (link,) in active:
        pages.setdefault(link, ("article", False))
    return pages


def plan_parts(source, owners):
    expected, covered, sizes = Counter(), Counter(), Counter()
    for link, (_, available) in page_inventory(source).items():
        part_id = owners.get(link, (None, "misc"))[1]
        expected[part_id] += 1
        covered[part_id] += available
    for link, size in source.execute("""
        SELECT link, length(CAST(link AS BLOB)) + length(CAST(detail AS BLOB))
            + coalesce(length(CAST(tags AS BLOB)), 0) + 1
        FROM page WHERE detail IS NOT NULL AND fetch_status != 'gone'"""):
        sizes[owners.get(link, (None, "misc"))[1]] += size
    # Previously assigned catalog ranges can publish an empty snapshot after removal.
    known = {catalog_part(link, scp_type, subtype) for link, scp_type, subtype in source.execute(
        "SELECT link, scp_type, sub_scp_type FROM catalog_entry WHERE scp_type != 100")}
    return [{
        "part_id": part_id, **part_spec(part_id)[1],
        "coverage": {"covered": covered[part_id], "expected": expected[part_id]},
        "rows": covered[part_id], "payload_bytes": sizes[part_id],
    } for part_id in sorted(known | expected.keys() or {"misc"}, key=lambda name: part_spec(name)[0])]


def parts_plan(work):
    with closing(readonly(work)) as source:
        source.execute("BEGIN")
        return {"parts_version": PARTS_VERSION, "size_targets_bytes": {
            "merge_below": 20_000_000, "target_min": 60_000_000,
            "target_max": 120_000_000, "maximum": 200_000_000,
        }, "parts": plan_parts(source, ownership(source))}


def parse_parts(value):
    if value is None or value == "auto":
        return value
    choices = frozenset(value.split(","))
    for part_id in choices:
        part_spec(part_id)
    return choices


def parse_types(value):
    if value is None:
        return None
    choices = frozenset(map(int, value.split(",")))
    if not choices <= {*range(1, 25), 100}:
        raise ValueError("Types must be between 1 and 24, or 100 for child pages")
    return choices


def filter_candidates(source, eligible, parts, types, children_only):
    if parts is None and types is None:
        return eligible, None
    owners = ownership(source)

    def in_types(link, kind):
        return (types is None or owners.get(link, (None, "misc"))[0] in types
                or (kind == "child" and 100 in types))

    auto_part = None
    if parts == "auto":
        incomplete = {
            owners.get(link, (None, "misc"))[1]
            for link, (kind, available) in page_inventory(source).items()
            if not available and (not children_only or kind == "child") and in_types(link, kind)
        }
        auto_part = min(incomplete, key=lambda name: part_spec(name)[0], default=None)
        parts = {auto_part} if auto_part else None
    return [
        (link, kind, priority) for link, kind, priority in eligible
        if in_types(link, kind) and (parts is None or owners.get(link, (None, "misc"))[1] in parts)
    ], auto_part


def metadata(connection):
    return dict(connection.execute("SELECT key, value FROM spider_meta"))


def part_metadata(connection, verify_digest=True):
    meta = metadata(connection)
    try:
        if int(meta["parts_version"]) != PARTS_VERSION:
            raise ValueError("Unsupported parts_version")
        part_id = meta["part_id"]
        spec = part_spec(part_id)[1]
        rows = int(meta["rows"])
        coverage = json.loads(meta["coverage"])
        if (json.loads(meta["range"]) != spec["range"] or json.loads(meta["scp_types"]) != spec["scp_types"]
                or meta["label"] != spec["label"] or int(meta["part_count"]) < 1
                or set(coverage) != {"covered", "expected"}
                or any(type(value) is not int for value in coverage.values())
                or not 0 <= rows == coverage["covered"] <= coverage["expected"]):
            raise ValueError(f"Invalid part metadata: {part_id}")
        if meta["contract_version"] != "1" or not meta["export_id"]:
            raise ValueError(f"Invalid part contract: {part_id}")
    except (KeyError, TypeError) as exc:
        raise ValueError("Invalid part metadata") from exc
    if verify_digest:
        digest = hashlib.sha256()
        count = 0
        for row in connection.execute("SELECT * FROM scp_detail ORDER BY link"):
            hash_row(digest, row)
            count += 1
        if count != rows or digest.hexdigest() != meta["content_digest"]:
            raise ValueError(f"Part row count or content digest mismatch: {part_id}")
    return {"part_id": part_id, **spec, "rows": rows, "coverage": coverage,
            "content_digest": meta["content_digest"], "part_export_id": meta["export_id"]}


def part_paths(directory):
    directory = Path(directory)
    if not directory.is_dir():
        raise ValueError(f"Part directory missing: {directory}")
    return sorted(directory.glob("detail-*.db"))


def parts_merge(directory, destination):
    if __package__:
        from .export import DETAIL_SQL, META_SQL, validate_release
    else:
        from export import DETAIL_SQL, META_SQL, validate_release

    paths = part_paths(directory)
    destination = Path(destination).resolve()
    if not paths or destination in {path.resolve() for path in paths}:
        raise ValueError("Provide part files and a separate merged database path")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as staging:
        temp = Path(staging) / "detail.db"
        with closing(sqlite3.connect(temp)) as output, output:
            output.execute(DETAIL_SQL)
            output.execute(META_SQL)
            common = None
            seen = set()
            count = 0
            for path in paths:
                with closing(readonly(path)) as source:
                    info = validate_release(source, "scp_detail", "DetailDatabase-2.json", part=True)
                    meta = metadata(source)
                    batch = {key: meta[key] for key in COMMON_META}
                    common = batch if common is None else common
                    if batch != common or int(meta["part_count"]) != len(paths) or info["part_id"] in seen:
                        raise ValueError("Part files must be unique and from one complete export")
                    seen.add(info["part_id"])
                    count += info["rows"]
                    output.executemany("INSERT INTO scp_detail VALUES (?, ?, ?, ?)",
                                       source.execute("SELECT * FROM scp_detail"))
            output.executemany("INSERT INTO spider_meta VALUES (?, ?)", common.items())
            validate_release(output, "scp_detail", "DetailDatabase-2.json")
        temp.replace(destination)
    return count
