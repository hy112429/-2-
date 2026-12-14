import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import baiying_promotion_videos as videos


PRODUCT = "3849106504963719300"
PROMOTION = "3849108429016793100"
OTHER_PROMOTION = "3849108429016793101"


def _wire_page(page):
    handlers = {}
    page.on.side_effect = handlers.__setitem__
    page.remove_listener.side_effect = lambda event, fn: handlers.pop(event)
    page.is_closed.return_value = False
    tab, empty = MagicMock(), MagicMock()
    empty.first.is_visible.return_value = False
    prompt = MagicMock()
    prompt.filter.return_value.first.is_visible.return_value = False
    page.get_by_text.side_effect = lambda text, **kwargs: (
        tab if text == "带货内容" else empty if text == "暂无带货内容" else prompt
    )

    def emit(payload, http=200):
        request = MagicMock(url="https://buyin.jinritemai.com/pc/selection/decision/pack_detail", method="GET")
        handlers["request"](request)
        handlers["response"](SimpleNamespace(status=http, request=request, json=lambda: payload))

    return tab, empty, handlers, emit


def _discover(page, *, diagnostics=None):
    browser = MagicMock(contexts=[SimpleNamespace(pages=[])])
    with patch.object(videos, "_active_profile_browser", return_value=("", "ws://browser")), \
            patch.object(videos, "sync_playwright") as launcher, \
            patch.object(videos, "background_page", return_value=page):
        launcher.return_value.__enter__.return_value.chromium.connect_over_cdp.return_value = browser
        return videos.discover("isolated", PRODUCT, PROMOTION, 10, diagnostics)


class FirstSaleVideoTests(unittest.TestCase):
    def setUp(self):
        self.page = MagicMock(url=videos.detail_url(PRODUCT, PROMOTION))
        self.tab, self.empty, self.handlers, self.emit = _wire_page(self.page)
        self.detail = {"code": 0, "data": {"product_id": PRODUCT, "model": {"product": {}}}}
        self.video = {"content_type": "video", "content_id": "1234567890",
                      "media_info": {"video_url": "https://example.invalid/video"}}

    def payload(self, rows, total=1):
        return {"code": 0, "data": {"product_id": PRODUCT, "model": {
            "sale_content_data": {"content_list": rows, "count": total}}}}

    def check(self, payload, *, http=200, clicked=True):
        self.tab.click.side_effect = lambda **kwargs: self.emit(payload, http)
        with patch.object(videos.time, "monotonic", side_effect=[0, 1, 10]):
            status, message = videos.check_first_sale_video(self.page, PRODUCT, PROMOTION,
                                                            self.detail if clicked else payload)
        self.assertNotIn("example.invalid", message)
        self.assertFalse(self.handlers)
        self.page.goto.assert_not_called()
        return status

    def test_reuse_current_detail_without_second_request(self):
        self.assertEqual(self.check(self.payload([self.video]), clicked=False), "passed")
        self.tab.click.assert_not_called()

    def test_nested_detail_still_requires_a_matching_sale_response(self):
        self.detail = {"code": 0, "data": {"model": {"product": {"product_id": PRODUCT}}}}
        self.assertEqual(self.check(self.payload([self.video])), "passed")
        self.empty.first.is_visible.side_effect = [False, True]
        self.assertEqual(self.check({"code": 0, "data": {"product_id": ""}}), "pending")

    def test_one_click_no_pagination(self):
        self.assertEqual(self.check(self.payload([self.video], 900)), "passed")
        self.tab.click.assert_called_once()
        self.page.locator.assert_not_called()

    def test_network_response_yields_to_success_on_the_same_click(self):
        def click(**kwargs):
            self.emit({"code": 11001, "msg": "当前网络不稳定，请稍后再试"})
            self.emit(self.payload([self.video]))

        self.tab.click.side_effect = click
        verdict, _ = videos.check_first_sale_video(self.page, PRODUCT, PROMOTION, self.detail)
        self.assertEqual(verdict, "passed")
        self.tab.click.assert_called_once()
        self.page.goto.assert_not_called()
        self.assertFalse(self.handlers)

    def test_network_response_does_not_override_rate_limit_or_start_a_second_click(self):
        def click(**kwargs):
            self.emit({"code": 11001, "msg": "当前网络不稳定，请稍后再试"})
            self.emit({"code": 11001, "msg": "当前网络不稳定且触发频控"})

        self.tab.click.side_effect = click
        verdict, _ = videos.check_first_sale_video(self.page, PRODUCT, PROMOTION, self.detail)
        self.assertEqual(verdict, "rate")
        self.tab.click.assert_called_once()

    def test_later_network_failure_does_not_leave_an_empty_verdict(self):
        def click(**kwargs):
            self.emit(self.payload([], 0))
            self.emit({"code": 11001, "msg": "当前网络不稳定，请稍后再试"})

        self.tab.click.side_effect = click
        with patch.object(videos.time, "monotonic", side_effect=[0, 1, 10]):
            verdict, reason = videos.check_first_sale_video(self.page, PRODUCT, PROMOTION, self.detail)
        self.assertEqual(verdict, "pending")
        self.assertIn("BAIYING_NETWORK_ERROR", reason)
        self.tab.click.assert_called_once()

    def test_later_rate_signal_in_same_read_precedes_success(self):
        def click(**kwargs):
            self.emit(self.payload([self.video]))
            self.emit({"code": 11001, "msg": "请求频繁"})

        self.tab.click.side_effect = click
        verdict, _ = videos.check_first_sale_video(self.page, PRODUCT, PROMOTION, self.detail)
        self.assertEqual(verdict, "rate")
        self.tab.click.assert_called_once()

    def test_exact_transport_failure_is_reported_after_the_existing_wait(self):
        def click(**kwargs):
            request = MagicMock(url="https://buyin.jinritemai.com/pc/selection/decision/pack_detail", method="GET",
                                failure="net::ERR_CONNECTION_RESET")
            self.handlers["request"](request)
            self.handlers["requestfailed"](request)

        self.tab.click.side_effect = click
        with patch.object(videos.time, "monotonic", side_effect=[0, 1, 10]):
            verdict, reason = videos.check_first_sale_video(self.page, PRODUCT, PROMOTION, self.detail)
        self.assertEqual(verdict, "pending")
        self.assertIn("ERR_CONNECTION_RESET", reason)
        self.tab.click.assert_called_once()
        self.assertFalse(self.handlers)

    def test_wrong_id_business_failure_or_unusable_link_never_pass(self):
        wrong = self.payload([self.video])
        wrong["data"]["product_id"] = "999999999999"
        self.assertEqual(self.check(wrong), "pending")
        self.assertEqual(self.check({**self.payload([self.video]), "code": 11001}), "pending")
        self.assertEqual(self.check(self.payload([{**self.video, "media_info": {}}])), "pending")
        self.assertEqual(self.check(self.payload([], 10)), "pending")
        self.assertEqual(self.check({"code": 0, "data": {}}), "pending")

    def test_empty_requires_matched_zero_or_new_explicit_empty_state(self):
        self.assertEqual(self.check(self.payload([], 0)), "empty")
        self.empty.first.is_visible.return_value = True
        self.assertEqual(self.check({"code": 0, "data": {}}), "pending")
        self.empty.first.is_visible.side_effect = [False, True]
        self.assertEqual(self.check({"code": 0, "data": {"product_id": ""}}), "empty")

    def test_offline_chrome_reuses_detail_and_reads_only_one_request_per_click(self):
        chrome = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
        if not chrome.is_file():
            self.skipTest("本机未安装隔离浏览器")
        html = """<meta charset="utf-8"><button onclick="loadSales()">带货内容</button><div id="out"></div>
        <script>async function loadSales() {
            const r = await fetch('/pc/selection/decision/pack_detail');
            const data = (await r.json()).data;
            if (!data.model) document.getElementById('out').textContent = '暂无带货内容';
        }</script>"""
        with videos.sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=str(chrome), headless=True)
            try:
                for payload, expected in [(self.payload([self.video], 134), "passed"),
                                          ({"code": 0, "data": {"product_id": ""}}, "empty"),
                                          ({**self.payload([self.video]), "code": 11001}, "pending")]:
                    page = browser.new_page(service_workers="block")
                    requests = []
                    def route_request(route):
                        if route.request.resource_type == "document":
                            requests.append("document")
                            route.fulfill(content_type="text/html", body=html)
                        elif route.request.url.endswith("/pc/selection/decision/pack_detail"):
                            requests.append("sale")
                            route.fulfill(json=payload)
                        else:
                            route.abort()
                    page.route("**/*", route_request)
                    page.goto(videos.detail_url(PRODUCT, PROMOTION))
                    verdict, _ = videos.check_first_sale_video(page, PRODUCT, PROMOTION, self.detail)
                    self.assertEqual(verdict, expected)
                    self.assertEqual(requests, ["document", "sale"])
                    self.assertEqual(len(page.context.pages), 1)
                    page.close()
            finally:
                browser.close()

    def test_login_permission_captcha_and_rate_are_distinct(self):
        for http, verdict in [(401, "login"), (403, "permission"), (429, "rate")]:
            self.assertEqual(self.check({}, http=http), verdict)
        self.assertEqual(self.check({"code": 11001, "msg": "请求频繁"}), "rate")
        self.assertEqual(self.check({"code": 1, "msg": "安全验证"}), "captcha")

    def test_download_detail_restriction_stops_before_click(self):
        self.page.goto.side_effect = lambda *a, **kw: self.emit(self.detail, 429)
        with self.assertRaisesRegex(RuntimeError, "HTTP 429"):
            _discover(self.page)
        self.tab.click.assert_not_called()
        self.assertFalse(self.handlers)

    def test_visible_network_error_overrides_an_empty_page(self):
        prompt = self.page.get_by_text("模拟错误").filter(visible=True).first
        prompt.is_visible.return_value = True
        prompt.inner_text.return_value = "当前网络不稳定，请稍后再试"
        self.page.goto.side_effect = lambda *a, **kw: self.emit(self.detail)
        self.empty.first.is_visible.side_effect = [False, True]
        self.tab.click.side_effect = lambda **kw: self.emit({"code": 0, "data": {"product_id": ""}})
        with self.assertRaisesRegex(RuntimeError, "网络异常"):
            _discover(self.page)
        self.assertFalse(self.handlers)

    def test_download_empty_requires_current_identity_and_new_empty_state(self):
        for matched, old, new, expected in (
            (True, False, True, True), (False, False, True, False),
            (True, True, True, False), (True, False, False, False),
        ):
            with self.subTest(matched=matched, old=old, new=new):
                page = MagicMock(url=videos.detail_url(PRODUCT, PROMOTION))
                tab, empty, handlers, emit = _wire_page(page)
                if matched:
                    page.goto.side_effect = lambda *a, **kw: emit(self.detail)
                empty.first.is_visible.side_effect = [old, new]
                tab.click.side_effect = lambda **kw: emit({"code": 0, "data": {"product_id": "", "promotion_id": ""}})
                with patch.object(videos.time, "monotonic", side_effect=[0, 1, 21]):
                    if expected:
                        result = _discover(page)
                        self.assertEqual((result["videos"], result["available"], result["sourceExhausted"]), ([], 0, True))
                        page.wait_for_timeout.assert_not_called()
                    else:
                        with self.assertRaisesRegex(RuntimeError, "未返回与目标商品"):
                            _discover(page)
                tab.click.assert_called_once()
                page.goto.assert_called_once()
                self.assertFalse(handlers)

    def test_download_errors_never_mean_empty_or_use_stale_list(self):
        good = self.payload([self.video])
        for http, payload, reason in [
            (200, {**good, "code": 11001, "msg": "网络不稳定"}, "11001.*网络不稳定"),
            (200, {**good, "code": 11001, "msg": "请求频繁"}, "频控"),
            (200, {**good, "msg": "安全验证"}, "安全验证"),
            (200, {"data": good["data"]}, "未确认"),
            (200, {"code": 0, "data": {**good["data"], "productId": PRODUCT + "5"}}, "商品 ID 不匹配"),
            (200, self.payload([], 4), "总数未确认"),
            (200, {"code": 0, "data": {**good["data"], "promotion_id": OTHER_PROMOTION}}, "推广 ID 不匹配"),
            (200, {"code": 0, "data": {"product_id": PRODUCT + "5"}}, "商品 ID 不匹配"),
            (401, good, "HTTP 401"), (403, good, "HTTP 403"), (429, good, "HTTP 429"), (503, good, "HTTP 503"),
        ]:
            with self.subTest(reason=reason):
                page = MagicMock(url=videos.detail_url(PRODUCT, PROMOTION))
                tab, empty, handlers, emit = _wire_page(page)
                page.goto.side_effect = lambda *a, **kw: emit(good)
                empty.first.is_visible.side_effect = [False, True]
                tab.click.side_effect = lambda **kw: emit(payload, http)
                with patch.object(videos.time, "monotonic", side_effect=[0, 1, 21]), \
                        self.assertRaisesRegex(RuntimeError, reason):
                    _discover(page)
                tab.click.assert_called_once()
                if "网络不稳定" in reason or http == 503:
                    page.wait_for_timeout.assert_called_once()
                else:
                    page.wait_for_timeout.assert_not_called()
                self.assertFalse(handlers)

    def test_download_pagination_deduplicates_and_preserves_partial_results(self):
        second = {**self.video, "content_id": "1234567891", "media_info": {"video_url": "https://example.invalid/b"}}
        duplicate = {**self.video, "content_id": "1234567892"}
        for status in [200, 503, 429]:
            with self.subTest(status=status):
                page = MagicMock(url=videos.detail_url(PRODUCT, PROMOTION))
                tab, _, handlers, emit = _wire_page(page)
                tab.click.side_effect = lambda **kw: emit(self.payload([self.video], 3))
                button = page.locator.return_value
                button.count.return_value = 1
                button.click.side_effect = lambda **kw: emit(self.payload([duplicate, second], 3), status)
                if status == 429:
                    with self.assertRaisesRegex(RuntimeError, "HTTP 429"):
                        _discover(page)
                else:
                    result = _discover(page)
                    expected = ["1234567890", "1234567891"] if status == 200 else ["1234567890"]
                    self.assertEqual([v["videoId"] for v in result["videos"]], expected)
                    self.assertEqual(result["sourceExhausted"], status == 200)
                    self.assertEqual(bool(result["paginationIssue"]), status != 200)
                tab.click.assert_called_once()
                button.click.assert_called_once()
                self.assertFalse(handlers)

    def test_offline_chrome_download_empty_uses_only_existing_requests(self):
        chrome = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
        if not chrome.is_file():
            self.skipTest("本机未安装隔离浏览器")
        html = """<meta charset="utf-8"><button hidden onclick="sales()">带货内容</button><div id="out"></div>
        <script>async function read(part) {
          return (await fetch('/pc/selection/decision/pack_detail?part=' + part)).json();
        }
        read('detail').then(() => document.querySelector('button').hidden = false);
        async function sales() {
          await read('sales');
          document.getElementById('out').textContent = '暂无带货内容';
        }</script>"""
        with videos.sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=str(chrome), headless=True)
            try:
                page = browser.new_page(service_workers="block")
                requests = []

                def route_request(route):
                    if route.request.resource_type == "document":
                        requests.append("document")
                        route.fulfill(content_type="text/html", body=html)
                    elif route.request.url.endswith("?part=detail"):
                        requests.append("detail")
                        route.fulfill(json=self.detail)
                    elif route.request.url.endswith("?part=sales"):
                        requests.append("sales")
                        route.fulfill(json={"code": 0, "data": {"product_id": "", "promotion_id": "", "item_type": ""}})
                    else:
                        route.abort()

                page.route("**/*", route_request)
                diagnostics = videos.PromotionVideoDiagnostics(PRODUCT)
                log = io.StringIO()
                with patch.object(videos.sys, "stdout", log):
                    result = _discover(page, diagnostics=diagnostics)
                events = [json.loads(line)["data"] for line in log.getvalue().splitlines()]
                self.assertEqual(requests, ["document", "detail", "sales"])
                self.assertEqual(result["videos"], [])
                self.assertTrue(result["sourceExhausted"])
                self.assertTrue(page.is_closed())
                elapsed = {event["stage"]: event["elapsedMs"] for event in events}
                self.assertNotIn("content_timeout", elapsed)
                duration = elapsed["sale_empty_confirmed"] - elapsed["click_content_tab"]
                self.assertLess(duration, 5_000)
                print(f"隔离 Chrome 从点击到确认空页 {duration} ms，拦截请求 {requests}")
            finally:
                browser.close()


class CandidatePoolPromotionIdTests(unittest.TestCase):
    def setUp(self):
        evidence_root = Path(r"D:\software\codex")
        folder = self.enterContext(tempfile.TemporaryDirectory(dir=evidence_root if evidence_root.is_dir() else None))
        self.root = Path(folder)
        self.db = self.root / "test.db"
        self.connection = self.enterContext(closing(sqlite3.connect(self.db)))
        self.connection.executescript("""
            CREATE TABLE selection_local_registry (account_key TEXT, product_id TEXT, state TEXT);
            CREATE TABLE selection_run_batches (payload_json TEXT);
            CREATE TABLE baiying_products (account_id INTEGER, product_id TEXT, commodity_id TEXT);
        """)

    def add_owner(self):
        self.connection.execute(
            "INSERT INTO selection_local_registry VALUES ('local:1', ?, 'COMMITTED')", (PRODUCT,)
        )
        self.connection.commit()

    def add_pool(self, *rows):
        batch = {"candidatePool": {"rows": list(rows)}}
        self.connection.execute("INSERT INTO selection_run_batches VALUES (?)", (json.dumps(batch),))
        self.connection.commit()

    def resolve(self):
        return videos.resolve_account(str(self.db), PRODUCT)

    def test_same_account_uses_only_the_unique_exact_promotion_id(self):
        self.add_owner()
        self.add_pool(
            {"productId": PRODUCT, "commodityId": PROMOTION, "collectedByAccountId": 1},
            {"productId": PRODUCT + "5", "commodityId": OTHER_PROMOTION, "collectedByAccountId": 1},
            {"productId": PRODUCT, "commodityId": OTHER_PROMOTION, "collectedByAccountId": 2},
        )
        self.add_pool({"productId": PRODUCT, "commodityId": PROMOTION, "collectedByAccountId": 1})
        result = self.resolve()
        self.assertEqual((result["accountId"], result["commodityId"]), (1, PROMOTION))
        self.assertEqual(result["accountSource"], "选品登记")

    def test_conflicting_promotion_ids_are_not_used(self):
        self.add_owner()
        for value in (PROMOTION, OTHER_PROMOTION):
            self.add_pool({"productId": PRODUCT, "commodityId": value, "collectedByAccountId": 1})
        self.assertEqual(self.resolve()["commodityId"], "")

    def test_existing_same_account_mapping_has_priority(self):
        self.add_owner()
        self.add_pool({"productId": PRODUCT, "commodityId": OTHER_PROMOTION, "collectedByAccountId": 1})
        self.connection.execute("INSERT INTO baiying_products VALUES (1, ?, ?)", (PRODUCT, PROMOTION))
        self.connection.commit()
        self.assertEqual(self.resolve()["commodityId"], PROMOTION)

    def test_candidate_only_does_not_set_owner_or_supply_id_to_browser_cache(self):
        self.add_pool({"productId": PRODUCT, "commodityId": PROMOTION, "collectedByAccountId": 1})
        self.assertFalse(self.resolve()["found"])
        self.connection.execute("INSERT INTO baiying_products VALUES (1, ?, '')", (PRODUCT,))
        self.connection.commit()
        self.assertEqual(self.resolve()["commodityId"], "")

    def test_download_rejects_closed_chrome_with_stale_port_file(self):
        (self.root / "DevToolsActivePort").write_text("50001\n/devtools/browser/obsolete\n", encoding="utf-8")
        with patch.object(videos, "urlopen", side_effect=ConnectionRefusedError), \
                patch.object(videos, "sync_playwright") as browser:
            with self.assertRaisesRegex(RuntimeError, "专属 Chrome 未开启或连接已失效"):
                videos.discover(str(self.root), PRODUCT, PROMOTION, 10)
            browser.assert_not_called()

    def test_open_product_probe_rejects_port_reused_by_another_browser(self):
        (self.root / "DevToolsActivePort").write_text("50001\n/devtools/browser/owner\n", encoding="utf-8")
        payload = b'{"webSocketDebuggerUrl":"ws://127.0.0.1:50001/devtools/browser/different"}'
        with patch.object(videos, "urlopen", return_value=io.BytesIO(payload)) as request:
            self.assertEqual(videos.find_open_product(str(self.root), PRODUCT), {"ok": True, "found": False})
            request.assert_called_once_with("http://127.0.0.1:50001/json/version", timeout=1.5)

    def test_detail_navigation_with_pool_hint_still_needs_a_matching_sale_list(self):
        self.add_owner()
        self.add_pool({"productId": PRODUCT, "commodityId": PROMOTION, "collectedByAccountId": 1})
        owner = self.resolve()
        profile = self.root / "profile"
        profile.mkdir()
        endpoint = "ws://127.0.0.1:50001/devtools/browser/test-instance"

        target = videos.detail_url(PRODUCT, PROMOTION)
        page = MagicMock(url=target)
        page.is_closed.return_value = False
        browser = MagicMock(contexts=[SimpleNamespace(pages=[])])
        launcher = MagicMock()
        launcher.return_value.__enter__.return_value.chromium.connect_over_cdp.return_value = browser

        tab, _, handlers, emit = _wire_page(page)
        responses = [
            ({"code": 0, "data": {"product_id": PRODUCT, "model": {"sale_content_data": {}}}}, "列表格式变化"),
            ({"code": 0, "data": {"product_id": PRODUCT + "5", "model": {
                "sale_content_data": {"content_list": []}}}}, "商品 ID 不匹配"),
        ]
        for payload, reason in responses:
            with self.subTest(reason=reason):
                tab.click.side_effect = lambda **kwargs: emit(payload)
                with patch.object(videos, "_active_profile_browser", return_value=("http://127.0.0.1:50001", endpoint)), \
                        patch.object(videos, "sync_playwright", launcher), \
                        patch.object(videos, "background_page", return_value=page), \
                        patch.object(videos, "find_commodity_by_product_search") as square_search:
                    with self.assertRaisesRegex(RuntimeError, reason):
                        videos.discover(str(profile), PRODUCT, owner["commodityId"], 10)
                    square_search.assert_not_called()
                    self.assertEqual(page.goto.call_args.args[0], target)
                    self.assertFalse(handlers)
        self.assertEqual(tab.click.call_count, len(responses))

    def test_discover_tries_local_promotion_hint_before_search(self):
        self.add_pool({"productId": PRODUCT, "commodityId": PROMOTION, "collectedByAccountId": 1})
        page = MagicMock()
        page.is_closed.return_value = False
        browser = MagicMock(contexts=[SimpleNamespace(pages=[])])
        launcher = MagicMock()
        launcher.return_value.__enter__.return_value.chromium.connect_over_cdp.return_value = browser

        def navigate(url, **_kwargs):
            page.url = url
            return SimpleNamespace(status=200)

        page.goto.side_effect = navigate
        tab, _, _, emit = _wire_page(page)
        tab.click.side_effect = lambda **kwargs: emit({"code": 0, "data": {"product_id": PRODUCT, "model": {
            "sale_content_data": {"count": 0, "content_list": []}
        }}})
        cases = ((1, OTHER_PROMOTION, PROMOTION, "collector_record"),
                 (2, OTHER_PROMOTION, OTHER_PROMOTION, "owner_hint"),
                 (2, "", PROMOTION, None))
        for collector, owner, expected_id, source in cases:
            with (
                self.subTest(collector=collector, source=source),
                patch.object(videos, "_active_profile_browser", return_value=("", "ws://browser")),
                patch.object(videos, "sync_playwright", launcher),
                patch.object(videos, "background_page", return_value=page),
                patch.object(videos, "find_commodity_by_product_search", return_value=PROMOTION) as search,
            ):
                result = videos.discover(
                    str(self.root), PRODUCT, None, 10,
                    fallback_hint=lambda: videos._material_detail_hint(str(self.db), collector, PRODUCT, owner),
                )
                self.assertEqual(result.get("detailSource"), source)
                self.assertEqual(result["commodityId"], expected_id)
                self.assertEqual(page.goto.call_args.args[0], videos.detail_url(PRODUCT, expected_id))
                if source is None:
                    search.assert_called_once_with(page, PRODUCT)
                else:
                    search.assert_not_called()


class SelectionSquareNavigationTests(unittest.TestCase):
    def make_page(self, *, ready_on_retry=False, restriction=""):
        page = MagicMock(url=videos.WORKBENCH_ROUTE)
        page.is_closed.return_value = False
        listeners = {}

        def navigate(url, **_kwargs):
            page.url = url
            return SimpleNamespace(status=200)

        page.goto.side_effect = navigate
        page.on.side_effect = lambda event, callback: listeners.update({event: callback})
        page.remove_listener.side_effect = lambda event, _callback: listeners.pop(event, None)
        nav = MagicMock()
        nav.count.return_value = 1
        nav.nth.return_value = nav
        nav.is_visible.return_value = True
        absent = MagicMock()
        absent.count.return_value = 0
        absent.filter.return_value = absent
        scope = MagicMock()
        scope.count.return_value = 1
        scope.filter.return_value = scope
        field = MagicMock()
        field.first = field
        field.count.return_value = 1
        field.input_value.return_value = PRODUCT
        page.locator.side_effect = lambda selector: field if selector == videos.SEARCH_INPUT_SELECTOR else absent
        page.get_by_role.side_effect = lambda _role, *, name, **_kwargs: nav if name == "选品" else absent
        search = MagicMock()
        search.first = search
        search.count.return_value = 1
        page.get_by_text.side_effect = lambda label, **_kwargs: (
            nav if label == "选品" else search if label == "搜 索"
            else scope if restriction and hasattr(label, "search") and label.search(restriction) else absent
        )

        def land(**_kwargs):
            page.url = videos.SELECTION_SQUARE_ROUTE + "?universal_page_params_id=page"
            if ready_on_retry and nav.click.call_count == 2:
                page.url += "&btm_ppre=previous-parent&btm_pre=previous&btm_show_id=show"

        nav.click.side_effect = land

        def receive_search(**_kwargs):
            listeners["response"](SimpleNamespace(
                url="https://buyin.jinritemai.com/material_list", status=200, headers={},
                json=lambda: {"code": 0, "data": {"summary_promotions": [
                    {"product_id": PRODUCT, "promotion_id": PROMOTION},
                    {"product_id": PRODUCT + "5", "promotion_id": OTHER_PROMOTION},
                ]}},
            ))

        search.click.side_effect = receive_search
        return page, nav, field, search

    def test_missing_params_reenter_same_page_and_search_exact_product(self):
        page, nav, field, search = self.make_page(ready_on_retry=True)
        with patch.object(videos.time, "monotonic", side_effect=count()):
            self.assertEqual(videos.find_commodity_by_product_search(page, PRODUCT), PROMOTION)
        self.assertEqual(nav.click.call_count, 2)
        self.assertEqual([call.args[0] for call in page.goto.call_args_list], [videos.WORKBENCH_ROUTE] * 2)
        field.fill.assert_called_once_with(PRODUCT, timeout=5_000)
        search.click.assert_called_once()
        page.close.assert_not_called()

    def test_missing_params_twice_stops_before_search(self):
        page, nav, field, search = self.make_page()
        with patch.object(videos.time, "monotonic", side_effect=count()):
            with self.assertRaisesRegex(videos.ProductSearchUnavailable, "已从工作台重新进入一次"):
                videos.find_commodity_by_product_search(page, PRODUCT)
        self.assertEqual(page.goto.call_count, 2)
        self.assertEqual(nav.click.call_count, 2)
        field.fill.assert_not_called()
        search.click.assert_not_called()

    def test_landing_without_params_after_entry_click_timeout_can_reenter(self):
        page, nav, _, _ = self.make_page(ready_on_retry=True)
        land = nav.click.side_effect

        def click(**kwargs):
            land(**kwargs)
            if nav.click.call_count == 1:
                raise videos.PlaywrightTimeoutError("入口点击等待超时")

        nav.click.side_effect = click
        with patch.object(videos.time, "monotonic", side_effect=count()):
            self.assertEqual(videos.find_commodity_by_product_search(page, PRODUCT), PROMOTION)
        self.assertEqual(page.goto.call_count, 2)

    def test_verification_or_frequency_limit_does_not_reenter(self):
        for prompt in ("请先登录", "环境存在风险", "请求频繁"):
            with self.subTest(prompt=prompt):
                page, nav, field, _ = self.make_page(restriction=prompt)
                with patch.object(videos.time, "monotonic", side_effect=count()):
                    with self.assertRaises(RuntimeError) as caught:
                        videos.find_commodity_by_product_search(page, PRODUCT)
                self.assertNotIsInstance(caught.exception, videos.ProductSearchUnavailable)
                self.assertEqual(page.goto.call_count, 1)
                nav.click.assert_called_once()
                field.fill.assert_not_called()


if __name__ == "__main__":
    unittest.main()
