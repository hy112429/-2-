# -*- coding: utf-8 -*-
"""热点、榜单、选品广场分来源筛选与详情补核验的隔离用例。"""

from __future__ import annotations

import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

import browser_cdp
import selection_recovery


def promotion_row(
    product_id: str,
    category: tuple[str, str, str] | None,
    commission: float | None,
    experience: float | None,
) -> dict:
    info: dict = {"name": f"商品-{product_id}"}
    if category:
        info["category"] = {"first": category[0], "second": category[1], "third": category[2]}
    base = {
        "product_info": info,
        "promotion_info": {"cos_info": {"cos_ratio_text": commission} if commission is not None else {}},
        "shop_info": {"experience_score": experience} if experience is not None else {},
    }
    return {"product_id": product_id, "promotion_id": f"promo-{product_id}", "base_model": base}


class SharedPoolQualificationTests(unittest.TestCase):
    settings = {
        "filters": {
            "delivery": {"月销": "≥500", "浏览量": "≥500", "带货达人数": "≥500"},
            "product": {"流量助推": ["自动投千川", "商家投千川"], "商家体验分": "80分以上", "好评率": "≥80%"},
            "features": [],
        },
        "thresholds": {"commissionRate": 10, "commissionRateMax": 50},
        "_candidatePoolCollectOnly": True,
    }

    def test_w_units_and_verified_page_cannot_override_measured_sales(self):
        for label in ("≥1w", "≥1W", "≥1万"):
            settings = {"filters": {"delivery": {"月销": label}}}
            item = {"dataMetrics": {"monthlySales": 9999}, "verifiedPlatformFilters": {"月销": [label]}}
            failed, _ = selection_recovery.match_candidate_pool_filters(item, settings)
            self.assertTrue(failed, label)
            item["dataMetrics"]["monthlySales"] = "1w"
            self.assertEqual(selection_recovery.match_candidate_pool_filters(item, settings), ([], []))
        row = promotion_row("3856971732535607580", None, 15, 85)
        row["base_model"]["product_info"]["month_sale"] = "1.2w"
        metrics = browser_cdp._promotion_row_metric_values(row)
        self.assertEqual((metrics["monthlySales"], metrics["salesCount"]), (12000, 12000))

    def test_priority_source_cannot_bypass_disabled_fallback(self):
        pid = "3856971732535607580"
        for source in ("allianceRank", "hotSpot", "selectionSquare"):
            settings = {"poolPriority": ["流量扶持"], "poolFallback": False, "_candidatePoolCollectOnly": True,
                        "_sourceMembership": {source: {pid}}}
            row = promotion_row(pid, None, 15, 85)
            payload = {"data": {"summary_promotions": [row]}}
            accepted, _, rejected = browser_cdp._candidate_rows(payload, settings, 1)
            self.assertFalse(accepted, source)
            self.assertIn("优先商品类型", rejected[0]["thresholdReasons"][0])
            row["base_model"]["tag_info"] = [{"name": "流量扶持"}]
            accepted, _, _ = browser_cdp._candidate_rows(payload, settings, 1)
            self.assertEqual(accepted[0]["poolRank"], 0)
            self.assertEqual(selection_recovery.match_candidate_pool_filters(accepted[0], settings), ([], []))
            accepted[0]["selectionTags"] = []
            self.assertTrue(selection_recovery.match_candidate_pool_filters(accepted[0], settings)[1])

    def test_detail_unrelated_score_never_replaces_shop_experience(self):
        pid = "3856971732535607580"
        candidate = {"productId": pid, "dataMetrics": {"experienceScore": 87}}
        base = {"product_info": {"score": 0}, "promotion_info": {"score": 1}, "shop_info": {}}
        detail = {"data": {"product_id": pid, "model": {"product": {"base_model": base}}}}
        browser_cdp._apply_detail_metrics(candidate, detail, "")
        self.assertEqual(candidate["dataMetrics"]["experienceScore"], 87)
        base["shop_info"]["experience_score"] = 77
        browser_cdp._apply_detail_metrics(candidate, detail, "")
        self.assertEqual(candidate["dataMetrics"]["experienceScore"], 77)
        failed, _ = selection_recovery.match_candidate_pool_filters(
            candidate, {"filters": {"product": {"商家体验分": "80分以上"}}})
        self.assertTrue(failed)

    def test_low_monthly_sales_is_rejected_even_with_verified_page_filter(self):
        row = promotion_row("3856971732535607580", None, 18, 92)
        row["base_model"]["product_info"]["month_sale"] = 21
        row["_verifiedPlatformFilters"] = selection_recovery.configured_pool_platform_filters(self.settings)
        accepted, _, rejected = browser_cdp._candidate_rows(
            {"data": {"summary_promotions": [row]}}, self.settings, 5,
        )
        self.assertEqual(accepted, [])
        self.assertIn("月销 21 不符合设定 ≥500", rejected[0]["thresholdReasons"])

    def test_missing_metrics_and_unverified_options_require_evidence(self):
        candidate = {
            "dataMetrics": {"monthlySales": 1200, "views": 1000, "experienceScore": 92, "commissionRate": 18},
            "verifiedPlatformFilters": {"流量助推": ["平台补贴"]},
        }
        failed, missing = selection_recovery.match_candidate_pool_filters(candidate, self.settings)
        self.assertEqual(failed, [])
        self.assertEqual(len(missing), 3)
        self.assertTrue(all(any(label in reason for reason in missing)
                            for label in ("带货达人数", "流量助推", "好评率")))

    def test_all_configured_fields_can_use_matched_response_or_measured_values(self):
        row = promotion_row("3856971732535607580", None, 18, 92)
        row["base_model"]["product_info"].update({"month_sale": "1.2万", "creator_count": 500})
        row["_verifiedPlatformFilters"] = {
            "浏览量": ["≥500"], "流量助推": ["商家投千川"], "好评率": ["≥80%"],
        }
        rows, _, rejected = browser_cdp._candidate_rows(
            {"data": {"summary_promotions": [row]}}, self.settings, 5,
        )
        self.assertEqual(rejected, [])
        self.assertEqual(rows[0]["dataMetrics"]["monthlySales"], 12000)
        self.assertEqual(selection_recovery.match_candidate_pool_filters(rows[0], self.settings), ([], []))

    def test_low_sales_saved_candidate_does_not_open_browser_or_attempt_cart(self):
        candidate = {
            "productId": "3856971732535607580", "title": "吹风机", "cardIndex": 0,
            "dataMetrics": {"monthlySales": 21}, "capturedAt": datetime.now(timezone.utc).isoformat(),
        }
        with patch.object(browser_cdp, "_create_background_page") as open_page:
            completed, untouched, _ = browser_cdp._execute_pool_consumer_candidates(
                MagicMock(), [candidate], [0], "", self.settings, 1, None,
            )
        open_page.assert_not_called()
        self.assertFalse(completed[0]["cartAttempted"])
        self.assertEqual(untouched, [candidate["productId"]])

    def test_pool_save_requires_full_filter_evidence(self):
        product_id = "3856971732535607580"
        settings = {**self.settings, "candidateCollectorAccountIds": [4], "candidatePoolTarget": 1}
        candidate = {
            "productId": product_id, "commodityId": product_id, "title": "吹风机",
            "sourceCategoryIds": ["1"], "categoryStatus": "source_level", "sourceKey": "selectionSquare",
            "dataMetrics": {"monthlySales": 21, "commissionRate": 18},
            "verifiedPlatformFilters": selection_recovery.configured_pool_platform_filters(settings),
        }
        with TemporaryDirectory() as folder:
            connection = selection_recovery.connect(Path(folder) / "selection.db")
            try:
                selection_recovery.create_batch(connection, "batch", {
                    "accounts": [{"id": 4, "name": "用y"}], "settingsSnapshot": settings,
                })
                pool = {
                    "target": 1, "collectorAccountIds": [4], "collectorAccountId": 4, "filterFingerprint": "v2:rules",
                    "capturedAt": datetime.now(timezone.utc).isoformat(),
                    "sourceState": {
                        "detailCooldownUntil": "2026-12-12T04:00:00.000Z",
                        "collectors": {"4": {"deferredDetailIds": ["1234567890", "invalid", "1234567890"]}},
                    },
                    "rows": [candidate],
                }
                with self.assertRaisesRegex(ValueError, "月销 21 不符合设定 ≥500"):
                    selection_recovery.save_candidate_pool(connection, "batch", pool)
                candidate["dataMetrics"]["monthlySales"] = 500
                saved = selection_recovery.save_candidate_pool(connection, "batch", pool)
                self.assertEqual(saved["count"], 1)
                reopened = selection_recovery.read_batch_checkpoint(connection, "latest")
                source_state = reopened["payload"]["candidatePool"]["sourceState"]
                self.assertEqual(source_state["detailCooldownUntil"], "2026-12-12T04:00:00.000Z")
                self.assertEqual(source_state["collectors"]["4"]["deferredDetailIds"], ["1234567890"])
            finally:
                connection.close()

    def test_legacy_manual_pool_only_imports_ids_for_revalidation(self):
        product_id = "3856971732535607580"
        settings = {**self.settings, "candidateCollectorAccountIds": [4], "candidatePoolTarget": 1}
        candidate = {"productId": product_id, "commodityId": product_id, "title": "吹风机",
                     "capturedAt": datetime.now(timezone.utc).isoformat()}
        with TemporaryDirectory() as folder:
            connection = selection_recovery.connect(Path(folder) / "selection.db")
            try:
                selection_recovery.create_batch(connection, "previous", {
                    "accounts": [{"id": 4, "name": "用y"}],
                    "settingsSnapshot": settings, "candidatePool": {
                        "status": "ready", "filterFingerprint": "rules", "rows": [candidate],
                    },
                })
                selection_recovery.update_batch(connection, "previous", "completed")
                selection_recovery.create_batch(connection, "current", {
                    "accounts": [{"id": 4, "name": "用y"}],
                    "settingsSnapshot": settings,
                })
                result = selection_recovery.reuse_candidate_pool(connection, "current", "v2:rules", "previous")
                self.assertEqual(result["count"], 0)
                self.assertEqual(result["recheckCount"], 1)
                saved = connection.execute("SELECT * FROM selection_run_batches WHERE batch_id='current'").fetchone()
                batch = selection_recovery.batch_dict(connection, saved)
                self.assertEqual(batch["payload"]["candidatePoolReuseHints"], [product_id])
            finally:
                connection.close()


class HotspotCategoryListTests(unittest.TestCase):
    def test_switch_waits_for_cards_after_transient_empty_list(self):
        page = MagicMock()
        before = {"present": True, "signature": "old", "productNodes": 1}
        blank = {"present": True, "signature": "", "productNodes": 0}
        rendered = {"present": True, "signature": "new", "productNodes": 2}
        with (
            patch.object(browser_cdp, "_hotspot_visible_list_state",
                         side_effect=[blank, {**rendered, "loading": True}, rendered]),
            patch.object(browser_cdp, "_visible_baiying_prompt", return_value=("", "")),
        ):
            result = browser_cdp._wait_for_hotspot_category_list(page, before, [], "15")
        self.assertEqual(result, rendered)
        self.assertEqual(page.wait_for_timeout.call_count, 2)

    def test_unchanged_old_cards_are_not_used_for_the_new_category(self):
        page = MagicMock()
        before = {"present": True, "signature": "old", "productNodes": 2}
        with (
            patch.object(browser_cdp, "BAIYING_PRIORITY_READY_TIMEOUT_MS", 0),
            patch.object(browser_cdp, "_hotspot_visible_list_state", return_value=before),
            patch.object(browser_cdp, "_visible_baiying_prompt", return_value=("", "")),
            self.assertRaisesRegex(browser_cdp.RecoverablePrioritySourceReadError, "等待列表刷新超时"),
        ):
            browser_cdp._wait_for_hotspot_category_list(page, before, [], "15")

    def test_bare_empty_scroll_region_is_not_an_explicit_empty_result(self):
        page = MagicMock()
        before = {"present": True, "signature": "old", "productNodes": 1}
        blank = {"present": True, "signature": "", "productNodes": 0}
        with (
            patch.object(browser_cdp, "BAIYING_PRIORITY_READY_TIMEOUT_MS", 0),
            patch.object(browser_cdp, "_hotspot_visible_list_state", return_value=blank),
            patch.object(browser_cdp, "_visible_baiying_prompt", return_value=("", "")),
            self.assertRaisesRegex(browser_cdp.RecoverablePrioritySourceReadError, "明确空状态 False"),
        ):
            browser_cdp._wait_for_hotspot_category_list(page, before, [], "15")

    def test_platform_cooldown_and_manual_verification_take_priority(self):
        page = MagicMock()
        rendered = {"present": True, "signature": "new", "productNodes": 2}
        with patch.object(browser_cdp, "_hotspot_visible_list_state", return_value=rendered):
            with self.assertRaisesRegex(RuntimeError, "百应限流"):
                browser_cdp._wait_for_hotspot_category_list(page, None, ["百应限流"], "15")
            with (
                patch.object(browser_cdp, "_visible_baiying_prompt", return_value=("manual_verification", "安全验证")),
                self.assertRaisesRegex(RuntimeError, "验证码或安全验证"),
            ):
                browser_cdp._wait_for_hotspot_category_list(page, None, [], "15")

    def test_confirmed_empty_category_finishes_without_parsing_product_ids(self):
        page = MagicMock()
        source_page = MagicMock()
        source_page.url = browser_cdp.BAIYING_PRIORITY_SOURCES["hotSpot"][1]
        source_page.goto.return_value.status = 200
        tab = {
            "index": 1, "name": "图书教育", "categoryId": "15", "categoryIds": ["15"],
            "selected": False, "level": 1,
        }
        before = {"present": True, "signature": "old", "productNodes": 1}
        explicit_empty = {"present": True, "signature": "empty", "productNodes": 0, "explicitEmpty": True}
        with (
            patch.object(browser_cdp, "_create_selection_work_page", return_value=source_page),
            patch.object(browser_cdp, "_visible_baiying_prompt", return_value=("", "")),
            patch.object(browser_cdp, "_source_category_tabs", side_effect=[[tab], [{**tab, "selected": True}]]),
            patch.object(browser_cdp, "_hotspot_visible_list_state", side_effect=[before, explicit_empty]),
        ):
            ids, rows, evidence = browser_cdp._read_priority_source_product_ids_once(
                page, "hotSpot", [{"id": "15", "name": "图书教育"}], category_tab=tab,
            )
        self.assertEqual((ids, rows), (set(), []))
        self.assertTrue(evidence["hotSpotCategoryVerification"]["explicitEmpty"])
        source_page.locator.return_value.nth.return_value.click.assert_called_once()
        source_page.evaluate.assert_not_called()
        source_page.close.assert_called_once()

    def test_selected_category_reads_product_ids_once_after_list_ready(self):
        page = MagicMock()
        source_page = MagicMock()
        source_page.url = browser_cdp.BAIYING_PRIORITY_SOURCES["hotSpot"][1]
        source_page.goto.return_value.status = 200
        source_page.evaluate.return_value = {
            "ids": ["123456"], "rows": [{"product_id": "123456"}], "visibleProductNodeCount": 1,
        }
        tab = {
            "index": 1, "name": "图书教育", "categoryId": "15", "categoryIds": ["15"],
            "selected": True, "level": 1,
        }
        rendered = {"present": True, "signature": "ready", "productNodes": 1}
        with (
            patch.object(browser_cdp, "_create_selection_work_page", return_value=source_page),
            patch.object(browser_cdp, "_visible_baiying_prompt", return_value=("", "")),
            patch.object(browser_cdp, "_source_category_tabs", return_value=[tab]),
            patch.object(browser_cdp, "_hotspot_visible_list_state", return_value=rendered),
        ):
            ids, rows, evidence = browser_cdp._read_priority_source_product_ids_once(
                page, "hotSpot", [{"id": "15", "name": "图书教育"}], category_tab=tab,
            )
        self.assertEqual(ids, {"123456"})
        self.assertEqual(rows[0]["_sourceCategory"]["id"], "15")
        self.assertTrue(evidence["hotSpotCategoryVerification"]["alreadySelected"])
        source_page.locator.return_value.nth.return_value.click.assert_not_called()
        source_page.evaluate.assert_called_once()


class PoolDetailCheckpointTests(unittest.TestCase):
    product = "3856971732535607580"
    promotion = "3856971732535607581"

    def setUp(self):
        self.context = MagicMock()
        self.addCleanup(browser_cdp._DETAIL_PAYLOAD_CACHE.pop, (id(self.context), self.product), None)
        self.enterContext(patch.object(browser_cdp, "_save_category_enrichment_report", return_value="isolated"))

    def row(self, pid, score=None):
        item = promotion_row(pid, None, 15, score)
        item["promotion_id"] = self.promotion
        item["_sourceCategory"] = {"id": "1", "categoryIds": ["1"], "level": 1,
                                   "selected": True, "selectionConfirmed": True}
        return item

    def collect(self, rows, skip=(), source="hotSpot", deferred=(), target=20, known=()):
        settings = {"_candidatePoolCollectOnly": True, "_categoryDetailSkipIds": list(skip),
                    "_categoryDetailDeferredIds": list(deferred),
                    "_candidatePoolKnownProductIds": list(known), "_candidateDesiredPoolCount": target,
                    "sources": {"hotSpotEnabled": True, "allianceRankEnabled": True},
                    "filters": {"product": {"商家体验分": "80分以上"}},
                    "thresholds": {"commissionRate": 10}, "candidateLimit": 20}
        return browser_cdp._visible_source_candidate_result(
            MagicMock(context=self.context), {source: rows}, {source: {row["product_id"] for row in rows}},
            [{"sourceKey": source, "status": "read", "productCount": len(rows)}],
            rows if source == "selectionSquare" else [], {}, [], settings,
        )

    def payload(self, pid, score=88):
        return {"code": 0, "data": {"product_id": pid, "promotion_id": self.promotion,
                                   "model": {"product": {"experience_score": score}}}}

    def test_completed_ids_do_not_use_next_budget_and_fresh_rows_still_pass(self):
        for source in ("hotSpot", "allianceRank", "selectionSquare"):
            with self.subTest(source=source):
                ids = [str(int(self.product) + i) for i in range(13)]
                rows = [self.row(pid) for pid in ids]
                with patch.object(browser_cdp, "_read_candidate_category_from_detail", return_value={
                    "categoryIds": [], "reason": "响应无类目",
                }) as read, patch.object(browser_cdp, "_cached_detail_payload",
                                         side_effect=lambda ctx, pid: self.payload(pid, 88 if pid == ids[-1] else 75)):
                    first = self.collect(rows, source=source)
                    saved = first["categoryEnrichment"]["detailAttemptedProductIds"]
                    self.assertEqual(len(saved), 12)
                    self.assertEqual(first["candidates"], [])
                    read.reset_mock()
                    next_round = self.collect(rows, saved, source)
                    self.assertEqual([call.args[2] for call in read.call_args_list], [ids[-1]])
                    self.assertEqual(next_round["categoryEnrichment"]["detailAttemptedProductIds"], [ids[-1]])
                    self.assertEqual(next_round["categoryEnrichment"]["detailSkippedCount"], 12)
                    self.assertEqual([c["productId"] for c in next_round["candidates"]], [ids[-1]])
                    read.reset_mock()
                    fresh = self.collect([self.row(ids[0], 87)], saved, source)
                    self.assertEqual([c["productId"] for c in fresh["candidates"]], [ids[0]])
                    read.assert_not_called()

    def test_verified_list_rows_fill_the_gap_before_opening_detail_pages(self):
        first, saved, ready_a, ready_b = [str(int(self.product) + index) for index in range(4)]
        rows = [self.row(first), self.row(saved, 88), self.row(ready_a, 87), self.row(ready_b, 92)]
        with patch.object(browser_cdp, "_read_candidate_category_from_detail") as read:
            result = self.collect(rows, target=2, known=[saved])
        read.assert_not_called()
        self.assertCountEqual([row["productId"] for row in result["candidates"]], [ready_a, ready_b])
        self.assertEqual(result["categoryEnrichment"]["detailReadBudget"], 0)
        self.assertEqual(result["categoryEnrichment"]["detailDeferredCount"], 1)

    def test_three_reads_without_missing_evidence_defer_other_details(self):
        ids = [str(int(self.product) + index) for index in range(7)]
        rows = [self.row(pid) for pid in ids[:-1]] + [self.row(ids[-1], 88)]
        with patch.object(browser_cdp, "_read_candidate_category_from_detail", return_value={"categoryIds": []}) as read, \
                patch.object(browser_cdp, "_cached_detail_payload", side_effect=lambda _ctx, pid: self.payload(pid, 4.9)):
            result = self.collect(rows, target=5)
        self.assertEqual([call.args[2] for call in read.call_args_list], ids[:3])
        self.assertEqual([row["productId"] for row in result["candidates"]], [ids[-1]])
        enrichment = result["categoryEnrichment"]
        self.assertEqual(enrichment["detailAttemptedProductIds"], [])
        self.assertEqual(enrichment["detailDeferredCount"], 3)
        self.assertEqual(enrichment["detailLowYieldSources"], ["hotSpot"])
        self.assertEqual(enrichment["detailPendingProductIds"], ids[:3])
        with patch.object(browser_cdp, "_read_candidate_category_from_detail", return_value={"categoryIds": []}) as read, \
                patch.object(browser_cdp, "_cached_detail_payload", return_value=None):
            self.collect(rows, target=5, deferred=[*ids[:3], *reversed(ids[3:6])])
        self.assertEqual([call.args[2] for call in read.call_args_list], ids[:3])
        with patch.object(browser_cdp, "_read_candidate_category_from_detail", return_value={"categoryIds": []}) as read, \
                patch.object(browser_cdp, "_cached_detail_payload", return_value=None):
            self.collect(rows, target=5, deferred=[*reversed(ids[3:6]), *ids[:3]])
        self.assertEqual([call.args[2] for call in read.call_args_list], list(reversed(ids[3:6])))

    def test_rate_limit_returns_verified_rows_and_defers_only_detail_reads(self):
        first, limited, pending, list_verified, list_rejected = [
            str(int(self.product) + index) for index in range(5)
        ]
        rows = [self.row(first), self.row(limited), self.row(pending),
                self.row(list_verified, 90), self.row(list_rejected, 75)]
        evidence = {"source": "detail_response", "path": "/pc/selection/decision/pack_detail", "httpStatus": 429}
        rate_error = {"fatal": True, "reason": "BAIYING_RATE_LIMIT：百应商品详情触发频控",
                      "diagnostics": {"stopEvidence": evidence}}
        with patch.object(browser_cdp, "_read_candidate_category_from_detail",
                          side_effect=[{"categoryIds": []}, rate_error]) as read, \
                patch.object(browser_cdp, "_cached_detail_payload",
                             side_effect=lambda _ctx, pid: self.payload(pid)):
            result = self.collect(rows)
        self.assertEqual([call.args[2] for call in read.call_args_list], [first, limited])
        self.assertCountEqual([row["productId"] for row in result["candidates"]], [first, list_verified])
        enrichment = result["categoryEnrichment"]
        self.assertEqual(enrichment["detailAttemptedProductIds"], [first])
        self.assertEqual(enrichment["detailPendingProductIds"], [limited])
        self.assertEqual(enrichment["deferredProductIds"], [limited, pending])
        self.assertEqual(enrichment["detailRateLimitedProductId"], limited)
        limited_entry = next(item for item in enrichment["detailReadDiagnostics"] if item["productId"] == limited)
        self.assertEqual(limited_entry["stopEvidence"], evidence)

        with patch.object(browser_cdp, "_read_candidate_category_from_detail",
                          return_value={"categoryIds": []}) as read, \
                patch.object(browser_cdp, "_cached_detail_payload",
                             side_effect=lambda _ctx, pid: self.payload(pid)):
            resumed = self.collect(rows, skip=[first], deferred=[limited])
        self.assertEqual([call.args[2] for call in read.call_args_list], [pending, limited])
        self.assertCountEqual([row["productId"] for row in resumed["candidates"]], [pending, limited, list_verified])

    def test_pool_detail_network_error_defers_one_product_and_continues(self):
        next_product = str(int(self.product) + 1)
        network_error = self.read_page([(200, {"code": 11001, "msg": "当前网络不稳定，请稍后再试"})])
        with patch.object(browser_cdp, "_read_candidate_category_from_detail",
                          side_effect=[network_error, {"categoryIds": []}]) as read, \
                patch.object(browser_cdp, "_cached_detail_payload",
                             side_effect=lambda _context, pid: self.payload(pid) if pid == next_product else None):
            result = self.collect([self.row(self.product), self.row(next_product)])
        self.assertEqual([call.args[2] for call in read.call_args_list], [self.product, next_product])
        self.assertEqual([row["productId"] for row in result["candidates"]], [next_product])
        enrichment = result["categoryEnrichment"]
        self.assertNotIn("detailRateLimitedProductId", enrichment)
        self.assertEqual(enrichment["detailPendingProductIds"], [self.product])
        evidence = next(item for item in enrichment["detailReadDiagnostics"] if item["productId"] == self.product)
        self.assertEqual(evidence["stopEvidence"]["businessCode"], "11001")

    def test_permission_error_still_stops_candidate_collection(self):
        with patch.object(browser_cdp, "_read_candidate_category_from_detail", return_value={
            "fatal": True, "reason": "ACCOUNT_PERMISSION：没有访问权限",
        }):
            with self.assertRaisesRegex(RuntimeError, "ACCOUNT_PERMISSION"):
                self.collect([self.row(self.product)])

    def test_temporary_failure_is_retryable_and_never_reuses_previous_payload(self):
        row = self.row(self.product)
        browser_cdp._cache_detail_payload(self.context, self.product, self.payload(self.product))
        with patch.object(browser_cdp, "_read_candidate_category_from_detail", return_value={
            "categoryIds": [], "reason": "导航失败",
        }) as read:
            result = self.collect([row, row])
            self.assertEqual(read.call_count, 1)
            self.assertEqual(result["candidates"], [])
            saved = result["categoryEnrichment"]["detailAttemptedProductIds"]
            self.assertEqual(saved, [])
            with patch.object(browser_cdp, "_cached_detail_payload", return_value=self.payload(self.product)):
                recovered = self.collect([row], saved)
            self.assertEqual(read.call_count, 2)
            self.assertEqual([c["productId"] for c in recovered["candidates"]], [self.product])
            self.assertEqual(recovered["categoryEnrichment"]["detailAttemptedProductIds"], [self.product])

    def test_fatal_detail_cannot_be_replaced_by_verified_source_category(self):
        with patch.object(browser_cdp, "_read_candidate_category_from_detail", return_value={
            "categoryIds": [], "reason": "ACCOUNT_SWITCH_CAPTCHA：安全验证", "fatal": True,
        }) as read, patch.object(browser_cdp, "_cached_detail_payload") as cached:
            with self.assertRaisesRegex(RuntimeError, "ACCOUNT_SWITCH_CAPTCHA"):
                self.collect([self.row(self.product), self.row(str(int(self.product) + 1))])
            read.assert_called_once()
            cached.assert_not_called()

    def read_page(self, replies, *, document=200, state="logged_in", prompt=""):
        page = MagicMock()
        page.is_closed.return_value = False
        endpoint = "https://buyin.jinritemai.com/pc/selection/decision/pack_detail?product_id=" + self.product

        def navigate(url, **kwargs):
            page.url = url
            for status, payload in replies:
                request = MagicMock(resource_type="fetch", url=endpoint)
                response = MagicMock(url=endpoint, status=status, request=request,
                                     headers={"content-type": "application/json"})
                response.json.return_value = payload
                page.on.call_args.args[1](response)
            return MagicMock(status=document)

        page.goto.side_effect = navigate
        with patch.object(browser_cdp, "_create_background_page", return_value=page), \
                patch.object(browser_cdp, "_visible_baiying_prompt", return_value=(prompt, "")), \
                patch.object(browser_cdp, "_login_page_state", return_value={"state": state, "message": state}), \
                patch.object(browser_cdp, "DETAIL_CATEGORY_READ_TIMEOUT_SECONDS", 0.01):
            result = browser_cdp._read_candidate_category_from_detail(
                self.context, self.row(self.product), self.product, [])
        page.goto.assert_called_once()
        page.close.assert_called_once()
        return result

    def test_http_and_business_stops_override_matching_product(self):
        good = self.payload(self.product)
        for status, code, message, expected in (
            (429, 0, "", "BAIYING_RATE_LIMIT"), (401, 0, "", "ACCOUNT_SWITCH_LOGIN"),
            (200, 429, "", "BAIYING_RATE_LIMIT"),
            (403, 0, "", "ACCOUNT_PERMISSION"), (200, -2, "用户未登录", "ACCOUNT_SWITCH_LOGIN"),
            (200, 11001, "当前网络不稳定", "BAIYING_NETWORK_ERROR"),
            (200, 11001, "请求频繁", "BAIYING_RATE_LIMIT"),
            (200, 11001, "", "BAIYING_11001_UNCONFIRMED"),
            (200, 1, "安全验证", "ACCOUNT_SWITCH_CAPTCHA"), (200, 1, "无权限", "ACCOUNT_PERMISSION"),
        ):
            with self.subTest(status=status, message=message):
                result = self.read_page([(200, good), (status, {**good, "code": code, "msg": message})])
                self.assertTrue(result.get("fatal"), result)
                self.assertIn(expected, result["reason"])
                self.assertIsNone(browser_cdp._cached_detail_payload(self.context, self.product))
                evidence = result["diagnostics"]["stopEvidence"]
                self.assertEqual(evidence["source"], "detail_response")
                self.assertEqual(evidence["path"], "/pc/selection/decision/pack_detail")
                self.assertEqual(evidence["httpStatus"], status)
                self.assertEqual(evidence["businessCode"], str(code))

    def test_ambiguous_detail_wording_does_not_trigger_rate_limit(self):
        for message in ("限流和冷却说明", "未触发频控", "请求频繁提示配置", "当前网络不稳定，请稍后再试"):
            with self.subTest(message=message):
                result = self.read_page([(200, {"code": 10008, "msg": message})])
                self.assertFalse(result.get("fatal"))
                self.assertNotIn("stopEvidence", result["diagnostics"])
                self.assertIsNone(browser_cdp._cached_detail_payload(self.context, self.product))

        good = {**self.payload(self.product), "msg": "请求频繁"}
        result = self.read_page([(200, good)])
        self.assertFalse(result.get("fatal"))
        self.assertEqual(browser_cdp._cached_detail_payload(self.context, self.product), good)

    def test_explicit_detail_rate_limit_takes_priority_over_an_earlier_network_error(self):
        result = self.read_page([(200, {"code": 11001, "msg": "当前网络不稳定"}), (429, {})])
        self.assertIn("BAIYING_RATE_LIMIT", result["reason"])
        self.assertEqual(result["diagnostics"]["stopEvidence"]["httpStatus"], 429)

    def test_document_login_and_challenge_stop_even_with_valid_metrics(self):
        for options, expected in (({"document": 429}, "BAIYING_RATE_LIMIT"),
                                  ({"state": "login_required"}, "ACCOUNT_SWITCH_LOGIN"),
                                  ({"prompt": "manual_verification"}, "ACCOUNT_SWITCH_CAPTCHA")):
            with self.subTest(options=options):
                result = self.read_page([(200, self.payload(self.product))], **options)
                self.assertTrue(result.get("fatal"))
                self.assertIn(expected, result["reason"])
                self.assertIsNone(browser_cdp._cached_detail_payload(self.context, self.product))
                if "document" in options:
                    evidence = result["diagnostics"]["stopEvidence"]
                    self.assertEqual(evidence["source"], "navigation_response")
                    self.assertEqual(evidence["httpStatus"], 429)

    def test_unconfirmed_or_wrong_detail_does_not_supply_metrics(self):
        good = self.payload(self.product)
        for payload in ({"data": good["data"]}, {**good, "code": 1234}, {**good, "msg": "网络错误"},
                        self.payload(self.product + "5"),
                        {"code": 0, "data": {**good["data"], "promotion_id": "999999999999"}}):
            with self.subTest(keys=list(payload)):
                result = self.read_page([(200, payload)])
                self.assertFalse(result.get("fatal"))
                self.assertIsNone(browser_cdp._cached_detail_payload(self.context, self.product))
        self.read_page([(200, good)])
        self.assertEqual(browser_cdp._cached_detail_payload(self.context, self.product), good)

    def test_unverified_source_does_not_spend_a_detail_request(self):
        row = self.row(self.product)
        row["_sourceCategory"]["selectionConfirmed"] = False
        with patch.object(browser_cdp, "_read_candidate_category_from_detail") as read:
            result = self.collect([row])
        read.assert_not_called()
        self.assertEqual(result["candidates"], [])
        self.assertEqual(result["categoryEnrichment"]["detailReadProductIds"], [])

    def test_partial_or_wrong_scale_evidence_stays_retryable(self):
        with patch.object(browser_cdp, "_read_candidate_category_from_detail", return_value={"categoryIds": []}), \
                patch.object(browser_cdp, "_cached_detail_payload", return_value=self.payload(self.product, 4.9)):
            result = self.collect([self.row(self.product)])
        self.assertFalse(result["candidates"])
        self.assertEqual(result["categoryEnrichment"]["detailAttemptedProductIds"], [])
        self.assertEqual(result["categoryEnrichment"]["detailPendingProductIds"], [self.product])

    def test_offline_chrome_late_matching_response_and_stop_signals(self):
        chrome = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
        if not chrome.is_file():
            self.skipTest("本机未安装隔离浏览器")
        with browser_cdp.sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=str(chrome), headless=True)
            try:
                for scenario, stop in (("late", ""), ("network", "BAIYING_NETWORK_ERROR"),
                                       ("rate", "BAIYING_RATE_LIMIT"), ("visible_rate", "BAIYING_RATE_LIMIT"),
                                       ("permission", "ACCOUNT_PERMISSION")):
                    with self.subTest(scenario=scenario):
                        context = browser.new_context(service_workers="block")
                        calls = []
                        html = """<meta charset="utf-8"><body>NOTICE</body><script>
                        async function read(step) {
                          await fetch('/pc/selection/decision/pack_detail?step=' + step);
                        }
                        read('first').then(() => {NEXT});</script>"""
                        notice = {
                            "permission": "没有访问权限", "visible_rate": "您的请求过于频繁，请稍后再试",
                        }.get(scenario, "百应选品")
                        html = html.replace("NOTICE", notice)
                        html = html.replace("NEXT", "setTimeout(() => read('second'), 350);" if scenario == "late" else "")

                        def route_request(route):
                            if route.request.resource_type == "document":
                                calls.append("document")
                                route.fulfill(content_type="text/html", body=html)
                            elif "/pc/selection/decision/pack_detail?" in route.request.url:
                                step = route.request.url.split("step=")[-1]
                                calls.append(step)
                                if scenario == "rate":
                                    route.fulfill(status=429, body="")
                                elif scenario == "network":
                                    route.fulfill(json={"code": 11001, "msg": "网络不稳定"})
                                else:
                                    wrong = scenario == "late" and step == "first"
                                    route.fulfill(json=self.payload(self.product + "5" if wrong else self.product))
                            else:
                                route.abort()

                        context.route("**/*", route_request)
                        try:
                            with patch.object(browser_cdp, "_create_background_page", side_effect=lambda ctx, _: ctx.new_page()):
                                result = browser_cdp._read_candidate_category_from_detail(
                                    context, self.row(self.product), self.product, [])
                            cached = browser_cdp._cached_detail_payload(context, self.product)
                            if stop:
                                self.assertTrue(result.get("fatal"), result)
                                self.assertIn(stop, result["reason"])
                                self.assertIsNone(cached)
                                self.assertEqual(calls, ["document", "first"])
                                 if scenario == "visible_rate":
                                     self.assertEqual(result["diagnostics"]["stopEvidence"]["source"], "visible_prompt")
                            else:
                                self.assertEqual(cached, self.payload(self.product))
                                self.assertEqual(calls, ["document", "first", "second"])
                            self.assertEqual(context.pages, [])
                            print(f"隔离 Chrome {scenario} {calls}，结果 {stop or '精确商品匹配'}")
                        finally:
                            browser_cdp._DETAIL_PAYLOAD_CACHE.pop((id(context), self.product), None)
                            context.close()
            finally:
                browser.close()


class SelectionCandidateFilterTests(unittest.TestCase):
    def settings(self, **overrides):
        value = {
            "candidateLimit": 5,
            "commissionRateRule": "minimum",
            "selectionMode": "general",
            "categoryMode": "auto",
            "categorySelection": {"level1": [], "level2": [], "level3": []},
            "excludedCategorySelection": {"level1": [], "level2": [], "level3": []},
            "filters": {"delivery": {}, "product": {}, "features": []},
            "poolPriority": [],
            "poolFallback": True,
            "sources": {"hotSpotEnabled": True, "allianceRankEnabled": True, "priority": ["hotSpot", "allianceRank"]},
            "thresholds": {"commissionRate": 10, "experienceScore": 4.5},
            "trendPreference": "不限走势",
            "categoryTree": [],
        }
        value.update(overrides)
        return value

    def rank_page(self, unlimited_labels: set[str]):
        page = MagicMock()
        locators = {}
        for label in {"爆款榜", "昨日", *unlimited_labels}:
            option = MagicMock()
            option.is_visible.return_value = True
            option.evaluate.return_value = True
            locator = MagicMock()
            locator.count.return_value = 1
            locator.nth.return_value = option
            locator.first = option
            locators[label] = locator
        missing = MagicMock()
        missing.count.return_value = 0
        page.get_by_text.side_effect = lambda label, exact=True: locators.get(label, missing)
        return page

    def test_rank_accepts_both_unlimited_carrier_page_labels(self):
        for page_label in ("不限载体", "不限体裁"):
            with self.subTest(page_label=page_label):
                page = self.rank_page({page_label})
                selected = browser_cdp._select_rank_source_options(page, {
                    "sources": {"rankBoard": "爆款榜", "rankPeriod": "昨日", "rankCarrier": "不限载体"}
                })
                self.assertEqual(selected, {
                    "rankBoard": "爆款榜", "rankPeriod": "昨日", "rankCarrier": "不限载体"
                })

    def test_rank_rejects_ambiguous_unlimited_carrier_controls(self):
        page = self.rank_page({"不限载体", "不限体裁"})
        with self.assertRaisesRegex(browser_cdp.RecoverablePrioritySourceReadError, "控件未唯一定位"):
            browser_cdp._select_rank_source_options(page, {
                "sources": {"rankBoard": "爆款榜", "rankPeriod": "昨日", "rankCarrier": "不限载体"}
            })

    def test_rank_price_uses_verified_cents_and_rejects_missing_price(self):
        row = promotion_row("rank-price", ("4", "100", "200"), 15, 4.8)
        self.assertFalse(browser_cdp._rank_row_matches_price(row, "10-50"))
        row["base_model"]["marketing_info"] = {"price_desc": {"price": {"origin": 990}}}
        self.assertEqual(browser_cdp._rank_row_price_yuan(row), 9.9)
        self.assertFalse(browser_cdp._rank_row_matches_price(row, "10-50"))
        row["base_model"]["marketing_info"]["price_desc"]["price"]["origin"] = 1050
        self.assertTrue(browser_cdp._rank_row_matches_price(row, "10-50"))
        self.assertFalse(browser_cdp._rank_row_matches_price(row, "1-10"))
        self.assertTrue(browser_cdp._rank_row_matches_price(row, "不限"))

    def test_rank_platform_thresholds_never_narrow_beyond_local_minimum(self):
        self.assertEqual(browser_cdp._rank_commission_platform_floor(
            self.settings(thresholds={"commissionRate": 15, "commissionRateMax": 40})
        ), "≥10%")
        self.assertEqual(browser_cdp._rank_commission_platform_floor(
            self.settings(thresholds={"commissionRate": None, "commissionRateMax": 40})
        ), "不限")
        self.assertEqual(browser_cdp._rank_experience_platform_floor(
            self.settings(thresholds={"experienceScore": 4.5})
        ), "不限")
        self.assertEqual(browser_cdp._rank_experience_platform_floor(
            self.settings(thresholds={"experienceScore": 85})
        ), "≥85")

    def test_rank_tabs_require_unique_official_category_id(self):
        page = MagicMock()
        page.evaluate.return_value = [
            {"index": 0, "name": "全部", "categoryId": "", "selected": True},
            {"index": 1, "name": "服饰内衣", "categoryId": "", "selected": False},
        ]
        tree = [{"id": "4", "children": [{"id": "100", "children": [{"id": "201"}]}]}]
        mapped = browser_cdp._source_category_tabs(page, "allianceRank", tree, {"服饰内衣": {"4"}})
        self.assertEqual(mapped[1]["categoryIds"], ["4"])
        self.assertEqual(mapped[1]["status"], "mapped")
        ambiguous = browser_cdp._source_category_tabs(page, "allianceRank", tree, {"服饰内衣": {"4", "5"}})
        self.assertEqual(ambiguous[1]["status"], "unresolved")

    def test_commission_confirm_click_waits_for_stable_button(self):
        page = MagicMock()
        confirm = MagicMock()
        confirm.is_visible.return_value = True
        confirm.is_enabled.return_value = True
        confirm.bounding_box.return_value = {"x": 10, "y": 20, "width": 60, "height": 24}
        browser_cdp._click_filter_confirm_stably(page, confirm)
        confirm.scroll_into_view_if_needed.assert_called_once()
        confirm.click.assert_called_once_with(timeout=2500, no_wait_after=True)

    def test_commission_confirm_accepts_applied_chip_after_click_timeout(self):
        page = MagicMock()
        confirm = MagicMock()
        confirm.is_visible.return_value = True
        confirm.is_enabled.return_value = True
        confirm.bounding_box.return_value = {"x": 10, "y": 20, "width": 60, "height": 24}
        confirm.click.side_effect = TimeoutError("element is not stable after click")
        browser_cdp._click_filter_confirm_stably(page, confirm, confirmation_check=lambda: True)
        confirm.click.assert_called_once_with(timeout=2500, no_wait_after=True)

    def test_commission_confirm_does_not_reclick_when_popup_state_is_unknown(self):
        page = MagicMock()
        confirm = MagicMock()
        confirm.click.side_effect = TimeoutError("element is not stable after click")
        with patch.object(browser_cdp, "_wait_filter_confirm_stable"), \
             patch.object(browser_cdp, "_wait_filter_dropdown_closed", side_effect=browser_cdp.PlaywrightTimeoutError("popup remains open")):
            with self.assertRaises(browser_cdp.CommissionFilterUnconfirmed):
                browser_cdp._click_filter_confirm_stably(page, confirm)
        confirm.click.assert_called_once_with(timeout=2500, no_wait_after=True)

    def test_filter_chip_readback_uses_keyword_arg_and_only_swallows_timeout(self):
        for readback in (browser_cdp._wait_filter_applied_chip, browser_cdp._wait_filter_summary_text):
            with self.subTest(readback=readback.__name__):
                class KeywordOnlyPage:
                    def __init__(self, error=None):
                        self.error = error
                        self.arg = None

                    def wait_for_function(self, expression, *, arg=None, timeout=None, polling=None):
                        self.arg = arg
                        if self.error is not None:
                            raise self.error

                page = KeywordOnlyPage()
                self.assertTrue(readback(page, "佣金区间", "10%-50%", timeout_ms=350))
                self.assertEqual(page.arg, {"label": "佣金区间", "value": "10%-50%"})
                self.assertFalse(readback(
                    KeywordOnlyPage(browser_cdp.PlaywrightTimeoutError("result chip missing")),
                    "佣金区间", "10%-50%", timeout_ms=350,
                ))
                with self.assertRaises(TypeError):
                    readback(KeywordOnlyPage(TypeError("invalid Playwright call")), "佣金区间", "10%-50%")

    def test_commission_range_reuses_verified_result_chip_without_reopening_menu(self):
        page = MagicMock()
        with patch.object(browser_cdp, "_wait_filter_dropdown_closed"), \
             patch.object(browser_cdp, "_wait_filter_summary_text", return_value=True) as summary, \
             patch.object(browser_cdp, "_open_filter_dropdown") as open_menu:
            browser_cdp._apply_square_commission_range(
                page, self.settings(thresholds={"commissionRate": 10, "commissionRateMax": 50})
            )
        summary.assert_called_once_with(page, "佣金区间", "10%-50%", timeout_ms=350)
        open_menu.assert_not_called()

    def test_commission_range_rejects_confirm_without_result_chip(self):
        page = MagicMock()
        page.is_closed.return_value = False
        minimum = MagicMock()
        minimum.count.return_value = 1
        minimum.input_value.return_value = "10"
        maximum = MagicMock()
        maximum.count.return_value = 1
        maximum.input_value.return_value = "50"
        menu = MagicMock()
        menu.locator.side_effect = [minimum, maximum]
        menu.get_by_text.return_value.count.return_value = 1
        with patch.object(browser_cdp, "_wait_filter_dropdown_closed"), \
             patch.object(browser_cdp, "_wait_filter_summary_text", return_value=False), \
             patch.object(browser_cdp, "_open_filter_dropdown", return_value=(MagicMock(), menu)), \
             patch.object(browser_cdp, "_click_filter_confirm_stably") as click_confirm, \
             patch.object(browser_cdp, "_close_filter_dropdown"):
            with self.assertRaises(browser_cdp.CommissionFilterUnconfirmed):
                browser_cdp._apply_square_commission_range(
                    page, self.settings(thresholds={"commissionRate": 10, "commissionRateMax": 50})
                )
        click_confirm.assert_called_once()

    def test_commission_range_accepts_result_chip_after_click_timeout(self):
        page = MagicMock()
        page.is_closed.return_value = False
        minimum = MagicMock()
        minimum.count.return_value = 1
        minimum.input_value.return_value = "10"
        maximum = MagicMock()
        maximum.count.return_value = 1
        maximum.input_value.return_value = "50"
        menu = MagicMock()
        menu.locator.side_effect = [minimum, maximum]
        menu.get_by_text.return_value.count.return_value = 1
        with patch.object(browser_cdp, "_wait_filter_dropdown_closed"), \
             patch.object(browser_cdp, "_wait_filter_summary_text", side_effect=[False, True]), \
             patch.object(browser_cdp, "_open_filter_dropdown", return_value=(MagicMock(), menu)), \
             patch.object(browser_cdp, "_click_filter_confirm_stably", side_effect=browser_cdp.CommissionFilterUnconfirmed("click timeout")) as click_confirm, \
             patch.object(browser_cdp, "_close_filter_dropdown"):
            browser_cdp._apply_square_commission_range(
                page, self.settings(thresholds={"commissionRate": 10, "commissionRateMax": 50})
            )
        click_confirm.assert_called_once()

    def test_unconfirmed_square_source_is_skipped_without_marking_collection_failed(self):
        settings = self.settings(
            _visibleSourcesOnly=True, _candidatePoolCollectOnly=True,
            sources={"hotSpotEnabled": False, "allianceRankEnabled": False, "selectionSquareEnabled": True, "priority": []},
        )
        with patch.object(browser_cdp, "_collect_priority_source_ids", return_value=({}, [], [], {})), \
             patch.object(browser_cdp, "_collect_selection_square_rows", side_effect=browser_cdp.CommissionFilterUnconfirmed("COMMISSION_FILTER_UNCONFIRMED")):
            result = browser_cdp.apply_settings_and_collect_candidates(MagicMock(), settings)
        self.assertTrue(result["ok"])
        self.assertEqual(result["candidateCount"], 0)
        self.assertEqual(result["prioritySourceResults"][-1]["status"], "skipped")
        self.assertIn("COMMISSION_FILTER_UNCONFIRMED", result["prioritySourceResults"][-1]["detail"])

    def test_source_policies_apply_shared_thresholds_to_hotspot_and_rank(self):
        rows = {
            "hotSpot": [promotion_row("hot-good", ("1", "201", "301"), 12, 4.8)],
            "allianceRank": [promotion_row("rank-bad", ("1", "201", "302"), 5, 4.8)],
            "selectionSquare": [promotion_row("square-blocked", ("1", "202", "309"), 10, 4.9)],
        }
        for source_rows in rows.values():
            for row in source_rows:
                category = row["base_model"]["product_info"].get("category", {})
                category_ids = [category[key] for key in ("first", "second", "third")]
                row["_sourceCategory"] = {
                    "categoryIds": category_ids,
                    "id": category_ids[-1],
                    "level": 3,
                    "selected": True,
                    "selectionConfirmed": True,
                }
        membership = {key: {row["product_id"] for row in values} for key, values in rows.items()}
        result = browser_cdp._visible_source_candidate_result(
            None,
            rows,
            membership,
            [{"sourceKey": key, "label": key, "status": "read", "productCount": len(values)} for key, values in rows.items()],
            rows["selectionSquare"],
            {},
            [],
            self.settings(
                excludedCategorySelection={"level1": [], "level2": [], "level3": ["202__RC_CASCADER_SPLIT__309"]},
                categoryTree=[{"id": "1", "children": [
                    {"id": "201", "children": [{"id": "301"}, {"id": "302"}]},
                    {"id": "202", "children": [{"id": "309"}]},
                ]}],
            ),
        )
        self.assertEqual([item["productId"] for item in result["candidates"]], ["hot-good"])
        rejected = {item["productId"]: item for item in result["rejectedCandidates"]}
        self.assertIn("rank-bad", rejected)
        self.assertIn("佣金率 5 低于设定下限 10", rejected["rank-bad"]["thresholdReasons"])
        self.assertIn("square-blocked", rejected)
        self.assertEqual(rejected["square-blocked"]["categoryStatus"], "unknown")
        self.assertTrue(rejected["square-blocked"]["thresholdReasons"])
        self.assertEqual(result["candidates"][0]["sourceKey"], "hotSpot")
        self.assertEqual(result["candidates"][0]["sourcePolicy"], "hotspot_category_and_shared_threshold_recheck")

    def test_missing_threshold_is_not_silently_allowed_after_detail_failure(self):
        rows = {"allianceRank": [promotion_row("missing", ("1", "201", "301"), None, None)]}
        membership = {"allianceRank": {"missing"}}
        with patch.object(browser_cdp, "_read_candidate_category_from_detail", return_value={
            "productId": "missing", "categoryIds": [], "reason": "DETAIL_UNAVAILABLE"
        }), patch.object(browser_cdp, "_cached_detail_payload", return_value=None):
            result = browser_cdp._visible_source_candidate_result(
                type("FakePage", (), {"context": object()})(),
                rows,
                membership,
                [{"sourceKey": "allianceRank", "label": "榜单", "status": "read", "productCount": 1}],
                [],
                {},
                [],
                {**self.settings(), "excludedCategorySelection": {"level1": [], "level2": [], "level3": []}},
            )
        self.assertEqual(result["candidates"], [])
        reasons = result["rejectedCandidates"][0]["thresholdReasons"]
        self.assertIn("缺少佣金率实测数据，无法核验设定区间", reasons)
        self.assertIn("缺少体验分实测数据，无法核验阈值 4.5", reasons)

    def test_hotspot_rejects_candidates_below_shared_commission_and_experience_thresholds(self):
        row = promotion_row("hot-low", ("1", "201", "301"), 1, 2.0)
        candidates, _messages, rejected = browser_cdp._candidate_rows_by_source_policy(
            {"hotSpot": [row]}, {"hotSpot": {"hot-low"}}, self.settings(), 20,
        )
        self.assertEqual(candidates, [])
        self.assertEqual([item["productId"] for item in rejected], ["hot-low"])
        self.assertIn("佣金率 1 低于设定下限 10", rejected[0]["thresholdReasons"])
        self.assertIn("体验分 2 低于设定阈值 4.5", rejected[0]["thresholdReasons"])

    def test_rank_keeps_configured_thresholds_while_square_rechecks_them_locally(self):
        rank = promotion_row("rank-low", ("1", "201", "301"), 5, 4.8)
        square = promotion_row("square-low", ("1", "201", "302"), 5, 4.8)
        candidates, _messages, rejected = browser_cdp._candidate_rows_by_source_policy(
            {"allianceRank": [rank], "selectionSquare": [square]},
            {"allianceRank": {"rank-low"}, "selectionSquare": {"square-low"}},
            self.settings(), 20,
        )
        self.assertEqual(candidates, [])
        self.assertEqual({item["productId"] for item in rejected}, {"rank-low", "square-low"})

    def test_detail_metrics_are_written_back_to_common_candidate_shape(self):
        row = promotion_row("detail", ("1", "201", "301"), None, None)
        payload = {"fixture": True}
        with patch.object(browser_cdp, "_detail_metrics", return_value={
            "productId": "detail",
            "error": "",
            "metrics": {
                "commissionRate": 22,
                "experienceScore": 4.7,
                "salesCount": 100,
            },
        }):
            browser_cdp._merge_detail_metrics_into_promotion_row(row, payload, "detail")
        metrics = browser_cdp._promotion_row_metric_values(row)
        self.assertEqual(metrics["commissionRate"], 22)
        self.assertEqual(metrics["experienceScore"], 4.7)
        self.assertEqual(metrics["salesCount"], 100)
        self.assertEqual(row["_detailMetricKeys"], ["commissionRate", "experienceScore", "salesCount"])

    def test_zero_and_partial_category_cannot_become_exact(self):
        tree = [{"id": "1", "children": [{"id": "201", "children": [{"id": "301"}]}]}]
        invalid = promotion_row("invalid", ("1", "201", "0"), 9, 4.8)
        self.assertEqual(browser_cdp._row_category_evidence(invalid, "invalid", tree, "material_list")["status"], "unknown")
        partial = promotion_row("partial", None, 9, 4.8)
        partial["category_id"] = "301"
        self.assertEqual(browser_cdp._row_category_evidence(partial, "partial", tree, "material_list")["categoryIds"], [
            "1", "201", "201__RC_CASCADER_SPLIT__301"
        ])
        partial["category_id"] = "0"
        self.assertEqual(browser_cdp._row_category_evidence(partial, "partial", tree, "material_list")["status"], "unknown")

    def test_material_list_path_and_source_tab_id_use_category_tree(self):
        tree = [{"id": "1", "children": [{"id": "201", "children": [{"id": "301"}]}]}]
        row = promotion_row("exact", None, 8, 4.8)
        row["categoryPath"] = "1,201,301"
        evidence = browser_cdp._row_category_evidence(row, "exact", tree, "material_list")
        self.assertEqual(evidence["status"], "known")
        self.assertEqual(evidence["categorySource"], "material_list")
        self.assertEqual(evidence["categoryIds"], ["1", "201", "201__RC_CASCADER_SPLIT__301"])
        page = type("FakePage", (), {"evaluate": lambda self, script, *args: [
            {"index": 0, "name": "分类", "categoryId": "1", "selected": True}
        ]})()
        tabs = browser_cdp._source_category_tabs(page, "hotSpot", tree)
        self.assertEqual(tabs[0]["categoryIds"], ["1"])
        self.assertEqual(tabs[0]["level"], 1)
        named_tree = [{"id": "1", "name": "分类", "children": []}]
        name_only_page = type("NameOnlyPage", (), {"evaluate": lambda self, script, *args: [
            {"index": 0, "name": "分类", "categoryId": "", "selected": False}
        ]})()
        name_only_tabs = browser_cdp._source_category_tabs(name_only_page, "hotSpot", named_tree)
        self.assertEqual(name_only_tabs[0]["status"], "unresolved")
        self.assertEqual(name_only_tabs[0]["categoryIds"], [])

    def test_general_square_category_paths_skip_excluded_levels_before_query(self):
        settings = self.settings(
            excludedCategorySelection={"level1": ["2"], "level2": [], "level3": ["101__RC_CASCADER_SPLIT__302"]},
            categoryTree=[
                {"id": "1", "children": [
                    {"id": "101", "children": [{"id": "301"}, {"id": "302"}]},
                    {"id": "102", "children": [{"id": "303"}]},
                ]},
                {"id": "2", "children": [{"id": "201", "children": [{"id": "401"}]}]},
            ],
        )
        self.assertEqual(
            browser_cdp._selection_square_allowed_category_paths(settings),
            [("1", "102")],
        )

    def test_filter_conditions_are_applied_before_category_selection(self):
        page = MagicMock()
        page.get_by_text.return_value.count.return_value = 0
        events: list[str] = []
        settings = self.settings(
            filters={"delivery": {}, "product": {"商家体验分": ["80分以上"]}, "features": []},
            filterCatalog={"filters": {"商家体验分": []}, "features": []},
            categorySelection={"level1": ["1"], "level2": ["101"], "level3": ["101__RC_CASCADER_SPLIT__301"]},
            thresholds={"commissionRate": 10},
        )
        with patch.object(browser_cdp, "_page_applied_filter_signature", return_value=""), \
             patch.object(browser_cdp, "_apply_configured_filter_field", side_effect=lambda *args: events.append("field")), \
             patch.object(browser_cdp, "_apply_square_commission_range", side_effect=lambda *args: events.append("commission")), \
             patch.object(browser_cdp, "apply_category_settings", side_effect=lambda *args, **kwargs: events.append("category") or []):
            browser_cdp.apply_filter_settings(page, settings)
        self.assertEqual(events, ["field", "commission", "category"])

    def test_general_square_collects_allowed_categories_one_by_one(self):
        page = MagicMock()
        page.url = browser_cdp.BAIYING_SELECTION_SQUARE_SOURCE[1]
        settings = self.settings(
            _candidatePoolScrollSteps=1,
            categoryTree=[
                {"id": "1", "children": [
                    {"id": "101", "children": [{"id": "301"}, {"id": "302"}]},
                    {"id": "102", "children": [{"id": "303"}]},
                ]},
                {"id": "2", "children": [{"id": "201", "children": [{"id": "401"}]}]},
            ],
            excludedCategorySelection={"level1": ["2"], "level2": [], "level3": ["101__RC_CASCADER_SPLIT__302"]},
        )
        seen: list[dict[str, list[str]]] = []

        def collect(_page, query_settings, **_kwargs):
            selection = query_settings["categorySelection"]
            seen.append(selection)
            return {"candidates": [{"productId": str(len(seen)), "title": "商品"}]}

        with patch.object(browser_cdp, "_visible_baiying_prompt", return_value=("", "")), \
             patch.object(browser_cdp, "_apply_one_category_and_collect_candidates", side_effect=collect), \
             patch.object(browser_cdp, "_page_applied_filter_signature", return_value=""), \
             patch.object(browser_cdp, "_can_reuse_applied_non_category_filters", return_value=True), \
             patch.object(browser_cdp, "_get_cached_material_list", return_value={
                 "data": {"summary_promotions": [{"product_id": "1", "title": "商品"}]}
             }), \
             patch.object(browser_cdp, "_rendered_material_payload", return_value={}), \
             patch.object(browser_cdp, "_promotion_items", side_effect=lambda payload: payload["data"]["summary_promotions"]), \
             patch.object(browser_cdp, "_scroll_selection_square_rows", return_value=([], [], False)), \
             patch.object(browser_cdp, "_row_category_evidence", return_value={"status": "known", "categoryIds": ["1", "102", "102__RC_CASCADER_SPLIT__303"]}):
            rows, _result = browser_cdp._collect_selection_square_rows(page, settings)

        self.assertEqual(seen, [{
            "level1": ["1"], "level2": ["102"], "level3": []
        }])
        self.assertEqual([row["product_id"] for row in rows], ["1"])
        self.assertEqual(rows[0]["_categoryEvidence"]["categoryIds"], ["1", "102", "102__RC_CASCADER_SPLIT__303"])
        self.assertEqual(rows[0]["_sourceCategory"]["selectionConfirmed"], True)

    def test_square_retains_previous_category_when_next_traffic_boost_click_fails(self):
        page = MagicMock()
        page.url = browser_cdp.BAIYING_SELECTION_SQUARE_SOURCE[1]
        settings = self.settings(
            _candidatePoolCollectOnly=True,
            categoryTree=[
                {"id": str(root), "children": [
                    {"id": str(root * 100 + 1), "children": [{"id": str(root * 100 + 2)}]}
                ]} for root in range(1, 4)
            ],
        )
        error = RuntimeError("CATEGORY_FILTER_APPLY_FAILED：流量助推双选未完成。流量助推控件被遮挡或不可用，未点击")
        payload = {"data": {"summary_promotions": [promotion_row("123456789", None, 18, 90)]}}
        with patch.object(browser_cdp, "_visible_baiying_prompt", return_value=("", "")), \
             patch.object(browser_cdp, "_apply_one_category_and_collect_candidates",
                          side_effect=[{"candidates": []}, error]) as query, \
             patch.object(browser_cdp, "_page_applied_filter_signature", return_value=""), \
             patch.object(browser_cdp, "_get_cached_material_list", return_value=payload), \
             patch.object(browser_cdp, "_scroll_selection_square_rows", return_value=([], [], False)):
            rows, source = browser_cdp._collect_selection_square_rows(page, settings)

        self.assertEqual(query.call_count, 2)
        self.assertEqual([row["product_id"] for row in rows], ["123456789"])
        self.assertEqual(source["categoryTabNextOffset"], 1)
        self.assertIn("1 个类目待补采", source["readError"])
        self.assertIn("控件被遮挡", source["readError"])

    def test_material_list_login_business_error_is_recorded_separately(self):
        collector = browser_cdp._MaterialListCollector(self.settings())
        request = MagicMock()
        request.url = "https://buyin.jinritemai.com/pc/selection/common/material_list"
        response = MagicMock()
        response.url = request.url
        response.request = request
        response.status = 200
        response.json.return_value = {"code": -2, "msg": "用户未登录"}
        collector.on_request(request)
        collector.on_response(response)
        self.assertIsNotNone(collector.login_error_since(0))
        self.assertEqual(collector.login_error_since(0)[1], -2)
        self.assertEqual(collector.successes, [])

    def test_rank_source_scans_allowed_category_paths_without_total_board(self):
        settings = self.settings(
            candidateLimit=1,
            _candidatePoolCollectOnly=True,
            _quotaCategoryPath=[],
            _collectorSourceKey="allianceRank",
            categoryTree=[{"id": "1", "children": [{"id": "101", "children": [{"id": "301"}]}]}],
            excludedCategorySelection={"level1": [], "level2": [], "level3": []},
            sources={"hotSpotEnabled": True, "allianceRankEnabled": True, "priority": ["hotSpot", "allianceRank"]},
        )
        seen: list[list[str]] = []

        def read_source(_page, source_key, _tree, category_tab=None, settings=None):
            self.assertEqual(source_key, "allianceRank")
            self.assertIsNone(category_tab)
            path = list(settings.get("_sourceCategoryPath") or [])
            seen.append(path)
            row = promotion_row("123456789", None, 12, 4.8)
            row["_sourceCategory"] = {"categoryIds": path, "id": path[-1], "level": len(path), "selected": True}
            return {"123456789"}, [row], {"readAt": "2026-11-17T00:00:00", "pagePath": "/rank"}

        with patch.object(browser_cdp, "_read_priority_source_product_ids", side_effect=read_source):
            membership, _warnings, results, candidates = browser_cdp._collect_priority_source_ids(object(), settings)
        self.assertEqual(seen, [["1"]])
        self.assertEqual(membership["allianceRank"], {"123456789"})
        self.assertEqual(candidates["allianceRank"][0]["_sourceCategories"][0]["categoryIds"], seen[0])
        self.assertEqual(results[0]["categoryTabTotal"], 1)

    def test_hotspot_third_exclusion_skips_the_entire_first_level_branch(self):
        settings = self.settings(
            candidateLimit=1,
            _candidatePoolCollectOnly=True,
            _quotaCategoryPath=[],
            _collectorSourceKey="hotSpot",
            categoryTree=[
                {"id": "1", "children": [
                    {"id": "101", "children": [{"id": "301"}]},
                    {"id": "102", "children": [{"id": "302"}]},
                ]},
                {"id": "2", "children": [{"id": "201", "children": [{"id": "401"}]}]},
            ],
            excludedCategorySelection={"level1": [], "level2": [], "level3": ["101__RC_CASCADER_SPLIT__301"]},
            sources={"hotSpotEnabled": True, "allianceRankEnabled": False, "priority": ["hotSpot"]},
        )
        calls: list[dict] = []

        def read_source(_page, source_key, _tree, category_tab=None, settings=None):
            calls.append({"source": source_key, "tab": category_tab, "path": settings.get("_sourceCategoryPath") if settings else None})
            if category_tab is None:
                return set(), [], {"sourceCategoryTabs": [{
                    "index": 0, "name": "类目1", "categoryId": "1", "categoryIds": ["1"],
                    "level": 1, "status": "mapped", "selected": False,
                }, {
                    "index": 1, "name": "类目2", "categoryId": "2", "categoryIds": ["2"],
                    "level": 1, "status": "mapped", "selected": False,
                }]}
            row = promotion_row("123456789", None, 12, 4.8)
            row["_sourceCategory"] = {"categoryIds": category_tab["categoryIds"], "id": category_tab["categoryIds"][-1], "level": len(category_tab["categoryIds"]), "selected": True}
            return {"123456789"}, [row], {"readAt": "2026-11-17T00:00:00", "pagePath": "/hot"}

        with patch.object(browser_cdp, "_read_priority_source_product_ids", side_effect=read_source):
            membership, _warnings, results, candidates = browser_cdp._collect_priority_source_ids(object(), settings)
        self.assertEqual(calls[1]["path"], ["2"])
        self.assertEqual(membership["hotSpot"], {"123456789"})
        self.assertEqual(candidates["hotSpot"][0]["_sourceCategories"][0]["categoryIds"], calls[1]["path"])
        self.assertEqual(results[0]["categoryTabTotal"], 1)

    def test_source_level_exclusion_blocks_even_when_row_has_exact_category(self):
        row = promotion_row("excluded", ("1", "201", "301"), 12, 4.8)
        row["_sourceCategory"] = {"name": "分类", "id": "1", "categoryIds": ["1"], "level": 1}
        settings = self.settings(excludedCategorySelection={"level1": ["1"], "level2": [], "level3": []})
        result = browser_cdp._visible_source_candidate_result(
            None, {"hotSpot": [row]}, {"hotSpot": {"excluded"}},
            [{"sourceKey": "hotSpot", "label": "热点", "status": "read", "productCount": 1}],
            [], {}, [], settings,
        )
        self.assertEqual(result["candidates"], [])
        self.assertIn("命中已核验的来源一级排除类目", result["rejectedCandidates"][0]["thresholdReasons"])

    def test_general_mode_accepts_source_category_for_root_only_exclusions(self):
        row = promotion_row("source-level", None, 3, 3.1)
        row["_sourceCategory"] = {
            "name": "允许类目", "id": "1", "categoryIds": ["1"], "level": 1,
            "selected": True, "selectionConfirmed": True,
        }
        page = type("FakePage", (), {"context": object()})()
        settings = self.settings(
            thresholds={},
            excludedCategorySelection={"level1": ["2"], "level2": [], "level3": []},
        )
        with patch.object(browser_cdp, "_probe_source_card_category", return_value={
            "status": "entry_unavailable", "categoryIds": [], "reason": "来源卡片未定位"
        }), patch.object(browser_cdp, "_read_candidate_category_from_detail", side_effect=AssertionError("不应因来源一级路径重复打开详情")):
            result = browser_cdp._visible_source_candidate_result(
                page, {"hotSpot": [row]}, {"hotSpot": {"source-level"}},
                [{"sourceKey": "hotSpot", "label": "热点", "status": "read", "productCount": 1}],
                [], {}, [], settings,
            )
        self.assertEqual([item["productId"] for item in result["candidates"]], ["source-level"])
        self.assertEqual(result["candidates"][0]["categoryStatus"], "source_level")

    def test_three_missing_detail_samples_stop_repeating_same_source(self):
        rows = [promotion_row(str(index), None, 8, 4.8) for index in range(1, 5)]
        page = type("FakePage", (), {"context": object()})()
        with patch.object(browser_cdp, "_probe_source_card_category", side_effect=lambda *args: {
            "status": "matched_response_without_category", "exactResponseSeen": True,
            "categoryIds": [], "reason": "详情响应无类目",
        }) as card, patch.object(browser_cdp, "_read_candidate_category_from_detail", return_value={
            "productId": "", "categoryIds": [], "reason": "详情响应无类目",
            "diagnostics": {"verifiedResponseCount": 1},
        }) as detail:
            result = browser_cdp._visible_source_candidate_result(
                page, {"hotSpot": rows}, {"hotSpot": {str(index) for index in range(1, 5)}},
                [{"sourceKey": "hotSpot", "label": "热点", "status": "read", "productCount": 4}],
                [], {}, [], self.settings(thresholds={}),
            )
        self.assertEqual(card.call_count, 3)
        self.assertEqual(detail.call_count, 3)
        self.assertEqual(result["prioritySourceResults"][0]["categoryProbeStatus"], "category_data_unavailable")
        self.assertEqual(result["candidates"], [])

    def test_samples_are_spread_across_source_categories(self):
        rows = [promotion_row(str(index), None, 8, 4.8) for index in range(1, 5)]
        for index, row in enumerate(rows, start=1):
            row["_sourceCategory"] = {"id": str(index), "categoryIds": [str(index)], "level": 1}
        samples, groups = browser_cdp._category_probe_sample_rows(rows)
        self.assertEqual(groups, 4)
        self.assertEqual([row["product_id"] for row in samples], ["1", "3", "4"])
        same_page = [promotion_row(str(index), None, 8, 4.8) for index in range(1, 40)]
        for row in same_page:
            row["_sourceReadPage"] = "query:1:initial"
        spread, groups = browser_cdp._category_probe_sample_rows(same_page)
        self.assertEqual(groups, 1)
        self.assertEqual([row["product_id"] for row in spread], ["1", "20", "39"])

    def test_detail_reads_stop_after_target_and_leave_checkpoint_cursor(self):
        rows = [promotion_row(str(index), None, 8, 4.8) for index in range(1, 41)]
        for row in rows:
            row["_sourceCategory"] = {
                "categoryIds": ["1"], "id": "1", "level": 1,
                "selected": True, "selectionConfirmed": True,
            }
        page = type("FakePage", (), {"context": object()})()
        with patch.object(browser_cdp, "_probe_source_card_category", return_value={
            "status": "category_from_source_card", "categoryIds": ["1", "201", "301"],
        }), patch.object(browser_cdp, "_read_candidate_category_from_detail", side_effect=lambda context, row, product_id, tree: {
            "productId": product_id, "categoryIds": ["1", "201", "301"], "reason": "",
        }) as detail, patch.object(browser_cdp, "_cached_detail_payload", return_value=None):
            result = browser_cdp._visible_source_candidate_result(
                page, {"hotSpot": rows}, {"hotSpot": {str(index) for index in range(1, 41)}},
                [{"sourceKey": "hotSpot", "label": "热点", "status": "read", "productCount": 40}],
                [], {}, [], self.settings(candidateLimit=1, thresholds={}),
            )
        self.assertGreaterEqual(len(result["candidates"]), 1)
        self.assertLessEqual(detail.call_count, 10)
        self.assertGreater(result["categoryEnrichment"]["deferredCount"], 0)
        self.assertLessEqual(len(result["categoryEnrichment"]["detailAttemptedProductIds"]), 12)
        self.assertEqual(result["categoryEnrichment"]["detailUnresolvedProductIds"], [])
        self.assertIn("待续核验", result["categoryEnrichment"]["summary"])

    def test_scrolled_react_cards_supply_new_id_without_extra_api_request(self):
        page = type("FakePage", (), {
            "evaluate": lambda self, script, *args: {"moved": True, "kind": "card_ancestor", "top": 800, "height": 2000},
            "wait_for_timeout": lambda self, ms: None,
        })()
        row = promotion_row("123456789", ("1", "201", "301"), 8, 4.8)
        with patch.object(browser_cdp, "_listen_to_material_list"), patch.object(
            browser_cdp, "_remove_material_list_listeners"
        ), patch.object(browser_cdp, "_rendered_material_payload", return_value={
            "data": {"summary_promotions": [row]}
        }):
            rows, reads, _limited = browser_cdp._scroll_selection_square_rows(page, self.settings(), set(), max_steps=1)
        self.assertEqual([item["product_id"] for item in rows], ["123456789"])
        self.assertEqual(rows[0]["_categorySourceHint"], "react_card")
        self.assertEqual(reads[0]["reactNewProductIds"], 1)

    def test_source_tabs_resume_from_saved_offset_in_bounded_group(self):
        tabs = [
            {"index": index, "name": str(index), "categoryId": str(index + 1),
             "categoryIds": [str(index + 1)], "status": "mapped", "selected": False}
            for index in range(6)
        ]
        seen: list[int] = []

        def read_source(page, source_key, tree, category_tab=None, settings=None):
            if category_tab is None:
                return set(), [], {"sourceCategoryTabs": tabs, "productCount": 0}
            seen.append(category_tab["index"])
            product_id = str(100000000 + category_tab["index"])
            return {product_id}, [promotion_row(product_id, None, 8, 4.8)], {"readAt": "2026-11-15T12:00:00"}

        with patch.object(browser_cdp, "_read_priority_source_product_ids", side_effect=read_source):
            _, _, results, _ = browser_cdp._collect_priority_source_ids(
                object(), self.settings(candidateLimit=1,
                    categoryTree=[{"id": str(index + 1), "children": []} for index in range(6)],
                    sources={"hotSpotEnabled": True, "allianceRankEnabled": False, "priority": ["hotSpot"]},
                    excludedCategorySelection={"level1": [], "level2": [], "level3": []},
                    _sourceCategoryTabOffsets={"hotSpot": 2}),
            )
        self.assertEqual(seen, [2, 3, 4])
        self.assertEqual(results[0]["categoryTabNextOffset"], 5)
        self.assertEqual(results[0]["categoryTabTotal"], 6)

    def test_fatal_detail_state_stops_later_detail_reads(self):
        rows = [promotion_row(str(index), ("1", "201", "301"), None, 4.8) for index in range(1, 3)]
        page = type("FakePage", (), {"context": object()})()
        with patch.object(browser_cdp, "_read_candidate_category_from_detail", return_value={
            "productId": "1", "categoryIds": [], "reason": "账号登录状态异常", "fatal": True,
        }) as detail, patch.object(browser_cdp, "_cached_detail_payload", return_value=None):
            browser_cdp._visible_source_candidate_result(
                page, {"hotSpot": rows}, {"hotSpot": {"1", "2"}},
                [{"sourceKey": "hotSpot", "label": "热点", "status": "read", "productCount": 2}],
                [], {}, [], self.settings(),
            )
        self.assertEqual(detail.call_count, 1)


if __name__ == "__main__":
    unittest.main()
