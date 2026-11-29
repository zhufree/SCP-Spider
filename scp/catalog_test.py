import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from scrapy import Request
from scrapy.http import HtmlResponse

from export import _catalog_rows
from scrapy_spider.catalog import finish_sources
from scrapy_spider.pipelines import ScpSpiderPipeline, upsert_category
from scrapy_spider.spiders.constants import ADDON_TAG_SOURCE
from scrapy_spider.spiders.parse_test import INTL_HTML
from scrapy_spider.spiders.scp_spider import ScpListSpider, ScpSinglePageSpider
from work_schema import migrate_work


FIXTURES = Path(__file__).with_name("fixtures")


class CatalogTest(TestCase):
    def setUp(self):
        self.work = sqlite3.connect(':memory:')
        self.addCleanup(self.work.close)
        migrate_work(self.work, now=0)

    def parse(self, spider, request, run, body, status=200):
        follow = []
        response = HtmlResponse(request.url, request=request, body=body.encode(), status=status, encoding='utf-8')
        for item in spider.parse(response):
            if isinstance(item, Request):
                follow.append(item)
            else:
                upsert_category(getattr(spider, 'work_connection', self.work), item, run, run)
        return follow

    def test_main_seeds_cover_single_and_single_stays_scoped(self):
        main = ScpListSpider()
        single = ScpSinglePageSpider()
        main_seeds = list(main.start_requests())
        single_seeds = list(single.start_requests())
        self.assertEqual(len(main_seeds), len(main.sources))
        self.assertEqual(len(single_seeds), len(single.sources))
        self.assertEqual(len(main_seeds), 51)
        self.assertEqual(len(single_seeds), 28)
        self.assertEqual({state.scp_type for state in single.sources.values()}, {14, 15, 16, 24})
        self.assertEqual(set(single.sources), {source for source, state in main.sources.items()
                                               if state.scp_type in (14, 15, 16, 24)})
        self.assertEqual([request.url for request in main_seeds[-28:]], [request.url for request in single_seeds])

    def test_addon_tag_paginates_and_defers_to_existing_catalog_entries(self):
        first = (FIXTURES / 'addon-tag.html').read_text(encoding='utf-8')
        second = """<div id="page-content"><div class="list-pages-box"><ol>
          <li><a href="/b-tag-only">第二页</a></li>
        </ol><div class="pager">page 2 of 2</div></div></div>"""
        reports_source = '/incident-reports-eye-witness-interviews-and-personal-logs'
        reports = """<div id="page-content">
          <div id="wiki-tab-0-0"><div class="list-pages-box"><ul>
            <li><a href="/listed-report">现有报告</a></li>
          </ul></div></div>
          <div id="wiki-tab-0-1"></div><div id="wiki-tab-0-2"></div><div id="wiki-tab-0-3"></div>
          <div id="wiki-tab-0-4"><div class="list-pages-box"><ul>
            <li><a href="/z-listed-addon">目录标题</a></li>
          </ul></div></div>
        </div>"""
        for run in (1, 2, 3):
            with self.subTest(run=run):
                spider = ScpListSpider()
                follow, = self.parse(spider, spider.catalog_request(ADDON_TAG_SOURCE), run, first)
                self.assertEqual(follow.meta['path'], ADDON_TAG_SOURCE + '/p/2')
                self.assertEqual(follow.meta['source'], ADDON_TAG_SOURCE)
                self.assertEqual(self.parse(spider, follow, run, second, status=503 if run > 1 else 200), [])
                if run < 3:
                    self.parse(spider, spider.catalog_request(reports_source), run, reports,
                               status=503 if run == 2 else 200)
                numbered = ''.join(f'<li><a href="/scp-{number}">SCP-{number}</a></li>'
                                   for number in range(173, 182))
                if run < 3:
                    numbered += '<li><a href="/scp-902">SCP-902</a></li>'
                # The complete series crawl drops SCP-902 in run 3, while the tag crawl is partial.
                self.parse(spider, spider.catalog_request('/scp-series'), run,
                           f'<div id="page-content"><ul>{numbered}</ul></div>')
                finish_sources(self.work, spider.sources, run, now=run)
                self.assertEqual(self.work.execute("""SELECT scp_type, expected_pages, fetched_pages,
                    item_count, complete FROM catalog_source WHERE source=?""", (ADDON_TAG_SOURCE,)).fetchone(),
                    (13, 2, 2, 5, 1) if run == 1 else (13, 2, 1, 4, 0))
                type13 = [(index, link, title, subtype) for index, title, link, scp_type, _, _, subtype
                          in _catalog_rows(self.work) if scp_type == 13]
                expected = [
                    (0, '/listed-report', '现有报告', 'lab_record'),
                    (1, '/z-listed-addon', '目录标题', 'addon'),
                    (2, '/a-tag-only', '标签新增', 'addon'),
                    (3, '/b-tag-only', '第二页', 'addon'),
                ]
                if run == 3:
                    expected.append((4, '/scp-902', '已有 SCP', 'addon'))
                self.assertEqual(type13, expected)

    def test_single_page_and_pager_parse_the_same_in_both_spiders(self):
        body = '<div id="page-title">短篇故事</div><div id="page-content"><div class="pager">Page 1 of 2</div></div>'
        for run, spider_class in enumerate((ScpSinglePageSpider, ScpListSpider), start=1):
            with self.subTest(spider=spider_class.name):
                spider = spider_class()
                request = next(request for request in spider.start_requests() if request.meta['path'] == '/short-stories')
                follow = self.parse(spider, request, run, body)
                self.assertEqual([request.meta['path'] for request in follow], ['/short-stories/p/2'])
                self.assertEqual(self.parse(spider, follow[0], run, body), [])
                self.assertEqual(self.work.execute("""SELECT link, title, sort_key FROM catalog_entry
                    WHERE scp_type=15 AND last_seen_run=? ORDER BY sort_key""", (run,)).fetchall(), [
                    ('/short-stories', '短篇故事', 1),
                    ('/short-stories/p/2', '短篇故事 2', 2),
                ])

    def test_merged_main_keeps_each_sources_completion_and_removals_independent(self):
        joke_source, single_source = '/joke-scps', '/short-stories'
        for failed_source in (joke_source, single_source):
            with self.subTest(failed_source=failed_source), TemporaryDirectory() as directory:
                work = str(Path(directory) / 'work.db')
                for count in (10, 9):
                    spider = ScpListSpider(work_path=work)
                    pipeline = ScpSpiderPipeline()
                    pipeline.open_spider(spider)
                    self.addCleanup(pipeline.connection.close)
                    success = count == 10
                    joke_status = 503 if not success and failed_source == joke_source else 200
                    single_status = 503 if not success and failed_source == single_source else 200
                    links = ''.join(f'<li><a href="/entry-{index}">Entry {index}</a></li>' for index in range(count))
                    self.parse(spider, spider.catalog_request(joke_source), pipeline.run_id,
                               f'<div id="page-content"><div class="content-panel"><ul>{links}</ul></div></div>',
                               status=joke_status)
                    body = (f'<div id="page-title">短篇故事</div><div id="page-content">'
                            f'<div class="pager">Page 1 of {count}</div></div>')
                    follow = self.parse(spider, spider.catalog_request(single_source), pipeline.run_id, body,
                                        status=single_status)
                    for request in follow:
                        self.parse(spider, request, pipeline.run_id, body)
                    pipeline.finish_run(spider, 'finished')
                    self.assertEqual(spider.run_exit_code, 0 if success else 2)

                with closing(sqlite3.connect(work)) as connection:
                    status, stats_json = connection.execute(
                        'SELECT status, stats_json FROM crawl_run WHERE id=?', (pipeline.run_id,)
                    ).fetchone()
                    self.assertEqual(status, 'partial')
                    stats = json.loads(stats_json)
                    self.assertIn('http_503', stats['catalog_anomalies'][failed_source]['reasons'])
                    for source in (joke_source, single_source):
                        self.assertEqual(stats['catalog_sources'][source]['complete'], source != failed_source)
                    removed = dict(connection.execute("""SELECT source, removed_at IS NOT NULL FROM catalog_entry
                        WHERE link IN ('/entry-9', '/short-stories/p/10')"""))
                    self.assertEqual(removed, {source: source != failed_source for source in (joke_source, single_source)})

    def jokes(self, run, count, pager='', destination=False):
        spider = ScpListSpider()
        request = spider.catalog_request('/joke-scps')
        links = ''.join(f'<li><a href="/entry-{index}">Entry {index}</a></li>' for index in range(count))
        follow = self.parse(spider, request, run, f'<div id="page-content"><div class="content-panel"><ul>{links}</ul></div>{pager}</div>')
        if destination:
            self.parse(spider, spider.catalog_request('/scp-ex'), run,
                       '<div id="page-content"><div class="content-panel"><ul><li><a href="/entry-9">New type</a></li></ul></div></div>')
        return follow, finish_sources(self.work, spider.sources, run, now=run)

    def test_complete_round_and_type_migration(self):
        self.jokes(1, 10)
        _, anomalies = self.jokes(2, 9, destination=True)
        self.assertEqual(anomalies, {})
        self.assertEqual(self.work.execute("SELECT scp_type,removed_at FROM catalog_entry WHERE link='/entry-9' ORDER BY scp_type").fetchall(), [(3, 2), (5, None)])

    def test_pager_uses_the_recovered_catalog_document(self):
        spider = ScpListSpider()
        request = spider.catalog_request('/joke-scps')
        body = '\x00<div id="page-content"><div class="pager">Page 1 of 2</div></div>'
        follow = self.parse(spider, request, 1, body)
        self.assertEqual([item.url for item in follow], [request.url + '/p/2'])
        self.assertEqual(spider.sources['/joke-scps'].anomalies, set())

    def test_named_pagers_use_label_and_schedule_all_pages(self):
        spider = ScpListSpider()
        request = spider.catalog_request('/scp-artwork-hub')
        body = """<div id="page-content">
          <div class="pager"><span class="pager-no">Page 1 of 4</span><a href="/scp-artwork-hub/cn_p/2">2</a></div>
          <div class="pager"><span class="pager-no">Page 1 of 2</span><a href="/scp-artwork-hub/en_p/2">2</a></div>
        </div>"""
        follow = self.parse(spider, request, 1, body)
        self.assertEqual([item.url.removeprefix(request.url) for item in follow],
                         ['/cn_p/2', '/cn_p/3', '/cn_p/4', '/en_p/2'])
        paginated = spider.catalog_request('/scp-artwork-hub/cn_p/2', '/scp-artwork-hub')
        body = body.replace('/scp-artwork-hub/en_p/2', '/scp-artwork-hub/cn_p/2/en_p/2')
        self.assertEqual(self.parse(spider, paginated, 1, body), [])
        self.assertEqual(spider.sources['/scp-artwork-hub'].anomalies, set())

    def test_story_series_archive_accepts_cards(self):
        spider = ScpListSpider()
        request = spider.catalog_request('/series-archive')
        body = """<div id="page-content"><div class="series-block">
          <div class="title"><a href="/story-hub">Story</a></div>
          <div class="metadata"><span class="odate">17 Aug 2026 13:34</span></div>
          <div class="footer">Author</div>
        </div></div>"""
        self.parse(spider, request, 1, body)
        self.assertEqual(self.work.execute("SELECT link, scp_type, author FROM catalog_entry").fetchall(),
                         [('/story-hub', 11, 'Author')])

    def test_story_series_description_is_not_a_creation_date(self):
        spider = ScpListSpider()
        request = spider.catalog_request('/series-archive-cn')
        body = """<div id="page-content"><div class="list-pages-box"><table>
          <tr><td><a href="/story-hub">Story</a></td><td>Author</td><td>Summary…</td></tr>
          <tr><td><a href="/dated-hub">Dated</a></td><td>Author</td><td>17 Aug 2026 13:34</td></tr>
        </table></div></div>"""
        self.parse(spider, request, 1, body)
        self.assertEqual(self.work.execute("SELECT created_time FROM catalog_entry ORDER BY sort_key").fetchall(),
                         [(None,), ('17 Aug 2026 13:34',)])

    def test_story_series_archive_includes_tagged_titles(self):
        spider = ScpListSpider()
        self.parse(spider, spider.catalog_request('/series-archive'), 1,
                   (FIXTURES / 'series-archive.html').read_text(encoding='utf-8'))
        self.assertEqual(self.work.execute("""SELECT link, title, sub_scp_type, sort_key FROM catalog_entry
            WHERE scp_type=11 ORDER BY sort_key""").fetchall(), [
            ('/making-2000-hub', '框体制造 中心页', '', 100000),
            ('/resurrection-new-faces-hub', '重生计划：新面貌', '', 100001),
        ])

    def parse_international_fixture(self, run, series2_status=200, first_series_body=None, hub_body=None):
        spider = ScpListSpider()
        request = spider.catalog_request('/scp-international')
        if hub_body is None:
            hub_body = (FIXTURES / 'scp-international.html').read_text(encoding='utf-8')
        follow = self.parse(spider, request, run, hub_body)
        self.assertEqual([request.meta['path'] for request in follow], ['/scp-series-jp', '/scp-series-jp-2'])
        for request, status in zip(follow, (200, series2_status)):
            body = (FIXTURES / (request.meta['path'][1:] + '.html')).read_text(encoding='utf-8')
            if first_series_body is not None and request.meta['path'] == '/scp-series-jp':
                body = first_series_body
            self.assertEqual(self.parse(spider, request, run, body, status=status), [])
        return finish_sources(self.work, spider.sources, run, now=run)

    def test_international_series_followed_and_index_pages_replaced(self):
        self.assertEqual(self.parse_international_fixture(1), {})
        self.assertEqual(self.work.execute("""SELECT link, title, sub_scp_type FROM catalog_entry
            WHERE scp_type=23 ORDER BY sort_key""").fetchall(), [
            ('/scp-001-fr', 'SCP-001-FR', '法国分部-series'),
            ('/scp-001-jp', 'SCP-001-JP - 等待解密[已锁]', '日本分部-series'),
            ('/scp-002-jp', 'SCP-002-JP - 稻穗', '日本分部-series'),
            ('/scp-100-jp', 'SCP-100-JP - 閣樓裡的小宇宙', '日本分部-series'),
            ('/scp-1000-jp', 'SCP-1000-JP - 示例', '日本分部-series'),
            ('/series-hub-jp', '连载作品-JP', '日本分部-other'),
        ])
        self.assertEqual(self.work.execute("""SELECT expected_pages, fetched_pages, item_count, complete
            FROM catalog_source WHERE source='/scp-international'""").fetchone(), (3, 3, 6, 1))

    def test_missing_international_series_page_marks_source_incomplete(self):
        self.parse_international_fixture(1)
        source = self.parse_international_fixture(2, series2_status=404)['/scp-international']
        self.assertFalse(source['complete'])
        self.assertEqual((source['expected_pages'], source['fetched_pages']), (3, 2))
        self.assertIn('missing_pages', source['reasons'])
        self.assertIn('http_404', source['reasons'])
        self.assertEqual(self.work.execute("SELECT removed_at FROM catalog_entry WHERE link='/scp-1000-jp'").fetchone(),
                         (None,))

    def test_international_series_count_drop_is_detected_per_page(self):
        self.parse_international_fixture(1)
        hub = (FIXTURES / 'scp-international.html').read_text(encoding='utf-8')
        hub = hub.replace('SCP-001-FR</a></li>', 'SCP-001-FR</a></li><li><a href="/scp-002-fr">SCP-002-FR</a></li>')
        body = (FIXTURES / 'scp-series-jp.html').read_text(encoding='utf-8')
        body = re.sub(r'<li><a href="/scp-002-jp".*?</li>', '', body)
        source = self.parse_international_fixture(2, first_series_body=body, hub_body=hub)['/scp-international']
        self.assertEqual(source['reasons'], ['series_item_count_drop:/scp-series-jp'])
        self.assertFalse(source['complete'])

    def parse_international_joke_fixture(self, run, status=200, omit_nested_list=False):
        spider = ScpListSpider()
        hub = (FIXTURES / 'scp-international-joke-jp.html').read_text(encoding='utf-8')
        follow = self.parse(spider, spider.catalog_request('/scp-international'), run, hub)
        self.assertEqual([request.meta['path'] for request in follow], ['/joke-scps-jp'])
        body = (FIXTURES / 'joke-scps-jp.html').read_text(encoding='utf-8')
        if omit_nested_list:
            body = re.sub(r'<ul>\s*<li><a href="/just-shut-up-and-give-me-fried-chicken".*?</ul>',
                          '', body, flags=re.S)
        self.assertEqual(self.parse(spider, follow[0], run, body, status=status), [])
        return finish_sources(self.work, spider.sources, run, now=run)

    def test_international_joke_replaces_index_and_preserves_list_titles(self):
        self.assertEqual(self.parse_international_joke_fixture(1), {})
        rows = dict(self.work.execute("""SELECT link, title FROM catalog_entry
            WHERE scp_type=23 AND sub_scp_type='日本分部-joke'"""))
        self.assertEqual(len(rows), 56)
        self.assertEqual(rows['/scp-one-half-jp-j'], 'SCP-1/2-JP-J - 半价')
        self.assertEqual(rows['/scp-325-jp-j'], '危险。绝对不要点进来。')
        self.assertEqual(rows['/jiraku-ogakuzu-yzkrt-proposal-j'], 'Jiraku/ogakuzu/yzkrt的"提"案')
        self.assertIsNone(self.work.execute("SELECT 1 FROM catalog_entry WHERE link='/joke-scps-jp'").fetchone())
        self.assertEqual(dict(self.work.execute("""SELECT link, sub_scp_type FROM catalog_entry
            WHERE link IN ('/scp-123-de-j', '/scp-123-pt')""")),
            {'/scp-123-de-j': '德国分部-joke', '/scp-123-pt': '葡萄牙语分部-series'})
        self.assertEqual(self.work.execute("""SELECT expected_pages, fetched_pages, item_count, complete
            FROM catalog_source WHERE source='/scp-international'""").fetchone(), (2, 2, 58, 1))

    def test_international_joke_failure_and_page_count_drop_are_incomplete(self):
        self.parse_international_joke_fixture(1)
        failed = self.parse_international_joke_fixture(2, status=503)['/scp-international']
        self.assertFalse(failed['complete'])
        self.assertEqual((failed['expected_pages'], failed['fetched_pages']), (2, 1))
        self.assertIn('http_503', failed['reasons'])
        dropped = self.parse_international_joke_fixture(3, omit_nested_list=True)['/scp-international']
        self.assertFalse(dropped['complete'])
        self.assertIn('joke_item_count_drop:/joke-scps-jp', dropped['reasons'])
        self.assertEqual(self.work.execute("SELECT removed_at FROM catalog_entry WHERE link=?",
            ('/jiraku-ogakuzu-yzkrt-proposal-j',)).fetchone(), (None,))

    def test_international_explained_expands_published_japanese_entries(self):
        spider = ScpListSpider()
        hub = """
          <div id="page-content">
            <ul class="yui-nav"><li><a><em>日本分部</em></a></li></ul>
            <div id="wiki-tab-0-0">
              <h1>已解明SCP系列</h1>
              <ul><li><a href="/scp-jp-ex">SCP-JP-EX</a></li></ul>
              <h1>其他</h1>
              <ul><li><a href="/scp-jp-ex">SCP-JP-EX</a></li></ul>
            </div>
          </div>
        """
        follow = self.parse(spider, spider.catalog_request('/scp-international'), 1, hub)
        self.assertEqual([request.meta['path'] for request in follow], ['/scp-jp-ex'])
        body = (FIXTURES / 'scp-jp-ex.html').read_text(encoding='utf-8')
        self.assertEqual(self.parse(spider, follow[0], 1, body), [])
        self.assertEqual(finish_sources(self.work, spider.sources, 1, now=1), {})
        self.assertEqual(self.work.execute("""SELECT link, title, sub_scp_type FROM catalog_entry
            WHERE scp_type=23 ORDER BY sort_key""").fetchall(), [
            ('/fennecist-s-proposal', 'Fennecist的提案 - 无题', '日本分部-other'),
            ('/scp-500-jp-ex', 'SCP-500-JP-EX - 特效药', '日本分部-other'),
            ('/scp-1728-jp-ex', 'SCP-1728-JP-EX - う', '日本分部-other'),
        ])
        self.assertEqual(self.work.execute("""SELECT expected_pages, fetched_pages, item_count, complete
            FROM catalog_source WHERE source='/scp-international'""").fetchone(), (2, 2, 3, 1))

    def test_missing_page_drop_and_invalid_pager_do_not_remove(self):
        self.jokes(1, 10)
        for run, count, pager, reason, follow_count in (
            (2, 9, '<div class="pager"><a href="/joke-scps/p/2?x=1">Next</a></div>', 'missing_pages', 1),
            (3, 5, '', 'item_count_drop', 0),
            (4, 9, '<div class="pager-no">unexpected text</div>', 'invalid_pager', 0),
        ):
            follow, anomalies = self.jokes(run, count, pager)
            self.assertEqual(len(follow), follow_count)
            self.assertIn(reason, anomalies['/joke-scps']['reasons'])
            self.assertEqual(self.work.execute('SELECT count(*) FROM catalog_entry WHERE removed_at IS NOT NULL').fetchone(), (0,))

    def test_shared_link_retains_each_international_branch(self):
        spider = ScpListSpider()
        request = spider.catalog_request('/scp-international')
        self.parse(spider, request, 1, re.sub(r'href="/(?:scp-ru-001|id-tale)"', 'href="/shared"', INTL_HTML))
        self.assertEqual(self.work.execute("SELECT sub_scp_type FROM catalog_entry WHERE link='/shared' ORDER BY 1").fetchall(),
                         [('俄国分部-series',), ('印尼分部-tale',)])
