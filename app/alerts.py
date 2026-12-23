"""Expiry status calculation, notification formatting/dispatch and expiry scan."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import smtplib
import sqlite3
import ssl
import time
import urllib.parse
from datetime import date, datetime
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr

import httpx

from . import db

STATUS_LABELS = {
    "expired": "已过期",
    "urgent": "7天内到期",
    "warning": "30天内到期",
    "ok": "正常",
}
CATEGORY_LABELS = db.CATEGORIES


def parse_date(s: str | None) -> date | None:
    if not s:
        return None
    return datetime.strptime(s[:10], "%Y-%m-%d").date()


def expiry_status(expiry: str, today: date | None = None, warn1: int = 30, warn2: int = 7) -> dict:
    """Return status tier + days remaining (negative = overdue)."""
    today = today or date.today()
    exp = parse_date(expiry)
    if exp is None:
        return {"status": "ok", "days_left": None, "status_label": "未知", "days_text": "-"}
    days = (exp - today).days
    if days < 0:
        status = "expired"
        text = f"已过期 {-days} 天"
    elif days <= warn2:
        status = "urgent"
        text = "今天到期" if days == 0 else f"剩 {days} 天"
    elif days <= warn1:
        status = "warning"
        text = f"剩 {days} 天"
    else:
        status = "ok"
        text = "正常"
    return {"status": status, "days_left": days, "status_label": STATUS_LABELS[status], "days_text": text}


def enrich(item: dict, today: date | None = None, warn1: int = 30, warn2: int = 7) -> dict:
    d = dict(item)
    d.update(expiry_status(item["expiry_date"], today, warn1, warn2))
    d["category_label"] = CATEGORY_LABELS.get(item["category"], item["category"])
    return d


def summarize(items: list[dict]) -> dict:
    counts = {"total": len(items), "expired": 0, "urgent": 0, "warning": 0, "ok": 0}
    for it in items:
        counts[it["status"]] += 1
    return counts


def collect_due(conn: sqlite3.Connection, today: date | None = None) -> tuple[list[dict], dict]:
    s = db.get_alert_settings(conn)
    today = today or date.today()
    items = [enrich(i, today, s["warn_days_1"], s["warn_days_2"]) for i in db.list_items(conn)]
    due = [i for i in items if i["status"] != "ok"]
    order = {"expired": 0, "urgent": 1, "warning": 2}
    due.sort(key=lambda i: (order[i["status"]], i["days_left"]))
    return due, s


# ---------------------------------------------------------------- formatting
def _line(i: dict) -> str:
    who = f" · 负责人 {i['owner']}" if i.get("owner") else ""
    code = f"（{i['code']}）" if i.get("code") else ""
    return f"[{i['status_label']}] {i['name']}{code} · {i['category_label']} · 有效期至 {i['expiry_date']} · {i.get('days_text', '')}{who}"


def build_message(due: list[dict], today: date, warn1: int, warn2: int) -> tuple[str, str]:
    c = summarize(due)
    title = f"LabLedger 到期预警 {today.isoformat()}"
    head = (f"共 {len(due)} 项需要关注：已过期 {c['expired']} 项，"
            f"{warn2} 天内到期 {c['urgent']} 项，{warn1} 天内到期 {c['warning']} 项。")
    body = "\n".join(_line(i) for i in due[:50])
    if len(due) > 50:
        body += f"\n……其余 {len(due) - 50} 项请登录系统查看"
    return title, head + ("\n" + body if body else "")


def build_markdown(due: list[dict], today: date, warn1: int, warn2: int) -> tuple[str, str]:
    c = summarize(due)
    title = f"LabLedger 到期预警 {today.isoformat()}"
    lines = [f"### {title}",
             f"> 共 **{len(due)}** 项需要关注：已过期 **{c['expired']}** · {warn2}天内 **{c['urgent']}** · {warn1}天内 **{c['warning']}**",
             ""]
    icons = {"expired": "🔴", "urgent": "🟠", "warning": "🟡"}
    for i in due[:40]:
        code = f"（{i['code']}）" if i.get("code") else ""
        lines.append(f"- {icons[i['status']]} **{i['name']}**{code} {i['category_label']}，有效期至 {i['expiry_date']}，{i.get('days_text', '')}")
    if len(due) > 40:
        lines.append(f"- ……其余 {len(due) - 40} 项请登录系统查看")
    return title, "\n".join(lines)


def feishu_sign(secret: str, ts: int) -> str:
    string_to_sign = f"{ts}\n{secret}"
    digest = hmac.new(string_to_sign.encode("utf-8"), b"", digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def dingtalk_signed_url(url: str, secret: str) -> str:
    ts = str(round(time.time() * 1000))
    digest = hmac.new(secret.encode("utf-8"), f"{ts}\n{secret}".encode("utf-8"), hashlib.sha256).digest()
    sign = urllib.parse.quote_plus(base64.b64encode(digest))
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}timestamp={ts}&sign={sign}"


def webhook_payload(kind: str, due: list[dict], today: date, warn1: int, warn2: int) -> dict:
    if kind == "feishu":
        title, text = build_message(due, today, warn1, warn2)
        return {"msg_type": "text", "content": {"text": f"{title}\n{text}"}}
    if kind in ("dingtalk", "wecom"):
        title, md = build_markdown(due, today, warn1, warn2)
        return {"msgtype": "markdown", "markdown": {"title": title, "text": md}}
    title, text = build_message(due, today, warn1, warn2)
    return {
        "source": "LabLedger",
        "title": title,
        "text": text,
        "date": today.isoformat(),
        "counts": summarize(due),
        "items": [{k: i.get(k) for k in ("id", "category", "category_label", "code", "name", "expiry_date",
                                         "owner", "location", "status", "status_label", "days_left")} for i in due],
    }


# ---------------------------------------------------------------- dispatch
def send_webhook(kind: str, url: str, payload: dict, secret: str = "") -> tuple[bool, str]:
    try:
        if kind == "feishu" and secret:
            ts = int(time.time())
            payload = dict(payload, timestamp=str(ts), sign=feishu_sign(secret, ts))
        if kind == "dingtalk" and secret:
            url = dingtalk_signed_url(url, secret)
        r = httpx.post(url, json=payload, timeout=15)
        ok = 200 <= r.status_code < 300
        detail = f"HTTP {r.status_code}: {r.text[:300]}"
        if ok:
            try:
                j = r.json()
                # Feishu/DingTalk/WeCom return business error codes inside 200 responses
                code = j.get("code", j.get("errcode", j.get("StatusCode", 0)))
                if code not in (0, "0", None):
                    ok = False
            except Exception:
                pass
        return ok, detail
    except Exception as e:  # network errors etc.
        return False, f"{type(e).__name__}: {e}"


def send_email(s: dict, subject: str, text: str) -> tuple[bool, str]:
    try:
        recipients = [x.strip() for x in (s.get("smtp_to") or "").replace(";", ",").split(",") if x.strip()]
        if not recipients:
            return False, "未配置收件人 SMTP_TO"
        msg = MIMEText(text, "plain", "utf-8")
        msg["Subject"] = Header(subject, "utf-8")
        sender = s.get("smtp_user") or "labledger@localhost"
        msg["From"] = formataddr((str(Header("LabLedger 台账预警", "utf-8")), sender))
        msg["To"] = ", ".join(recipients)
        port = int(s.get("smtp_port") or 465)
        host = s["smtp_host"]
        if port == 465:
            server: smtplib.SMTP = smtplib.SMTP_SSL(host, port, timeout=20, context=ssl.create_default_context())
        else:
            server = smtplib.SMTP(host, port, timeout=20)
            try:
                server.starttls(context=ssl.create_default_context())
            except smtplib.SMTPNotSupportedError:
                pass
        try:
            if s.get("smtp_user") and s.get("smtp_pass"):
                server.login(s["smtp_user"], s["smtp_pass"])
            server.sendmail(sender, recipients, msg.as_string())
        finally:
            server.quit()
        return True, f"已发送至 {', '.join(recipients)}"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def run_expiry_scan(conn: sqlite3.Connection, dry_run: bool = False, trigger: str = "manual",
                    force: bool = False, today: date | None = None) -> dict:
    """Scan expiring/expired items, dispatch notifications and write alert_logs."""
    import os
    today = today or date.today()
    due, s_db = collect_due(conn, today)
    s = db.effective_alert_settings(conn)
    warn1, warn2 = s["warn_days_1"], s["warn_days_2"]
    counts = summarize(due)
    title, text = build_message(due, today, warn1, warn2)
    summary = (f"扫描完成：{len(due)} 项需关注（已过期 {counts['expired']}，{warn2}天内 {counts['urgent']}，"
               f"{warn1}天内 {counts['warning']}）")
    result = {
        "trigger": trigger,
        "dry_run": dry_run,
        "date": today.isoformat(),
        "summary": summary,
        "counts": counts,
        "items": due,
        "message": text,
        "dispatches": [],
    }

    if trigger == "scheduled" and not s_db.get("enabled"):
        result["dispatches"].append({"channel": "scheduler", "status": "skipped", "detail": "定时预警已关闭"})
        db.add_alert_log(conn, "scheduler", summary, len(due), "skipped", "定时预警已关闭")
        conn.commit()
        return result

    if not due and not force:
        result["dispatches"].append({"channel": "none", "status": "no_due", "detail": "没有到期或即将到期的记录，未发送通知"})
        db.add_alert_log(conn, "scan", summary, 0, "no_due", f"触发方式：{trigger}；无需要提醒的记录")
        conn.commit()
        return result

    if not due and force:
        text = f"{title}\n这是一条 LabLedger 测试消息：当前没有到期或即将到期的记录。"

    if dry_run:
        result["dispatches"].append({"channel": "dry_run", "status": "dry_run", "detail": "演练模式：仅生成预览，未发送"})
        db.add_alert_log(conn, "dry_run", summary, len(due), "dry_run", f"触发方式：{trigger}\n{text}")
        conn.commit()
        return result

    channels = []
    if s.get("webhook_url"):
        channels.append("webhook")
    if s.get("smtp_host") and s.get("smtp_to"):
        channels.append("email")

    if not channels:
        result["dispatches"].append({"channel": "dry_run", "status": "dry_run",
                                     "detail": "未配置 Webhook 或 SMTP，已记录扫描结果（演练）"})
        db.add_alert_log(conn, "dry_run", summary, len(due), "dry_run",
                         f"触发方式：{trigger}；未配置推送渠道\n{text}")
        conn.commit()
        return result

    secret = os.getenv("ALERT_WEBHOOK_SECRET", "")
    for ch in channels:
        if ch == "webhook":
            kind = s.get("webhook_type") or "generic"
            ok, detail = send_webhook(kind, s["webhook_url"], webhook_payload(kind, due, today, warn1, warn2), secret)
            name = f"webhook:{kind}"
        else:
            ok, detail = send_email(s, title, text)
            name = "email"
        status = "success" if ok else "failed"
        result["dispatches"].append({"channel": name, "status": status, "detail": detail})
        db.add_alert_log(conn, name, summary, len(due), status, f"触发方式：{trigger}；{detail}")
    conn.commit()
    return result
