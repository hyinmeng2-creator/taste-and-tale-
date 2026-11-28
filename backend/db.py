"""SQLite storage for Taste & Tale."""
import csv
import sqlite3
import pathlib
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "taste.db"
CORPUS_CSV = ROOT / "data" / "corpus.csv"

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  shop_name TEXT UNIQUE NOT NULL,
  password_hash TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
  token TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS menus (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL,
  title TEXT NOT NULL,
  shop_name TEXT,
  address TEXT,
  phone TEXT,
  style TEXT NOT NULL DEFAULT 'cha',
  published INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dishes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  menu_id INTEGER NOT NULL,
  name_zh TEXT NOT NULL,
  name_en TEXT,
  price REAL,
  photo_url TEXT,
  what TEXT,
  eat TEXT,
  origin TEXT,
  allergens TEXT,
  spicy INTEGER NOT NULL DEFAULT 0,
  source TEXT NOT NULL DEFAULT 'owner',
  position INTEGER NOT NULL DEFAULT 0,
  photo_path TEXT,
  photo_hash TEXT,
  tag TEXT
);
CREATE TABLE IF NOT EXISTS corpus (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name_zh TEXT UNIQUE NOT NULL,
  name_en TEXT,
  jyutping TEXT,
  what TEXT,
  eat TEXT,
  origin TEXT,
  allergens TEXT,
  tags TEXT,
  verified INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER,
  menu_id INTEGER,
  kind TEXT NOT NULL,
  target TEXT,
  meta TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS llm_cache (
  key TEXT PRIMARY KEY,
  response TEXT NOT NULL,
  model TEXT,
  tokens INTEGER,
  created_at TEXT NOT NULL
);
"""


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def connect():
    con = sqlite3.connect(DB_PATH, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


def init_db(force_corpus=False):
    pathlib.Path(DB_PATH.parent).mkdir(parents=True, exist_ok=True)
    con = connect()
    con.executescript(SCHEMA)
    # migrate older databases
    cols = {r[1] for r in con.execute("PRAGMA table_info(dishes)")}
    for extra in ("photo_path", "photo_hash", "tag", "price_label", "specs"):
        if extra not in cols:
            con.execute(f"ALTER TABLE dishes ADD COLUMN {extra} TEXT")
    count = con.execute("SELECT COUNT(*) FROM corpus").fetchone()[0]
    if force_corpus or count == 0:
        _seed_corpus(con)
    else:
        _sync_corpus(con)
    con.commit()
    con.close()


def _sync_corpus(con):
    """Upsert CSV rows into an existing corpus table without touching user data."""
    with open(CORPUS_CSV, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            con.execute(
                """INSERT OR REPLACE INTO corpus
                   (name_zh, name_en, jyutping, what, eat, origin, allergens, tags, verified)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    row["name_zh"].strip(),
                    row.get("name_en", "").strip(),
                    row.get("jyutping", "").strip(),
                    row.get("what", "").strip(),
                    row.get("eat", "").strip(),
                    row.get("origin", "").strip(),
                    row.get("allergens", "").strip(),
                    row.get("tags", "").strip(),
                    1 if row.get("verified", "0").strip() in ("1", "true", "yes") else 0,
                ),
            )


def _seed_corpus(con):
    with open(CORPUS_CSV, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            con.execute(
                """INSERT OR REPLACE INTO corpus
                   (name_zh, name_en, jyutping, what, eat, origin, allergens, tags, verified)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    row["name_zh"].strip(),
                    row.get("name_en", "").strip(),
                    row.get("jyutping", "").strip(),
                    row.get("what", "").strip(),
                    row.get("eat", "").strip(),
                    row.get("origin", "").strip(),
                    row.get("allergens", "").strip(),
                    row.get("tags", "").strip(),
                    1 if row.get("verified", "0").strip() in ("1", "true", "yes") else 0,
                ),
            )


def corpus_stats():
    con = connect()
    total = con.execute("SELECT COUNT(*) FROM corpus").fetchone()[0]
    verified = con.execute("SELECT COUNT(*) FROM corpus WHERE verified=1").fetchone()[0]
    con.close()
    return {"dishes": total, "verified": verified}


def log_event(user_id, menu_id, kind, target=None, meta=None):
    con = connect()
    con.execute(
        "INSERT INTO events (user_id, menu_id, kind, target, meta, created_at) VALUES (?,?,?,?,?,?)",
        (user_id, menu_id, kind, target, meta, now()),
    )
    con.commit()
    con.close()


def rows_to_dicts(rows):
    return [dict(r) for r in rows]
#（注：内容由AI生成）
