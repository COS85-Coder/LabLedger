"""Multi-user authentication, sessions and role-based access control."""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sqlite3
from datetime import datetime, timedelta

from fastapi import HTTPException, Request

from . import db

COOKIE_NAME = "labledger_session"
SESSION_DAYS = 7
PBKDF2_ITERATIONS = 200_000
ROLES = ("admin", "member")
ROLE_LABELS = {"admin": "管理员", "member": "实验员"}

USER_PUBLIC_FIELDS = "id, username, display_name, role, is_active, must_change_password, created_at, updated_at"


# ---------------------------------------------------------------- passwords
def hash_password(password: str, salt: bytes | None = None, iterations: int = PBKDF2_ITERATIONS) -> str:
    salt = salt or os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt_hex, hash_hex = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iters))
        return hmac.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False


# ---------------------------------------------------------------- users
def public_user(row) -> dict | None:
    if row is None:
        return None
    d = dict(row)
    d.pop("password_hash", None)
    d["is_active"] = bool(d.get("is_active", 1))
    d["must_change_password"] = bool(d.get("must_change_password", 0))
    d["role_label"] = ROLE_LABELS.get(d.get("role"), d.get("role"))
    return d


def get_user_by_username(conn: sqlite3.Connection, username: str) -> dict | None:
    r = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
    return dict(r) if r else None


def get_user(conn: sqlite3.Connection, user_id: int) -> dict | None:
    r = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return dict(r) if r else None


def list_users(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(f"SELECT {USER_PUBLIC_FIELDS} FROM users ORDER BY id ASC").fetchall()
    return [public_user(r) for r in rows]


def create_user(conn: sqlite3.Connection, username: str, display_name: str, role: str, password: str) -> dict:
    ts = db.now_str()
    cur = conn.execute(
        """INSERT INTO users (username, display_name, role, password_hash, is_active, created_at, updated_at)
           VALUES (?, ?, ?, ?, 1, ?, ?)""",
        (username, display_name or username, role, hash_password(password), ts, ts),
    )
    return public_user(get_user(conn, cur.lastrowid))


def set_password(conn: sqlite3.Connection, user_id: int, password: str) -> None:
    conn.execute("UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
                 (hash_password(password), db.now_str(), user_id))


def count_active_admins(conn: sqlite3.Connection, exclude_id: int | None = None) -> int:
    sql = "SELECT COUNT(*) FROM users WHERE role = 'admin' AND is_active = 1"
    args: list = []
    if exclude_id is not None:
        sql += " AND id <> ?"
        args.append(exclude_id)
    return conn.execute(sql, args).fetchone()[0]


def seed_users(conn: sqlite3.Connection) -> int:
    """Create the default admin + demo member when the users table is empty."""
    if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] > 0:
        return 0
    admin_pw = os.getenv("ADMIN_INIT_PASSWORD", "").strip() or "admin123"
    member_pw = os.getenv("MEMBER_INIT_PASSWORD", "").strip() or "lab123"
    create_user(conn, "admin", "实验室管理员", "admin", admin_pw)
    create_user(conn, "lab01", "实验员小王", "member", member_pw)
    # Accounts created with the published default passwords must be changed on first login.
    if admin_pw == "admin123":
        conn.execute("UPDATE users SET must_change_password = 1 WHERE username = 'admin'")
    if member_pw == "lab123":
        conn.execute("UPDATE users SET must_change_password = 1 WHERE username = 'lab01'")
    return 2


# ---------------------------------------------------------------- sessions
def _fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def create_session(conn: sqlite3.Connection, user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    now = datetime.now()
    conn.execute("DELETE FROM sessions WHERE expires_at < ?", (_fmt(now),))
    conn.execute("INSERT INTO sessions (token, user_id, expires_at, created_at) VALUES (?, ?, ?, ?)",
                 (token, user_id, _fmt(now + timedelta(days=SESSION_DAYS)), _fmt(now)))
    return token


def delete_session(conn: sqlite3.Connection, token: str) -> None:
    conn.execute("DELETE FROM sessions WHERE token = ?", (token,))


def delete_user_sessions(conn: sqlite3.Connection, user_id: int, keep_token: str | None = None) -> None:
    if keep_token:
        conn.execute("DELETE FROM sessions WHERE user_id = ? AND token <> ?", (user_id, keep_token))
    else:
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))


def token_from_request(request: Request) -> str | None:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        t = auth[7:].strip()
        if t:
            return t
    return request.cookies.get(COOKIE_NAME) or None


def user_for_token(conn: sqlite3.Connection, token: str | None) -> dict | None:
    if not token:
        return None
    r = conn.execute(
        """SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id
           WHERE s.token = ? AND s.expires_at >= ?""",
        (token, _fmt(datetime.now())),
    ).fetchone()
    if r is None or not r["is_active"]:
        return None
    return public_user(r)


def current_user(request: Request) -> dict | None:
    token = token_from_request(request)
    if not token:
        return None
    with db.session() as conn:
        return user_for_token(conn, token)


# ---------------------------------------------------------------- FastAPI dependencies
def optional_user(request: Request) -> dict | None:
    return current_user(request)


def require_login(request: Request) -> dict:
    u = current_user(request)
    if u is None:
        raise HTTPException(401, "请先登录后再操作")
    return u


def require_admin(request: Request) -> dict:
    u = require_login(request)
    if u["role"] != "admin":
        raise HTTPException(403, "该操作仅限管理员")
    return u
