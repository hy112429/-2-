import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, contextmanager
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import baiying_promotion_videos as videos


PRODUCT = "3849106504963719300"
PROMOTION = "3849108429016793100"
OTHER_PROMOTION = "3849108429016793101"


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

        responses = [
            {"data": {"product_id": PRODUCT, "model": {"sale_content_data": {}}}},
            {"data": {"product_id": PRODUCT + "5", "model": {"sale_content_data": {"content_list": []}}}},
        ]
        for payload in responses:
            with self.subTest(payload=payload):
                response = SimpleNamespace(
                    url="https://buyin.jinritemai.com/pc/selection/decision/pack_detail",
                    status=200,
                    json=lambda: payload,
                )

                @contextmanager
                def expect_response(predicate, **_kwargs):
                    yield SimpleNamespace(value=response)
                    if not predicate(response):
                        raise videos.PlaywrightTimeoutError("没有匹配的带货内容响应")

                page.expect_response.side_effect = expect_response
                with patch.object(videos, "_active_profile_browser", return_value=("http://127.0.0.1:50001", endpoint)), \
                        patch.object(videos, "sync_playwright", launcher), \
                        patch.object(videos, "background_page", return_value=page), \
                        patch.object(videos, "find_commodity_by_product_search") as square_search:
                    with self.assertRaisesRegex(RuntimeError, "未返回与目标商品 ID 精确匹配"):
                        videos.discover(str(profile), PRODUCT, owner["commodityId"], 10)
                    square_search.assert_not_called()
                    self.assertEqual(page.goto.call_args.args[0], target)
        self.assertEqual(page.get_by_text.return_value.click.call_count, len(responses))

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
        response = SimpleNamespace(
            url="https://buyin.jinritemai.com/pc/selection/decision/pack_detail",
            status=200,
            json=lambda: {"data": {"product_id": PRODUCT, "model": {
                "sale_content_data": {"count": 0, "content_list": []}
            }}},
        )

        @contextmanager
        def expect_response(predicate, **_kwargs):
            self.assertTrue(predicate(response))
            yield SimpleNamespace(value=response)

        page.expect_response.side_effect = expect_response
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
