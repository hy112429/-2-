#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P-23 发布核验错行重查成功与耗尽隔离路径。"""

from __future__ import annotations

import sqlite3
import unittest
from unittest.mock import MagicMock, patch

import browser_cdp
import publish_queue
from browser_cdp import PublishVerificationIsolated, WrongBaiyingProductRow


class PublishVerifyOtherRowRetryTests(unittest.TestCase):
    def setUp(self):
        self.page = MagicMock()
        self.page.get_by_text.return_value.count.return_value = 0
        self.page.reload.return_value = None
        self.field = MagicMock()
        self.progress = []
        self.now = 0
        self.page.wait_for_timeout.side_effect = self.advance_clock
        self.patch_browser("_baiying_cart_page", return_value=self.page)
        self.patch_browser("_baiying_publish_cart_search_field", return_value=self.field)
        self.patch_browser("_check_baiying_publish_cart_page")
        self.patch_browser("_baiying_row_snapshot", return_value="可见行=1")
        self.patch_browser("_visible_cart_error_message", return_value="")
        self.copy_link = self.patch_browser("_capture_baiying_promotion_url")
        clock = patch.object(browser_cdp.time, "monotonic", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def advance_clock(self, wait_ms):
        self.now += wait_ms / 1000

    def patch_browser(self, name, **kwargs):
        mocked = patch.object(browser_cdp, name, **kwargs)
        self.addCleanup(mocked.stop)
        return mocked.start()

    def verify(self):
        return browser_cdp._copy_baiying_product_link(MagicMock(), "target-1", "目标商品", self.progress.append)

    def wrong_row(self):
        return WrongBaiyingProductRow("target-1", "只看到其他商品行（可见商品 ID：other-2）")

    def test_same_query_waits_for_delayed_exact_row_without_requery(self):
        query = self.patch_browser("_query_baiying_publish_cart", return_value=(1, ""))
        row = MagicMock()
        locate = self.patch_browser(
            "_locate_baiying_product_row", side_effect=[self.wrong_row(), (row, "按商品 ID 命中 1 行")],
        )
        self.copy_link.return_value = "verified-link"

        result_page, product_url = self.verify()

        self.assertIs(result_page, self.page)
        self.assertEqual(product_url, "verified-link")
        query.assert_called_once_with(self.page, self.field, "target-1")
        self.assertEqual(locate.call_count, 2)
        self.assertTrue(all(call.kwargs["require_exact_product_id"] for call in locate.call_args_list))
        self.page.reload.assert_not_called()
        self.copy_link.assert_called_once()

    def test_verified_promotion_id_is_used_for_render_and_final_click_checks(self):
        promotion_id = "3856902426871333328"
        self.patch_browser("_query_baiying_publish_cart", return_value=(1, promotion_id))
        row = MagicMock()
        locate = self.patch_browser("_locate_baiying_product_row", return_value=(row, "推广行"))
        self.verify()
        self.assertEqual(locate.call_args.kwargs["verified_promotion_id"], promotion_id)
        self.assertEqual(self.copy_link.call_args.kwargs["verified_promotion_id"], promotion_id)

    def test_wrong_row_then_refresh_continues_to_copy(self):
        query = self.patch_browser("_query_baiying_publish_cart", return_value=(1, ""))

        def locate(*args, **kwargs):
            if not self.page.reload.called:
                raise self.wrong_row()
            return MagicMock(), "按商品 ID 命中 1 行"

        self.patch_browser("_locate_baiying_product_row", side_effect=locate)
        self.verify()

        self.assertEqual(query.call_count, 2)
        self.page.reload.assert_called_once()
        self.copy_link.assert_called_once()

    def test_wrong_row_retry_exhaustion_returns_isolation(self):
        query = self.patch_browser("_query_baiying_publish_cart", return_value=(1, ""))
        self.patch_browser("_locate_baiying_product_row", side_effect=self.wrong_row())

        with self.assertRaises(PublishVerificationIsolated) as raised:
            self.verify()

        self.assertEqual(query.call_count, browser_cdp.BAIYING_PUBLISH_VERIFY_RECHECKS + 1)
        self.page.reload.assert_called_once()
        self.copy_link.assert_not_called()
        self.assertEqual(raised.exception.classification, "PUBLISH_VERIFY_OTHER_ROW_ISOLATED")
        self.assertIn("可见商品 ID：other-2", raised.exception.warning)
        self.assertIn("查询响应精确匹配 1 条", raised.exception.warning)
        self.assertTrue(any(item["stage"] == "商品核验已隔离" for item in self.progress))

    def test_missing_or_duplicate_response_id_cannot_use_stale_row(self):
        query = self.patch_browser("_query_baiying_publish_cart", side_effect=[(0, ""), (2, ""), (0, "")])
        locate = self.patch_browser("_locate_baiying_product_row")

        with self.assertRaisesRegex(PublishVerificationIsolated, "查询响应精确匹配 0 条"):
            self.verify()

        self.assertEqual(query.call_count, 3)
        self.page.reload.assert_called_once()
        locate.assert_not_called()
        self.copy_link.assert_not_called()

    def test_login_prompt_after_wrong_row_is_not_classified_as_isolation(self):
        query = self.patch_browser("_query_baiying_publish_cart", return_value=(1, ""))
        self.patch_browser("_locate_baiying_product_row", side_effect=self.wrong_row())
        with patch.object(
            browser_cdp, "_check_baiying_publish_cart_page",
            side_effect=[None, RuntimeError("当前账号需要重新登录")],
        ):
            with self.assertRaisesRegex(RuntimeError, "重新登录") as raised:
                self.verify()

        self.assertNotIsInstance(raised.exception, PublishVerificationIsolated)
        query.assert_called_once()
        self.page.reload.assert_not_called()
        self.copy_link.assert_not_called()

    def test_publish_query_counts_only_finished_matching_request(self):
        event_handlers = {}
        self.page.on.side_effect = lambda name, handler: event_handlers.update({name: handler})
        self.field.input_value.return_value = "3856569676360450523"
        target = self.field.input_value.return_value
        promotion = "3856902426871333328"
        other = "3696057712786969864"
        response = MagicMock()
        response.json.return_value = {
            "code": 0,
            "data": {"cart_view_card": [{"cards": [
                {"product_card": {"product_id": int(target), "promotion_id": promotion}},
                {"product_card": {"product_id": other}},
            ]}]},
        }
        matches = MagicMock(url=f"https://buyin.jinritemai.com{browser_cdp.BAIYING_CART_QUERY_PATH}", method="POST")
        matches.post_data_json = {"key_word": target}
        matches.response.return_value = response
        before = MagicMock(url=matches.url, method="POST")

        def fill(*args, **kwargs):
            event_handlers["requestfinished"](before)
            event_handlers["request"](matches)
            event_handlers["requestfinished"](matches)

        self.field.fill.side_effect = fill
        self.assertEqual(browser_cdp._query_baiying_publish_cart(self.page, self.field, target), (1, promotion))
        before.response.assert_not_called()
        self.assertEqual(self.page.remove_listener.call_count, 3)

        response.json.return_value["data"]["cart_view_card"][0]["cards"][1]["product_card"]["promotion_id"] = promotion
        self.assertEqual(browser_cdp._query_baiying_publish_cart(self.page, self.field, target), (1, ""))

    def test_isolated_queue_checkpoint_excludes_item_and_cancel_releases_product_lock(self):
        connection = sqlite3.connect(":memory:")
        self.addCleanup(connection.close)
        connection.row_factory = sqlite3.Row
        connection.execute("CREATE TABLE accounts (id INTEGER PRIMARY KEY, name TEXT, status TEXT)")
        publish_queue.ensure_schema(connection)
        connection.execute("INSERT INTO accounts VALUES (1, '主号A', 'active')")
        connection.execute(
            "INSERT INTO publish_queue (id, account_id, product_id, product_name, video_path, video_key, title, "
            "schedule_at, mode, status, platform_status, created_at, updated_at) "
            "VALUES (1, 1, 'target-1', '目标商品', 'test.mp4', 'test.mp4', '目标商品', "
            "'2026-11-06 10:00:00', 'scheduled', 'scheduled', 'uploading', '2026-11-06 10:00:00', '2026-11-06 10:00:00')"
        )
        result = publish_queue.isolate_upload_task(connection, 1, "错行重查耗尽")
        self.assertTrue(result["isolated"])
        self.assertEqual(result["platformStatus"], "isolated")
        row = connection.execute("SELECT platform_status, platform_error, isolated_from_status FROM publish_queue WHERE id = 1").fetchone()
        self.assertEqual(row["platform_status"], "isolated")
        self.assertEqual(row["isolated_from_status"], "uploading")
        self.assertIn("错行重查耗尽", row["platform_error"])
        self.assertEqual(len(publish_queue.product_publish_locks(connection, 1)["locks"]), 1)
        cancelled = publish_queue.cancel_task(connection, 1)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(publish_queue.product_publish_locks(connection, 1)["locks"], [])
        publish_queue.ensure_product_not_locked(connection, 1, "target-1")


if __name__ == "__main__":
    unittest.main()
