"""Copy a verified release pack to Cloudflare R2 and move the fixed latest manifest."""
from contextlib import contextmanager
import fcntl
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import uuid

if __package__:
    from .release import BUFFER_SIZE, MANIFEST_LIMIT, blob_info, matches, read_manifest, release_verify
else:
    from release import BUFFER_SIZE, MANIFEST_LIMIT, blob_info, matches, read_manifest, release_verify


BUCKET = "scp-data"
PUBLIC_URL = "https://scp-data.zhufree.fun"
LATEST_KEY = "latest/manifest.json"
IMMUTABLE = "public, max-age=31536000, immutable"
NO_CACHE = "no-cache"
GZIP_TYPE = "application/gzip"
JSON_TYPE = "application/json"
TEXT_TYPE = "text/plain; charset=utf-8"
# The public domain rejects the default urllib User-Agent.
USER_AGENT = "release-sync/1.0"
ATTEMPTS = 5
UNVERIFIED_CACHE_STATUS = {"HIT", "STALE", "UPDATING"}


def log(message):
    print(message, file=sys.stderr, flush=True)


class UploadError(ValueError):
    """Wrangler exhausted its upload attempts."""


def retry(action, label, sleep, *, failure=ValueError):
    """Run action until it succeeds, backing off after transient failures."""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            return action()
        except (OSError, HTTPException, subprocess.SubprocessError) as error:
            if isinstance(error, HTTPError) and error.code < 500 and error.code != 429:
                raise ValueError(f"{label} failed: HTTP {error.code}") from error
            if attempt == ATTEMPTS:
                raise failure(f"{label} failed after {ATTEMPTS} attempts: {error}") from error
            log(f"{label} failed (attempt {attempt}/{ATTEMPTS}): {error}")
            sleep(5 * 2 ** (attempt - 1))


class PublicSite:
    """Anonymous reads from the public domain.

    The CDN caches responses, 404s included. A unique query string reads past that cache,
    so a missing object is never requested at the address that clients use.
    """

    def __init__(self, base=PUBLIC_URL, *, opener=urlopen, sleep=time.sleep):
        self.base = base
        self.opener = opener
        self.sleep = sleep

    def request(self, key, consume, *, fresh):
        def check_cache(headers):
            status = headers.get("CF-Cache-Status", "").strip().upper()
            if fresh and status in UNVERIFIED_CACHE_STATUS:
                raise OSError(f"Cache-busting request returned a cached response ({status})")

        def attempt():
            url = f"{self.base}/{key}" + (f"?fresh={uuid.uuid4().hex}" if fresh else "")
            request = Request(url, headers={"User-Agent": USER_AGENT})
            try:
                with self.opener(request, timeout=60) as response:
                    check_cache(response.headers)
                    return consume(response)
            except HTTPError as error:
                with error:
                    check_cache(error.headers)
                    if error.code == 404:
                        return None
                    raise

        return retry(attempt, f"GET {key}", self.sleep)

    def digest(self, key, *, fresh=False):
        """Return the size and SHA-256 of a complete download, or None for a 404."""
        def consume(response):
            digest, size = hashlib.sha256(), 0
            for data in iter(lambda: response.read(BUFFER_SIZE), b""):
                digest.update(data)
                size += len(data)
            length = response.headers.get("Content-Length")
            if length is not None and size < int(length):
                raise OSError(f"Truncated download: {size} of {length} bytes")
            return size, digest.hexdigest()

        return self.request(key, consume, fresh=fresh)

    def read(self, key):
        """Read a current manifest, or None for a 404."""
        def consume(response):
            data = response.read(MANIFEST_LIMIT + 1)
            length = response.headers.get("Content-Length")
            if length is not None and len(data) < min(int(length), MANIFEST_LIMIT + 1):
                raise OSError(f"Truncated download: {len(data)} of {length} bytes")
            return data

        data = self.request(key, consume, fresh=True)
        if data is not None and len(data) > MANIFEST_LIMIT:
            raise ValueError(f"Public manifest exceeds 64 KiB: {key}")
        return data


class Wrangler:
    """Upload through the locally authenticated wrangler CLI."""

    def __init__(self, bucket=BUCKET, *, run=subprocess.run, sleep=time.sleep):
        self.bucket = bucket
        self.run = run
        self.sleep = sleep

    def put(self, key, path, content_type, cache_control, *, before_attempt=None):
        command = ["npx", "--yes", "wrangler", "r2", "object", "put", f"{self.bucket}/{key}",
                   "--file", str(path), "--content-type", content_type,
                   "--cache-control", cache_control, "--remote"]
        def attempt():
            if before_attempt is None or before_attempt():
                # Keep stdout free for the command's JSON result.
                self.run(command, check=True, stdout=sys.stderr, timeout=1800)

        retry(attempt, f"Upload {key}", self.sleep, failure=UploadError)


def tag_order(tag):
    _, date, number = tag.split("-")
    return int(date), int(number)


def version_objects(directory, manifest):
    """List the publishable files in upload order. Nothing else in the pack directory is sent."""
    files = [(asset["name"], GZIP_TYPE, (asset["size"], asset["sha256"])) for asset in manifest["assets"]]
    for name, content_type in (("SHA256SUMS", TEXT_TYPE), ("manifest.json", JSON_TYPE)):
        info = blob_info(directory / name)
        files.append((name, content_type, (info["size"], info["sha256"])))
    return [(f"{manifest['tag']}/{name}", directory / name, content_type, expected)
            for name, content_type, expected in files]


def check_latest(site, tag, content, *, allow_older):
    """Return the public latest tag and whether its bytes already match this pack."""
    current = site.read(LATEST_KEY)
    if current is None:
        return None, False
    if current == content:
        return tag, True
    try:
        latest = json.loads(current)["tag"]
    except (ValueError, KeyError, TypeError) as error:
        raise ValueError(f"Public {LATEST_KEY} is not a release manifest") from error
    if not matches(latest, r"db-[0-9]{8}-[0-9]+"):
        raise ValueError(f"Public {LATEST_KEY} has an unexpected tag: {latest}")
    if latest == tag:
        raise ValueError(f"{tag} is already public with a different manifest; pack with a new tag")
    if tag_order(latest) > tag_order(tag) and not allow_older:
        raise ValueError(f"Public latest {latest} is newer than {tag}; pass --allow-older to replace it")
    return latest, False


def sync_object(site, uploader, key, path, content_type, expected, *, dry_run, stored):
    """Make one public object match its local file and report what that took."""
    if stored == expected:
        if site.digest(key) != expected:
            raise ValueError(f"Stored object matches but the public cache is stale; retry later: {key}")
        log(f"consistent: {key}")
        return "skip"
    if dry_run:
        log(f"would upload: {key}")
        return "upload"
    log(f"uploading: {key}")
    uploader.put(key, path, content_type, IMMUTABLE)
    if site.digest(key, fresh=True) != expected or site.digest(key) != expected:
        raise ValueError(f"Public size or SHA-256 mismatch after upload: {key}")
    log(f"verified: {key}")
    return "upload"


@contextmanager
def release_lock():
    """Serialize publishers using this checkout without creating a lock file."""
    fd = os.open(Path(__file__).resolve().parents[1], os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def r2_sync(directory, *, dry_run=False, allow_older=False, site=None, uploader=None):
    directory = Path(directory).resolve()
    manifest_path = directory / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError(f"No release manifest in pack directory: {directory}")
    log("verifying local pack")
    release_verify(directory)
    manifest = read_manifest(manifest_path)
    content = manifest_path.read_bytes()
    site = site or PublicSite()
    uploader = uploader or Wrangler()
    if dry_run:
        return sync_pack(directory, manifest, content, site, uploader, dry_run=True, allow_older=allow_older)
    with release_lock():
        return sync_pack(directory, manifest, content, site, uploader, dry_run=False, allow_older=allow_older)


def sync_pack(directory, manifest, content, site, uploader, *, dry_run, allow_older):
    tag = manifest["tag"]
    previous, _ = check_latest(site, tag, content, allow_older=allow_older)
    objects = version_objects(directory, manifest)
    manifest_key, *_, manifest_expected = objects[-1]
    # A published version is immutable. Different bytes need a new tag.
    published = site.digest(manifest_key, fresh=True)
    if published not in (None, manifest_expected):
        raise ValueError(f"{tag} is already public with a different manifest; pack with a new tag")

    results = []
    for key, path, content_type, expected in objects:
        stored = published if key == manifest_key else site.digest(key, fresh=True)
        action = sync_object(site, uploader, key, path, content_type, expected, dry_run=dry_run, stored=stored)
        results.append({"key": key, "action": action})

    def needs_update():
        return not check_latest(site, tag, content, allow_older=allow_older)[1]

    # Another publisher can move latest during version uploads or Wrangler's backoff.
    _, latest_matches = check_latest(site, tag, content, allow_older=allow_older)
    action = "skip" if latest_matches else "upload"
    if not latest_matches and not dry_run:
        log(f"uploading: {LATEST_KEY}")
        try:
            uploader.put(LATEST_KEY, directory / "manifest.json", JSON_TYPE, NO_CACHE, before_attempt=needs_update)
        except UploadError:
            # The write may have committed before Wrangler reported a timeout.
            if needs_update():
                raise
    if latest_matches or not dry_run:
        if site.read(LATEST_KEY) != content or site.digest(LATEST_KEY) != manifest_expected:
            raise ValueError(f"Public size or SHA-256 mismatch: {LATEST_KEY}; run r2-sync again")
        log(f"verified: {LATEST_KEY}")
    else:
        log(f"would upload: {LATEST_KEY}")
    results.append({"key": LATEST_KEY, "action": action})
    return {"tag": tag, "previous_latest": previous, "dry_run": dry_run,
            "uploads": sum(result["action"] == "upload" for result in results), "objects": results}
