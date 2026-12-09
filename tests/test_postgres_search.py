import sqlite3
import unittest

from postgres_store import Database
import os


class PostgresSearch(unittest.TestCase):
    def test_native_prefix_ranking_quotes_and_cutoff(self):
        db=Database(os.environ['LISTHUB_DATABASE_URL'])
        try:
            db.execute("SET LOCAL search_path=pg_temp,listhub,pg_catalog")
            db.execute("CREATE TEMP TABLE item_fts (rowid bigint,title text,content text,tags text,document tsvector GENERATED ALWAYS AS (to_tsvector('english',title || ' ' || content || ' ' || tags)) STORED)")
            db.execute("CREATE TEMP TABLE fts_generation (singleton boolean, generation uuid)")
            db.execute("INSERT INTO fts_generation VALUES(true,gen_random_uuid())")
            source=sqlite3.connect(':memory:')
            self.addCleanup(source.close)
            source.execute("CREATE VIRTUAL TABLE item_fts USING fts5(title,content,tags,tokenize='porter unicode61')")
            for i in range(30):
                row=(i+1,'Astronomy' if i%2 else 'Night sky','Studying astronomy nightly','cosmos' if i%3 else 'astronomy')
                source.execute('INSERT INTO item_fts(rowid,title,content,tags) VALUES(?,?,?,?)',row)
                db.execute('INSERT INTO item_fts(rowid,title,content,tags) VALUES(?,?,?,?)',row)
            statement='SELECT rowid, bm25(item_fts, 3.0, 1.0, 2.0) AS rank FROM item_fts WHERE item_fts MATCH ? ORDER BY rank LIMIT 20'
            for query in ['astro*','"night sky"','nightly OR cosmos','studies NOT cosmos']:
                expected=source.execute(statement,(query,)).fetchall()
                actual=db.execute(statement,(query,)).fetchall()
                self.assertEqual([tuple(row) for row in actual],expected)
        finally:
            db.rollback()
            db.close()
