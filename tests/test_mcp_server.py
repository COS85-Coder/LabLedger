"""LabLedger MCP Server 的真实集成测试。

不使用 mock：测试会在本机空闲端口上用 uvicorn 启动一个真实的 LabLedger 后端，
数据库放在 pytest 的临时目录里，不会碰到项目的 data/ 目录。
MCP 工具通过真实 HTTP 请求访问这个后端。
"""
import asyncio
import socket
import threading
import time
from datetime import date, timedelta

import httpx
import pytest
import uvicorn

from mcp_server import server
from mcp_server.client import LabLedgerAPIError, LabLedgerClient


def _free_port() -> int:
    """向系统要一个当前空闲的端口号。"""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def d(days: int) -> str:
    return (date.today() + timedelta(days=days)).isoformat()


class _ServerThread(threading.Thread):
    """在后台线程里运行 uvicorn。"""

    def __init__(self, port: int) -> None:
        super().__init__(daemon=True)
        from app.main import app

        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        self.server = uvicorn.Server(config)

    def run(self) -> None:
        self.server.run()

    def stop(self) -> None:
        self.server.should_exit = True
        self.join(timeout=5)


@pytest.fixture(scope="module")
def backend(tmp_path_factory):
    """启动真实 LabLedger 后端，返回它的 base_url，例如 http://127.0.0.1:54321。"""
    db_dir = tmp_path_factory.mktemp("mcp_backend")
    mp = pytest.MonkeyPatch()
    mp.setenv("DB_PATH", str(db_dir / "mcp_test.db"))
    mp.setenv("AUTO_SEED", "true")
    mp.setenv("ENABLE_SCHEDULER", "false")
    mp.delenv("LLM_API_KEY", raising=False)

    port = _free_port()
    thread = _ServerThread(port)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"

    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            if httpx.get(base_url + "/health", timeout=1).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.1)
    else:
        thread.stop()
        mp.undo()
        pytest.fail("LabLedger 测试后端 10 秒内没有启动成功")

    yield base_url

    thread.stop()
    mp.undo()


@pytest.fixture()
def mcp_env(backend, monkeypatch):
    """让 MCP 工具连到测试后端，并使用默认 admin 账号；每个测试前后都重置共享客户端。"""
    monkeypatch.setenv("LABLEDGER_BASE_URL", backend)
    monkeypatch.setenv("LABLEDGER_USERNAME", "admin")
    monkeypatch.setenv("LABLEDGER_PASSWORD", "admin123")
    server.reset_client()
    yield backend
    server.reset_client()


def _admin_headers(backend: str) -> dict[str, str]:
    tok = httpx.post(backend + "/api/auth/login", json={"username": "admin", "password": "admin123"}).json()["token"]
    return {"Authorization": f"Bearer {tok}"}


# ---------------------------------------------------------------- 工具注册与参数 Schema
def test_all_five_tools_registered_with_schemas():
    tools = asyncio.run(server.mcp.list_tools())
    by_name = {t.name: t for t in tools}
    assert set(by_name) == {"list_items", "get_item_detail", "get_lab_stats", "create_item", "renew_item"}

    assert set(by_name["list_items"].inputSchema["properties"]) == {"category", "status", "q", "limit"}
    assert by_name["list_items"].inputSchema["properties"]["limit"]["default"] == 20
    assert by_name["get_item_detail"].inputSchema["required"] == ["item_id"]
    assert set(by_name["create_item"].inputSchema["required"]) == {"category", "name", "expiry_date"}
    assert set(by_name["renew_item"].inputSchema["required"]) == {"item_id", "new_expiry_date"}
    for tool in tools:
        assert tool.description and tool.description.strip()


# ---------------------------------------------------------------- list_items
def test_list_items_returns_real_items(mcp_env):
    expected = httpx.get(mcp_env + "/api/items").json()
    result = server.list_items(limit=100)
    assert result["ok"] is True
    assert result["total_count"] == expected["count"] > 0
    assert [i["id"] for i in result["items"]] == [i["id"] for i in expected["items"]]

    att = server.list_items(status="attention", limit=100)
    assert att["total_count"] > 0
    assert all(i["status"] != "ok" for i in att["items"])

    certs = server.list_items(category="certificate", limit=100)
    assert certs["total_count"] > 0
    assert all(i["category_label"] == "人员上岗证" for i in certs["items"])


def test_list_items_limit_and_truncation(mcp_env):
    total = httpx.get(mcp_env + "/api/items").json()["count"]
    assert total > 3

    small = server.list_items(limit=3)
    assert small["total_count"] == total
    assert small["returned_count"] == 3 and len(small["items"]) == 3
    assert small["truncated"] is True
    assert "limit" in small["hint"]

    default = server.list_items()  # 默认 limit=20
    assert default["returned_count"] == min(total, 20)

    # 超出范围的 limit 会被限制在 1..100
    assert server.list_items(limit=0)["returned_count"] == 1
    big = server.list_items(limit=999)
    assert big["returned_count"] == min(total, 100)


def test_list_items_normalizes_status_and_category(mcp_env):
    expected = httpx.get(mcp_env + "/api/items", params={"status": "expired"}).json()["count"]
    result = server.list_items(status=" EXPIRED ", limit=100)
    assert result["ok"] is True
    assert result["total_count"] == expected > 0
    assert all(i["status"] == "expired" for i in result["items"])

    certs = server.list_items(category=" Certificate", limit=100)
    assert all(i["category_label"] == "人员上岗证" for i in certs["items"])


def test_invalid_status_raises_in_client(mcp_env):
    # 后端本身对未知 status 会返回 200 + 空列表，所以必须由客户端提前拦截
    assert httpx.get(mcp_env + "/api/items", params={"status": "bogus"}).json()["count"] == 0

    with LabLedgerClient(base_url=mcp_env) as client:
        with pytest.raises(LabLedgerAPIError) as exc:
            client.list_items(status="bogus")
        assert exc.value.status_code == 400
        assert "attention" in exc.value.detail  # 错误里列出允许的值

    result = server.list_items(status="bogus")
    assert result["ok"] is False and result["status_code"] == 400
    assert "status 参数无效" in result["error"]


def test_client_login_and_bad_category(mcp_env):
    with LabLedgerClient(base_url=mcp_env, username="admin", password="admin123") as client:
        data = client.login()
        assert data["user"]["username"] == "admin"
        assert client.token
        # 默认 admin 账号首次登录需要改密：登录成功，但标志为 True
        assert client.must_change_password is True

        with pytest.raises(LabLedgerAPIError) as exc:
            client.list_items(category="bad")
        assert exc.value.status_code == 400
        assert "instrument" in exc.value.detail

    with LabLedgerClient(base_url=mcp_env + "/", username="admin", password="wrong") as client:
        with pytest.raises(LabLedgerAPIError) as exc:
            client.login()
        assert exc.value.status_code == 401


def test_connection_failure_returns_clear_error(monkeypatch):
    dead_port = _free_port()  # 拿到端口后立刻释放，此时没有服务在监听
    monkeypatch.setenv("LABLEDGER_BASE_URL", f"http://127.0.0.1:{dead_port}")
    server.reset_client()
    try:
        for result in (server.list_items(), server.get_lab_stats(), server.get_item_detail(1)):
            assert result["ok"] is False
            assert result["status_code"] is None
            assert "无法连接 LabLedger" in result["error"]
    finally:
        server.reset_client()


# ---------------------------------------------------------------- get_item_detail / get_lab_stats
def test_get_item_detail(mcp_env):
    items = httpx.get(mcp_env + "/api/items").json()["items"]
    target = items[0]["id"]
    expected_history = httpx.get(f"{mcp_env}/api/items/{target}/history").json()["history"]

    result = server.get_item_detail(target)
    assert result["ok"] is True
    assert result["item"]["id"] == target
    assert result["history_count"] == len(expected_history)
    assert [h["event_date"] for h in result["history"]] == [h["event_date"] for h in expected_history[:10]]

    missing = server.get_item_detail(999999)
    assert missing["ok"] is False and missing["status_code"] == 404
    assert "没有找到 ID 为 999999" in missing["error"]

    bad = server.get_item_detail(0)
    assert bad["ok"] is False and bad["status_code"] == 400


def test_get_lab_stats(mcp_env):
    expected = httpx.get(mcp_env + "/api/stats").json()
    result = server.get_lab_stats()
    assert result["ok"] is True
    assert result["overall"] == expected["overall"]
    assert result["today"] == expected["today"]
    assert set(result["by_category"]) == {"仪器设备", "标准物质/试剂", "人员上岗证"}
    o = expected["overall"]
    assert result["attention_count"] == o["expired"] + o["urgent"] + o["warning"]


# ---------------------------------------------------------------- create_item / renew_item
def test_create_item_persists(mcp_env):
    result = server.create_item(
        category="Instrument", name="MCP 测试气相色谱仪", expiry_date=d(400),
        code="MCP-TEST-001", owner="测试员", location="仪器室 T-01",
    )
    assert result["ok"] is True, result
    new_id = result["item"]["id"]
    assert "warning" in result  # 默认 admin 仍是初始密码

    saved = httpx.get(f"{mcp_env}/api/items/{new_id}").json()
    assert saved["name"] == "MCP 测试气相色谱仪"
    assert saved["category"] == "instrument"
    assert saved["expiry_date"] == d(400)
    assert saved["history"][0]["result_note"] == "初始登记"

    # 登录一次后 token 被记住
    assert server.get_client().token


def test_create_item_validation_errors(mcp_env):
    bad_cat = server.create_item(category="all", name="x", expiry_date=d(10))
    assert bad_cat["ok"] is False and bad_cat["status_code"] == 400

    bad_date = server.create_item(category="material", name="x", expiry_date="2027/01/01")
    assert bad_date["ok"] is False and "YYYY-MM-DD" in bad_date["error"]

    empty_name = server.create_item(category="material", name="   ", expiry_date=d(10))
    assert empty_name["ok"] is False and "名称不能为空" in empty_name["error"]


def test_renew_item_returns_before_and_after(mcp_env):
    created = server.create_item(category="material", name="MCP 续期测试标准品", expiry_date=d(5))
    item_id = created["item"]["id"]

    result = server.renew_item(item_id, new_expiry_date=d(370), agency="省计量院", result_note="校准合格")
    assert result["ok"] is True, result
    assert result["before"]["expiry_date"] == d(5)
    assert result["after"]["expiry_date"] == d(370)
    assert result["log"]["result_note"] == "校准合格"

    saved = httpx.get(f"{mcp_env}/api/items/{item_id}").json()
    assert saved["expiry_date"] == d(370)
    assert saved["issuer"] == "省计量院"
    assert any(h["result_note"] == "校准合格" for h in saved["history"])

    missing = server.renew_item(999999, new_expiry_date=d(30))
    assert missing["ok"] is False and missing["status_code"] == 404


# ---------------------------------------------------------------- 401 自动重新登录
def test_expired_token_triggers_single_relogin(mcp_env):
    client = server.get_client()
    client.login()
    old_token = client.token

    # 在后端真正退出这个会话，让缓存的 token 失效
    r = httpx.post(mcp_env + "/api/auth/logout", headers={"Authorization": f"Bearer {old_token}"})
    assert r.status_code == 200

    result = server.create_item(category="certificate", name="MCP 重新登录测试证书", expiry_date=d(200))
    assert result["ok"] is True, result
    assert client.token and client.token != old_token  # 已经换成新 token

    saved = httpx.get(f"{mcp_env}/api/items/{result['item']['id']}").json()
    assert saved["name"] == "MCP 重新登录测试证书"

    # 伪造一个不存在的 token，续期同样能自动恢复
    client.token = "corrupted-token"
    renewed = server.renew_item(result["item"]["id"], new_expiry_date=d(500))
    assert renewed["ok"] is True, renewed
    assert renewed["after"]["expiry_date"] == d(500)


def test_wrong_password_fails_cleanly_without_loop(mcp_env, monkeypatch):
    monkeypatch.setenv("LABLEDGER_PASSWORD", "wrong-password")
    server.reset_client()

    calls = {"login": 0}
    original = LabLedgerClient.login

    def counting_login(self):
        calls["login"] += 1
        return original(self)

    monkeypatch.setattr(LabLedgerClient, "login", counting_login)

    result = server.create_item(category="material", name="不应被创建", expiry_date=d(10))
    assert result["ok"] is False
    assert result["status_code"] == 401
    assert calls["login"] == 1  # 首次登录就失败，只尝试一次

    # 只读工具不受影响
    assert server.list_items()["ok"] is True


def test_missing_credentials_gives_clear_error(mcp_env, monkeypatch):
    monkeypatch.delenv("LABLEDGER_USERNAME")
    monkeypatch.delenv("LABLEDGER_PASSWORD")
    server.reset_client()
    result = server.create_item(category="material", name="不应被创建", expiry_date=d(10))
    assert result["ok"] is False
    assert "LABLEDGER_USERNAME" in result["error"]
