"""SQLite schema, connection helper, seed data, audit log."""
import datetime as dt
import json
import os
import sqlite3

DB_PATH = os.environ.get("TRACKER_DB", os.path.join(os.path.dirname(os.path.abspath(__file__)), "tracker.db"))

STAGES = ["Applied", "Screening", "Interview", "Offer", "Hired", "Rejected"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  username TEXT PRIMARY KEY, display TEXT NOT NULL, role TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs(
  id INTEGER PRIMARY KEY, title TEXT NOT NULL, department TEXT, location TEXT,
  status TEXT NOT NULL DEFAULT 'open', created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS candidates(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL,
  email TEXT NOT NULL UNIQUE COLLATE NOCASE, phone TEXT,
  job_id INTEGER REFERENCES jobs(id), stage TEXT NOT NULL DEFAULT 'Applied',
  notice_period_days INTEGER, experience_years REAL, current_company TEXT, source TEXT,
  notes TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS audit(
  id INTEGER PRIMARY KEY, at TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL,
  entity TEXT, entity_id INTEGER, detail TEXT);
CREATE TABLE IF NOT EXISTS policy_chunks(
  id INTEGER PRIMARY KEY, doc TEXT NOT NULL, section TEXT, text TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pending_actions(
  id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, actor TEXT NOT NULL,
  candidate_id INTEGER NOT NULL, field TEXT NOT NULL,
  old_value TEXT, new_value TEXT, reason TEXT,
  status TEXT NOT NULL DEFAULT 'pending', resolved_at TEXT);
CREATE TABLE IF NOT EXISTS import_batches(
  id TEXT PRIMARY KEY, actor TEXT NOT NULL, payload TEXT NOT NULL,
  committed INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
"""

USERS = [
    ("asha", "Asha (Recruiter)", "recruiter"),
    ("vikram", "Vikram (Hiring manager)", "hiring_manager"),
    ("guest", "Guest (Viewer)", "viewer"),
]
JOBS = [
    ("Backend Engineer", "Engineering", "Gurugram"),
    ("Frontend Engineer", "Engineering", "Gurugram"),
    ("AI Engineer", "Engineering", "Gurugram"),
    ("Sales Executive", "Sales", "Gurugram"),
    ("Recruitment Associate", "HR", "Gurugram"),
]


def now():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def today():
    return dt.date.today()


def connect():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init():
    conn = connect()
    conn.executescript(SCHEMA)
    if not conn.execute("SELECT 1 FROM users").fetchone():
        conn.executemany("INSERT INTO users VALUES (?,?,?)", USERS)
    if not conn.execute("SELECT 1 FROM jobs").fetchone():
        conn.executemany(
            "INSERT INTO jobs(title, department, location, created_at) VALUES (?,?,?,?)",
            [(t, d, l, now()) for t, d, l in JOBS])
    conn.commit()
    conn.close()


def audit(conn, actor, action, entity=None, entity_id=None, detail=None):
    conn.execute(
        "INSERT INTO audit(at, actor, action, entity, entity_id, detail) VALUES (?,?,?,?,?,?)",
        (now(), actor, action, entity, entity_id, json.dumps(detail) if detail is not None else None))
