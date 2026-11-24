from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from export import export_release
from parts import metadata, parts_merge, parts_plan
from release import sha256
from scrapy_spider.contract import catalog_part, page_owners, part_spec
from scrapy_spider.items import ScpBaseItem, ScpDetailItem
from scrapy_spider.pipelines import upsert_category, upsert_detail
from scrapy_spider.spiders.scp_spider import ScpDetailSpider, ScpOffsetSpider
from work_schema import migrate_work, readonly


def add_entry(source, link, scp_type, subtype="", body=None):
    upsert_category(source, ScpBaseItem(link=link, title=link, index=0, scp_type=scp_type,
                                      sub_scp_type=subtype), 1, 0)
    if body is not None:
        upsert_detail(source, ScpDetailItem(link=link, detail=body, tags="中,tag"), 0)


class PartsTest(TestCase):
    def test_partition_boundaries_and_types(self):
        cases = [
            ("/scp-001", 1, "", "scp-en-1"), ("/scp-1999", 1, "", "scp-en-1"),
            ("/scp-2000", 1, "", "scp-en-2"), ("/scp-10000", 1, "", "scp-en-6"),
            ("/scp-l12", 1, "", "scp-en-lost"), ("/scp-cn-4000", 2, "", "scp-cn-3"),
            ("/tale", 7, "F", "tales-en-a-f"), ("/tale", 7, "G", "tales-en-g-l"),
            ("/tale", 8, "R", "tales-cn-m-r"), ("/tale", 8, "0-9", "tales-cn-s-z"),
            ("/other", 100, "", "misc"),
        ]
        for link, scp_type, subtype, expected in cases:
            with self.subTest(link=link, scp_type=scp_type, subtype=subtype):
                self.assertEqual(catalog_part(link, scp_type, subtype), expected)
        for types, name in [
            (range(3, 7), "scp-extra"), (range(9, 13), "canon-series"),
            ((*range(13, 21), 24), "library"), ((21, 22), "wanderers"), ((23,), "international"),
        ]:
            self.assertTrue(all(catalog_part("/page", number, "") == name for number in types))
        self.assertEqual(part_spec("scp-en-6")[1]["range"], {"first": 10000, "last": 11999})
        with self.assertRaises(ValueError):
            part_spec("../misc")

    def test_shared_child_and_nested_cycle_follow_min_type(self):
        entries = [("/scp-001", 7, "A"), ("/scp-001", 1, ""), ("/tale", 8, "M"),
                   ("/child", 100, ""), ("/same", 8, "Z"), ("/same", 8, "A")]
        edges = [("/tale", "/child"), ("/scp-001", "/child"), ("/child", "/nested"),
                 ("/nested", "/child"), ("/orphan", "/unowned")]
        owners = page_owners(entries, edges)
        self.assertEqual(owners, page_owners(reversed(entries), reversed(edges)))
        self.assertEqual(owners["/same"], (8, "tales-cn-a-f"))
        self.assertEqual(owners["/nested"], (1, "scp-en-1"))
        self.assertNotIn("/unowned", owners)

    def test_export_digest_merge_and_inventory(self):
        with TemporaryDirectory() as directory:
            base = Path(directory)
            work = base / "work.db"
            with closing(sqlite3.connect(work)) as source, source:
                migrate_work(source, now=0)
                add_entry(source, "/scp-001", 1, body="<div>正文</div>")
                add_entry(source, "/scp-002", 1)
                add_entry(source, "/scp-2000", 1)
                source.execute("UPDATE catalog_entry SET removed_at=1 WHERE link='/scp-2000'")
                source.execute("UPDATE page SET fetch_status='gone' WHERE link='/scp-2000'")
                upsert_detail(source, ScpDetailItem(link="/odd", fetch_status="not_found"), 0)
                source.execute("INSERT INTO page_child VALUES ('/scp-001','/fragment:test',0)")
            counts = {p["part_id"]: p for p in parts_plan(work)["parts"]}
            self.assertEqual(counts["scp-en-1"]["coverage"], {"covered": 1, "expected": 3})
            self.assertEqual(counts["scp-en-2"]["coverage"], {"covered": 0, "expected": 0})
            self.assertEqual(counts["scp-en-1"]["payload_bytes"],
                             len("/scp-001<div>正文</div>中,tag".encode()) + 1)
            self.assertEqual(counts["misc"]["rows"], 1)

            full, merged = base / "full.db", base / "merged.db"
            first, second = base / "first", base / "second"
            export_release(work, base / "category.db", full, now=1, parts_dir=first, full_detail=True)
            export_release(work, base / "category2.db", base / "unused.db", now=1, parts_dir=second)
            self.assertFalse((base / "unused.db").exists())
            for path in first.glob("*.db"):
                other = second / path.name
                with closing(readonly(path)) as a, closing(readonly(other)) as b:
                    self.assertEqual(metadata(a)["content_digest"], metadata(b)["content_digest"])
                    self.assertEqual(metadata(a)["part_count"], "3")
                    self.assertEqual(a.execute("PRAGMA user_version").fetchone(), (0,))
                self.assertNotEqual(sha256(path), sha256(other))
            self.assertEqual(parts_merge(first, merged), 2)
            with closing(readonly(full)) as a, closing(readonly(merged)) as b:
                sql = "SELECT * FROM scp_detail ORDER BY link"
                self.assertEqual(a.execute(sql).fetchall(), b.execute(sql).fetchall())
                self.assertEqual(metadata(a), metadata(b))
                self.assertEqual(b.execute(sql).fetchone(), ("/odd", "null", 1, ""))
            (first / "detail-misc.db").unlink()
            with self.assertRaisesRegex(ValueError, "complete export"):
                parts_merge(first, merged)
            with closing(readonly(merged)) as b:
                self.assertEqual(b.execute("SELECT count(*) FROM scp_detail").fetchone(), (2,))

    def test_filter_respects_priority_due_window_and_budget(self):
        with closing(sqlite3.connect(":memory:")) as source:
            migrate_work(source, now=0)
            add_entry(source, "/scp-001", 1, body="old")
            add_entry(source, "/scp-2010", 1)
            add_entry(source, "/scp-2000", 1)
            add_entry(source, "/scp-cn-001", 2)
            source.execute("UPDATE page SET next_check_at=1 WHERE link='/scp-2010'")
            source.execute("UPDATE page SET next_check_at=2 WHERE link='/scp-2000'")
            source.execute("UPDATE page SET next_check_at=100 WHERE link='/scp-001'")
            spider = ScpDetailSpider(budget=1, parts="scp-en-2,scp-cn-1", types="1")
            spider.work_connection = source
            with patch("scrapy_spider.spiders.scp_spider.time.time", return_value=10):
                request, = spider.schedule_pages()
            self.assertEqual(request.meta["link"], "/scp-2010")
            self.assertEqual(spider.retry_budget, 0)
            self.assertEqual(spider.stats_counts["skipped_budget"], 1)
            self.assertEqual(spider.stats_counts["skipped_filter"], 1)

    def test_auto_fills_first_part_and_offset_follows_parent(self):
        with closing(sqlite3.connect(":memory:")) as source:
            migrate_work(source, now=0)
            add_entry(source, "/scp-001", 1)
            add_entry(source, "/scp-cn-001", 2, body="old")
            source.execute("INSERT INTO page_child VALUES ('/scp-cn-001','/fragment:cn',0)")
            source.execute("UPDATE page SET next_check_at=0 WHERE link='/scp-cn-001'")
            detail = ScpDetailSpider(parts="auto")
            offset = ScpOffsetSpider(parts="auto", types="2,100")
            for spider in (detail, offset):
                spider.work_connection = source
            with patch("scrapy_spider.spiders.scp_spider.time.time", return_value=10):
                self.assertEqual([r.meta["link"] for r in detail.schedule_pages()], ["/scp-001"])
                self.assertEqual(detail.stats_counts["auto_part"], "scp-en-1")
                self.assertEqual([r.meta["link"] for r in offset.schedule_pages()], ["/fragment:cn"])
                self.assertEqual(offset.stats_counts["auto_part"], "scp-cn-1")
                upsert_detail(source, ScpDetailItem(link="/scp-001", detail="new"), 0)
                self.assertTrue(list(detail.schedule_pages()))
                self.assertEqual(detail.stats_counts["auto_part"], "scp-cn-1")
                upsert_detail(source, ScpDetailItem(link="/fragment:cn", kind="child", fetch_status="not_found"), 0)
                self.assertEqual([r.meta["link"] for r in detail.schedule_pages()], ["/scp-cn-001"])
                self.assertIsNone(detail.stats_counts["auto_part"])
