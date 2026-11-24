from contextlib import closing
from pathlib import Path
import json
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest

from twisted.internet.task import Clock

from scrapy_spider.items import ScpBaseItem
from scrapy_spider.pipelines import ScpSpiderPipeline
from work_schema import migrate_work


class PipelineTest(unittest.TestCase):
    def test_item_savepoint_and_timed_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'work.db'
            with closing(sqlite3.connect(path)) as connection:
                migrate_work(connection)
                connection.execute("""CREATE TRIGGER fail_item BEFORE INSERT ON page WHEN NEW.link='/bad'
                    BEGIN SELECT RAISE(ABORT, 'injected'); END""")
            spider = SimpleNamespace(name='main', work_path=path)
            pipeline = ScpSpiderPipeline()
            pipeline.open_spider(spider)
            pipeline.clock = Clock()
            try:
                with self.assertLogs('scrapy_spider.pipelines', level='ERROR'), self.assertRaises(sqlite3.IntegrityError):
                    pipeline.process_item(ScpBaseItem(link='/bad', title='bad', index=0, scp_type=3), spider)
                self.assertEqual(spider.item_failures, 1)
                self.assertEqual(pipeline.connection.execute('SELECT count(*) FROM catalog_entry').fetchone(), (0,))
                self.assertEqual(pipeline.connection.execute('SELECT count(*) FROM page').fetchone(), (0,))
                pipeline.process_item(ScpBaseItem(link='/good', title='good', index=1, scp_type=3), spider)
                with closing(sqlite3.connect(path)) as reader:
                    self.assertEqual(reader.execute('SELECT count(*) FROM page').fetchone(), (0,))
                    pipeline.clock.advance(5)
                    self.assertEqual(reader.execute('SELECT link FROM page').fetchall(), [('/good',)])
            finally:
                pipeline.close_spider(spider)
            self.assertEqual(spider.run_exit_code, 2)
            with closing(sqlite3.connect(path)) as reader:
                status, stats = reader.execute('SELECT status,stats_json FROM crawl_run WHERE spider="main"').fetchone()
                self.assertEqual(status, 'partial')
                stats = json.loads(stats)
                self.assertEqual(stats['item_failures'], 1)
                self.assertEqual(stats['request_count'], 0)
                self.assertEqual(stats['download_latency_seconds']['count'], 0)
                self.assertEqual(stats['response_body_bytes']['count'], 0)
                self.assertEqual((stats['http_429'], stats['http_503']), (0, 0))
                self.assertGreater(stats['write_seconds'], 0)
                self.assertEqual(stats['write_commits'], 1)
