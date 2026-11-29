# -*- coding: utf-8 -*-
import json
import re
import time

import scrapy
from parsel import Selector
from xml.etree.ElementTree import ParseError

from work_schema import content_hash
from parts import filter_candidates, parse_parts, parse_types

from ..change_feed import FEED_PATH, PRIORITY_PREFIX, apply_feed
from ..items import ScpBaseItem, ScpDetailItem
from ..catalog import CatalogSource
from ..contract import valid_subtype
from ..links import canonical_link, document_pager_totals, page_number
from ..page_meta import parse_rating
from .constants import (
    ADDON_TAG_SOURCE,
    CN_SERIES_PROBE_MAX,
    DATA_TYPE,
    HEADERS,
    INFO_PAGE,
    INTERNATIONAL_EXPLAINED_INDEX,
    INTERNATIONAL_JOKE_INDEX,
    LIBRARY_PAGE,
    LIST_SEED_URLS,
    PAGINATED_SINGLE_PAGES,
    SERIES_PROBE_MAX,
    URL_BASE,
)
from .parse import (
    INTERNATIONAL_ROW_STRIDE,
    INTERNATIONAL_SERIES_INDEX,
    document_of,
    parse_addon_tag_html,
    parse_html,
    parse_international_index,
)

_TYPE_RULES = (
    (re.compile(r"^/scp-series-cn(?:-\d+)?$"), "scp-series-cn"),
    (re.compile(r"^/scp-series(?:-\d+)?$"), "scp-series"),
    (re.compile(r"^/lost-scp-series$"), "scp-series"),
    (re.compile(r"^/joke-scps-cn$"), "joke-scps-cn"),
    (re.compile(r"^/joke-scps$"), "joke-scps"),
    (re.compile(r"^/scp-ex-cn$"), "scp-ex-cn"),
    (re.compile(r"^/scp-ex$"), "scp-ex"),
    (re.compile(r"^/tales-cn-by-page-name$"), "tales-cn-by-page-name"),
    (re.compile(r"^/tales-by-page-name$"), "tales-by-page-name"),
    (re.compile(r"^/canon-hub-cn$"), "canon-hub-cn"),
    (re.compile(r"^/canon-hub$"), "canon-hub"),
    (re.compile(r"^/series-archive-cn$"), "series-archive-cn"),
    (re.compile(r"^/series-archive$"), "series-archive"),
    (re.compile(r"^/incident-reports-eye-witness-interviews-and-personal-logs$"), "reports-interviews-and-logs"),
    (re.compile(r"^/scp-artwork-hub$"), "art"),
    (re.compile(r"^/goi-formats$"), "goi"),
    (re.compile(r"^/contest-archive-cn$"), "contest-archive-cn"),
    (re.compile(r"^/contest-archive$"), "contest-archive"),
    (re.compile(r"^/wanderers:the-index-cn$"), "wander-cn"),
    (re.compile(r"^/wanderers:the-library-cn$"), "wander-cn"),
    (re.compile(r"^/wanderers:the-index$"), "wander"),
    (re.compile(r"^/scp-international$"), "scp-international"),
    (re.compile(r"^/log-of-anomalous-items-cn$"), "log-of-anomalous-page-cn"),
    (re.compile(r"^/short-stories$"), "short-story"),
)

_LIBRARY_PATHS = {canonical_link(url) for url in LIBRARY_PAGE}
_INFO_PATHS = {canonical_link(url) for url in INFO_PAGE}
_SINGLE_PAGE_TYPES = {DATA_TYPE[name] for name in (
    "log-of-anomalous-page-cn", "short-story", "library-single-page", "info-single-page",
)}


def catalog_path(url):
    path = canonical_link(url)
    path = re.sub(r"/p/\d+$", "", path)
    return path


def international_index_kind(path):
    if path == INTERNATIONAL_JOKE_INDEX:
        return "joke", "jp", "joke"
    if path == INTERNATIONAL_EXPLAINED_INDEX:
        return "explained", "jp", "other"
    series = INTERNATIONAL_SERIES_INDEX.fullmatch(path)
    if series:
        return "series", series[1], "series"
    return None


def get_type_by_url(url):
    path = catalog_path(url)
    if path == ADDON_TAG_SOURCE:
        return DATA_TYPE["reports-interviews-and-logs"]
    if path in _LIBRARY_PATHS:
        return DATA_TYPE["library-single-page"]
    if path in _INFO_PATHS:
        return DATA_TYPE["info-single-page"]
    for pattern, name in _TYPE_RULES:
        if pattern.match(path):
            return DATA_TYPE[name]
    return -1


def series_url(kind, number):
    if kind == "cn":
        if number == 1:
            return URL_BASE + "/scp-series-cn"
        return "%s/scp-series-cn-%s" % (URL_BASE, number)
    if number == 1:
        return URL_BASE + "/scp-series"
    return "%s/scp-series-%s" % (URL_BASE, number)


class CatalogSpider(scrapy.Spider):
    allowed_domains = ["scp-wiki-cn.wikidot.com"]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.sources = {}

    def single_page_requests(self):
        for url in LIBRARY_PAGE + INFO_PAGE + PAGINATED_SINGLE_PAGES:
            yield self.catalog_request(url)

    def catalog_request(self, url, source=None, series=None, international_index=None):
        path = canonical_link(url)
        source = source or catalog_path(path)
        state = self.sources.setdefault(source, CatalogSource(get_type_by_url(source)))
        state.expected.add(path)
        return scrapy.Request(URL_BASE + path, callback=self.parse, errback=self.catalog_error, headers=HEADERS,
                              meta={"source": source, "path": path, "series": series,
                                    "international_index": international_index,
                                    "handle_httpstatus_all": True})

    def catalog_error(self, failure):
        self.sources[failure.request.meta["source"]].anomalies.add("download_error")

    def parse(self, response):
        source, path, series = (response.meta[key] for key in ("source", "path", "series"))
        international_index = response.meta.get("international_index")
        state = self.sources[source]
        if series and series[1] > 1 and response.status == 404:
            connection = getattr(self, "work_connection", None)
            known = connection is not None and connection.execute("SELECT 1 FROM meta WHERE key=?",
                (f"source_page:{source}:{path}",)).fetchone()
            if known:
                state.anomalies.add("known_series_page_missing")
            else:
                state.expected.discard(path)
            return
        if response.status != 200:
            state.anomalies.add(f"http_{response.status}")
            return
        if canonical_link(response.url) != path:
            state.anomalies.add("unexpected_redirect")
            return
        state.fetched.add(path)
        try:
            document = document_of(response.text)
            if not document("#page-content"):
                raise ValueError("No page-content")
            if international_index:
                items = parse_international_index(document, *international_index, page_number(path))
                state.index_page_counts[international_index[0], path] = len(items)
            else:
                items = list(self.parse_entries(document, path, state.scp_type))
            if any(not valid_subtype(item["scp_type"], item.get("sub_scp_type", "")) for item in items):
                raise ValueError("Invalid subtype")
            totals = document_pager_totals(path, document[0])
        except Exception:
            self.logger.exception("Failed to parse catalog page %s", path)
            state.anomalies.add("parse_error")
            return
        if totals is None:
            state.anomalies.add("invalid_pager")
        else:
            for prefix, total in totals.items():
                previous = state.pager_totals.get(prefix, total)
                if total != previous:
                    state.anomalies.add("inconsistent_pager")
                state.pager_totals[prefix] = max(previous, total)
        for item in items:
            if state.scp_type == DATA_TYPE["scp-international"] and not international_index:
                index_page = international_index_kind(item["link"])
                if index_page:
                    if item["link"] not in state.expected:
                        kind, branch, subtype_suffix = index_page
                        subtype = item["sub_scp_type"].rsplit("-", 1)[0] + "-" + subtype_suffix
                        yield self.catalog_request(item["link"], source, international_index=(
                            kind, branch, subtype, item["index"]))
                    continue
                item["index"] *= INTERNATIONAL_ROW_STRIDE
            item["source"] = source
            yield item
        if series:
            kind, number = series
            limit = CN_SERIES_PROBE_MAX if kind == "cn" else SERIES_PROBE_MAX
            if number < limit:
                yield self.catalog_request(series_url(kind, number + 1), source, (kind, number + 1))
            else:
                state.anomalies.add("series_probe_limit")
        for prefix, total in (totals or {}).items():
            for number in range(2, total + 1):
                next_path = f"{prefix}/{number}"
                if next_path not in state.expected:
                    yield self.catalog_request(next_path, source, international_index=international_index)

    def parse_entries(self, document, path, scp_type):
        if catalog_path(path) == ADDON_TAG_SOURCE:
            yield from parse_addon_tag_html(document)
            return
        number = page_number(path)
        if scp_type not in _SINGLE_PAGE_TYPES:
            yield from parse_html(document, scp_type, number)
            return
        title = document("#page-title").text().strip()
        if number > 1:
            title = "%s %s" % (title, number)
        yield ScpBaseItem(
            index=number,
            link=path,
            title=title or path,
            scp_type=scp_type,
            sub_scp_type="",
        )


class ScpListSpider(CatalogSpider):
    name = "main"

    def start_requests(self):
        for url in LIST_SEED_URLS:
            yield self.catalog_request(url)
        for kind in ("en", "cn"):
            yield self.catalog_request(series_url(kind, 1), series=(kind, 1))
        yield from self.single_page_requests()


class ScpTestSpider(CatalogSpider):
    name = "test"

    def start_requests(self):
        yield self.catalog_request('/scp-series')


class ScpSinglePageSpider(CatalogSpider):
    name = "single"

    def start_requests(self):
        yield from self.single_page_requests()


class ScpDetailSpider(scrapy.Spider):
    """Schedule pending pages, recent edits, then ordinary rechecks."""

    name = "detail"
    allowed_domains = ["scp-wiki-cn.wikidot.com"]
    children_only = False

    def __init__(self, budget=None, parts=None, types=None, **kwargs):
        super().__init__(**kwargs)
        self.stats_counts = {}
        self.budget = -1 if budget is None else int(budget)
        self.parts = parse_parts(parts)
        self.types = parse_types(types)

    def start_requests(self):
        if self.children_only:
            yield from self.schedule_pages()
            return
        yield scrapy.Request(URL_BASE + FEED_PATH, callback=self.parse_feed, errback=self.feed_error,
                             headers=HEADERS, meta={"dont_retry": True, "handle_httpstatus_all": True})

    def parse_feed(self, response):
        if response.status != 200:
            self.stats_counts["feed_status"] = f"http_{response.status}"
        else:
            try:
                self.stats_counts.update(apply_feed(self.work_connection, response.body, int(time.time())))
            except (ParseError, TypeError, ValueError, OverflowError):
                self.stats_counts["feed_status"] = "invalid_xml"
        yield from self.schedule_pages()

    def feed_error(self, failure):
        self.stats_counts["feed_status"] = "download_error"
        yield from self.schedule_pages()

    def schedule_pages(self):
        now = int(time.time())
        candidates = self.work_connection.execute("""SELECT link, kind, fetch_status, next_check_at,
                content_hash IS NOT NULL AND content_hash != ? AS has_body,
                EXISTS (SELECT 1 FROM meta WHERE key=? || page.link) AS feed_priority
            FROM page
            UNION ALL
            SELECT DISTINCT pc.child, 'child', 'pending', ?, 0, 0 FROM page_child pc
                JOIN page parent ON parent.link=pc.parent AND parent.fetch_status='ok'
                WHERE NOT EXISTS (SELECT 1 FROM page WHERE link=pc.child)
            ORDER BY next_check_at, link""", (content_hash("null", ""), PRIORITY_PREFIX, now))
        pending, changed, due = [], [], []
        counts = dict(skipped_gone=0, skipped_not_due=0, skipped_scope=0, skipped_cached_child=0)
        for link, kind, status, check_at, has_body, feed_priority in candidates:
            if self.children_only and kind != "child":
                counts["skipped_scope"] += 1
            elif status == "gone":
                counts["skipped_gone"] += 1
            elif self.children_only and has_body:
                counts["skipped_cached_child"] += 1
            elif ((check_at is not None and check_at > now)
                  or (check_at is None and status != "pending")):
                counts["skipped_not_due"] += 1
            else:
                priority = 2 if status == "pending" else int(feed_priority)
                (pending, changed, due)[2 - priority].append((link, kind, priority))
        eligible = pending + changed + due
        filtered, auto_part = filter_candidates(
            self.work_connection, eligible, self.parts, self.types, self.children_only)
        if self.parts is not None or self.types is not None:
            counts.update(skipped_filter=len(eligible) - len(filtered), auto_part=auto_part)
        eligible = filtered
        rows = eligible if self.budget < 0 else eligible[:self.budget]
        self.retry_budget = None if self.budget < 0 else self.budget - len(rows)
        previous = self.work_connection.execute("""SELECT stats_json FROM crawl_run
            WHERE spider IN ('detail','offset') AND status='ok' AND stats_json IS NOT NULL
            ORDER BY id DESC LIMIT 1""").fetchone()
        previous_stats = json.loads(previous[0]) if previous else {}
        rate = previous_stats.get("requests_per_second", 0) if previous_stats.get("request_count", 0) >= 30 else 0
        overhead = 2 if not self.children_only else int(bool(rows))
        requests = len(rows) + overhead
        seconds = ([round(requests / rate)] * 2 if rate
                   else [round(requests / 1.5), requests * 2])
        self.stats_counts.update({
            **counts, "eligible_pending": len(pending), "eligible_due": len(due), "eligible_feed": len(changed),
            "skipped_budget": len(eligible) - len(rows), "estimated_page_requests": len(rows),
            "estimated_requests": requests, "estimated_seconds_range": seconds,
        })
        if self.stats_counts.get("feed_status") not in (None, "covered"):
            self.logger.info("Feed 回退到分层调度（%s）", self.stats_counts["feed_status"])
        self.logger.info("本次预计请求数 %d，预计耗时 %d–%d 秒（含 Feed/robots，不含重试）", requests, *seconds)
        for link, kind, priority in rows:
            yield scrapy.Request(
                URL_BASE + link,
                callback=self.parse,
                errback=self.fetch_error,
                headers=HEADERS,
                priority=priority,
                meta={"link": link, "kind": kind, "handle_httpstatus_all": True},
            )

    def parse(self, response):
        link = canonical_link(response.meta.get("link") or response.url)
        kind = response.meta.get("kind", "article")
        if not link or canonical_link(response.url) != link:
            yield ScpDetailItem(link=link, kind=kind, fetch_status="error", http_status=response.status)
            return
        if response.status == 404:
            yield ScpDetailItem(link=link, kind=kind, fetch_status="not_found", http_status=404)
            return
        if response.status != 200:
            yield ScpDetailItem(link=link, kind=kind, fetch_status="error", http_status=response.status)
            return
        document = Selector(text=response.text, type="html") if isinstance(response, scrapy.http.TextResponse) else None
        html = document.css("div#page-content").get() if document is not None else None
        if html is None:
            yield ScpDetailItem(link=link, kind=kind, fetch_status="no_content", http_status=200)
            return
        item = _detail_item(document, link, html, response.text)
        item["kind"] = kind
        title = document.xpath("string(//*[@id='page-title'][1])").get(default="").strip()
        if "/offset/" in link:
            title = "%s-offset-%s" % (title or link.split("/offset/")[0], link.rsplit("/", 1)[-1])
        item["title"] = title or link
        yield item

    def fetch_error(self, failure):
        request = failure.request
        return ScpDetailItem(link=request.meta["link"], kind=request.meta["kind"],
                             fetch_status="error", http_status=None)


class ScpOffsetSpider(ScpDetailSpider):
    """Fetch missing child bodies whose retry window has arrived."""

    name = "offset"
    children_only = True


def _detail_item(document, link, html, page_html):
    tags = ["".join(anchor.xpath('.//text()').getall()).strip() for anchor in document.css("div.page-tags a")]
    return ScpDetailItem(
        link=link,
        detail=html,
        fetch_status="ok",
        http_status=200,
        tags=",".join(tag.strip() for tag in tags if tag.strip()),
        rating=parse_rating(page_html),
    )
