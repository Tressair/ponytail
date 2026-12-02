"""SQLite storage. Plain SQL kept portable so a move to PostgreSQL is a driver + placeholder swap."""
import json
import sqlite3
import threading
from datetime import datetime, timezone

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS ideas (
  id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, angle TEXT, score REAL,
  evidence TEXT, status TEXT DEFAULT 'suggested', created_at TEXT);
CREATE TABLE IF NOT EXISTS videos (
  id INTEGER PRIMARY KEY AUTOINCREMENT, idea_id INTEGER, title TEXT,
  status TEXT DEFAULT 'in_production', youtube_id TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS stages (
  video_id INTEGER, name TEXT, status TEXT DEFAULT 'pending', output TEXT, error TEXT,
  attempts INTEGER DEFAULT 0, updated_at TEXT, PRIMARY KEY (video_id, name));
CREATE TABLE IF NOT EXISTS usage (
  id INTEGER PRIMARY KEY AUTOINCREMENT, video_id INTEGER, provider TEXT, kind TEXT,
  units REAL, cost_usd REAL, ts TEXT);
CREATE TABLE IF NOT EXISTS manual_llm (
  hash TEXT PRIMARY KEY, task TEXT, video_id INTEGER, prompt TEXT, response TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS analytics (
  id INTEGER PRIMARY KEY AUTOINCREMENT, video_id INTEGER, metrics TEXT, fetched_at TEXT);
"""

_lock = threading.Lock()
_conn = None


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def conn():
    global _conn
    if _conn is None:
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(config.DB_PATH, check_same_thread=False, isolation_level=None)
        _conn.row_factory = sqlite3.Row
        _conn.executescript(SCHEMA)
    return _conn


def reset():
    """Close the connection (tests point TUBEFLOW data at a temp dir)."""
    global _conn
    if _conn:
        _conn.close()
    _conn = None


def q(sql, *args):
    with _lock:
        return [dict(r) for r in conn().execute(sql, args).fetchall()]


def one(sql, *args):
    rows = q(sql, *args)
    return rows[0] if rows else None


def run(sql, *args):
    with _lock:
        return conn().execute(sql, args).lastrowid


def setting(key):
    row = one("SELECT value FROM settings WHERE key=?", key)
    return row["value"] if row else config.DEFAULTS.get(key, "")


def set_setting(key, value):
    run("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", key, value)


def jload(s, default=None):
    return json.loads(s) if s else default
