# -*- coding: utf-8 -*-
import os
import sys
from pathlib import Path

SCP_DIR = Path(__file__).resolve().parent


def crawl_this_spider(spider_name, **options):
    if str(SCP_DIR) not in sys.path:
        sys.path.insert(0, str(SCP_DIR))
    os.environ["SCRAPY_SETTINGS_MODULE"] = "scrapy_spider.settings"
    from scrapy.crawler import CrawlerProcess
    from scrapy.utils.project import get_project_settings

    process = CrawlerProcess(get_project_settings())
    crawler = process.create_crawler(spider_name)
    failures = []
    process.crawl(crawler, **options).addErrback(failures.append)
    process.start()
    spider = getattr(crawler, 'spider', None)
    if failures or getattr(spider, 'hard_failure', False):
        return 1
    return getattr(spider, 'run_exit_code', 1)
