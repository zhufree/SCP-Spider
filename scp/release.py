"""Build and verify release assets and restore resumable crawl state."""
from contextlib import closing
import gzip
import hashlib
import io
import json
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import time
import zlib

if __package__:
    from .export import validate_release
    from .parts import PARTS_VERSION, MIN_COVERAGE, metadata, part_paths, part_spec
    from .scrapy_spider.contract import valid_subtype
    from .work_schema import SCHEMA, WORK_VERSION, migrate_work, readonly
else:
    from export import validate_release
    from parts import PARTS_VERSION, MIN_COVERAGE, metadata, part_paths, part_spec
    from scrapy_spider.contract import valid_subtype
    from work_schema import SCHEMA, WORK_VERSION, migrate_work, readonly


MANIFEST_VERSION = 1
CONTRACT_VERSION = 1
CHUNK_SIZE = 1_800_000_000
BUFFER_SIZE = 1024 * 1024
CATEGORY_LIMIT = 50_000_000
MANIFEST_LIMIT = 64 * 1024
CATEGORY_NAME = "scp_category_v2.db.gz"
DETAIL_TAG = "detail-parts"
WORK_TAG = "work-state"


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for data in iter(lambda: stream.read(BUFFER_SIZE), b""):
            digest.update(data)
    return digest.hexdigest()


def write_json(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def load_json(path):
    with Path(path).open(encoding="utf-8") as stream:
        value = json.load(stream)
    if not isinstance(value, dict):
        raise ValueError(f"Expected JSON object: {path}")
    return value


def unsigned(value):
    return type(value) is int and value >= 0


def hex_digest(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def matches(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def enough_coverage(coverage):
    return coverage["covered"] * 100 >= coverage["expected"] * MIN_COVERAGE


def require_coverage(coverage, rows):
    if (not isinstance(coverage, dict) or set(coverage) != {"covered", "expected"}
            or not all(map(unsigned, coverage.values())) or not 0 <= rows == coverage["covered"] <= coverage["expected"]):
        raise ValueError("Invalid coverage")


def validate_blob(info):
    if not unsigned(info["size"]) or not info["size"] or not hex_digest(info["sha256"]):
        raise ValueError("Invalid asset size or SHA-256")


def validate_raw(info):
    if not unsigned(info["raw_size"]) or not info["raw_size"] or not hex_digest(info["raw_sha256"]):
        raise ValueError("Invalid raw size or SHA-256")


def read_manifest(path):
    if Path(path).stat().st_size > MANIFEST_LIMIT:
        raise ValueError("Release manifest exceeds 64 KiB")
    value = load_json(path)
    try:
        keys = ("manifest_version", "contract_version", "parts_version")
        if not all(unsigned(value[key]) for key in keys) or tuple(value[key] for key in keys) != (
                MANIFEST_VERSION, CONTRACT_VERSION, PARTS_VERSION):
            raise ValueError("Unsupported manifest, contract or parts version")
        if not unsigned(value["work_version"]) or not 1 <= value["work_version"] <= WORK_VERSION:
            raise ValueError("Unsupported work_version in manifest")
        if (not matches(value["tag"], r"db-[0-9]{8}-[0-9]+")
                or (value["parent_tag"] is not None and not matches(value["parent_tag"], r"db-[0-9]{8}-[0-9]+"))
                or not matches(value["export_id"], r"[0-9a-f]{32}")
                or not matches(value["git_sha"], r"[0-9a-f]{40}")
                or value["parent_tag"] == value["tag"]):
            raise ValueError("Invalid manifest identity")
        if not all(unsigned(value[key]) for key in ("generated_at", "exported_at", "source_run_id")):
            raise ValueError("Invalid manifest timestamps or source run")
        steps = value["steps"]
        if not isinstance(steps, dict) or any(type(code) is not int or code not in (0, 2) for code in steps.values()):
            raise ValueError("Invalid step exit codes")
        counts = value["category_counts"]
        if (not isinstance(counts, dict) or not counts
                or any(key not in {str(t) for t in (*range(1, 25), 100)}
                       or not unsigned(count) or not count for key, count in counts.items())):
            raise ValueError("Invalid manifest category counts")
        assets = value["assets"]
        if not isinstance(assets, list):
            raise ValueError("Invalid manifest assets")
        categories, parts = 0, set()
        for asset in assets:
            validate_blob(asset)
            validate_raw(asset)
            if asset["kind"] == "category":
                categories += 1
                if (asset["name"], asset["release_tag"]) != (CATEGORY_NAME, value["tag"]):
                    raise ValueError("Invalid category asset identity")
                if asset["size"] > CATEGORY_LIMIT:
                    raise ValueError("Compressed category exceeds 50 MB")
            elif asset["kind"] == "part":
                part_id = asset["part_id"]
                spec = part_spec(part_id)[1]
                if (part_id in parts or any(asset[key] != field for key, field in spec.items())
                        or not unsigned(asset["rows"]) or not hex_digest(asset["content_digest"])
                        or not matches(asset["part_export_id"], r"[0-9a-f]{32}")):
                    raise ValueError(f"Invalid manifest part: {part_id}")
                require_coverage(asset["coverage"], asset["rows"])
                if (not enough_coverage(asset["coverage"]) or asset["release_tag"] != DETAIL_TAG
                        or asset["name"] != part_asset_name(asset) or asset["size"] > CHUNK_SIZE):
                    raise ValueError(f"Invalid part asset identity or coverage: {part_id}")
                parts.add(part_id)
            else:
                raise ValueError("Unknown asset kind")
        if categories != 1:
            raise ValueError("Expected one category asset")
    except (KeyError, TypeError) as exc:
        raise ValueError("Invalid release manifest") from exc
    return value


def category_info(connection):
    validate_release(connection, "scps", "ScpDatabase-2.json")
    meta = metadata(connection)
    if (meta.get("contract_version") != str(CONTRACT_VERSION)
            or not matches(meta.get("export_id"), r"[0-9a-f]{32}")
            or not all(matches(meta.get(key), r"[0-9]+") for key in ("exported_at", "source_run_id"))):
        raise ValueError("Invalid category metadata")
    if any(not valid_subtype(scp_type, subtype) for scp_type, subtype in connection.execute(
            "SELECT DISTINCT scp_type, coalesce(sub_scp_type, char(0)) FROM scps")):
        raise ValueError("Invalid category type or subtype")
    # Read the auxiliary contract too: Android relies on these column names.
    for table, columns in {
        "scp_page": ("link", "rating", "object_class", "snippet", "tags", "updated_at"),
        "scp_tag": ("link", "tag"), "spider_meta": ("key", "value"),
    }.items():
        if tuple(row[1] for row in connection.execute(f"PRAGMA table_info({table})")) != columns:
            raise ValueError(f"Unexpected release columns: {table}")
    counts = dict(connection.execute("SELECT CAST(scp_type AS TEXT), count(*) FROM scps GROUP BY scp_type"))
    return meta, counts


def inspect_export(category, parts_dir):
    with closing(readonly(category)) as connection:
        meta, counts = category_info(connection)
    parts, links = {}, set()
    paths = part_paths(parts_dir)
    if not paths:
        raise ValueError("No part files in export")
    for path in paths:
        with closing(readonly(path)) as connection:
            part = validate_release(connection, "scp_detail", "DetailDatabase-2.json", part=True)
            part_meta = metadata(connection)
            part_id = part["part_id"]
            if (path.name != f"detail-{part_id}.db" or part_id in parts
                    or any(part_meta.get(key) != meta[key]
                           for key in ("contract_version", "export_id", "exported_at", "source_run_id"))
                    or int(part_meta["part_count"]) != len(paths)):
                raise ValueError(f"Inconsistent part export: {path.name}")
            for (link,) in connection.execute("SELECT link FROM scp_detail"):
                if link in links:
                    raise ValueError(f"Duplicate detail link across parts: {link}")
                links.add(link)
        parts[part_id] = part
    return meta, counts, parts


def check_export(counts, parts, previous):
    drops = {}
    for key, before in (previous or {}).get("category_counts", {}).items():
        after = counts.get(key, 0)
        if after * 100 <= before * 95:
            drops[key] = {"previous": before, "current": after}
    return {
        "publishable": bool(counts) and not drops,
        "category_counts": counts,
        "category_drops": drops,
        "withheld_parts": {key: part["coverage"] for key, part in parts.items()
                           if not enough_coverage(part["coverage"])},
    }


def release_check(category, parts_dir, previous=None):
    _, counts, parts = inspect_export(category, parts_dir)
    return check_export(counts, parts, read_manifest(previous) if previous else None)


def raw_info(path):
    return {"raw_size": path.stat().st_size, "raw_sha256": sha256(path)}


def blob_info(path):
    return {"name": path.name, "size": path.stat().st_size, "sha256": sha256(path)}


def compress(raw, target):
    with raw.open("rb") as source, target.open("wb") as stream:
        with gzip.GzipFile(filename="", fileobj=stream, mode="wb", mtime=0, compresslevel=6) as output:
            shutil.copyfileobj(source, output, BUFFER_SIZE)


def part_asset_name(part):
    return f"detail-{part['part_id']}-{part['content_digest'][:12]}.db.gz"


def pack_asset(raw, target):
    compress(raw, target)
    if target.stat().st_size > CHUNK_SIZE:
        raise ValueError(f"Download asset exceeds size limit: {target.name}")
    return {**blob_info(target), **raw_info(raw)}


def current_work_version(source):
    version, = source.execute("PRAGMA user_version").fetchone()
    if not 1 <= version <= WORK_VERSION:
        raise ValueError(f"Unsupported work database version: {version}")
    return version


def check_work_integrity(source):
    if source.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("Work database failed integrity_check")


def check_work_schema(source):
    # A text-only integrity check also passes on unrelated SQLite databases.
    with closing(sqlite3.connect(":memory:")) as expected:
        for statement in SCHEMA:
            expected.execute(statement)
        tables = expected.execute("SELECT name FROM sqlite_master WHERE type='table'")
        for (table,) in tables:
            required = {row[1] for row in expected.execute(f"PRAGMA table_info({table})")}
            actual = {row[1] for row in source.execute(f"PRAGMA table_info({table})")}
            if not required <= actual:
                raise ValueError(f"Invalid work database schema: {table}")


def complete_run_id(source):
    if source.execute("SELECT 1 FROM crawl_run WHERE finished_at IS NULL LIMIT 1").fetchone():
        raise ValueError("Work database contains an unfinished crawl_run")
    latest = source.execute("SELECT id, status FROM crawl_run ORDER BY id DESC LIMIT 1").fetchone()
    if latest and latest[1] not in ("ok", "partial"):
        raise ValueError("Latest crawl_run failed")
    return latest[0] if latest else 0


def split_blob(path, chunk_size):
    if path.stat().st_size <= chunk_size:
        return [blob_info(path)]
    result = []
    with path.open("rb") as source:
        while source.tell() < path.stat().st_size:
            piece = path.with_name(f"{path.name}.{len(result):03d}")
            remaining = chunk_size
            with piece.open("wb") as output:
                while remaining and (data := source.read(min(remaining, BUFFER_SIZE))):
                    output.write(data)
                    remaining -= len(data)
            result.append(blob_info(piece))
    path.unlink()
    return result


def pack_work(work, directory, run_id, chunk_size, stamp, expected_run):
    snapshot = directory / "snapshot.db"
    with closing(readonly(work)) as source:
        source.execute("VACUUM INTO ?", (str(snapshot),))
    with closing(readonly(snapshot)) as source:
        if current_work_version(source) != WORK_VERSION:
            raise ValueError("Migrate the work database before packing")
        check_work_integrity(source)
        check_work_schema(source)
        source_run_id = complete_run_id(source)
        if expected_run is not None and source_run_id != expected_run:
            raise ValueError("Work snapshot and release export use different source_run_id")
    target = directory / f"scp_work-{run_id}.db.gz"
    compress(snapshot, target)
    descriptor = {
        "manifest_version": MANIFEST_VERSION, "release_tag": WORK_TAG, "run_id": run_id,
        "generated_at": stamp, "work_version": WORK_VERSION, "source_run_id": source_run_id,
        **raw_info(snapshot), "segments": split_blob(target, chunk_size),
    }
    snapshot.unlink()
    write_json(directory / f"work-state-{run_id}.json", descriptor)
    return descriptor


def release_pack(work, output, *, category=None, parts_dir=None, previous=None, tag=None, run_id,
                 git_sha=None, steps=None, work_only=False, chunk_size=None, now=None, find_reusable=None):
    if not matches(run_id, r"[0-9]+(?:-[0-9]+)?"):
        raise ValueError("Invalid workflow run ID")
    chunk_size = CHUNK_SIZE if chunk_size is None else chunk_size
    if not 0 < chunk_size <= CHUNK_SIZE:
        raise ValueError("Invalid work chunk size")
    output = Path(output).resolve()
    if output.exists():
        raise ValueError(f"Pack directory already exists: {output}")
    stamp = int(time.time()) if now is None else now
    previous = read_manifest(previous) if previous else None
    if not work_only:
        meta, counts, parts = inspect_export(category, parts_dir)
        check = check_export(counts, parts, previous)
        if not check["publishable"]:
            raise ValueError(f"Category release blocked: {check}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temporary:
        staging = Path(temporary)
        descriptor = pack_work(work, staging, run_id, chunk_size, stamp,
                               None if work_only else int(meta["source_run_id"]))
        reused = []
        if not work_only:
            prior_parts = {asset["part_id"]: asset for asset in (previous or {}).get("assets", [])
                           if asset["kind"] == "part"}
            assets = [{"kind": "category", "release_tag": tag,
                       **pack_asset(Path(category), staging / CATEGORY_NAME)}]
            for part_id, part in sorted(parts.items(), key=lambda item: part_spec(item[0])[0]):
                old = prior_parts.get(part_id)
                if not enough_coverage(part["coverage"]):
                    continue
                name = part_asset_name(part)
                if (not old or old["name"] != name) and find_reusable:
                    old = find_reusable(name) or old
                if old and old["content_digest"] == part["content_digest"]:
                    assets.append(old)
                    reused.append(old["name"])
                    continue
                if old and old["name"] == name:
                    raise ValueError(f"Part SHA-256 prefix collision: {name}")
                assets.append({"kind": "part", "release_tag": DETAIL_TAG, **part,
                               **pack_asset(Path(parts_dir) / f"detail-{part_id}.db", staging / name)})
            manifest = {
                "manifest_version": MANIFEST_VERSION, "tag": tag,
                "export_id": meta["export_id"], "contract_version": CONTRACT_VERSION,
                "parts_version": PARTS_VERSION, "exported_at": int(meta["exported_at"]), "generated_at": stamp,
                "source_run_id": int(meta["source_run_id"]), "work_version": WORK_VERSION, "git_sha": git_sha,
                "parent_tag": previous["tag"] if previous else None, "steps": steps or {},
                "category_counts": counts, "assets": assets,
            }
            write_json(staging / "manifest.json", manifest)
            read_manifest(staging / "manifest.json")
            (staging / "SHA256SUMS").write_text(sums(assets), encoding="ascii")
        staging.rename(output)
    return {"work_state": f"work-state-{run_id}.json", "reused": reused,
            "work_raw_sha256": descriptor["raw_sha256"]}


def sums(assets):
    return "".join(f"{asset['sha256']}  {asset['name']}\n" for asset in assets)


def read_work_descriptor(path):
    value = load_json(path)
    try:
        run_id = value["run_id"]
        if (not unsigned(value["manifest_version"]) or value["manifest_version"] != MANIFEST_VERSION
                or value["release_tag"] != WORK_TAG
                or not matches(run_id, r"[0-9]+(?:-[0-9]+)?") or not unsigned(value["source_run_id"])
                or not unsigned(value["generated_at"])):
            raise ValueError("Invalid work descriptor identity")
        if not unsigned(value["work_version"]) or not 1 <= value["work_version"] <= WORK_VERSION:
            raise ValueError("Unsupported work_version in work descriptor")
        validate_raw(value)
        pieces = value["segments"]
        if not isinstance(pieces, list) or not pieces:
            raise ValueError("Expected work archive segments")
        for index, piece in enumerate(pieces):
            validate_blob(piece)
            name = f"scp_work-{run_id}.db.gz" + (f".{index:03d}" if len(pieces) > 1 else "")
            if piece["name"] != name or piece["size"] > CHUNK_SIZE:
                raise ValueError("Invalid work archive segment")
    except (KeyError, TypeError) as exc:
        raise ValueError("Invalid work descriptor") from exc
    return value


def verify_blob(path, info):
    if not path.is_file() or path.stat().st_size != info["size"] or sha256(path) != info["sha256"]:
        raise ValueError(f"Asset size or SHA-256 mismatch: {path.name}")


class SegmentStream(io.RawIOBase):
    """Expose a split gzip as a sequential binary stream without reassembling it on disk."""

    def __init__(self, paths):
        super().__init__()
        self.paths = iter(paths)
        self.stream = None

    def readable(self):
        return True

    def readinto(self, buffer):
        while True:
            if self.stream is None:
                path = next(self.paths, None)
                if path is None:
                    return 0
                self.stream = path.open("rb")
            count = self.stream.readinto(buffer)
            if count:
                return count
            self.stream.close()
            self.stream = None

    def close(self):
        if self.stream is not None:
            self.stream.close()
        super().close()


def unpack(paths, raw, expected=None):
    digest = hashlib.sha256()
    size = 0
    limit = expected["raw_size"] if expected else 2_000_000_000
    try:
        with io.BufferedReader(SegmentStream(paths)) as stream, gzip.GzipFile(fileobj=stream) as source:
            with raw.open("wb") as target:
                for data in iter(lambda: source.read(BUFFER_SIZE), b""):
                    size += len(data)
                    if size > limit:
                        raise ValueError("Uncompressed asset exceeds its size limit")
                    target.write(data)
                    digest.update(data)
    except zlib.error as error:
        raise ValueError(f"Invalid compressed stream: {error}") from error
    info = {"raw_size": size, "raw_sha256": digest.hexdigest()}
    if expected and any(expected[key] != value for key, value in info.items()):
        raise ValueError("Uncompressed asset size or SHA-256 mismatch")
    return info


def reusable_part(path):
    """Inspect a content-addressed file already uploaded by an earlier attempt."""
    path = Path(path)
    with tempfile.TemporaryDirectory(dir=path.parent) as temporary:
        raw = Path(temporary) / "part.db"
        raw_meta = unpack([path], raw)
        with closing(readonly(raw)) as source:
            part = validate_release(source, "scp_detail", "DetailDatabase-2.json", part=True)
    if path.name != part_asset_name(part) or not enough_coverage(part["coverage"]):
        raise ValueError(f"Invalid reusable part: {path.name}")
    return {"kind": "part", "release_tag": DETAIL_TAG, **part, **raw_meta, **blob_info(path)}


def validate_work_archive(path, raw, *, destination=None):
    descriptor = read_work_descriptor(path)
    paths = []
    for piece in descriptor["segments"]:
        asset = Path(path).parent / piece["name"]
        if destination == asset.resolve():
            raise ValueError("Work restore destination must be separate from archive segments")
        verify_blob(asset, piece)
        paths.append(asset)
    unpack(paths, raw, descriptor)
    with closing(readonly(raw)) as source:
        if current_work_version(source) != descriptor["work_version"]:
            raise ValueError("Work database version does not match descriptor")
        check_work_integrity(source)
        if descriptor["work_version"] == WORK_VERSION:
            check_work_schema(source)
        if complete_run_id(source) != descriptor["source_run_id"]:
            raise ValueError("Work database source_run_id does not match descriptor")
    return descriptor


def release_verify(directory, *, reuse_dir=None, work_descriptor=None):
    directory = Path(directory)
    release_path = directory / "manifest.json"
    result = {}
    with tempfile.TemporaryDirectory(dir=directory) as temporary:
        raw = Path(temporary) / "uncompressed.db"
        if release_path.exists():
            manifest = read_manifest(release_path)
            if (directory / "SHA256SUMS").read_text(encoding="ascii") != sums(manifest["assets"]):
                raise ValueError("SHA256SUMS does not match release manifest")
            for asset in manifest["assets"]:
                path = directory / asset["name"]
                if not path.exists() and reuse_dir and asset["kind"] == "part":
                    path = Path(reuse_dir) / asset["name"]
                verify_blob(path, asset)
                unpack([path], raw, asset)
                with closing(readonly(raw)) as source:
                    if asset["kind"] == "category":
                        meta, counts = category_info(source)
                        keys = ("export_id", "exported_at", "contract_version", "source_run_id")
                        if counts != manifest["category_counts"] or any(
                                meta[key] != str(manifest[key]) for key in keys):
                            raise ValueError("Category metadata or counts mismatch")
                    else:
                        part = validate_release(source, "scp_detail", "DetailDatabase-2.json", part=True)
                        if any(asset[key] != value for key, value in part.items()):
                            raise ValueError(f"Part metadata mismatch: {asset['name']}")
                raw.unlink()
            result.update(tag=manifest["tag"], assets=len(manifest["assets"]))
        if work_descriptor is None:
            descriptors = list(directory.glob("work-state-*.json"))
            if len(descriptors) > 1:
                raise ValueError("Select a work descriptor explicitly")
            work_descriptor = descriptors[0] if descriptors else None
        if work_descriptor:
            work = validate_work_archive(work_descriptor, raw)
            if release_path.exists() and any(manifest[key] != work[key] for key in ("work_version", "source_run_id")):
                raise ValueError("Inconsistent work snapshot and release manifest")
            result.update(work_raw_sha256=work["raw_sha256"], segments=len(work["segments"]))
        if not result:
            raise ValueError("No release manifest or work descriptor found")
    return result


def work_restore(work, descriptor=None, *, cold_start=False, category=None, detail=None):
    work = Path(work).resolve()
    if not descriptor and not cold_start:
        raise ValueError("No work snapshot selected; cold start requires --cold-start")
    if not descriptor and work.exists():
        raise ValueError("Cold start requires a new work path")
    if work in {Path(path).resolve() for path in (descriptor, category, detail) if path is not None}:
        raise ValueError("Work restore destination must be separate from inputs")
    work.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=work.parent) as temporary:
        raw = Path(temporary) / "restore.db"
        archived = validate_work_archive(descriptor, raw, destination=work) if descriptor else None
        with closing(sqlite3.connect(raw)) as source:
            migrate_work(source, category, detail)
            check_work_schema(source)
            check_work_integrity(source)
        if any(Path(f"{work}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal")):
            raise ValueError("Work destination has SQLite sidecars; stop crawling and checkpoint first")
        raw.replace(work)
    return {"work": str(work), "sha256": sha256(work), "work_version": WORK_VERSION,
            "archive_raw_sha256": archived["raw_sha256"] if archived else None}


def work_prune(work):
    with closing(sqlite3.connect(Path(work).resolve().as_uri() + "?mode=rw", uri=True)) as connection:
        if current_work_version(connection) != WORK_VERSION:
            raise ValueError("Migrate the work database before pruning")
        with connection:
            count = connection.execute("""UPDATE crawl_run SET stats_json=NULL
                WHERE stats_json IS NOT NULL AND id IN (
                    SELECT id FROM crawl_run ORDER BY id DESC LIMIT -1 OFFSET 200)""").rowcount
        connection.execute("VACUUM")
    return count
