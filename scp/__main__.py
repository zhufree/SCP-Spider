import argparse
from contextlib import closing
import json
import sqlite3
from pathlib import Path

from .db_constants import CATE_DB_NAME, DETAIL_DB_NAME, WORK_DB_NAME
from .parts import parse_parts, parse_types


def nonnegative(value):
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be nonnegative")
    return number


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m scp")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("main", "single", "detail", "offset", "test"):
        command = commands.add_parser(name)
        command.add_argument("--work", default=":memory:" if name == "test" else WORK_DB_NAME)
        if name in ("detail", "offset"):
            command.add_argument("--budget", type=nonnegative)
            command.add_argument("--parts")
            command.add_argument("--types")
    for name in ("init", "export"):
        command = commands.add_parser(name)
        command.add_argument("--work", default=WORK_DB_NAME)
        command.add_argument("--category", default=CATE_DB_NAME)
        command.add_argument("--detail", default=DETAIL_DB_NAME)
        if name == "export":
            command.add_argument("--parts-dir", type=Path)
            command.add_argument("--full-detail", action="store_true")
    plan = commands.add_parser("parts-plan")
    plan.add_argument("--work", default=WORK_DB_NAME)
    merge = commands.add_parser("parts-merge")
    merge.add_argument("--parts-dir", required=True)
    merge.add_argument("--detail", required=True)
    for name in ("release-check", "release-pack"):
        command = commands.add_parser(name)
        command.add_argument("--category", default=CATE_DB_NAME)
        command.add_argument("--parts-dir", required=name == "release-check")
        command.add_argument("--prev-manifest")
        if name == "release-pack":
            command.add_argument("--work", default=WORK_DB_NAME)
            command.add_argument("--output", required=True)
            command.add_argument("--tag")
            command.add_argument("--run-id", required=True)
            command.add_argument("--git-sha")
            command.add_argument("--steps", type=json.loads)
            command.add_argument("--work-only", action="store_true")
            command.add_argument("--chunk-size", type=nonnegative)
    verify = commands.add_parser("release-verify")
    verify.add_argument("--directory", required=True)
    verify.add_argument("--work-descriptor")
    sync = commands.add_parser("r2-sync", allow_abbrev=False)
    sync.add_argument("--directory", required=True)
    sync.add_argument("--dry-run", action="store_true")
    sync.add_argument("--allow-older", action="store_true")
    restore = commands.add_parser("work-restore")
    restore.add_argument("--work", default=WORK_DB_NAME)
    restore.add_argument("--descriptor")
    restore.add_argument("--cold-start", action="store_true")
    restore.add_argument("--category")
    restore.add_argument("--detail")
    prune = commands.add_parser("work-prune")
    prune.add_argument("--work", default=WORK_DB_NAME)
    args = parser.parse_args(argv)
    try:
        return execute(args)
    except (ValueError, OSError, sqlite3.Error, EOFError) as error:
        parser.exit(1, f"error: {error}\n")


def execute(args):
    if args.command == "init":
        from .work_schema import migrate_work

        if args.work != ":memory:" and Path(args.work).resolve() in {
            Path(args.category).resolve(), Path(args.detail).resolve(),
        }:
            raise ValueError("work and legacy databases must be distinct")
        Path(args.work).parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(args.work)) as connection:
            migrate_work(connection, args.category, args.detail)
        return 0
    if args.command == "export":
        from .export import export_release

        print(export_release(args.work, args.category, args.detail,
                             parts_dir=args.parts_dir, full_detail=args.full_detail))
        return 0
    if args.command in ("parts-plan", "parts-merge"):
        from .parts import parts_merge, parts_plan

        if args.command == "parts-plan":
            print(json.dumps(parts_plan(args.work), ensure_ascii=False, indent=2))
        else:
            print(json.dumps({"rows": parts_merge(args.parts_dir, args.detail)}))
        return 0
    if args.command == "r2-sync":
        from .r2_sync import r2_sync

        result = r2_sync(args.directory, dry_run=args.dry_run, allow_older=args.allow_older)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command in ("release-check", "release-pack", "release-verify", "work-restore", "work-prune"):
        from .release import release_check, release_pack, release_verify, work_prune, work_restore

        if args.command == "release-check":
            result = release_check(args.category, args.parts_dir, args.prev_manifest)
        elif args.command == "release-pack":
            if not args.work_only and not (args.parts_dir and args.tag and args.git_sha):
                raise ValueError("Release packing requires --parts-dir, --tag and --git-sha")
            result = release_pack(args.work, args.output, category=args.category, parts_dir=args.parts_dir,
                                  previous=args.prev_manifest, tag=args.tag, run_id=args.run_id,
                                  git_sha=args.git_sha, steps=args.steps, work_only=args.work_only,
                                  chunk_size=args.chunk_size)
        elif args.command == "release-verify":
            result = release_verify(args.directory, work_descriptor=args.work_descriptor)
        elif args.command == "work-restore":
            result = work_restore(args.work, args.descriptor, cold_start=args.cold_start,
                                  category=args.category, detail=args.detail)
        else:
            result = {"pruned": work_prune(args.work)}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 2 if args.command == "release-check" and not result["publishable"] else 0
    from .core import crawl_this_spider

    options = {key: value for key, value in vars(args).items() if key != "command"}
    if args.command in ("detail", "offset"):
        parse_parts(options["parts"])
        parse_types(options["types"])
    options["work_path"] = options.pop("work")
    return crawl_this_spider(args.command, **options)


if __name__ == "__main__":
    raise SystemExit(main())

