import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

SCHEMA = """
CREATE TABLE IF NOT EXISTS products(
 id TEXT PRIMARY KEY, mode TEXT NOT NULL CHECK(mode IN ('bot','builtin')),
 scope TEXT NOT NULL CHECK(scope IN ('login','seller')), promise TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS accounts(
 id TEXT PRIMARY KEY, product TEXT NOT NULL REFERENCES products,
 payload BLOB NOT NULL, state TEXT NOT NULL DEFAULT 'free');
CREATE TABLE IF NOT EXISTS orders(
 id TEXT PRIMARY KEY, buyer TEXT NOT NULL, chat TEXT NOT NULL,
 product TEXT NOT NULL REFERENCES products, account TEXT UNIQUE REFERENCES accounts,
 state TEXT NOT NULL DEFAULT 'open', reason TEXT, exposed INTEGER DEFAULT 0,
 credentials INTEGER DEFAULT 0, code_at REAL, expires REAL, last_msg REAL,
 quiet REAL, basis TEXT);
CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS jobs(
 id INTEGER PRIMARY KEY, deal TEXT NOT NULL REFERENCES orders, kind TEXT NOT NULL,
 due REAL NOT NULL, state TEXT NOT NULL DEFAULT 'ready', attempt TEXT UNIQUE,
 expires REAL);
CREATE UNIQUE INDEX IF NOT EXISTS active_job ON jobs(deal,kind)
 WHERE state IN ('ready','sending');
CREATE INDEX IF NOT EXISTS due_jobs ON jobs(state,due);
"""

def connect(path):
    os.umask(0o077)
    Path(path).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(path, isolation_level=None, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    return db


@contextmanager
def transaction(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def schedule(db, deal, kind, due):
    db.execute("INSERT OR IGNORE INTO jobs(deal,kind,due) VALUES(?,?,?)",
               (deal, kind, due))


def one(db, table, key):
    if table not in ('orders', 'accounts', 'products', 'jobs'):
        raise ValueError("unknown table")
    return db.execute(f"SELECT * FROM {table} WHERE id=?", (key,)).fetchone()


def stop(db, deal, state, reason):
    db.execute("UPDATE orders SET state=?,reason=?,quiet=NULL WHERE id=?",
               (state, reason, deal))
    db.execute("UPDATE jobs SET state='cancelled' WHERE deal=? AND state='ready'", (deal,))


def attempt_id():
    return uuid4().hex
