from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, call, patch

from export import export_release
from parts_test import add_entry
from release import (blob_info, check_export, compress, load_json, raw_info, read_manifest, release_pack,
                     release_verify, sha256, work_restore, write_json)
from release_workflow import (GitHub, crawl_result, prune_releases, prune_work, publish_decision, publish_release,
                              restore_latest, verify_remote_blob, workflow, workflow_inputs, work_ids)
from work_schema import WORK_VERSION, migrate_work


ROOT = Path(__file__).resolve().parents[1]


class ReleaseTest(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.work = self.base / "work.db"
        self.category = self.base / "category.db"
        self.parts = self.base / "parts"
        self.pack = self.base / "pack"
        with closing(sqlite3.connect(self.work)) as source, source:
            migrate_work(source, now=0)
            for number in range(20):
                add_entry(source, f"/scp-{number:03d}", 1, body=f"<div>第 {number} 条</div>")
            add_entry(source, "/scp-cn-001", 2)
        self.export()

    def export(self):
        return export_release(self.work, self.category, self.base / "detail.db", parts_dir=self.parts)

    def cli(self, *args, code=0):
        process = subprocess.run([sys.executable, "-m", "scp", *map(str, args)],
                                 cwd=ROOT, check=False, capture_output=True, text=True)
        self.assertEqual(process.returncode, code, process.stdout + process.stderr)
        return (json.loads(process.stdout) if code in (0, 2) else process.stderr)

    def pack_release(self, **options):
        return release_pack(self.work, options.pop("output", self.pack),
                            category=self.category, parts_dir=self.parts, tag=options.pop("tag", "db-20261124-1"),
                            run_id=options.pop("run_id", "100-1"), git_sha="a" * 40, **options)

    def test_cli_round_trip_split_snapshot_and_partial_coverage(self):
        plan = self.cli("parts-plan", "--work", self.work)
        self.assertEqual([part["rows"] for part in plan["parts"]], [20, 0, 0, 0, 0])
        check = self.cli("release-check", "--category", self.category, "--parts-dir", self.parts)
        self.assertEqual(check["withheld_parts"], {"scp-cn": {"covered": 0, "expected": 1}})
        result = self.cli("release-pack", "--work", self.work, "--category", self.category,
                          "--parts-dir", self.parts, "--output", self.pack, "--run-id", 100,
                          "--git-sha", "a" * 40, "--tag", "db-20261124-1", "--chunk-size", 500,
                          "--steps", '{"detail": 2}')
        descriptor = self.pack / result["work_state"]
        result = self.cli("release-verify", "--directory", self.pack)
        self.assertEqual(result["assets"], 5)
        self.assertGreater(result["segments"], 1)
        restored = self.base / "restored.db"
        actual = self.cli("work-restore", "--work", restored, "--descriptor", descriptor)
        self.assertEqual(actual["sha256"], result["work_raw_sha256"])
        self.assertEqual(sha256(restored), load_json(descriptor)["raw_sha256"])
        manifest = read_manifest(self.pack / "manifest.json")
        self.assertEqual(manifest["steps"], {"detail": 2})
        self.assertEqual(manifest["parts_version"], 2)
        self.assertEqual([asset["part_id"] for asset in manifest["assets"] if asset["kind"] == "part"],
                         ["scp-en", "tales-cn", "creative", "library"])
        self.assertFalse(list(self.pack.glob("detail-scp-cn-*.db.gz")))
        self.assertEqual(self.cli("parts-merge", "--parts-dir", self.parts,
                                  "--detail", self.base / "merged.db"), {"rows": 20})

    def test_unchanged_parts_are_packed_in_each_release(self):
        with closing(sqlite3.connect(self.work)) as source, source:
            add_entry(source, "/scp-cn-001", 2, body="<div>正文</div>")
        self.export()
        self.pack_release()
        previous = self.pack / "manifest.json"
        old_parts = [asset for asset in read_manifest(previous)["assets"] if asset["kind"] == "part"]
        self.assertEqual(len(old_parts), 5)
        self.export()
        new = self.base / "next"
        self.pack_release(output=new, previous=previous, tag="db-20261124-2", run_id="101")
        manifest = read_manifest(new / "manifest.json")
        self.assertEqual(manifest["parent_tag"], "db-20261124-1")
        self.assertEqual({asset["release_tag"] for asset in manifest["assets"]}, {manifest["tag"]})
        new_parts = [asset for asset in manifest["assets"] if asset["kind"] == "part"]
        self.assertEqual([asset["name"] for asset in new_parts], [asset["name"] for asset in old_parts])
        for old, current in zip(old_parts, new_parts):
            self.assertEqual(current["content_digest"], old["content_digest"])
            self.assertEqual(current["part_export_id"], manifest["export_id"])
            self.assertNotEqual(current["sha256"], old["sha256"])
        self.assertEqual(release_verify(new)["assets"], 6)
        (new / new_parts[-1]["name"]).unlink()
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            release_verify(new)

    def test_drop_guard_is_per_type_and_five_percent_exact(self):
        self.pack_release()
        previous = self.pack / "manifest.json"
        legacy = load_json(previous)
        for asset in legacy["assets"]:
            if asset["kind"] == "part":
                asset["release_tag"] = "detail-parts"
        write_json(previous, legacy)
        with self.assertRaisesRegex(ValueError, "Asset release_tag differs"):
            read_manifest(previous)
        with closing(sqlite3.connect(self.work)) as source, source:
            source.execute("UPDATE catalog_entry SET removed_at=1 WHERE link='/scp-001'")
        self.export()
        args = ("release-check", "--category", self.category, "--parts-dir", self.parts, "--prev-manifest", previous)
        self.assertEqual(self.cli(*args, code=2)["category_drops"], {"1": {"previous": 20, "current": 19}})
        self.assertTrue(check_export({"1": 96}, {}, {"category_counts": {"1": 100}})["publishable"])
        with closing(sqlite3.connect(self.work)) as source, source:
            source.execute("UPDATE catalog_entry SET removed_at=1 WHERE link='/scp-002'")
        self.export()
        self.assertEqual(self.cli(*args, code=2)["category_drops"], {"1": {"previous": 20, "current": 18}})
        blocked = self.base / "blocked"
        with self.assertRaisesRegex(ValueError, "Category release blocked"):
            self.pack_release(output=blocked, previous=previous)
        self.assertFalse(blocked.exists())

    def test_coverage_exact_threshold_and_empty_part(self):
        report = check_export({"1": 20}, {"threshold": {"coverage": {"covered": 19, "expected": 20}},
                                        "below": {"coverage": {"covered": 18, "expected": 19}},
                                        "empty": {"coverage": {"covered": 0, "expected": 0}}}, None)
        self.assertEqual(set(report["withheld_parts"]), {"below"})

    def test_category_contract_rejected_before_packing(self):
        with closing(sqlite3.connect(self.category)) as source, source:
            source.execute("ALTER TABLE scps ADD COLUMN invalid TEXT")
        self.assertIn("Room column mismatch", self.cli("release-check", "--category", self.category,
                                                      "--parts-dir", self.parts, code=1))
        with self.assertRaisesRegex(ValueError, "Room column mismatch"):
            self.pack_release()
        self.assertFalse(self.pack.exists())

    def test_corrupt_asset_and_manifest_version(self):
        self.pack_release()
        path = self.pack / "manifest.json"
        manifest = load_json(path)
        write_json(path, {**manifest, "parts_version": 1})
        self.assertIn("Unsupported", self.cli("release-verify", "--directory", self.pack, code=1))
        part = manifest["assets"][1]
        for size_field in ("size", "raw_size"):
            with self.subTest(size_field=size_field):
                for size in (200 * 1024 * 1024, 200 * 1024 * 1024 + 1):
                    assets = [manifest["assets"][0], {**part, size_field: size}, *manifest["assets"][2:]]
                    write_json(path, {**manifest, "assets": assets})
                    if size == 200 * 1024 * 1024:
                        self.assertEqual(read_manifest(path)["assets"][1][size_field], size)
                    else:
                        with self.assertRaisesRegex(ValueError, "200 MiB"):
                            read_manifest(path)
        write_json(path, manifest)
        asset = self.pack / manifest["assets"][0]["name"]
        asset.write_bytes(asset.read_bytes() + b"!")
        self.assertIn("SHA-256 mismatch", self.cli("release-verify", "--directory", self.pack, code=1))

    def test_part_content_digest_mismatch(self):
        with closing(sqlite3.connect(self.parts / "detail-scp-en.db")) as source, source:
            source.execute("UPDATE scp_detail SET tags='changed' WHERE link='/scp-000'")
        with self.assertRaisesRegex(ValueError, "content digest mismatch"):
            self.pack_release()

    def test_work_restore_cold_start_rejects_missing_or_invalid_archive(self):
        destination = self.base / "cold.db"
        self.assertIn("cold start requires", self.cli("work-restore", "--work", destination, code=1))
        self.assertFalse(destination.exists())
        self.cli("work-restore", "--work", destination, "--cold-start")
        before = sha256(destination)
        result = self.pack_release(work_only=True)
        path = self.pack / result["work_state"]
        descriptor = load_json(path)
        write_json(path, {**descriptor, "work_version": WORK_VERSION + 1})
        self.assertIn("Unsupported work_version", self.cli("work-restore", "--work", destination, "--descriptor",
                                                          path, "--cold-start", code=1))
        write_json(path, descriptor)
        with (self.pack / descriptor["segments"][0]["name"]).open("ab") as stream:
            stream.write(b"bad")
        self.assertIn("SHA-256 mismatch", self.cli("work-restore", "--work", destination, "--descriptor",
                                                  path, "--cold-start", code=1))
        self.assertEqual(sha256(destination), before)

    def test_work_restore_checks_actual_sqlite_and_migrates_old_version(self):
        state = self.pack_release(work_only=True)
        path = self.pack / state["work_state"]
        descriptor = load_json(path)
        gz = self.pack / descriptor["segments"][0]["name"]
        destination = self.base / "restored.db"
        for version in (WORK_VERSION + 1, WORK_VERSION - 1):
            with closing(sqlite3.connect(self.work)) as source, source:
                source.execute(f"PRAGMA user_version={version}")
            compress(self.work, gz)
            write_json(path, {**descriptor, **raw_info(self.work), "work_version": min(version, WORK_VERSION),
                              "segments": [blob_info(gz)]})
            if version > WORK_VERSION:
                with self.assertRaisesRegex(ValueError, "Unsupported work database version"):
                    work_restore(destination, path)
                self.assertFalse(destination.exists())
            else:
                self.assertEqual(work_restore(destination, path)["work_version"], WORK_VERSION)
        raw = self.base / "invalid.db"
        raw.write_bytes(b"this is not a SQLite database")
        compress(raw, gz)
        write_json(path, {**descriptor, **raw_info(raw), "segments": [blob_info(gz)]})
        self.assertIn("not a database", self.cli("work-restore", "--work", destination, "--descriptor", path, code=1))
        self.assertTrue(destination.exists())

    def test_unfinished_or_failed_run_cannot_be_saved(self):
        for finished, status in ((None, "running"), (5, "failed")):
            with closing(sqlite3.connect(self.work)) as source, source:
                source.execute("""INSERT OR REPLACE INTO crawl_run(id, spider, started_at, finished_at, status)
                    VALUES (2, 'detail', 1, ?, ?)""", (finished, status))
            with self.assertRaisesRegex(ValueError, "unfinished|failed"):
                self.pack_release(work_only=True)
            self.assertFalse(self.pack.exists())

    def test_prune_keeps_latest_200_and_ids(self):
        with closing(sqlite3.connect(self.work)) as source, source:
            source.executemany("""INSERT INTO crawl_run(spider, started_at, finished_at, status, stats_json)
                VALUES ('detail', 0, 1, 'ok', '{}')""", [()] * 203)
        self.assertEqual(self.cli("work-prune", "--work", self.work), {"pruned": 4})
        with closing(sqlite3.connect(self.work)) as source:
            self.assertEqual(source.execute("SELECT count(*), max(id), count(stats_json) FROM crawl_run").fetchone(),
                             (204, 204, 200))
        self.assertEqual(self.cli("work-prune", "--work", self.work), {"pruned": 0})


class WorkflowTest(TestCase):
    def test_defaults_budget_and_modes(self):
        self.assertEqual(workflow_inputs({}), {
            "budget": 50, "parts": "auto", "publish": "draft", "cold_start": False,
            "run_main": True, "run_offset": False,
        })
        self.assertEqual(workflow_inputs({"budget": 2000, "cold_start": True})["budget"], 2000)
        for inputs in ({"budget": 2001}, {"budget": "-1"}, {"parts": "unknown"}, {"publish": "other"}):
            with self.subTest(inputs=inputs), self.assertRaises(ValueError):
                workflow_inputs(inputs)

    def test_timeout_exit_requires_recorded_completion(self):
        self.assertEqual(crawl_result(0, ("detail", "ok", 5), "detail"), 0)
        self.assertEqual(crawl_result(2, ("detail", "partial", 5), "detail"), 2)
        self.assertEqual(crawl_result(124, ("detail", "partial", 5), "detail"), 2)
        for code, row in ((1, ("detail", "partial", 5)), (137, ("detail", "partial", 5)),
                          (124, ("detail", "running", None)), (2, None), (0, ("offset", "ok", 5))):
            with self.subTest(code=code, row=row), self.assertRaises(ValueError):
                crawl_result(code, row, "detail")

    def test_parent_conflict_keeps_draft(self):
        self.assertEqual(publish_decision("release", None, None), ("release", False))
        self.assertEqual(publish_decision("release", "previous", "other"), ("draft", True))
        self.assertEqual(publish_decision("draft", "previous", "other"), ("draft", True))

    def test_hard_failure_never_saves_work(self):
        with TemporaryDirectory() as directory:
            hub = Mock()
            with patch("release_workflow.restore_latest", return_value={}), \
                 patch("release_workflow.summarize"), \
                 patch("release_workflow.run_crawl", side_effect=(0, ValueError("failed"))), \
                 patch("release_workflow.release_pack") as pack:
                with self.assertRaisesRegex(ValueError, "failed"):
                    workflow(workflow_inputs({}), hub, Path(directory), "1", "1-1")
                pack.assert_not_called()
            hub.rolling.assert_not_called()

    def test_partial_drop_saves_only_work(self):
        with TemporaryDirectory() as directory:
            hub = Mock()
            hub.latest.return_value = None
            with patch("release_workflow.restore_latest", return_value={}), \
                 patch("release_workflow.summarize"), \
                 patch("release_workflow.run_crawl", side_effect=(0, 2)), \
                 patch("release_workflow.export_release"), \
                 patch("release_workflow.release_check", return_value={"publishable": False}), \
                 patch("release_workflow.release_pack", return_value={"work_state": "state"}) as pack, \
                 patch("release_workflow.release_verify"), \
                 patch("release_workflow.save_work") as save, \
                 patch("release_workflow.prune_work"), \
                 patch("release_workflow.publish_release") as publish:
                workflow(workflow_inputs({}), hub, Path(directory), "1", "1-1")
                self.assertTrue(pack.call_args.kwargs["work_only"])
                self.assertEqual(pack.call_args.kwargs["steps"],
                                 {"work-restore": 0, "main": 0, "detail": 2, "export": 0, "release-check": 2})
                save.assert_called_once()
                publish.assert_not_called()

    def test_verified_upload_order(self):
        with TemporaryDirectory() as directory:
            stages = []
            hub = Mock()
            hub.latest.return_value = None
            manifest = {"assets": [{"kind": "part", "name": "new.gz"}]}
            with patch("release_workflow.restore_latest", return_value={}), \
                 patch("release_workflow.summarize"), \
                 patch("release_workflow.run_crawl", return_value=2) as crawl, \
                 patch("release_workflow.export_release"), \
                 patch("release_workflow.release_check", return_value={"publishable": True}), \
                 patch("release_workflow.release_pack", return_value={"work_state": "state"}), \
                 patch("release_workflow.read_manifest", return_value=manifest), \
                 patch("release_workflow.release_verify", side_effect=lambda *a, **k: stages.append("verify")), \
                 patch("release_workflow.save_work", side_effect=lambda *a: stages.append("work")), \
                 patch("release_workflow.publish_release", side_effect=lambda *a: stages.append("app")), \
                 patch("release_workflow.prune_releases", side_effect=lambda *a: stages.append("prune releases")), \
                 patch("release_workflow.prune_work", side_effect=lambda *a: stages.append("prune work")):
                inputs = workflow_inputs({"run_main": False, "run_offset": True, "publish": "release"})
                workflow(inputs, hub, Path(directory), "1", "1-1")
            self.assertEqual(stages, ["verify", "work", "app", "prune releases", "prune work"])
            hub.upload.assert_not_called()
            self.assertEqual([call.args[1:] for call in crawl.call_args_list],
                             [("detail", "240m", "--budget", "50", "--parts", "auto"),
                              ("offset", "20m", "--budget", "100", "--parts", "auto")])

    def test_publish_verifies_every_asset_in_one_draft_before_publication(self):
        tag = "db-20261124-1"
        draft = {"tag_name": tag, "draft": True}
        assets = ["scp_category_v2.db.gz", "detail-scp-en.db.gz", "detail-tales-cn.db.gz", "detail-scp-cn.db.gz",
                  "detail-creative.db.gz", "detail-library.db.gz"]
        manifest = {"tag": tag, "parent_tag": None, "assets": [{"name": name} for name in assets]}
        names = ["manifest.json", "SHA256SUMS", *assets]
        with TemporaryDirectory() as directory:
            output = Path(directory)
            for name in names:
                (output / name).write_text(name)
            hub = GitHub("test/repo", "a" * 40)
            remote = {name: {"state": "uploaded", "size": len(name), "digest": f"sha256:{sha256(output / name)}"}
                      for name in names}
            remote["manifest.json"].update(id=42, digest=None)

            def download(command, *, check, stdout):
                self.assertTrue(check)
                self.assertEqual(command, ["gh", "api", "repos/test/repo/releases/assets/42",
                                           "--header", "Accept: application/octet-stream"])
                stdout.write(b"manifest.json")

            for corrupt in (False, True):
                with self.subTest(corrupt=corrupt), patch("release_workflow.run") as run, \
                     patch("release_workflow.subprocess.run", side_effect=download) as fallback, \
                     patch.object(hub, "pages", return_value=[draft]), \
                     patch.object(hub, "assets", return_value=remote), \
                     patch.object(hub, "latest", return_value=None) as latest, \
                     patch("release_workflow.verify_remote_blob", wraps=verify_remote_blob) as verify:
                    if corrupt:
                        remote[names[-1]]["digest"] = "sha256:" + "0" * 64
                        with self.assertRaisesRegex(ValueError, names[-1]):
                            publish_release(hub, manifest, output, "release")
                        latest.assert_not_called()
                        self.assertEqual(run.call_count, 1)
                    else:
                        publish_release(hub, manifest, output, "release")
                        latest.assert_called_once()
                        self.assertEqual(run.call_count, 2)
                        self.assertEqual(run.call_args, call("release", "edit", tag, "--draft=false", "--latest"))
                    args = run.call_args_list[0].args
                    self.assertEqual(args[:3 + len(names)], ("release", "create", tag,
                                                              *(str(output / name) for name in names)))
                    self.assertIn("--draft", args)
                    self.assertEqual([item.args[1]["name"] for item in verify.call_args_list], names)
                    fallback.assert_called_once()

    def test_cannot_fall_back_to_older_snapshot_or_cold_start_on_failure(self):
        hub = Mock()
        hub.assets.return_value = {name: {"name": name, "created_at": time, "id": time}
                                   for time, name in enumerate(("work-state-1.json", "work-state-2.json"), 1)}
        hub.download.return_value = Path("/nonexistent/invalid-descriptor.json")
        with patch("release_workflow.work_restore") as restore:
            with self.assertRaises(FileNotFoundError):
                restore_latest(hub, Path("work.db"), Path("prev"), cold_start=True, category=None, detail=None)
            restore.assert_not_called()
        hub.download.assert_called_once_with("work-state", "work-state-2.json", Path("prev"))

    def test_retention_uses_verified_completion_markers_and_preserves_drafts(self):
        names = ["work-state-1.json", "work-state-2.json", "work-state-3-1.json", "scp_work-4.db.gz",
                 "scp_work-1.db.gz.000", "scp_work-2.db.gz"]
        assets = {name: {"name": name, "created_at": index, "id": index} for index, name in enumerate(names)}
        self.assertEqual(work_ids(assets.values()), ["3-1", "2", "1"])
        hub = Mock()
        hub.assets.return_value = assets
        prune_work(hub, {"tag_name": "work-state"})
        self.assertEqual([call.args[0]["name"] for call in hub.delete_asset.call_args_list],
                         ["work-state-1.json", "scp_work-4.db.gz", "scp_work-1.db.gz.000"])
        releases = [{"tag_name": f"db-20261124-{index}", "draft": index == 8, "prerelease": False,
                     "published_at": index, "id": index} for index in range(1, 9)]
        hub.latest.return_value = "db-20261124-7"
        hub.pages.return_value = releases
        hub.delete_asset.reset_mock()
        with patch("release_workflow.run") as run:
            prune_releases(hub, "db-20261124-7")
        self.assertEqual(run.call_args_list, [call("release", "delete", f"db-20261124-{i}", "--yes", "--cleanup-tag")
                                              for i in (2, 1)])
        hub.download.assert_not_called()
        hub.delete_asset.assert_not_called()

    def test_remote_asset_digest_or_download_verification(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "asset"
            path.write_bytes(b"bytes")
            local = blob_info(path)
            remote = {"state": "uploaded", "size": local["size"], "digest": f"sha256:{local['sha256']}"}
            download = Mock(return_value=path)
            verify_remote_blob(remote, local, download)
            download.assert_not_called()
            verify_remote_blob({**remote, "digest": None}, local, download)
            download.assert_called_once()
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                verify_remote_blob({**remote, "digest": "sha256:" + "0" * 64}, local, download)
