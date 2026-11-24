# -*- coding: utf-8 -*-
import scrapy


class ScpBaseItem(scrapy.Item):
    index = scrapy.Field()
    link = scrapy.Field()
    title = scrapy.Field()
    scp_type = scrapy.Field()
    sub_scp_type = scrapy.Field()
    author = scrapy.Field()
    created_time = scrapy.Field()
    source = scrapy.Field()


class ScpTagItem(scrapy.Item):
    link = scrapy.Field()
    title = scrapy.Field()
    tags = scrapy.Field()


class ScpDetailItem(scrapy.Item):
    link = scrapy.Field()
    detail = scrapy.Field()
    not_found = scrapy.Field()
    tags = scrapy.Field()
    rating = scrapy.Field()
    download_type = scrapy.Field()
    http_status = scrapy.Field()
    fetch_status = scrapy.Field()
    children = scrapy.Field()
    title = scrapy.Field()
    kind = scrapy.Field()
