"""LabLedger API test suite."""
import csv
import io
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app import alerts, db
from app.ai_parser import SAMPLE_TEXTS, local_parse
from app.main import app

import json
from pathlib import Path


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("AUTO_SEED", "true")
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    for k in ("ALERT_WEBHOOK_URL", "SMTP_HOST", "SMTP_TO"):
        monkeypatch.delenv(k, raising=False)
    with TestClient(app) as c:
        r = c.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
        assert r.status_code == 200, r.text
        yield c


@pytest.fixture()
def guest():
    """Unauthenticated client on the same app/database as client."""
    with TestClient(app) as c:
        yield c


def login(c, username, password):
    r = c.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return r


def d(days: int) -> str:
    return (date.today() + timedelta(days=days)).isoformat()


# ---------------------------------------------------------------- health & seed
def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_index_page(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "LabLedger · 实验室台账与到期预警" in r.text
    assert "cdn" not in r.text.lower()


def test_seed_data_covers_all_categories_and_tiers(client):
    s = client.get("/api/stats").json()
    assert s["overall"]["total"] == 12
    for c in ("instrument", "material", "certificate"):
        assert s["by_category"][c]["total"] > 0
    for tier in ("expired", "urgent", "warning", "ok"):
        assert s["overall"][tier] > 0, tier
    names = {i["name"] for i in client.get("/api/items").json()["items"]}
    assert "紫外可见分光光度计" in names and "大气采样员上岗证" in names


def test_seed_not_duplicated_on_restart(client):
    with TestClient(app):
        pass
    assert client.get("/api/stats").json()["overall"]["total"] == 12


# ---------------------------------------------------------------- CRUD
@pytest.mark.parametrize("cat", ["instrument", "material", "certificate"])
def test_crud_each_category(client, cat):
    payload = {"category": cat, "code": f"T-{cat}", "name": f"测试-{cat}", "model_spec": "规格",
               "issuer": "机构", "last_date": d(-10), "expiry_date": d(100), "location": "位置",
               "owner": "负责人", "status_note": "备注"}
    r = client.post("/api/items", json=payload)
    assert r.status_code == 201, r.text
    item = r.json()
    assert item["category"] == cat and item["status"] == "ok"
    iid = item["id"]

    got = client.get(f"/api/items/{iid}").json()
    assert got["name"] == f"测试-{cat}"
    assert len(got["history"]) == 1  # initial registration logged

    r = client.put(f"/api/items/{iid}", json={"owner": "新负责人", "expiry_date": d(3)})
    assert r.status_code == 200
    assert r.json()["owner"] == "新负责人" and r.json()["status"] == "urgent"

    listed = client.get("/api/items", params={"category": cat, "q": f"T-{cat}"}).json()["items"]
    assert [i["id"] for i in listed] == [iid]

    assert client.delete(f"/api/items/{iid}").status_code == 200
    assert client.get(f"/api/items/{iid}").status_code == 404
    assert client.delete(f"/api/items/{iid}").status_code == 404


def test_validation_errors(client):
    assert client.post("/api/items", json={"category": "instrument", "name": "x", "expiry_date": "2026/13/40"}).status_code == 422
    assert client.post("/api/items", json={"category": "other", "name": "x", "expiry_date": "2026-01-01"}).status_code == 422
    assert client.post("/api/items", json={"category": "instrument", "name": "  ", "expiry_date": "2026-01-01"}).status_code == 422
    assert client.post("/api/items", json={"category": "instrument", "name": "x"}).status_code == 422


def test_filters(client):
    expired = client.get("/api/items", params={"status": "expired"}).json()["items"]
    assert expired and all(i["status"] == "expired" for i in expired)
    att = client.get("/api/items", params={"status": "attention"}).json()["items"]
    assert all(i["status"] != "ok" for i in att)
    q = client.get("/api/items", params={"q": "王丽"}).json()["items"]
    assert q and all("王丽" in (i["owner"] + i["name"]) for i in q)
    assert client.get("/api/items", params={"category": "bad"}).status_code == 400


# ---------------------------------------------------------------- renewal
def test_renewal_updates_expiry_and_logs_history(client):
    item = client.get("/api/items", params={"status": "expired"}).json()["items"][0]
    before = client.get(f"/api/items/{item['id']}/history").json()["history"]
    r = client.post(f"/api/items/{item['id']}/renew", json={
        "event_date": d(0), "new_expiry_date": d(365), "agency": "省计量院", "result_note": "检定合格"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["item"]["expiry_date"] == d(365)
    assert body["item"]["last_date"] == d(0)
    assert body["item"]["status"] == "ok"
    assert body["item"]["issuer"] == "省计量院"
    after = body["history"]
    assert len(after) == len(before) + 1
    assert after[0]["result_note"] == "检定合格" and after[0]["new_expiry_date"] == d(365)


def test_renewal_validation_and_404(client):
    assert client.post("/api/items/1/renew", json={"new_expiry_date": "bad"}).status_code == 422
    assert client.post("/api/items/9999/renew", json={"new_expiry_date": d(10)}).status_code == 404


# ---------------------------------------------------------------- expiry tiers
def test_expiry_tier_calculation():
    t = date(2026, 6, 15)
    f = lambda days: alerts.expiry_status((t + timedelta(days=days)).isoformat(), t)["status"]
    assert f(-1) == "expired"
    assert f(0) == "urgent"
    assert f(7) == "urgent"
    assert f(8) == "warning"
    assert f(30) == "warning"
    assert f(31) == "ok"
    assert alerts.expiry_status((t - timedelta(days=5)).isoformat(), t)["days_text"] == "已过期 5 天"
    assert alerts.expiry_status((t + timedelta(days=3)).isoformat(), t)["days_text"] == "剩 3 天"
    assert alerts.expiry_status((t + timedelta(days=10)).isoformat(), t, warn1=5, warn2=2)["status"] == "ok"


# ---------------------------------------------------------------- QR & mobile page
def test_qr_svg(client):
    r = client.get("/api/items/1/qr.svg")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/svg+xml")
    assert "<svg" in r.text
    assert r.headers["x-qr-target"].endswith("/item/1")
    assert client.get("/api/items/9999/qr.svg").status_code == 404


def test_mobile_page(client):
    r = client.get("/item/1")
    assert r.status_code == 200
    assert "已过期，请停用送检" in r.text
    assert "紫外可见分光光度计" in r.text
    assert "检定 / 续期记录" in r.text
    assert "{{" not in r.text
    items = client.get("/api/items", params={"status": "ok"}).json()["items"]
    r2 = client.get(f"/item/{items[0]['id']}")
    assert "有效" in r2.text and "✅" in r2.text
    warn = client.get("/api/items", params={"status": "warning"}).json()["items"]
    assert "即将到期" in client.get(f"/item/{warn[0]['id']}").text
    assert client.get("/item/9999").status_code == 404


def test_mobile_page_escapes_html(client):
    r = client.post("/api/items", json={"category": "material", "name": "<script>alert(1)<\/script>",
                                        "expiry_date": d(50)})
    page = client.get(f"/item/{r.json()['id']}").text
    assert "<script>alert(1)<\/script>" not in page
    assert "&lt;script&gt;" in page


# ---------------------------------------------------------------- CSV
def test_csv_template_and_export_bom(client):
    r = client.get("/api/csv/template", params={"category": "material"})
    assert r.status_code == 200
    assert r.content.startswith(b"\xef\xbb\xbf")
    assert "标准物质/试剂" in r.content.decode("utf-8-sig")
    e = client.get("/api/csv/export")
    assert e.content.startswith(b"\xef\xbb\xbf")
    rows = list(csv.reader(io.StringIO(e.content.decode("utf-8-sig"))))
    assert len(rows) == 13
    assert "状态" in rows[0]
    e2 = client.get("/api/csv/export", params={"category": "certificate"})
    assert len(list(csv.reader(io.StringIO(e2.content.decode("utf-8-sig"))))) == 4
    assert "attachment" in e.headers["content-disposition"]


def test_csv_import_with_invalid_rows(client):
    content = (
        "类别,编号/批号,名称,规格型号,检定机构/厂家/发证机关,上次日期,有效期至,存放位置,负责人,备注\r\n"
        "仪器设备,NEW-001,电子天平,FA2004,省计量院,2026/01/05,2027年1月4日,天平室,王丽,\r\n"
        "标准物质,NEW-002,氨氮标样,500mg/L,标样所,,2027-03-01,冷藏柜,李强,\r\n"
        "人员上岗证,YQ-FG-003,同编号不同类别,水质,,,\r\n"  # missing expiry
        "宇宙飞船,X-1,未知类别,,,,2027-01-01,,,\r\n"
        "仪器设备,BAD-DATE,日期错误,,,,2027-99-99,,,\r\n"
        "仪器设备,YQ-CY-007,红外测油仪（更新）,OIL-460,,2026-12-01,2027-12-01,仪器室 A-05,王丽,已更新\r\n"
        ",,,,,,,,\r\n"
    )
    raw = ("\ufeff" + content).encode("utf-8")
    r = client.post("/api/csv/import", files={"file": ("in.csv", raw, "text/csv")})
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["created"] == 2
    assert res["updated"] == 1
    assert res["failed"] == 3
    assert {e["row"] for e in res["errors"]} == {4, 5, 6}
    items = client.get("/api/items", params={"q": "电子天平"}).json()["items"]
    assert items[0]["last_date"] == "2026-01-05" and items[0]["expiry_date"] == "2027-01-04"
    upd = client.get("/api/items", params={"q": "YQ-CY-007"}).json()["items"]
    assert upd[0]["name"] == "红外测油仪（更新）"


def test_csv_import_gbk_and_skip_duplicates(client):
    content = "类别,编号/批号,名称,有效期至\n仪器设备,YQ-PH-012,便携式 pH 计,2027-01-01\n"
    r = client.post("/api/csv/import", files={"file": ("g.csv", content.encode("gb18030"), "text/csv")},
                    data={"update_existing": "false"})
    assert r.json()["skipped"] == 1


def test_csv_import_bad_header(client):
    r = client.post("/api/csv/import", files={"file": ("b.csv", b"a,b,c\n1,2,3\n", "text/csv")})
    assert r.json()["failed"] == 1


# ---------------------------------------------------------------- AI parser
def test_ai_local_fallback(client):
    meta = client.get("/api/meta").json()
    assert meta["ai_mode"] == "local_rules"
    r = client.post("/api/ai/parse", json={"text": SAMPLE_TEXTS["certificate_doc"]}).json()
    assert r["mode"] == "local_rules"
    assert r["category"] == "instrument"
    assert r["name"] == "紫外可见分光光度计"
    assert r["code"] == "JD2026-04518"
    assert r["model_spec"] == "UV-2600i"
    assert r["last_date"] == "2026-11-20" and r["expiry_date"] == "2027-11-19"
    assert r["owner"] == "王丽" and r["location"] == "仪器室 A-03"

    r = client.post("/api/ai/parse", json={"text": SAMPLE_TEXTS["label"]}).json()
    assert r["category"] == "material" and r["expiry_date"] == "2027-03-14"

    r = client.post("/api/ai/parse", json={"text": SAMPLE_TEXTS["chat"]}).json()
    assert r["category"] == "certificate" and r["code"] == "SG-2024-0317"
    assert r["expiry_date"] == "2027-01-09"


def test_local_parser_period_inference():
    r = local_parse("校准证书\n仪器名称：便携式溶解氧仪\n校准日期：2026年3月1日\n有效期：12个月")
    assert r["name"] == "便携式溶解氧仪"
    assert r["expiry_date"] == "2027-02-28"


def test_ai_llm_mode(client, monkeypatch):
    import app.ai_parser as ap
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setattr(ap, "llm_parse", lambda text, cfg: {
        "category": "material", "code": "L-1", "name": "LLM结果", "model_spec": "", "issuer": "",
        "last_date": "", "expiry_date": "2027-01-01", "location": "", "owner": "", "mode": "llm",
        "notes": [], "confidence": 0.4})
    r = client.post("/api/ai/parse", json={"text": "任意文字"}).json()
    assert r["mode"] == "llm" and r["name"] == "LLM结果"


def test_ai_llm_failure_falls_back(client, monkeypatch):
    import app.ai_parser as ap
    monkeypatch.setenv("LLM_API_KEY", "test-key")

    def boom(text, cfg):
        raise RuntimeError("network down")
    monkeypatch.setattr(ap, "llm_parse", boom)
    r = client.post("/api/ai/parse", json={"text": SAMPLE_TEXTS["label"]}).json()
    assert r["mode"] == "local_rules"
    assert "本地规则" in r["notes"][0]


# ---------------------------------------------------------------- alerts
def test_alert_settings_masking(client):
    s = client.get("/api/alerts/settings").json()
    assert s["warn_days_1"] == 30 and s["warn_days_2"] == 7 and s["daily_hour"] == 9
    assert "smtp_pass" not in s and "webhook_url" not in s
    r = client.put("/api/alerts/settings", json={
        "webhook_type": "dingtalk", "webhook_url": "https://oapi.dingtalk.com/robot/send?access_token=SECRETTOKEN1234",
        "smtp_host": "smtp.example.com", "smtp_pass": "supersecret", "smtp_to": "lab@example.com",
        "warn_days_1": 45, "daily_hour": 8})
    assert r.status_code == 200, r.text
    s = r.json()
    assert s["webhook_configured"] and "SECRETTOKEN1234" not in str(s)
    assert s["smtp_pass_configured"] and "supersecret" not in client.get("/api/alerts/settings").text
    assert s["warn_days_1"] == 45 and s["daily_hour"] == 8 and s["webhook_type"] == "dingtalk"
    # saving again with empty secret keeps stored values
    s2 = client.put("/api/alerts/settings", json={"webhook_url": "", "smtp_pass": ""}).json()
    assert s2["webhook_configured"] and s2["smtp_pass_configured"]
    s3 = client.put("/api/alerts/settings", json={"clear_webhook": True, "clear_smtp_pass": True}).json()
    assert not s3["webhook_configured"] and not s3["smtp_pass_configured"]
    assert client.put("/api/alerts/settings", json={"warn_days_2": 60}).status_code == 400
    assert client.put("/api/alerts/settings", json={"webhook_type": "slack"}).status_code == 422


def test_dry_run_scan_and_logs(client):
    r = client.post("/api/alerts/scan", json={"dry_run": True})
    assert r.status_code == 200
    res = r.json()
    assert res["counts"]["total"] == 8
    assert res["dispatches"][0]["status"] == "dry_run"
    assert "已过期" in res["message"]
    # no channel configured -> manual scan records a dry-run summary instead of failing
    res2 = client.post("/api/alerts/scan", json={}).json()
    assert res2["dispatches"][0]["channel"] == "dry_run"
    logs = client.get("/api/alerts/logs").json()["logs"]
    assert len(logs) >= 2 and logs[0]["status"] == "dry_run" and logs[0]["item_count"] == 8


def test_webhook_payloads():
    due = [{"id": 1, "category": "instrument", "category_label": "仪器设备", "code": "A", "name": "分光光度计",
            "expiry_date": "2026-01-01", "owner": "王", "location": "", "status": "expired",
            "status_label": "已过期", "days_left": -3}]
    t = date(2026, 1, 4)
    assert alerts.webhook_payload("feishu", due, t, 30, 7)["msg_type"] == "text"
    assert alerts.webhook_payload("dingtalk", due, t, 30, 7)["msgtype"] == "markdown"
    assert alerts.webhook_payload("wecom", due, t, 30, 7)["markdown"]["content" if "content" in alerts.webhook_payload("wecom", due, t, 30, 7)["markdown"] else "text"]
    g = alerts.webhook_payload("generic", due, t, 30, 7)
    assert g["items"][0]["name"] == "分光光度计"


def test_scan_dispatches_to_webhook(client, monkeypatch):
    sent = []

    def fake_send(kind, url, payload, secret=""):
        sent.append((kind, url, payload))
        return True, "HTTP 200"
    monkeypatch.setattr(alerts, "send_webhook", fake_send)
    client.put("/api/alerts/settings", json={"webhook_type": "feishu", "webhook_url": "https://example.com/hook/abc"})
    res = client.post("/api/alerts/scan", json={}).json()
    assert res["dispatches"][0] == {"channel": "webhook:feishu", "status": "success", "detail": "HTTP 200"}
    assert sent and sent[0][0] == "feishu"
    logs = client.get("/api/alerts/logs").json()["logs"]
    assert logs[0]["channel"] == "webhook:feishu" and logs[0]["status"] == "success"


# ================================================================ v0.2 auth / RBAC
NEW_ITEM = {"category": "instrument", "name": "权限测试仪器", "expiry_date": "2027-06-30"}


def _first_item_id(c):
    return c.get("/api/items").json()["items"][0]["id"]


def test_default_accounts_seeded_and_no_hash_leak(client):
    users = client.get("/api/users").json()["users"]
    assert {u["username"] for u in users} == {"admin", "lab01"}
    assert "password_hash" not in client.get("/api/users").text
    me = client.get("/api/auth/me").json()
    assert me["user"]["username"] == "admin" and me["role"] == "admin"
    assert "password_hash" not in client.get("/api/auth/me").text
    with db.session() as conn:
        row = conn.execute("SELECT password_hash FROM users WHERE username='admin'").fetchone()
    assert row[0].startswith("pbkdf2_sha256$") and "admin123" not in row[0]


def test_login_cookie_and_bearer_token(client, guest):
    r = guest.post("/api/auth/login", json={"username": "lab01", "password": "lab123"})
    assert r.status_code == 200
    assert "labledger_session" in r.cookies
    sc = r.headers["set-cookie"].lower()
    assert "httponly" in sc and "samesite=lax" in sc
    assert guest.get("/api/auth/me").json()["user"]["role"] == "member"  # cookie
    tok = r.json()["token"]
    guest.cookies.clear()
    assert guest.get("/api/auth/me").json()["user"] is None
    assert guest.get("/api/auth/me", headers={"Authorization": f"Bearer {tok}"}).json()["user"]["username"] == "lab01"
    tok2 = guest.post("/api/auth/login", json={"username": "lab01", "password": "lab123"}).json()["token"]
    assert guest.post("/api/auth/logout").status_code == 200  # logs out the cookie session (tok2)
    assert guest.get("/api/auth/me").json()["user"] is None
    assert guest.get("/api/auth/me", headers={"Authorization": f"Bearer {tok2}"}).json()["user"] is None


def test_login_wrong_password(client, guest):
    assert guest.post("/api/auth/login", json={"username": "admin", "password": "nope"}).status_code == 401
    assert guest.post("/api/auth/login", json={"username": "ghost", "password": "x"}).status_code == 401


def test_guest_read_only(client, guest):
    iid = _first_item_id(guest)
    for path in ["/", "/health", "/api/meta", "/api/items", f"/api/items/{iid}", f"/api/items/{iid}/qr.svg",
                 f"/api/items/{iid}/history", f"/item/{iid}", "/api/csv/export", "/api/csv/template", "/api/stats"]:
        assert guest.get(path).status_code == 200, path
    assert guest.get("/api/auth/me").json() == {"user": None, "role": "guest", "must_change_password": False}
    assert guest.post("/api/items", json=NEW_ITEM).status_code == 401
    assert guest.put(f"/api/items/{iid}", json={"owner": "x"}).status_code == 401
    assert guest.post(f"/api/items/{iid}/renew", json={"new_expiry_date": "2028-01-01"}).status_code == 401
    assert guest.delete(f"/api/items/{iid}").status_code == 401
    assert guest.post("/api/ai/parse", json={"text": "分光光度计"}).status_code == 401
    assert guest.post("/api/csv/import", files={"file": ("a.csv", b"x", "text/csv")}).status_code == 401
    assert guest.get("/api/users").status_code == 401
    assert guest.post("/api/users", json={"username": "zz", "password": "zzzz"}).status_code == 401
    assert guest.get("/api/audit-logs").status_code == 401
    assert guest.get("/api/audit-logs/export").status_code == 401
    assert guest.delete("/api/audit-logs/1").status_code == 401
    assert guest.get("/api/alerts/settings").status_code == 401
    assert guest.get("/api/alerts/logs").status_code == 401
    assert guest.post("/api/admin/seed").status_code == 401


def test_member_permissions(client, guest):
    login(guest, "lab01", "lab123")
    r = guest.post("/api/items", json=NEW_ITEM)
    assert r.status_code == 201
    iid = r.json()["id"]
    assert guest.put(f"/api/items/{iid}", json={"owner": "小王"}).status_code == 200
    assert guest.post(f"/api/items/{iid}/renew", json={"new_expiry_date": "2028-01-01"}).status_code == 200
    assert guest.post("/api/ai/parse", json={"text": SAMPLE_TEXTS["label"]}).status_code == 200
    csv_text = guest.get("/api/csv/template").text.lstrip("\ufeff")
    assert guest.post("/api/csv/import", files={"file": ("t.csv", csv_text.encode("utf-8"), "text/csv")}).status_code == 200
    assert guest.get("/api/audit-logs").status_code == 200
    assert guest.get("/api/audit-logs/export").status_code == 200
    assert guest.get("/api/alerts/logs").status_code == 200
    # forbidden for members
    assert guest.delete(f"/api/items/{iid}").status_code == 403
    assert guest.get(f"/api/items/{iid}").status_code == 200
    assert guest.get("/api/users").status_code == 403
    assert guest.post("/api/users", json={"username": "zz", "password": "zzzz"}).status_code == 403
    assert guest.patch("/api/users/1", json={"is_active": False}).status_code == 403
    assert guest.delete("/api/users/1").status_code == 403
    assert guest.get("/api/alerts/settings").status_code == 403
    assert guest.put("/api/alerts/settings", json={"warn_days_1": 20}).status_code == 403
    assert guest.post("/api/alerts/scan", json={"dry_run": True}).status_code == 403
    lid = guest.get("/api/audit-logs").json()["logs"][0]["id"]
    assert guest.delete(f"/api/audit-logs/{lid}").status_code == 403
    assert guest.post("/api/audit-logs/batch-delete", json={"clear_all": True}).status_code == 403
    assert guest.post("/api/admin/seed").status_code == 403


def test_change_password(client, guest):
    login(guest, "lab01", "lab123")
    assert guest.post("/api/auth/change-password", json={"old_password": "bad", "new_password": "newpass1"}).status_code == 400
    assert guest.post("/api/auth/change-password", json={"old_password": "lab123", "new_password": "newpass1"}).status_code == 200
    guest.post("/api/auth/logout")
    assert guest.post("/api/auth/login", json={"username": "lab01", "password": "lab123"}).status_code == 401
    assert guest.post("/api/auth/login", json={"username": "lab01", "password": "newpass1"}).status_code == 200


def test_admin_member_management(client):
    r = client.post("/api/users", json={"username": "lab02", "display_name": "实验员小李", "role": "member", "password": "li1234"})
    assert r.status_code == 201, r.text
    uid = r.json()["id"]
    assert "password_hash" not in r.text
    assert client.post("/api/users", json={"username": "lab02", "password": "li1234"}).status_code == 409
    assert client.post("/api/users", json={"username": "bad name", "password": "li1234"}).status_code == 422
    with TestClient(app) as c2:
        login(c2, "lab02", "li1234")
        # disable -> session invalidated, login refused
        assert client.patch(f"/api/users/{uid}", json={"is_active": False}).json()["is_active"] is False
        assert c2.get("/api/auth/me").json()["user"] is None
        assert c2.post("/api/auth/login", json={"username": "lab02", "password": "li1234"}).status_code == 403
    assert client.patch(f"/api/users/{uid}", json={"is_active": True, "password": "reset99"}).status_code == 200
    with TestClient(app) as c3:
        login(c3, "lab02", "reset99")
    assert client.patch(f"/api/users/{uid}", json={"role": "admin"}).json()["role"] == "admin"
    assert client.delete(f"/api/users/{uid}").status_code == 200
    assert uid not in {u["id"] for u in client.get("/api/users").json()["users"]}
    assert client.delete("/api/users/9999").status_code == 404


def test_cannot_delete_self_or_last_admin(client):
    admin_id = client.get("/api/auth/me").json()["user"]["id"]
    assert client.delete(f"/api/users/{admin_id}").status_code == 400
    assert client.patch(f"/api/users/{admin_id}", json={"is_active": False}).status_code == 400
    assert client.patch(f"/api/users/{admin_id}", json={"role": "member"}).status_code == 400
    # with a second admin, demoting is allowed
    uid = client.post("/api/users", json={"username": "admin2", "role": "admin", "password": "adm2pw"}).json()["id"]
    assert client.patch(f"/api/users/{admin_id}", json={"role": "member"}).status_code == 200
    with TestClient(app) as c2:
        login(c2, "admin2", "adm2pw")
        # admin2 is now the last active admin: cannot delete itself
        assert c2.delete(f"/api/users/{uid}").status_code == 400
        assert c2.patch(f"/api/users/{uid}", json={"role": "member"}).status_code == 400


# ================================================================ v0.2 audit logs
def _shadow_entries():
    from app import audit
    p = audit.shadow_path()
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()] if p.exists() else []


def test_actions_recorded_in_both_layers(client, guest):
    login(guest, "lab01", "lab123")
    iid = guest.post("/api/items", json=NEW_ITEM).json()["id"]
    guest.put(f"/api/items/{iid}", json={"owner": "小王"})
    client.delete(f"/api/items/{iid}")
    logs = client.get("/api/audit-logs").json()["logs"]
    acts = [(l["action"], l["actor_username"]) for l in logs]
    assert ("item.create", "lab01") in acts and ("item.update", "lab01") in acts and ("item.delete", "admin") in acts
    shadow_acts = [e["action"] for e in _shadow_entries()]
    for a in ("auth.login", "item.create", "item.update", "item.delete"):
        assert a in shadow_acts
    dele = [e for e in _shadow_entries() if e["action"] == "item.delete"][0]
    assert dele["snapshot"]["item"]["name"] == NEW_ITEM["name"]
    assert client.get("/api/audit-logs", params={"action": "item.delete"}).json()["count"] == 1
    assert client.get("/api/audit-logs", params={"actor": "lab01"}).json()["count"] >= 2
    assert client.get("/api/audit-logs", params={"q": "权限测试"}).json()["count"] >= 3
    ex = client.get("/api/audit-logs/export")
    assert ex.content.startswith(b"\xef\xbb\xbf") and "删除记录" in ex.content.decode("utf-8")


def test_admin_delete_visible_log_recorded_in_shadow(client):
    iid = client.post("/api/items", json=NEW_ITEM).json()["id"]
    client.delete(f"/api/items/{iid}")
    target = [l for l in client.get("/api/audit-logs").json()["logs"] if l["action"] == "item.delete"][0]
    before = len(_shadow_entries())
    assert client.delete(f"/api/audit-logs/{target['id']}").status_code == 200
    ids = [l["id"] for l in client.get("/api/audit-logs").json()["logs"]]
    assert target["id"] not in ids
    assert client.delete(f"/api/audit-logs/{target['id']}").status_code == 404
    entries = _shadow_entries()
    assert len(entries) == before + 1
    last = entries[-1]
    assert last["action"] == "visible_log.delete"
    assert last["actor"]["username"] == "admin"
    assert last["snapshot"]["deleted_log"]["id"] == target["id"]
    assert last["snapshot"]["deleted_log"]["action"] == "item.delete"
    assert NEW_ITEM["name"] in last["snapshot"]["deleted_log"]["detail_json"]


def test_batch_delete_visible_logs(client):
    for i in range(3):
        client.post("/api/items", json=dict(NEW_ITEM, name=f"批量{i}"))
    logs = client.get("/api/audit-logs").json()["logs"]
    ids = [l["id"] for l in logs[:2]]
    r = client.post("/api/audit-logs/batch-delete", json={"ids": ids})
    assert r.status_code == 200 and r.json()["deleted"] == 2
    last = _shadow_entries()[-1]
    assert last["action"] == "visible_log.batch_delete"
    assert sorted(d["id"] for d in last["snapshot"]["deleted_logs"]) == sorted(ids)
    r = client.post("/api/audit-logs/batch-delete", json={"clear_all": True})
    assert r.json()["deleted"] >= 1
    assert client.get("/api/audit-logs").json()["total"] == 0
    assert _shadow_entries()[-1]["snapshot"]["clear_all"] is True
    assert client.post("/api/audit-logs/batch-delete", json={}).status_code == 400


def test_no_http_route_exposes_shadow_log(client, guest):
    from app import audit
    client.post("/api/items", json=NEW_ITEM)
    assert audit.shadow_path().exists()
    paths = [getattr(r, "path", "") for r in app.routes]
    assert not any("shadow" in p.lower() or "audit_seal" in p.lower() for p in paths)
    for p in ["/data/.shadow_audit.jsonl", "/.shadow_audit.jsonl", "/static/../data/.shadow_audit.jsonl",
              "/static/%2e%2e/data/.shadow_audit.jsonl", "/api/shadow-audit", "/api/audit-logs/shadow",
              "/api/shadow_audit", "/data/.audit_seal.key", "/api/audit/shadow"]:
        r = client.get(p)
        assert r.status_code in (400, 403, 404, 405), (p, r.status_code)
        assert "entry_hash" not in r.text
    assert "shadow_audit" not in client.get("/").text


def _run_verify(env_db, *args):
    import os
    import subprocess
    import sys
    root = Path(__file__).resolve().parent.parent
    env = dict(os.environ, DB_PATH=str(env_db))
    return subprocess.run([sys.executable, str(root / "tools" / "verify_shadow_log.py"), *args],
                          capture_output=True, text=True, env=env, cwd=str(root))


def test_verify_shadow_log_cli_intact_and_tampered(client, tmp_path):
    from app import audit
    login(client, "lab01", "lab123")
    iid = client.post("/api/items", json=NEW_ITEM).json()["id"]
    login(client, "admin", "admin123")
    client.delete(f"/api/items/{iid}")
    lid = client.get("/api/audit-logs").json()["logs"][0]["id"]
    client.delete(f"/api/audit-logs/{lid}")
    dbp = tmp_path / "test.db"
    sp = audit.shadow_path()
    assert sp.parent == tmp_path

    r = _run_verify(dbp)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "✅ 哈希链与 HMAC 签名校验通过" in r.stdout and "未被篡改或删行" in r.stdout
    r = _run_verify(dbp, "--only-deleted-logs", "--json")
    assert r.returncode == 0
    assert all(e["action"].startswith("visible_log.") for e in json.loads(r.stdout)["entries"])
    r = _run_verify(dbp, "--action", "item.", "--actor", "lab01", "--tail", "5")
    assert r.returncode == 0

    original = sp.read_text(encoding="utf-8")
    lines = original.splitlines()
    assert len(lines) >= 4

    # 1) modify one character in a middle line
    idx = 1
    obj = json.loads(lines[idx])
    obj["summary"] = obj["summary"] + "X"
    tampered = list(lines)
    tampered[idx] = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    sp.write_text("\n".join(tampered) + "\n", encoding="utf-8")
    r = _run_verify(dbp)
    assert r.returncode == 1
    assert "❌ 检测到篡改/删行！" in r.stdout and f"第 {idx + 1} 行" in r.stdout

    # 2) delete one middle line
    removed = lines[:idx] + lines[idx + 1:]
    sp.write_text("\n".join(removed) + "\n", encoding="utf-8")
    r = _run_verify(dbp)
    assert r.returncode == 1 and "❌ 检测到篡改/删行！" in r.stdout

    # 3) delete the last line (tail truncation) -> caught by sealed head anchor
    sp.write_text("\n".join(lines[:-1]) + "\n", encoding="utf-8")
    r = _run_verify(dbp)
    assert r.returncode == 1 and "锚点" in r.stdout

    # 4) reorder two lines
    sw = list(lines)
    sw[1], sw[2] = sw[2], sw[1]
    sp.write_text("\n".join(sw) + "\n", encoding="utf-8")
    r = _run_verify(dbp)
    assert r.returncode == 1

    # restore -> passes again
    sp.write_text(original, encoding="utf-8")
    assert _run_verify(dbp).returncode == 0


# ---------------------------------------------------------------- forced first-login password change
def test_must_change_password_on_default_accounts(client, guest):
    for username, pw, new_pw in (("admin", "admin123", "Admin#2026new"), ("lab01", "lab123", "Lab#2026new")):
        r = login(guest, username, pw)
        body = r.json()
        assert body["must_change_password"] is True
        assert body["user"]["must_change_password"] is True
        me = guest.get("/api/auth/me").json()
        assert me["must_change_password"] is True and me["user"]["must_change_password"] is True

        assert guest.post("/api/auth/change-password",
                          json={"old_password": pw, "new_password": new_pw}).status_code == 200
        me = guest.get("/api/auth/me").json()
        assert me["must_change_password"] is False and me["user"]["must_change_password"] is False
        guest.post("/api/auth/logout")

        r = login(guest, username, new_pw)
        assert r.json()["must_change_password"] is False
        guest.post("/api/auth/logout")


def test_migration_adds_must_change_password_to_old_db(tmp_path):
    """A users table created before this release gets the column, and default-password accounts are flagged."""
    import sqlite3
    from app import auth
    path = str(tmp_path / "old.db")
    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE users (
        id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE,
        display_name TEXT NOT NULL DEFAULT '', role TEXT NOT NULL,
        password_hash TEXT NOT NULL, is_active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
    conn.execute("INSERT INTO users (username, role, password_hash, created_at, updated_at) VALUES ('admin','admin',?,'x','x')",
                 (auth.hash_password("admin123"),))
    conn.execute("INSERT INTO users (username, role, password_hash, created_at, updated_at) VALUES ('lab01','member',?,'x','x')",
                 (auth.hash_password("already-changed"),))
    conn.commit()
    conn.close()
    with db.session(path) as conn:
        db.init_db(conn)
        rows = {r["username"]: r["must_change_password"] for r in conn.execute("SELECT * FROM users")}
    assert rows == {"admin": 1, "lab01": 0}
    with db.session(path) as conn:  # idempotent
        db.init_db(conn)


def test_login_page_has_no_plaintext_default_passwords(client):
    html = client.get("/").text
    assert "admin123" not in html and "lab123" not in html
    assert "首次登录请修改默认密码" in html
