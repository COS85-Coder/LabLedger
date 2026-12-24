# LabLedger MCP Server v1

把 LabLedger 后端接口封装成 **AI 大模型可以调用的 MCP 工具**，共 5 个：

| 工具 | 对应后端接口 | 是否需要登录 | 作用 |
| --- | --- | --- | --- |
| `list_items` | `GET /api/items` | 否 | 按类别 / 状态 / 关键词查询台账，支持 `limit` 截断 |
| `get_item_detail` | `GET /api/items/{id}` + `GET /api/items/{id}/history` | 否 | 查看单条详情和最近 10 条履历 |
| `get_lab_stats` | `GET /api/stats` | 否 | 全局和分类统计，适合巡检日报 |
| `create_item` | `POST /api/items` | 是 | 新增一条台账 |
| `renew_item` | `POST /api/items/{id}/renew` | 是 | 登记校准 / 续期，返回续期前后的有效期 |

## 文件说明

| 文件 | 作用 |
| --- | --- |
| `client.py` | `LabLedgerClient`：调用 LabLedger HTTP 接口；负责登录、401 自动重新登录、参数规范化校验，并把错误统一转成 `LabLedgerAPIError` |
| `server.py` | 用 `FastMCP("LabLedger")` 注册 5 个 MCP 工具；整个服务共用一个客户端实例（登一次，记住通行证） |
| `requirements.txt` | MCP Server 依赖（`mcp<2`，因为 mcp 2.x 已把 FastMCP 改名为 MCPServer） |
| `../tests/test_mcp_server.py` | 真实集成测试：在本机空闲端口启动真实 LabLedger 后端（临时数据库），不使用 mock |

## 设计要点

- **登一次，记住通行证**：`server.py` 里用 `get_client()` 懒创建一个共享的 `LabLedgerClient`。写操作通过 `_request_with_auth` 发送：没有 token 先登录；遇到 401 就清掉旧 token、重新登录 **一次** 并重试 **一次**，仍然失败就返回清楚的错误，不会循环。
- **limit 与截断提示**：`list_items` 默认最多返回 20 条（`limit` 限制在 1~100），并返回 `total_count`、`returned_count`、`truncated`；被截断时 `hint` 会建议模型用 `category` / `status` / `q` 缩小范围或增大 `limit`。
- **参数规范化与校验**：`category` / `status` 会先 `strip().lower()`，例如 `" EXPIRED "` 变成 `"expired"`；仍然不合法时直接报 400 并列出允许的值。后端本身对未知 `status` 会返回空列表，这一步避免模型误以为“没有记录”。
- **所有工具出错都不崩溃**：失败时返回 `{"ok": false, "error": "...", "status_code": ...}`。

## 环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `LABLEDGER_BASE_URL` | `http://127.0.0.1:8000` | LabLedger 后端地址 |
| `LABLEDGER_USERNAME` | 空 | 登录用户名（写操作 `create_item` / `renew_item` 需要） |
| `LABLEDGER_PASSWORD` | 空 | 登录密码（写操作需要） |

## 安装依赖

```bash
cd lab-ledger
.venv/bin/pip install -r mcp_server/requirements.txt
```

## 1. 启动 LabLedger 后端

```bash
.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

另开一个终端，确认能访问：`curl http://127.0.0.1:8000/api/items`

## 2. 运行测试

```bash
.venv/bin/python -m pytest tests/test_mcp_server.py -v   # 只跑 MCP 测试（会自己启动临时后端）
.venv/bin/python -m pytest -q                            # 跑全部测试
```

## 3. 启动 MCP Server

```bash
LABLEDGER_BASE_URL=http://127.0.0.1:8000 LABLEDGER_USERNAME=admin LABLEDGER_PASSWORD=你的密码 \
  .venv/bin/python -m mcp_server.server
```

它使用 stdio 传输，启动后会一直等待 MCP 客户端的输入，看起来像“卡住”是正常的，按 `Ctrl+C` 退出。

也可以用官方调试工具 MCP Inspector 手动调用各个工具：

```bash
npx @modelcontextprotocol/inspector .venv/bin/python -m mcp_server.server
```

在支持 MCP 的客户端配置文件里，可以这样填写：

```json
{
  "mcpServers": {
    "labledger": {
      "command": "/绝对路径/lab-ledger/.venv/bin/python",
      "args": ["-m", "mcp_server.server"],
      "cwd": "/绝对路径/lab-ledger",
      "env": {
        "LABLEDGER_BASE_URL": "http://127.0.0.1:8000",
        "LABLEDGER_USERNAME": "admin",
        "LABLEDGER_PASSWORD": "你的密码"
      }
    }
  }
}
```

## 已知限制

- 后端只在网页上强制首次修改初始密码，接口不会拦截，所以写操作成功时如果账号仍是初始密码，结果里会附带 `warning` 提醒。
- `create_item` 重复调用会新增多条记录，后端没有按编号去重。
