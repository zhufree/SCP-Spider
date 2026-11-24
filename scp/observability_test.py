from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from scrapy import Request, Spider
from scrapy.crawler import Crawler
from scrapy.http import HtmlResponse
from twisted.internet.defer import succeed
from twisted.internet.task import Clock

from core import crawl_this_spider
from scrapy_spider.middlewares import RetryAfterMiddleware


class ObservabilityTest(TestCase):
    def test_retry_after_requeues_and_holds_only_target_slot(self):
        crawler = Crawler(Spider, {'REQUEST_FINGERPRINTER_IMPLEMENTATION': '2.7'})
        spider = Spider.from_crawler(crawler, name='detail')
        clock = Clock()
        slot = SimpleNamespace(delay=0.5, latercall=clock.callLater(0.5, lambda: self.fail('old timer ran')))
        other = SimpleNamespace(delay=0.2, latercall=None)
        resumed = []
        downloader = SimpleNamespace(slots={'site': slot, 'other': other},
                                     _process_queue=lambda _, current: resumed.append(current))
        crawler.engine = SimpleNamespace(downloader=downloader)
        middleware = RetryAfterMiddleware.from_crawler(crawler)
        middleware.clock = clock
        middleware.now = clock.seconds
        request = Request('https://scp-wiki-cn.wikidot.com/scp-173', meta={'download_slot': 'site'})
        response = HtmlResponse(request.url, request=request, status=429, headers={'Retry-After': '5'})
        middleware.response_downloaded(response, request, spider)
        retry = middleware.process_response(request, response, spider)
        self.assertEqual(retry.url, request.url)
        self.assertTrue(retry.dont_filter)
        self.assertEqual(retry.meta['retry_times'], 1)
        self.assertEqual(slot.delay, 5)
        self.assertEqual(other.delay, 0.2)
        clock.advance(4)
        self.assertEqual(resumed, [])
        clock.advance(1)
        self.assertEqual(resumed, [slot])
        self.assertEqual(slot.delay, 0.5)
        request.meta['link'] = '/scp-173'
        spider.retry_budget = 1
        self.assertIsNotNone(middleware.process_response(request, response, spider))
        self.assertEqual(spider.retry_budget, 0)
        self.assertIs(middleware.process_response(request, response, spider), response)

    def test_core_returns_partial_failure(self):
        crawler = SimpleNamespace(spider=SimpleNamespace(run_exit_code=2))
        with patch('scrapy.crawler.CrawlerProcess') as process:
            process.return_value.create_crawler.return_value = crawler
            process.return_value.crawl.return_value = succeed(None)
            self.assertEqual(crawl_this_spider('test'), 2)
