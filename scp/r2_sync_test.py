from contextlib import closing
import hashlib
import io
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from export import export_release
from parts_test import add_entry
from r2_sync import ATTEMPTS, IMMUTABLE, LATEST_KEY, PublicSite, Wrangler, r2_sync
from release import load_json, release_pack, write_json
from work_schema import migrate_work


ROOT = Path(__file__).resolve().parents[1]
TAG = "db-20261124-9"


class FakeBucket:
    """Both sides of the sync: stored objects, plus a public cache that also remembers 404s."""

    def __init__(self):
        self.objects = {}
        self.cache = {}
        self.headers = {}
        self.uploads = []
        self.fail = set()
        self.corrupt = set()
        self.after_put = None

    def read(self, key):
        return self.objects.get(key)

    def digest(self, key, *, fresh=False):
        if fresh:
            data = self.objects.get(key)
        elif key == LATEST_KEY:
            data = self.cache.get(key, self.objects.get(key))
        else:
            data = self.cache.setdefault(key, self.objects.get(key))
        return None if data is None else (len(data), hashlib.sha256(data).hexdigest())

    def put(self, key, path, content_type, cache_control, *, before_attempt=None):
        if before_attempt is not None and not before_attempt():
            return
        if key in self.fail:
            raise ValueError(f"Upload {key} failed")
        self.uploads.append(key)
        self.headers[key] = content_type, cache_control
        self.objects[key] = b"broken" if key in self.corrupt else Path(path).read_bytes()
        if self.after_put:
            self.after_put(key)


class SyncTest(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.work = self.base / "work.db"
        with closing(sqlite3.connect(self.work)) as source, source:
            migrate_work(source, now=0)
            add_entry(source, "/scp-001", 1, body="<div>正文</div>")
        export_release(self.work, self.base / "category.db", self.base / "detail.db",
                       parts_dir=self.base / "parts")
        self.bucket = FakeBucket()
        self.pack = self.make_pack(TAG)

    def make_pack(self, tag, name=None, now=1):
        output = self.base / (name or tag)
        release_pack(self.work, output, category=self.base / "category.db", parts_dir=self.base / "parts",
                     tag=tag, run_id="100", git_sha="a" * 40, now=now)
        return output

    def sync(self, pack=None, *, uploader=None, **options):
        with patch("sys.stderr", io.StringIO()):
            return r2_sync(pack or self.pack, site=self.bucket, uploader=uploader or self.bucket, **options)

    def expected_keys(self, pack=None, tag=TAG):
        manifest = load_json((pack or self.pack) / "manifest.json")
        names = [asset["name"] for asset in manifest["assets"]] + ["SHA256SUMS", "manifest.json"]
        return [f"{tag}/{name}" for name in names] + [LATEST_KEY]

    def test_publishes_listed_files_then_latest(self):
        (self.pack / "notes.db").write_bytes(b"private")
        result = self.sync()
        self.assertEqual(self.bucket.uploads, self.expected_keys())
        self.assertFalse([key for key in self.bucket.objects if "work" in key or "notes" in key])
        self.assertEqual(result["uploads"], len(self.bucket.uploads))
        self.assertIsNone(result["previous_latest"])
        manifest = (self.pack / "manifest.json").read_bytes()
        self.assertEqual(self.bucket.objects[LATEST_KEY], manifest)
        self.assertEqual(self.bucket.headers[LATEST_KEY], ("application/json", "no-cache"))
        self.assertEqual(self.bucket.headers[f"{TAG}/manifest.json"], ("application/json", IMMUTABLE))
        self.assertEqual(self.bucket.headers[f"{TAG}/SHA256SUMS"], ("text/plain; charset=utf-8", IMMUTABLE))
        self.assertEqual(self.bucket.headers[f"{TAG}/scp_category_v2.db.gz"], ("application/gzip", IMMUTABLE))

    def test_consistent_objects_are_skipped(self):
        self.sync()
        self.bucket.uploads.clear()
        for dry_run in (True, False):
            result = self.sync(dry_run=dry_run)
            self.assertEqual({item["action"] for item in result["objects"]}, {"skip"})
            self.assertEqual((result["uploads"], self.bucket.uploads), (0, []))

    def test_dry_run_reports_without_writing_or_caching_404(self):
        result = self.sync(dry_run=True)
        self.assertEqual([item["key"] for item in result["objects"]], self.expected_keys())
        self.assertEqual(result["uploads"], len(result["objects"]))
        self.assertEqual((self.bucket.objects, self.bucket.cache, self.bucket.uploads), ({}, {}, []))

    def test_failed_upload_keeps_latest_and_rerun_sends_the_rest(self):
        older = self.make_pack("db-20261124-8")
        self.sync(older)
        before = self.bucket.objects[LATEST_KEY]
        keys = self.expected_keys()
        for failed in (keys[1], keys[-2], LATEST_KEY):
            self.bucket.fail = {failed}
            with self.assertRaisesRegex(ValueError, "failed"):
                self.sync()
            self.assertEqual(self.bucket.objects[LATEST_KEY], before)
        self.bucket.fail.clear()
        self.bucket.uploads.clear()
        self.sync()
        self.assertEqual(self.bucket.uploads, [LATEST_KEY])

    def test_mismatch_after_upload_keeps_latest_and_can_be_repaired(self):
        key = self.expected_keys()[0]
        self.bucket.corrupt = {key}
        with self.assertRaisesRegex(ValueError, "mismatch after upload"):
            self.sync()
        self.assertNotIn(LATEST_KEY, self.bucket.objects)
        self.assertEqual(self.bucket.uploads, [key])
        self.bucket.corrupt.clear()
        # A client can cache the broken bytes before the repair.
        self.bucket.digest(key)
        with self.assertRaisesRegex(ValueError, "mismatch after upload"):
            self.sync()
        self.assertNotIn(LATEST_KEY, self.bucket.objects)
        self.bucket.uploads.clear()
        with self.assertRaisesRegex(ValueError, "cache is stale"):
            self.sync()
        self.assertEqual(self.bucket.uploads, [])
        self.bucket.cache.clear()
        self.sync()
        self.assertEqual(self.bucket.uploads, self.expected_keys()[1:])

    def test_cached_good_bytes_do_not_hide_a_missing_origin_object(self):
        self.sync()
        key = self.expected_keys()[0]
        del self.bucket.objects[key]
        self.bucket.uploads.clear()
        self.sync()
        self.assertEqual(self.bucket.uploads, [key])

    def test_cached_version_404_blocks_latest_without_reuploading(self):
        key = self.expected_keys()[0]
        self.bucket.cache[key] = None
        with self.assertRaisesRegex(ValueError, "mismatch after upload"):
            self.sync()
        self.assertNotIn(LATEST_KEY, self.bucket.objects)
        with self.assertRaisesRegex(ValueError, "cache is stale"):
            self.sync()
        self.assertEqual(self.bucket.uploads, [key])
        del self.bucket.cache[key]
        self.sync()
        self.assertEqual(self.bucket.uploads, self.expected_keys())

    def test_latest_retries_recheck_for_newer_publication(self):
        newer = (self.make_pack("db-20261125-1") / "manifest.json").read_bytes()

        def publish_during_backoff(command, **kwargs):
            self.bucket.objects[LATEST_KEY] = newer
            raise subprocess.TimeoutExpired(command, 1)

        run = Mock(side_effect=publish_during_backoff)
        uploader = Wrangler(run=run, sleep=Mock())
        for key in self.expected_keys()[:-1]:
            self.bucket.objects[key] = (self.pack / key.split("/")[-1]).read_bytes()
        with self.assertRaisesRegex(ValueError, "is newer"):
            self.sync(uploader=uploader)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(self.bucket.objects[LATEST_KEY], newer)

    def test_latest_timeout_after_commit_skips_second_put(self):
        content = (self.pack / "manifest.json").read_bytes()

        def commit_then_timeout(command, **kwargs):
            self.bucket.objects[LATEST_KEY] = content
            raise subprocess.TimeoutExpired(command, 1)

        run = Mock(side_effect=commit_then_timeout)
        uploader = Wrangler(run=run, sleep=Mock())
        for key in self.expected_keys()[:-1]:
            self.bucket.objects[key] = (self.pack / key.split("/")[-1]).read_bytes()
        self.assertEqual(self.sync(uploader=uploader)["uploads"], 1)
        self.assertEqual(run.call_count, 1)

    def test_latest_timeout_on_last_attempt_is_reconciled(self):
        manifest = self.pack / "manifest.json"
        for key in self.expected_keys()[:-1]:
            self.bucket.objects[key] = (self.pack / key.split("/")[-1]).read_bytes()
        run = Mock()

        def fail_then_commit(command, **kwargs):
            if run.call_count == ATTEMPTS:
                self.bucket.objects[LATEST_KEY] = manifest.read_bytes()
            raise subprocess.TimeoutExpired(command, 1)

        run.side_effect = fail_then_commit
        self.assertEqual(self.sync(uploader=Wrangler(run=run, sleep=Mock()))["uploads"], 1)
        self.assertEqual(run.call_count, ATTEMPTS)

    def test_latest_verification_checks_fixed_url(self):
        self.bucket.cache[LATEST_KEY] = b"old cached manifest"
        with self.assertRaisesRegex(ValueError, "mismatch: latest/manifest.json"):
            self.sync()
        del self.bucket.cache[LATEST_KEY]
        self.assertEqual(self.sync()["uploads"], 0)

    def test_older_release_needs_explicit_permission(self):
        newer = self.make_pack("db-20261124-10")
        self.sync(newer)
        latest = self.bucket.objects[LATEST_KEY]
        self.bucket.uploads.clear()
        for dry_run in (True, False):
            with self.assertRaisesRegex(ValueError, "--allow-older"):
                self.sync(dry_run=dry_run)
        self.assertEqual((self.bucket.uploads, self.bucket.objects[LATEST_KEY]), ([], latest))
        result = self.sync(allow_older=True)
        self.assertEqual(result["previous_latest"], "db-20261124-10")
        self.assertEqual(self.bucket.objects[LATEST_KEY], (self.pack / "manifest.json").read_bytes())
        self.assertTrue(set(self.expected_keys(newer, "db-20261124-10")) <= set(self.bucket.objects))
        self.assertEqual(self.sync(newer)["previous_latest"], TAG)
        self.assertEqual(self.bucket.objects[LATEST_KEY], latest)

    def test_newer_latest_appearing_during_upload_is_preserved(self):
        newer = (self.make_pack("db-20261125-1") / "manifest.json").read_bytes()

        def publish_elsewhere(key):
            self.bucket.objects[LATEST_KEY] = newer

        self.bucket.after_put = publish_elsewhere
        with self.assertRaisesRegex(ValueError, "is newer"):
            self.sync()
        self.assertEqual(self.bucket.objects[LATEST_KEY], newer)
        self.assertNotIn(LATEST_KEY, self.bucket.uploads)

    def test_published_tag_rejects_a_different_manifest(self):
        self.sync()
        repacked = self.make_pack(TAG, "repacked", now=2)
        objects = dict(self.bucket.objects)
        self.bucket.uploads.clear()
        for allow_older in (False, True):
            with self.assertRaisesRegex(ValueError, "new tag"):
                self.sync(repacked, allow_older=allow_older)
        del self.bucket.objects[f"{TAG}/manifest.json"]
        with self.assertRaisesRegex(ValueError, "new tag"):
            self.sync(repacked)
        self.assertEqual(self.bucket.uploads, [])
        self.assertEqual(self.bucket.objects[LATEST_KEY], objects[LATEST_KEY])

    def test_unreadable_latest_blocks_upload(self):
        for content in (b"<html>", b"[]", b'{"tag":"work-state"}'):
            self.bucket.objects[LATEST_KEY] = content
            with self.assertRaisesRegex(ValueError, "latest/manifest.json"):
                self.sync()
        self.assertEqual(self.bucket.uploads, [])

    def test_invalid_pack_never_reaches_the_bucket(self):
        self.bucket = Mock()
        (self.pack / "scp_category_v2.db.gz").write_bytes(b"damaged")
        with self.assertRaisesRegex(ValueError, "mismatch"):
            self.sync()
        manifest = load_json(self.pack / "manifest.json")
        manifest["assets"][0]["name"] = "scp_work-100.db.gz"
        write_json(self.pack / "manifest.json", manifest)
        with self.assertRaisesRegex(ValueError, "category asset"):
            self.sync()
        (self.pack / "manifest.json").unlink()
        with self.assertRaisesRegex(ValueError, "No release manifest"):
            self.sync()
        self.assertEqual(self.bucket.method_calls, [])

    def test_cli_reports_missing_manifest(self):
        process = subprocess.run([sys.executable, "-m", "scp", "r2-sync", "--directory", str(self.base),
                                  "--dry-run"], cwd=ROOT, capture_output=True, text=True, check=False)
        self.assertEqual(process.returncode, 1)
        self.assertIn("No release manifest", process.stderr)

    def test_cli_requires_full_rollback_flag(self):
        process = subprocess.run([sys.executable, "-m", "scp", "r2-sync", "--directory", str(self.base),
                                  "--allow-old"], cwd=ROOT, capture_output=True, text=True, check=False)
        self.assertEqual(process.returncode, 2)
        self.assertIn("unrecognized arguments: --allow-old", process.stderr)


class Response(io.BytesIO):
    def __init__(self, data, length=None):
        super().__init__(data)
        self.headers = {"Content-Length": str(len(data) if length is None else length)}


def http_error(code, **headers):
    return HTTPError("https://example.invalid", code, "status", headers, None)


class TransportTest(TestCase):
    def setUp(self):
        stderr = patch("sys.stderr", io.StringIO())
        stderr.start()
        self.addCleanup(stderr.stop)
        self.sleep = Mock()

    def site(self, *responses):
        self.opener = Mock(side_effect=responses)
        return PublicSite("https://example.invalid", opener=self.opener, sleep=self.sleep)

    def requests(self):
        return [call.args[0] for call in self.opener.call_args_list]

    def test_public_reads_bypass_cache_only_when_requested(self):
        site = self.site(Response(b"abc"), Response(b"abc"), Response(b"abc"))
        self.assertEqual(site.digest("a/b"), (3, hashlib.sha256(b"abc").hexdigest()))
        self.assertEqual(site.read("a/b"), b"abc")
        self.assertEqual(site.digest("a/b", fresh=True)[0], 3)
        clean, read, fresh = self.requests()
        self.assertEqual(clean.full_url, "https://example.invalid/a/b")
        self.assertIn("?fresh=", read.full_url)
        self.assertIn("?fresh=", fresh.full_url)
        self.assertEqual(clean.get_header("User-agent"), "release-sync/1.0")

    def test_download_retries_transient_errors_and_truncation(self):
        site = self.site(URLError("reset"), http_error(503), Response(b"ab", length=3), Response(b"abc"))
        self.assertEqual(site.digest("key")[0], 3)
        self.assertEqual(self.sleep.call_count, 3)

    def test_download_distinguishes_missing_from_failure(self):
        self.assertIsNone(self.site(http_error(404)).digest("key"))
        self.assertIsNone(self.site(http_error(404)).read("key"))
        with self.assertRaisesRegex(ValueError, "HTTP 403"):
            self.site(http_error(403)).read("key")
        with self.assertRaisesRegex(ValueError, "after 5 attempts"):
            self.site(*[URLError("down")] * ATTEMPTS).read("key")
        with self.assertRaisesRegex(ValueError, "64 KiB"):
            self.site(Response(b"x" * 70000)).read("key")

    def test_fresh_reads_reject_cached_404_and_stale_success(self):
        cached_404 = http_error(404, **{"CF-Cache-Status": "HIT"})
        stale = Response(b"old manifest")
        stale.headers["CF-Cache-Status"] = "UPDATING"
        site = self.site(cached_404, stale, Response(b"new manifest"))
        self.assertEqual(site.read(LATEST_KEY), b"new manifest")
        self.assertEqual(self.sleep.call_count, 2)
        self.assertEqual(len({request.full_url for request in self.requests()}), 3)
        cached = [http_error(404, **{"CF-Cache-Status": "HIT"}) for _ in range(ATTEMPTS)]
        with self.assertRaisesRegex(ValueError, "cached response"):
            self.site(*cached).read(LATEST_KEY)

    def test_wrangler_command_and_retry(self):
        error = subprocess.CalledProcessError(1, "npx")
        run = Mock(side_effect=[error, None])
        path = Path("/pack with spaces/$(echo literal); file")
        Wrangler(run=run, sleep=self.sleep).put("db/file", path, "application/gzip", IMMUTABLE)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args.args[0], [
            "npx", "--yes", "wrangler", "r2", "object", "put", "scp-data/db/file", "--file", str(path),
            "--content-type", "application/gzip", "--cache-control", IMMUTABLE, "--remote"])
        run = Mock(side_effect=error)
        with self.assertRaisesRegex(ValueError, "after 5 attempts"):
            Wrangler(run=run, sleep=self.sleep).put("key", Path("file"), "text/plain", "no-cache")
        self.assertEqual(run.call_count, ATTEMPTS)
