# -*- coding: utf-8 -*-
from pathlib import Path
import sqlite3

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"

CATE_DB_NAME = str(DATA_DIR / "scp_category_v2.db")
DETAIL_DB_NAME = str(DATA_DIR / "scp_detail_v2.db")
TEST_DB_NAME = str(DATA_DIR / "test_scp.db")

CREATE_DB_SCP_SQL = '''
CREATE TABLE IF NOT EXISTS scps(
  _id INTEGER PRIMARY KEY AUTOINCREMENT NOT NULL,
  _index INTEGER NOT NULL,
  title TEXT NOT NULL,
  link TEXT NOT NULL,
  scp_type INTEGER NOT NULL,
  author TEXT,
  created_time TEXT,
  sub_scp_type TEXT);
'''

CREATE_DB_DETAIL_SQL = '''
CREATE TABLE IF NOT EXISTS scp_detail(
  link TEXT PRIMARY KEY UNIQUE NOT NULL,
  not_found INTEGER,
  detail TEXT,
  tags TEXT);
'''

# Added for the Android list. Existing installs receive them via ALTER TABLE.
SCP_EXTRA_COLUMNS = (
    ("created_at", "INTEGER"),
    ("rating", "INTEGER"),
    ("object_class", "TEXT"),
    ("updated_at", "INTEGER"),
    ("tags", "TEXT"),
    ("snippet", "TEXT"),
)

CREATE_PAGE_SQL = '''
CREATE TABLE IF NOT EXISTS scp_page(
  link TEXT PRIMARY KEY NOT NULL,
  rating INTEGER,
  object_class TEXT,
  snippet TEXT,
  tags TEXT,
  updated_at INTEGER);
'''

CREATE_TAG_SQL = '''
CREATE TABLE IF NOT EXISTS scp_tag(
  link TEXT NOT NULL,
  tag TEXT NOT NULL,
  PRIMARY KEY(link, tag));
'''

# FTS5 lives in the category file. Android system SQLite only queries it when
# the build includes FTS5; the other tables still open without that module.
CREATE_FTS_SQL = '''
CREATE VIRTUAL TABLE IF NOT EXISTS scps_fts USING fts5(
  title, author, tags, snippet,
  content='scps',
  content_rowid='_id',
  tokenize='unicode61');
'''

FTS_TRIGGERS = (
    '''
    CREATE TRIGGER IF NOT EXISTS scps_fts_ai AFTER INSERT ON scps BEGIN
      INSERT INTO scps_fts(rowid, title, author, tags, snippet)
      VALUES (new._id, new.title, new.author, new.tags, new.snippet);
    END
    ''',
    '''
    CREATE TRIGGER IF NOT EXISTS scps_fts_ad AFTER DELETE ON scps BEGIN
      INSERT INTO scps_fts(scps_fts, rowid, title, author, tags, snippet)
      VALUES ('delete', old._id, old.title, old.author, old.tags, old.snippet);
    END
    ''',
    '''
    CREATE TRIGGER IF NOT EXISTS scps_fts_au AFTER UPDATE ON scps BEGIN
      INSERT INTO scps_fts(scps_fts, rowid, title, author, tags, snippet)
      VALUES ('delete', old._id, old.title, old.author, old.tags, old.snippet);
      INSERT INTO scps_fts(rowid, title, author, tags, snippet)
      VALUES (new._id, new.title, new.author, new.tags, new.snippet);
    END
    ''',
)


def ensure_databases():
    """Create the data directory, tables, indexes, and the search index."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    _migrate_file(CATE_DB_NAME, category=True, detail=False)
    _migrate_file(DETAIL_DB_NAME, category=False, detail=True)
    _migrate_file(TEST_DB_NAME, category=True, detail=True)


def _migrate_file(path, category, detail):
    con = sqlite3.connect(path)
    try:
        migrate(con, category=category, detail=detail)
        if not detail:
            _drop_empty_table(con, "scp_detail")
        if not category:
            _drop_empty_category(con)
        con.commit()
    finally:
        con.close()


def migrate(con, category=True, detail=True):
    """Bring one connection up to the Android schema. Safe to run twice."""
    if category:
        con.execute(CREATE_DB_SCP_SQL)
        for name, decl in (
            ("author", "TEXT"),
            ("created_time", "TEXT"),
            ("sub_scp_type", "TEXT"),
        ) + SCP_EXTRA_COLUMNS:
            _add_column(con, "scps", name, decl)
        _ensure_category_unique(con)
        con.execute(CREATE_PAGE_SQL)
        con.execute(CREATE_TAG_SQL)
        con.execute("CREATE INDEX IF NOT EXISTS idx_scp_tag_tag ON scp_tag(tag)")
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_scps_type_index ON scps(scp_type, sub_scp_type, _index)"
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_scps_type_rating ON scps(scp_type, rating)"
        )
        _ensure_fts(con)
    if detail:
        con.execute(CREATE_DB_DETAIL_SQL)
        _add_column(con, "scp_detail", "updated_at", "INTEGER")


def _drop_empty_table(con, table):
    exists = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    if not exists:
        return
    count = con.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0]
    if count == 0:
        con.execute("DROP TABLE %s" % table)


def _drop_empty_category(con):
    exists = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'scps'"
    ).fetchone()
    if not exists:
        return
    if con.execute("SELECT COUNT(*) FROM scps").fetchone()[0] != 0:
        return
    for trigger in ("scps_fts_ai", "scps_fts_ad", "scps_fts_au"):
        con.execute("DROP TRIGGER IF EXISTS %s" % trigger)
    con.execute("DROP TABLE IF EXISTS scps_fts")
    con.execute("DROP TABLE IF EXISTS scp_tag")
    con.execute("DROP TABLE IF EXISTS scp_page")
    con.execute("DROP TABLE IF EXISTS scps")


def _add_column(con, table, name, decl):
    columns = {row[1] for row in con.execute("PRAGMA table_info(%s)" % table)}
    if name not in columns:
        con.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, name, decl))


def _ensure_category_unique(con):
    # Older databases allowed the same link to be inserted on every crawl.
    con.execute(
        '''
        DELETE FROM scps
        WHERE _id NOT IN (
          SELECT MIN(_id) FROM scps GROUP BY link, scp_type
        )
        '''
    )
    con.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_scps_link_type ON scps(link, scp_type)"
    )


def _ensure_fts(con):
    con.execute(CREATE_FTS_SQL)
    for statement in FTS_TRIGGERS:
        con.execute(statement)
    # External-content FTS reports the content table's row count, not the
    # index size. Compare the shadow table so an existing catalog gets indexed.
    scps_count = con.execute("SELECT COUNT(*) FROM scps").fetchone()[0]
    indexed = con.execute("SELECT COUNT(*) FROM scps_fts_docsize").fetchone()[0]
    if indexed != scps_count:
        con.execute("INSERT INTO scps_fts(scps_fts) VALUES('rebuild')")
