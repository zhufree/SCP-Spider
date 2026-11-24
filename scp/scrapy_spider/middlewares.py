from datetime import timezone
from email.utils import parsedate_to_datetime
from time import time

from scrapy import signals
from scrapy.downloadermiddlewares.retry import RetryMiddleware


def retry_after_seconds(value, now):
    if value is None:
        return None
    try:
        text = value.decode('ascii').strip()
        if text.isdecimal():
            return int(text)
        date = parsedate_to_datetime(text)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return max(0, date.timestamp() - now)
    except (TypeError, ValueError, OverflowError):
        return None


class RetryAfterMiddleware(RetryMiddleware):
    @classmethod
    def from_crawler(cls, crawler):
        from twisted.internet import reactor

        middleware = cls(crawler.settings)
        middleware.crawler = crawler
        middleware.clock = reactor
        middleware.now = time
        middleware.pauses = {}
        crawler.signals.connect(middleware.response_downloaded, signal=signals.response_downloaded)
        return middleware

    def response_downloaded(self, response, request, spider):
        if response.status not in (429, 503):
            return
        now = self.now()
        seconds = retry_after_seconds(response.headers.get('Retry-After'), now)
        downloader = self.crawler.engine.downloader
        key = request.meta.get('download_slot')
        slot = downloader.slots.get(key)
        if not seconds or slot is None:
            return
        deadline, original_delay = self.pauses.get(key, (now, slot.delay))
        deadline = max(deadline, now + seconds)
        self.pauses[key] = deadline, original_delay
        if slot.latercall and slot.latercall.active():
            slot.latercall.cancel()
        slot.delay = max(slot.delay, seconds)
        slot.latercall = self.clock.callLater(deadline - now, self._resume, downloader, spider, key, slot)
        self.crawler.stats.inc_value('retry_after/pauses')

    def _resume(self, downloader, spider, key, slot):
        _, slot.delay = self.pauses.pop(key)
        slot.latercall = None
        downloader._process_queue(spider, slot)

    def _retry(self, request, reason, spider):
        remaining = getattr(spider, 'retry_budget', None)
        if 'link' in request.meta and remaining is not None and remaining <= 0:
            self.crawler.stats.inc_value('retry/budget_exhausted')
            return None
        retry = super()._retry(request, reason, spider)
        if retry is not None and 'link' in request.meta and remaining is not None:
            spider.retry_budget -= 1
        return retry
