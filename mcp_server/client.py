"""LabLedger 后端 HTTP 客户端。

MCP 工具不直接访问数据库，而是像浏览器一样通过 HTTP 调用 LabLedger 的 FastAPI 接口。
这个文件负责：
1. 从环境变量读取后端地址和登录账号；
2. 调用登录接口拿到 token（通行证），之后的请求自动带上 ``Authorization: Bearer <token>``；
3. 写操作使用 `_request_with_auth`：没有 token 先登录，遇到 401 自动重新登录一次并重试一次；
4. 在发给后端之前，先规范化和校验 category / status，避免未知状态被后端悄悄当成“0 条结果”；
5. 把网络错误、超时和非 2xx 响应统一翻译成 ``LabLedgerAPIError``，方便上层给出可读的错误提示。
"""
from __future__ import annotations

import os
from datetime import datetime
from typing import Any

import httpx

DEFAULT_BASE_URL = "http://127.0.0.1:8000"
DEFAULT_TIMEOUT = 10.0  # 秒

# 与后端 app/db.py 的 CATEGORIES、app/alerts.py 的状态保持一致
VALID_CATEGORIES = ("all", "instrument", "material", "certificate")
VALID_STATUSES = ("all", "attention", "expired", "urgent", "warning", "ok")


class LabLedgerAPIError(Exception):
    """调用 LabLedger 失败时抛出的统一异常。

    status_code: HTTP 状态码（如 400、401、404）；如果是连不上或超时等网络问题，则为 None。
    detail: 给人 / 给大模型看的错误说明。
    """

    def __init__(self, status_code: int | None, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail

    def __str__(self) -> str:
        if self.status_code is None:
            return self.detail
        return f"HTTP {self.status_code}: {self.detail}"


def _extract_detail(resp: httpx.Response) -> str:
    """从错误响应里取出 FastAPI 的 detail 字段，取不到就退回原始文本。"""
    try:
        body = resp.json()
    except ValueError:
        return resp.text.strip()[:300] or resp.reason_phrase
    if isinstance(body, dict) and "detail" in body:
        detail = body["detail"]
        if isinstance(detail, str):
            return detail
        # 422 参数校验错误时 detail 是一个列表，例如 [{"loc": [...], "msg": "Field required"}]
        if isinstance(detail, list):
            parts = []
            for err in detail:
                if isinstance(err, dict):
                    loc = ".".join(str(x) for x in err.get("loc", []) if x != "body")
                    parts.append(f"{loc}: {err.get('msg', '')}".strip(": "))
                else:
                    parts.append(str(err))
            return "参数校验失败 " + "；".join(parts)
        return str(detail)
    return str(body)[:300]


def normalize_choice(value: str | None, valid: tuple[str, ...], field: str) -> str | None:
    """规范化并校验 category / status 这类“只能取固定几个值”的参数。

    - None 或空字符串：表示不筛选，返回 None；
    - 先去掉首尾空格、转成小写，例如 " EXPIRED " -> "expired"；
    - 仍然不在允许列表里：抛出 400 错误，并列出所有允许的值。
    """
    if value is None:
        return None
    normalized = str(value).strip().lower()
    if normalized == "":
        return None
    if normalized not in valid:
        raise LabLedgerAPIError(
            400, f"{field} 参数无效：{value!r}。允许的值：{', '.join(valid)}"
        )
    return normalized


def check_date(value: str | None, field: str, required: bool = False) -> str | None:
    """检查日期是否为 YYYY-MM-DD 格式，提前给出清楚的中文错误（后端也会再校验一次）。"""
    if value is None or str(value).strip() == "":
        if required:
            raise LabLedgerAPIError(400, f"{field} 不能为空，格式应为 YYYY-MM-DD，例如 2027-06-30")
        return None
    text = str(value).strip()
    try:
        return datetime.strptime(text, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        raise LabLedgerAPIError(400, f"{field} 日期格式应为 YYYY-MM-DD，例如 2027-06-30，收到的是 {value!r}")


def check_item_id(item_id: Any) -> int:
    """item_id 必须是正整数。"""
    try:
        value = int(item_id)
    except (TypeError, ValueError):
        raise LabLedgerAPIError(400, f"item_id 必须是正整数，收到的是 {item_id!r}")
    if value <= 0:
        raise LabLedgerAPIError(400, f"item_id 必须是正整数，收到的是 {item_id!r}")
    return value


class LabLedgerClient:
    """对 httpx.Client 的简单封装。

    用法::

        with LabLedgerClient() as client:
            data = client.list_items(status="attention")

    参数为空时，依次读取环境变量 LABLEDGER_BASE_URL / LABLEDGER_USERNAME / LABLEDGER_PASSWORD。
    transport 参数只给测试用：传入自定义传输层即可替换真实网络。
    """

    def __init__(
        self,
        base_url: str | None = None,
        username: str | None = None,
        password: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = (base_url or os.getenv("LABLEDGER_BASE_URL") or DEFAULT_BASE_URL).strip().rstrip("/")
        self.username = username if username is not None else os.getenv("LABLEDGER_USERNAME", "")
        self.password = password if password is not None else os.getenv("LABLEDGER_PASSWORD", "")
        self.token: str | None = None
        self.user: dict[str, Any] | None = None
        self.must_change_password = False
        self._http = httpx.Client(base_url=self.base_url, timeout=timeout, transport=transport)

    # ------------------------------------------------------------ 生命周期
    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "LabLedgerClient":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # ------------------------------------------------------------ 基础请求
    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        """发送请求并返回解析后的 JSON；所有失败都转成 LabLedgerAPIError。"""
        headers = dict(kwargs.pop("headers", {}) or {})
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            resp = self._http.request(method, path, headers=headers, **kwargs)
        except httpx.ConnectError as exc:
            raise LabLedgerAPIError(
                None,
                f"无法连接 LabLedger 后端（{self.base_url}）。请确认后端已启动，"
                f"或检查环境变量 LABLEDGER_BASE_URL 是否正确。原始错误：{exc}",
            ) from exc
        except httpx.TimeoutException as exc:
            raise LabLedgerAPIError(
                None, f"请求 LabLedger 超时（{self.base_url}{path}）。后端可能负载过高或网络不通。"
            ) from exc
        except httpx.RequestError as exc:  # 其它网络层错误，例如地址格式错误
            raise LabLedgerAPIError(None, f"请求 LabLedger 失败（{self.base_url}{path}）：{exc}") from exc

        if resp.status_code >= 400:
            raise LabLedgerAPIError(resp.status_code, _extract_detail(resp))

        try:
            return resp.json()
        except ValueError as exc:
            raise LabLedgerAPIError(resp.status_code, f"后端返回的不是合法 JSON：{resp.text[:200]}") from exc

    # ------------------------------------------------------------ 鉴权
    def login(self) -> dict[str, Any]:
        """POST /api/auth/login，成功后保存 token。

        请求体：{"username": ..., "password": ...}
        成功响应：{"user": {...}, "token": "...", "must_change_password": true/false}
        失败：401 用户名或密码错误；403 账号被禁用；422 缺少字段。

        注意：must_change_password 为 true 时登录本身是成功的（后端只在网页上强制改密），
        这里不抛异常，只记录到 self.must_change_password，由调用方决定是否提示用户。
        """
        if not self.username or not self.password:
            raise LabLedgerAPIError(
                None, "未配置登录账号：写操作需要设置环境变量 LABLEDGER_USERNAME 和 LABLEDGER_PASSWORD。"
            )
        data = self._request(
            "POST", "/api/auth/login", json={"username": self.username, "password": self.password}
        )
        token = data.get("token") if isinstance(data, dict) else None
        if not token:
            raise LabLedgerAPIError(None, "登录响应中没有 token 字段，后端版本可能不兼容。")
        self.token = token
        self.user = data.get("user")
        self.must_change_password = bool(data.get("must_change_password"))
        return data

    def _request_with_auth(self, method: str, path: str, **kwargs: Any) -> Any:
        """带登录状态的请求：登一次，记住通行证；通行证失效时自动重新登录一次。

        1. 还没有 token -> 先登录；
        2. 发请求；如果不是 401，直接返回（或抛出原来的错误）；
        3. 如果是 401（token 过期、被退出登录、改密码后被作废）-> 清掉旧 token，重新登录一次；
        4. 用新 token 重试一次。重试仍然 401 就报错，绝不循环重试。
        """
        if not self.token:
            self.login()
        try:
            return self._request(method, path, **kwargs)
        except LabLedgerAPIError as exc:
            if exc.status_code != 401:
                raise

        # 走到这里说明第一次请求返回了 401
        self.token = None
        try:
            self.login()
        except LabLedgerAPIError as login_exc:
            raise LabLedgerAPIError(
                login_exc.status_code,
                f"登录状态已失效，自动重新登录也失败了：{login_exc.detail}",
            ) from login_exc
        try:
            return self._request(method, path, **kwargs)
        except LabLedgerAPIError as retry_exc:
            if retry_exc.status_code == 401:
                raise LabLedgerAPIError(
                    401, "重新登录后仍然返回 401 未授权，请检查账号是否有权限，或联系管理员。"
                ) from retry_exc
            raise

    # ------------------------------------------------------------ 只读接口
    def list_items(
        self,
        category: str | None = None,
        status: str | None = None,
        q: str | None = None,
    ) -> dict[str, Any]:
        """GET /api/items：查询台账列表（游客也可读，不需要登录）。

        category: instrument / material / certificate / all
        status:   expired / urgent / warning / ok / attention（attention = 所有非 ok）/ all
        q:        关键词，匹配名称、编号、型号、机构、位置、负责人、备注
        返回：{"items": [ {...记录..., "status", "days_left", "status_label", ...} ], "count": n}

        注意：后端没有分页，会一次返回全部匹配记录；截断由 server.py 负责。
        """
        category = normalize_choice(category, VALID_CATEGORIES, "category")
        status = normalize_choice(status, VALID_STATUSES, "status")
        params: dict[str, str] = {}
        if category:
            params["category"] = category
        if status:
            params["status"] = status
        if q and str(q).strip():
            params["q"] = str(q).strip()
        return self._request("GET", "/api/items", params=params)

    def get_item(self, item_id: int) -> dict[str, Any]:
        """GET /api/items/{item_id}：单条详情，返回的记录里已经包含 history 履历列表。不存在时 404。"""
        item_id = check_item_id(item_id)
        return self._request("GET", f"/api/items/{item_id}")

    def get_item_history(self, item_id: int) -> list[dict[str, Any]]:
        """GET /api/items/{item_id}/history：校准 / 检定 / 续期履历，按日期从新到旧排列。不存在时 404。"""
        item_id = check_item_id(item_id)
        data = self._request("GET", f"/api/items/{item_id}/history")
        return data.get("history", []) if isinstance(data, dict) else []

    def get_stats(self) -> dict[str, Any]:
        """GET /api/stats：全局统计。

        返回：{"overall": {total, expired, urgent, warning, ok},
               "by_category": {instrument: {...}, material: {...}, certificate: {...}},
               "warn_days_1": 30, "warn_days_2": 7, "today": "YYYY-MM-DD"}
        """
        return self._request("GET", "/api/stats")

    # ------------------------------------------------------------ 写接口（需要登录）
    def create_item(
        self,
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
        """POST /api/items：新增一条台账（需要登录），成功时后端返回 201 和新建的记录。

        必填：category（instrument / material / certificate）、name、expiry_date（YYYY-MM-DD）
        选填：code、model_spec、issuer、last_date、location、owner、status_note
        """
        category = normalize_choice(category, VALID_CATEGORIES, "category")
        if category in (None, "all"):
            raise LabLedgerAPIError(400, "category 必须是 instrument / material / certificate 之一")
        if not name or not str(name).strip():
            raise LabLedgerAPIError(400, "name 名称不能为空")
        payload = {
            "category": category,
            "name": str(name).strip(),
            "expiry_date": check_date(expiry_date, "有效期至 expiry_date", required=True),
            "code": code or "",
            "model_spec": model_spec or "",
            "issuer": issuer or "",
            "last_date": check_date(last_date, "上次日期 last_date"),
            "location": location or "",
            "owner": owner or "",
            "status_note": status_note or "",
        }
        return self._request_with_auth("POST", "/api/items", json=payload)

    def renew_item(
        self,
        item_id: int,
        new_expiry_date: str,
        event_date: str | None = None,
        agency: str = "",
        result_note: str = "",
        code: str | None = None,
    ) -> dict[str, Any]:
        """POST /api/items/{item_id}/renew：登记一次校准 / 检定 / 续期（需要登录）。

        必填：new_expiry_date（新有效期至，YYYY-MM-DD）
        选填：event_date（检定/续期日期，不填默认今天）、agency（机构）、result_note（结果备注）、
              code（新编号，例如换了新证书编号）
        返回：{"item": 更新后的记录, "log": 本次新增的履历, "history": 全部履历}
        """
        item_id = check_item_id(item_id)
        payload: dict[str, Any] = {
            "new_expiry_date": check_date(new_expiry_date, "新有效期至 new_expiry_date", required=True),
            "event_date": check_date(event_date, "检定/续期日期 event_date"),
            "agency": agency or "",
            "result_note": result_note or "",
        }
        if code:
            payload["code"] = code
        return self._request_with_auth("POST", f"/api/items/{item_id}/renew", json=payload)
