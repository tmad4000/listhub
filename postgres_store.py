"""Postgres connection used by the existing Flask views, API and Git projection."""
import re
import sqlite3
import threading
from pathlib import Path

import psycopg2
from psycopg2.extras import DictCursor
from psycopg2.extensions import new_type, register_type


# SQLite TEXT permits U+0000, which PostgreSQL text does not. Encode it and
# the escape character reversibly at the driver boundary, including bound keys.
_ESCAPE = '\ue000'


def encode_value(value):
    if not isinstance(value, str):
        return value
    return value.replace(_ESCAPE, _ESCAPE + _ESCAPE).replace('\0', _ESCAPE + '0')


def decode_text(value, cursor):
    if value is None or _ESCAPE not in value:
        return value
    return re.sub(_ESCAPE + '([' + _ESCAPE + '0])',
                  lambda match: '\0' if match[1] == '0' else _ESCAPE, value)


class RankedRows(list):
    def fetchall(self):
        return self


# Postgres owns the documents and updates the generation in the indexed write transaction.
# The transient per-process index uses the exact release tokenizer, query grammar and rank.
_search_lock = threading.Lock()
_search_index = None
_search_version = None


def ranked_search(connection, statement, params):
    global _search_index, _search_version
    with connection.cursor() as cursor, _search_lock:
        cursor.execute("SELECT generation FROM fts_generation WHERE singleton")
        requested = cursor.fetchone()[0]
        if _search_version != requested:
            index = sqlite3.connect(':memory:', check_same_thread=False)
            index.row_factory = sqlite3.Row
            try:
                index.execute("CREATE VIRTUAL TABLE item_fts USING fts5(title, content, tags, tokenize='porter unicode61')")
                # The version and its rows come from one MVCC snapshot, including an empty index.
                cursor.execute("SELECT g.generation, f.rowid, f.title, f.content, f.tags "
                               "FROM fts_generation g LEFT JOIN item_fts f ON true WHERE g.singleton ORDER BY f.rowid")
                current = None
                while batch := cursor.fetchmany(512):
                    current = batch[0][0]
                    index.executemany("INSERT INTO item_fts(rowid,title,content,tags) VALUES(?,?,?,?)",
                                      (tuple(r[1:]) for r in batch if r[1] is not None))
                if current is None:
                    raise RuntimeError('Missing search generation')
                index.commit()
            except BaseException:
                index.close()
                raise
            if _search_index is not None:
                _search_index.close()
            _search_index, _search_version = index, current
        return RankedRows(_search_index.execute(statement, params).fetchall())


class Database:
    def __init__(self, url):
        self.connection = psycopg2.connect(url, cursor_factory=DictCursor,
                                          options='-c search_path=listhub,pg_catalog -c timezone=UTC')
        register_type(new_type((25, 1043), 'LISTHUB_TEXT', decode_text), self.connection)

    def close(self):
        self.connection.close()

    def commit(self):
        self.connection.commit()

    def rollback(self):
        self.connection.rollback()

    def initialize(self):
        with self.connection, self.connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended('listhub.schema',0))")
            cursor.execute(Path(__file__).with_name('listhub.sql').read_text())

    def execute(self, statement, params=()):
        # Translate only the release's SQL templates. Values remain bound parameters.
        sql = re.sub(r'\b(FROM|JOIN|INTO|UPDATE) user\b', r'\1 app_user', statement, flags=re.I)
        if sql == 'BEGIN IMMEDIATE':
            sql = "SELECT pg_advisory_xact_lock(hashtextextended('listhub.identity',0))"
        elif sql.startswith('INSERT OR IGNORE INTO'):
            sql = sql.replace('INSERT OR IGNORE', 'INSERT', 1) + ' ON CONFLICT DO NOTHING'
        elif sql.startswith('INSERT OR REPLACE INTO share'):
            sql = sql.replace('INSERT OR REPLACE', 'INSERT', 1) + ' ON CONFLICT(item_id,shared_with) DO UPDATE SET permission=excluded.permission'
        sql = sql.replace("GROUP_CONCAT(tag, ' ')", "string_agg(tag, ' ')")
        sql = sql.replace('HAVING public_count > 0', "HAVING COUNT(CASE WHEN i.visibility IN ('public','public_edit') THEN 1 END) > 0")
        if 'item_fts MATCH ?' in sql:
            return ranked_search(self.connection, statement, params)
        cursor = self.connection.cursor()
        if params:
            sql = sql.replace('%', '%%').replace('?', '%s')
            cursor.execute(sql, [encode_value(value) for value in params])
        else:
            cursor.execute(sql)
        return cursor
