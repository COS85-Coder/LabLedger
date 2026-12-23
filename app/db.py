"""SQLite schema and data helpers."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import date, datetime
from typing import Any, Iterator

from . import config

CATEGORIES = {
    "instrument": "仪器设备",
    "material": "标准物质/试剂",
    "certificate": "人员上岗证",
}

ITEM_FIELDS = [
    "category", "code", "name", "model_spec", "issuer", "last_date", "expiry_date",
    "location", "owner", "status_note",
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category TEXT NOT NULL CHECK (category IN ('instrument','material','certificate')),
    code TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    model_spec TEXT NOT NULL DEFAULT '',
    issuer TEXT NOT NULL DEFAULT '',
    last_date TEXT,
    expiry_date TEXT NOT NULL,
    location TEXT NOT NULL DEFAULT '',
    owner TEXT NOT NULL DEFAULT '',
    status_note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_items_category ON items(category);
CREATE INDEX IF NOT EXISTS idx_items_expiry ON items(expiry_date);

CREATE TABLE IF NOT EXISTS calibration_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    event_date TEXT NOT NULL,
    new_expiry_date TEXT NOT NULL,
    agency TEXT NOT NULL DEFAULT '',
    result_note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_cal_item ON calibration_logs(item_id);

CREATE TABLE IF NOT EXISTS alert_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    webhook_type TEXT NOT NULL DEFAULT 'feishu',
    webhook_url TEXT NOT NULL DEFAULT '',
    smtp_host TEXT NOT NULL DEFAULT '',
    smtp_port INTEGER NOT NULL DEFAULT 465,
    smtp_user TEXT NOT NULL DEFAULT '',
    smtp_pass TEXT NOT NULL DEFAULT '',
    smtp_to TEXT NOT NULL DEFAULT '',
    warn_days_1 INTEGER NOT NULL DEFAULT 30,
    warn_days_2 INTEGER NOT NULL DEFAULT 7,
    daily_hour INTEGER NOT NULL DEFAULT 9,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_auto_scan TEXT,
    updated_at TEXT NOT NULL
);


CREATE TABLE IF NOT EXISTS alert_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel TEXT NOT NULL,
    summary TEXT NOT NULL,
    item_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL CHECK (role IN ('admin','member')),
    password_hash TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1,
    must_change_password INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);


CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    actor_username TEXT NOT NULL DEFAULT '',
    actor_name TEXT NOT NULL DEFAULT '',
    actor_role TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    target_type TEXT NOT NULL DEFAULT '',
    target_id TEXT NOT NULL DEFAULT '',
    target_label TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_logs(action);
"""


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def connect(path: str | None = None) -> sqlite3.Connection:
    p = path or config.db_path()
    if p != ":memory:":
        from pathlib import Path
        Path(p).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p, check_same_thread=False, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def session(path: str | None = None) -> Iterator[sqlite3.Connection]:
    conn = connect(path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    _migrate_users(conn)
    row = conn.execute("SELECT id FROM alert_settings WHERE id = 1").fetchone()
    if row is None:
        d = config.env_alert_defaults()
        conn.execute(
            """INSERT INTO alert_settings (id, webhook_type, webhook_url, smtp_host, smtp_port,
               smtp_user, smtp_pass, smtp_to, updated_at) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (d["webhook_type"], d["webhook_url"], d["smtp_host"], d["smtp_port"],
             d["smtp_user"], d["smtp_pass"], d["smtp_to"], now_str()),
        )
    conn.commit()


def _migrate_users(conn: sqlite3.Connection) -> None:
    """Add users.must_change_password to databases created before this release (safe, idempotent)."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()}
    if "must_change_password" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0")
        # Existing default accounts that still use the published default password must change it.
        from . import auth  # local import to avoid circular import
        for username, default_pw in (("admin", "admin123"), ("lab01", "lab123")):
            r = conn.execute("SELECT id, password_hash FROM users WHERE username = ?", (username,)).fetchone()
            if r is not None and auth.verify_password(default_pw, r["password_hash"]):
                conn.execute("UPDATE users SET must_change_password = 1 WHERE id = ?", (r["id"],))


def row_to_dict(r: sqlite3.Row | None) -> dict | None:
    return dict(r) if r is not None else None


# ---------------------------------------------------------------- items
def list_items(conn: sqlite3.Connection, category: str | None = None, q: str | None = None) -> list[dict]:
    sql = "SELECT * FROM items WHERE 1=1"
    args: list[Any] = []
    if category and category != "all":
        sql += " AND category = ?"
        args.append(category)
    if q:
        like = f"%{q.strip()}%"
        sql += (" AND (name LIKE ? OR code LIKE ? OR model_spec LIKE ? OR issuer LIKE ?"
                " OR location LIKE ? OR owner LIKE ? OR status_note LIKE ?)")
        args += [like] * 7
    sql += " ORDER BY expiry_date ASC, id ASC"
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def get_item(conn: sqlite3.Connection, item_id: int) -> dict | None:
    return row_to_dict(conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone())


def find_duplicate(conn: sqlite3.Connection, category: str, code: str, name: str) -> dict | None:
    if code:
        r = conn.execute("SELECT * FROM items WHERE category = ? AND code = ?", (category, code)).fetchone()
    else:
        r = conn.execute("SELECT * FROM items WHERE category = ? AND name = ? AND code = ''",
                         (category, name)).fetchone()
    return row_to_dict(r)


def create_item(conn: sqlite3.Connection, data: dict) -> dict:
    ts = now_str()
    vals = {k: (data.get(k) or "") for k in ITEM_FIELDS}
    vals["last_date"] = data.get("last_date") or None
    cur = conn.execute(
        f"""INSERT INTO items ({', '.join(ITEM_FIELDS)}, created_at, updated_at)
            VALUES ({', '.join('?' for _ in ITEM_FIELDS)}, ?, ?)""",
        [vals[k] if k == "last_date" else str(vals[k]) for k in ITEM_FIELDS] + [ts, ts],
    )
    return get_item(conn, cur.lastrowid)  # type: ignore[return-value]


def update_item(conn: sqlite3.Connection, item_id: int, data: dict) -> dict | None:
    if get_item(conn, item_id) is None:
        return None
    sets, args = [], []
    for k in ITEM_FIELDS:
        if k in data:
            v = data[k]
            if k == "last_date":
                v = v or None
            elif v is None:
                v = ""
            sets.append(f"{k} = ?")
            args.append(v)
    sets.append("updated_at = ?")
    args.append(now_str())
    args.append(item_id)
    conn.execute(f"UPDATE items SET {', '.join(sets)} WHERE id = ?", args)
    return get_item(conn, item_id)


def delete_item(conn: sqlite3.Connection, item_id: int) -> bool:
    cur = conn.execute("DELETE FROM items WHERE id = ?", (item_id,))
    return cur.rowcount > 0


def count_items(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]


# ---------------------------------------------------------------- calibration logs
def add_calibration_log(conn: sqlite3.Connection, item_id: int, event_date: str, new_expiry_date: str,
                        agency: str = "", result_note: str = "") -> dict:
    cur = conn.execute(
        """INSERT INTO calibration_logs (item_id, event_date, new_expiry_date, agency, result_note, created_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (item_id, event_date, new_expiry_date, agency or "", result_note or "", now_str()),
    )
    return dict(conn.execute("SELECT * FROM calibration_logs WHERE id = ?", (cur.lastrowid,)).fetchone())


def list_calibration_logs(conn: sqlite3.Connection, item_id: int) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM calibration_logs WHERE item_id = ? ORDER BY event_date DESC, id DESC", (item_id,))]


def renew_item(conn: sqlite3.Connection, item_id: int, event_date: str, new_expiry_date: str,
               agency: str = "", result_note: str = "", code: str | None = None) -> dict | None:
    item = get_item(conn, item_id)
    if item is None:
        return None
    fields: dict[str, Any] = {"last_date": event_date, "expiry_date": new_expiry_date}
    if agency:
        fields["issuer"] = agency
    if code:
        fields["code"] = code
    update_item(conn, item_id, fields)
    log = add_calibration_log(conn, item_id, event_date, new_expiry_date, agency, result_note)
    return {"item": get_item(conn, item_id), "log": log}


# ---------------------------------------------------------------- alert settings
def get_alert_settings(conn: sqlite3.Connection) -> dict:
    return dict(conn.execute("SELECT * FROM alert_settings WHERE id = 1").fetchone())


SETTING_FIELDS = ["webhook_type", "webhook_url", "smtp_host", "smtp_port", "smtp_user", "smtp_pass",
                  "smtp_to", "warn_days_1", "warn_days_2", "daily_hour", "enabled"]


def update_alert_settings(conn: sqlite3.Connection, data: dict) -> dict:
    sets, args = [], []
    for k in SETTING_FIELDS:
        if k in data and data[k] is not None:
            v = data[k]
            if k == "enabled":
                v = 1 if v else 0
            sets.append(f"{k} = ?")
            args.append(v)
    sets.append("updated_at = ?")
    args.append(now_str())
    conn.execute(f"UPDATE alert_settings SET {', '.join(sets)} WHERE id = 1", args)
    return get_alert_settings(conn)


def effective_alert_settings(conn: sqlite3.Connection) -> dict:
    """DB settings with .env fallbacks for empty secret/connection fields."""
    s = get_alert_settings(conn)
    d = config.env_alert_defaults()
    for k in ["webhook_url", "smtp_host", "smtp_user", "smtp_pass", "smtp_to"]:
        if not s.get(k) and d.get(k):
            s[k] = d[k]
    return s


def set_last_auto_scan(conn: sqlite3.Connection, day: str) -> None:
    conn.execute("UPDATE alert_settings SET last_auto_scan = ? WHERE id = 1", (day,))


# ---------------------------------------------------------------- alert logs
def add_alert_log(conn: sqlite3.Connection, channel: str, summary: str, item_count: int, status: str,
                  detail: str = "") -> dict:
    cur = conn.execute(
        "INSERT INTO alert_logs (channel, summary, item_count, status, detail, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (channel, summary, item_count, status, detail, now_str()),
    )
    return dict(conn.execute("SELECT * FROM alert_logs WHERE id = ?", (cur.lastrowid,)).fetchone())


def list_alert_logs(conn: sqlite3.Connection, limit: int = 50) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM alert_logs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]


def today() -> date:
    return date.today()
