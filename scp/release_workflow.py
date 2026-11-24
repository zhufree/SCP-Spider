"""Manual Actions release orchestration. Local release commands stay offline."""
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile

if __package__:
    from .export import export_release
    from .parts import parse_parts
    from .release import (CATEGORY_NAME, DETAIL_TAG, WORK_TAG, blob_info, read_manifest, read_work_descriptor,
                          release_check, release_pack, release_verify, reusable_part, verify_blob, work_restore)
    from .work_schema import readonly
else:
    from export import export_release
    from parts import parse_parts
    from release import (CATEGORY_NAME, DETAIL_TAG, WORK_TAG, blob_info, read_manifest, read_work_descriptor,
                         release_check, release_pack, release_verify, reusable_part, verify_blob, work_restore)
    from work_schema import readonly


DB_TAG = re.compile(r"db-[0-9]{8}-[0-9]+")
WORK_DESCRIPTOR = re.compile(r"work-state-([0-9]+(?:-[0-9]+)?)\.json")
WORK_BLOB = re.compile(r"scp_work-([0-9]+(?:-[0-9]+)?)\.db\.gz(?:\.[0-9]{3,})?")
PART_BLOB = re.compile(r"detail-[a-z0-9-]+-[0-9a-f]{12}\.db\.gz")
NOTES = ("数据来源：[SCP 基金会中文维基](https://scp-wiki-cn.wikidot.com/)。"
         "站点内容按 [CC BY-SA 3.0](https://creativecommons.org/licenses/by-sa/3.0/) 分发。")


def bool_input(inputs, name, default):
    value = inputs.get(name, default)
    if value in (True, "true"):
        return True
    if value in (False, "false"):
        return False
    raise ValueError(f"Invalid boolean input: {name}")


def workflow_inputs(inputs):
    value = inputs.get("budget", "50")
    if not re.fullmatch(r"[0-9]+", str(value)) or not 0 <= int(value) <= 2000:
        raise ValueError("Workflow budget must be between 0 and 2000")
    parts = inputs.get("parts", "auto")
    parse_parts(parts)
    publish = inputs.get("publish", "draft")
    if publish not in {"draft", "release", "none"}:
        raise ValueError("Invalid publish mode")
    return {
        "budget": int(value), "parts": parts, "publish": publish,
        "run_main": bool_input(inputs, "run_main", True),
        "run_offset": bool_input(inputs, "run_offset", False),
        "cold_start": bool_input(inputs, "cold_start", False),
    }


def crawl_result(exit_code, run, spider):
    if not run or run[0] != spider or run[2] is None:
        raise ValueError(f"{spider} did not record a completed run (exit {exit_code})")
    expected = {0: {"ok"}, 2: {"partial"}, 124: {"ok", "partial"}}
    if run[1] not in expected.get(exit_code, set()):
        raise ValueError(f"{spider} failed (exit {exit_code}, work status {run[1]})")
    return 2 if exit_code == 124 else exit_code


def run_crawl(work, spider, duration, *args):
    with closing(readonly(work)) as source:
        before, = source.execute("SELECT coalesce(max(id), 0) FROM crawl_run").fetchone()
    command = ["timeout", "--signal=INT", "--kill-after=5m", duration,
               sys.executable, "-m", "scp", spider, "--work", str(work), *args]
    process = subprocess.run(command, check=False)
    with closing(readonly(work)) as source:
        runs = source.execute("SELECT spider, status, finished_at FROM crawl_run WHERE id > ?", (before,)).fetchall()
    return crawl_result(process.returncode, runs[0] if len(runs) == 1 else None, spider)


def publish_decision(mode, expected_parent, latest):
    if mode != "none" and expected_parent != latest:
        return "draft", True
    return mode, False


def work_ids(assets):
    descriptors = [asset for asset in assets if WORK_DESCRIPTOR.fullmatch(asset["name"])]
    return [WORK_DESCRIPTOR.fullmatch(asset["name"])[1] for asset in sorted(
        descriptors, key=lambda asset: (asset["created_at"], asset["id"]), reverse=True)]


def release_retention(releases, latest):
    public = [release for release in releases if (DB_TAG.fullmatch(release["tag_name"])
              and not release["draft"] and not release["prerelease"])]
    if latest not in {release["tag_name"] for release in public}:
        raise ValueError("Latest release missing from retention inventory")
    public.sort(key=lambda release: (release["tag_name"] == latest, release["published_at"], release["id"]),
                reverse=True)
    drafts = [release["tag_name"] for release in releases if DB_TAG.fullmatch(release["tag_name"])
              and release["draft"]]
    return [release["tag_name"] for release in public[:5]] + drafts, public[5:]


class GitHub:
    def __init__(self, repository, target):
        self.endpoint = f"repos/{repository}/releases"
        self.target = target

    def release(self, key):
        result = subprocess.run(["gh", "api", f"{self.endpoint}/{key}"], capture_output=True, text=True)
        if not result.returncode:
            return json.loads(result.stdout)
        if "HTTP 404" in result.stderr:
            return None
        raise ValueError(f"GitHub release lookup failed: {result.stderr.strip()}")

    def pages(self, endpoint):
        return [item for page in json.loads(capture("api", "--paginate", "--slurp", endpoint)) for item in page]

    def lookup(self, tag):
        return self.release(f"tags/{tag}")

    def latest(self):
        release = self.release("latest")
        return release["tag_name"] if release else None

    def assets(self, release):
        return {asset["name"]: asset for asset in self.pages(f"{self.endpoint}/{release['id']}/assets")}

    def download(self, tag, name, directory):
        directory.mkdir(parents=True, exist_ok=True)
        run("release", "download", tag, "--pattern", name, "--dir", str(directory))
        return directory / name

    def rolling(self, tag):
        release = self.lookup(tag)
        if release is None:
            run("release", "create", tag, "--target", self.target, "--prerelease", "--latest=false",
                "--title", tag, "--notes", NOTES)
            release = self.lookup(tag)
        if not release or release["draft"] or not release["prerelease"]:
            raise ValueError(f"{tag} must be a published prerelease")
        return release

    def upload(self, release, paths):
        if not paths:
            return
        tag = release["tag_name"]
        run("release", "upload", tag, *(str(path) for path in paths))
        self.verify_remote(release, paths)

    def verify_remote(self, release, paths):
        assets = self.assets(release)
        with tempfile.TemporaryDirectory() as temporary:
            for path in paths:
                asset = assets.get(path.name)
                if not asset:
                    raise ValueError(f"GitHub did not confirm upload: {path.name}")
                verify_remote_blob(asset, blob_info(path),
                                   lambda: self.download(release["tag_name"], path.name, Path(temporary)))

    def delete_asset(self, asset):
        run("api", "--method", "DELETE", f"{self.endpoint}/assets/{asset['id']}")


def verify_remote_blob(asset, local, download):
    if asset["state"] != "uploaded" or asset["size"] != local["size"]:
        raise ValueError(f"GitHub asset size or state mismatch: {local['name']}")
    if asset.get("digest"):
        if asset["digest"] != f"sha256:{local['sha256']}":
            raise ValueError(f"GitHub asset SHA-256 mismatch: {local['name']}")
    else:
        verify_blob(download(), local)


def capture(*arguments):
    return subprocess.check_output(["gh", *arguments], text=True)


def run(*arguments):
    subprocess.run(["gh", *arguments], check=True)


def restore_latest(hub, work, previous, *, cold_start, category, detail):
    release = hub.lookup(WORK_TAG)
    assets = hub.assets(release) if release else {}
    ids = work_ids(assets.values())
    if not ids:
        if assets:
            raise ValueError("work-state has assets but no completed snapshot descriptor")
        return work_restore(work, cold_start=cold_start, category=category, detail=detail)
    descriptor = hub.download(WORK_TAG, f"work-state-{ids[0]}.json", previous)
    state = read_work_descriptor(descriptor)
    if state["run_id"] != ids[0]:
        raise ValueError("Work snapshot descriptor filename and run_id differ")
    for piece in state["segments"]:
        hub.download(WORK_TAG, piece["name"], previous)
    return work_restore(work, descriptor)


def save_work(hub, output, work_descriptor):
    release = hub.rolling(WORK_TAG)
    descriptor = output / work_descriptor
    state = read_work_descriptor(descriptor)
    hub.upload(release, [output / piece["name"] for piece in state["segments"]])
    # The descriptor is the completion marker. Upload it after verifying the segments.
    hub.upload(release, [descriptor])
    return release


def prune_work(hub, release):
    assets = hub.assets(release)
    keep = set(work_ids(assets.values())[:2])
    if len(keep) < 2:
        return
    # Drop old completion markers first so an interrupted cleanup never advertises a partial state.
    for pattern in (WORK_DESCRIPTOR, WORK_BLOB):
        for name, asset in assets.items():
            match = pattern.fullmatch(name)
            if match and match[1] not in keep:
                hub.delete_asset(asset)


def publish_release(hub, manifest, output, mode):
    tag = manifest["tag"]
    publication = [output / name for name in ("manifest.json", CATEGORY_NAME, "SHA256SUMS")]
    # Stage and verify the normal release as a draft before making it public.
    run("release", "create", tag, *(str(path) for path in publication), "--target", hub.target,
        "--draft", "--latest=false", "--title", tag, "--notes", NOTES)
    # The REST tag lookup only returns published releases. List to find the draft by ID.
    draft = next((release for release in hub.pages(hub.endpoint)
                  if release["tag_name"] == tag and release["draft"]), None)
    if draft is None:
        raise ValueError(f"GitHub did not confirm draft release: {tag}")
    hub.verify_remote(draft, publication)
    mode, conflict = publish_decision(mode, manifest["parent_tag"], hub.latest())
    if conflict:
        raise ValueError("Latest changed since export; verified draft retained")
    if mode == "release":
        run("release", "edit", tag, "--draft=false", "--latest")


def prune_releases(hub, latest, directory):
    if hub.latest() != latest:
        raise ValueError("Latest changed before retention cleanup")
    keep, remove = release_retention(hub.pages(hub.endpoint), latest)
    referenced = set()
    for tag in keep:
        manifest = read_manifest(hub.download(tag, "manifest.json", directory / tag))
        if manifest["tag"] != tag:
            raise ValueError("Retention manifest tag mismatch")
        referenced.update(asset["name"] for asset in manifest["assets"] if asset["kind"] == "part")
    if hub.latest() != latest:
        raise ValueError("Latest changed while collecting retention references")
    for release in remove:
        run("release", "delete", release["tag_name"], "--yes", "--cleanup-tag")
    detail = hub.lookup(DETAIL_TAG)
    if detail:
        for name, asset in hub.assets(detail).items():
            if PART_BLOB.fullmatch(name) and name not in referenced:
                hub.delete_asset(asset)


def summarize(event, value):
    line = f"{event} {json.dumps(value, ensure_ascii=False)}"
    print(line, flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as report:
            report.write(f"- {line}\n")


def workflow(inputs, hub, directory, run_number, run_id):
    directory.mkdir(parents=True, exist_ok=True)
    previous, output, parts = (directory / name for name in ("prev", "packed", "parts"))
    work, category = directory / "work.db", directory / "category.db"
    root = Path(__file__).resolve().parents[1]
    restored = restore_latest(hub, work, previous / "work", cold_start=inputs["cold_start"],
                              category=root / "data/scp_category_v2.db", detail=root / "data/scp_detail_v2.db")
    summarize("Restored work state", restored)
    steps = {"work-restore": 0}
    if inputs["run_main"]:
        steps["main"] = run_crawl(work, "main", "30m")
        summarize("main exit code", steps["main"])
    steps["detail"] = run_crawl(work, "detail", "240m", "--budget", str(inputs["budget"]),
                               "--parts", inputs["parts"])
    summarize("detail exit code", steps["detail"])
    if inputs["run_offset"]:
        steps["offset"] = run_crawl(work, "offset", "20m", "--budget", "100", "--parts", inputs["parts"])
        summarize("offset exit code", steps["offset"])

    mode = inputs["publish"]
    prior_manifest = None
    if mode != "none":
        if parent := hub.latest():
            if not DB_TAG.fullmatch(parent):
                raise ValueError(f"Latest release has an unexpected tag: {parent}")
            prior_manifest = hub.download(parent, "manifest.json", previous)
            if read_manifest(prior_manifest)["tag"] != parent:
                raise ValueError("Latest manifest tag mismatch")
        export_release(work, category, directory / "full.db", parts_dir=parts)
        steps["export"] = 0
        check = release_check(category, parts, prior_manifest)
        summarize("Release check", check)
        steps["release-check"] = 0 if check["publishable"] else 2
        if not check["publishable"]:
            mode = "none"

    reuse = previous / "parts"
    detail_release = hub.lookup(DETAIL_TAG) if mode != "none" else None
    existing = hub.assets(detail_release) if detail_release else {}

    def find_reusable(name):
        if name in existing:
            return reusable_part(hub.download(DETAIL_TAG, name, reuse))
        return None

    tag = f"db-{datetime.now(timezone.utc):%Y%m%d}-{run_number}"
    pack = release_pack(work, output, category=category, parts_dir=parts, previous=prior_manifest,
                        tag=tag, run_id=run_id, git_sha=hub.target, steps=steps,
                        work_only=mode == "none", find_reusable=find_reusable)
    for name in pack["reused"]:
        if not (reuse / name).is_file():
            hub.download(DETAIL_TAG, name, reuse)
    summarize("Release verification", release_verify(output, reuse_dir=reuse))
    work_release = save_work(hub, output, pack["work_state"])
    if mode != "none":
        manifest = read_manifest(output / "manifest.json")
        changed = [output / asset["name"] for asset in manifest["assets"]
                   if asset["kind"] == "part" and asset["name"] not in pack["reused"]]
        if changed:
            hub.upload(hub.rolling(DETAIL_TAG), changed)
        publish_release(hub, manifest, output, mode)
        summarize("App release", {"tag": tag, "mode": mode, "reused": pack["reused"]})
        if mode == "release":
            prune_releases(hub, tag, previous / "retention")
    prune_work(hub, work_release)


def main():
    try:
        inputs = workflow_inputs(json.loads(os.environ["WORKFLOW_INPUTS"]))
        hub = GitHub(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_SHA"])
        directory = Path(os.environ["RUNNER_TEMP"]) / "scp-release"
        run_id = f"{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"
        workflow(inputs, hub, directory, os.environ["GITHUB_RUN_NUMBER"], run_id)
    except (ValueError, OSError, sqlite3.Error, EOFError, subprocess.CalledProcessError) as error:
        summarize("Release workflow failed", str(error))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
