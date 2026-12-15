#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""付费计划自动触发的隔离回归：历史商品、幂等与提交不确定态。"""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
import json
import io
import sys
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import db
import selection_recovery
import baiying_cache
import publish_queue
import qianchuan_plan as plan
import qianchuan_upload
import qianchuan_plan_supplement_browser as supplement_browser
from qianchuan_plan_browser import plan_id_in_list_text


class QianchuanPlanTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "isolated.sqlite"
        db.init_db(self.path)
        selection_recovery.connect(self.path).close()
        self.connection = sqlite3.connect(self.path)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.execute("CREATE TABLE baiying_products(product_id TEXT PRIMARY KEY, account_id INTEGER, cos_ratio REAL)")
        self.addCleanup(self.connection.close)
        self.account_id = int(db.add_account(self.connection, "隔离账号", "douyin", None)["account"]["id"])
        publish_queue.ensure_schema(self.connection)
        qc = self.connection.execute(
            "INSERT INTO qianchuan_accounts(qc_name,qc_id,created_at) VALUES (?,?,?)",
            ("隔离千川", "1878909235499335", db.now_text()),
        )
        self.qc_id = int(qc.lastrowid)
        self.connection.execute(
            "INSERT INTO account_qianchuan(account_row_id,qianchuan_row_id,created_at) VALUES (?,?,?)",
            (self.account_id, self.qc_id, db.now_text()),
        )
        principal=self.connection.execute("INSERT INTO qianchuan_principal_accounts(name,created_at,updated_at) VALUES (?,?,?)",
            ("隔离主体",db.now_text(),db.now_text())).lastrowid
        self.connection.execute("UPDATE accounts SET qianchuan_id=?,qianchuan_principal_id=? WHERE id=?",
            ("1878909235499335",principal,self.account_id))
        plan.ensure_schema(self.connection)
        self.connection.commit()

    def add_published(self, product_id: str, published_at: str) -> int:
        self.connection.execute(
            "INSERT OR REPLACE INTO baiying_products(product_id,account_id,cos_ratio) VALUES (?,?,?)",
            (product_id, self.account_id, 20.0),
        )
        cursor = self.connection.execute(
            "INSERT INTO publish_queue(account_id,product_id,product_name,video_path,video_key,"
            "title,schedule_at,platform_status,published_at,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (self.account_id, product_id, "隔离商品", "D:/isolated/video.mp4",
             product_id + ".mp4", "作品标题", published_at, "published", published_at,
             published_at, published_at),
        )
        queue_id=int(cursor.lastrowid)
        batch_id=f"isolated-completed-{queue_id}"
        self.connection.execute("INSERT INTO selection_run_batches(batch_id,state,payload_json,created_at,updated_at) VALUES (?,?,?,?,?)",
            (batch_id,"completed","{}",published_at,published_at))
        self.connection.execute("INSERT INTO selection_run_accounts(batch_id,account_id,account_name,sequence_no,state,stage,error,completed_json,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (batch_id,self.account_id,"隔离账号",0,"completed","completed","",
             json.dumps([{"productId":product_id,"publishQueueTaskId":queue_id,"cartAdded":True,"publishQueueStatus":"published"}]),published_at))
        self.connection.commit()
        return queue_id

    def cli(self, *args: str) -> dict:
        output = io.StringIO()
        with patch.object(sys, "argv", ["qianchuan_plan.py", "--db", str(self.path), *args]):
            with redirect_stdout(output):
                self.assertEqual(plan.main(), 0)
        return json.loads(output.getvalue())

    def test_enabling_does_not_backfill_old_paid_plans(self) -> None:
        self.add_published("1111111111111111111", "2020-01-01T00:00:00")
        settings = plan.save_settings(self.connection, self.qc_id, 50, "my_video", True, True, True, False)
        self.assertTrue(settings["activated_at"])
        self.assertEqual(plan.sync(self.connection)["created"], 0)
        self.add_published("2222222222222222222", "2099-01-01T00:00:00")
        self.assertEqual(plan.sync(self.connection)["created"], 1)
        self.assertEqual(plan.sync(self.connection)["created"], 0)
        saved = plan.save_settings(self.connection, self.qc_id, 55, "my_video", True, True, True, False)
        self.assertEqual(saved["activated_at"], settings["activated_at"])

    def test_roi_waits_for_same_account_commission_and_then_recovers(self) -> None:
        plan.save_settings(self.connection, self.qc_id, 50, "my_video", True, True, True, False)
        product_id = "5555555555555555555"
        self.add_published(product_id, "2099-01-01T00:00:00")
        self.connection.execute("UPDATE baiying_products SET account_id=? WHERE product_id=?",
                                (self.account_id + 1, product_id))
        self.connection.commit()
        self.assertEqual(plan.sync(self.connection)["created"], 1)
        job = self.connection.execute("SELECT * FROM qianchuan_plan_jobs WHERE product_id=?",
                                      (product_id,)).fetchone()
        self.assertEqual(job["status"], "blocked")
        self.assertEqual(job["roi_target"], 0)
        self.connection.execute("UPDATE baiying_products SET account_id=?,cos_ratio=NULL WHERE product_id=?",
                                (self.account_id, product_id))
        self.connection.commit()
        self.assertEqual(plan.sync(self.connection)["created"], 0)
        self.assertEqual(self.connection.execute("SELECT status FROM qianchuan_plan_jobs WHERE id=?",
                                                 (job["id"],)).fetchone()[0], "blocked")
        self.connection.execute("UPDATE baiying_products SET cos_ratio=20 WHERE product_id=?", (product_id,))
        self.connection.commit()
        self.assertEqual(plan.sync(self.connection)["created"], 0)
        recovered = self.connection.execute("SELECT * FROM qianchuan_plan_jobs WHERE id=?",
                                            (job["id"],)).fetchone()
        self.assertEqual(recovered["status"], "ready")
        self.assertEqual(recovered["commission_rate"], 20)
        self.assertEqual(recovered["roi_target"], 5)
        self.connection.execute("UPDATE baiying_products SET account_id=? WHERE product_id=?",
                                (self.account_id + 1, product_id))
        self.connection.commit()
        with self.assertRaisesRegex(ValueError, "佣金率"):
            plan.claim(self.connection, int(job["id"]))
        plan.sync(self.connection)
        blocked_again = self.connection.execute("SELECT * FROM qianchuan_plan_jobs WHERE id=?",
                                                (job["id"],)).fetchone()
        self.assertEqual((blocked_again["status"], blocked_again["commission_rate"], blocked_again["roi_target"]),
                         ("blocked", 0, 0))
        self.connection.execute("UPDATE baiying_products SET account_id=?,cos_ratio=25 WHERE product_id=?",
                                (self.account_id, product_id))
        self.connection.commit()
        plan.sync(self.connection)
        self.assertEqual(self.connection.execute("SELECT roi_target FROM qianchuan_plan_jobs WHERE id=?",
                                                 (job["id"],)).fetchone()[0], 4)
        self.connection.execute("UPDATE baiying_products SET cos_ratio=20 WHERE product_id=?", (product_id,))
        self.connection.commit()
        with self.assertRaisesRegex(ValueError, "佣金率已变化"):
            plan.claim(self.connection, int(job["id"]))
        plan.sync(self.connection)
        self.assertEqual(self.connection.execute("SELECT roi_target FROM qianchuan_plan_jobs WHERE id=?",
                                                 (job["id"],)).fetchone()[0], 5)

    def test_scheduler_lists_old_ready_jobs_and_due_supplements(self) -> None:
        self.bind_plan_principal()
        plan.save_settings(self.connection, self.qc_id, 50, "my_video", True, True, True, False)
        for number in range(205):
            self.add_published(str(7000000000000000000 + number), "2099-01-01T00:00:00")
        self.assertEqual(plan.sync(self.connection)["created"], 205)
        oldest = int(self.connection.execute("SELECT min(id) FROM qianchuan_plan_jobs").fetchone()[0])
        self.connection.execute("UPDATE qianchuan_plan_jobs SET status='published' WHERE id<>?", (oldest,))
        self.connection.commit()
        self.assertEqual([row["id"] for row in self.cli("jobs", "--status", "ready")["rows"]], [oldest])
        self.assertEqual([row["id"] for row in self.cli("jobs", "--id", str(oldest))["rows"]], [oldest])
        self.assertEqual(self.cli("jobs", "--status", "ready", "--offset", "1")["rows"], [])
        now = datetime.now()
        for number, scheduled in enumerate((now - timedelta(minutes=1), now + timedelta(days=1)), start=1):
            self.connection.execute("""INSERT INTO qianchuan_plan_supplements
                (plan_job_id,remote_material_id,scheduled_at,created_at,updated_at)
                VALUES (?,?,?,?,?)""", (oldest, str(7700000000000000000 + number),
                                  scheduled.isoformat(timespec="seconds"), db.now_text(), db.now_text()))
        self.connection.commit()
        due = self.cli("supplement-jobs", "--status", "scheduled", "--due-only")["rows"]
        self.assertEqual(len(due), 1)
        self.assertEqual([row["id"] for row in self.cli("supplement-jobs", "--id", str(due[0]["id"]))["rows"]],
                         [due[0]["id"]])

    def test_cache_preserves_known_account_commission_against_unknown_capture(self) -> None:
        cache_path = Path(self.temp.name) / "cache.sqlite"
        product_id = "6666666666666666666"
        baiying_cache.upsert_product(cache_path, product_id, "商品", "", 20.0, account_id=1)
        unknown = baiying_cache.upsert_product(cache_path, product_id, "商品", "", 5.0)
        self.assertEqual(unknown["product"]["account_id"], 1)
        self.assertEqual(unknown["product"]["cos_ratio"], 20.0)
        changed = baiying_cache.upsert_product(cache_path, product_id, "商品", "", None, account_id=2)
        self.assertEqual(changed["product"]["account_id"], 2)
        self.assertIsNone(changed["product"]["cos_ratio"])
        baiying_cache.upsert_product(cache_path, product_id, "商品", "", 30.0, account_id=2)
        moved = baiying_cache.set_commodity(cache_path, product_id, "9876543210987654321", account_id=1)
        self.assertEqual(moved["product"]["account_id"], 1)
        self.assertIsNone(moved["product"]["cos_ratio"])

    def test_submission_requires_verified_remote_id_and_never_reclaims(self) -> None:
        plan.save_settings(self.connection, self.qc_id, 50, "my_video", True, True, True, False)
        self.add_published("3333333333333333333", "2099-01-01T00:00:00")
        plan.sync(self.connection)
        job_id = int(self.connection.execute("SELECT id FROM qianchuan_plan_jobs").fetchone()[0])
        self.assertEqual(plan.claim(self.connection, job_id)["job"]["status"], "submitting")
        with self.assertRaisesRegex(ValueError, "计划 ID"):
            plan.finish(self.connection, job_id, "published", True)
        plan.finish(self.connection, job_id, "needs_review", True, reason="平台回执不明确")
        with self.assertRaisesRegex(ValueError, "不会重复发布"):
            plan.claim(self.connection, job_id)
        with patch.object(plan, "usable_material_ids", side_effect=AssertionError("终态计划不应反复扫描素材")):
            self.assertEqual(plan.sync(self.connection)["created"], 0)

    def test_ready_plan_ignores_upload_review_but_respects_plan_review(self) -> None:
        qianchuan_upload.ensure_schema(self.connection)
        plan.save_settings(self.connection, self.qc_id, 100, "my_video", True, True, True, False)
        self.add_published("3999999999999999999", "2099-01-01T00:00:00")
        self.assertEqual(plan.sync(self.connection)["created"], 1)
        job_id = int(self.connection.execute("SELECT id FROM qianchuan_plan_jobs").fetchone()[0])
        candidate = plan.plan_candidates(self.connection)["rows"][0]
        self.assertEqual(candidate["existingPlanId"], job_id)
        self.assertTrue(candidate["existingPlanRunnable"])
        self.assertFalse(candidate["canCreate"])

        group_id = int(self.connection.execute(
            "INSERT INTO qianchuan_quota_groups(name,created_at) VALUES (?,?)",
            ("隔离待核查组", db.now_text())).lastrowid)
        self.connection.execute("""INSERT INTO qianchuan_upload_jobs
            (asset_id,account_id,qianchuan_account_id,quota_group_id,product_id,file_path,material_name,
             status,scheduled_date,created_at,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (1, self.account_id, self.qc_id, group_id, "3888888888888888888",
             "D:/isolated/review.mp4", "review.mp4", "needs_review", "2099-01-01",
             db.now_text(), db.now_text()))
        self.connection.commit()
        self.assertTrue(plan.plan_candidates(self.connection)["rows"][0]["existingPlanRunnable"])

        other_queue = self.add_published("3777777777777777777", "2099-01-01T00:00:00")
        self.assertEqual(plan.sync(self.connection)["created"], 1)
        other_job_id = int(self.connection.execute(
            "SELECT id FROM qianchuan_plan_jobs WHERE publish_queue_id=?", (other_queue,)).fetchone()[0])
        plan.claim(self.connection, other_job_id)
        plan.finish(self.connection, other_job_id, "needs_review", True, reason="计划提交回执丢失")
        candidate = next(row for row in plan.plan_candidates(self.connection)["rows"]
                         if row["existingPlanId"] == job_id)
        self.assertFalse(candidate["existingPlanRunnable"])
        self.assertIn("计划提交结果待核查", candidate["reason"])
        with self.assertRaisesRegex(ValueError, "计划提交结果待核查"):
            plan.claim(self.connection, job_id)
        self.cli("resolve-present", "--id", str(other_job_id), "--remote-plan-id", "1880000000000001",
                 "--reason", "人工在千川精确确认已发布计划")
        self.assertEqual(plan.claim(self.connection, job_id)["job"]["status"], "submitting")
        self.assertEqual(self.connection.execute(
            "SELECT status FROM qianchuan_upload_jobs").fetchone()[0], "needs_review")

    def test_plan_logs_include_upload_summary_and_remote_material_ids(self) -> None:
        qianchuan_upload.ensure_schema(self.connection)
        plan.save_settings(self.connection, self.qc_id, 100, "uploaded", True, True, True, False)
        product_id = "3888888888888888888"
        queue_id = self.add_published(product_id, "2099-01-01T00:00:00")
        group = self.connection.execute(
            "INSERT INTO qianchuan_quota_groups(name,created_at) VALUES (?,?)",
            ("日志隔离组", db.now_text()),
        )
        group_id = int(group.lastrowid)
        timestamp = db.now_text()
        self.connection.execute("""INSERT INTO qianchuan_upload_jobs
            (asset_id,account_id,qianchuan_account_id,quota_group_id,product_id,file_path,material_name,
             status,scheduled_date,remote_material_id,created_at,completed_at,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (1, self.account_id, self.qc_id, group_id, product_id, "D:/isolated/ok.mp4", "ok.mp4",
             "succeeded", "2099-01-01", "1888888888888001", timestamp, timestamp, timestamp),
        )
        principal=self.connection.execute("SELECT qianchuan_principal_id FROM accounts WHERE id=?",(self.account_id,)).fetchone()[0]
        self.connection.execute("UPDATE qianchuan_upload_jobs SET principal_account_id=?,advertiser_id=? WHERE account_id=?",
            (principal,"1878909235499335",self.account_id))
        self.connection.commit()
        self.assertEqual(plan.sync(self.connection)["created"], 1)
        job_id = int(self.connection.execute(
            "SELECT id FROM qianchuan_plan_jobs WHERE product_id=?", (product_id,)
        ).fetchone()[0])
        self.connection.execute("""INSERT INTO qianchuan_upload_jobs
            (asset_id,account_id,qianchuan_account_id,quota_group_id,product_id,file_path,material_name,
             status,scheduled_date,remote_material_id,error_message,failure_stage,created_at,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (2, self.account_id, self.qc_id, group_id, product_id, "D:/isolated/review.mp4", "review.mp4",
             "needs_review", "2099-01-01", "", "提交结果不明确", "file_input", timestamp, timestamp),
        )
        self.connection.commit()
        summary = plan.list_plan_logs(self.connection)["items"][0]["upload_summary"]
        self.assertEqual((summary["total"], summary["succeeded"], summary["needsReview"]), (2, 1, 1))
        self.assertEqual(summary["remoteMaterialIds"], ["1888888888888001"])
        self.assertIn("素材上传结果=已确认 1 条", self.connection.execute(
            "SELECT detail FROM qianchuan_plan_events WHERE plan_job_id=?", (job_id,)
        ).fetchone()[0])
        details = plan.plan_log_details(self.connection, job_id)
        self.assertEqual(details["job"]["upload_summary"]["lastFailure"], "file_input: 提交结果不明确")

    def bind_plan_principal(self) -> str:
        clock = db.now_text()
        advertiser_id = self.connection.execute(
            "SELECT qc_id FROM qianchuan_accounts WHERE id=?", (self.qc_id,)
        ).fetchone()[0]
        self.principal_id = int(self.connection.execute(
            "INSERT INTO qianchuan_principal_accounts(name,created_at,updated_at) VALUES (?,?,?)",
            ("隔离主体", clock, clock)
        ).lastrowid)
        self.connection.execute("UPDATE accounts SET qianchuan_id=?,qianchuan_principal_id=? WHERE id=?",
                                (advertiser_id, self.principal_id, self.account_id))
        self.connection.commit()
        return advertiser_id

    def prepare_supplement_plan(self, mounted: int, uploads: int, *, video_source: str = "uploaded",
                                completed_at: str | None = None) -> tuple[int, list[str]]:
        advertiser_id = self.bind_plan_principal()
        plan.save_settings(self.connection, self.qc_id, 50, video_source, True, True, True, False)
        product_id = "4444444444444444444"
        self.add_published(product_id, "2099-01-01T00:00:00")
        group_id = int(self.connection.execute(
            "INSERT INTO qianchuan_quota_groups(name,created_at) VALUES (?,?)", ("隔离额度组", db.now_text())
        ).lastrowid)
        material_ids = [str(7700000000000000000 + index) for index in range(1, uploads + 1)]
        completed_at = completed_at or (datetime.now() - timedelta(days=2)).isoformat(timespec="seconds")
        for asset_id, material_id in enumerate(material_ids, start=1):
            self.connection.execute("""INSERT INTO qianchuan_upload_jobs
                (asset_id,account_id,qianchuan_account_id,principal_account_id,advertiser_id,quota_group_id,product_id,
                 file_path,material_name,status,scheduled_date,remote_material_id,created_at,completed_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (asset_id, self.account_id, self.qc_id, self.principal_id, advertiser_id, group_id, product_id,
                 f"D:/isolated/{asset_id}.mp4", f"{asset_id}.mp4", "succeeded", completed_at[:10], material_id,
                 completed_at, completed_at, completed_at))
        self.connection.commit()
        self.assertEqual(plan.sync(self.connection)["created"], 1)
        job = self.connection.execute("SELECT * FROM qianchuan_plan_jobs").fetchone()
        job_id = int(job["id"])
        plan.claim(self.connection, job_id, 50, expected_strategy_json=job["strategy_snapshot_json"], single_product=True)
        self.remote_plan = "1880000000000001"
        plan.finish(self.connection, job_id, "published", True,
                    remote_id=self.remote_plan, selected_material_ids=material_ids[:mounted])
        return job_id, material_ids

    def supplement_plan(self, job_id: int):
        return self.connection.execute("SELECT * FROM qianchuan_plan_jobs WHERE id=?", (job_id,)).fetchone()

    def first_supplement(self) -> int:
        plan.sync_supplements(self.connection)
        return int(self.connection.execute(
            "SELECT id FROM qianchuan_plan_supplements WHERE status='scheduled' ORDER BY id LIMIT 1"
        ).fetchone()[0])

    def test_supplement_respects_latest_upload_at_exactly_24_hours(self) -> None:
        initial = "2026-11-08T20:25:00"
        parent, ids = self.prepare_supplement_plan(1, 2, completed_at=initial)
        latest = "2026-11-09T01:12:30"
        self.connection.execute("UPDATE qianchuan_upload_jobs SET completed_at=? WHERE remote_material_id=?", (latest, ids[1]))
        self.connection.commit()
        task = self.first_supplement()
        expected = "2026-11-10T01:12:30"
        with patch.object(plan, "now_text", return_value="2026-11-10T01:12:29"):
            self.assertEqual(plan._supplement_progress(self.connection, self.supplement_plan(parent))["eligibleAt"], expected)
            with self.assertRaisesRegex(ValueError, "未到期"):
                plan.claim_supplement(self.connection, task)
        with patch.object(plan, "now_text", return_value=expected):
            claimed = plan.claim_supplement(self.connection, task)
        self.assertEqual(claimed["job"]["scheduled_at"], expected)
        self.assertEqual(plan.supplement_due_at("2026-11-08T20:25:00"), "2026-11-09T20:25:00")

    def test_supplement_appends_only_two_from_eight_to_ten(self) -> None:
        parent, ids = self.prepare_supplement_plan(8, 12)
        self.assertEqual(plan.sync_supplements(self.connection)["created"], 2)
        self.assertEqual(plan.sync_supplements(self.connection)["created"], 0)
        tasks = self.connection.execute(
            "SELECT id,remote_material_id FROM qianchuan_plan_supplements ORDER BY id"
        ).fetchall()
        self.assertEqual([row["remote_material_id"] for row in tasks], ids[8:10])
        for index, task in enumerate(tasks, start=9):
            plan.claim_supplement(self.connection, task["id"])
            result = plan.finish_supplement(self.connection, task["id"], "applied", True,
                                            observed_ids=ids[:index], observed_plan_id=self.remote_plan)
            self.assertEqual(result["job"]["status"], "applied")
        row = self.supplement_plan(parent)
        self.assertEqual(json.loads(row["applied_material_ids_json"]), ids[:10])
        self.assertEqual(row["remote_plan_id"], self.remote_plan)
        self.assertEqual(plan._supplement_progress(self.connection, row)["state"], "complete")
        self.assertEqual(plan.sync_supplements(self.connection)["created"], 0)
        with self.assertRaisesRegex(ValueError, "状态已改变"):
            plan.finish_supplement(self.connection, tasks[0]["id"], "applied", True,
                                   observed_ids=ids[:9], observed_plan_id=self.remote_plan)

    def test_supplement_missing_or_wrong_plan_receipt_stays_for_review(self) -> None:
        parent, ids = self.prepare_supplement_plan(8, 10)
        task = self.first_supplement()
        plan.claim_supplement(self.connection, task)
        result = plan.finish_supplement(self.connection, task, "applied", True)
        self.assertEqual(result["job"]["status"], "needs_review")
        self.assertEqual(json.loads(self.supplement_plan(parent)["applied_material_ids_json"]), ids[:8])
        self.assertEqual(plan._supplement_progress(self.connection, self.supplement_plan(parent))["state"], "needs_review")
        with self.assertRaisesRegex(ValueError, "未到期或状态已改变"):
            plan.claim_supplement(self.connection, task)

    def test_supplement_rejects_receipt_from_another_remote_plan(self) -> None:
        parent, ids = self.prepare_supplement_plan(1, 2)
        task = self.first_supplement()
        plan.claim_supplement(self.connection, task)
        result = plan.finish_supplement(self.connection, task, "applied", True,
                                        observed_ids=ids, observed_plan_id="1880000000000002")
        self.assertEqual(result["job"]["status"], "needs_review")
        self.assertEqual(json.loads(self.supplement_plan(parent)["applied_material_ids_json"]), ids[:1])

    def test_supplement_inventory_for_my_video_is_read_back_before_editing(self) -> None:
        parent, _ = self.prepare_supplement_plan(0, 2, video_source="my_video")
        task = self.first_supplement()
        self.assertTrue(plan.claim_supplement(self.connection, task)["job"]["baseline_pending"])
        already_mounted = ["7760000000000000001"]
        with patch.object(supplement_browser, "sync_playwright") as pw, \
             patch.object(supplement_browser, "read_verified_port"), \
             patch.object(supplement_browser, "is_managed_qianchuan_profile", return_value=False), \
             patch.object(supplement_browser, "read_verified_edit", return_value=already_mounted), \
             patch.object(supplement_browser, "video_drawer") as drawer:
            pw.return_value.__enter__.return_value.chromium.connect_over_cdp.return_value.contexts = [MagicMock()]
            result = supplement_browser.append_material(self.path, task, Path(self.temp.name), 1, Path(self.temp.name))
            drawer.assert_not_called()
        self.assertEqual(result["status"], "baseline_verified")
        self.assertFalse(result["submitAttempted"])
        plan.finish_supplement(self.connection, task, result["status"], False,
                               observed_ids=result["observedMaterialIds"], observed_plan_id=result["remotePlanId"])
        row = self.supplement_plan(parent)
        self.assertEqual(json.loads(row["applied_material_ids_json"]), already_mounted)
        self.assertFalse(plan._supplement_progress(self.connection, row)["baselinePending"])

    def test_supplement_checks_switch_again_immediately_before_saving(self) -> None:
        _, ids = self.prepare_supplement_plan(1, 2)
        task = self.first_supplement()
        plan.save_settings(self.connection, self.qc_id, 50, "uploaded", False, True, True, False)
        self.assertEqual(plan.claim_supplement(self.connection, task)["job"]["status"], "scheduled")

        def close_switch(*args, **kwargs):
            plan.save_supplement_settings(self.connection, self.qc_id, False)
            return True

        with patch.object(supplement_browser, "sync_playwright") as pw, \
             patch.object(supplement_browser, "read_verified_port"), \
             patch.object(supplement_browser, "is_managed_qianchuan_profile", return_value=False), \
             patch.object(supplement_browser, "read_verified_edit", return_value=ids[:1]), \
             patch.object(supplement_browser, "check_qianchuan_task_page"), \
             patch.object(supplement_browser, "video_drawer", side_effect=close_switch), \
             patch.object(supplement_browser, "exact") as exact:
            pw.return_value.__enter__.return_value.chromium.connect_over_cdp.return_value.contexts = [MagicMock()]
            result = supplement_browser.append_material(self.path, task, Path(self.temp.name), 1, Path(self.temp.name))
            exact.return_value.click.assert_not_called()
        self.assertEqual(result["status"], "deferred")
        self.assertFalse(result["submitAttempted"])
        self.assertIn("关闭自动补料", result["reason"])
        restored = plan.finish_supplement(self.connection, task, result["status"], False, reason=result["reason"])
        self.assertEqual(restored["job"]["status"], "scheduled")

    def test_supplement_new_upload_during_edit_moves_due_time(self) -> None:
        _, ids = self.prepare_supplement_plan(8, 11)
        task = self.first_supplement()
        first = plan.claim_supplement(self.connection, task)["job"]
        latest = db.now_text()
        self.connection.execute("UPDATE qianchuan_upload_jobs SET completed_at=? WHERE remote_material_id=?", (latest, ids[-1]))
        self.connection.commit()
        with self.assertRaisesRegex(ValueError, "满 24 小时"):
            plan.check_supplement(self.connection, task, appending=True)
        restored = plan.finish_supplement(self.connection, task, "deferred", False, reason="等待最新素材上传满 24 小时")
        self.assertEqual(restored["job"]["scheduled_at"], first["scheduled_at"])
        plan.sync_supplements(self.connection)
        actual = self.connection.execute("SELECT scheduled_at FROM qianchuan_plan_supplements WHERE id=?", (task,)).fetchone()[0]
        self.assertEqual(actual, plan.supplement_due_at(latest))

    def test_supplement_old_due_tasks_remain_held_after_restart(self) -> None:
        parent, _ = self.prepare_supplement_plan(1, 2)
        task = self.first_supplement()
        started_at = db.now_text()
        self.assertEqual(plan._supplement_progress(self.connection, self.supplement_plan(parent), started_at)["state"], "held")
        with self.assertRaisesRegex(ValueError, "本次启动"):
            plan.claim_supplement(self.connection, task, started_at)

    def test_supplement_browser_saves_once_and_rereads_same_tab(self) -> None:
        _, ids = self.prepare_supplement_plan(8, 10)
        task = self.first_supplement()
        plan.claim_supplement(self.connection, task)
        with patch.object(supplement_browser, "sync_playwright") as pw, \
             patch.object(supplement_browser, "read_verified_port"), \
             patch.object(supplement_browser, "is_managed_qianchuan_profile", return_value=False), \
             patch.object(supplement_browser, "check_qianchuan_task_page"), \
             patch.object(supplement_browser, "read_verified_edit", side_effect=[ids[:8], ids[:8]]) as readback, \
             patch.object(supplement_browser, "video_drawer", return_value=True), \
             patch.object(supplement_browser, "exact") as exact:
            context = MagicMock()
            pw.return_value.__enter__.return_value.chromium.connect_over_cdp.return_value.contexts = [context]
            result = supplement_browser.append_material(self.path, task, Path(self.temp.name), 1, Path(self.temp.name))
            context.new_page.assert_called_once()
            exact.return_value.click.assert_called_once()
            self.assertEqual(readback.call_count, 2)
            self.assertIs(readback.call_args_list[0].args[0], readback.call_args_list[1].args[0])
        self.assertEqual(result["status"], "needs_review")
        self.assertTrue(result["submitAttempted"])

    def test_created_plan_list_requires_exact_name_and_budget(self) -> None:
        name = "2026-11-08_商品全域投放_3745547582882054358"
        body = "\n".join(["商品全域投放", name, "ID：1881291633037435", "1", "商品",
                          "素材", "投放中", "每日预算", "50元", "控成本投放", "编辑",
                          "诊断", "更多"])
        self.assertEqual(plan_id_in_list_text(body, name, 50), "1881291633037435")
        self.assertEqual(plan_id_in_list_text(body, name, 100), "")
        self.assertEqual(plan_id_in_list_text(body + "\n" + body, name, 50), "")



if __name__ == "__main__":
    unittest.main()
