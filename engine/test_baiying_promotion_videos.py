import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, contextmanager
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


if __name__ == "__main__":
    unittest.main()
