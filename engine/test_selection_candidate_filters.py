# -*- coding: utf-8 -*-
"""热点、榜单、选品广场分来源筛选与详情补核验的隔离用例。"""

from __future__ import annotations

import unittest
from datetime import datetime, timezone
from pathlib import Path
from contextlib import closing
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

    def test_new_batch_uses_source_metrics_and_preserves_commission(self):
        settings = {**self.settings, "sourceScopedFilters": True}
        hot = {"sourceKey": "hotSpot", "dataMetrics": {"commissionRate": 18}}
        rank = {"sourceKey": "allianceRank", "dataMetrics": {"commissionRate": 18, "experienceScore": 85}}
        match = selection_recovery.match_candidate_pool_filters
        self.assertEqual(match(hot, settings), ([], []))
        self.assertEqual(match(rank, settings), ([], []))
        for source in ("selectionSquare", "", None):
            self.assertTrue(any("浏览量" in value for value in match({**hot, "sourceKey": source}, settings)[1]))
        self.assertTrue(any("浏览量" in value for value in match(hot, self.settings)[1]))
        self.assertIn("佣金率 5 低于设定下限 10", match(
            {**hot, "dataMetrics": {"commissionRate": 5}}, settings
        )[0])
        self.assertIn("商家体验分 79 不符合设定 80分以上", match(
            {**rank, "dataMetrics": {"commissionRate": 18, "experienceScore": 79}}, settings
        )[0])
        self.assertTrue(any("商家体验分" in value for value in match(
            {**rank, "dataMetrics": {"commissionRate": 18, "experienceScore": 4.9}}, settings
        )[1]))
        for score, bound in ((85, 4.9), (4.9, 80)):
            with self.subTest(score=score, bound=bound):
                numeric_settings = {**settings, "filters": {}, "thresholds": {"experienceScore": bound}}
                ranked_product = {**rank, "dataMetrics": {"experienceScore": score}}
                self.assertEqual(match(ranked_product, numeric_settings), (
                    [], [f"缺少同口径的体验分实测数据（要求 {bound}）"],
                ))
        self.assertEqual(browser_cdp._rank_experience_platform_floor(settings), "≥80")
        self.assertEqual(browser_cdp._rank_experience_platform_floor(self.settings), "不限")

    def test_new_batch_saved_pool_accepts_hotspot_and_rank_without_square_metrics(self):
        settings = {**self.settings, "sourceScopedFilters": True, "candidateCollectorAccountIds": [4], "candidatePoolTarget": 3}
        common = {"title": "测试台灯", "sourceCategoryIds": ["1"], "categoryStatus": "source_level"}
        hot = {**common, "productId": "3856971732535607580", "commodityId": "3856971732535607580",
               "sourceKey": "hotSpot", "dataMetrics": {"commissionRate": 18}}
        rank = {**common, "productId": "3856971732535607581", "commodityId": "3856971732535607581",
                "sourceKey": "allianceRank", "dataMetrics": {"commissionRate": 18, "experienceScore": 85}}
        square = {**common, "productId": "3856971732535607582", "commodityId": "3856971732535607582",
                  "sourceKey": "selectionSquare", "dataMetrics": {"commissionRate": 18}}
        snapshot = {"accounts": [{"id": 4, "name": "采集"}], "settingsSnapshot": settings}
        pool = {
            "target": 3, "collectorAccountIds": [4], "collectorAccountId": 4,
            "filterFingerprint": "v2:source-scoped", "capturedAt": datetime.now(timezone.utc).isoformat(),
            "sourceState": {}, "rows": [hot, rank],
        }
        with TemporaryDirectory() as folder:
            connection = selection_recovery.connect(Path(folder) / "pool.db")
            try:
                selection_recovery.create_batch(connection, "new", snapshot)
                result = selection_recovery.save_candidate_pool(connection, "new", pool)
                self.assertEqual(result["count"], 2)
                with self.assertRaisesRegex(ValueError, "缺少「浏览量」"):
                    selection_recovery.save_candidate_pool(connection, "new", {**pool, "rows": [square]})
                selection_recovery.update_batch(connection, "new", "completed")
                selection_recovery.create_batch(connection, "legacy", {
                    **snapshot, "settingsSnapshot": {**settings, "sourceScopedFilters": False},
                })
                with self.assertRaisesRegex(ValueError, "缺少「浏览量」"):
                    selection_recovery.save_candidate_pool(connection, "legacy", pool)
                with self.assertRaisesRegex(ValueError, "恢复批次不能更换来源筛选口径"):
                    selection_recovery.refresh_candidate_fetch_batch(connection, "legacy", snapshot)
            finally:
                connection.close()

    def test_quota_reassignment_saves_new_source_evidence_for_subsequent_pool_saves(self):
        rules = [
            {"id": "rank", "sourceKey": "allianceRank", "categoryPath": [], "target": 1},
            {"id": "hot", "sourceKey": "hotSpot", "categoryPath": [], "target": 1},
        ]
        settings = {
            **self.settings, "sourceScopedFilters": True, "candidatePoolMode": "quota",
            "candidatePoolQuotas": rules, "candidateCollectorAccountIds": [4, 5], "candidatePoolTarget": 2,
        }
        pool = {
            "target": 2, "mode": "quota", "quotaRules": rules,
            "collectorAccountIds": [4, 5], "collectorAccountId": 5,
            "filterFingerprint": "v2:source-scoped-quota", "sourceState": {"collectors": {
                "4": {"listVerificationSeenIds": {"hotSpot": ["101", "101", "invalid"]},
                      "ruleStates": {"hot": {"listVerificationSeenIds": ["101", "101", "invalid"]}}}
            }},
        }
        hot = {
            "title": "测试台灯", "productId": "3856971732535607580",
            "sourceCategoryIds": ["1"], "categoryStatus": "source_level", "quotaRuleId": "hot",
            "sourceKey": "hotSpot", "sources": ["hotSpot"],
            "sourceRecords": [{"sourceKey": "hotSpot", "categoryPath": [], "sourceCategoryId": "1"}],
            "collectedByAccountId": 4, "capturedAt": "2026-12-13T14:30:00Z",
            "dataMetrics": {"commissionRate": 18}, "sourceCategoryName": "热点类目",
            "verifiedPlatformFilters": {"浏览量": ["≥500"]},
        }
        rank = {
            **hot, "quotaRuleId": "rank", "sourceKey": "allianceRank", "sources": ["allianceRank"],
            "sourceRecords": [{"sourceKey": "allianceRank", "categoryPath": [], "sourceCategoryId": "1"}],
            "collectedByAccountId": 5, "capturedAt": "2026-12-13T14:35:00Z",
            "verifiedPlatformFilters": {},
        }
        del rank["sourceCategoryName"]
        with TemporaryDirectory() as folder:
            connection = selection_recovery.connect(Path(folder) / "pool.db")
            try:
                selection_recovery.create_batch(connection, "quota", {
                    "accounts": [{"id": 4, "name": "采集"}, {"id": 5, "name": "复核"}],
                    "settingsSnapshot": settings,
                })
                save = selection_recovery.save_candidate_pool
                self.assertEqual(save(connection, "quota", {**pool, "rows": [hot]})["count"], 1)
                with self.assertRaisesRegex(ValueError, "缺少「商家体验分」"):
                    save(connection, "quota", {**pool, "rows": [rank]})
                hot_checkpoint = selection_recovery.recent_batch(connection)["payload"]["candidatePool"]
                self.assertEqual(hot_checkpoint["rows"][0]["quotaRuleId"], "hot")

                rank["dataMetrics"] = {"commissionRate": 20, "experienceScore": 85}
                self.assertEqual(save(connection, "quota", {**pool, "rows": [rank]})["count"], 1)
                self.assertEqual(save(connection, "quota", {**pool, "rows": []})["count"], 1)
                checkpoint = selection_recovery.recent_batch(connection)["payload"]["candidatePool"]
                self.assertEqual([item["collected"] for item in checkpoint["quotaProgress"]], [1, 0])
                stored = checkpoint["rows"][0]
                for field in ("quotaRuleId", "sourceKey", "dataMetrics", "verifiedPlatformFilters",
                              "collectedByAccountId", "capturedAt"):
                    self.assertEqual(stored[field], rank[field])
                self.assertNotIn("sourceCategoryName", stored)
                self.assertEqual(stored["sources"], ["hotSpot", "allianceRank"])
                self.assertEqual(stored["sourceRecords"], [*hot["sourceRecords"], *rank["sourceRecords"]])
                restored = checkpoint["sourceState"]["collectors"]["4"]
                self.assertEqual(restored["listVerificationSeenIds"], {"hotSpot": ["101"]})
                self.assertEqual(restored["ruleStates"]["hot"]["listVerificationSeenIds"], ["101"])
            finally:
                connection.close()

    def test_source_specific_collection_keeps_only_candidates_that_pass_their_own_rules(self):
        source_rows = {
            "hotSpot": [promotion_row("hot", ("1", "2", "3"), 18, None),
                        promotion_row("low-commission", ("1", "2", "3"), 5, None)],
            "allianceRank": [promotion_row("rank", ("1", "2", "3"), 18, 85),
                             promotion_row("low-experience", ("1", "2", "3"), 18, 77)],
            "selectionSquare": [promotion_row("square", ("1", "2", "3"), 18, 85)],
        }
        membership = {key: {row["product_id"] for row in rows} for key, rows in source_rows.items()}
        settings = {**self.settings, "sourceScopedFilters": True}
        accepted, _warnings, rejected = browser_cdp._candidate_rows_by_source_policy(source_rows, membership, settings, 10)
        self.assertEqual({row["productId"] for row in accepted}, {"hot", "rank"})
        self.assertTrue(all(selection_recovery.match_candidate_pool_filters(row, settings) == ([], []) for row in accepted))
        reasons = {row["productId"]: "；".join(row["thresholdReasons"]) for row in rejected}
        self.assertIn("佣金率 5", reasons["low-commission"])
        self.assertIn("商家体验分 77", reasons["low-experience"])
        self.assertIn("缺少「浏览量」", reasons["square"])

    def test_only_rising_requires_observed_sales_trend_and_keeps_other_filters(self):
        strict = {
            "trendPreference": "只选上升",
            "filters": {"delivery": {"月销": "≥500"}},
        }
        rising = {
            "trendKnown": True, "trendStatus": "rising", "trendSlope": 2.0, "trendPoints": 3,
            "dataMetrics": {"monthlySales": 600},
        }
        match = selection_recovery.match_candidate_pool_filters
        self.assertEqual(match(rising, strict), ([], []))
        self.assertEqual(match({**rising, "trendSlope": 0}, strict), (["销量走势未明确上升"], []))
        self.assertEqual(match({**rising, "trendPoints": 2}, strict), ([], ["缺少可核验的销量走势"]))
        self.assertEqual(match({**rising, "trendSlope": float("inf")}, strict), ([], ["缺少可核验的销量走势"]))
        self.assertEqual(match({"trendRising": True, "dataMetrics": rising["dataMetrics"]}, strict),
                         ([], ["缺少可核验的销量走势"]))
        self.assertEqual(match({**rising, "dataMetrics": {"monthlySales": 21}}, strict),
                         (["月销 21 不符合设定 ≥500"], []))
        self.assertEqual(match({**rising, "trendStatus": "falling", "trendSlope": -2},
                               {**strict, "trendPreference": "上升优先"}), ([], []))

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

    def test_blocked_collector_share_is_filled_in_original_source(self):
        rules = [
            {"id": "h", "sourceKey": "hotSpot", "categoryPath": [], "target": 4},
            {"id": "s", "sourceKey": "selectionSquare", "categoryPath": [], "target": 2},
        ]
        settings = {
            "candidateCollectorAccountIds": [4, 5], "candidatePoolTarget": 6,
            "candidateCollectorShareLimit": 60, "candidateCollectorSourceShares": True,
            "candidatePoolMode": "quota", "candidatePoolQuotas": rules,
        }
        request = {
            "target": 6, "collectorAccountIds": [4, 5], "collectorAccountId": 4,
            "mode": "quota", "quotaRules": rules, "filterFingerprint": "fixture", "sourceState": {},
        }

        def candidate(index, rule="h", account=4, **extra):
            return {
                "productId": str(100000000 + index), "title": f"商品 {index}",
                "quotaRuleId": rule, "sourceKey": "hotSpot" if rule == "h" else "selectionSquare",
                "categoryStatus": "source_level", "sourceCategoryIds": ["1"],
                "collectedByAccountId": account, **extra,
            }

        with TemporaryDirectory() as folder:
            with closing(selection_recovery.connect(Path(folder) / "selection.db")) as connection:
                selection_recovery.create_batch(connection, "fill", {
                    "accounts": [{"id": 4, "name": "正常"}, {"id": 5, "name": "受阻"}],
                    "settingsSnapshot": settings,
                })

                def save(*rows):
                    return selection_recovery.save_candidate_pool(connection, "fill", {**request, "rows": list(rows)})

                def collector_event(code):
                    selection_recovery.append_run_log(connection, "fill", 0, {
                        "stage": "采集账号状态", "code": code, "message": code, "detail": "collectorId=5",
                    })

                save(candidate(1), candidate(2), candidate(3, "s"), candidate(4, "s", account=5))
                extra = candidate(5, fillsCollectorAccountId=5)
                with self.assertRaisesRegex(ValueError, "受阻账号"):
                    save(extra)
                collector_event("WARNING_CANDIDATE_COLLECTOR_PAGE_BLOCKED")
                self.assertEqual(save(extra)["count"], 5)
                with self.assertRaisesRegex(ValueError, "来源分配份额"):
                    save(candidate(6, "s", fillsCollectorAccountId=5))
                collector_event("INFO_CANDIDATE_COLLECTOR_PAGE_RECOVERED")
                self.assertEqual(save(extra)["count"], 5)
                with self.assertRaisesRegex(ValueError, "受阻账号"):
                    save(candidate(6, fillsCollectorAccountId=5))
                collector_event("WARNING_CANDIDATE_COLLECTOR_PAGE_BLOCKED")
                self.assertEqual(save(candidate(6, fillsCollectorAccountId=5))["status"], "ready")
                pool = selection_recovery.recent_batch(connection)["payload"]["candidatePool"]
                self.assertEqual(len(pool["rows"]), 6)
                preserved = {row["productId"]: row for row in pool["rows"]}
                self.assertEqual(preserved["100000004"]["collectedByAccountId"], 5)
                self.assertEqual(preserved["100000005"]["collectedByAccountId"], 4)
                self.assertEqual(preserved["100000005"]["fillsCollectorAccountId"], 5)

    def test_pool_save_requires_full_filter_evidence(self):
        product_id = "3856971732535607580"
        settings = {
            **self.settings, "candidateCollectorAccountIds": [4], "candidatePoolTarget": 1, "trendPreference": "只选上升",
        }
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
                    "capturedAt": datetime.now(timezone.utc).isoformat(), "sourceState": {}, "rows": [candidate],
                }
                with self.assertRaisesRegex(ValueError, "月销 21 不符合设定 ≥500"):
                    selection_recovery.save_candidate_pool(connection, "batch", pool)
                candidate["dataMetrics"]["monthlySales"] = 500
                with self.assertRaisesRegex(ValueError, "缺少可核验的销量走势"):
                    selection_recovery.save_candidate_pool(connection, "batch", pool)
                candidate.update(trendKnown=True, trendStatus="falling", trendSlope=-2.0, trendPoints=3)
                with self.assertRaisesRegex(ValueError, "销量走势未明确上升"):
                    selection_recovery.save_candidate_pool(connection, "batch", pool)
                candidate.update(trendStatus="rising", trendSlope=2.0)
                saved = selection_recovery.save_candidate_pool(connection, "batch", pool)
                self.assertEqual(saved["count"], 1)
            finally:
                connection.close()

    def test_quota_transfer_only_to_matching_square_preserves_total_and_history(self):
        rules = [
            {"id": key, "sourceKey": source, "categoryPath": path, "target": count}
            for key, source, path, count in (("s", "selectionSquare", [], 77), ("h", "hotSpot", [], 17),
                                            ("r", "allianceRank", [], 77), ("s2", "selectionSquare", ["1"], 1))
        ]
        settings = {"candidatePoolMode": "quota", "candidatePoolTarget": 172,
                    "candidateCollectorAccountIds": [4], "candidatePoolQuotas": rules}
        request = {"mode": "quota", "target": 172, "collectorAccountIds": [4], "collectorAccountId": 4,
                   "filterFingerprint": "v2:quota", "quotaRules": rules, "rows": [], "sourceState": {"collectors": {
                       "4": {"ruleStates": {"h": {"categoryTabOffset": 8,
                                                 "unconfirmedHotSpotCategoryIds": ["18", "18", "not-a-category"]}}}
                   }}}
        transfer = {"fromRuleId": "h", "toRuleId": "s", "count": 17}
        with TemporaryDirectory() as folder:
            connection = selection_recovery.connect(Path(folder) / "quota.db")
            try:
                selection_recovery.create_batch(connection, "quota", {
                    "accounts": [{"id": 4, "name": "采集"}], "settingsSnapshot": settings,
                })
                for other in ({"toRuleId": "s2"}, {"toRuleId": "r"}, {"count": 18}):
                    with self.assertRaises(ValueError):
                        selection_recovery.save_candidate_pool(connection, "quota", {
                            **request, "quotaTransfers": [{**transfer, **other}],
                        })
                selection_recovery.save_candidate_pool(connection, "quota", {**request, "quotaTransfers": [transfer]})
                with self.assertRaises(ValueError):
                    selection_recovery.save_candidate_pool(connection, "quota", {**request, "quotaTransfers": []})
                pool = selection_recovery.recent_batch(connection)["payload"]["candidatePool"]
                self.assertEqual([item["effectiveTarget"] for item in pool["quotaProgress"]], [94, 0, 77, 1])
                hotspot = pool["sourceState"]["collectors"]["4"]["ruleStates"]["h"]
                self.assertEqual(hotspot["categoryTabOffset"], 8)
                self.assertEqual(hotspot["unconfirmedHotSpotCategoryIds"], ["18"])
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
                fresh = selection_recovery.reuse_candidate_pool(connection, "current", "v2:rules")
                self.assertEqual(fresh, {"count": 0, "reason": "new_pool"})
                connection.execute("UPDATE selection_run_batches SET created_at=?, updated_at=?", ("2026-12-13T00:00:01",) * 2)
                connection.commit()
                recent = selection_recovery.recent_batch(connection)
                self.assertEqual(recent["batchId"], "current")
                payload = recent["payload"]
                self.assertNotIn("candidatePool", payload)
                self.assertNotIn("candidatePoolReuseHints", payload)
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

    def test_hotspot_idle_blank_skips_without_waiting_for_the_full_deadline(self):
        page = MagicMock()
        before = {"present": True, "signature": "old", "productNodes": 1}
        blank = {"regionPresent": True, "loading": False, "productNodes": 0}
        now = [0.0]
        page.wait_for_timeout.side_effect = lambda ms: now.__setitem__(0, now[0] + ms / 1000)
        with (
            patch.object(browser_cdp.time, "monotonic", side_effect=lambda: now[0]),
            patch.object(browser_cdp, "_hotspot_visible_list_state", return_value=blank),
            patch.object(browser_cdp, "_visible_baiying_prompt", return_value=("", "")),
        ):
            result = browser_cdp._wait_for_hotspot_category_list(
                page, before, [], "18", list_is_idle=lambda: True
            )
        self.assertEqual(result["emptyReason"], "stable_blank_list")
        self.assertEqual(now[0], browser_cdp.HOTSPOT_EMPTY_LIST_SETTLE_SECONDS)

    def test_hotspot_blank_during_pending_request_is_not_skipped(self):
        page = MagicMock()
        blank = {"regionPresent": True, "loading": False, "productNodes": 0}
        now = [0.0]
        page.wait_for_timeout.side_effect = lambda ms: now.__setitem__(0, now[0] + ms / 1000)
        with (
            patch.object(browser_cdp.time, "monotonic", side_effect=lambda: now[0]),
            patch.object(browser_cdp, "BAIYING_PRIORITY_READY_TIMEOUT_MS", 5000),
            patch.object(browser_cdp, "_hotspot_visible_list_state", return_value=blank),
            patch.object(browser_cdp, "_visible_baiying_prompt", return_value=("", "")),
            self.assertRaises(browser_cdp.HotspotCategoryListTimeout),
        ):
            browser_cdp._wait_for_hotspot_category_list(page, None, [], "18", list_is_idle=lambda: False)
        self.assertEqual(now[0], 5)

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

    def test_commission_menu_rechecks_late_fields_without_reopening(self):
        for becomes_ready in (True, False):
            with self.subTest(becomes_ready=becomes_ready):
                page = MagicMock()
                control = MagicMock()
                menu = MagicMock()
                page.evaluate.return_value = {"width": 1200, "height": 780}
                with patch.object(browser_cdp, "_visible_commission_filter_menu", return_value=None), \
                     patch.object(browser_cdp, "_wait_filter_dropdown_closed"), \
                     patch.object(browser_cdp, "_commission_filter_control_hit_state", return_value={
                         "labelMatches": True, "visible": True, "unobscured": True,
                     }), patch.object(browser_cdp, "_wait_commission_filter_menu", side_effect=[
                         None, menu if becomes_ready else None,
                     ]) as wait, patch.object(browser_cdp, "_commission_filter_menu_diagnostic",
                                              return_value='[{"minimumInputs":1,"maximumInputs":1}]'), \
                     patch.object(browser_cdp, "_visible_filter_dom_click") as fallback:
                    if becomes_ready:
                        self.assertIs(browser_cdp._open_commission_filter_dropdown(page, control), menu)
                    else:
                        with self.assertRaisesRegex(RuntimeError, "重新定位后仍未找到唯一"):
                            browser_cdp._open_commission_filter_dropdown(page, control)
                self.assertEqual([entry.kwargs["timeout_ms"] for entry in wait.call_args_list], [5000, 1200])
                control.click.assert_called_once()
                fallback.assert_not_called()

    def test_commission_menu_reads_unique_visible_fields_at_wait_boundary(self):
        page = MagicMock()
        page.wait_for_function.side_effect = browser_cdp.PlaywrightTimeoutError("menu still rendering")
        dropdowns = page.locator.return_value
        dropdown = dropdowns.nth.return_value
        dropdowns.count.return_value = 1
        dropdown.get_attribute.return_value = "aurora-select-dropdown"
        dropdown.is_visible.return_value = True
        dropdown.locator.return_value.count.return_value = 1
        dropdown.locator.return_value.is_visible.return_value = False
        self.assertIsNone(browser_cdp._wait_commission_filter_menu(page))
        dropdown.locator.return_value.is_visible.return_value = True
        self.assertIs(browser_cdp._wait_commission_filter_menu(page), dropdown)
        dropdowns.count.return_value = 2
        with self.assertRaisesRegex(RuntimeError, "多个可见自定义菜单"):
            browser_cdp._wait_commission_filter_menu(page)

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

    def test_read_only_pool_checks_at_most_budget_and_resumes_remaining_rows(self):
        product_ids = [str(100000000 + index) for index in range(7)]
        settings = self.settings(
            _candidatePoolCollectOnly=True, _candidateListVerificationLimit=3,
            excludedCategorySelection={"level1": [], "level2": [], "level3": []},
            categoryTree=[{"id": "1", "children": [{"id": "201", "children": [{"id": "301"}]}]}],
            sources={"hotSpotEnabled": True, "allianceRankEnabled": False, "selectionSquareEnabled": False},
        )
        rows = [promotion_row(product_id, ("1", "201", "301"), 5 if index == 0 else 18, 85)
                for index, product_id in enumerate(product_ids)]
        for row in rows:
            row["_sourceCategory"] = {
                "categoryIds": ["1", "201", "301"], "id": "301", "level": 3,
                "selected": True, "selectionConfirmed": True,
            }
        already_checked = []
        with patch.object(browser_cdp, "_save_category_enrichment_report", return_value="isolated"), \
             patch.object(browser_cdp, "_read_candidate_category_from_detail", side_effect=AssertionError("detail opened")):
            for step, advance in enumerate((True, True, False)):
                result = browser_cdp._visible_source_candidate_result(
                    None, {"hotSpot": rows}, {"hotSpot": set(product_ids)},
                    [{"sourceKey": "hotSpot", "label": "热点", "status": "read", "productCount": len(rows)}],
                    [], {}, [], {**settings, "_candidateListVerificationSkipIds": already_checked},
                )
                expected = product_ids[step * 3:step * 3 + 3]
                self.assertEqual(result["listVerification"], {"checkedIds": expected, "hasMore": advance})
                self.assertEqual(result["categoryEnrichment"]["processedCount"], len(expected))
                self.assertEqual(result["categoryEnrichment"]["detailReadBudget"], 0)
                accepted = {item["productId"] for item in result["candidates"]}
                self.assertEqual(accepted, set(expected) - {product_ids[0]})
                already_checked.extend(expected)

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

    def test_square_does_not_scroll_when_visible_rows_already_cover_verification_budget(self):
        page = MagicMock()
        settings = self.settings(_candidatePoolCollectOnly=True, _candidateListVerificationLimit=2,
                                 _candidateListVerificationSkipIds=["100000001"])
        with patch.object(browser_cdp, "_page_applied_filter_signature", return_value=""):
            rows, reads, incomplete = browser_cdp._scroll_selection_square_rows(
                page, settings, {"100000001", "100000002", "100000003"},
            )
        self.assertEqual(rows, [])
        self.assertTrue(incomplete)
        self.assertEqual(reads, [{"step": 1, "status": "verification_budget"}])
        page.evaluate.assert_not_called()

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

    def test_slow_hotspot_timeout_moves_cursor_to_next_category(self):
        tabs = [
            {"index": index, "name": str(index), "categoryId": str(index + 1),
             "categoryIds": [str(index + 1)], "status": "mapped", "selected": False}
            for index in range(3)
        ]

        def read_source(page, source_key, tree, category_tab=None, settings=None):
            if category_tab is None:
                return set(), [], {"sourceCategoryTabs": tabs, "productCount": 0}
            if category_tab["index"] == 0:
                raise browser_cdp.HotspotCategoryListTimeout("等待列表刷新超时")
            return set(), [], {"hotSpotCategoryVerification": {"emptyReason": "explicit_empty"}}

        with patch.object(browser_cdp, "_read_priority_source_product_ids", side_effect=read_source):
            _, _, results, _ = browser_cdp._collect_priority_source_ids(object(), self.settings(
                categoryTree=[{"id": str(index + 1), "children": []} for index in range(3)],
                sources={"hotSpotEnabled": True, "allianceRankEnabled": False, "priority": ["hotSpot"]},
                excludedCategorySelection={"level1": [], "level2": [], "level3": []},
                _candidatePoolSlowCollection=True,
            ))
        result = results[0]
        self.assertEqual(result["deferredCategories"][0]["categoryIds"], ["1"])
        self.assertGreater(result["categoryTabNextOffset"], 0)
        self.assertNotIn("readError", result)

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

    def test_list_risk_and_http_429_never_fall_through_to_another_source(self):
        for reason in ("当前环境存在风险，请稍后重试", "HTTP 429"):
            with patch.object(browser_cdp, "_collect_priority_source_ids", return_value=({}, [], [], {})), \
                 patch.object(browser_cdp, "_collect_selection_square_rows", side_effect=RuntimeError(reason)):
                with self.assertRaisesRegex(RuntimeError, reason):
                    browser_cdp.apply_settings_and_collect_candidates(
                        MagicMock(), self.settings(_visibleSourcesOnly=True, _candidatePoolCollectOnly=True),
                    )

    def test_pool_only_rising_requires_list_trend_and_never_visits_detail(self):
        for source in ("selectionSquare", "hotSpot", "allianceRank"):
            with self.subTest(source=source):
                rows = [promotion_row(str(n), ("1", "201", "301"), 12, 4.8) for n in range(1, 4)]
                for row, values in zip(rows, ([2, 3, 9], [9, 3, 2], [])):
                    row["base_model"]["product_info"]["sale_axis"] = [
                        {"x": index, "y": value} for index, value in enumerate(values)
                    ]
                    row["_sourceCategory"] = {"categoryIds": ["1"], "id": "1", "level": 1,
                                              "selected": True, "selectionConfirmed": True}
                settings = self.settings(thresholds={}, _candidatePoolCollectOnly=True, _collectorSourceKey=source,
                                         trendPreference="只选上升")
                with patch.object(browser_cdp, "_read_candidate_category_from_detail") as read, \
                     patch.object(browser_cdp, "_cached_detail_payload") as cache:
                    result = browser_cdp._visible_source_candidate_result(
                        MagicMock(), {source: rows}, {source: {"1", "2", "3"}},
                        [{"sourceKey": source, "label": source, "status": "read", "productCount": 3}],
                        rows if source == "selectionSquare" else [], {}, [], settings,
                    )
                read.assert_not_called()
                cache.assert_not_called()
                self.assertEqual(result["categoryEnrichment"]["detailReadBudget"], 0)
                self.assertEqual(result["categoryEnrichment"]["detailAttemptedProductIds"], [])
                self.assertEqual([item["productId"] for item in result["candidates"]], ["1"])
                self.assertEqual([item["productId"] for item in result["pendingListRows"]], ["3"])
                self.assertIn("销量走势未明确上升", result["rejectedCandidates"][0]["thresholdReasons"])

    def test_only_rising_propagates_confirmed_detail_rate_limit(self):
        rows = [promotion_row(str(index), ("1", "201", "301"), 12, 4.8) for index in range(1, 3)]
        for row in rows:
            row["_sourceCategory"] = {
                "categoryIds": ["1"], "id": "1", "level": 1, "selected": True, "selectionConfirmed": True,
            }
        page = type("FakePage", (), {"context": object()})()
        with patch.object(browser_cdp, "_read_candidate_category_from_detail", return_value={
            "productId": "1", "categoryIds": [], "reason": "百应商品详情限流（HTTP 429）", "fatal": True,
        }) as read, patch.object(browser_cdp, "_cached_detail_payload", return_value=None):
            with self.assertRaisesRegex(browser_cdp.BaiyingCollectorPageBlocked, "HTTP 429"):
                browser_cdp._visible_source_candidate_result(
                    page, {"selectionSquare": rows}, {"selectionSquare": {"1", "2"}},
                    [{"sourceKey": "selectionSquare", "label": "选品广场", "status": "read", "productCount": 2}],
                    rows, {}, [], self.settings(thresholds={}, trendPreference="只选上升"),
                )
        self.assertEqual(read.call_count, 1)

    def test_detail_reports_http_rate_limit_and_visible_risk_as_fatal(self):
        product_id = "123456789"
        row = promotion_row(product_id, ("1", "201", "301"), 12, 4.8)
        row["promotion_id"] = "987654321"
        url = browser_cdp._baiying_category_detail_url(product_id, row)
        self.assertTrue(url)
        for status, visible_risk, reason in (
            (429, False, "HTTP 429"), (200, True, "当前环境存在风险"),
        ):
            with self.subTest(status=status, visible_risk=visible_risk):
                page = MagicMock(url=url)
                page.goto.return_value.status = status
                page.get_by_text.return_value.first.is_visible.return_value = visible_risk
                with patch.object(browser_cdp, "_create_background_page", return_value=page):
                    result = browser_cdp._read_candidate_category_from_detail(MagicMock(), row, product_id, [])
                self.assertTrue(result["fatal"])
                self.assertIn(reason, result["reason"])
                page.wait_for_timeout.assert_not_called()
                page.close.assert_called_once()

    def test_partial_list_evidence_survives_restart_without_counting_and_merges_once(self):
        square_id, verified_id, pending_id, failed_id = ("123456781", "123456782", "123456783", "123456784")
        settings = self.settings(
            thresholds={"commissionRate": 10, "experienceScore": 4.5}, _candidatePoolCollectOnly=True,
            _listCollectorId=5, candidateCollectorAccountIds=[5], candidatePoolTarget=5,
        )

        def collect(source, rows, **overrides):
            for row in rows:
                row["_sourceCategory"] = {"categoryIds": ["1"], "id": "1", "level": 1,
                                          "selected": True, "selectionConfirmed": True}
            with patch.object(browser_cdp, "_read_candidate_category_from_detail") as read:
                result = browser_cdp._visible_source_candidate_result(
                    MagicMock(), {source: rows}, {source: {row["product_id"] for row in rows}},
                    [{"sourceKey": source, "label": source, "status": "read", "productCount": len(rows)}],
                    [], {}, [], {**settings, "_collectorSourceKey": source, **overrides},
                )
                read.assert_not_called()
                return result

        result = collect("hotSpot", [promotion_row(pid, ("1", "201", "301"), rate, 4.8)
                                     for pid, rate in ((verified_id, 15), (pending_id, None), (failed_id, 2))])
        self.assertEqual([row["productId"] for row in result["candidates"]], [verified_id])
        self.assertEqual([row["productId"] for row in result["pendingListRows"]], [pending_id])
        pending = [{**result["pendingListRows"][0], "capturedAt": datetime.now(timezone.utc).isoformat(),
                    "collectedByAccountId": 5, "coverUrl": "should-not-persist"}]
        square = {"productId": square_id, "title": "选品广场商品", "sourceKey": "selectionSquare",
                  "dataMetrics": {"commissionRate": 15, "experienceScore": 4.8}}
        state = {"autoResumeAllowed": False, "collectors": {
            "5": {"tabOffsets": {"hotSpot": 2}, "scrollPositions": {"selectionSquare:sourceOrderIndex": 1}},
        }}
        request = {
            "target": 5, "collectorAccountIds": [5], "collectorAccountId": 5,
            "filterFingerprint": "v2:source-order", "sourceState": state,
        }
        with TemporaryDirectory() as folder:
            db = Path(folder) / "selection.db"
            connection = selection_recovery.connect(db)
            try:
                selection_recovery.create_batch(connection, "source-order", {
                    "accounts": [{"id": 5, "name": "采集账号"}], "settingsSnapshot": settings,
                })
                first = selection_recovery.save_candidate_pool(connection, "source-order", {**request, "rows": [square]})
                partial = selection_recovery.save_candidate_pool(
                    connection, "source-order", {**request, "rows": result["candidates"], "pendingListRows": pending},
                )
                self.assertEqual((first["count"], partial["count"]), (1, 2))
            finally:
                connection.close()
            connection = selection_recovery.connect(db)
            try:
                restored = selection_recovery.recent_batch(connection)["payload"]["candidatePool"]
                self.assertCountEqual([row["productId"] for row in restored["rows"]], [square_id, verified_id])
                self.assertEqual(restored["sourceState"]["collectors"]["5"]["tabOffsets"]["hotSpot"], 2)
                self.assertEqual(restored["sourceState"]["collectors"]["5"]["scrollPositions"]["selectionSquare:sourceOrderIndex"], 1)
                prior, = restored["pendingListRows"]
                self.assertNotIn("coverUrl", prior)
                row = promotion_row(pending_id, ("1", "201", "301"), 15, None)
                for updates in ({"collectedByAccountId": 4}, {"capturedAt": "2020-01-01T00:00:00Z"},
                                {"commodityId": "other"}, {"productId": "123456785"}, {"sourceCategoryIds": ["2"]}):
                    mismatch = collect("allianceRank", [row], _pendingListRows=[{**prior, **updates}])
                    self.assertFalse(mismatch["candidates"], updates)
                low = collect("allianceRank", [promotion_row(pending_id, ("1", "201", "301"), 3, None)],
                              _pendingListRows=[prior])
                self.assertFalse(low["pendingListRows"] or low["candidates"])
                merged = collect("allianceRank", [row], _pendingListRows=[prior])
                accepted, = merged["candidates"]
                self.assertCountEqual(accepted["sources"], ["hotSpot", "allianceRank"])
                self.assertEqual(accepted["capturedAt"], prior["capturedAt"])
                for _ in range(2):
                    resumed = selection_recovery.save_candidate_pool(
                        connection, "source-order", {**request, "rows": merged["candidates"]},
                    )
                    self.assertEqual(resumed["count"], 3)
                self.assertFalse(selection_recovery.recent_batch(connection)["payload"]["candidatePool"]["pendingListRows"])
            finally:
                connection.close()


class SquarePoolResumeTests(unittest.TestCase):
    def run_round(self, settings, failure=None):
        from contextlib import ExitStack

        page = MagicMock()
        page.url = browser_cdp.BAIYING_SELECTION_SQUARE_SOURCE[1]
        seen = []
        self.scroll_settings = []

        def collect(_page, query_settings, **_kwargs):
            seen.append(query_settings)
            if failure:
                raise RuntimeError(failure)
            return {"candidates": []}

        def scroll(_page, query_settings, _known_ids, **_kwargs):
            self.scroll_settings.append(query_settings)
            return [], [{"scrollTop": query_settings.get("_candidatePoolScrollPosition", 0)}], False

        with ExitStack() as stack:
            for name, value in {
                "_visible_baiying_prompt": ("", ""),
                "_allowed_paths_for_requested_category": [("1", "101"), ("1", "102"), ("1", "103")],
                "_page_applied_filter_signature": "",
                "_get_cached_material_list": {"data": {"summary_promotions": []}},
            }.items():
                stack.enter_context(patch.object(browser_cdp, name, return_value=value))
            stack.enter_context(patch.object(browser_cdp, "_scroll_selection_square_rows", side_effect=scroll))
            stack.enter_context(patch.object(browser_cdp, "_apply_one_category_and_collect_candidates", side_effect=collect))
            rows, result = browser_cdp._collect_selection_square_rows_impl(page, settings)
        return seen, rows, result

    def settings(self):
        return {
            "_quotaCategoryPath": ["1"], "_candidatePoolSlowCollection": True,
            "_sourceCategoryTabOffsets": {"selectionSquare": 0},
            "categoryTree": [{"id": "1", "children": [
                {"id": str(i), "children": [{"id": str(i + 200)}]} for i in range(101, 104)
            ]}],
            "filters": {"product": {"商家体验分": ["80分以上"]}},
            "thresholds": {"commissionRate": 10},
        }

    def test_old_expanded_quota_checkpoint_advances_without_rotation_marker(self):
        settings = self.settings()
        seen_ids = []
        for expected_offset in (1, 2, 3):
            seen, rows, result = self.run_round(settings)
            seen_ids.append(seen[0]["categorySelection"]["level2"][0])
            self.assertEqual(rows, [])
            self.assertEqual(result["categoryTabNextOffset"], expected_offset)
            self.assertEqual(seen[0]["filters"], settings["filters"])
            self.assertEqual(seen[0]["_platformCommissionRateBounds"], [10.0, None])
            settings["_sourceCategoryTabOffsets"]["selectionSquare"] = result["categoryTabNextOffset"]
        self.assertEqual(seen_ids, ["101", "102", "103"])
        self.assertFalse(result["sourceReadLimitReached"])

    def test_square_failure_keeps_cursor_and_exposes_actual_reason(self):
        settings = self.settings()
        settings["_sourceCategoryTabOffsets"]["selectionSquare"] = 1
        seen, rows, result = self.run_round(settings, "类目控件重绘，筛选未确认")
        self.assertEqual(seen[0]["categorySelection"]["level2"], ["102"])
        self.assertEqual(rows, [])
        self.assertEqual(result["categoryTabNextOffset"], 1)
        self.assertIn("类目控件重绘", result["readError"])
        # 恢复后只处理原失败类目，成功的上一类目不重放。
        _, _, recovered = self.run_round(settings)
        self.assertEqual(recovered["categoryTabNextOffset"], 2)
        self.assertEqual(recovered["readError"], "")

    def test_square_login_and_rate_limit_still_propagate(self):
        for reason in ("需要重新登录", "验证码验证 required", "HTTP 429 too many requests"):
            with self.subTest(reason=reason), self.assertRaises(RuntimeError):
                self.run_round(self.settings(), reason)

    def test_resumed_category_uses_its_own_scroll_position(self):
        settings = self.settings()
        settings["_sourceCategoryTabOffsets"]["selectionSquare"] = 1
        settings["_candidatePoolScrollPositions"] = {
            "selectionSquare:1/101": 400, "selectionSquare:1/102": 900, "selectionSquare": 200,
        }
        _, _, result = self.run_round(settings)
        self.assertEqual(self.scroll_settings[0]["_candidatePoolScrollPosition"], 900)
        self.assertEqual(result["scrollPositions"], {"selectionSquare:1/102": 900})
        self.assertEqual(result["categoryTabNextOffset"], 2)

    def test_existing_checkpoint_format_keeps_scroll_map_after_reopening_database(self):
        import json

        rules = [{"id": "square", "sourceKey": "selectionSquare", "categoryPath": ["1"], "target": 3}]
        settings = {**self.settings(), "candidatePoolTarget": 3, "candidateCollectorAccountIds": [4],
                    "candidatePoolMode": "quota", "candidatePoolQuotas": rules}
        positions = {"selectionSquare:1/101": 400, "selectionSquare:1/102": 900}
        source_state = {"autoResumeAllowed": False, "collectors": {"4": {
            "tabOffsets": {"selectionSquare": 1}, "scrollPositions": positions,
            "ruleStates": {"square": {"categoryTabOffset": 1, "scrollPosition": 900}},
        }}}
        with TemporaryDirectory() as folder:
            db_path = Path(folder) / "checkpoint.db"
            with closing(selection_recovery.connect(db_path)) as connection:
                selection_recovery.create_batch(connection, "resume", {
                    "accounts": [{"id": 4, "name": "隔离采集"}], "settingsSnapshot": settings,
                })
                saved = selection_recovery.save_candidate_pool(connection, "resume", {
                    "mode": "quota", "quotaRules": rules,
                    "target": 3, "collectorAccountIds": [4], "collectorAccountId": 4,
                    "filterFingerprint": "v2:isolated-resume", "capturedAt": datetime.now(timezone.utc).isoformat(),
                    "sourceState": source_state, "rows": [],
                })
                self.assertEqual(saved["status"], "collecting")
            with closing(selection_recovery.connect(db_path)) as connection:
                payload = json.loads(connection.execute(
                    "SELECT payload_json FROM selection_run_batches WHERE batch_id=?", ("resume",)
                ).fetchone()[0])
            restored = payload["candidatePool"]["sourceState"]
            self.assertFalse(restored["autoResumeAllowed"])
            self.assertEqual(restored["collectors"]["4"]["scrollPositions"], positions)
            self.assertEqual(restored["collectors"]["4"]["ruleStates"]["square"]["categoryTabOffset"], 1)


class RankFilterDomTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch(channel="chrome", headless=True)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.context = self.browser.new_context()
        self.context.route('**/*', lambda route: route.abort())
        self.addCleanup(self.context.close)
        self.page = self.context.new_page()
        self.settings = {"sources": {"rankBoard": "爆款榜", "rankPeriod": "实时", "rankCarrier": "不限载体"}}

    def render(self, before='', extra_period='', period=None):
        period = period if period is not None else '<button id="realtime" aria-selected="true">实时</button><button>昨日</button><button>近7日</button>'
        self.page.set_content(f"""{before}<main>
          <div id='board'><button aria-selected='true'>爆款榜</button><button>趋势榜</button></div>
          <div id='period'>{period}</div>
          <div id='carrier'><button aria-selected='true'>不限体裁</button><button>短视频</button></div>
          {extra_period}</main><script>window.clicks=[];
          document.querySelectorAll('button').forEach(b=>b.addEventListener('click',()=>{{
            window.clicks.push(b.id||b.textContent); b.parentElement.querySelectorAll('button')
            .forEach(n=>n.setAttribute('aria-selected',String(n===b))); }}));</script>""")

    def test_visible_navigation_duplicate_does_not_block_real_period_control(self):
        self.render(before='<aside><button id="unrelated" aria-selected="true">实时</button></aside>')
        selected = browser_cdp._select_rank_source_options(self.page, self.settings)
        self.assertEqual(selected, self.settings['sources'])
        self.assertEqual(self.page.evaluate('window.clicks'), [])

    def test_hidden_first_board_and_period_duplicates_are_ignored(self):
        self.render(before='<div hidden><button>爆款榜</button><button>实时</button></div>')
        self.assertEqual(browser_cdp._select_rank_source_options(self.page, self.settings)['rankPeriod'], '实时')

    def test_click_and_selected_readback_stay_in_the_filter_group(self):
        self.render(before='<aside><button aria-selected="true">实时</button></aside>', period=
            '<button id="realtime">实时</button><button aria-selected="true">昨日</button><button>近7日</button>')
        self.assertEqual(browser_cdp._select_rank_source_options(self.page, self.settings)['rankPeriod'], '实时')
        self.assertEqual(self.page.evaluate('window.clicks'), ['realtime'])

    def test_two_visible_period_groups_remain_ambiguous_and_are_not_clicked(self):
        self.render(extra_period='<section><button>实时</button><button>昨日</button></section>')
        with self.assertRaisesRegex(browser_cdp.RankSourceOptionsUnavailable, '可见筛选组 2 个'):
            browser_cdp._select_rank_source_options(self.page, self.settings)
        self.assertEqual(self.page.evaluate('window.clicks'), [])

    def test_missing_realtime_reports_zero_without_replacing_it_with_yesterday(self):
        self.render(period='<button aria-selected="true">昨日</button><button>近7日</button>')
        with self.assertRaisesRegex(browser_cdp.RankSourceOptionsUnavailable, '可见匹配 0 个'):
            browser_cdp._select_rank_source_options(self.page, self.settings)
        self.assertEqual(self.page.evaluate('window.clicks'), [])

    def test_delayed_period_control_waits_without_reclicking_the_board(self):
        self.render(period='<button id="realtime" hidden aria-selected="true">实时</button><button>昨日</button><button>近7日</button>')
        self.page.evaluate("setTimeout(()=>document.querySelector('#realtime').hidden=false,250)")
        self.assertEqual(browser_cdp._select_rank_source_options(self.page, self.settings)['rankPeriod'], '实时')
        self.assertEqual(self.page.evaluate('window.clicks'), [])

    def test_obstruction_does_not_advance_into_the_wrong_filter(self):
        self.render(period='<button id="realtime" disabled>实时</button><button aria-selected="true">昨日</button>')
        with patch('playwright.sync_api.Locator.click', side_effect=browser_cdp.PlaywrightTimeoutError('covered')):
            with self.assertRaisesRegex(browser_cdp.RankSourceOptionsUnavailable, '控件未能选中'):
                browser_cdp._select_rank_source_options(self.page, self.settings)


if __name__ == "__main__":
    unittest.main()
