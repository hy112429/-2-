#!/usr/bin/env python3
"""从已登录的百应商品决策页读取同款带货作品，不保存浏览器凭据。

百应 ``pack_detail`` 的 ``sale_content_data.content_list`` 包含作品 ID 和完整
``media_info.video_url``。页面请求由用户登录的 Chrome 正常发起；脚本只读取响应。
搜索和详情均使用结束后关闭的后台标签；已有同商品标签只用于读取推广 ID 线索。
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse
from urllib.request import urlopen

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Locator, Page
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

try:
    from .client_paths import DEFAULT_DB_PATH
except ImportError:
    from client_paths import DEFAULT_DB_PATH


DETAIL_ROUTE = "https://buyin.jinritemai.com/dashboard/merch-picking-library/merch-promoting"
FIXED_PARAMS = (
    "commodity_location=1&decision_enter_from=pc.selection_square.recommend_main"
    "&only_query_params=1&universal_append=1"
    "&pre_universal_page_params_id=87e0475e-4976-40dd-83c8-658b76d382de"
)
MIN_QUOTA = 10
SELECTION_SQUARE_ROUTE = "https://buyin.jinritemai.com/dashboard/merch-picking-library"
WORKBENCH_ROUTE = (
    "https://buyin.jinritemai.com/dashboard"
    "?universal_page_params_id=a95eb4c6-75c7-4108-8334-12f7527a451c"
)
SEARCH_INPUT_SELECTOR = ".searchInput__input input[role='combobox']"


def valid_id(value: object) -> str:
    text = str(value or "").strip()
    return text if re.fullmatch(r"\d{8,20}", text) else ""


def _candidate_pool_commodity_id(connection: sqlite3.Connection, account_id: int, product_id: str) -> str:
    """同账号候选池只提供已知商品的定位线索。多个推广 ID 时继续走现有搜索。"""
    matches: set[str] = set()
    snapshots = connection.execute(
        "SELECT payload_json FROM selection_run_batches WHERE payload_json LIKE ?",
        (f"%{product_id}%",),
    )
    for (raw,) in snapshots:
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            continue
        pool = payload.get("candidatePool") if isinstance(payload, dict) else None
        rows = pool.get("rows") if isinstance(pool, dict) else None
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict) or valid_id(row.get("productId")) != product_id:
                continue
            if str(row.get("collectedByAccountId")) != str(account_id):
                continue
            commodity_id = valid_id(row.get("commodityId"))
            if commodity_id:
                matches.add(commodity_id)
                if len(matches) > 1:
                    return ""
    return next(iter(matches), "")


def _recorded_commodity_id(connection: sqlite3.Connection, tables: set[str], account_id: int, product_id: str) -> str:
    if "product_list_rows" in tables:
        row = connection.execute(
            "SELECT commodity_id FROM product_list_rows WHERE product_id=? AND account_id=? "
            "AND deleted_at IS NULL ORDER BY selected_at DESC LIMIT 1", (product_id, account_id),
        ).fetchone()
        if row and (commodity_id := valid_id(row[0])):
            return commodity_id
    if "baiying_products" in tables:
        row = connection.execute(
            "SELECT commodity_id FROM baiying_products WHERE product_id=? AND account_id=?", (product_id, account_id),
        ).fetchone()
        if row:
            return valid_id(row[0])
    return ""


def _material_detail_hint(db_path: str, collector_account_id: int, product_id: str,
                          owner_hint: str) -> tuple[str, str]:
    database = Path(db_path).resolve()
    if database.is_file():
        connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
        try:
            tables = {str(row[0]) for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            commodity_id = _recorded_commodity_id(connection, tables, collector_account_id, product_id)
            if not commodity_id and "selection_run_batches" in tables:
                commodity_id = _candidate_pool_commodity_id(connection, collector_account_id, product_id)
            if commodity_id:
                return commodity_id, "collector_record"
        finally:
            connection.close()
    return (owner_hint, "owner_hint") if owner_hint else ("", "")


def resolve_account(db_path: str, product_id: str) -> dict:
    """按选品记录确定账号；浏览缓存只在没有选品归属时兜底。"""
    database = Path(db_path)
    if not database.is_file():
        return {"ok": True, "found": False}
    connection = sqlite3.connect(f"file:{database.as_posix()}?mode=ro", uri=True)
    try:
        tables = {
            str(row[0]) for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        sources: list[tuple[str, set[int]]] = []
        if "selection_local_registry" in tables:
            rows = connection.execute(
                "SELECT account_key FROM selection_local_registry "
                "WHERE product_id=? AND state='COMMITTED'", (product_id,)
            )
            sources.append(("选品登记", {
                int(match.group(1)) for row in rows
                if (match := re.fullmatch(r"local:(\d+)", str(row[0])))
            }))
        if "product_list_rows" in tables:
            rows = connection.execute(
                "SELECT account_id FROM product_list_rows WHERE product_id=? "
                "AND deleted_at IS NULL AND status='cart_added'", (product_id,)
            )
            sources.append(("已加选品车", {int(row[0]) for row in rows}))
        if "publish_queue" in tables:
            rows = connection.execute(
                "SELECT DISTINCT account_id FROM publish_queue WHERE product_id=? "
                "AND status!='cancelled'", (product_id,)
            )
            sources.append(("发布队列", {int(row[0]) for row in rows}))
        if "selection_local_registry" in tables:
            rows = connection.execute(
                "SELECT account_key FROM selection_local_registry WHERE product_id=? "
                "AND state IN ('RESERVED','ATTEMPTING','UNCERTAIN')", (product_id,)
            )
            sources.append(("选品处理中", {
                int(match.group(1)) for row in rows
                if (match := re.fullmatch(r"local:(\d+)", str(row[0])))
            }))
        if "product_list_rows" in tables:
            rows = connection.execute(
                "SELECT account_id FROM product_list_rows WHERE product_id=? "
                "AND deleted_at IS NULL AND status='needs_review'", (product_id,)
            )
            sources.append(("选品待核查", {int(row[0]) for row in rows}))
        if "baiying_products" in tables:
            rows = connection.execute(
                "SELECT account_id FROM baiying_products WHERE product_id=? AND account_id IS NOT NULL",
                (product_id,),
            )
            sources.append(("百应浏览缓存", {int(row[0]) for row in rows}))

        for source, account_ids in sources:
            if not account_ids:
                continue
            if len(account_ids) != 1:
                raise RuntimeError(f"{source}中同一商品关联多个账号，已停止自动下载以免归错类")
            account_id = next(iter(account_ids))
            commodity_id = _recorded_commodity_id(connection, tables, account_id, product_id)
            if not commodity_id and source != "百应浏览缓存" and "selection_run_batches" in tables:
                commodity_id = _candidate_pool_commodity_id(connection, account_id, product_id)
            return {
                "ok": True, "found": True, "accountId": account_id,
                "commodityId": commodity_id, "accountSource": source,
            }
        return {"ok": True, "found": False}
    finally:
        connection.close()


def _active_profile_browser(profile_path: str) -> tuple[str, str] | None:
    """核对端口当前仍属于该账号的 Chrome，避免读到上次退出留下的端口。"""
    port_file = Path(profile_path) / "DevToolsActivePort"
    try:
        port_text, browser_path = port_file.read_text(encoding="utf-8").splitlines()[:2]
        port = int(port_text)
        if not 1 <= port <= 65535 or not browser_path.startswith("/devtools/browser/"):
            return None
        base = f"http://127.0.0.1:{port}"
        with urlopen(f"{base}/json/version", timeout=1.5) as response:
            payload = json.load(response)
        debugger = payload.get("webSocketDebuggerUrl") if isinstance(payload, dict) else None
        if not isinstance(debugger, str):
            return None
        endpoint = urlparse(debugger)
        if (
            endpoint.scheme == "ws" and endpoint.hostname in {"127.0.0.1", "localhost"}
            and endpoint.port == port and endpoint.path == browser_path
            and not (endpoint.username or endpoint.password or endpoint.query or endpoint.fragment)
        ):
            return base, debugger
    except (OSError, ValueError):
        pass
    return None


def find_open_product(profile_path: str, product_id: str) -> dict:
    """只查现有 Chrome 标签，不启动浏览器、不访问商品接口。"""
    active = _active_profile_browser(profile_path)
    if active is None:
        return {"ok": True, "found": False}
    base, _ = active
    try:
        with urlopen(f"{base}/json/list", timeout=3) as response:
            targets = json.load(response)
    except (OSError, ValueError):
        return {"ok": True, "found": False}
    for target in targets if isinstance(targets, list) else []:
        if not isinstance(target, dict) or target.get("type") != "page":
            continue
        parsed = urlparse(str(target.get("url") or ""))
        if parsed.hostname != "buyin.jinritemai.com" or parsed.path != urlparse(DETAIL_ROUTE).path:
            continue
        params = parse_qs(parsed.query)
        if params.get("product_id") != [product_id]:
            continue
        commodity_id = valid_id((params.get("commodity_id") or params.get("id") or [""])[0])
        if commodity_id:
            return {"ok": True, "found": True, "commodityId": commodity_id}
    return {"ok": True, "found": False}


def output(payload: dict) -> int:
    print(json.dumps(payload, ensure_ascii=False), flush=True)
    return 0 if payload.get("ok") else 1


def quota_connection(db_path: str) -> sqlite3.Connection:
    connection = sqlite3.connect(db_path)
    connection.execute(
        "CREATE TABLE IF NOT EXISTS baiying_promotion_video_quota ("
        "account_id INTEGER PRIMARY KEY, video_limit INTEGER NOT NULL CHECK(video_limit >= 10))"
    )
    connection.commit()
    return connection


def get_quota(db_path: str, account_id: int) -> int:
    with quota_connection(db_path) as connection:
        row = connection.execute(
            "SELECT video_limit FROM baiying_promotion_video_quota WHERE account_id = ?",
            (account_id,),
        ).fetchone()
    return int(row[0]) if row else MIN_QUOTA


def existing_video_ids(db_path: str, account_id: int, product_id: str) -> dict:
    """只认同账号、同商品、已入素材库且文件仍存在的网页下载视频。"""
    database = Path(db_path)
    if not database.is_file():
        return {"ok": True, "videoIds": [], "files": []}
    connection = sqlite3.connect(f"file:{database.as_posix()}?mode=ro", uri=True)
    try:
        table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='assets'"
        ).fetchone()
        if not table:
            return {"ok": True, "videoIds": [], "files": []}
        rows = connection.execute(
            "SELECT video_id, file_path FROM assets WHERE account_id=? AND product_id=? "
            "AND source_type='web_download' AND status='ready'",
            (account_id, product_id),
        )
        files = [(str(video_id), str(file_path)) for video_id, file_path in rows
                 if video_id and Path(str(file_path)).is_file()]
        return {"ok": True, "videoIds": sorted({item[0] for item in files}),
                "files": [{"videoId": video_id, "filePath": path} for video_id, path in files]}
    finally:
        connection.close()


def set_quota(db_path: str, account_id: int, limit: int) -> int:
    if not MIN_QUOTA <= limit <= 500:
        raise ValueError(f"每账号下载额度须为 {MIN_QUOTA}–500 条")
    with quota_connection(db_path) as connection:
        connection.execute(
            "INSERT INTO baiying_promotion_video_quota(account_id, video_limit) VALUES (?, ?) "
            "ON CONFLICT(account_id) DO UPDATE SET video_limit=excluded.video_limit",
            (account_id, limit),
        )
        connection.commit()
    return limit


def detail_url(product_id: str, commodity_id: str) -> str:
    return (
        f"{DETAIL_ROUTE}?commodity_id={commodity_id}&id={commodity_id}"
        f"&product_id={product_id}&{FIXED_PARAMS}"
    )


def baiying_read_message_gate(message: str) -> str:
    if re.search(r"验证码|安全验证|滑块|风控|captcha|环境存在风险", message, re.I):
        return "captcha"
    if re.search(r"登录失效|请先登录|未登录|重新登录|登录态已失效", message):
        return "login"
    if re.search(r"无权限|权限不足|没有权限|无权访问", message):
        return "permission"
    if re.search(r"限流|频控|冷却|频繁|rate limit", message, re.I):
        return "rate"
    return ""


def baiying_read_network_message(message: str) -> bool:
    return bool(re.search(r"网络不稳定|网络错误|网络异常|network (?:error|unstable)", message, re.I))


def baiying_read_transport_failure(message: Any) -> str:
    # 排除浏览器人为取消、证书错误和管理策略拦截。
    match = re.search(r"net::ERR_(?:CONNECTION_(?:RESET|CLOSED|TIMED_OUT)|TIMED_OUT|"
                      r"NETWORK_CHANGED|INTERNET_DISCONNECTED|NAME_NOT_RESOLVED|HTTP2_PROTOCOL_ERROR)\b", str(message))
    return match.group() if match else ""


class _SaleError(RuntimeError):
    def __init__(self, kind: str, message: str, *, stop: bool = False, transient: bool = False):
        super().__init__(message)
        self.kind = kind
        self.stop = stop or kind != "pending"
        self.transient = transient


def _check_sale_status(code: str, message: str) -> None:
    gate = baiying_read_message_gate(message)
    if gate == "captcha":
        raise _SaleError("captcha", "百应要求安全验证")
    if gate == "login":
        raise _SaleError("login", "请先登录百应账号")
    if gate == "permission":
        raise _SaleError("permission", "当前账号无权限读取百应带货内容")
    if code == "429" or gate == "rate":
        raise _SaleError("rate", "百应带货内容触发频控")
    if baiying_read_network_message(message):
        detail = ("百应带货内容业务码 11001，平台提示网络不稳定" if code == "11001"
                  else "百应带货内容页面提示网络异常")
        raise _SaleError("pending", f"BAIYING_NETWORK_ERROR：{detail}", transient=True)
    if code == "11001":
        raise _SaleError("pending", "BAIYING_11001_UNCONFIRMED：百应带货内容业务码 11001，原因未确认", stop=True)
    if code != "0":
        hint = f"（业务码 {code}）" if re.fullmatch(r"-?\d{1,12}", code) else ""
        raise _SaleError("pending", f"百应未确认带货内容查询成功{hint}")


def _check_empty_prompt(page: Page) -> None:
    # 页面同时报错时，空提示不能用作无作品回执。
    prompt = page.get_by_text(re.compile(
        r"网络不稳定|网络错误|网络异常|请求频繁|访问频繁|操作频繁|限流|频控|冷却|安全验证|验证码|"
        r"环境存在风险|请先登录|登录态已失效|无权限|权限不足|没有权限|无权访问"
    )).filter(visible=True).first
    if prompt.is_visible():
        _check_sale_status("0", prompt.inner_text(timeout=1_000))


def _sale_data(payload: dict, product_id: str, commodity_id: str) -> dict:
    """仅使用本次页面返回的身份。业务错误优先于可能残留的作品列表。"""
    if not isinstance(payload, dict):
        raise _SaleError("pending", "百应带货内容响应格式异常")
    code = str(payload.get("code", payload.get("status_code", payload.get("statusCode", ""))))
    message = str(payload.get("msg") or payload.get("message") or "")
    _check_sale_status(code, message)
    data = payload.get("data")
    if not isinstance(data, dict):
        raise _SaleError("pending", "百应带货内容缺少有效数据")
    if any(data.get(key) not in (None, "") and str(data[key]) != product_id for key in ("product_id", "productId")):
        raise _SaleError("pending", "带货内容响应商品 ID 不匹配")
    if any(data.get(key) not in (None, "") and str(data[key]) != commodity_id
           for key in ("promotion_id", "promotionId", "commodity_id")):
        raise _SaleError("pending", "带货内容响应推广 ID 不匹配")
    return data


def _parse_sale_data(data: dict, product_id: str) -> tuple[list[dict], int | None, int]:
    if str(data.get("product_id")) != product_id:
        raise RuntimeError("百应返回了其他商品的数据，已停止下载")
    sale = (data.get("model") or {}).get("sale_content_data") or {}
    rows = sale.get("content_list")
    if not isinstance(rows, list):
        raise RuntimeError("百应带货作品列表格式变化，请检查页面")
    videos: list[dict] = []
    for item in rows:
        if not isinstance(item, dict) or item.get("content_type") != "video":
            continue
        video_id = str(item.get("content_id") or "")
        media = item.get("media_info")
        url = media.get("video_url") if isinstance(media, dict) else None
        if not re.fullmatch(r"\d{8,25}", video_id) or not isinstance(url, str):
            continue
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.hostname:
            continue
        videos.append({
            "videoId": video_id,
            "url": url,
            "title": str(item.get("content_title") or ""),
            "author": str(item.get("author_name") or ""),
            "duration": media.get("duration"),
            "publishTime": item.get("publish_time"),
            "shareUrl": str(item.get("share_url") or ""),
        })
    count = str(sale.get("count", "")).strip()
    total = int(count) if re.fullmatch(r"[0-9]{1,9}", count) else None
    if total is not None and total < len(rows):
        total = None
    return videos, total, len(rows)


def _check_detail_url(url: str, product_id: str, commodity_id: str) -> None:
    parsed = urlparse(url)
    query = parse_qs(parsed.query, keep_blank_values=True)
    if (parsed.scheme != "https" or parsed.hostname != "buyin.jinritemai.com"
            or query.get("product_id") != [product_id]
            or parsed.path.rstrip("/") != urlparse(DETAIL_ROUTE).path
            or any(key in query and query[key] != [commodity_id] for key in ("commodity_id", "id"))):
        raise _SaleError("pending", "当前商品详情页身份变化")


class _SaleReader:
    """同一详情页只监听平台已有请求。导航回包可验身份，不能充当点击后的作品列表。"""

    def __init__(self, page: Page, product_id: str, commodity_id: str):
        self.page = page
        self.product_id = product_id
        self.commodity_id = commodity_id
        self.number = 0
        self.requests = {}
        self.responses = []
        self.transport_failures: dict[int, str] = {}
        page.on("request", self.on_request)
        page.on("response", self.on_response)
        page.on("requestfailed", self.on_request_failed)

    def close(self):
        self.page.remove_listener("response", self.on_response)
        self.page.remove_listener("request", self.on_request)
        self.page.remove_listener("requestfailed", self.on_request_failed)

    def on_request(self, request):
        target = urlparse(request.url)
        if (target.scheme == "https" and target.hostname == "buyin.jinritemai.com"
                and target.path.rstrip("/") == "/pc/selection/decision/pack_detail"
                and request.method not in ("HEAD", "OPTIONS")):
            self.requests[request] = self.number

    def on_response(self, response):
        number = self.requests.pop(response.request, None)
        if number is not None:
            self.responses.append((number, response))

    def on_request_failed(self, request):
        number = self.requests.pop(request, None)
        if number is not None:
            failure = baiying_read_transport_failure(request.failure)
            if failure:
                self.transport_failures[number] = failure

    def _response_data(self, response, original_url: str) -> dict:
        if response.status != 200:
            kind = {401: "login", 403: "permission", 429: "rate"}.get(response.status, "pending")
            if response.status in (500, 502, 503, 504):
                raise _SaleError("pending", f"BAIYING_NETWORK_ERROR：百应带货内容返回 HTTP {response.status}",
                                 transient=True)
            raise _SaleError(kind, f"百应带货内容返回 HTTP {response.status}")
        try:
            payload = response.json()
        except (ValueError, RuntimeError) as error:
            raise _SaleError("pending", "百应详情响应不是有效 JSON") from error
        if self.page.url != original_url:
            raise _SaleError("pending", "带货内容响应期间页面发生跳转")
        return _sale_data(payload, self.product_id, self.commodity_id)

    def read(
        self, button: Locator, *, current_detail: dict | None = None,
        diagnostics: PromotionVideoDiagnostics | None = None,
    ) -> dict | None:
        page = self.page
        original_url = page.url
        _check_detail_url(original_url, self.product_id, self.commodity_id)
        first = self.number == 0
        empty_label = page.get_by_text("暂无带货内容", exact=True).first
        was_empty = first and empty_label.is_visible()
        empty_payload = False
        check_only = current_detail is not None
        identity_confirmed = check_only and str(current_detail.get("product_id")) == self.product_id
        last_network_error: _SaleError | None = None
        deadline = None
        # 导航已知网络异常时，先用现有时间等同页回包；身份未核实前不额外点击。
        while first:
            while self.responses:
                _, response = self.responses.pop(0)
                try:
                    data = self._response_data(response, original_url)
                except _SaleError as error:
                    if not error.transient:
                        raise
                    last_network_error = error
                    continue
                identity_confirmed |= str(data.get("product_id")) == self.product_id
            if failure := self.transport_failures.get(0):
                last_network_error = last_network_error or _SaleError(
                    "pending", f"BAIYING_NETWORK_ERROR：商品详情请求失败（{failure}）", transient=True)
            if identity_confirmed or last_network_error is None:
                break
            if deadline is None:
                deadline = time.monotonic() + (8 if check_only else 20)
            if page.url != original_url or time.monotonic() >= deadline:
                raise last_network_error
            page.wait_for_timeout(150)
        last_network_error = None
        if diagnostics and first:
            diagnostics.click_started = True
            diagnostics.step("click_content_tab")
        self.number += 1
        button.click(timeout=5_000 if check_only else 10_000)
        if diagnostics and first:
            diagnostics.step("wait_sale_response")
        if deadline is None:
            deadline = time.monotonic() + (8 if check_only else 20)
        while time.monotonic() < deadline:
            if page.url != original_url:
                raise _SaleError("pending", "带货内容核验期间页面发生跳转")
            confirmed_data = None
            while self.responses:
                number, response = self.responses.pop(0)
                if number != self.number and not (first and number == 0):
                    continue
                try:
                    data = self._response_data(response, original_url)
                except _SaleError as error:
                    if not error.transient:
                        raise
                    if number == self.number:
                        last_network_error = error
                        if confirmed_data is not None and not confirmed_data["model"]["sale_content_data"].get("content_list"):
                            confirmed_data = None
                    continue
                matched = str(data.get("product_id")) == self.product_id
                identity_confirmed |= matched
                if number == 0:
                    continue
                model = data.get("model")
                if isinstance(model, dict) and "sale_content_data" in model:
                    if not matched or not isinstance(model["sale_content_data"], dict):
                        raise _SaleError("pending", "带货内容缺少匹配的商品 ID 或有效列表")
                    if first and model["sale_content_data"].get("content_list") == []:
                        _check_empty_prompt(page)
                    confirmed_data = data
                if first and model in (None, {}):
                    empty_payload = True
            if confirmed_data is not None:
                return confirmed_data
            if (empty_payload and last_network_error is None and self.number not in self.transport_failures
                    and identity_confirmed and not was_empty and empty_label.is_visible()):
                _check_empty_prompt(page)
                if page.url != original_url:
                    raise _SaleError("pending", "带货内容空页身份变化")
                return None
            page.wait_for_timeout(150)
        if last_network_error is not None:
            raise last_network_error
        if failure := self.transport_failures.get(self.number):
            raise _SaleError("pending", f"BAIYING_NETWORK_ERROR：百应带货内容请求失败（{failure}）",
                             transient=True)
        raise PlaywrightTimeoutError("百应未返回与目标商品 ID 精确匹配的带货内容响应")


def check_first_sale_video(page: Page, product_id: str, commodity_id: str, detail: dict) -> tuple[str, str]:
    """在刚核过身份的商品页检查首页。只返回判定和安全文案，不跨进程传递视频链接。"""
    pending = ("pending", "带货内容暂未核实，未加车，留待本账号补试")
    empty = ("empty", "百应明确显示暂无带货内容，跳过并补选")
    passed = ("passed", "已核实同商品带货视频，允许加车")
    try:
        _check_detail_url(page.url, product_id, commodity_id)
        data = _sale_data(detail, product_id, commodity_id)
        model = data.get("model")
        # 上游也能从详情的嵌套商品节点验明身份。缺顶层 ID 时，只接受点击后的精确列表。
        if str(data.get("product_id")) == product_id and isinstance(model, dict) and "sale_content_data" in model:
            if not isinstance(model["sale_content_data"], dict):
                return pending
            videos, _, _ = _parse_sale_data(data, product_id)
            if videos:
                return passed
        tab = page.get_by_text("带货内容", exact=True)
        tab.wait_for(state="visible", timeout=8_000)
        reader = _SaleReader(page, product_id, commodity_id)
        try:
            data = reader.read(tab, current_detail=data)
        finally:
            reader.close()
        if data is None:
            return empty
        videos, total, rows = _parse_sale_data(data, product_id)
        if videos:
            return passed
        if not rows and total == 0:
            return empty
        if rows and total == rows and all(
            isinstance(row, dict) and row.get("content_type") in ("image", "article")
            for row in data["model"]["sale_content_data"]["content_list"]
        ):
            return "empty", "带货内容仅有图文，跳过并补选"
        return pending
    except _SaleError as error:
        return error.kind, f"{error}，未加车"
    except PlaywrightTimeoutError:
        return pending


def background_page(browser, context):
    """沿用账号 Chrome/CDP，在后台新建专用页，不切换用户当前标签。"""
    cdp = browser.new_browser_cdp_session()
    target_id = ""
    try:
        with context.expect_page(timeout=10_000) as opened:
            result = cdp.send("Target.createTarget", {
                "url": "about:blank", "background": True, "focus": False,
            })
            target_id = str(result.get("targetId") or "")
        return opened.value
    except Exception:
        if target_id:
            try:
                cdp.send("Target.closeTarget", {"targetId": target_id})
            except Exception:
                pass
        raise
    finally:
        try:
            cdp.detach()
        except Exception:
            pass


class ProductSearchUnavailable(RuntimeError):
    """当前商品的常规搜索未完成。"""


class SelectionSquareContextMissing(ProductSearchUnavailable):
    """已进入选品广场，但尚未生成完整的会话导航参数。"""


def _open_selection_square_by_platform_navigation(page: Page) -> Page:
    """从百应工作台点击平台导航，进入带当前页面上下文参数的选品广场。"""
    target = urlparse(SELECTION_SQUARE_ROUTE)
    required_params = ("btm_ppre", "btm_pre", "btm_show_id", "universal_page_params_id")
    popups: list[Page] = []
    selected_page = None
    missing_params: list[str] = []

    def is_selection_square(url: str) -> bool:
        current = urlparse(url)
        return current.scheme == target.scheme and current.hostname == target.hostname and current.path.rstrip("/") == target.path

    def visible_exact_text(text: str) -> list[Locator]:
        if page.is_closed():
            return []
        locator = page.get_by_text(text, exact=True)
        matches = []
        for index in range(min(locator.count(), 20)):
            item = locator.nth(index)
            try:
                if item.is_visible():
                    matches.append(item)
            except PlaywrightError:
                continue
        return matches

    def wait_for_navigation(wait_ms: int, menu: str = "") -> tuple[Page | None, list[Locator]]:
        nonlocal missing_params
        deadline = time.monotonic() + wait_ms / 1000
        while True:
            live_pages = [candidate for candidate in (page, *popups) if not candidate.is_closed()]
            landing_in_progress = False
            for candidate in live_pages:
                if not is_selection_square(candidate.url):
                    continue
                landing_in_progress = True
                params = parse_qs(urlparse(candidate.url).query)
                missing_params = [key for key in required_params if not params.get(key)]
                if not missing_params:
                    return candidate, []
            if menu and not landing_in_progress and not any(not popup.is_closed() for popup in popups):
                matches = visible_exact_text(menu)
                if matches:
                    return None, matches
            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if not live_pages or remaining_ms <= 0:
                return None, []
            try:
                live_pages[0].wait_for_timeout(min(150, remaining_ms))
            except PlaywrightError:
                if not live_pages[0].is_closed():
                    raise

    def navigation_items(text: str, *, unique: bool = False) -> list[Locator]:
        for role in ("link", "button", "menuitem", "tab"):
            locator = page.get_by_role(role, name=text, exact=True)
            matches = []
            for index in range(min(locator.count(), 20)):
                item = locator.nth(index)
                try:
                    if item.is_visible():
                        matches.append(item)
                except PlaywrightError:
                    continue
            if matches and (not unique or len(matches) == 1):
                return matches
        return visible_exact_text(text)

    def on_popup(popup: Page) -> None:
        popups.append(popup)

    page.on("popup", on_popup)
    try:
        response = page.goto(WORKBENCH_ROUTE, wait_until="commit", timeout=20_000)
        status = getattr(response, "status", None) if response is not None else None
        if status in {401, 403}:
            raise RuntimeError(f"百应工作台返回 HTTP {status}，请先确认该账号已登录且有选品权限")
        if status == 429:
            raise RuntimeError("百应工作台返回 HTTP 429，已停止本轮查询")

        selected_page, selection_items = wait_for_navigation(12_000, "选品")
        if selected_page is not None:
            return selected_page
        if not selection_items:
            raise RuntimeError("百应工作台未显示「选品」导航，未执行商品搜索")
        selection_items = navigation_items("选品", unique=True)
        if len(selection_items) != 1:
            raise RuntimeError("百应工作台导航项「选品」不唯一，未继续商品搜索")
        try:
            selection_items[0].click(timeout=10_000, no_wait_after=True)
        except PlaywrightError:
            selected_page, _ = wait_for_navigation(1_500)
            if selected_page is not None:
                return selected_page
            if not missing_params:
                raise

        # 顶部「选品」本身可能已打开广场，先确认落地再考虑子菜单。
        selected_page, _ = wait_for_navigation(1_500)
        if selected_page is not None:
            return selected_page
        selected_page, square_items = wait_for_navigation(12_000, "选品广场")
        if selected_page is not None:
            return selected_page
        if not square_items and not missing_params and not popups:
            selected_page, center_items = wait_for_navigation(2_000, "选品中心")
            if selected_page is not None:
                return selected_page
            if len(center_items) == 1:
                center_items[0].click(timeout=10_000, no_wait_after=True)
                selected_page, square_items = wait_for_navigation(12_000, "选品广场")
                if selected_page is not None:
                    return selected_page

        if square_items:
            for item in navigation_items("选品广场") or square_items:
                selected_page, _ = wait_for_navigation(0)
                if selected_page is not None:
                    return selected_page
                if missing_params or any(not popup.is_closed() for popup in popups):
                    selected_page, _ = wait_for_navigation(15_000)
                    if selected_page is not None:
                        return selected_page
                    break
                try:
                    item.click(timeout=10_000, no_wait_after=True)
                except PlaywrightError:
                    selected_page, _ = wait_for_navigation(1_500)
                else:
                    selected_page, _ = wait_for_navigation(15_000)
                if selected_page is not None:
                    return selected_page
                if missing_params or any(not popup.is_closed() for popup in popups):
                    break
        selected_page, _ = wait_for_navigation(0)
        if selected_page is not None:
            return selected_page
        landing_page = next((item for item in (page, *popups)
                             if not item.is_closed() and is_selection_square(item.url)), None)
        if landing_page is not None:
            params = parse_qs(urlparse(landing_page.url).query)
            missing_params = [key for key in required_params if not params.get(key)]
            if not missing_params:
                selected_page = landing_page
                return selected_page
            reason = "百应导航已进入选品广场，但页面上下文参数缺失：" + ", ".join(missing_params)
            issue = _search_unavailable(landing_page, reason)
            if isinstance(issue, ProductSearchUnavailable):
                raise SelectionSquareContextMissing(reason)
            raise issue
        raise RuntimeError("百应导航未确认进入带页面上下文参数的选品广场，未继续商品搜索")
    finally:
        try:
            page.remove_listener("popup", on_popup)
        except PlaywrightError:
            pass
        for popup in popups:
            try:
                if popup is not selected_page and not popup.is_closed():
                    popup.close()
            except PlaywrightError:
                pass


def _search_unavailable(page: Page, reason: str) -> RuntimeError:
    current = urlparse(page.url)
    target = urlparse(SELECTION_SQUARE_ROUTE)
    if current.scheme != target.scheme or current.hostname != target.hostname or current.path.rstrip("/") != target.path:
        return RuntimeError("百应搜索页已跳转，无法确认当前账号登录或选品权限")
    if (page.locator('iframe[src*="captcha"], iframe[src*="verify"]').filter(visible=True).count()
            or page.get_by_text(re.compile(r"环境存在风险|安全验证|滑动验证|人机验证|验证码"))
            .filter(visible=True).count()):
        return RuntimeError("百应页面要求安全验证或提示环境风险，已暂停采集")
    if page.get_by_text(re.compile(r"请求频繁|访问频繁|操作频繁|频控|限流")).filter(visible=True).count():
        return RuntimeError("百应页面提示频控，已暂停采集")
    if (page.locator('input[type="password"]').filter(visible=True).count()
            or page.get_by_text(re.compile(r"请先登录|登录态已失效|登录后继续|无访问权限|权限不足|当前账号无权"))
            .filter(visible=True).count()):
        return RuntimeError("百应页面要求登录或账号权限不足，已停止查询")
    return ProductSearchUnavailable(reason)


def find_commodity_by_product_search(workbench_page: Page, product_id: str) -> str:
    """用账号自己的选品广场搜索；推广 ID 必须来自精确商品 ID 的平台行。"""
    page = workbench_page
    observations: list[str] = []
    try:
        try:
            page = _open_selection_square_by_platform_navigation(workbench_page)
        except SelectionSquareContextMissing:
            # 上一次只导航了页面，尚未发出商品搜索请求。沿用原工作标签，从百应菜单重进一次。
            try:
                page = _open_selection_square_by_platform_navigation(workbench_page)
            except SelectionSquareContextMissing as error:
                raise ProductSearchUnavailable(f"{error}；已从工作台重新进入一次") from error
        current = urlparse(page.url)
        target = urlparse(SELECTION_SQUARE_ROUTE)
        if current.hostname != target.hostname or current.path.rstrip("/") != target.path.rstrip("/"):
            raise RuntimeError("该账号百应选品广场未正常打开，请检查登录状态或页面权限")
        search_field = page.locator(SEARCH_INPUT_SELECTOR)
        try:
            search_field.first.wait_for(state="visible", timeout=15_000)
        except PlaywrightTimeoutError as error:
            final_page = urlparse(page.url)
            if final_page.hostname != target.hostname or final_page.path.rstrip("/") != target.path.rstrip("/"):
                raise RuntimeError(
                    f"该账号百应选品广场跳转至 {final_page.hostname or '未知域名'}"
                    f"{final_page.path[:120]}；请先确认专属浏览器的百应登录和选品权限"
                ) from error
            raise _search_unavailable(page, "该账号百应搜索框未出现，请检查登录状态或选品广场权限") from error
        if search_field.count() != 1:
            raise _search_unavailable(page, "百应选品广场搜索框不唯一，无法安全按商品 ID 检索")
        search_button = page.get_by_text("搜 索", exact=True).first
        if search_button.count() == 0:
            search_button = page.get_by_text("搜索", exact=True).first
        if search_button.count() == 0:
            raise _search_unavailable(page, "百应选品广场未找到搜索按钮")

        # 平台可能接受纯商品 ID 或商品链接；两种输入都必须回读精确 product_id。
        search_terms = (product_id, f"https://haohuo.jinritemai.com/views/product/item2?id={product_id}")
        for index, term in enumerate(search_terms, start=1):
            results: list[dict] = []
            last_response_at = [0.0]

            def on_response(response) -> None:
                parsed = urlparse(str(getattr(response, "url", "")))
                if parsed.hostname != "buyin.jinritemai.com" or "material_list" not in parsed.path:
                    return
                try:
                    http_status = response.status
                    try:
                        payload = response.json()
                    except ValueError:
                        if http_status != 429:
                            raise
                        payload = {}
                    if not isinstance(payload, dict):
                        if http_status != 429:
                            return
                        payload = {}
                    code = payload.get("code")
                    if str(code) == "11001" or http_status == 429:
                        prompt = next((
                            " ".join(payload[key].split()) for key in ("message", "msg", "status_msg")
                            if isinstance(payload.get(key), str) and payload[key].strip()
                        ), "")
                        prompt = re.sub(r"https?://\S+", "[链接]", prompt, flags=re.I)
                        prompt = re.sub(
                            r"\b(?:access[_-]?token|cookie|authorization|app[_-]?secret|signature)\s*[:=]\s*[^，。；,;\s]+",
                            "[已脱敏]", prompt, flags=re.I,
                        )[:180]
                        retry_after = str(response.headers.get("retry-after") or "").strip()
                        frequency_limited = bool(
                            http_status == 429 or retry_after or
                            re.search(r"请求频繁|访问频繁|操作频繁|频控|限流|频率过高|too many requests", prompt, re.I)
                        )
                        results.append({
                            "searchBlock": True, "httpStatus": http_status,
                            "code": str(code) if str(code) == "11001" else "",
                            "frequencyLimited": frequency_limited, "prompt": prompt,
                        })
                        last_response_at[0] = time.monotonic()
                        return
                    if code not in (None, 0, "0") or response.status != 200:
                        results.append({"failed": True})
                        last_response_at[0] = time.monotonic()
                        return
                    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
                    raw_rows = data.get("summary_promotions")
                    rows = raw_rows if isinstance(raw_rows, list) else []
                    matches = [row for row in rows if isinstance(row, dict) and str(row.get("product_id") or "").strip() == product_id]
                    results.append({
                        "formatKnown": isinstance(raw_rows, list),
                        "rowCount": len(rows),
                        "exactIds": sorted({
                            valid_id(row.get("promotion_id") or row.get("commodity_id"))
                            for row in matches
                        } - {""}),
                        "exactRows": len(matches),
                    })
                    last_response_at[0] = time.monotonic()
                except Exception:
                    results.append({"failed": True})
                    last_response_at[0] = time.monotonic()

            page.on("response", on_response)
            click_timeout = None
            try:
                search_field.fill(term, timeout=5_000)
                if search_field.input_value(timeout=2_000).strip() != term:
                    raise _search_unavailable(page, "百应搜索框未保留输入的商品 ID 或商品链接")
                try:
                    search_button.click(timeout=8_000, no_wait_after=True)
                except PlaywrightTimeoutError as error:
                    click_timeout = error
                else:
                    started = time.monotonic()
                    deadline = started + 15
                    while time.monotonic() < deadline:
                        page.wait_for_timeout(250)
                        now = time.monotonic()
                        if results and now - started >= 2 and now - last_response_at[0] >= 1:
                            break
            finally:
                try:
                    page.remove_listener("response", on_response)
                except PlaywrightError:
                    pass
            blockers = [result for result in results if result.get("searchBlock")]
            if blockers:
                blocked = next((result for result in blockers if result["frequencyLimited"]), blockers[0])
                reason = "；平台明确提示频控" if blocked["frequencyLimited"] else ""
                original = f"；平台提示：{blocked['prompt']}" if blocked["prompt"] else "；平台未提供提示"
                raise RuntimeError(
                    f"百应商品搜索返回 {blocked['code'] or blocked['httpStatus']}（HTTP "
                    f"{blocked['httpStatus']}）{reason}{original}"
                )
            if click_timeout is not None:
                raise _search_unavailable(page, "百应商品搜索按钮未能点击，未发起下一种搜索") from click_timeout
            if not results:
                raise _search_unavailable(page, "百应商品搜索未收到列表响应；当前请求结果不明，未继续发起另一种搜索")
            if all(result.get("failed") for result in results):
                raise RuntimeError("百应商品搜索返回异常，未继续发起另一种搜索")
            if not any(result.get("formatKnown") for result in results):
                raise _search_unavailable(page, "百应商品列表响应格式变化，无法核验商品 ID 和推广 ID")
            exact_ids = {commodity_id for result in results for commodity_id in result.get("exactIds", [])}
            if len(exact_ids) > 1:
                raise RuntimeError("同一商品 ID 对应多个百应推广 ID，无法唯一核验，已停止下载")
            if exact_ids:
                return next(iter(exact_ids))
            matched_rows = sum(int(result.get("exactRows") or 0) for result in results)
            observations.append(
                f"第 {index} 种搜索输入：" + (
                    "精确商品行没有推广 ID" if matched_rows else
                    "列表没有精确商品 ID" if results else "没有收到商品列表响应"
                )
            )
        raise _search_unavailable(page, "该账号未找到可核验的百应推广 ID；" + "；".join(observations))
    finally:
        try:
            if page is not workbench_page and not page.is_closed():
                page.close()
        except PlaywrightError:
            pass


class PromotionVideoDiagnostics:
    def __init__(self, product_id: str) -> None:
        self.product_id = product_id
        self.started = time.monotonic()
        self.stage = "query_start"
        self.click_started = False
        self.requests = {}
        self.after_click = set()
        self.received = set()
        self.finished = set()
        self.responses = []

    def event(self, stage: str, **fields) -> None:
        print(json.dumps({
            "type": "product_video_diagnostic",
            "data": {"stage": stage, "elapsedMs": int((time.monotonic() - self.started) * 1000), **fields},
        }, ensure_ascii=False), flush=True)

    def step(self, stage: str, **fields) -> None:
        self.stage = stage
        self.event(stage, **fields)

    def watch(self, page) -> None:
        page.on("request", self.request)
        page.on("response", self.response)
        page.on("requestfinished", self.request_finished)
        page.on("requestfailed", self.request_failed)

    def request(self, request) -> None:
        parsed = urlparse(request.url)
        if (parsed.hostname != "buyin.jinritemai.com"
                or parsed.path != "/pc/selection/decision/pack_detail" or request.method == "HEAD"):
            return
        if self.click_started:
            self.after_click.add(request)
        if len(self.requests) >= 24:
            return
        index = len(self.requests) + 1
        self.requests[request] = index
        self.event("detail_request", requestIndex=index, during=self.stage, afterClickStarted=self.click_started)

    def response(self, response) -> None:
        request = response.request
        if request in self.after_click:
            self.received.add(request)
        index = self.requests.get(request)
        if index is not None:
            self.responses.append((index, response))
            self.event("detail_response", requestIndex=index, during=self.stage, httpStatus=response.status)

    def request_finished(self, request) -> None:
        if request in self.requests:
            self.finished.add(request)

    def request_failed(self, request) -> None:
        index = self.requests.get(request)
        if index is not None:
            self.event("detail_request_failed", requestIndex=index, during=self.stage)

    def response_timeout(self) -> tuple[str, str]:
        if not self.after_click:
            return "no_request", "点击「带货内容」后未观察到百应详情接口请求"
        if not self.received:
            return "no_response", "已点击「带货内容」，百应详情接口未返回响应"
        return "no_matching_list", "已点击「带货内容」，百应未返回与目标商品 ID 精确匹配的带货内容响应"

    def summarize_responses(self) -> None:
        # 只读取已完成的请求，以免诊断改变原有超时。
        for index, response in self.responses:
            if response.request not in self.finished:
                continue
            try:
                payload = response.json()
            except (ValueError, RuntimeError, PlaywrightError):
                self.event("detail_payload", requestIndex=index, jsonReadable=False)
                continue
            data = payload.get("data") if isinstance(payload, dict) else None
            model = data.get("model") if isinstance(data, dict) else None
            sale = model.get("sale_content_data") if isinstance(model, dict) else None
            items = sale.get("content_list") if isinstance(sale, dict) else None
            code = payload.get("code", payload.get("status_code", payload.get("statusCode"))) if isinstance(payload, dict) else None
            if isinstance(code, (int, str)) and re.fullmatch(r"-?\d{1,12}", str(code)):
                code = int(code)
            else:
                code = None
            observed = data.get("product_id") if isinstance(data, dict) else None
            self.event(
                "detail_payload", requestIndex=index, jsonReadable=True, businessCode=code,
                productMatched=observed is not None and str(observed) == self.product_id,
                hasSaleContent=isinstance(sale, dict), hasContentList=isinstance(items, list),
                contentCount=len(items) if isinstance(items, list) else None,
            )


def discover(
    profile_path: str, product_id: str, commodity_id: str | None, limit: int,
    diagnostics: PromotionVideoDiagnostics | None = None,
    *, fallback_hint: Callable[[], tuple[str, str]] | None = None,
) -> dict:
    if diagnostics:
        diagnostics.step("browser_connect")
    active = _active_profile_browser(profile_path)
    if active is None:
        raise RuntimeError("该账号专属 Chrome 未开启或连接已失效，请从账号管理打开该账号的百应浏览器后重试")

    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.connect_over_cdp(active[1], timeout=15_000)
        except PlaywrightError as error:
            raise RuntimeError("该账号专属 Chrome 连接失败，请从账号管理重新打开该账号的百应浏览器后重试") from error
        temporary_page = None
        reader = None
        detail_source = ""
        try:
            if not browser.contexts:
                raise RuntimeError("账号浏览器没有可用的登录会话")
            context = browser.contexts[0]
            open_page = next(
                (
                    candidate for candidate in context.pages
                    if candidate.url.startswith(DETAIL_ROUTE + "?")
                    and parse_qs(urlparse(candidate.url).query).get("product_id") == [product_id]
                ),
                None,
            )
            if open_page is not None:
                page_params = parse_qs(urlparse(open_page.url).query)
                page_commodity = (page_params.get("commodity_id") or page_params.get("id") or [""])[0]
                if re.fullmatch(r"\d{8,20}", page_commodity):
                    commodity_id = page_commodity
            if not commodity_id and fallback_hint is not None:
                product_hint, source = fallback_hint()
                if saved_commodity_id := valid_id(product_hint):
                    commodity_id = saved_commodity_id
                    detail_source = source
                    if diagnostics:
                        diagnostics.event("product_detail_direct", source=detail_source)
            page = background_page(browser, context)
            temporary_page = page
            if not commodity_id:
                if diagnostics:
                    diagnostics.step("find_promotion_id")
                commodity_id = find_commodity_by_product_search(page, product_id)
            if diagnostics:
                diagnostics.step("open_detail", commodityId=commodity_id)
            if diagnostics:
                diagnostics.watch(page)
            target_url = detail_url(product_id, commodity_id)
            reader = _SaleReader(page, product_id, commodity_id)
            detail_response = page.goto(target_url, wait_until="commit", timeout=20_000)
            final_page = urlparse(page.url)
            if diagnostics:
                diagnostics.event(
                    "detail_opened", httpStatus=detail_response.status if detail_response is not None else None,
                    detailPage=final_page.hostname == "buyin.jinritemai.com" and final_page.path == urlparse(DETAIL_ROUTE).path,
                    productMatched=parse_qs(final_page.query).get("product_id") == [product_id],
                )
            if final_page.hostname != "buyin.jinritemai.com" or final_page.path != urlparse(DETAIL_ROUTE).path:
                raise RuntimeError("该账号百应登录态已失效；请在该账号专属浏览器登录百应后重试")
            if detail_response is not None and detail_response.status in (401, 403, 429):
                raise RuntimeError(f"百应详情页返回 HTTP {detail_response.status}，已停止查询")
            if diagnostics:
                diagnostics.step("wait_content_tab")
            tab = page.get_by_text("带货内容", exact=True)
            try:
                tab.wait_for(state="visible", timeout=20_000)
            except PlaywrightTimeoutError as error:
                if urlparse(page.url).hostname != "buyin.jinritemai.com":
                    raise RuntimeError("该账号百应登录态已失效；请在该账号专属浏览器登录百应后重试") from error
                raise RuntimeError("百应商品页没有出现‘带货内容’入口，请检查商品权限或页面变化") from error
            try:
                data = reader.read(tab, diagnostics=diagnostics)
            except PlaywrightTimeoutError as error:
                if diagnostics:
                    if diagnostics.stage == "wait_sale_response":
                        reason, message = diagnostics.response_timeout()
                    else:
                        blocked = "intercepts pointer events" in str(error)
                        reason = "click_obstructed" if blocked else "click_timeout"
                        message = "「带货内容」被其他元素遮挡" if blocked else "点击「带货内容」超时"
                    diagnostics.event("content_timeout", failedStage=diagnostics.stage, reason=reason)
                    raise RuntimeError(message) from error
                raise RuntimeError("百应未返回与目标商品 ID 精确匹配的带货内容响应") from error
            if diagnostics:
                diagnostics.step("parse_sale_list")
            if data is None:
                first_page, total, rows_read = [], 0, 0
                if diagnostics:
                    diagnostics.event("sale_empty_confirmed", page=1)
            else:
                first_page, total, rows_read = _parse_sale_data(data, product_id)
                if not rows_read and total != 0:
                    raise RuntimeError("百应带货内容列表为空但总数未确认，无法判定无作品")
            if diagnostics:
                diagnostics.event("sale_list_confirmed", videoCount=len(first_page), available=total, page=1)
            videos: list[dict] = []
            seen_ids: set[str] = set()
            seen_sources: set[str] = set()

            def add_unique(page_videos: list[dict]) -> None:
                for video in page_videos:
                    # 百应可能给同一视频源分配多个 content_id；仅按 ID 去重会把
                    # 字节相同的文件下载和上传多次，千川最终仍归并成一个素材 ID。
                    source = urlparse(video["url"]).path
                    if video["videoId"] in seen_ids or source in seen_sources:
                        continue
                    videos.append(video)
                    seen_ids.add(video["videoId"])
                    seen_sources.add(source)

            add_unique(first_page)
            page_number = 1
            pagination_issue = ""
            while len(videos) < limit and (total is None or rows_read < total):
                next_page = page_number + 1
                try:
                    button = page.locator(f"li.aurora-pagination-item-{next_page}")
                    if button.count() == 0:
                        pagination_issue = (f"百应第 {next_page} 页入口未找到，候选尚未查完" if total is not None
                                            else "百应未返回可靠的候选总数，无法确认已查完")
                        break
                    if diagnostics:
                        diagnostics.step("read_sale_list_page", page=next_page)
                    data = reader.read(button)
                    page_videos, page_total, row_count = _parse_sale_data(data, product_id)
                except _SaleError as error:
                    if error.stop:
                        raise
                    pagination_issue = f"百应第 {next_page} 页未核实（{error}），已保留前面页的结果"
                    break
                except (PlaywrightError, RuntimeError):
                    pagination_issue = f"百应第 {next_page} 页未返回可核验的候选，已保留前面页的结果"
                    break
                if diagnostics:
                    diagnostics.event("sale_list_confirmed", videoCount=len(page_videos), page=next_page)
                if row_count == 0:
                    pagination_issue = f"百应第 {next_page} 页返回空列表，候选尚未查完"
                    break
                add_unique(page_videos)
                rows_read += row_count
                page_number = next_page
                if total is None:
                    total = page_total
                elif page_total is not None and page_total != total:
                    pagination_issue = "百应翻页前后返回的候选总数不同，无法确认已查完"
                    break
            if not pagination_issue:
                if total is None or rows_read > total:
                    pagination_issue = "百应候选总数无法核实，无法确认已查完"
                elif rows_read < total or len(videos) > limit:
                    pagination_issue = f"已达到本轮 {limit} 条候选读取上限，仍有候选未处理"
            if diagnostics and pagination_issue:
                diagnostics.event("sale_pagination_incomplete", reason=pagination_issue, page=page_number)
            return {
                "ok": True,
                "productId": product_id,
                "commodityId": commodity_id,
                "available": max(total or 0, len(videos)),
                "limit": limit,
                "videos": videos[:limit],
                "sourceExhausted": not pagination_issue,
                "paginationIssue": pagination_issue,
                **({"detailSource": detail_source} if detail_source else {}),
            }
        except RuntimeError as error:
            if detail_source:
                raise RuntimeError(f"用已存推广 ID 直达商品详情后：{error}") from error
            raise
        finally:
            try:
                if reader is not None:
                    reader.close()
                if diagnostics and temporary_page is not None and not temporary_page.is_closed():
                    diagnostics.summarize_responses()
            finally:
                _close_discovery_pages(browser, temporary_page)


def _close_discovery_pages(browser, temporary_page) -> None:
    try:
        if temporary_page is not None and not temporary_page.is_closed():
            temporary_page.close()
    except PlaywrightError:
        pass
    try:
        browser.close()
    except PlaywrightError:
        pass


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=DEFAULT_DB_PATH)
    parser.add_argument("--account-id", type=int)
    parser.add_argument("--resolve-account", action="store_true")
    parser.add_argument("--find-open-product", action="store_true")
    parser.add_argument("--set-quota", type=int)
    parser.add_argument("--get-quota", action="store_true")
    parser.add_argument("--existing-videos", action="store_true")
    parser.add_argument("--product-id")
    parser.add_argument("--commodity-id")
    parser.add_argument("--collector-account-id", type=int)
    parser.add_argument("--fallback-commodity-id")
    parser.add_argument("--profile-path")
    parser.add_argument("--candidate-limit", type=int)
    parser.add_argument("--diagnostics", action="store_true")
    args = parser.parse_args()
    diagnostics = None
    try:
        if args.resolve_account or args.find_open_product:
            if not valid_id(args.product_id):
                raise ValueError("商品 ID 必须是 8–20 位数字")
            if args.resolve_account:
                return output(resolve_account(args.db, args.product_id))
            if not args.profile_path:
                raise ValueError("缺少账号专属浏览器路径")
            return output(find_open_product(args.profile_path, args.product_id))
        if args.account_id is None or args.account_id < 1:
            raise ValueError("账号 ID 无效")
        if args.existing_videos:
            if not valid_id(args.product_id):
                raise ValueError("商品 ID 必须是 8–20 位数字")
            return output(existing_video_ids(args.db, args.account_id, args.product_id))
        if args.set_quota is not None:
            return output({"ok": True, "quota": set_quota(args.db, args.account_id, args.set_quota)})
        quota = get_quota(args.db, args.account_id)
        if args.get_quota:
            return output({"ok": True, "quota": quota})
        if not re.fullmatch(r"\d{8,20}", args.product_id or ""):
            raise ValueError("商品 ID 必须是 8–20 位数字")
        if args.commodity_id and not re.fullmatch(r"\d{8,20}", args.commodity_id):
            raise ValueError("百应推广 ID 格式无效")
        if args.collector_account_id is not None and args.collector_account_id < 1:
            raise ValueError("百应采集账号 ID 无效")
        owner_hint = valid_id(args.fallback_commodity_id)
        if args.fallback_commodity_id and (not args.collector_account_id or not owner_hint):
            raise ValueError("百应详情兜底缺少有效的采集账号或推广 ID")
        if not args.profile_path:
            raise ValueError("缺少账号专属浏览器路径")
        candidate_limit = args.candidate_limit if args.candidate_limit is not None else quota
        if not quota <= candidate_limit <= 500:
            raise ValueError("候选读取上限须在账号额度到 500 条之间")
        if args.diagnostics:
            diagnostics = PromotionVideoDiagnostics(args.product_id)
        def fallback_hint() -> tuple[str, str]:
            return _material_detail_hint(args.db, args.collector_account_id, args.product_id, owner_hint)

        return output(discover(args.profile_path, args.product_id, args.commodity_id, candidate_limit, diagnostics,
                               fallback_hint=fallback_hint if args.collector_account_id else None))
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        if diagnostics:
            diagnostics.event("query_failed", failedStage=diagnostics.stage, errorType=type(error).__name__)
        return output({"ok": False, "error": str(error)})
    except PlaywrightError as error:
        if diagnostics:
            diagnostics.event("query_failed", failedStage=diagnostics.stage, errorType=type(error).__name__)
        return output({"ok": False, "error": f"百应账号浏览器访问失败（{type(error).__name__}），请检查专属 Chrome 是否仍在运行"})


if __name__ == "__main__":
    sys.exit(main())
