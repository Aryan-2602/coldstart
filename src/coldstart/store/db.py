"""SQLite connection and schema setup (stdlib sqlite3, no ORM)."""
import os
import sqlite3
from pathlib import Path

DEFAULT_DB = "data/coldstart.db"
SCHEMA = Path(__file__).with_name("schema.sql")


def db_path():
    return os.environ.get("COLDSTART_DB", DEFAULT_DB)


def connect(path=None):
    path = path or db_path()
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn):
    conn.executescript(SCHEMA.read_text())
    return conn
