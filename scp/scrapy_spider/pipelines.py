# -*- coding: utf-8 -*-
import logging
import sqlite3
import time

from db_constants import ensure_databases
from .items import ScpBaseItem, ScpDetailItem
from .links import normalize_link
from .page_meta import object_class_from_tags, parse_created_at, snippet_from_html, split_tags
from .spiders.constants import CATE_DB_NAME, DETAIL_DB_NAME, TEST_DB_NAME

logger = logging.getLogger(__name__)


def _value(item, key, default=""):
    if key not in item or item[key] is None:
        return default
    return item[key]


def _optional_int(item, key):
    if key not in item or item[key] is None or item[key] == "":
        return None
    return int(item[key])


def upsert_category(cursor, item, updated_at=None):
    link = normalize_link(_value(item, "link"))
    if not link:
        return False
    if updated_at is None:
        updated_at = int(time.time())
    created_time = _value(item, "created_time")
    cursor.execute(
        '''
        INSERT INTO scps (
          _index, title, link, scp_type, sub_scp_type, author, created_time, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(link, scp_type) DO UPDATE SET
          _index = excluded._index,
          title = excluded.title,
          sub_scp_type = excluded.sub_scp_type,
          author = CASE
            WHEN excluded.author IS NOT NULL AND excluded.author != '' THEN excluded.author
            ELSE scps.author
          END,
          created_time = CASE
            WHEN excluded.created_time IS NOT NULL AND excluded.created_time != '' THEN excluded.created_time
            ELSE scps.created_time
          END,
          created_at = COALESCE(excluded.created_at, scps.created_at),
          updated_at = CASE
            WHEN scps.title IS NOT excluded.title
              OR scps._index IS NOT excluded._index
              OR IFNULL(scps.author, '') IS NOT IFNULL(excluded.author, '')
              OR IFNULL(scps.created_time, '') IS NOT IFNULL(excluded.created_time, '')
              OR IFNULL(scps.sub_scp_type, '') IS NOT IFNULL(excluded.sub_scp_type, '')
            THEN excluded.updated_at
            ELSE COALESCE(scps.updated_at, excluded.updated_at)
          END
        ''',
        (
            int(_value(item, "index", 0) or 0),
            _value(item, "title") or link,
            link,
            int(_value(item, "scp_type", 0) or 0),
            _value(item, "sub_scp_type"),
            _value(item, "author"),
            created_time,
            parse_created_at(created_time),
            updated_at,
        ),
    )
    _copy_page_onto_scps(cursor, link)
    return True


def ensure_detail_row(cursor, link):
    cursor.execute("INSERT OR IGNORE INTO scp_detail (link) VALUES (?)", (link,))


def upsert_detail(detail_cursor, category_cursor, item, updated_at=None):
    """Write the article, then copy list fields onto every catalog row for this link."""
    link = normalize_link(_value(item, "link"))
    if not link:
        return False
    if updated_at is None:
        updated_at = int(time.time())
    detail = _value(item, "detail")
    tags = _value(item, "tags")
    not_found = int(_value(item, "not_found", 0) or 0)
    previous = detail_cursor.execute(
        "SELECT detail, tags, not_found FROM scp_detail WHERE link = ?",
        (link,),
    ).fetchone()
    detail_cursor.execute(
        '''
        INSERT INTO scp_detail (link, detail, not_found, tags, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(link) DO UPDATE SET
          detail = excluded.detail,
          not_found = excluded.not_found,
          tags = excluded.tags,
          updated_at = CASE
            WHEN IFNULL(scp_detail.detail, '') IS NOT IFNULL(excluded.detail, '')
              OR IFNULL(scp_detail.tags, '') IS NOT IFNULL(excluded.tags, '')
              OR IFNULL(scp_detail.not_found, 0) IS NOT IFNULL(excluded.not_found, 0)
            THEN excluded.updated_at
            ELSE COALESCE(scp_detail.updated_at, excluded.updated_at)
          END
        ''',
        (link, detail, not_found, tags, updated_at),
    )
    changed = previous is None or (previous[0] or "") != detail or (previous[1] or "") != tags or (previous[2] or 0) != not_found
    if changed and not not_found:
        _save_page_meta(
            category_cursor,
            link,
            tags=tags,
            rating=_optional_int(item, "rating"),
            snippet=snippet_from_html(detail),
            updated_at=updated_at,
        )
    elif changed:
        category_cursor.execute(
            "UPDATE scps SET updated_at = ? WHERE link = ?",
            (updated_at, link),
        )
    return True


def _save_page_meta(cursor, link, tags, rating, snippet, updated_at):
    object_class = object_class_from_tags(tags)
    cursor.execute(
        '''
        INSERT INTO scp_page (link, rating, object_class, snippet, tags, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(link) DO UPDATE SET
          rating = COALESCE(excluded.rating, scp_page.rating),
          object_class = COALESCE(excluded.object_class, scp_page.object_class),
          snippet = CASE
            WHEN excluded.snippet IS NOT NULL AND excluded.snippet != '' THEN excluded.snippet
            ELSE scp_page.snippet
          END,
          tags = excluded.tags,
          updated_at = excluded.updated_at
        ''',
        (link, rating, object_class, snippet, tags, updated_at),
    )
    cursor.execute("DELETE FROM scp_tag WHERE link = ?", (link,))
    tag_rows = [(link, tag) for tag in split_tags(tags)]
    if tag_rows:
        cursor.executemany("INSERT INTO scp_tag (link, tag) VALUES (?, ?)", tag_rows)
    _copy_page_onto_scps(cursor, link)


def _copy_page_onto_scps(cursor, link):
    cursor.execute(
        '''
        UPDATE scps SET
          rating = (SELECT rating FROM scp_page WHERE scp_page.link = scps.link),
          object_class = (SELECT object_class FROM scp_page WHERE scp_page.link = scps.link),
          snippet = (SELECT snippet FROM scp_page WHERE scp_page.link = scps.link),
          tags = (SELECT tags FROM scp_page WHERE scp_page.link = scps.link),
          updated_at = MAX(
            IFNULL(updated_at, 0),
            IFNULL((SELECT updated_at FROM scp_page WHERE scp_page.link = scps.link), 0)
          )
        WHERE link = ? AND EXISTS (SELECT 1 FROM scp_page WHERE scp_page.link = ?)
        ''',
        (link, link),
    )


class ScpSpiderPipeline(object):
    def open_spider(self, spider):
        ensure_databases()
        self._pending = 0
        self.cate_con = sqlite3.connect(CATE_DB_NAME)
        self.detail_con = sqlite3.connect(DETAIL_DB_NAME)
        self.test_con = sqlite3.connect(TEST_DB_NAME)
        self.cate_cur = self.cate_con.cursor()
        self.detail_cur = self.detail_con.cursor()
        self.test_cur = self.test_con.cursor()

    def close_spider(self, spider):
        self._commit()
        self.cate_con.close()
        self.detail_con.close()
        self.test_con.close()

    def _commit(self):
        self.cate_con.commit()
        self.detail_con.commit()
        self.test_con.commit()
        self._pending = 0

    def process_item(self, item, spider):
        try:
            if isinstance(item, ScpDetailItem):
                if spider.name == "test":
                    upsert_detail(self.test_cur, self.test_cur, item)
                else:
                    upsert_detail(self.detail_cur, self.cate_cur, item)
            elif isinstance(item, ScpBaseItem):
                if spider.name == "test":
                    if upsert_category(self.test_cur, item):
                        ensure_detail_row(self.test_cur, normalize_link(item["link"]))
                else:
                    link = normalize_link(item.get("link"))
                    if upsert_category(self.cate_cur, item):
                        ensure_detail_row(self.detail_cur, link)
            self._pending += 1
            if self._pending >= 50:
                self._commit()
        except Exception:
            logger.exception("failed to write item %s", item.get("link") if hasattr(item, "get") else item)
            raise
        return item
