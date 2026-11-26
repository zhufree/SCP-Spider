from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from export import export_release
from parts import metadata, parts_merge, parts_plan
from release import sha256
from scrapy_spider.contract import page_owners, part_spec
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
    def test_fixed_part_contract(self):
        parts = [
            ("scp-en", "英文 SCP", [1]),
            ("tales-cn", "中文故事", [8]),
            ("scp-cn", "中文 SCP", [2]),
            ("creative", "英文故事与其他创作", [3, 4, 5, 6, 7, 9, 10, 11, 12, 21, 22]),
            ("library", "资料、竞赛与国际分部", [13, 14, 15, 16, 17, 18, 19, 20, 23, 24]),
        ]
        catalog = [(f"/page-{scp_type}", scp_type, "") for scp_type in range(1, 25)]
        catalog.extend([("/scp-l12", 1, ""), ("/scp-10000", 1, ""), ("/child", 100, "")])
        owners = page_owners(catalog, [])
        for order, (part_id, label, types) in enumerate(parts):
            with self.subTest(part_id=part_id):
                self.assertEqual(part_spec(part_id), (order, {"label": label, "scp_types": types, "range": {}}))
                self.assertEqual([scp_type for scp_type in range(1, 25)
                                  if owners[f"/page-{scp_type}"][1] == part_id], types)
        self.assertEqual(owners["/scp-l12"], owners["/scp-10000"])
        self.assertEqual(owners["/scp-l12"], (1, "scp-en"))
        self.assertNotIn("/child", owners)
        for old_id in ("scp-en-1", "scp-en-lost", "tales-cn-a-f", "misc", "../library"):
            with self.subTest(old_id=old_id), self.assertRaises(ValueError):
                part_spec(old_id)

    def test_shared_child_and_nested_cycle_follow_min_type(self):
        entries = [("/scp-001", 7, "A"), ("/scp-001", 1, ""), ("/tale", 8, "M"),
                   ("/child", 100, ""), ("/same", 8, "Z"), ("/same", 8, "A")]
        edges = [("/tale", "/child"), ("/scp-001", "/child"), ("/child", "/nested"),
                 ("/nested", "/child"), ("/orphan", "/unowned")]
        owners = page_owners(entries, edges)
        self.assertEqual(owners, page_owners(reversed(entries), reversed(edges)))
        self.assertEqual(owners["/same"], (8, "tales-cn"))
        self.assertEqual(owners["/nested"], (1, "scp-en"))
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
            plan = parts_plan(work)
            self.assertEqual(plan["parts_version"], 2)
            self.assertEqual(plan["size_targets_bytes"], {"maximum": 209_715_200})
            counts = {p["part_id"]: p for p in plan["parts"]}
            self.assertEqual(list(counts), ["scp-en", "tales-cn", "scp-cn", "creative", "library"])
            self.assertEqual(counts["scp-en"]["coverage"], {"covered": 1, "expected": 3})
            self.assertEqual(counts["scp-cn"]["coverage"], {"covered": 0, "expected": 0})
            self.assertEqual(counts["scp-en"]["payload_bytes"],
                             len("/scp-001<div>正文</div>中,tag".encode()) + 1)
            self.assertEqual(counts["library"]["rows"], 1)

            full, merged = base / "full.db", base / "merged.db"
            first, second = base / "first", base / "second"
            first.mkdir()
            (first / "detail-misc.db").touch()
            export_release(work, base / "category.db", full, now=1, parts_dir=first, full_detail=True)
            export_release(work, base / "category2.db", base / "unused.db", now=1, parts_dir=second)
            self.assertFalse((base / "unused.db").exists())
            self.assertEqual({path.name for path in first.glob("*.db")}, {f"detail-{part}.db" for part in counts})
            for path in first.glob("*.db"):
                other = second / path.name
                with closing(readonly(path)) as a, closing(readonly(other)) as b:
                    self.assertEqual(metadata(a)["content_digest"], metadata(b)["content_digest"])
                    self.assertEqual(metadata(a)["part_count"], "5")
                    self.assertEqual(a.execute("PRAGMA user_version").fetchone(), (0,))
                self.assertNotEqual(sha256(path), sha256(other))
            self.assertEqual(parts_merge(first, merged), 2)
            with closing(readonly(full)) as a, closing(readonly(merged)) as b:
                sql = "SELECT * FROM scp_detail ORDER BY link"
                self.assertEqual(a.execute(sql).fetchall(), b.execute(sql).fetchall())
                self.assertEqual(metadata(a), metadata(b))
                self.assertEqual(b.execute(sql).fetchone(), ("/odd", "null", 1, ""))
            (first / "detail-library.db").unlink()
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
            spider = ScpDetailSpider(budget=1, parts="scp-en,scp-cn", types="1")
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
            add_entry(source, "/cn-tale", 8, "0-9")
            add_entry(source, "/scp-cn-001", 2, body="old")
            source.execute("INSERT INTO page_child VALUES ('/scp-cn-001','/fragment:cn',0)")
            source.execute("UPDATE page SET next_check_at=0 WHERE link='/scp-cn-001'")
            detail = ScpDetailSpider(parts="auto")
            offset = ScpOffsetSpider(parts="auto", types="2,100")
            for spider in (detail, offset):
                spider.work_connection = source
            with patch("scrapy_spider.spiders.scp_spider.time.time", return_value=10):
                self.assertEqual([r.meta["link"] for r in detail.schedule_pages()], ["/scp-001"])
                self.assertEqual(detail.stats_counts["auto_part"], "scp-en")
                self.assertEqual([r.meta["link"] for r in offset.schedule_pages()], ["/fragment:cn"])
                self.assertEqual(offset.stats_counts["auto_part"], "scp-cn")
                upsert_detail(source, ScpDetailItem(link="/scp-001", detail="new"), 0)
                self.assertEqual([r.meta["link"] for r in detail.schedule_pages()], ["/cn-tale"])
                self.assertEqual(detail.stats_counts["auto_part"], "tales-cn")
                upsert_detail(source, ScpDetailItem(link="/cn-tale", detail="new"), 0)
                self.assertTrue(list(detail.schedule_pages()))
                self.assertEqual(detail.stats_counts["auto_part"], "scp-cn")
                upsert_detail(source, ScpDetailItem(link="/fragment:cn", kind="child", fetch_status="not_found"), 0)
                self.assertEqual([r.meta["link"] for r in detail.schedule_pages()], ["/scp-cn-001"])
                self.assertIsNone(detail.stats_counts["auto_part"])
