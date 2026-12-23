#!/usr/bin/env python3
"""查看并校验 LabLedger 底层防篡改黑匣子日志（data/.shadow_audit.jsonl）。

用法（在项目根目录执行）：
    python tools/verify_shadow_log.py                     # 校验全部并列出时间线
    python tools/verify_shadow_log.py --only-deleted-logs # 只看管理员删除明面日志的记录
    python tools/verify_shadow_log.py --action item.delete
    python tools/verify_shadow_log.py --actor admin
    python tools/verify_shadow_log.py --tail 20
    python tools/verify_shadow_log.py --json
    python tools/verify_shadow_log.py --data-dir D:\\LabLedger\\data   # 指定数据目录

退出码：0 = 校验通过；1 = 检测到篡改 / 删行 / 签名无效。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import audit  # noqa: E402

ROLE_CN = {"admin": "管理员", "member": "实验员", "system": "系统", "guest": "游客"}
HIGHLIGHT = {"visible_log.delete", "visible_log.batch_delete", "item.delete", "user.delete"}
DELETED_LOG_ACTIONS = {"visible_log.delete", "visible_log.batch_delete"}


def _use_color() -> bool:
    return sys.stdout.isatty() and os.getenv("NO_COLOR") is None and os.name != "nt" or (
        os.name == "nt" and os.getenv("WT_SESSION") is not None)


def c(text: str, code: str) -> str:
    if not _use_color():
        return text
    return f"\033[{code}m{text}\033[0m"


def _short(obj, n: int = 160) -> str:
    if obj is None:
        return ""
    s = json.dumps(obj, ensure_ascii=False, default=str)
    return s if len(s) <= n else s[: n - 1] + "…"


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="校验并查看 LabLedger 底层防篡改黑匣子日志")
    ap.add_argument("--only-deleted-logs", action="store_true", help="只显示管理员删除明面日志的记录（含被删日志快照）")
    ap.add_argument("--action", help="按动作前缀筛选，如 item.delete / user. / visible_log.")
    ap.add_argument("--actor", help="按操作人账号筛选")
    ap.add_argument("--tail", type=int, help="只显示最后 N 条")
    ap.add_argument("--json", action="store_true", help="以 JSON 输出")
    ap.add_argument("--data-dir", help="数据目录（默认与数据库同目录，即 data/）")
    ap.add_argument("--full", action="store_true", help="显示完整快照")
    args = ap.parse_args(argv)

    if args.data_dir:
        d = Path(args.data_dir).resolve()
        path = d / ".shadow_audit.jsonl"
        # point audit helpers (head / key) at the chosen directory
        audit.data_dir = lambda: d  # type: ignore[assignment]
    else:
        path = audit.shadow_path()

    res = audit.verify_shadow(path)
    entries = res["entries"]

    shown = entries
    if args.only_deleted_logs:
        shown = [e for e in shown if e.get("action") in DELETED_LOG_ACTIONS]
    if args.action:
        shown = [e for e in shown if str(e.get("action", "")).startswith(args.action)]
    if args.actor:
        shown = [e for e in shown if (e.get("actor") or {}).get("username") == args.actor]
    if args.tail and args.tail > 0:
        shown = shown[-args.tail:]

    if args.json:
        print(json.dumps({"ok": res["ok"], "count": res["count"], "problems": res["problems"],
                          "path": str(path), "entries": shown}, ensure_ascii=False, indent=2, default=str))
        return 0 if res["ok"] else 1

    print("=" * 78)
    print("LabLedger 底层防篡改黑匣子日志（SHA-256 哈希链 + HMAC 封印）")
    print(f"文件：{path}")
    print("=" * 78)
    if not path.exists() and res["ok"]:
        print("ℹ️  黑匣子日志尚不存在（系统还没有任何需要记录的操作）。")
        return 0
    if res["ok"]:
        print(c(f"✅ 哈希链与 HMAC 签名校验通过（共 {res['count']} 条，未被篡改或删行）", "32;1"))
    else:
        print(c("❌ 检测到篡改/删行！", "31;1"))
        for p in res["problems"]:
            where = f"第 {p['line']} 行" if p.get("line") else "整体"
            seq = f"（seq={p['seq']}）" if p.get("seq") is not None else ""
            print(c(f"   - {where}{seq}：{p['reason']}", "31"))

    print("-" * 78)
    if not shown:
        print("（没有符合筛选条件的记录）")
    for e in shown:
        a = e.get("actor") or {}
        t = e.get("target") or {}
        act = str(e.get("action", ""))
        label = audit.ACTION_LABELS.get(act, act)
        head = (f"#{e.get('seq')}  {e.get('ts')}  "
                f"{a.get('name') or a.get('username')}（{a.get('username')}，{ROLE_CN.get(a.get('role'), a.get('role'))}）  "
                f"[{label} / {act}]")
        if act in HIGHLIGHT:
            head = c("▶ " + head, "33;1")
        print(head)
        tgt = f"{t.get('type', '')}" + (f" #{t.get('id')}" if t.get("id") else "") + (f" {t.get('label')}" if t.get("label") else "")
        print(f"     摘要：{e.get('summary', '')}")
        if tgt.strip():
            print(f"     对象：{tgt}")
        snap = e.get("snapshot")
        if snap is not None:
            if act in DELETED_LOG_ACTIONS and isinstance(snap, dict):
                deleted = snap.get("deleted_logs") or ([snap["deleted_log"]] if snap.get("deleted_log") else [])
                print(f"     被删除的明面日志（共 {len(deleted)} 条，完整快照）：")
                for dl in deleted:
                    print(f"       · 明面#{dl.get('id')} {dl.get('created_at')} {dl.get('actor_name')}"
                          f"（{dl.get('actor_username')}）{audit.ACTION_LABELS.get(dl.get('action'), dl.get('action'))}："
                          f"{dl.get('summary')}")
                    if args.full and dl.get("detail_json"):
                        print(f"         详情：{dl.get('detail_json')}")
            else:
                print(f"     快照：{json.dumps(snap, ensure_ascii=False, default=str) if args.full else _short(snap)}")
        print(f"     哈希：{str(e.get('entry_hash', ''))[:16]}…  上一哈希：{str(e.get('prev_hash', ''))[:16]}…")
    print("-" * 78)
    print(f"显示 {len(shown)} / {res['count']} 条")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
