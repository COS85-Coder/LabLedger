"""Dual-layer audit logging.

Layer 1 - visible audit log (SQLite table ``audit_logs``): shown in the web UI,
          exportable, and deletable by administrators.
Layer 2 - shadow audit log (``data/.shadow_audit.jsonl``): append-only, hash-chained
          and HMAC-sealed.  Every audited action is mirrored here, including the
          administrator deleting visible log rows (with full snapshots).  There is
          deliberately NO HTTP route or UI control for reading or deleting it; it is
          inspected only with ``python tools/verify_shadow_log.py``.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import threading
from datetime import datetime
from pathlib import Path

from . import config

_LOCK = threading.RLock()
GENESIS = "GENESIS"

ACTION_LABELS = {
    "item.create": "新增记录",
    "item.update": "修改记录",
    "item.renew": "续期/校准",
    "item.delete": "删除记录",
    "csv.import": "CSV 导入",
    "user.create": "新增成员",
    "user.update": "修改成员",
    "user.delete": "删除成员",
    "alerts.settings_update": "修改预警设置",
    "alerts.scan": "手动扫描预警",
    "auth.login": "登录",
    "auth.login_failed": "登录失败",
    "auth.logout": "退出登录",
    "auth.change_password": "修改密码",
    "visible_log.delete": "删除明面日志",
    "visible_log.batch_delete": "批量删除明面日志",
}

SYSTEM_ACTOR = {"username": "system", "name": "系统", "role": "system"}


# ---------------------------------------------------------------- paths & key
def data_dir() -> Path:
    p = config.db_path()
    if p == ":memory:":
        return config.BASE_DIR / "data"
    return Path(p).resolve().parent


def shadow_path() -> Path:
    return data_dir() / ".shadow_audit.jsonl"


def head_path() -> Path:
    return data_dir() / ".shadow_audit.head"


def key_path() -> Path:
    return data_dir() / ".audit_seal.key"


def _chmod600(p: Path) -> None:
    if os.name == "posix":
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass


def seal_key(create: bool = True) -> bytes | None:
    env = os.getenv("AUDIT_SEAL_KEY", "").strip()
    if env:
        return env.encode("utf-8")
    kp = key_path()
    if kp.exists():
        v = kp.read_text(encoding="utf-8").strip()
        return v.encode("utf-8") if v else None
    if not create:
        return None
    with _LOCK:
        if kp.exists():
            return kp.read_text(encoding="utf-8").strip().encode("utf-8")
        kp.parent.mkdir(parents=True, exist_ok=True)
        v = os.urandom(32).hex()
        kp.write_text(v + "\n", encoding="utf-8")
        _chmod600(kp)
        return v.encode("utf-8")


# ---------------------------------------------------------------- hashing
def canonical_json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def payload_of(entry: dict) -> dict:
    return {k: v for k, v in entry.items() if k not in ("prev_hash", "entry_hash", "hmac")}


def compute_entry_hash(payload: dict, prev_hash: str) -> str:
    return hashlib.sha256((canonical_json(payload) + "|" + prev_hash).encode("utf-8")).hexdigest()


def compute_hmac(key: bytes, entry_hash: str) -> str:
    return hmac.new(key, entry_hash.encode("utf-8"), hashlib.sha256).hexdigest()


def _head_sig(key: bytes, seq: int, entry_hash: str, count: int) -> str:
    return hmac.new(key, f"head|{seq}|{entry_hash}|{count}".encode("utf-8"), hashlib.sha256).hexdigest()


def _write_head(key: bytes, seq: int, entry_hash: str, count: int) -> None:
    hp = head_path()
    hp.write_text(json.dumps({"seq": seq, "entry_hash": entry_hash, "count": count,
                              "hmac": _head_sig(key, seq, entry_hash, count)}) + "\n", encoding="utf-8")
    _chmod600(hp)


def _read_lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8", errors="replace")
    return text.split("\n")


# ---------------------------------------------------------------- shadow append
def _last_entry(path: Path) -> tuple[int, str, int]:
    """Return (last_seq, last_entry_hash, line_count)."""
    lines = [l for l in _read_lines(path) if l.strip()]
    if not lines:
        return 0, GENESIS, 0
    try:
        last = json.loads(lines[-1])
        return int(last["seq"]), str(last["entry_hash"]), len(lines)
    except Exception:
        # corrupted tail: keep appending, verification will flag the corruption
        return len(lines), "CORRUPTED:" + hashlib.sha256(lines[-1].encode("utf-8")).hexdigest(), len(lines)


def append_shadow(actor: dict | None, action: str, target_type: str = "", target_id="",
                  target_label: str = "", summary: str = "", snapshot=None) -> dict:
    actor = actor or SYSTEM_ACTOR
    key = seal_key(create=True)
    assert key is not None
    path = shadow_path()
    with _LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        last_seq, prev_hash, count = _last_entry(path)
        payload = {
            "seq": last_seq + 1,
            "ts": datetime.now().isoformat(timespec="seconds"),
            "actor": {"username": actor.get("username", ""), "name": actor.get("display_name", actor.get("name", "")),
                      "role": actor.get("role", "")},
            "action": action,
            "target": {"type": target_type or "", "id": "" if target_id is None else str(target_id),
                       "label": target_label or ""},
            "summary": summary or "",
            "snapshot": snapshot,
        }
        entry_hash = compute_entry_hash(payload, prev_hash)
        entry = dict(payload)
        entry["prev_hash"] = prev_hash
        entry["entry_hash"] = entry_hash
        entry["hmac"] = compute_hmac(key, entry_hash)
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"), default=str)
        needs_nl = False
        if path.exists() and path.stat().st_size > 0:
            with open(path, "rb") as f:
                f.seek(-1, os.SEEK_END)
                needs_nl = f.read(1) != b"\n"
        with open(path, "a", encoding="utf-8") as f:
            f.write(("\n" if needs_nl else "") + line + "\n")
            f.flush()
            os.fsync(f.fileno())
        _chmod600(path)
        _write_head(key, payload["seq"], entry_hash, count + 1)
        return entry


# ---------------------------------------------------------------- visible log (layer 1)
def add_visible(conn: sqlite3.Connection, actor: dict | None, action: str, target_type: str = "",
                target_id="", target_label: str = "", summary: str = "", detail=None) -> dict:
    actor = actor or SYSTEM_ACTOR
    cur = conn.execute(
        """INSERT INTO audit_logs (created_at, actor_username, actor_name, actor_role, action, target_type,
           target_id, target_label, summary, detail_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), actor.get("username", ""),
         actor.get("display_name", actor.get("name", "")), actor.get("role", ""), action, target_type or "",
         "" if target_id is None else str(target_id), target_label or "", summary or "",
         json.dumps(detail, ensure_ascii=False, default=str) if detail is not None else ""),
    )
    return get_visible(conn, cur.lastrowid)


def get_visible(conn: sqlite3.Connection, log_id: int) -> dict | None:
    r = conn.execute("SELECT * FROM audit_logs WHERE id = ?", (log_id,)).fetchone()
    return _visible_row(r) if r else None


def _visible_row(r) -> dict:
    d = dict(r)
    d["action_label"] = ACTION_LABELS.get(d["action"], d["action"])
    return d


def record(conn: sqlite3.Connection, actor: dict | None, action: str, target_type: str = "", target_id="",
           target_label: str = "", summary: str = "", snapshot=None) -> dict:
    """Write one event to BOTH layers (visible table + shadow hash chain)."""
    row = add_visible(conn, actor, action, target_type, target_id, target_label, summary, snapshot)
    append_shadow(actor, action, target_type, target_id, target_label, summary, snapshot)
    return row


def list_visible(conn: sqlite3.Connection, action: str | None = None, actor: str | None = None,
                 q: str | None = None, limit: int = 200) -> list[dict]:
    sql = "SELECT * FROM audit_logs WHERE 1=1"
    args: list = []
    if action and action != "all":
        if action.endswith("."):
            sql += " AND action LIKE ?"
            args.append(action + "%")
        else:
            sql += " AND action = ?"
            args.append(action)
    if actor:
        sql += " AND actor_username = ?"
        args.append(actor)
    if q:
        like = f"%{q.strip()}%"
        sql += (" AND (summary LIKE ? OR target_label LIKE ? OR actor_username LIKE ? OR actor_name LIKE ?"
                " OR action LIKE ? OR detail_json LIKE ?)")
        args += [like] * 6
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    return [_visible_row(r) for r in conn.execute(sql, args).fetchall()]


def count_visible(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0]


def export_visible_csv(rows: list[dict]) -> str:
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["日志ID", "时间", "操作人账号", "操作人姓名", "角色", "动作", "动作代码", "对象类型",
                "对象ID", "对象", "摘要", "详情"])
    role_cn = {"admin": "管理员", "member": "实验员", "system": "系统"}
    for r in rows:
        w.writerow([r["id"], r["created_at"], r["actor_username"], r["actor_name"],
                    role_cn.get(r["actor_role"], r["actor_role"]), r["action_label"], r["action"],
                    r["target_type"], r["target_id"], r["target_label"], r["summary"], r["detail_json"]])
    return "\ufeff" + buf.getvalue()


# ---------------------------------------------------------------- verification (shared with CLI)
def verify_shadow(path: Path | None = None, key: bytes | None = None) -> dict:
    """Verify the shadow log. Returns {ok, count, problems:[{line, seq, reason}], entries}."""
    path = path or shadow_path()
    problems: list[dict] = []
    entries: list[dict] = []
    if key is None:
        key = seal_key(create=False)

    raw_lines = _read_lines(path)
    numbered = [(i + 1, l) for i, l in enumerate(raw_lines) if l.strip()]

    if key is None and (numbered or head_path().exists()):
        problems.append({"line": 0, "seq": None, "reason": "找不到封印密钥（AUDIT_SEAL_KEY 或 data/.audit_seal.key），无法校验 HMAC"})

    prev_hash = GENESIS
    expected_seq = 1
    for lineno, line in numbered:
        try:
            e = json.loads(line)
            if not isinstance(e, dict):
                raise ValueError("not object")
        except Exception:
            problems.append({"line": lineno, "seq": None, "reason": "该行不是合法 JSON（内容被修改或截断）"})
            prev_hash = "CORRUPTED:" + hashlib.sha256(line.encode("utf-8")).hexdigest()
            expected_seq += 1
            continue
        entries.append(e)
        seq = e.get("seq")
        if seq != expected_seq:
            problems.append({"line": lineno, "seq": seq,
                             "reason": f"序号不连续：期望 seq={expected_seq}，实际 seq={seq}（可能有行被删除、插入或调换顺序）"})
        if e.get("prev_hash") != prev_hash:
            problems.append({"line": lineno, "seq": seq,
                             "reason": "prev_hash 与上一条的 entry_hash 不一致（哈希链断裂：有行被删除、修改或调换顺序）"})
        recomputed = compute_entry_hash(payload_of(e), str(e.get("prev_hash", "")))
        if recomputed != e.get("entry_hash"):
            problems.append({"line": lineno, "seq": seq,
                             "reason": "entry_hash 重算不一致（该行内容被修改）"})
        if key is not None:
            if not hmac.compare_digest(compute_hmac(key, str(e.get("entry_hash", ""))), str(e.get("hmac", ""))):
                problems.append({"line": lineno, "seq": seq, "reason": "HMAC 签名无效（内容被伪造或封印密钥不匹配）"})
        prev_hash = str(e.get("entry_hash", ""))
        expected_seq = (seq if isinstance(seq, int) else expected_seq) + 1

    # head anchor: detects truncation of the tail or deletion of the whole file
    hp = head_path()
    if hp.exists():
        try:
            head = json.loads(hp.read_text(encoding="utf-8"))
            h_seq, h_hash, h_count = int(head["seq"]), str(head["entry_hash"]), int(head["count"])
            if key is not None and not hmac.compare_digest(
                    _head_sig(key, h_seq, h_hash, h_count), str(head.get("hmac", ""))):
                problems.append({"line": 0, "seq": None, "reason": "链尾锚点文件 .shadow_audit.head 的 HMAC 无效（锚点被篡改）"})
            last_seq = entries[-1].get("seq") if entries else 0
            if h_count != len(numbered) or (entries and entries[-1].get("entry_hash") != h_hash):
                problems.append({"line": len(raw_lines), "seq": last_seq,
                                 "reason": f"日志与链尾锚点不符：锚点记录共 {h_count} 条（最新 seq={h_seq}），实际 {len(numbered)} 条（末尾可能有行被删除或日志文件被删除）"})
        except Exception:
            problems.append({"line": 0, "seq": None, "reason": "链尾锚点文件 .shadow_audit.head 损坏"})
    elif numbered:
        problems.append({"line": 0, "seq": None, "reason": "链尾锚点文件 .shadow_audit.head 缺失（可能被删除）"})

    return {"ok": not problems, "count": len(numbered), "problems": problems, "entries": entries,
            "path": str(path)}
