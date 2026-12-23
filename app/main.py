"""LabLedger FastAPI application."""
from __future__ import annotations

import asyncio
import html
import logging
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from typing import Any, Literal

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from . import __version__, ai_parser, alerts, audit, auth, config, csv_io, db, qr, seed

log = logging.getLogger("labledger")
STATIC = config.BASE_DIR / "static"

Category = Literal["instrument", "material", "certificate"]


# ---------------------------------------------------------------- validation helpers
def valid_date(v: str | None, field: str) -> str | None:
    if v is None or str(v).strip() == "":
        return None
    try:
        return datetime.strptime(str(v).strip()[:10], "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        raise ValueError(f"{field} 日期格式应为 YYYY-MM-DD")


class ItemIn(BaseModel):
    category: Category
    code: str = ""
    name: str = Field(min_length=1)
    model_spec: str = ""
    issuer: str = ""
    last_date: str | None = None
    expiry_date: str
    location: str = ""
    owner: str = ""
    status_note: str = ""

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("名称不能为空")
        return v

    @field_validator("expiry_date")
    @classmethod
    def _exp(cls, v: str) -> str:
        d = valid_date(v, "有效期至")
        if not d:
            raise ValueError("有效期至不能为空")
        return d

    @field_validator("last_date")
    @classmethod
    def _last(cls, v: str | None) -> str | None:
        return valid_date(v, "上次日期")


class ItemPatch(BaseModel):
    category: Category | None = None
    code: str | None = None
    name: str | None = None
    model_spec: str | None = None
    issuer: str | None = None
    last_date: str | None = None
    expiry_date: str | None = None
    location: str | None = None
    owner: str | None = None
    status_note: str | None = None

    @field_validator("expiry_date")
    @classmethod
    def _exp(cls, v: str | None) -> str | None:
        if v is None:
            return None
        d = valid_date(v, "有效期至")
        if not d:
            raise ValueError("有效期至不能为空")
        return d

    @field_validator("last_date")
    @classmethod
    def _last(cls, v: str | None) -> str | None:
        return valid_date(v, "上次日期")

    @field_validator("name")
    @classmethod
    def _name(cls, v: str | None) -> str | None:
        if v is not None and not v.strip():
            raise ValueError("名称不能为空")
        return v.strip() if v is not None else None


class RenewIn(BaseModel):
    event_date: str | None = None
    new_expiry_date: str
    agency: str = ""
    result_note: str = ""
    code: str | None = None

    @field_validator("new_expiry_date")
    @classmethod
    def _exp(cls, v: str) -> str:
        d = valid_date(v, "新有效期至")
        if not d:
            raise ValueError("新有效期至不能为空")
        return d

    @field_validator("event_date")
    @classmethod
    def _ev(cls, v: str | None) -> str | None:
        return valid_date(v, "检定/续期日期")


class SettingsIn(BaseModel):
    webhook_type: Literal["feishu", "dingtalk", "wecom", "generic"] | None = None
    webhook_url: str | None = None
    smtp_host: str | None = None
    smtp_port: int | None = Field(default=None, ge=1, le=65535)
    smtp_user: str | None = None
    smtp_pass: str | None = None
    smtp_to: str | None = None
    warn_days_1: int | None = Field(default=None, ge=1, le=3650)
    warn_days_2: int | None = Field(default=None, ge=0, le=3650)
    daily_hour: int | None = Field(default=None, ge=0, le=23)
    enabled: bool | None = None
    clear_webhook: bool = False
    clear_smtp_pass: bool = False


class ScanIn(BaseModel):
    dry_run: bool = False
    force: bool = False  # send even if nothing is due (test dispatch)


class ParseIn(BaseModel):
    text: str = Field(min_length=1, max_length=20000)


# ---------------------------------------------------------------- scheduler
async def _scheduler_loop() -> None:
    """Lightweight daily scheduler: runs the scan once per day at/after daily_hour (local time)."""
    await asyncio.sleep(5)
    while True:
        try:
            with db.session() as conn:
                s = db.get_alert_settings(conn)
                now = datetime.now()
                today_s = now.date().isoformat()
                if s["enabled"] and now.hour >= int(s["daily_hour"]) and s.get("last_auto_scan") != today_s:
                    await asyncio.to_thread(alerts.run_expiry_scan, conn, False, "scheduled")
                    db.set_last_auto_scan(conn, today_s)
                    conn.commit()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # never crash the loop
            log.warning("scheduler error: %s", e)
        await asyncio.sleep(60)


@asynccontextmanager
async def lifespan(app: FastAPI):
    with db.session() as conn:
        db.init_db(conn)
        if config.auto_seed():
            n = seed.seed_demo(conn)
            if n:
                log.info("seeded %d demo records", n)
        if auth.seed_users(conn):
            log.info("seeded default accounts admin / lab01")
    try:
        audit.seal_key(create=True)
        v = audit.verify_shadow()
        if not v["ok"]:
            log.warning("shadow audit log verification FAILED: %s", v["problems"])
    except Exception as e:  # never block startup
        log.warning("shadow audit check error: %s", e)
    task = None
    if config.scheduler_enabled():
        task = asyncio.create_task(_scheduler_loop())
    yield
    if task:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass


app = FastAPI(title="LabLedger 实验室台账与到期预警", version=__version__, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")


def _settings_public(conn) -> dict:
    s = db.get_alert_settings(conn)
    eff = db.effective_alert_settings(conn)
    url = eff.get("webhook_url") or ""
    masked_url = ""
    if url:
        # keep scheme + host, hide the token part
        try:
            from urllib.parse import urlsplit
            p = urlsplit(url)
            masked_url = f"{p.scheme}://{p.netloc}/****{url[-4:] if len(url) > 4 else ''}"
        except Exception:
            masked_url = "****"
    return {
        "webhook_type": s["webhook_type"],
        "webhook_configured": bool(url),
        "webhook_url_masked": masked_url,
        "smtp_host": eff.get("smtp_host", ""),
        "smtp_port": s["smtp_port"],
        "smtp_user": eff.get("smtp_user", ""),
        "smtp_pass_configured": bool(eff.get("smtp_pass")),
        "smtp_to": eff.get("smtp_to", ""),
        "email_configured": bool(eff.get("smtp_host") and eff.get("smtp_to")),
        "warn_days_1": s["warn_days_1"],
        "warn_days_2": s["warn_days_2"],
        "daily_hour": s["daily_hour"],
        "enabled": bool(s["enabled"]),
        "last_auto_scan": s.get("last_auto_scan"),
        "updated_at": s["updated_at"],
    }


def _enrich_all(conn, items: list[dict]) -> list[dict]:
    s = db.get_alert_settings(conn)
    return [alerts.enrich(i, date.today(), s["warn_days_1"], s["warn_days_2"]) for i in items]


def _get_or_404(conn, item_id: int) -> dict:
    item = db.get_item(conn, item_id)
    if item is None:
        raise HTTPException(404, "记录不存在")
    return item


def _base_url(request: Request) -> str:
    return config.public_base_url() or str(request.base_url).rstrip("/")


# ---------------------------------------------------------------- pages
@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store, no-cache, must-revalidate"})


@app.get("/health")
def health():
    with db.session() as conn:
        n = db.count_items(conn)
    return {"status": "ok", "app": "LabLedger", "version": __version__, "items": n,
            "date": date.today().isoformat()}


@app.get("/api/meta")
def meta():
    cfg = config.llm_config()
    return {"categories": db.CATEGORIES, "ai_mode": "llm" if cfg["api_key"] else "local_rules",
            "ai_model": cfg["model"] if cfg["api_key"] else None, "today": date.today().isoformat(),
            "samples": ai_parser.SAMPLE_TEXTS, "version": __version__}


# ---------------------------------------------------------------- items
@app.get("/api/items")
def list_items(category: str | None = None, status: str | None = None, q: str | None = None):
    if category and category not in db.CATEGORIES and category != "all":
        raise HTTPException(400, "类别无效")
    with db.session() as conn:
        items = _enrich_all(conn, db.list_items(conn, category, q))
    if status and status != "all":
        if status == "attention":
            items = [i for i in items if i["status"] != "ok"]
        else:
            items = [i for i in items if i["status"] == status]
    return {"items": items, "count": len(items)}


@app.get("/api/stats")
def stats():
    with db.session() as conn:
        items = _enrich_all(conn, db.list_items(conn))
        s = db.get_alert_settings(conn)
    by_cat = {c: alerts.summarize([i for i in items if i["category"] == c]) for c in db.CATEGORIES}
    return {"overall": alerts.summarize(items), "by_category": by_cat,
            "warn_days_1": s["warn_days_1"], "warn_days_2": s["warn_days_2"], "today": date.today().isoformat()}


def _label(item: dict) -> str:
    return f"{item['name']}" + (f"（{item['code']}）" if item.get("code") else "")


@app.post("/api/items", status_code=201)
def create_item(body: ItemIn, user: dict = Depends(auth.require_login)):
    with db.session() as conn:
        item = db.create_item(conn, body.model_dump())
        db.add_calibration_log(conn, item["id"], item["last_date"] or date.today().isoformat(),
                               item["expiry_date"], item["issuer"], "初始登记")
        audit.record(conn, user, "item.create", "item", item["id"], _label(item),
                     f"新增{db.CATEGORIES[item['category']]}「{_label(item)}」，有效期至 {item['expiry_date']}",
                     snapshot=item)
        return _enrich_all(conn, [item])[0]


@app.get("/api/items/{item_id}")
def get_item(item_id: int):
    with db.session() as conn:
        item = _get_or_404(conn, item_id)
        d = _enrich_all(conn, [item])[0]
        d["history"] = db.list_calibration_logs(conn, item_id)
        return d


@app.put("/api/items/{item_id}")
def update_item(item_id: int, body: ItemPatch, user: dict = Depends(auth.require_login)):
    data = {k: v for k, v in body.model_dump(exclude_unset=True).items()}
    with db.session() as conn:
        before = dict(_get_or_404(conn, item_id))
        item = db.update_item(conn, item_id, data)
        changed = {k: {"before": before.get(k), "after": item.get(k)} for k in db.ITEM_FIELDS
                   if before.get(k) != item.get(k)}
        names = "、".join(changed) if changed else "无字段变化"
        audit.record(conn, user, "item.update", "item", item_id, _label(item),
                     f"修改「{_label(item)}」：{names}", snapshot={"before": before, "after": item, "changed": changed})
        return _enrich_all(conn, [item])[0]


@app.delete("/api/items/{item_id}")
def delete_item(item_id: int, user: dict = Depends(auth.require_admin)):
    with db.session() as conn:
        item = dict(_get_or_404(conn, item_id))
        history = db.list_calibration_logs(conn, item_id)
        db.delete_item(conn, item_id)
        audit.record(conn, user, "item.delete", "item", item_id, _label(item),
                     f"删除「{_label(item)}」（{db.CATEGORIES[item['category']]}）",
                     snapshot={"item": item, "history": history})
        return {"ok": True, "deleted": item_id}


@app.post("/api/items/{item_id}/renew")
def renew_item(item_id: int, body: RenewIn, user: dict = Depends(auth.require_login)):
    with db.session() as conn:
        before = dict(_get_or_404(conn, item_id))
        res = db.renew_item(conn, item_id, body.event_date or date.today().isoformat(), body.new_expiry_date,
                            body.agency, body.result_note, body.code)
        audit.record(conn, user, "item.renew", "item", item_id, _label(res["item"]),
                     f"「{_label(res['item'])}」续期/校准：有效期 {before['expiry_date']} → {res['item']['expiry_date']}",
                     snapshot={"before": before, "after": res["item"], "log": res["log"]})
        return {"item": _enrich_all(conn, [res["item"]])[0], "log": res["log"],
                "history": db.list_calibration_logs(conn, item_id)}


@app.get("/api/items/{item_id}/history")
def item_history(item_id: int):
    with db.session() as conn:
        _get_or_404(conn, item_id)
        return {"history": db.list_calibration_logs(conn, item_id)}


@app.get("/api/items/{item_id}/qr.svg")
def item_qr(item_id: int, request: Request, scale: int = Query(6, ge=1, le=20)):
    with db.session() as conn:
        _get_or_404(conn, item_id)
    url = f"{_base_url(request)}/item/{item_id}"
    svg = qr.make_qr_svg(url, scale=scale)
    return Response(svg, media_type="image/svg+xml",
                    headers={"Cache-Control": "no-cache", "X-QR-Target": url})


# ---------------------------------------------------------------- AI parse
@app.post("/api/ai/parse")
def ai_parse(body: ParseIn, user: dict = Depends(auth.require_login)):
    if not body.text.strip():
        raise HTTPException(400, "文本不能为空")
    res = ai_parser.parse_text(body.text)
    res["category_label"] = db.CATEGORIES.get(res["category"], res["category"])
    return res


# ---------------------------------------------------------------- CSV
def _csv_response(content: str, filename: str) -> Response:
    from urllib.parse import quote
    return Response(content.encode("utf-8"), media_type="text/csv; charset=utf-8", headers={
        "Content-Disposition": f"attachment; filename=\"{filename}\"; filename*=UTF-8''{quote(filename)}"})


@app.get("/api/csv/template")
def csv_template(category: str | None = None):
    return _csv_response(csv_io.template_csv(category), f"labledger_template_{category or 'all'}.csv")


@app.get("/api/csv/export")
def csv_export(category: str | None = None, status: str | None = None, q: str | None = None):
    with db.session() as conn:
        items = _enrich_all(conn, db.list_items(conn, category, q))
    if status and status != "all":
        items = [i for i in items if (i["status"] != "ok" if status == "attention" else i["status"] == status)]
    fname = f"labledger_export_{date.today().strftime('%Y%m%d')}.csv"
    return _csv_response(csv_io.export_csv(items), fname)


@app.post("/api/csv/import")
async def csv_import(file: UploadFile = File(...), default_category: str | None = Form(None),
                     update_existing: bool = Form(True), user: dict = Depends(auth.require_login)):
    raw = await file.read()
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(413, "文件过大（上限 5MB）")
    with db.session() as conn:
        res = csv_io.import_csv(conn, raw, default_category, update_existing)
        audit.record(conn, user, "csv.import", "csv", "", file.filename or "",
                     f"CSV 导入「{file.filename or ''}」：读取 {res.get('total', 0)} 行，新增 {res.get('created', 0)}，"
                     f"更新 {res.get('updated', 0)}，跳过 {res.get('skipped', 0)}，失败 {res.get('failed', 0)}",
                     snapshot={k: v for k, v in res.items()})
        return res


# ---------------------------------------------------------------- alerts
@app.get("/api/alerts/settings")
def get_settings(user: dict = Depends(auth.require_admin)):
    with db.session() as conn:
        return _settings_public(conn)


@app.put("/api/alerts/settings")
def put_settings(body: SettingsIn, user: dict = Depends(auth.require_admin)):
    data = body.model_dump(exclude_unset=True)
    clear_webhook = data.pop("clear_webhook", False)
    clear_pass = data.pop("clear_smtp_pass", False)
    # ignore empty / masked secrets so saving the form never wipes stored credentials
    for k in ("webhook_url", "smtp_pass"):
        v = data.get(k)
        if v is not None and (v.strip() == "" or "****" in v):
            data.pop(k)
    if data.get("warn_days_1") is not None or data.get("warn_days_2") is not None:
        with db.session() as conn:
            cur = db.get_alert_settings(conn)
        w1 = data.get("warn_days_1") or cur["warn_days_1"]
        w2 = data.get("warn_days_2") if data.get("warn_days_2") is not None else cur["warn_days_2"]
        if w2 > w1:
            raise HTTPException(400, "紧急提醒天数不能大于提前提醒天数")
    if clear_webhook:
        data["webhook_url"] = ""
    if clear_pass:
        data["smtp_pass"] = ""
    with db.session() as conn:
        before = db.get_alert_settings(conn)
        db.update_alert_settings(conn, data)
        after = db.get_alert_settings(conn)
        secret_keys = {"webhook_url", "smtp_pass"}
        changed = {k: ({"changed": True} if k in secret_keys else {"before": before.get(k), "after": after.get(k)})
                   for k in db.SETTING_FIELDS if before.get(k) != after.get(k)}
        audit.record(conn, user, "alerts.settings_update", "settings", 1, "预警与推送设置",
                     "修改预警与推送设置：" + ("、".join(changed) if changed else "无变化"),
                     snapshot={"changed": changed})
        return _settings_public(conn)


@app.post("/api/alerts/scan")
def scan(body: ScanIn | None = None, user: dict = Depends(auth.require_admin)):
    body = body or ScanIn()
    with db.session() as conn:
        res = alerts.run_expiry_scan(conn, dry_run=body.dry_run, trigger="manual", force=body.force)
        audit.record(conn, user, "alerts.scan", "alerts", "", "手动扫描",
                     f"手动扫描预警（{'演练' if body.dry_run else '推送'}{'，强制' if body.force else ''}）：{res.get('summary', '')}",
                     snapshot={"dry_run": body.dry_run, "force": body.force, "summary": res.get("summary"),
                               "dispatches": res.get("dispatches")})
    return res


@app.get("/api/alerts/logs")
def alert_logs(limit: int = Query(50, ge=1, le=500), user: dict = Depends(auth.require_login)):
    with db.session() as conn:
        return {"logs": db.list_alert_logs(conn, limit)}


@app.post("/api/admin/seed")
def admin_seed(user: dict = Depends(auth.require_admin)):
    """Insert demo records only when the ledger is empty."""
    with db.session() as conn:
        n = seed.seed_demo(conn)
        if n:
            audit.record(conn, user, "item.seed", "item", "", "演示数据", f"写入 {n} 条演示数据", snapshot={"seeded": n})
    return {"seeded": n}


# ---------------------------------------------------------------- auth
class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class ChangePasswordIn(BaseModel):
    old_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=4, max_length=256)


class UserCreateIn(BaseModel):
    username: str = Field(min_length=2, max_length=32)
    display_name: str = Field(default="", max_length=64)
    role: Literal["admin", "member"] = "member"
    password: str = Field(min_length=4, max_length=256)

    @field_validator("username")
    @classmethod
    def _u(cls, v: str) -> str:
        import re
        v = v.strip()
        if not re.fullmatch(r"[A-Za-z0-9_.\-]+", v):
            raise ValueError("用户名只能包含字母、数字、下划线、点和短横线")
        return v


class UserPatchIn(BaseModel):
    display_name: str | None = Field(default=None, max_length=64)
    role: Literal["admin", "member"] | None = None
    is_active: bool | None = None
    password: str | None = Field(default=None, min_length=4, max_length=256)


class BatchDeleteIn(BaseModel):
    ids: list[int] = []
    clear_all: bool = False


def _set_cookie(resp: Response, token: str) -> None:
    resp.set_cookie(auth.COOKIE_NAME, token, httponly=True, samesite="lax", path="/",
                    max_age=auth.SESSION_DAYS * 86400)


@app.post("/api/auth/login")
def auth_login(body: LoginIn):
    username = body.username.strip()
    with db.session() as conn:
        u = auth.get_user_by_username(conn, username)
        if u is None or not auth.verify_password(body.password, u["password_hash"]):
            audit.append_shadow({"username": username, "name": "", "role": "guest"}, "auth.login_failed",
                                "user", u["id"] if u else "", username, f"账号「{username}」登录失败：用户名或密码错误")
            raise HTTPException(401, "用户名或密码错误")
        if not u["is_active"]:
            raise HTTPException(403, "该账号已被禁用，请联系管理员")
        token = auth.create_session(conn, u["id"])
        pu = auth.public_user(u)
        audit.record(conn, pu, "auth.login", "user", u["id"], username,
                     f"{pu['display_name']}（{pu['role_label']}）登录系统")
    resp = JSONResponse({"user": pu, "token": token, "must_change_password": bool(pu.get("must_change_password"))})
    _set_cookie(resp, token)
    return resp


@app.post("/api/auth/logout")
def auth_logout(request: Request):
    token = auth.token_from_request(request)
    with db.session() as conn:
        u = auth.user_for_token(conn, token)
        if token:
            auth.delete_session(conn, token)
        if u:
            audit.record(conn, u, "auth.logout", "user", u["id"], u["username"],
                         f"{u['display_name']}（{u['role_label']}）退出登录")
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(auth.COOKIE_NAME, path="/")
    return resp


@app.get("/api/auth/me")
def auth_me(request: Request):
    u = auth.current_user(request)
    return {"user": u, "role": u["role"] if u else "guest",
            "must_change_password": bool(u and u.get("must_change_password"))}


@app.post("/api/auth/change-password")
def auth_change_password(body: ChangePasswordIn, request: Request, user: dict = Depends(auth.require_login)):
    with db.session() as conn:
        full = auth.get_user(conn, user["id"])
        if full is None or not auth.verify_password(body.old_password, full["password_hash"]):
            raise HTTPException(400, "原密码不正确")
        if body.new_password == body.old_password:
            raise HTTPException(400, "新密码不能与原密码相同")
        auth.set_password(conn, user["id"], body.new_password)
        conn.execute("UPDATE users SET must_change_password = 0 WHERE id = ?", (user["id"],))
        # invalidate other sessions of this user
        auth.delete_user_sessions(conn, user["id"], keep_token=auth.token_from_request(request))
        audit.record(conn, user, "auth.change_password", "user", user["id"], user["username"],
                     f"{user['display_name']} 修改了自己的登录密码")
    return {"ok": True}


# ---------------------------------------------------------------- user management (admin only)
@app.get("/api/users")
def users_list(user: dict = Depends(auth.require_admin)):
    with db.session() as conn:
        return {"users": auth.list_users(conn)}


@app.post("/api/users", status_code=201)
def users_create(body: UserCreateIn, user: dict = Depends(auth.require_admin)):
    with db.session() as conn:
        if auth.get_user_by_username(conn, body.username):
            raise HTTPException(409, "用户名已存在")
        nu = auth.create_user(conn, body.username, body.display_name.strip(), body.role, body.password)
        audit.record(conn, user, "user.create", "user", nu["id"], nu["username"],
                     f"新增成员「{nu['display_name']}」（{nu['username']}，{nu['role_label']}）", snapshot=nu)
        return nu


@app.patch("/api/users/{user_id}")
def users_update(user_id: int, body: UserPatchIn, user: dict = Depends(auth.require_admin)):
    data = body.model_dump(exclude_unset=True)
    with db.session() as conn:
        target = auth.get_user(conn, user_id)
        if target is None:
            raise HTTPException(404, "成员不存在")
        is_active_admin = target["role"] == "admin" and target["is_active"]
        if is_active_admin:
            demote = data.get("role") == "member"
            disable = data.get("is_active") is False
            if (demote or disable) and auth.count_active_admins(conn, exclude_id=user_id) == 0:
                raise HTTPException(400, "不能禁用或降级最后一个启用状态的管理员")
        changes = []
        if data.get("display_name") is not None and data["display_name"].strip() != target["display_name"]:
            conn.execute("UPDATE users SET display_name = ?, updated_at = ? WHERE id = ?",
                         (data["display_name"].strip() or target["username"], db.now_str(), user_id))
            changes.append(f"姓名 → {data['display_name'].strip()}")
        if data.get("role") is not None and data["role"] != target["role"]:
            conn.execute("UPDATE users SET role = ?, updated_at = ? WHERE id = ?",
                         (data["role"], db.now_str(), user_id))
            changes.append(f"角色 → {auth.ROLE_LABELS[data['role']]}")
        if data.get("is_active") is not None and bool(data["is_active"]) != bool(target["is_active"]):
            conn.execute("UPDATE users SET is_active = ?, updated_at = ? WHERE id = ?",
                         (1 if data["is_active"] else 0, db.now_str(), user_id))
            changes.append("启用" if data["is_active"] else "禁用")
            if not data["is_active"]:
                auth.delete_user_sessions(conn, user_id)
        if data.get("password"):
            auth.set_password(conn, user_id, data["password"])
            auth.delete_user_sessions(conn, user_id)
            changes.append("重置密码")
        after = auth.public_user(auth.get_user(conn, user_id))
        if changes:
            audit.record(conn, user, "user.update", "user", user_id, target["username"],
                         f"修改成员「{target['display_name']}」（{target['username']}）：" + "，".join(changes),
                         snapshot={"before": auth.public_user(target), "after": after, "changes": changes})
        return after


@app.delete("/api/users/{user_id}")
def users_delete(user_id: int, user: dict = Depends(auth.require_admin)):
    with db.session() as conn:
        target = auth.get_user(conn, user_id)
        if target is None:
            raise HTTPException(404, "成员不存在")
        if target["id"] == user["id"]:
            raise HTTPException(400, "不能删除当前登录的自己")
        if target["role"] == "admin" and target["is_active"] and auth.count_active_admins(conn, exclude_id=user_id) == 0:
            raise HTTPException(400, "不能删除最后一个启用状态的管理员")
        auth.delete_user_sessions(conn, user_id)
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        audit.record(conn, user, "user.delete", "user", user_id, target["username"],
                     f"删除成员「{target['display_name']}」（{target['username']}，{auth.ROLE_LABELS[target['role']]}）",
                     snapshot=auth.public_user(target))
    return {"ok": True, "deleted": user_id}


# ---------------------------------------------------------------- visible audit logs (layer 1)
@app.get("/api/audit-logs")
def audit_logs_list(action: str | None = None, actor: str | None = None, q: str | None = None,
                    limit: int = Query(200, ge=1, le=5000), user: dict = Depends(auth.require_login)):
    with db.session() as conn:
        rows = audit.list_visible(conn, action, actor, q, limit)
        return {"logs": rows, "count": len(rows), "total": audit.count_visible(conn),
                "actions": audit.ACTION_LABELS}


@app.get("/api/audit-logs/export")
def audit_logs_export(action: str | None = None, actor: str | None = None, q: str | None = None,
                      user: dict = Depends(auth.require_login)):
    with db.session() as conn:
        rows = audit.list_visible(conn, action, actor, q, 100000)
    fname = f"labledger_audit_logs_{date.today().strftime('%Y%m%d')}.csv"
    return _csv_response(audit.export_visible_csv(rows), fname)


def _log_actor(row: dict) -> dict:
    return {"username": row["actor_username"], "name": row["actor_name"], "role": row["actor_role"]}


@app.post("/api/audit-logs/batch-delete")
def audit_logs_batch_delete(body: BatchDeleteIn, user: dict = Depends(auth.require_admin)):
    with db.session() as conn:
        if body.clear_all:
            rows = [dict(r) for r in conn.execute("SELECT * FROM audit_logs ORDER BY id ASC").fetchall()]
        else:
            ids = sorted(set(body.ids))
            if not ids:
                raise HTTPException(400, "请选择要删除的日志")
            marks = ",".join("?" for _ in ids)
            rows = [dict(r) for r in conn.execute(
                f"SELECT * FROM audit_logs WHERE id IN ({marks}) ORDER BY id ASC", ids).fetchall()]
        if rows:
            marks = ",".join("?" for _ in rows)
            conn.execute(f"DELETE FROM audit_logs WHERE id IN ({marks})", [r["id"] for r in rows])
    if rows:
        audit.append_shadow(user, "visible_log.batch_delete", "audit_log", "",
                            "全部明面日志" if body.clear_all else f"{len(rows)} 条明面日志",
                            f"管理员 {user['display_name']}（{user['username']}）"
                            f"{'清空全部' if body.clear_all else '批量删除'}明面操作日志 {len(rows)} 条："
                            + "、".join("#" + str(r["id"]) for r in rows[:50]) + ("…" if len(rows) > 50 else ""),
                            snapshot={"clear_all": body.clear_all, "deleted_count": len(rows),
                                      "deleted_logs": rows})
    return {"ok": True, "deleted": len(rows)}


@app.delete("/api/audit-logs/{log_id}")
def audit_logs_delete(log_id: int, user: dict = Depends(auth.require_admin)):
    with db.session() as conn:
        row = conn.execute("SELECT * FROM audit_logs WHERE id = ?", (log_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "日志不存在")
        row = dict(row)
        conn.execute("DELETE FROM audit_logs WHERE id = ?", (log_id,))
    audit.append_shadow(user, "visible_log.delete", "audit_log", log_id,
                        f"#{log_id} {row['summary']}",
                        f"管理员 {user['display_name']}（{user['username']}）删除了明面操作日志 #{log_id}"
                        f"（原记录：{row['actor_name']} {audit.ACTION_LABELS.get(row['action'], row['action'])} · {row['summary']}）",
                        snapshot={"deleted_log": row})
    return {"ok": True, "deleted": log_id}


# ---------------------------------------------------------------- mobile scan page
MOBILE_BANNER = {
    "expired": ("❌", "已过期，请停用送检", "expired"),
    "urgent": ("⚠️", "即将到期", "urgent"),
    "warning": ("⚠️", "即将到期", "warning"),
    "ok": ("✅", "检定有效", "ok"),
}
MOBILE_OK_TEXT = {"instrument": "✅ 检定有效", "material": "✅ 在有效期内", "certificate": "✅ 证书有效"}
MOBILE_EXPIRED_TEXT = {"instrument": "❌ 已过期，请停用送检", "material": "❌ 已过期，请勿使用",
                       "certificate": "❌ 证书已过期，请安排复审"}


def _e(v: Any) -> str:
    return html.escape(str(v if v not in (None, "") else "—"))


@app.get("/item/{item_id}", response_class=HTMLResponse, include_in_schema=False)
def item_mobile(item_id: int):
    with db.session() as conn:
        item = db.get_item(conn, item_id)
        if item is None:
            return HTMLResponse(_render_mobile_missing(item_id), status_code=404)
        d = _enrich_all(conn, [item])[0]
        history = db.list_calibration_logs(conn, item_id)
    tpl = (STATIC / "item_mobile.html").read_text(encoding="utf-8")
    st = d["status"]
    icon, _, cls = MOBILE_BANNER[st]
    if st == "ok":
        banner = MOBILE_OK_TEXT[d["category"]]
    elif st == "expired":
        banner = MOBILE_EXPIRED_TEXT[d["category"]]
    else:
        banner = f"⚠️ 即将到期（{d['days_text']}）"
    days = d["days_left"]
    if days is None:
        sub = ""
    elif days < 0:
        sub = f"已超过有效期 {-days} 天"
    elif days == 0:
        sub = "今天到期"
    else:
        sub = f"距离到期还有 {days} 天"
    hist_html = "".join(
        f'<li><div class="h-date">{_e(h["event_date"])}</div>'
        f'<div class="h-body"><div>有效期至 <b>{_e(h["new_expiry_date"])}</b></div>'
        f'<div class="muted">{_e(h["agency"])}{" · " if h["agency"] and h["result_note"] else ""}{_e(h["result_note"]) if h["result_note"] else ""}</div></div></li>'
        for h in history
    ) or '<li class="muted">暂无检定/续期记录</li>'
    labels = {
        "instrument": ("上次检定/校准", "检定/校准机构"),
        "material": ("定值/开封日期", "生产单位"),
        "certificate": ("发证日期", "发证机关"),
    }[d["category"]]
    page = (tpl.replace("{{STATUS_CLASS}}", cls)
            .replace("{{BANNER}}", html.escape(banner))
            .replace("{{SUB}}", html.escape(sub))
            .replace("{{NAME}}", _e(d["name"]))
            .replace("{{CODE}}", _e(d["code"]))
            .replace("{{CATEGORY}}", _e(d["category_label"]))
            .replace("{{SPEC}}", _e(d["model_spec"]))
            .replace("{{LAST_LABEL}}", labels[0])
            .replace("{{ISSUER_LABEL}}", labels[1])
            .replace("{{LAST_DATE}}", _e(d["last_date"]))
            .replace("{{ISSUER}}", _e(d["issuer"]))
            .replace("{{EXPIRY}}", _e(d["expiry_date"]))
            .replace("{{LOCATION}}", _e(d["location"]))
            .replace("{{OWNER}}", _e(d["owner"]))
            .replace("{{NOTE}}", _e(d["status_note"]))
            .replace("{{HISTORY}}", hist_html)
            .replace("{{UPDATED}}", _e(d["updated_at"]))
            .replace("{{ID}}", str(d["id"])))
    return HTMLResponse(page)


def _render_mobile_missing(item_id: int) -> str:
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>未找到记录 · LabLedger</title>
<style>body{{font-family:system-ui,"Noto Sans CJK SC","Microsoft YaHei",sans-serif;background:#f1f5f9;margin:0;padding:40px 20px;text-align:center;color:#0f172a}}
.card{{background:#fff;border-radius:16px;padding:32px 20px;max-width:420px;margin:0 auto;box-shadow:0 4px 20px rgba(15,23,42,.08)}}</style></head>
<body><div class="card"><div style="font-size:44px">🔍</div><h2>未找到该台账记录</h2>
<p style="color:#64748b">编号 #{int(item_id)} 的记录可能已被删除。</p><a href="/" style="color:#0d9488">返回 LabLedger 台账</a></div></body></html>"""


@app.exception_handler(ValueError)
async def value_error_handler(request: Request, exc: ValueError):
    return JSONResponse({"detail": str(exc)}, status_code=400)
