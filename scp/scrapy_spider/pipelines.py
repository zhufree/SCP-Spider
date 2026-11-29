import logging
from math import ceil
import json
from pathlib import Path
import sqlite3
import time

from db_constants import CATE_DB_NAME, DETAIL_DB_NAME, WORK_DB_NAME
from work_schema import DAY, content_hash, ensure_page, migrate_work, replace_children, replace_tags
from .catalog import finish_sources
from .change_feed import PRIORITY_PREFIX
from .contract import source_for, valid_subtype
from .items import ScpBaseItem, ScpDetailItem
from .links import canonical_link, child_links
from .page_meta import parse_created_at, split_tags
from .spiders.constants import ADDON_TAG_SOURCE

logger = logging.getLogger(__name__)


def sample_summary(values):
    return {
        "count": len(values),
        "min": values[0] if values else None,
        **{key: values[ceil(len(values) * fraction) - 1] if values else None
           for key, fraction in (("p50", 0.5), ("p90", 0.9), ("max", 1))},
    }


def upsert_category(connection, item, run_id, now):
    link = canonical_link(item.get("link"))
    if not link:
        raise ValueError("Invalid catalog link")
    scp_type = item["scp_type"]
    subtype = item.get("sub_scp_type") or ""
    if not valid_subtype(scp_type, subtype):
        raise ValueError(f"Invalid subtype for {scp_type}: {subtype!r}")
    source = item.get("source") or source_for(link, scp_type)
    created = item.get("created_time")
    # Tag candidates become visible at catalog close. Report metadata takes priority.
    removed_at = now if source == ADDON_TAG_SOURCE else None
    connection.execute("""INSERT INTO catalog_entry(link, scp_type, sub_scp_type, title, author,
        created_time, created_at, sort_key, source, first_seen_run, last_seen_run, removed_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(link, scp_type, sub_scp_type) DO UPDATE SET
          title=excluded.title, author=excluded.author, created_time=excluded.created_time,
          created_at=excluded.created_at, sort_key=excluded.sort_key, source=excluded.source,
          last_seen_run=excluded.last_seen_run,
          removed_at=CASE WHEN excluded.removed_at IS NULL THEN NULL ELSE catalog_entry.removed_at END
        WHERE (excluded.removed_at IS NULL OR catalog_entry.source=excluded.source)
          AND (catalog_entry.last_seen_run != excluded.last_seen_run
               OR excluded.sort_key < catalog_entry.sort_key)""",
        (link, scp_type, subtype, item["title"], item.get("author"),
         created, parse_created_at(created), item["index"], source, run_id, run_id, removed_at))
    ensure_page(connection, link, "child" if scp_type == 100 else "article", now)
    connection.execute("""INSERT INTO catalog_membership(entry_id, source, last_seen_run)
        SELECT id, ?, ? FROM catalog_entry WHERE link=? AND scp_type=? AND sub_scp_type=?
        ON CONFLICT(source, entry_id) DO UPDATE SET last_seen_run=excluded.last_seen_run, removed_at=NULL""",
        (source, run_id, link, scp_type, subtype))
    connection.execute("""UPDATE page SET fetch_status='pending', miss_count=0, next_check_at=?
        WHERE link=? AND fetch_status='gone'""", (now, link))
    return True


def upsert_detail(connection, item, now, run_id=None):
    link = canonical_link(item.get("link"))
    if not link:
        raise ValueError("Invalid detail link")
    kind = item.get("kind") or ("child" if "/offset/" in link or link.startswith("/fragment:") else "article")
    ensure_page(connection, link, kind, now)
    previous_hash, previous_rating, first_seen, last_changed, fail_count, miss_count = connection.execute(
        """SELECT content_hash, rating, first_seen_at, last_changed_at, fail_count, miss_count
        FROM page WHERE link=?""", (link,)).fetchone()
    status = item.get("fetch_status", "not_found" if item.get("not_found") == 1 else "ok")
    http_status = item.get("http_status", 404 if status == "not_found" else 200)
    if status in ("error", "no_content"):
        fail_count += 1
        delay = min(30, 2 ** min(fail_count - 1, 5))
        miss_count = 0
    else:
        fail_count = 0
        missing = status == "not_found"
        miss_count = miss_count + 1 if missing else 0
        detail = "null" if missing else item["detail"]
        tags = "" if missing else ",".join(split_tags(item.get("tags"))) if item.get("tags") is not None else None
        rating = None if missing else item.get("rating")
        digest = content_hash(detail, tags)
        if digest != previous_hash:
            last_changed = now
            connection.execute(
                "UPDATE page SET detail=?, tags=?, rating=?, content_hash=?, last_changed_at=? WHERE link=?",
                (detail, tags, rating, digest, now, link),
            )
            replace_tags(connection, link, tags)
            if not missing:
                parent = connection.execute(
                    "SELECT parent FROM page_child WHERE child=? ORDER BY parent LIMIT 1", (link,)
                ).fetchone() if kind == "child" else None
                links = item["children"] if "children" in item else child_links(parent[0] if parent else link, detail)
                children = [path for raw in links if (path := canonical_link(raw)) and path != link]
                replace_children(connection, link, children, now)
        elif rating != previous_rating:
            last_changed = now
            connection.execute("UPDATE page SET rating=?, last_changed_at=? WHERE link=?", (rating, now, link))
        if missing:
            delay = (1, 3, 7, 30)[min(miss_count, 4) - 1]
            if miss_count >= 4 and connection.execute("""SELECT count(*) > 0 AND count(*) = count(removed_at)
                FROM catalog_entry WHERE link=?""", (link,)).fetchone()[0]:
                status = "gone"
        else:
            delay = 1 if now - first_seen < 7 * DAY else 7 if now - last_changed < 30 * DAY else 30
            if kind == "child" and run_id is not None:
                title = item.get("title") or link
                entry = connection.execute("SELECT title FROM catalog_entry WHERE link=? AND scp_type=100 AND removed_at IS NULL",
                                           (link,)).fetchone()
                if entry != (title,):
                    upsert_category(connection, ScpBaseItem(link=link, scp_type=100, index=0, title=title), run_id, now)
    connection.execute("""UPDATE page SET fetch_status=?, http_status=?, last_fetched_at=?,
        next_check_at=?, fail_count=?, miss_count=? WHERE link=?""",
        (status, http_status, now, None if status == "gone" else now + delay * DAY, fail_count, miss_count, link))
    connection.execute("DELETE FROM meta WHERE key=?", (PRIORITY_PREFIX + link,))
    return status


class ScpSpiderPipeline:
    uses_close_signal = False

    @classmethod
    def from_crawler(cls, crawler):
        from scrapy import signals

        pipeline = cls()
        pipeline.uses_close_signal = True
        crawler.signals.connect(pipeline.record_download, signal=signals.response_downloaded)
        crawler.signals.connect(pipeline.finish_run, signal=signals.spider_closed)
        return pipeline

    def open_spider(self, spider):
        from twisted.internet import reactor

        self.clock = reactor
        self.timer = None
        self.pending = 0
        self.written = 0
        self.started = time.perf_counter()
        self.write_seconds = 0.0
        self.commit_count = 0
        self.download_samples = []
        spider.item_failures = 0
        spider.hard_failure = False
        if not hasattr(spider, "stats_counts"):
            spider.stats_counts = {}
        path = getattr(spider, "work_path", ":memory:" if spider.name == "test" else WORK_DB_NAME)
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path)
        try:
            use_default = Path(path).resolve() == Path(WORK_DB_NAME)
            migrate_work(self.connection, CATE_DB_NAME if use_default else None,
                         DETAIL_DB_NAME if use_default else None)
            self.run_id = self.connection.execute("""INSERT INTO crawl_run(spider, started_at, status)
                VALUES (?, ?, 'running')""", (spider.name, int(time.time()))).lastrowid
            self.connection.commit()
        except Exception:
            spider.hard_failure = True
            self.connection.close()
            raise
        spider.work_connection = self.connection

    def record_download(self, response, request):
        self.download_samples.append((request.meta.get("download_latency"), len(response.body)))

    def close_spider(self, spider):
        if not self.uses_close_signal:
            self.finish_run(spider, 'finished')

    def finish_run(self, spider, reason):
        if not hasattr(spider, 'work_connection'):
            return
        try:
            self._commit(spider)
            collector = getattr(getattr(spider, 'crawler', None), 'stats', None)
            scrapy_stats = collector.get_stats() if collector is not None else {}
            interrupted = reason != 'finished' or spider.hard_failure or bool(scrapy_stats.get('spider_exceptions/count'))
            finished_at = int(time.time())
            with self.connection:
                spider.catalog_anomalies = finish_sources(self.connection, getattr(spider, "sources", {}),
                                                          self.run_id, finished_at, interrupted)
                partial = (interrupted or spider.item_failures or spider.stats_counts.get('detail/error')
                           or spider.stats_counts.get('detail/no_content')
                           or any(not result['complete'] for result in spider.catalog_anomalies.values()))
                status = 'failed' if spider.hard_failure else 'partial' if partial else 'ok'
                elapsed = time.perf_counter() - self.started
                requests = scrapy_stats.get('downloader/request_count', 0)
                latencies = sorted(latency for latency, _ in self.download_samples if latency is not None)
                sizes = sorted(size for _, size in self.download_samples)
                stats = {
                         'request_count': requests, 'elapsed_seconds': round(elapsed, 6),
                         'requests_per_second': round(requests / elapsed, 4) if elapsed else 0,
                         'http_429': scrapy_stats.get('downloader/response_status_count/429', 0),
                         'http_503': scrapy_stats.get('downloader/response_status_count/503', 0),
                         'download_latency_seconds': sample_summary(latencies),
                         'response_body_bytes': sample_summary(sizes),
                         'write_seconds': round(self.write_seconds, 6), 'write_commits': self.commit_count,
                         'finish_reason': reason, 'items_written': self.written,
                         'item_failures': spider.item_failures, 'catalog_anomalies': spider.catalog_anomalies,
                         **spider.stats_counts, **{key: value for key, value in scrapy_stats.items()
                         if key.startswith(('downloader/', 'retry/', 'retry_after/', 'spider_exceptions/'))}}
                if getattr(spider, 'sources', None):
                    stats['catalog_sources'] = {
                        source: dict(scp_type=scp_type, expected_pages=expected, fetched_pages=fetched,
                                     item_count=count, complete=bool(complete))
                        for source, scp_type, expected, fetched, count, complete in self.connection.execute(
                            """SELECT source, scp_type, expected_pages, fetched_pages, item_count, complete
                            FROM catalog_source WHERE run_id=?""", (self.run_id,))
                    }
                self.connection.execute("UPDATE crawl_run SET finished_at=?, status=?, stats_json=? WHERE id=?",
                    (finished_at, status, json.dumps(stats, ensure_ascii=False, sort_keys=True), self.run_id))
            spider.run_exit_code = {'ok': 0, 'failed': 1, 'partial': 2}[status]
            logger.info('Run %s %s: %s', self.run_id, status, stats)
        except Exception:
            spider.hard_failure = True
            raise
        finally:
            self.connection.close()

    def _commit(self, spider):
        if self.timer is not None and self.timer.active():
            self.timer.cancel()
        self.timer = None
        started = time.perf_counter()
        has_transaction = self.connection.in_transaction
        try:
            self.connection.commit()
        except sqlite3.Error:
            spider.hard_failure = True
            self.connection.rollback()
            raise
        finally:
            self.write_seconds += time.perf_counter() - started
        self.commit_count += int(has_transaction)
        self.pending = 0

    def process_item(self, item, spider):
        if spider.hard_failure:
            raise RuntimeError("Database write batch failed")
        started = time.perf_counter()
        if not self.connection.in_transaction:
            self.connection.execute("BEGIN")
            self.timer = self.clock.callLater(5, self._commit, spider)
        self.connection.execute("SAVEPOINT crawl_item")
        try:
            now = int(time.time())
            if isinstance(item, ScpDetailItem):
                status = upsert_detail(self.connection, item, now, self.run_id)
            elif isinstance(item, ScpBaseItem):
                upsert_category(self.connection, item, self.run_id, now)
            else:
                raise ValueError(f"Unsupported item: {type(item).__name__}")
        except Exception:
            self.connection.execute("ROLLBACK TO crawl_item")
            spider.item_failures += 1
            source = item.get("source")
            if source in getattr(spider, "sources", {}):
                spider.sources[source].anomalies.add("item_write_error")
            logger.exception("Failed to write item for %s", item.get("link"))
            raise
        finally:
            self.connection.execute("RELEASE crawl_item")
            self.write_seconds += time.perf_counter() - started
        if isinstance(item, ScpDetailItem):
            key = f"detail/{status}"
            spider.stats_counts[key] = spider.stats_counts.get(key, 0) + 1
        self.pending += 1
        self.written += 1
        if self.pending >= 200:
            self._commit(spider)
        return item
