from datetime import datetime, timezone
import locale
import sqlite3
from unittest import TestCase
from unittest.mock import patch

from scrapy import Request
from scrapy.http import HtmlResponse

from scrapy_spider.items import ScpBaseItem
from scrapy_spider.page_meta import parse_created_at
from scrapy_spider.pipelines import upsert_category, upsert_detail
from scrapy_spider.spiders.scp_spider import ScpDetailSpider
from work_schema import DAY, ensure_page, migrate_work


class DetailTest(TestCase):
    def setUp(self):
        self.work = sqlite3.connect(':memory:')
        self.addCleanup(self.work.close)
        migrate_work(self.work, now=0)
        self.spider = ScpDetailSpider(budget=1)
        self.spider.work_connection = self.work
        self.url = 'https://scp-wiki-cn.wikidot.com/example'

    def fetch(self, now, status=200, rating=1, content=True, tags=('euclid', 'test')):
        body = '<div id="page-content">Text</div>' if content else ''
        if rating is not None:
            body += f'<div class="page-rate-widget-box"><span class="number">{rating}</span></div>'
        body += '<div class="page-tags">' + ''.join(f'<a>{tag}</a>' for tag in tags) + '</div>'
        response = HtmlResponse(self.url, status=status, body=body.encode(), request=Request(self.url))
        item, = self.spider.parse(response)
        return upsert_detail(self.work, item, now)

    def row(self, columns):
        return self.work.execute(f'SELECT {columns} FROM page WHERE link="/example"').fetchone()

    def test_recovery_and_rating_only_change(self):
        self.assertEqual(self.fetch(10), 'ok')
        self.assertEqual(self.fetch(20, 404), 'not_found')
        self.assertEqual(self.row('detail,miss_count,next_check_at'), ('null', 1, 20 + DAY))
        self.assertEqual(self.fetch(30), 'ok')
        self.assertEqual(self.fetch(40), 'ok')
        self.assertEqual(self.row('miss_count,last_changed_at,last_fetched_at'), (0, 30, 40))
        digest, = self.row('content_hash')
        self.assertEqual(self.fetch(50, rating=None), 'ok')
        self.assertEqual(self.row('content_hash,rating,last_changed_at'), (digest, None, 50))
        self.fetch(60, tags=('test',))
        self.assertEqual(self.work.execute('SELECT tag FROM page_tag').fetchall(), [('test',)])

    def test_backoff_and_gone(self):
        for moment, delay in ((10, 1), (20, 2)):
            self.assertEqual(self.fetch(moment, content=False), 'no_content')
            self.assertEqual(self.row('next_check_at,last_changed_at'), (moment + delay * DAY, None))
        upsert_category(self.work, ScpBaseItem(link='/example', index=0, title='Example', scp_type=3), 1, 10)
        self.work.execute('UPDATE catalog_entry SET removed_at=30')
        for moment, delay in ((30, 1), (40, 3), (50, 7)):
            self.assertEqual(self.fetch(moment, 404), 'not_found')
            self.assertEqual(self.row('next_check_at'), (moment + delay * DAY,))
        self.assertEqual(self.fetch(60, 404), 'gone')
        self.assertEqual(self.row('next_check_at,fail_count,miss_count'), (None, 0, 4))

    def test_due_priority_and_budget(self):
        self.fetch(10)
        self.work.execute('UPDATE page SET next_check_at=0')
        ensure_page(self.work, '/new', 'article', 100)
        ensure_page(self.work, '/future', 'article', 300)
        with patch('scrapy_spider.spiders.scp_spider.time.time', return_value=200):
            request, = self.spider.schedule_pages()
        self.assertTrue(request.url.endswith('/new'))

    def test_english_month_under_non_english_locale(self):
        previous = locale.setlocale(locale.LC_TIME)
        self.addCleanup(locale.setlocale, locale.LC_TIME, previous)
        expected = int(datetime(2026, 6, 21, 15, tzinfo=timezone.utc).timestamp())
        try:
            locale.setlocale(locale.LC_TIME, 'fr_FR.UTF-8')
        except locale.Error:
            with patch('locale.nl_langinfo', return_value='juin'):
                self.assertEqual(parse_created_at('21 Jun 2026, 15:00'), expected)
            return
        self.assertEqual(parse_created_at('21 Jun 2026, 15:00'), expected)

    def test_feed_coverage_priority_and_budget(self):
        from pathlib import Path
        from scrapy_spider.change_feed import CHECKPOINT, apply_feed, parse_feed

        body = Path(__file__).with_name('fixtures').joinpath('site-changes.xml').read_bytes()
        built, entries = parse_feed(body)
        self.assertEqual(entries[0], ('/changed', built - 62))
        for link in ('/changed', '/older', '/due'):
            ensure_page(self.work, link, 'article', 0)
        self.work.execute("UPDATE page SET fetch_status='ok', next_check_at=0")
        self.work.execute("UPDATE page SET next_check_at=? WHERE link='/changed'", (built + DAY,))
        ensure_page(self.work, '/new', 'article', 0)
        self.assertEqual(apply_feed(self.work, body, built)['feed_status'], 'no_baseline')
        self.work.execute("UPDATE meta SET value=? WHERE key=?", (built - DAY, CHECKPOINT))
        self.assertEqual(apply_feed(self.work, body, built)['feed_status'], 'window_gap')
        self.work.execute("UPDATE meta SET value=? WHERE key=?", (built - 600, CHECKPOINT))
        self.assertEqual(apply_feed(self.work, body, built)['feed_promoted'], 1)
        self.spider.budget = 2
        with patch('scrapy_spider.spiders.scp_spider.time.time', return_value=built):
            requests = list(self.spider.schedule_pages())
        self.assertEqual([(r.meta['link'], r.priority) for r in requests], [('/new', 2), ('/changed', 1)])
        self.assertEqual(self.spider.stats_counts['skipped_budget'], 2)
        self.assertEqual(self.spider.retry_budget, 0)

    def test_offset_schedules_missing_bodies_only(self):
        from scrapy_spider.items import ScpDetailItem
        from scrapy_spider.spiders.scp_spider import ScpOffsetSpider

        parent = ScpDetailItem(link='/example', detail='<div>Parent</div>', tags='',
                               children=['/fragment:cached', '/fragment:pending', '/fragment:lost'])
        upsert_detail(self.work, parent, 10)
        upsert_detail(self.work, ScpDetailItem(link='/fragment:cached', detail='<div>Child</div>', tags=''), 10)
        self.work.execute("DELETE FROM page WHERE link='/fragment:lost'")
        parent['children'] = ['/fragment:must-not-be-added']
        with patch('scrapy_spider.pipelines.child_links') as parse_children:
            upsert_detail(self.work, parent, 20)
            parse_children.assert_not_called()
        offset = ScpOffsetSpider()
        offset.work_connection = self.work
        with patch('scrapy_spider.spiders.scp_spider.time.time', return_value=DAY * 2):
            links = [r.meta['link'] for r in offset.start_requests()]
        self.assertEqual(links, ['/fragment:pending', '/fragment:lost'])
        self.assertEqual(offset.stats_counts['skipped_cached_child'], 1)
