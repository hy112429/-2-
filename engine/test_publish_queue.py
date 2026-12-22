#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""发布队列和创作者中心检查点的隔离 SQLite 回归验证。"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path

import db
import publish_queue
import selection_recovery


class PublishQueueTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db_path = self.root / "isolated.db"
        self.video_a = self.root / "a.mp4"
        self.video_b = self.root / "b.mp4"
        self.video_c = self.root / "c.mp4"
        self.video_d = self.root / "d.mp4"
        self.video_a.write_bytes(b"test mp4 placeholder")
        self.video_b.write_bytes(b"test mp4 placeholder")
        self.video_c.write_bytes(b"test mp4 placeholder")
        self.video_d.write_bytes(b"test mp4 placeholder")
        db.init_db(self.db_path)
        with db.connect(self.db_path) as connection:
            db.add_account(connection, "主号A", "douyin", None)
            db.add_account(connection, "矩阵号B", "douyin", None)
            db.add_account(connection, "矩阵号C", "douyin", None)
            db.add_account(connection, "新增账号D", "douyin", None)
        self.seed_selection_history()
        self.connection = self.open_connection()
        publish_queue.ensure_schema(self.connection)

    def tearDown(self) -> None:
        self.connection.close()
        self.temp.cleanup()

    def open_connection(self):
        import sqlite3

        connection = sqlite3.connect(str(self.db_path), timeout=15)
        connection.row_factory = sqlite3.Row
        return connection

    def seed_selection_history(self) -> None:
        connection = selection_recovery.connect(self.db_path)
        try:
            selection_recovery.create_batch(
                connection,
                "publish-test-batch",
                {
                    "accounts": [
                        {"id": 1, "name": "主号A"},
                        {"id": 2, "name": "矩阵号B"},
                        {"id": 3, "name": "矩阵号C"},
                        {"id": 4, "name": "新增账号D"},
                    ]
                },
            )
            for account_id, product_id, title in (
                (1, "product-a", "A 测试商品"),
                (2, "product-b", "B 测试商品"),
                (3, "product-c", "C 测试商品"),
                (4, "product-d", "D 测试商品"),
            ):
                selection_recovery.update_account(
                    connection,
                    "publish-test-batch",
                    account_id,
                    {
                        "state": "completed",
                    "completed": [{
                        "productId": product_id,
                        "productUrl": f"https://haohuo.jinritemai.com/views/product/item2?id={product_id}",
                        "title": title,
                        "cartAdded": True,
                    }],
                    },
                )
        finally:
            connection.close()

    def planned_at(self) -> str:
        return (datetime.now() + timedelta(minutes=20)).replace(second=0, microsecond=0).isoformat(timespec="minutes")

    def page_wait_fixture(self, *, generated=False):
        publish_queue.set_auto_publish_enabled(self.connection, True)
        added = publish_queue.add_task(self.connection, 1, "product-a", str(self.video_a), "资源等待",
                                       "", self.planned_at(), "scheduled", auto_publish=True, batch_generated=generated)
        publish_queue.start_upload(self.connection, added["id"])
        row = self.connection.execute("SELECT * FROM publish_queue WHERE id=?", (added["id"],)).fetchone()
        proof = {"accountId": 1, "productId": "product-a", "videoPath": row["video_path"],
                 "classification": "BROWSER_PAGE_LIMIT", "fileSelectionAttempted": False, "submissionAttempted": False}
        return added["id"], proof

    def test_page_wait_resumes_original_once_and_survives_database_reopen(self):
        task_id, proof = self.page_wait_fixture()
        held = publish_queue.page_resource_wait(self.connection, task_id, "hold", proof)
        self.assertTrue(held["waiting"])
        self.connection.commit()
        self.connection.close()
        self.connection = self.open_connection()
        resumed = publish_queue.page_resource_wait(self.connection, task_id, "resume", proof, held["eventId"])
        self.assertTrue(resumed["resumed"])
        self.assertFalse(publish_queue.page_resource_wait(self.connection, task_id, "resume", proof, held["eventId"])["waiting"])
        self.assertEqual(self.connection.execute("SELECT count(*) FROM publish_queue").fetchone()[0], 1)

    def test_page_wait_rejects_unknown_file_selection_identity_and_old_reviews(self):
        task_id, proof = self.page_wait_fixture()
        before = tuple(self.connection.execute("SELECT * FROM publish_queue WHERE id=?", (task_id,)).fetchone())
        for changed in ({"fileSelectionAttempted": True}, {"fileSelectionAttempted": None},
                        {"submissionAttempted": True}, {"accountId": 2}, {"productId": "other"}):
            self.assertFalse(publish_queue.page_resource_wait(self.connection, task_id, "hold", {**proof, **changed})["waiting"])
        self.assertEqual(tuple(self.connection.execute("SELECT * FROM publish_queue WHERE id=?", (task_id,)).fetchone()), before)
        publish_queue.finish_upload(self.connection, task_id, "needs_review", "历史待核查")
        self.assertFalse(publish_queue.page_resource_wait(self.connection, task_id, "resume", proof, 1)["waiting"])

    def test_page_wait_paused_ended_batch_and_disabled_account_do_not_resume(self):
        task_id, proof = self.page_wait_fixture(generated=True)
        self.connection.execute("UPDATE selection_run_accounts SET completed_json=? WHERE batch_id=? AND account_id=1",
                                (json.dumps([{"productId": "product-a", "publishQueueTaskId": task_id}]), "publish-test-batch"))
        held = publish_queue.page_resource_wait(self.connection, task_id, "hold", proof)
        for state, payload in (("needs_retry", {"manualPause": {"active": True}}), ("completed", {})):
            self.connection.execute("UPDATE selection_run_batches SET state=?, payload_json=? WHERE batch_id=?",
                                    (state, json.dumps(payload), "publish-test-batch"))
            result = publish_queue.page_resource_wait(self.connection, task_id, "resume", proof, held["eventId"])
            self.assertTrue(result["waiting"])
            self.assertFalse(result["allowed"])
        self.connection.execute("UPDATE selection_run_batches SET state='needs_retry', payload_json='{}'")
        self.connection.execute("UPDATE accounts SET status='disabled' WHERE id=1")
        self.assertFalse(publish_queue.page_resource_wait(self.connection, task_id, "check", proof, held["eventId"])["allowed"])

    def test_page_wait_changed_cancelled_or_removed_task_and_new_event_cannot_resume(self):
        task_id, proof = self.page_wait_fixture()
        held = publish_queue.page_resource_wait(self.connection, task_id, "hold", proof)
        for sql in ("UPDATE publish_queue SET video_path='changed' WHERE id=?",
                    "UPDATE publish_queue SET status='cancelled' WHERE id=?",
                    "DELETE FROM publish_queue WHERE id=?"):
            self.connection.execute("SAVEPOINT fixture_change")
            self.connection.execute(sql, (task_id,))
            self.assertFalse(publish_queue.page_resource_wait(self.connection, task_id, "resume", proof, held["eventId"])["waiting"])
            self.connection.execute("ROLLBACK TO fixture_change")
            self.connection.execute("RELEASE fixture_change")
        publish_queue.record_publish_event(self.connection, task_id, "抖音上传", "needs_review", "用户已处理")
        self.assertFalse(publish_queue.page_resource_wait(self.connection, task_id, "resume", proof, held["eventId"])["waiting"])

    def test_page_wait_global_pause_preserves_original_checkpoint(self):
        task_id, proof = self.page_wait_fixture()
        held = publish_queue.page_resource_wait(self.connection, task_id, "hold", proof)
        publish_queue.set_auto_publish_enabled(self.connection, False)
        result = publish_queue.page_resource_wait(self.connection, task_id, "resume", proof, held["eventId"])
        self.assertTrue(result["waiting"])
        self.assertFalse(result["allowed"])

    def test_page_wait_pause_after_release_still_blocks_upload_claim(self):
        task_id, proof = self.page_wait_fixture()
        held = publish_queue.page_resource_wait(self.connection, task_id, "hold", proof)
        self.assertTrue(publish_queue.page_resource_wait(self.connection, task_id, "resume", proof, held["eventId"])["resumed"])
        publish_queue.set_auto_publish_enabled(self.connection, False)
        with self.assertRaisesRegex(ValueError, "已暂停或批次已变化"):
            publish_queue.start_upload(self.connection, task_id)
        self.assertEqual(self.connection.execute("SELECT platform_status FROM publish_queue WHERE id=?", (task_id,)).fetchone()[0], "not_uploaded")

    def test_page_wait_cli_hold_check_and_resume_use_original_event(self):
        task_id, proof = self.page_wait_fixture()
        self.connection.commit()  # CLI uses its own connection, as in the real scheduler.
        captured = io.StringIO()
        with redirect_stdout(captured):
            code = publish_queue.main(['--db', str(self.db_path), 'page-resource-wait', 'hold',
                                       '--id', str(task_id), '--receipt', json.dumps(proof)])
        self.assertEqual(code, 0, captured.getvalue())
        event_id = json.loads(captured.getvalue())['eventId']
        for action in ('check', 'resume'):
            captured = io.StringIO()
            with redirect_stdout(captured):
                code = publish_queue.main(['--db', str(self.db_path), 'page-resource-wait', action,
                                           '--id', str(task_id), '--receipt', json.dumps(proof), '--event-id', str(event_id)])
            self.assertEqual(code, 0, captured.getvalue())
            self.assertTrue(json.loads(captured.getvalue()).get('allowed' if action == 'check' else 'resumed'))

    def test_legacy_model_wait_does_not_block_upload_without_ready_flag(self) -> None:
        added = publish_queue.add_task(self.connection, 1, "product-a", str(self.video_a), "旧等待任务",
                                       "", self.planned_at(), "scheduled")
        self.connection.execute("UPDATE publish_queue SET speech_model_wait_started_at = ? WHERE id = ?",
                                ("2026-12-01T10:00:00", added["id"]))
        self.connection.commit()
        started = publish_queue.start_upload(self.connection, added["id"], speech_model_ready=False)
        self.assertEqual(started["productId"], "product-a")
        row = self.connection.execute("SELECT platform_status FROM publish_queue WHERE id = ?", (added["id"],)).fetchone()
        self.assertEqual(row[0], "uploading")

    def test_deprecated_mark_model_wait_only_checks_identity_without_writing(self) -> None:
        added = publish_queue.add_task(self.connection, 1, "product-a", str(self.video_a), "原任务",
                                       "", self.planned_at(), "scheduled")
        before = tuple(self.connection.execute("SELECT * FROM publish_queue WHERE id = ?", (added["id"],)).fetchone())
        result = publish_queue.mark_speech_model_wait(self.connection, added["id"], 1, str(self.video_a), "not_uploaded")
        self.assertFalse(result["speechModelRequired"])
        self.assertEqual(tuple(self.connection.execute("SELECT * FROM publish_queue WHERE id = ?", (added["id"],)).fetchone()), before)
        with self.assertRaises(ValueError):
            publish_queue.mark_speech_model_wait(self.connection, added["id"], 2, str(self.video_a), "not_uploaded")

    def test_model_cancellation_does_not_reopen_cancelled_or_uncertain_tasks(self) -> None:
        for status, platform in [("cancelled", "not_uploaded"), ("scheduled", "submission_uncertain")]:
            with self.subTest(platform=platform):
                # 每个场景独立创建，避免商品锁掩盖平台检查点保护。
                account, product, video = (2, "product-b", self.video_b) if status == "cancelled" else (3, "product-c", self.video_c)
                task = publish_queue.add_task(self.connection, account, product, str(video), "保留安全停点",
                                              "", self.planned_at(), "scheduled")
                self.connection.execute("UPDATE publish_queue SET status = ?, platform_status = ?, speech_model_wait_started_at = ? WHERE id = ?",
                                        (status, platform, "2026-12-01T10:00:00", task["id"]))
                self.connection.commit()
                with self.assertRaises(ValueError):
                    publish_queue.start_upload(self.connection, task["id"], speech_model_ready=False)
                row = self.connection.execute("SELECT status, platform_status FROM publish_queue WHERE id = ?", (task["id"],)).fetchone()
                self.assertEqual(tuple(row), (status, platform))

    def test_product_names_are_loaded_for_all_accounts_and_description_defaults_to_name(self) -> None:
        options = publish_queue.selected_product_options(self.connection)
        self.assertEqual({item["account_id"] for item in options}, {1, 2, 3, 4})
        self.assertIn("product-b", {item["product_id"] for item in options})
        self.assertEqual(
            {item["account_id"]: item["product_url"] for item in options},
            {
                1: "https://haohuo.jinritemai.com/views/product/item2?id=product-a",
                2: "https://haohuo.jinritemai.com/views/product/item2?id=product-b",
                3: "https://haohuo.jinritemai.com/views/product/item2?id=product-c",
                4: "https://haohuo.jinritemai.com/views/product/item2?id=product-d",
            },
        )
        added = publish_queue.add_task(
            self.connection, 1, "product-a", str(self.video_a), "A 视频",
            "", self.planned_at(), "scheduled",
        )
        row = self.connection.execute(
            "SELECT product_name, product_url, description, platform_status FROM publish_queue WHERE id = ?",
            (added["id"],),
        ).fetchone()
        self.assertEqual(row["product_name"], "A 测试商品")
        self.assertEqual(row["product_url"], "https://haohuo.jinritemai.com/views/product/item2?id=product-a")
        self.assertEqual(row["description"], "A 测试商品")
        self.assertEqual(row["platform_status"], "not_uploaded")

    def test_generated_video_is_queued_once_for_automatic_publish(self) -> None:
        first = publish_queue.add_generated_task(
            self.connection, 1, "product-a", str(self.video_a),
        )
        second = publish_queue.add_generated_task(
            self.connection, 1, "product-a", str(self.video_a),
        )
        row = self.connection.execute(
            "SELECT account_id, product_id, product_name, video_path, title, description, mode, status, schedule_at "
            "FROM publish_queue WHERE id = ?",
            (first["id"],),
        ).fetchone()
        self.assertEqual(first["status"], "scheduled")
        self.assertFalse(first["alreadyExists"])
        self.assertTrue(second["alreadyExists"])
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(row["account_id"], 1)
        self.assertEqual(row["product_id"], "product-a")
        self.assertEqual(row["product_name"], "A 测试商品")
        self.assertEqual(row["title"], "A 测试商品")
        self.assertEqual(row["description"], "A 测试商品")
        self.assertEqual(row["mode"], "scheduled")
        self.assertEqual(row["status"], "scheduled")
        self.assertLessEqual(abs((datetime.fromisoformat(row["schedule_at"]) - datetime.now()).total_seconds()), 60)
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM publish_queue").fetchone()[0],
            1,
        )

    def test_generated_video_accepts_b_and_new_accounts_but_rejects_wrong_products(self) -> None:
        b_result = publish_queue.add_generated_task(self.connection, 2, "product-b", str(self.video_b))
        d_result = publish_queue.add_generated_task(self.connection, 4, "product-d", str(self.video_d))
        self.assertFalse(b_result["alreadyExists"])
        self.assertFalse(d_result["alreadyExists"])
        with self.assertRaisesRegex(ValueError, "找不到此商品"):
            publish_queue.add_generated_task(self.connection, 1, "unknown", str(self.video_a))
        publish_queue.add_generated_task(self.connection, 1, "product-a", str(self.video_a))
        with self.assertRaisesRegex(ValueError, "其他商品"):
            publish_queue.add_generated_task(self.connection, 1, "product-c", str(self.video_a))

    def test_generated_video_cli_command_returns_queue_task(self) -> None:
        self.connection.commit()
        output = io.StringIO()
        with redirect_stdout(output):
            exit_code = publish_queue.main([
                "--db", str(self.db_path), "add-generated",
                "--account-id", "3", "--product-id", "product-c",
                "--video-path", str(self.video_c),
            ])
        result = json.loads(output.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "scheduled")
        self.assertEqual(result["alreadyExists"], False)

    def test_upload_transitions_are_single_attempt_and_user_confirmed(self) -> None:
        added = publish_queue.add_task(
            self.connection, 3, "product-c", str(self.video_c), "C 视频",
            "用户编辑后的简介", self.planned_at(), "scheduled",
        )
        started = publish_queue.start_upload(self.connection, added["id"])
        self.assertEqual(started["productName"], "C 测试商品")
        self.assertEqual(started["productUrl"], "https://haohuo.jinritemai.com/views/product/item2?id=product-c")
        self.assertEqual(started["description"], "用户编辑后的简介")
        with self.assertRaisesRegex(ValueError, "避免重复上传"):
            publish_queue.start_upload(self.connection, added["id"])
        publish_queue.finish_upload(self.connection, added["id"], "uploaded_waiting_publish")
        self.connection.commit()
        with self.assertRaisesRegex(ValueError, "不能直接取消"):
            publish_queue.cancel_task(self.connection, added["id"])
        marked = publish_queue.mark_published(self.connection, added["id"])
        self.assertEqual(marked["platformStatus"], "published")
        self.connection.commit()
        with self.assertRaisesRegex(ValueError, "不能直接取消"):
            publish_queue.cancel_task(self.connection, added["id"])
        self.assertTrue(publish_queue.mark_published(self.connection, added["id"])["alreadyMarked"])

    def test_cart_row_retry_waits_behind_other_account_and_consumes_original_task_once(self) -> None:
        first = publish_queue.add_generated_task(self.connection, 1, "product-a", str(self.video_a))["id"]
        other = publish_queue.add_generated_task(self.connection, 2, "product-b", str(self.video_b))["id"]
        publish_queue.start_upload(self.connection, first)
        held = publish_queue.finish_upload(
            self.connection, first, "needs_review", "目标商品行变化，未上传", defer_cart_row_retry=True,
        )
        self.connection.commit()
        self.assertTrue(held["cartRowRetryPending"])
        locks = publish_queue.product_publish_locks(self.connection, 1, ["product-a"])["locks"][0]
        self.assertEqual(locks["taskIds"], [first])
        self.assertEqual(locks["cartRowRetryPending"], [True])
        self.assertEqual(publish_queue.next_auto_publish_task(self.connection)["task"]["id"], other)
        with self.assertRaisesRegex(ValueError, "避免重复上传"):
            publish_queue.start_upload(self.connection, first)

        publish_queue.start_upload(self.connection, other)
        publish_queue.finish_upload(self.connection, other, "published")
        self.connection.commit()
        self.assertIsNone(publish_queue.next_auto_publish_task(self.connection)["task"])
        self.assertEqual(publish_queue.next_auto_publish_task(self.connection, first)["task"]["id"], first)

        # A separate connection, such as after restarting the client, claims the same task.
        with closing(self.open_connection()) as resumed:
            retry = publish_queue.start_upload(resumed, first, cart_row_retry=True)
            self.assertEqual((retry["id"], retry["accountId"], retry["productId"]), (first, 1, "product-a"))
        with self.assertRaisesRegex(ValueError, "没有可领取"):
            publish_queue.start_upload(self.connection, first, cart_row_retry=True)
        failed = publish_queue.finish_upload(
            self.connection, first, "needs_review", "再次未找到原商品行", defer_cart_row_retry=True,
        )
        self.connection.commit()
        self.assertNotIn("cartRowRetryPending", failed)
        locks = publish_queue.product_publish_locks(self.connection, 1, ["product-a"])["locks"][0]
        self.assertEqual(locks["cartRowRetryPending"], [False])
        self.assertEqual(locks["cartRowRetryFailed"], [True])
        self.assertEqual(locks["platformStatuses"], ["needs_review"])
        self.assertIsNone(publish_queue.next_auto_publish_task(self.connection, first)["task"])
        outcomes = [row[0] for row in self.connection.execute(
            "SELECT outcome FROM publish_queue_events WHERE task_id=? ORDER BY id", (first,),
        )]
        self.assertEqual(outcomes, ["started", "cart_row_retry_pending", "cart_row_retry_started", "cart_row_retry_failed"])

    def test_other_review_failures_and_submission_uncertainty_cannot_claim_cart_row_retry(self) -> None:
        first = publish_queue.add_generated_task(self.connection, 1, "product-a", str(self.video_a))["id"]
        other = publish_queue.add_generated_task(self.connection, 2, "product-b", str(self.video_b))["id"]
        publish_queue.start_upload(self.connection, first)
        publish_queue.finish_upload(self.connection, first, "needs_review", "普通待核查")
        publish_queue.start_upload(self.connection, other)
        publish_queue.finish_upload(
            self.connection, other, "submission_uncertain", "提交结果未知", defer_cart_row_retry=True,
        )
        self.connection.commit()
        for task_id in (first, other):
            self.assertIsNone(publish_queue.next_auto_publish_task(self.connection, task_id)["task"])
            with self.assertRaisesRegex(ValueError, "没有可领取"):
                publish_queue.start_upload(self.connection, task_id, cart_row_retry=True)

    def test_automatic_publish_result_is_persisted_once(self) -> None:
        added = publish_queue.add_task(
            self.connection, 1, "product-a", str(self.video_a), "A 自动发布",
            "A 测试商品", self.planned_at(), "scheduled",
        )
        publish_queue.start_upload(self.connection, added["id"])
        copied_url = "https://haohuo.jinritemai.com/ecommerce/trade/detail?id=product-a&from=buyin"
        result = publish_queue.finish_upload(
            self.connection, added["id"], "published", product_url=copied_url
        )
        self.connection.commit()
        row = self.connection.execute(
            "SELECT platform_status, published_at, product_url FROM publish_queue WHERE id = ?", (added["id"],)
        ).fetchone()
        self.assertEqual(result["platformStatus"], "published")
        self.assertEqual(result["productUrl"], copied_url)
        self.assertEqual(row["platform_status"], "published")
        self.assertTrue(row["published_at"])
        self.assertEqual(row["product_url"], copied_url)
        with self.assertRaisesRegex(ValueError, "避免重复上传"):
            publish_queue.start_upload(self.connection, added["id"])

    def test_upload_finish_rejects_copied_link_for_another_product(self) -> None:
        added = publish_queue.add_task(
            self.connection, 1, "product-a", str(self.video_a), "A 自动发布",
            "A 测试商品", self.planned_at(), "scheduled",
        )
        publish_queue.start_upload(self.connection, added["id"])
        with self.assertRaisesRegex(ValueError, "商品 ID"):
            publish_queue.finish_upload(
                self.connection,
                added["id"],
                "published",
                product_url="https://haohuo.jinritemai.com/views/product/item2?id=product-b",
            )
        row = self.connection.execute(
            "SELECT platform_status, product_url FROM publish_queue WHERE id = ?", (added["id"],)
        ).fetchone()
        self.assertEqual(row["platform_status"], "uploading")
        self.assertNotIn("product-b", row["product_url"])

    def test_platform_review_result_is_not_misreported_as_published(self) -> None:
        added = publish_queue.add_task(
            self.connection, 3, "product-c", str(self.video_c), "C 审核中",
            "C 测试商品", self.planned_at(), "scheduled",
        )
        publish_queue.start_upload(self.connection, added["id"])
        publish_queue.finish_upload(self.connection, added["id"], "submitted_review")
        self.connection.commit()
        row = self.connection.execute(
            "SELECT platform_status, published_at FROM publish_queue WHERE id = ?", (added["id"],)
        ).fetchone()
        self.assertEqual(row["platform_status"], "submitted_review")
        self.assertIsNone(row["published_at"])

    def test_explicit_missing_cover_block_is_isolated_and_never_saved_as_published(self) -> None:
        added = publish_queue.add_task(
            self.connection, 1, "product-a", str(self.video_a), "A 封面拦截",
            "A 测试商品", self.planned_at(), "scheduled",
        )
        publish_queue.start_upload(self.connection, added["id"])
        publish_queue.finish_upload(self.connection, added["id"], "uploaded_waiting_publish")
        self.connection.commit()
        publish_queue.start_publish(self.connection, added["id"])

        warning = "平台明确要求封面，当前任务已隔离；未记录为发布成功。"
        result = publish_queue.isolate_publish_task(self.connection, added["id"], warning)
        with self.assertRaisesRegex(ValueError, "没有进行中的发布提交"):
            publish_queue.finish_publish(self.connection, added["id"], "published")
        self.connection.commit()

        row = self.connection.execute(
            "SELECT platform_status, platform_error, published_at FROM publish_queue WHERE id = ?",
            (added["id"],),
        ).fetchone()
        self.assertTrue(result["isolated"])
        self.assertEqual(row["platform_status"], "isolated")
        self.assertEqual(row["platform_error"], warning)
        self.assertIsNone(row["published_at"])

    def test_submit_start_uses_savepoint_after_schema_migration_transaction(self) -> None:
        added = publish_queue.add_task(
            self.connection, 1, "product-a", str(self.video_a), "A 事务发布",
            "A 测试商品", self.planned_at(), "scheduled",
        )
        publish_queue.start_upload(self.connection, added["id"])
        publish_queue.finish_upload(self.connection, added["id"], "uploaded_waiting_publish")
        self.connection.commit()

        # CLI 在每条命令开头先 ensure_schema；其增量写入会留下外层事务。
        publish_queue.ensure_schema(self.connection)
        self.assertTrue(self.connection.in_transaction)
        started = publish_queue.start_publish(self.connection, added["id"])

        self.assertTrue(started["ok"])
        self.assertEqual(started["id"], added["id"])
        row = self.connection.execute(
            "SELECT platform_status FROM publish_queue WHERE id = ?", (added["id"],)
        ).fetchone()
        self.assertEqual(row["platform_status"], "submitting")

    def test_resume_upload_uses_savepoint_after_schema_migration_transaction(self) -> None:
        added = publish_queue.add_task(
            self.connection, 1, "product-a", str(self.video_a), "A 恢复事务",
            "A 测试商品", self.planned_at(), "scheduled",
        )
        publish_queue.start_upload(self.connection, added["id"])
        publish_queue.finish_upload(self.connection, added["id"], "needs_review", "待核对")
        self.connection.commit()

        publish_queue.ensure_schema(self.connection)
        self.assertTrue(self.connection.in_transaction)
        resumed = publish_queue.resume_upload(self.connection, added["id"])

        self.assertTrue(resumed["resumeExistingUploadOnly"])
        self.assertEqual(resumed["platformStatus"], "uploading")

    def test_uncertain_upload_requires_explicit_reset_before_retry(self) -> None:
        added = publish_queue.add_task(
            self.connection, 1, "product-a", str(self.video_a), "A 视频",
            "A 测试商品", self.planned_at(), "scheduled",
        )
        publish_queue.start_upload(self.connection, added["id"])
        publish_queue.finish_upload(self.connection, added["id"], "needs_review", "CDP interrupted")
        self.connection.commit()
        with self.assertRaisesRegex(ValueError, "避免重复上传"):
            publish_queue.start_upload(self.connection, added["id"])
        publish_queue.reset_upload(self.connection, added["id"])
        self.connection.commit()
        self.assertEqual(publish_queue.start_upload(self.connection, added["id"])["productId"], "product-a")

    def test_resume_upload_continues_existing_attempt_without_reenabling_new_upload(self) -> None:
        added = publish_queue.add_task(
            self.connection, 1, "product-a", str(self.video_a), "A 继续投稿",
            "A 测试商品", self.planned_at(), "scheduled",
        )
        publish_queue.start_upload(self.connection, added["id"])
        publish_queue.finish_upload(self.connection, added["id"], "needs_review", "上传后待核对")
        self.connection.commit()

        resumed = publish_queue.resume_upload(self.connection, added["id"])
        self.assertTrue(resumed["resumeExistingUploadOnly"])
        self.assertEqual(resumed["platformStatus"], "uploading")
        with self.assertRaisesRegex(ValueError, "避免重复上传"):
            publish_queue.start_upload(self.connection, added["id"])
        with self.assertRaisesRegex(ValueError, "只有待核对"):
            publish_queue.resume_upload(self.connection, added["id"])

    def test_all_accounts_are_listed_and_active_accounts_can_queue(self) -> None:
        self.assertEqual([account["id"] for account in publish_queue.list_accounts(self.connection)], [1, 2, 3, 4])
        b_task = publish_queue.add_task(
            self.connection, 2, "product-b", str(self.video_b), "B 视频",
            "B 测试商品", self.planned_at(), "scheduled",
        )
        d_task = publish_queue.add_task(
            self.connection, 4, "product-d", str(self.video_d), "D 视频",
            "D 测试商品", self.planned_at(), "scheduled",
        )
        self.assertTrue(b_task["ok"])
        self.assertTrue(d_task["ok"])
        queued_account_ids = {
            int(row[0]) for row in self.connection.execute(
                "SELECT account_id FROM publish_queue WHERE id IN (?, ?)",
                (b_task["id"], d_task["id"]),
            ).fetchall()
        }
        self.assertEqual(queued_account_ids, {2, 4})
        with self.assertRaisesRegex(ValueError, "选品记录中找不到"):
            publish_queue.add_task(
                self.connection, 1, "unknown", str(self.video_a), "未选商品",
                "未选商品", self.planned_at(), "scheduled",
            )

    def test_disabled_account_stays_visible_but_cannot_create_or_start_platform_tasks(self) -> None:
        added = publish_queue.add_task(
            self.connection, 4, "product-d", str(self.video_d), "D 视频",
            "D 测试商品", self.planned_at(), "scheduled",
        )
        self.connection.execute("UPDATE accounts SET status = 'disabled' WHERE id = 4")
        self.connection.commit()
        accounts = publish_queue.list_accounts(self.connection)
        self.assertEqual(next(account["status"] for account in accounts if account["id"] == 4), "disabled")
        with self.assertRaisesRegex(ValueError, "不存在或已停用"):
            publish_queue.add_task(
                self.connection, 4, "product-d", str(self.root / "another.mp4"), "D 重试",
                "D 测试商品", self.planned_at(), "scheduled",
            )
        with self.assertRaisesRegex(ValueError, "不存在或已停用"):
            publish_queue.start_upload(self.connection, added["id"])
        platform_status = self.connection.execute(
            "SELECT platform_status FROM publish_queue WHERE id = ?", (added["id"],)
        ).fetchone()[0]
        self.assertEqual(platform_status, "not_uploaded")

    def test_legacy_queue_schema_is_extended_incrementally(self) -> None:
        self.connection.execute("DROP TABLE publish_queue")
        self.connection.executescript("""
            CREATE TABLE publish_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL,
                product_id TEXT NOT NULL,
                video_path TEXT NOT NULL,
                video_key TEXT NOT NULL,
                title TEXT NOT NULL,
                schedule_at TEXT NOT NULL,
                mode TEXT NOT NULL DEFAULT 'manual',
                status TEXT NOT NULL DEFAULT 'awaiting_confirmation',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                cancelled_at TEXT
            );
        """)
        publish_queue.ensure_schema(self.connection)
        columns = {row["name"] for row in self.connection.execute("PRAGMA table_info(publish_queue)")}
        self.assertTrue({"product_name", "product_url", "description", "platform_status", "published_at"}.issubset(columns))


if __name__ == "__main__":
    unittest.main()
