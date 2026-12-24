"""LabLedger MCP Server（stdio 传输）。

启动方式（在 LabLedger 项目根目录）：
    python -m mcp_server.server

MCP 客户端（如 Claude Desktop、Cursor 等）会通过标准输入/输出和本程序通信，
所以这里不要用 print() 往 stdout 输出调试信息，否则会破坏协议；调试请写到 stderr。

提供 5 个工具：
    只读：list_items / get_item_detail / get_lab_stats
    写入（需要登录）：create_item / renew_item
"""
from __future__ import annotations

from typing import Any

from mcp.server.fastmcp import FastMCP

from mcp_server.client import LabLedgerAPIError, LabLedgerClient

mcp = FastMCP("LabLedger")

DEFAULT_LIMIT = 20
MAX_LIMIT = 100
MAX_HISTORY = 10  # 详情里最多返回最近多少条履历

# 返回给大模型的每条记录只保留这些字段，去掉 created_at 等模型用不到的字段，节省上下文。
ITEM_FIELDS = (
    "id",
    "name",
    "code",
    "category_label",
    "status",
    "status_label",
    "days_left",
    "days_text",
    "expiry_date",
    "location",
    "owner",
    "status_note",
)
DETAIL_FIELDS = ITEM_FIELDS + ("category", "model_spec", "issuer", "last_date")
HISTORY_FIELDS = ("event_date", "new_expiry_date", "agency", "result_note")


def _pick(item: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    return {key: item.get(key) for key in fields}


# ---------------------------------------------------------------- 可复用的客户端
# “登一次，记住通行证”：整个 MCP Server 共用一个 LabLedgerClient，
# 登录拿到的 token 会保存在这个实例里，后续写操作不用每次都重新登录。
_client: LabLedgerClient | None = None


def get_client() -> LabLedgerClient:
    """懒创建：第一次用到时才创建客户端。"""
    global _client
    if _client is None:
        _client = LabLedgerClient()
    return _client


def reset_client() -> None:
    """关闭并丢弃当前客户端（测试里切换后端地址或账号后调用）。"""
    global _client
    if _client is not None:
        _client.close()
    _client = None


def _error(exc: LabLedgerAPIError) -> dict[str, Any]:
    """把异常转成模型能读懂的结果，避免 MCP Server 崩溃。"""
    return {"ok": False, "error": str(exc), "status_code": exc.status_code}


def _password_warning(client: LabLedgerClient) -> dict[str, Any]:
    if client.must_change_password:
        return {"warning": "当前登录账号仍在使用初始密码，建议尽快在 LabLedger 网页上修改密码。"}
    return {}


def _clamp_limit(limit: Any) -> int:
    """把 limit 限制在 1..100 之间；不是整数时退回默认值 20。"""
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return DEFAULT_LIMIT
    return max(1, min(MAX_LIMIT, value))


# ---------------------------------------------------------------- 只读工具
@mcp.tool()
def list_items(
    category: str | None = None,
    status: str | None = None,
    q: str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> dict[str, Any]:
    """查询 LabLedger 实验室台账列表。List lab ledger items (instruments, reference materials, certificates).

    适合回答「哪些仪器已经过期」「王丽负责的设备有哪些」这类问题。只读操作，不需要登录。

    Args:
        category: 类别。instrument=仪器设备, material=标准物质/试剂, certificate=人员上岗证, all=全部。不填表示全部。
            大小写和首尾空格会自动处理。
        status: 到期状态。expired=已过期, urgent=7 天内到期, warning=30 天内到期, ok=正常,
            attention=所有需要关注的（即非 ok）, all=全部。不填表示全部。
        q: 关键词，模糊匹配名称、编号、型号规格、机构、存放位置、负责人、备注。
        limit: 最多返回多少条，默认 20，范围 1~100。

    Returns:
        成功：{"ok": true, "total_count": 匹配总数, "returned_count": 本次返回条数,
               "truncated": 是否被截断, "hint": 截断时的建议, "items": [...]}
        失败：{"ok": false, "error": "错误说明", "status_code": HTTP 状态码或 null}
    """
    try:
        data = get_client().list_items(category=category, status=status, q=q)
    except LabLedgerAPIError as exc:
        return _error(exc)

    items = data.get("items", []) if isinstance(data, dict) else []
    total = len(items)
    limit = _clamp_limit(limit)
    shown = items[:limit]
    truncated = total > len(shown)

    result: dict[str, Any] = {
        "ok": True,
        "total_count": total,
        "returned_count": len(shown),
        "truncated": truncated,
        "items": [_pick(i, ITEM_FIELDS) for i in shown],
    }
    if total == 0:
        result["hint"] = "没有匹配的记录。可以换一个关键词 q，或放宽 category / status 条件再查。"
    elif truncated:
        result["hint"] = (
            f"共匹配 {total} 条，只返回了前 {len(shown)} 条。"
            "可以用 category、status 或 q 缩小范围，或增大 limit（最大 100）。"
        )
    return result


@mcp.tool()
def get_item_detail(item_id: int) -> dict[str, Any]:
    """查看单条台账的详情和最近的校准 / 检定 / 续期履历。Get one item's detail and recent history.

    Args:
        item_id: 记录 ID（正整数），可以先用 list_items 查到。

    Returns:
        成功：{"ok": true, "item": {详情}, "history_count": 履历总数, "history": [最近的履历，最多 10 条]}
        失败：{"ok": false, "error": ..., "status_code": ...}，例如 ID 不存在时提示 404。
    """
    client = get_client()
    try:
        item = client.get_item(item_id)
        history = client.get_item_history(item_id)
    except LabLedgerAPIError as exc:
        if exc.status_code == 404:
            return {
                "ok": False,
                "error": f"没有找到 ID 为 {item_id} 的记录。可以先用 list_items 按名称或编号查出正确的 ID。",
                "status_code": 404,
            }
        return _error(exc)

    # 后端履历按日期从新到旧排列
    return {
        "ok": True,
        "item": _pick(item, DETAIL_FIELDS),
        "history_count": len(history),
        "history": [_pick(h, HISTORY_FIELDS) for h in history[:MAX_HISTORY]],
    }


@mcp.tool()
def get_lab_stats() -> dict[str, Any]:
    """获取实验室台账的全局统计，适合做巡检日报。Get overall and per-category expiry statistics.

    Returns:
        成功：{"ok": true, "today": ..., "overall": {"total", "expired", "urgent", "warning", "ok"},
               "by_category": {"仪器设备": {...}, "标准物质/试剂": {...}, "人员上岗证": {...}},
               "attention_count": 需要关注的数量, "summary": "一句中文总结"}
        失败：{"ok": false, "error": ..., "status_code": ...}
    """
    try:
        data = get_client().get_stats()
    except LabLedgerAPIError as exc:
        return _error(exc)

    overall = data.get("overall", {})
    labels = {"instrument": "仪器设备", "material": "标准物质/试剂", "certificate": "人员上岗证"}
    by_category = {labels.get(k, k): v for k, v in data.get("by_category", {}).items()}
    attention = overall.get("expired", 0) + overall.get("urgent", 0) + overall.get("warning", 0)
    summary = (
        f"截至 {data.get('today')}，共 {overall.get('total', 0)} 条记录："
        f"已过期 {overall.get('expired', 0)} 条，{data.get('warn_days_2')} 天内到期 {overall.get('urgent', 0)} 条，"
        f"{data.get('warn_days_1')} 天内到期 {overall.get('warning', 0)} 条，正常 {overall.get('ok', 0)} 条。"
    )
    return {
        "ok": True,
        "today": data.get("today"),
        "overall": overall,
        "by_category": by_category,
        "attention_count": attention,
        "summary": summary,
    }


# ---------------------------------------------------------------- 写入工具（需要登录）
@mcp.tool()
def create_item(
    category: str,
    name: str,
    expiry_date: str,
    code: str = "",
    model_spec: str = "",
    issuer: str = "",
    last_date: str | None = None,
    location: str = "",
    owner: str = "",
    status_note: str = "",
) -> dict[str, Any]:
    """新增一条实验室台账记录（仪器 / 标准物质 / 上岗证）。Create a new ledger item. 写操作，需要登录。

    调用前请先向用户确认信息，尤其是名称和有效期。重复调用会新增多条记录。

    Args:
        category: 必填。instrument=仪器设备, material=标准物质/试剂, certificate=人员上岗证。
        name: 必填。名称，例如「紫外可见分光光度计」。
        expiry_date: 必填。有效期至，格式 YYYY-MM-DD。
        code: 编号 / 证书号。
        model_spec: 型号规格。
        issuer: 检定 / 发证机构。
        last_date: 上次检定 / 校准日期，格式 YYYY-MM-DD。
        location: 存放位置。
        owner: 负责人。
        status_note: 备注。

    Returns:
        成功：{"ok": true, "message": ..., "item": {新建记录}}
        失败：{"ok": false, "error": ..., "status_code": ...}，例如 401 登录失败、422 字段不合法。
    """
    client = get_client()
    try:
        created = client.create_item(
            category=category, name=name, expiry_date=expiry_date, code=code, model_spec=model_spec,
            issuer=issuer, last_date=last_date, location=location, owner=owner, status_note=status_note,
        )
    except LabLedgerAPIError as exc:
        return _error(exc)

    result = {
        "ok": True,
        "message": f"已新增「{created.get('name')}」（ID {created.get('id')}），有效期至 {created.get('expiry_date')}。",
        "item": _pick(created, DETAIL_FIELDS),
    }
    result.update(_password_warning(client))
    return result


@mcp.tool()
def renew_item(
    item_id: int,
    new_expiry_date: str,
    event_date: str | None = None,
    agency: str = "",
    result_note: str = "",
    code: str | None = None,
) -> dict[str, Any]:
    """给一条台账登记校准 / 检定 / 续期，并更新有效期。Renew or recalibrate an item. 写操作，需要登录。

    这会修改记录的有效期，调用前请先向用户确认。

    Args:
        item_id: 必填。记录 ID（正整数）。
        new_expiry_date: 必填。新的有效期至，格式 YYYY-MM-DD。
        event_date: 检定 / 续期日期，格式 YYYY-MM-DD，不填默认为今天。
        agency: 检定 / 校准机构。
        result_note: 结果备注，例如「检定合格」。
        code: 新编号（换发新证书时填写）。

    Returns:
        成功：{"ok": true, "message": ..., "before": {"expiry_date": 原有效期},
               "after": {"expiry_date": 新有效期, ...}, "log": 本次履历}
        失败：{"ok": false, "error": ..., "status_code": ...}，例如 ID 不存在时提示 404。
    """
    client = get_client()
    try:
        # 续期接口的返回里没有“续期前”的有效期，所以先查一次详情记下来
        before = client.get_item(item_id)
        renewed = client.renew_item(
            item_id, new_expiry_date=new_expiry_date, event_date=event_date,
            agency=agency, result_note=result_note, code=code,
        )
    except LabLedgerAPIError as exc:
        if exc.status_code == 404:
            return {
                "ok": False,
                "error": f"没有找到 ID 为 {item_id} 的记录，未做任何修改。可以先用 list_items 查出正确的 ID。",
                "status_code": 404,
            }
        return _error(exc)

    after = renewed.get("item", {})
    result = {
        "ok": True,
        "message": (
            f"「{after.get('name')}」（ID {item_id}）已续期："
            f"有效期 {before.get('expiry_date')} → {after.get('expiry_date')}。"
        ),
        "before": {
            "expiry_date": before.get("expiry_date"),
            "status_label": before.get("status_label"),
            "last_date": before.get("last_date"),
        },
        "after": _pick(after, DETAIL_FIELDS),
        "log": _pick(renewed.get("log", {}) or {}, HISTORY_FIELDS),
    }
    result.update(_password_warning(client))
    return result


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
