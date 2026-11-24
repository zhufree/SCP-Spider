from contextlib import closing
from pathlib import Path
import json
import sqlite3
import tempfile
import unittest

from export import CATEGORY_SQL, DETAIL_SQL, export_release, validate_release
from scrapy_spider.catalog import CatalogSource, finish_sources, load_type11_legacy
from scrapy_spider.links import canonical_link
from scrapy_spider.pipelines import upsert_category
from work_schema import DAY, WORK_VERSION, migrate_work


class WorkSchemaTest(unittest.TestCase):
    def test_canonical_link(self):
        self.assertEqual(canonical_link('https://SCP-WIKI-CN.WIKIDOT.COM/Case/?a=1#x'), '/case')
        self.assertEqual(canonical_link('/SCP-CN-2901'), '/scp-cn-2901')
        self.assertEqual(canonical_link('/TAG/%e7%99%BE/#pages'), '/tag/%E7%99%BE')
        for invalid in ('//evil.com/x', '///x', 'https://scp-wiki-cn.wikidot.com.evil.com/a', '/'):
            self.assertEqual(canonical_link(invalid), '')

    def test_migration_and_release(self):
        for expanded in (False, True):
            with self.subTest(expanded=expanded), tempfile.TemporaryDirectory() as directory:
                category, detail, work = (Path(directory) / name for name in ('category', 'detail', 'work'))
                with closing(sqlite3.connect(category)) as connection, connection:
                    connection.execute(CATEGORY_SQL)
                    if expanded:
                        connection.execute('ALTER TABLE scps ADD rating INTEGER')
                    connection.executemany('''INSERT INTO scps(_index,title,link,scp_type,sub_scp_type)
                        VALUES (?,?,?,?,?)''', [(9, 'later', '/SAME', 7, 'A'), (2, 'first', '/same', 7, 'A'),
                        (3, 'second', '/same', 7, 'B'), (8, 'lost', '/scp-l001', 1, None),
                        (5, 'joke', '/pending', 3, None)])
                with closing(sqlite3.connect(detail)) as connection, connection:
                    connection.execute(DETAIL_SQL)
                    if expanded:
                        connection.execute('ALTER TABLE scp_detail ADD updated_at INTEGER')
                    connection.executemany('INSERT INTO scp_detail(link,detail,tags) VALUES (?,?,?)',
                        [(f'/page-{index}', '<div id="page-content">X</div>', 'a, b') for index in range(30)]
                        + [('/missing', 'null', None)])
                with closing(sqlite3.connect(work)) as connection:
                    migrate_work(connection, category, detail, now=100)
                    before = list(connection.iterdump())
                    migrate_work(connection, category, detail, now=200)
                    self.assertEqual(list(connection.iterdump()), before)
                    stats, = connection.execute('SELECT stats_json FROM crawl_run').fetchone()
                    self.assertEqual(json.loads(stats)['catalog_key_collisions'], 1)
                    self.assertEqual(connection.execute('PRAGMA user_version').fetchone(), (WORK_VERSION,))
                    self.assertEqual(connection.execute('SELECT count(*) FROM crawl_run').fetchone(), (1,))
                    due = [value for value, in connection.execute('SELECT next_check_at FROM page WHERE fetch_status="ok" ORDER BY 1')]
                    self.assertEqual([(value-100)//DAY for value in due], list(range(30)))
                export_id = export_release(work, category, detail, now=300)
                with closing(sqlite3.connect(category)) as connection:
                    validate_release(connection, 'scps', 'ScpDatabase-2.json')
                    self.assertEqual(connection.execute('SELECT _index,title,sub_scp_type FROM scps ORDER BY _id').fetchall(),
                        [(100001, 'lost', ''), (0, 'joke', ''), (0, 'first', 'A'), (1, 'second', 'B')])
                    self.assertEqual(connection.execute("SELECT value FROM spider_meta WHERE key='export_id'").fetchone(), (export_id,))
                with closing(sqlite3.connect(detail)) as connection:
                    validate_release(connection, 'scp_detail', 'DetailDatabase-2.json')
                    self.assertEqual(connection.execute("SELECT value FROM spider_meta WHERE key='export_id'").fetchone(), (export_id,))
                    self.assertEqual(connection.execute("SELECT detail,not_found FROM scp_detail WHERE link='/missing'").fetchone(), ('null', 1))
                    self.assertIsNone(connection.execute("SELECT detail FROM scp_detail WHERE link='/pending'").fetchone())

                    connection.execute("UPDATE scp_detail SET link='/MISSING' WHERE link='/missing'")
                    with self.assertRaisesRegex(ValueError, "lowercase path"):
                        validate_release(connection, 'scp_detail', 'DetailDatabase-2.json')

    def test_upgrade_existing_work_database(self):
        with closing(sqlite3.connect(':memory:')) as connection:
            migrate_work(connection, now=0)
            with connection:
                connection.execute('PRAGMA user_version=1')
                connection.executescript("""
                    INSERT INTO catalog_entry(id, link, scp_type, title, sort_key, source, first_seen_run, last_seen_run)
                        VALUES (1, '/Case', 3, 'first', 1, 'a', 1, 1),
                               (2, '/case', 3, 'second', 2, 'b', 2, 2);
                    INSERT INTO catalog_membership VALUES (1, 'a', 1, NULL), (2, 'b', 2, NULL);
                    INSERT INTO page(link, kind, first_seen_at, detail, last_fetched_at)
                        VALUES ('/Case', 'article', 0, 'body', 1),
                               ('/case', 'article', 0, NULL, NULL),
                               ('/CASE/Offset/1', 'child', 0, NULL, NULL);
                    INSERT INTO page_tag VALUES ('/Case', 'tag');
                    INSERT INTO page_child VALUES ('/Case', '/CASE/Offset/1', 0), ('/case', '/CASE/Offset/1', 1);
                    INSERT INTO meta VALUES ('change_feed:page:/Case', '1');
                """)
            migrate_work(connection)
            self.assertEqual(connection.execute('SELECT link, title FROM catalog_entry').fetchall(), [('/case', 'first')])
            self.assertEqual(connection.execute('SELECT entry_id, source FROM catalog_membership ORDER BY source').fetchall(),
                             [(1, 'a'), (1, 'b')])
            self.assertEqual(connection.execute("SELECT detail FROM page WHERE link='/case'").fetchone(), ('body',))
            self.assertEqual(connection.execute('SELECT * FROM page_tag').fetchall(), [('/case', 'tag')])
            self.assertEqual(connection.execute('SELECT * FROM page_child').fetchall(), [('/case', '/case/offset/1', 0)])
            self.assertEqual(connection.execute("SELECT key FROM meta WHERE key GLOB 'change_feed:page:*'").fetchall(),
                             [('change_feed:page:/case',)])
            before = list(connection.iterdump())
            migrate_work(connection)
            self.assertEqual(list(connection.iterdump()), before)

    def test_branch_label_migration_merges_memberships_and_exports_contract_label(self):
        with tempfile.TemporaryDirectory() as directory:
            work, category, detail = (Path(directory) / name for name in ('work', 'category', 'detail'))
            with closing(sqlite3.connect(work)) as connection:
                migrate_work(connection, now=0)
                with connection:
                    connection.execute('PRAGMA user_version=2')
                    for run, source, label, title in (
                        (2, '/old', '德国分部', 'Old title'),
                        (3, '/scp-international', '德语分部', 'Site title'),
                    ):
                        upsert_category(connection, dict(link='/scp-100-de', scp_type=23,
                            sub_scp_type=label+'-series', title=title, index=10, source=source), run, run)
                    upsert_category(connection, dict(link='/scp-101-de', scp_type=23,
                        sub_scp_type='德语分部-joke', title='Joke', index=20), 3, 3)
                migrate_work(connection, now=4)
                self.assertEqual(connection.execute('''SELECT sub_scp_type, title, first_seen_run, last_seen_run
                    FROM catalog_entry ORDER BY link''').fetchall(),
                    [('德国分部-series', 'Site title', 2, 3), ('德国分部-joke', 'Joke', 3, 3)])
                self.assertEqual(connection.execute('''SELECT catalog_membership.source, catalog_membership.last_seen_run
                    FROM catalog_membership JOIN catalog_entry ON entry_id=id
                    WHERE link='/scp-100-de' ORDER BY catalog_membership.last_seen_run''').fetchall(),
                    [('/old', 2), ('/scp-international', 3)])
                before = list(connection.iterdump())
                migrate_work(connection, now=5)
                self.assertEqual(list(connection.iterdump()), before)
            export_release(work, category, detail)
            with closing(sqlite3.connect(category)) as output:
                self.assertEqual(output.execute("SELECT sub_scp_type FROM scps ORDER BY _index").fetchall(),
                    [('德国分部-series',), ('德国分部-joke',)])

    def test_type11_legacy_is_exported_and_yields_to_live_membership(self):
        entries = load_type11_legacy()
        legacy = {entry['link']: entry['title'] for entry in entries}
        self.assertEqual(len(legacy), len(entries))
        self.assertIn('/canon-hub', legacy)
        self.assertTrue(all(canonical_link(link) == link and link == link.lower() for link in legacy))
        with tempfile.TemporaryDirectory() as directory:
            work, category, detail = (Path(directory) / name for name in ('work', 'category', 'detail'))
            with closing(sqlite3.connect(work)) as connection:
                migrate_work(connection, now=0)
                source = '/series-archive'
                sources = {source: CatalogSource(11, {source}, {source})}

                def add_site_row(link, title, sort_key, run):
                    upsert_category(connection, dict(link=link, scp_type=11, sub_scp_type='', title=title,
                        index=sort_key, source=source), run, run)

                add_site_row('/live-series-entry', 'Always live', 30, 2)
                self.assertEqual(finish_sources(connection, sources, 2, now=2), {})
                self.assertEqual(connection.execute("SELECT title, source FROM catalog_entry WHERE link='/canon-hub'").fetchone(),
                    (legacy['/canon-hub'], 'legacy'))
                add_site_row('/live-series-entry', 'Always live', 30, 3)
                add_site_row('/canon-hub', 'Site title', 20, 3)
                finish_sources(connection, sources, 3, now=3)
                self.assertEqual(connection.execute("SELECT title, source FROM catalog_entry WHERE link='/canon-hub'").fetchone(),
                    ('Site title', source))
                add_site_row('/live-series-entry', 'Always live', 30, 4)
                add_site_row('/another-live-series', 'Also live', 40, 4)
                self.assertEqual(finish_sources(connection, sources, 4, now=4), {})
                self.assertEqual(connection.execute("""SELECT title, source, removed_at
                    FROM catalog_entry WHERE link='/canon-hub'""").fetchone(), (legacy['/canon-hub'], 'legacy', None))
                self.assertEqual(connection.execute("""SELECT count(*), count(DISTINCT sort_key), min(sort_key)
                    FROM catalog_entry WHERE source='legacy' AND removed_at IS NULL""").fetchone(),
                    (len(legacy), len(legacy), 41))
                self.assertEqual(connection.execute("SELECT source FROM catalog_source").fetchall(), [(source,)])
                connection.commit()
            export_release(work, category, detail)
            with closing(sqlite3.connect(category)) as output:
                exported = output.execute("SELECT _index, link, title FROM scps WHERE scp_type=11 ORDER BY _index").fetchall()
                self.assertEqual([index for index, _, _ in exported], list(range(len(legacy) + 2)))
                self.assertEqual({link: title for _, link, title in exported[2:]}, legacy)
