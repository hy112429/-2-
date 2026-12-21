# -*- coding: utf-8 -*-
"""选品任务恢复与配额幂等的本地 SQLite 验证。"""

import tempfile
import unittest
import sqlite3
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import selection_recovery
import selection_settings


class CandidatePoolPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.connection = selection_recovery.connect(Path(self.folder.name) / "pool-save.sqlite")
        self.addCleanup(self.connection.close)
        self.settings = {
            "candidatePoolTarget": 3, "candidateCollectorAccountIds": [11],
            "candidatePoolMode": "total", "sourceScopedFilters": True,
            "thresholds": {"commissionRate": 10, "commissionRateMax": 50},
            "bannedWords": ["屏蔽测试词"],
            "excludedCategorySelection": {"level1": ["999"], "level2": [], "level3": []},
            "categoryTree": [{"id": "101", "children": [
                {"id": "201", "children": [{"id": "301"}]}, {"id": "202"},
            ]}],
        }
        self.request = {
            "target": 3, "mode": "total", "collectorAccountIds": [11],
            "collectorAccountId": 11, "filterFingerprint": "v2:save-guard",
            "sourceState": {"collectors": {"11": {"tabOffsets": {"hotSpot": 2}}}},
        }
        selection_recovery.create_batch(self.connection, "pool-save", {
            "settingsSnapshot": self.settings, "accounts": [{"id": 11}],
        })

    def candidate(self, index=0, **overrides):
        return {
            "productId": str(810000000 + index), "commodityId": str(820000000 + index),
            "title": "正常商品", "sourceKey": "hotSpot", "sources": ["hotSpot"],
            "collectedByAccountId": 11, "sourceCategoryIds": ["101"],
            "categoryStatus": "source_level", "dataMetrics": {"commissionRate": 20},
            "capturedAt": selection_recovery.now_text(), **overrides,
        }

    def raw_checkpoint(self):
        return self.connection.execute(
            "SELECT payload_json FROM selection_run_batches WHERE batch_id='pool-save'"
        ).fetchone()[0]

    def configure(self, **settings):
        payload = json.loads(self.raw_checkpoint())
        payload["settingsSnapshot"].update(settings)
        with self.connection:
            self.connection.execute(
                "UPDATE selection_run_batches SET payload_json=? WHERE batch_id='pool-save'",
                (json.dumps(payload),),
            )

    def save(self, rows, **overrides):
        return selection_recovery.save_candidate_pool(
            self.connection, "pool-save", {**self.request, "rows": rows, **overrides},
        )

    def interleaved_connection(self, callback):
        connection = self.connection

        class InterleavedConnection:
            injected = False

            def execute(self, sql, args=()):
                cursor = connection.execute(sql, args)
                if not self.injected and sql.startswith("SELECT state,payload_json FROM selection_run_batches"):
                    rows = cursor.fetchall()
                    self.injected = True
                    callback()
                    return SimpleNamespace(fetchone=lambda: rows[0])
                return cursor

            def __enter__(self):
                connection.__enter__()
                return self

            def __exit__(self, *args):
                return connection.__exit__(*args)

        return InterleavedConnection()

    def test_changed_fingerprint_preserves_rows_exclusions_and_cursor(self):
        self.save([self.candidate(), self.candidate(1)], excludedProductIds=["810000099"])
        self.save([], revalidateProductIds=["810000001"])
        original = self.raw_checkpoint()
        with self.assertRaisesRegex(ValueError, "筛选.*变化|筛选.*不一致"):
            self.save([], filterFingerprint="v2:different")
        self.assertEqual(self.raw_checkpoint(), original)
        self.assertEqual(self.save([self.candidate(1)])["count"], 2)

    def test_empty_checkpoint_does_not_lose_its_cursor_on_fingerprint_change(self):
        self.save([])
        original = self.raw_checkpoint()
        with self.assertRaises(ValueError):
            self.save([], filterFingerprint="v2:different")
        self.assertEqual(self.raw_checkpoint(), original)

    def test_legacy_fingerprint_resumes_but_cannot_be_implicitly_replaced(self):
        self.save([self.candidate()], filterFingerprint="save-guard")
        self.assertEqual(self.save([self.candidate(1)], filterFingerprint="save-guard")["count"], 2)
        original = self.raw_checkpoint()
        with self.assertRaises(ValueError):
            self.save([])
        self.assertEqual(self.raw_checkpoint(), original)

    def test_banned_title_rejects_the_whole_increment_without_changing_original(self):
        self.save([self.candidate()])
        original = self.raw_checkpoint()
        with self.assertRaisesRegex(ValueError, "屏蔽"):
            self.save([self.candidate(1), self.candidate(2, title="含屏蔽测试词的商品")])
        self.assertEqual(self.raw_checkpoint(), original)
        self.assertEqual(self.save([self.candidate(1)])["count"], 2)

    def test_total_pool_checks_root_second_and_third_level_exclusions(self):
        for exclusions, path in [
            ({"level1": ["999"]}, ["999"]),
            ({"level2": ["201"]}, ["101", "201"]),
            ({"level3": ["301"]}, ["101", "201", "301"]),
            ({"level2": ["201"]}, ["101"]),
            ({"level1": ["999"]}, []),
        ]:
            with self.subTest(exclusions=exclusions, path=path):
                self.configure(excludedCategorySelection=exclusions)
                original = self.raw_checkpoint()
                with self.assertRaisesRegex(ValueError, "排除|类目路径"):
                    self.save([self.candidate(sourceCategoryIds=path)])
                self.assertEqual(self.raw_checkpoint(), original)
        self.configure(excludedCategorySelection={"level2": ["201"]})
        self.assertEqual(self.save([self.candidate(sourceCategoryIds=["101", "202"])])["count"], 1)

    def test_unrestricted_legacy_total_pool_does_not_gain_category_requirements(self):
        self.configure(excludedCategorySelection={})
        self.assertEqual(self.save([self.candidate(sourceCategoryIds=[])],
                                  filterFingerprint="legacy")["count"], 1)

    def test_explicit_history_selection_can_upgrade_matching_legacy_fingerprint(self):
        self.save([self.candidate(), self.candidate(1)])
        original_history = self.raw_checkpoint()
        selection_recovery.update_batch(self.connection, "pool-save", "completed")
        selection_recovery.create_batch(self.connection, "current-save", {
            "settingsSnapshot": self.settings, "accounts": [{"id": 11}],
        })
        selection_recovery.save_candidate_pool(self.connection, "current-save", {
            **self.request, "filterFingerprint": "save-guard", "rows": [self.candidate(2)],
        })
        reused = selection_recovery.reuse_candidate_pool(
            self.connection, "current-save", "v2:save-guard", "pool-save",
        )
        self.assertEqual(reused["count"], 2)
        self.assertEqual(self.raw_checkpoint(), original_history)

    def test_quota_pool_keeps_progress_and_uses_the_same_title_guard(self):
        rules = [{"id": "hot", "sourceKey": "hotSpot", "categoryPath": ["101"], "target": 3}]
        self.configure(candidatePoolMode="quota", candidatePoolQuotas=rules)
        self.request.update(mode="quota", quotaRules=rules)
        self.save([self.candidate(quotaRuleId="hot")])
        original = self.raw_checkpoint()
        with self.assertRaisesRegex(ValueError, "屏蔽"):
            self.save([self.candidate(1, quotaRuleId="hot", title="屏蔽测试词")])
        self.assertEqual(self.raw_checkpoint(), original)
        self.assertEqual(self.save([self.candidate(1, quotaRuleId="hot")])["count"], 2)
        pool = json.loads(self.raw_checkpoint())["candidatePool"]
        self.assertEqual((pool["quotaProgress"][0]["collected"], pool["quotaProgress"][0]["deficit"]), (2, 1))

    def test_concurrent_manual_pause_is_not_overwritten_and_fresh_save_can_continue(self):
        self.save([self.candidate()])
        interleaved = self.interleaved_connection(
            lambda: selection_recovery.set_batch_manual_pause(self.connection, "pool-save", True)
        )
        with self.assertRaisesRegex(ValueError, "检查点已变化"):
            selection_recovery.save_candidate_pool(
                interleaved, "pool-save", {**self.request, "rows": [self.candidate(1)]},
            )
        payload = json.loads(self.raw_checkpoint())
        self.assertTrue(payload["manualPause"]["active"])
        self.assertEqual(len(payload["candidatePool"]["rows"]), 1)
        self.assertEqual(self.save([self.candidate(1)])["count"], 2)
        self.assertTrue(json.loads(self.raw_checkpoint())["manualPause"]["active"])

    def test_concurrent_candidate_increment_survives_conflict_and_retry(self):
        self.save([self.candidate()])
        interleaved = self.interleaved_connection(lambda: self.save([self.candidate(1)]))
        with self.assertRaisesRegex(ValueError, "检查点已变化"):
            selection_recovery.save_candidate_pool(
                interleaved, "pool-save", {**self.request, "rows": [self.candidate(2)]},
            )
        self.assertEqual(len(json.loads(self.raw_checkpoint())["candidatePool"]["rows"]), 2)
        self.assertEqual(self.save([self.candidate(2)])["count"], 3)
        pool = json.loads(self.raw_checkpoint())["candidatePool"]
        self.assertEqual({row["productId"] for row in pool["rows"]},
                         {self.candidate(index)["productId"] for index in range(3)})
        self.assertEqual(pool["status"], "ready")

    def test_batch_finished_during_save_is_not_reported_as_success(self):
        self.save([self.candidate()])
        original = self.raw_checkpoint()
        interleaved = self.interleaved_connection(
            lambda: selection_recovery.update_batch(self.connection, "pool-save", "completed")
        )
        with self.assertRaisesRegex(ValueError, "检查点已变化"):
            selection_recovery.save_candidate_pool(
                interleaved, "pool-save", {**self.request, "rows": [self.candidate(1)]},
            )
        self.assertEqual(self.raw_checkpoint(), original)


class SelectionRecoveryTests(unittest.TestCase):
    def test_known_list_values_reject_across_sources_without_new_missing_requirements(self):
        settings = {"sourceScopedFilters": True, "filters": {"delivery": {"月销": "≥500"}},
                    "thresholds": {"views": 1000}}
        for source in ("hotSpot", "allianceRank", "selectionSquare"):
            with self.subTest(source=source):
                row = {"sourceKey": source, "dataMetrics": {"monthlySales": 90}}
                failed, missing = selection_recovery.match_candidate_pool_filters(row, settings)
                self.assertTrue(any("90" in reason and "月销" in reason for reason in failed))
                self.assertEqual(selection_recovery.known_candidate_pool_filter_failures(
                    {"sourceKey": source, "dataMetrics": {}}, settings), [])
                if source != "selectionSquare":
                    self.assertEqual(missing, [])
                    self.assertEqual(selection_recovery.match_candidate_pool_filters(
                        {"sourceKey": source, "dataMetrics": {"monthlySales": 600}}, settings), ([], []))

    def test_known_list_check_keeps_incompatible_score_units_unknown(self):
        settings = {"sourceScopedFilters": True, "thresholds": {"experienceScore": 80}}
        self.assertEqual(selection_recovery.known_candidate_pool_filter_failures(
            {"sourceKey": "allianceRank", "dataMetrics": {"experienceScore": 4.9}}, settings), [])

    def test_old_pool_read_marks_known_bad_rows_without_writing_database(self):
        payload = {"settingsSnapshot": {"sourceScopedFilters": True,
                   "filters": {"delivery": {"月销": "≥500"}}}, "candidatePool": {"rows": [
            {"productId": "123", "sourceKey": "hotSpot", "dataMetrics": {"monthlySales": 90}},
            {"productId": "456", "sourceKey": "hotSpot", "dataMetrics": {}},
        ]}}
        self.connection.execute("UPDATE selection_run_batches SET payload_json=? WHERE batch_id='batch-a'",
                                (json.dumps(payload),))
        before = self.connection.execute("SELECT * FROM selection_run_batches WHERE batch_id='batch-a'").fetchone()
        result = selection_recovery.batch_dict(self.connection, before)
        self.assertTrue(result["payload"]["candidatePool"]["rows"][0]["analysisRejected"])
        self.assertNotIn("analysisRejected", result["payload"]["candidatePool"]["rows"][1])
        after = self.connection.execute("SELECT payload_json FROM selection_run_batches WHERE batch_id='batch-a'").fetchone()
        self.assertEqual(before["payload_json"], after["payload_json"])

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "recovery-test.db"
        selection_connection = selection_settings.connect(self.db_path)
        selection_connection.close()
        self.connection = selection_recovery.connect(self.db_path)
        selection_recovery.create_batch(self.connection, "batch-a", {
            "settingsSnapshot": {"candidateLimit": 1},
            "accounts": [{"id": 11, "name": "测试账号"}],
        })

    def tearDown(self):
        self.connection.close()
        self.temp_dir.cleanup()

    def test_candidate_list_cache_is_short_lived_and_batch_scoped(self):
        selection_recovery.update_batch(self.connection, "batch-a", "completed")
        selection_recovery.create_batch(self.connection, "cached", self._collector_batch(120, capped=True))
        key = {"accountId": 11, "sourceKey": "selectionSquare", "key": "profile/filter/cursor", "verificationLimit": 2}
        read = selection_recovery.candidate_list_cache
        self.assertIsNone(read(self.connection, "cached", key))
        candidate = {**self._collected_candidate(0), "imageUrl": "https://example.invalid/token"}
        preview = {
            "ok": True,
            "listCacheEligible": True,
            "prioritySourceResults": [{"sourceKey": "selectionSquare", "status": "read", "pagePath": "/private"}],
            "candidates": [candidate],
            "listVerification": {"checkedIds": [candidate["productId"]], "hasMore": True},
        }
        for error in ({"collectorStopReason": "平台验证"}, {"listCacheEligible": False},
                      {"listVerification": None}, {"candidates": []}):
            read(self.connection, "cached", {**key, "preview": {**preview, **error}})
            self.assertIsNone(read(self.connection, "cached", key))
        read(self.connection, "cached", {**key, "preview": preview})
        with selection_recovery.connect(self.db_path) as reopened:
            cached = read(reopened, "cached", key)
            self.assertTrue(cached["listCacheHit"])
            self.assertEqual(cached["listVerification"], preview["listVerification"])
            self.assertTrue(cached["candidates"][0]["capturedAt"])
            self.assertNotIn("imageUrl", cached["candidates"][0])
            self.assertNotIn("pagePath", cached["prioritySourceResults"][0])
            for changed in ({"accountId": 12}, {"sourceKey": "allianceRank"}, {"key": "profile/filter/new-cursor"}):
                self.assertIsNone(read(reopened, "cached", {**key, **changed}))
            self.assertIsNone(read(reopened, "batch-a", key))
            reopened.execute("UPDATE selection_list_cache SET captured_at=0")
            self.assertIsNone(read(reopened, "cached", key))
        reopened.close()

    def test_new_candidate_pool_rejects_a_target_above_collector_capacity(self):
        selection_recovery.update_batch(self.connection, "batch-a", "completed")
        batch = self._collector_batch(121, capped=True)
        with self.assertRaisesRegex(ValueError, "合计上限 120 件"):
            selection_recovery.create_batch(self.connection, "over-capacity", batch)
        self.assertIsNone(self.connection.execute(
            "SELECT 1 FROM selection_run_batches WHERE batch_id='over-capacity'"
        ).fetchone())

    def test_pool_checkpoint_keeps_unsuccessful_source_cursor_and_other_source_progress(self):
        selection_recovery.update_batch(self.connection, "batch-a", "completed")
        batch = self._collector_batch(120, capped=True)
        rules = [
            {"id": rule_id, "sourceKey": source_key, "categoryPath": ["101"], "target": 60}
            for rule_id, source_key in (("rank", "allianceRank"), ("square", "selectionSquare"))
        ]
        batch["settingsSnapshot"].update(candidatePoolMode="quota", candidatePoolQuotas=rules)
        selection_recovery.create_batch(self.connection, "source-progress", batch)
        selection_recovery.save_candidate_pool(self.connection, "source-progress", {
            "target": 120, "mode": "quota", "quotaRules": rules,
            "collectorAccountIds": [11, 12], "collectorAccountId": 11,
            "filterFingerprint": "source-progress",
            "rows": [{**self._collected_candidate(0), "quotaRuleId": "square"}],
            "sourceState": {"collectors": {"11": {
                "tabOffsets": {"allianceRank": 5, "selectionSquare": 2},
                "ruleStates": {
                    "rank": {"categoryTabOffset": 5, "exhausted": False, "nextRetryAt": "2026-12-15T00:10:00"},
                    "square": {"categoryTabOffset": 2, "exhausted": True},
                },
            }}},
        })
        snapshot = json.loads(self.connection.execute(
            "SELECT payload_json FROM selection_run_batches WHERE batch_id='source-progress'"
        ).fetchone()["payload_json"])["candidatePool"]
        state = snapshot["sourceState"]
        self.assertTrue(state["autoResumeAllowed"])
        self.assertEqual(len(snapshot["rows"]), 1)
        collector = state["collectors"]["11"]
        self.assertEqual(collector["tabOffsets"], {"allianceRank": 5, "selectionSquare": 2})
        self.assertEqual(collector["ruleStates"]["rank"]["nextRetryAt"], "2026-12-15T00:10:00")
        self.assertTrue(collector["ruleStates"]["square"]["exhausted"])

    def test_capped_pool_counts_unique_products_and_rejects_account_overflow(self):
        selection_recovery.update_batch(self.connection, "batch-a", "completed")
        batch = self._collector_batch(120, capped=True)
        selection_recovery.create_batch(self.connection, "capped", batch)
        rows = [self._collected_candidate(index) for index in range(60)]
        first = self._save_collector_rows("capped", 120, [*rows, rows[0]])
        self.assertEqual(first["count"], 60)
        with self.assertRaisesRegex(ValueError, "候选商品 61 件超过本批份额 60 件"):
            self._save_collector_rows("capped", 120, [self._collected_candidate(60)])
        self.assertEqual(self._save_collector_rows(
            "capped", 120, [self._collected_candidate(61, collector_id=12)]
        )["count"], 61)
        batch["settingsSnapshot"].pop("candidateCollectorShareLimit")
        with self.assertRaisesRegex(ValueError, "不能更换采集账号候选份额上限"):
            selection_recovery.refresh_candidate_fetch_batch(self.connection, "capped", batch)

    def test_sequential_pool_saves_each_round_using_snapshot_account_order(self):
        selection_recovery.update_batch(self.connection, "batch-a", "completed")
        cases = [
            (100, 60, [(11, 60), (12, 40)]),
            (200, 60, [(11, 60), (12, 60), (11, 60), (12, 20)]),
            (85, 30, [(11, 30), (12, 30), (11, 25)]),
        ]
        for target, limit, turns in cases:
            with self.subTest(target=target, limit=limit):
                batch_id = f"sequential-{target}"
                batch = self._collector_batch(target, capped=False)
                batch["settingsSnapshot"].update(
                    candidateCollectorShareLimit=limit, candidateCollectorSequentialQuota=True,
                )
                selection_recovery.create_batch(self.connection, batch_id, batch)
                count = 0
                for collector, take in turns:
                    rows = [self._collected_candidate(index, collector) for index in range(count, count + take)]
                    saved = self._save_collector_rows(batch_id, target, rows)
                    count += take
                    self.assertEqual(saved["count"], count)
                    if target == 100 and count == 60:
                        with self.assertRaisesRegex(ValueError, "超过本批份额 60 件"):
                            self._save_collector_rows(batch_id, target, [self._collected_candidate(count)])
                self.assertEqual(saved["status"], "ready")
                stored_rows = selection_recovery.recent_batch(self.connection)["payload"]["candidatePool"]["rows"]
                self.assertEqual(sum(row["collectedByAccountId"] == 11 for row in stored_rows),
                                 sum(take for collector, take in turns if collector == 11))
                selection_recovery.update_batch(self.connection, batch_id, "completed")

    def test_sequential_category_pool_keeps_rule_caps_and_credits_blocked_collector(self):
        selection_recovery.update_batch(self.connection, "batch-a", "completed")
        rules = [
            {"id": "square", "sourceKey": "selectionSquare", "categoryPath": ["101"], "target": 35},
            {"id": "rank", "sourceKey": "allianceRank", "categoryPath": ["101"], "target": 15},
        ]
        batch = self._collector_batch(50, capped=False)
        batch["settingsSnapshot"].update(
            candidateCollectorShareLimit=30, candidateCollectorSequentialQuota=True,
            candidateCollectorSourceShares=True, candidatePoolMode="quota", candidatePoolQuotas=rules,
        )
        selection_recovery.create_batch(self.connection, "sequential-category", batch)

        def save(rows):
            return selection_recovery.save_candidate_pool(self.connection, "sequential-category", {
                "target": 50, "mode": "quota", "quotaRules": rules,
                "collectorAccountIds": [11, 12], "collectorAccountId": 11,
                "filterFingerprint": "sequential-category", "sourceState": {"collectors": {}}, "rows": rows,
            })

        initial = [{**self._collected_candidate(index), "quotaRuleId": "square"} for index in range(30)]
        self.assertEqual(save(initial)["count"], 30)
        square = [{**self._collected_candidate(index), "quotaRuleId": "square", "fillsCollectorAccountId": 12}
                  for index in range(30, 36)]
        with self.assertRaisesRegex(ValueError, "受阻账号"):
            save(square[:1])
        selection_recovery.append_run_log(self.connection, "sequential-category", 0, {
            "stage": "采集账号状态", "code": "WARNING_CANDIDATE_COLLECTOR_PAGE_BLOCKED",
            "message": "账号受阻", "detail": "collectorId=12",
        })
        with self.assertRaisesRegex(ValueError, "超过单条有效品类配额"):
            save(square)
        rank = [{**self._collected_candidate(index), "quotaRuleId": "rank", "sourceKey": "allianceRank",
                 "fillsCollectorAccountId": 12} for index in range(36, 51)]
        self.assertEqual(save(square[:5] + rank)["status"], "ready")
        rows = selection_recovery.recent_batch(self.connection)["payload"]["candidatePool"]["rows"]
        self.assertEqual({row["collectedByAccountId"] for row in rows}, {11})
        self.assertEqual(sum(row.get("fillsCollectorAccountId") == 12 for row in rows), 20)

    def test_pool_refresh_preserves_legacy_and_sequential_snapshot_rules(self):
        selection_recovery.update_batch(self.connection, "batch-a", "completed")
        for limit, sequential in [(None, False), (60, False), (100, False), (60, True)]:
            with self.subTest(limit=limit, sequential=sequential):
                batch_id = f"refresh-{limit}-{sequential}"
                batch = self._collector_batch(100, capped=False)
                settings = batch["settingsSnapshot"]
                if limit is not None:
                    settings["candidateCollectorShareLimit"] = limit
                if sequential:
                    settings["candidateCollectorSequentialQuota"] = True
                selection_recovery.create_batch(self.connection, batch_id, batch)
                refresh = {**batch, "settingsSnapshot": {**settings, "candidateLimit": 3}}
                saved = selection_recovery.refresh_candidate_fetch_batch(self.connection, batch_id, refresh)
                self.assertEqual(saved["payload"]["settingsSnapshot"], refresh["settingsSnapshot"])
                refresh["settingsSnapshot"]["candidateCollectorSequentialQuota"] = not sequential
                with self.assertRaisesRegex(ValueError, "不能更换采集账号候选份额分配方式"):
                    selection_recovery.refresh_candidate_fetch_batch(self.connection, batch_id, refresh)
                selection_recovery.update_batch(self.connection, batch_id, "completed")

    def test_sequential_pool_rejects_invalid_collector_limits(self):
        selection_recovery.update_batch(self.connection, "batch-a", "completed")
        batch = self._collector_batch(10, capped=False)
        batch["settingsSnapshot"]["candidateCollectorSequentialQuota"] = True
        with self.assertRaisesRegex(ValueError, "候选配额须为正整数"):
            selection_recovery.create_batch(self.connection, "missing-limit", batch)
        for invalid_limit in (0, -1, 2.5, True, "30"):
            with self.subTest(limit=invalid_limit):
                batch["settingsSnapshot"]["candidateCollectorShareLimit"] = invalid_limit
                with self.assertRaisesRegex(ValueError, "候选配额须为正整数"):
                    selection_recovery.create_batch(self.connection, "invalid-limit", batch)

    def test_legacy_batch_is_unchanged_and_new_history_import_respects_shares(self):
        selection_recovery.update_batch(self.connection, "batch-a", "completed")
        legacy = self._collector_batch(300, capped=False)
        selection_recovery.create_batch(self.connection, "legacy-pool", legacy)
        self._save_collector_rows("legacy-pool", 300, [self._collected_candidate(index) for index in range(101)])
        selection_recovery.update_batch(self.connection, "legacy-pool", "completed")
        selection_recovery.create_batch(self.connection, "new-pool", self._collector_batch(120, capped=True))
        result = selection_recovery.reuse_candidate_pool(
            self.connection, "new-pool", "share-limit-test", "legacy-pool"
        )
        self.assertEqual(result["importedCount"], 60)
        self.assertEqual(selection_recovery.saved_candidate_pool_settings(
            self.connection, "legacy-pool"
        )["pool"]["count"], 101)

    def test_requested_source_totals_are_divided_across_collectors(self):
        selection_recovery.update_batch(self.connection, "batch-a", "completed")
        batch = self._collector_batch(120, capped=True)
        settings = batch["settingsSnapshot"]
        rules = [
            {"id": source, "sourceKey": source, "categoryPath": ["101"], "target": target}
            for source, target in (("hotSpot", 20), ("allianceRank", 50), ("selectionSquare", 50))
        ]
        settings.update(candidatePoolMode="quota", candidatePoolQuotas=rules, candidateCollectorSourceShares=True)
        expected = {(account, rule["sourceKey"]): rule["target"] // 2
                    for account in (11, 12) for rule in rules}
        self.assertEqual(selection_recovery._collector_source_shares(settings), expected)
        selection_recovery.create_batch(self.connection, "source-shares", batch)

        def save(rows):
            return selection_recovery.save_candidate_pool(self.connection, "source-shares", {
                "target": 120, "mode": "quota", "quotaRules": rules,
                "collectorAccountIds": [11, 12], "collectorAccountId": 11,
                "filterFingerprint": "source-share-test", "sourceState": {"collectors": {}}, "rows": rows,
            })

        rows = []
        for rule in rules:
            for _ in range(rule["target"] // 2):
                row = self._collected_candidate(len(rows))
                rows.append({**row, "sourceKey": rule["sourceKey"], "quotaRuleId": rule["id"]})
        self.assertEqual(save(rows)["count"], 60)
        # Another collector's unused share cannot increase this collector's hotspot allowance.
        extra = {**self._collected_candidate(999, 12), "sourceKey": "hotSpot", "quotaRuleId": "hotSpot"}
        self.assertEqual(save([extra])["count"], 61)
        overflow = [{**self._collected_candidate(1000 + index, 12),
                     "sourceKey": "hotSpot", "quotaRuleId": "hotSpot"} for index in range(10)]
        with self.assertRaisesRegex(ValueError, "来源分配份额"):
            save(overflow)
        other_rows = [{**row, "productId": str(910000000 + index), "collectedByAccountId": 12}
                      for index, row in enumerate(rows) if index != 0]
        self.assertEqual(save(other_rows)["count"], 120)

    def test_previous_100_limit_snapshot_can_still_resume(self):
        settings = self._collector_batch(200, capped=True)["settingsSnapshot"]
        settings["candidateCollectorShareLimit"] = 100
        self.assertEqual(selection_recovery._capped_collector_shares(settings), {11: 100, 12: 100})
        self.assertIsNone(selection_recovery._collector_source_shares(settings))

    @staticmethod
    def _collector_batch(target, capped):
        settings = {"candidatePoolTarget": target, "candidateCollectorAccountIds": [11, 12]}
        if capped:
            settings["candidateCollectorShareLimit"] = 60
        return {"settingsSnapshot": settings, "accounts": [{"id": 11}, {"id": 12}]}

    @staticmethod
    def _collected_candidate(index, collector_id=11):
        return {
            "productId": str(810000000 + index), "commodityId": str(820000000 + index),
            "title": "模拟候选", "sourceKey": "selectionSquare",
            "collectedByAccountId": collector_id, "sourceCategoryIds": ["101"],
            "categoryStatus": "source_level", "capturedAt": selection_recovery.now_text(),
        }

    def _save_collector_rows(self, batch_id, target, rows):
        return selection_recovery.save_candidate_pool(self.connection, batch_id, {
            "target": target, "collectorAccountIds": [11, 12],
            "collectorAccountId": 11, "filterFingerprint": "share-limit-test",
            "sourceState": {"collectors": {}}, "rows": rows,
        })

    def test_product_list_includes_uploaded_only_products_and_material_quality(self):
        self.connection.execute(
            "CREATE TABLE qianchuan_upload_jobs (id INTEGER PRIMARY KEY, account_id INTEGER, "
            "qianchuan_account_id INTEGER, product_id TEXT, remote_material_id TEXT, "
            "material_evaluation TEXT, evaluation_checked_at TEXT, completed_at TEXT, "
            "updated_at TEXT, status TEXT)"
        )
        self.connection.execute(
            "INSERT INTO product_list_rows "
            "(account_id, account_name, product_id, title, batch_id, selected_at, updated_at) "
            "VALUES (11, '测试账号', '1111111111111111111', '已选商品', 'batch-a', '2026-11-08T09:00:00', '2026-11-08T09:00:00')"
        )
        self.connection.executemany(
            "INSERT INTO qianchuan_upload_jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'succeeded')",
            [
                (1, 11, 2, '1111111111111111111', '90000001', '首发', '2026-11-08T10:00:00', '2026-11-08T09:30:00', '2026-11-08T10:00:00'),
                (2, 12, 3, '2222222222222222222', '90000002', '搬运', '2026-11-08T11:00:00', '2026-11-08T10:30:00', '2026-11-08T11:00:00'),
                (3, 12, 3, '2222222222222222222', '90000002', '搬运', '2026-11-08T11:10:00', '2026-11-08T10:30:00', '2026-11-08T11:10:00'),
                (4, 12, 3, '2222222222222222222', '90000003', '', '', '2026-11-08T10:30:00', '2026-11-08T11:20:00'),
            ],
        )
        result = selection_recovery.list_product_rows(self.connection)
        self.assertEqual(result['total'], 2)
        existing = next(row for row in result['rows'] if row['productId'].startswith('111'))
        uploaded_only = next(row for row in result['rows'] if row['productId'].startswith('222'))
        self.assertEqual((existing['status'], existing['materialFirstCount']), ('uploaded', 1))
        self.assertEqual(uploaded_only['recordSource'], 'qianchuan_upload')
        self.assertEqual((uploaded_only['materialCount'], uploaded_only['materialMovedCount'], uploaded_only['materialPendingCount']), (2, 1, 1))
        self.assertEqual(selection_recovery.list_product_rows(self.connection, account_id=12, status='uploaded')['total'], 1)
        self.assertEqual(selection_recovery.list_product_rows(self.connection, query='222222')['total'], 1)
        self.assertEqual(selection_recovery.list_product_rows(self.connection, status='pending')['total'], 0)

    def test_product_list_hides_stale_unattempted_rows_after_another_account_adds(self):
        pending = "3749180760217747632"
        skipped = "3749180760217747633"
        uncertain = "3749180760217747634"
        products = (pending, skipped, uncertain)
        selection_recovery.update_account(self.connection, "batch-a", 11, {
            "stage": "cart_pending",
            "candidates": [{"productId": pid, "cardIndex": i} for i, pid in enumerate(products)],
            "selectedIndexes": [0, 1, 2],
            "completed": [
                {"productId": skipped, "skipped": True, "cartAttempted": False},
                {"productId": uncertain, "cartAttempted": True},
            ],
        })
        self.assertEqual(selection_recovery.list_product_rows(self.connection, account_id=11)["total"], 3)
        for pid in products:
            selection_recovery.record_quota_once(self.connection, "batch-a", 12, pid, "cart", 0)
        self.connection.execute(
            "INSERT INTO product_list_rows "
            "(account_id, account_name, product_id, status, batch_id, selected_at, updated_at) "
            "VALUES (12, '归属账号', ?, 'cart_added', 'batch-a', '2026-11-08T10:00:00', '2026-11-08T10:00:00')",
            (pending,),
        )

        self.assertEqual(selection_recovery.list_product_rows(self.connection, account_id=11, status="pending")["total"], 0)
        rows = selection_recovery.list_product_rows(self.connection)["rows"]
        self.assertEqual({(row["accountId"], row["productId"], row["status"]) for row in rows},
                         {(11, uncertain, "needs_review"), (12, pending, "cart_added")})
        self.assertEqual(self.connection.execute("SELECT count(*) FROM product_list_rows").fetchone()[0], 4)
        account = selection_recovery.get_account(self.connection, "batch-a", 11)
        self.assertEqual(account["selectedIndexes"], [0, 1, 2])

    def test_product_list_write_filters_only_candidates_with_single_confirmed_owner(self):
        owned = "3749180760217747632"
        conflicting = "3749180760217747633"
        uncertain = "3749180760217747634"
        unowned = "3749180760217747635"
        products = (owned, conflicting, uncertain, unowned)
        self.connection.execute(
            "CREATE TABLE selection_local_registry (product_id TEXT PRIMARY KEY, account_key TEXT, state TEXT)"
        )
        self.connection.executemany("INSERT INTO selection_local_registry VALUES (?, ?, ?)", [
            (owned, "local:12", "COMMITTED"),
            (conflicting, "local:12", "COMMITTED"),
            (uncertain, "local:11", "UNCERTAIN"),
            (unowned, "legacy:unknown", "COMMITTED"),
        ])
        selection_recovery.record_quota_once(self.connection, "batch-a", 13, conflicting, "cart", 0)
        selection_recovery.record_quota_once(self.connection, "batch-a", 12, uncertain, "cart", 0)
        selection_recovery.update_account(self.connection, "batch-a", 11, {
            "stage": "cart_pending",
            "candidates": [{"productId": pid, "cardIndex": i} for i, pid in enumerate(products)],
            "selectedIndexes": [0, 1, 2, 3],
        })

        stored = {row["product_id"] for row in self.connection.execute("SELECT product_id FROM product_list_rows")}
        self.assertEqual(stored, {conflicting, uncertain, unowned})
        listed = selection_recovery.list_product_rows(self.connection, account_id=11, status="pending")
        self.assertEqual({row["productId"] for row in listed["rows"]}, stored)

    def test_running_batch_and_candidate_checkpoint_survive_reopen(self):
        selection_recovery.update_account(self.connection, "batch-a", 11, {
            "state": "in_progress",
            "stage": "cart_pending",
            "candidates": [{"productId": "product-1", "cardIndex": 3}],
            "selectedIndexes": [3],
            "sourcePoolState": {"sources": {"hotSpot": {"fingerprint": "abc", "productCount": 10}},
                                "samePoolCount": 1, "nextRetryAt": "2026-11-15T12:00:00"},
        })
        self.connection.close()

        self.connection = selection_recovery.connect(self.db_path)
        batch = selection_recovery.latest_incomplete_batch(self.connection)
        self.assertEqual(batch["batchId"], "batch-a")
        self.assertEqual(batch["accounts"][0]["stage"], "cart_pending")
        self.assertEqual(batch["accounts"][0]["candidates"][0]["productId"], "product-1")
        self.assertEqual(batch["accounts"][0]["selectedIndexes"], [3])
        self.assertEqual(batch["accounts"][0]["sourcePoolState"]["sources"]["hotSpot"]["fingerprint"], "abc")

    def test_quota_events_are_idempotent_on_recovery(self):
        first_cart = selection_recovery.record_quota_once(
            self.connection, "batch-a", 11, "product-1", "cart", 0
        )
        repeated_cart = selection_recovery.record_quota_once(
            self.connection, "batch-a", 11, "product-1", "cart", 0
        )
        first_video = selection_recovery.record_quota_once(
            self.connection, "batch-a", 11, "product-1", "video", 1
        )
        repeated_video = selection_recovery.record_quota_once(
            self.connection, "batch-a", 11, "product-1", "video", 1
        )

        self.assertTrue(first_cart["applied"])
        self.assertFalse(repeated_cart["applied"])
        self.assertTrue(first_video["applied"])
        self.assertFalse(repeated_video["applied"])
        self.assertEqual(repeated_video["usage"], {"products": 1, "videos": 1})

    def test_platform_failure_remains_pending_after_application_restart(self):
        selection_recovery.update_account(self.connection, "batch-a", 11, {
            "state": "failed", "stage": "candidate_fetch", "error": "模拟百应请求失败"
        })
        self.connection.close()
        self.connection = selection_recovery.connect(self.db_path)

        pending = selection_recovery.latest_incomplete_batch(self.connection)
        self.assertEqual(pending["accounts"][0]["state"], "failed")
        self.assertEqual(pending["accounts"][0]["error"], "模拟百应请求失败")

        selection_recovery.update_account(self.connection, "batch-a", 11, {
            "state": "in_progress", "error": ""
        })
        self.assertEqual(selection_recovery.latest_incomplete_batch(self.connection)["accounts"][0]["state"], "in_progress")

    def test_candidate_fetch_failure_can_safely_refresh_to_current_settings(self):
        selection_recovery.update_account(self.connection, "batch-a", 11, {
            "state": "failed", "stage": "candidate_fetch", "error": "旧类目未应用"
        })
        refreshed = selection_recovery.refresh_candidate_fetch_batch(self.connection, "batch-a", {
            "settingsSnapshot": {"candidateLimit": 3, "categorySelection": {"level1": ["current"]}},
            "accountContexts": {"11": {"settings": {"categorySelection": {"level1": ["current"]}}}},
            "reviewedAccountId": None,
            "reviewedProductIds": None,
            "accounts": [{"id": 11, "name": "测试账号"}],
        })

        self.assertEqual(refreshed["state"], "in_progress")
        self.assertEqual(refreshed["payload"]["settingsSnapshot"]["categorySelection"]["level1"], ["current"])
        self.assertEqual(refreshed["accounts"][0]["state"], "queued")
        self.assertEqual(refreshed["accounts"][0]["stage"], "queued")
        self.assertEqual(refreshed["accounts"][0]["error"], "")

    def test_candidate_settings_cannot_refresh_after_cart_checkpoint(self):
        selection_recovery.update_account(self.connection, "batch-a", 11, {
            "state": "needs_retry", "stage": "cart_pending",
            "candidates": [{"productId": "product-1"}], "selectedIndexes": [0]
        })
        with self.assertRaisesRegex(ValueError, "沿用原批次快照"):
            selection_recovery.refresh_candidate_fetch_batch(self.connection, "batch-a", {
                "settingsSnapshot": {"candidateLimit": 2},
                "accounts": [{"id": 11, "name": "测试账号"}],
            })

    def test_database_rejects_a_second_unfinished_batch(self):
        with self.assertRaises(sqlite3.IntegrityError):
            selection_recovery.create_batch(self.connection, "batch-b", {
                "settingsSnapshot": {},
                "accounts": [{"id": 12, "name": "第二账号"}],
            })

    def test_cli_persists_a_batch_from_stdin_and_returns_json(self):
        cli_db = Path(self.temp_dir.name) / "cli-recovery.db"
        payload = json.dumps({
            "settingsSnapshot": {"candidateLimit": 1},
            "accounts": [{"id": 22, "name": "命令行测试账号"}],
        })
        result = subprocess.run(
            [sys.executable, str(Path(selection_recovery.__file__)), "--db", str(cli_db),
             "batch", "create", "--batch-id", "cli-batch"],
            input=payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"},
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        parsed = json.loads(result.stdout)
        self.assertEqual(parsed["batch"]["batchId"], "cli-batch")
        self.assertEqual(parsed["batch"]["accounts"][0]["state"], "queued")

    def test_latest_read_on_missing_database_does_not_create_file(self):
        missing_db = Path(self.temp_dir.name) / "missing.db"
        result = subprocess.run(
            [sys.executable, str(Path(selection_recovery.__file__)), "--db", str(missing_db),
             "batch", "latest"],
            capture_output=True, text=True, encoding="utf-8", timeout=5,
            env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"},
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(json.loads(result.stdout), {"batch": None})
        self.assertFalse(missing_db.exists())

    def test_latest_read_does_not_wait_for_writer(self):
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            result = subprocess.run(
                [sys.executable, str(Path(selection_recovery.__file__)), "--db", str(self.db_path),
                 "batch", "latest"],
                capture_output=True, text=True, encoding="utf-8", timeout=5,
                env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"},
                check=False,
            )
        finally:
            self.connection.rollback()
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(json.loads(result.stdout)["batch"]["batchId"], "batch-a")

    def test_checkpoint_output_is_one_line_and_history_remains_complete(self):
        for index in range(205):
            selection_recovery.append_run_log(self.connection, "batch-a", 11, {
                "stage": "候选检查", "code": "INFO_TEST", "message": f"第 {index} 条日志",
            })
        result = subprocess.run(
            [sys.executable, str(Path(selection_recovery.__file__)), "--db", str(self.db_path),
             "batch", "latest"],
            capture_output=True, text=True, encoding="utf-8", timeout=5,
            env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"},
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(len(result.stdout.splitlines()), 1)
        logs = json.loads(result.stdout)["batch"]["runLogs"]
        self.assertEqual(len(logs), 200)
        self.assertEqual(logs[0]["message"], "第 5 条日志")
        self.assertEqual(logs[-1]["message"], "第 204 条日志")
        self.assertEqual(len(selection_recovery.list_run_logs(self.connection, "batch-a")), 205)

    def test_completed_batch_is_not_returned_as_pending(self):
        selection_recovery.update_account(self.connection, "batch-a", 11, {
            "state": "completed", "stage": "completed"
        })
        selection_recovery.update_batch(self.connection, "batch-a", "completed")
        self.assertIsNone(selection_recovery.latest_incomplete_batch(self.connection))

    def test_terminal_failed_batch_is_readable_and_not_returned_as_pending(self):
        selection_recovery.update_account(self.connection, "batch-a", 11, {
            "state": "failed",
            "stage": "candidate_fetch",
            "error": "CATEGORY_FILTER_APPLY_FAILED：自动重试耗尽",
        })

        failed = selection_recovery.update_batch(self.connection, "batch-a", "failed")

        self.assertEqual(failed["state"], "failed")
        self.assertIsNone(selection_recovery.latest_incomplete_batch(self.connection))
        history = selection_recovery.list_batches(self.connection, state="failed")
        self.assertEqual(history["total"], 1)
        self.assertEqual(history["items"][0]["batchId"], "batch-a")
        with self.assertRaisesRegex(ValueError, "批次已失败结束"):
            selection_recovery.update_batch(self.connection, "batch-a", "needs_retry")

    def test_abandon_pending_batch_preserves_checkpoint_and_frees_batch_slot(self):
        candidate_snapshot = [{"productId": "product-1", "cardIndex": 3}]
        selection_recovery.update_account(self.connection, "batch-a", 11, {
            "state": "failed",
            "stage": "cart_pending",
            "error": "平台响应失败",
            "candidates": candidate_snapshot,
            "selectedIndexes": [3],
        })
        selection_recovery.update_batch(self.connection, "batch-a", "needs_retry")

        ended = selection_recovery.abandon_batch(self.connection, "batch-a", "人工确认结束并保留记录")

        self.assertEqual(ended["state"], "abandoned")
        self.assertEqual(ended["accounts"][0]["state"], "failed")
        self.assertEqual(ended["accounts"][0]["stage"], "cart_pending")
        self.assertEqual(ended["accounts"][0]["candidates"], candidate_snapshot)
        self.assertEqual(ended["accounts"][0]["selectedIndexes"], [3])
        self.assertEqual(ended["payload"]["abandonment"]["reason"], "人工确认结束并保留记录")
        self.assertTrue(ended["payload"]["abandonment"]["checkpointPreserved"])
        self.assertIsNone(selection_recovery.latest_incomplete_batch(self.connection))
        with self.assertRaisesRegex(ValueError, "检查点只读保留"):
            selection_recovery.update_account(self.connection, "batch-a", 11, {"error": "不应更新"})
        with self.assertRaisesRegex(ValueError, "重新启用"):
            selection_recovery.update_batch(self.connection, "batch-a", "needs_retry")
        with self.assertRaisesRegex(ValueError, "不能新增配额事件"):
            selection_recovery.record_quota_once(
                self.connection, "batch-a", 11, "product-1", "cart", 0
            )

        created = selection_recovery.create_batch(self.connection, "batch-b", {
            "settingsSnapshot": {"candidateLimit": 1},
            "accounts": [{"id": 12, "name": "新批次账号"}],
        })
        self.assertEqual(created["batchId"], "batch-b")

    def test_abandon_rejects_active_or_running_batch(self):
        with self.assertRaisesRegex(ValueError, "仅允许结束 needs_retry"):
            selection_recovery.abandon_batch(self.connection, "batch-a", "过时批次")


if __name__ == "__main__":
    unittest.main()
