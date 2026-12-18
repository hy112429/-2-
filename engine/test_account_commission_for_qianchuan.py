#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""同账号详情佣金另存供千川发布的隔离回归。"""
from __future__ import annotations

import io
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import baiying_cache
import db
import publish_queue
import qianchuan_plan as plan
import selection_recovery


class AccountCommissionForQianchuanTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "isolated.sqlite"
        db.init_db(self.path)
        selection_recovery.connect(self.path).close()
        baiying_cache.init_db(self.path)
        self.connection = sqlite3.connect(self.path)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.addCleanup(self.connection.close)
        self.account_id = int(db.add_account(self.connection, "发布账号", "douyin", None)["account"]["id"])
        self.other_account_id = int(db.add_account(self.connection, "其他账号", "douyin", None)["account"]["id"])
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
        principal = self.connection.execute(
            "INSERT INTO qianchuan_principal_accounts(name,created_at,updated_at) VALUES (?,?,?)",
            ("隔离主体", db.now_text(), db.now_text()),
        ).lastrowid
        self.connection.execute(
            "UPDATE accounts SET qianchuan_id=?,qianchuan_principal_id=? WHERE id=?",
            ("1878909235499335", principal, self.account_id),
        )
        plan.ensure_schema(self.connection)
        self.connection.commit()
        self.product_id = "3843225043328958672"

    def add_published(self, product_id: str) -> int:
        published_at = "2099-01-01T00:00:00"
        cursor = self.connection.execute(
            "INSERT INTO publish_queue(account_id,product_id,product_name,video_path,video_key,"
            "title,schedule_at,platform_status,published_at,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (self.account_id, product_id, "隔离商品", "D:/isolated/video.mp4",
             product_id + ".mp4", "作品标题", published_at, "published", published_at,
             published_at, published_at),
        )
        queue_id = int(cursor.lastrowid)
        batch_id = f"isolated-completed-{queue_id}"
        self.connection.execute(
            "INSERT INTO selection_run_batches(batch_id,state,payload_json,created_at,updated_at) VALUES (?,?,?,?,?)",
            (batch_id, "completed", "{}", published_at, published_at),
        )
        self.connection.execute(
            "INSERT INTO selection_run_accounts(batch_id,account_id,account_name,sequence_no,state,stage,error,completed_json,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (batch_id, self.account_id, "发布账号", 0, "completed", "completed", "",
             json.dumps([{"productId": product_id, "publishQueueTaskId": queue_id, "cartAdded": True,
                          "publishQueueStatus": "published"}]), published_at),
        )
        self.connection.commit()
        return queue_id

    def test_same_account_detail_commission_saved_and_used_for_roi(self) -> None:
        saved = baiying_cache.upsert_account_commission(
            self.path, self.account_id, self.product_id, 15.0, "商品详情"
        )
        self.assertTrue(saved["ok"])
        self.assertEqual(saved["commission"]["cos_ratio"], 15.0)
        self.assertEqual(plan._commission_rate_for(self.connection, self.account_id, self.product_id), 15.0)
        plan.save_settings(self.connection, self.qc_id, 50, "my_video", True, True, True, False)
        self.add_published(self.product_id)
        self.assertEqual(plan.sync(self.connection)["created"], 1)
        job = self.connection.execute(
            "SELECT * FROM qianchuan_plan_jobs WHERE product_id=?", (self.product_id,)
        ).fetchone()
        self.assertEqual(job["status"], "ready")
        self.assertEqual(job["commission_rate"], 15.0)
        self.assertEqual(job["roi_target"], 6.67)

    def test_shared_cache_overwrite_does_not_drop_account_commission(self) -> None:
        baiying_cache.upsert_account_commission(
            self.path, self.account_id, self.product_id, 15.0, "商品详情"
        )
        baiying_cache.upsert_product(
            self.path, self.product_id, "商品", "", 15.0, account_id=self.account_id
        )
        overwritten = baiying_cache.upsert_product(
            self.path, self.product_id, "商品", "", 19.0, account_id=self.other_account_id
        )
        self.assertEqual(overwritten["product"]["account_id"], self.other_account_id)
        self.assertEqual(overwritten["product"]["cos_ratio"], 19.0)
        row = self.connection.execute(
            "SELECT cos_ratio, source FROM baiying_account_commissions "
            "WHERE account_id=? AND product_id=?",
            (self.account_id, self.product_id),
        ).fetchone()
        self.assertEqual(row["cos_ratio"], 15.0)
        self.assertEqual(row["source"], "商品详情")
        self.assertEqual(plan._commission_rate_for(self.connection, self.account_id, self.product_id), 15.0)

    def test_other_account_commission_is_not_used(self) -> None:
        baiying_cache.upsert_product(
            self.path, self.product_id, "商品", "", 19.0, account_id=self.other_account_id
        )
        baiying_cache.upsert_account_commission(
            self.path, self.other_account_id, self.product_id, 19.0, "商品详情"
        )
        self.assertEqual(plan._commission_rate_for(self.connection, self.account_id, self.product_id), 0)
        plan.save_settings(self.connection, self.qc_id, 50, "my_video", True, True, True, False)
        self.add_published(self.product_id)
        self.assertEqual(plan.sync(self.connection)["created"], 1)
        job = self.connection.execute(
            "SELECT status, commission_rate, roi_target FROM qianchuan_plan_jobs WHERE product_id=?",
            (self.product_id,),
        ).fetchone()
        self.assertEqual(job["status"], "blocked")
        self.assertEqual(job["commission_rate"], 0)
        self.assertEqual(job["roi_target"], 0)

    def test_missing_own_account_commission_blocks_plan(self) -> None:
        plan.save_settings(self.connection, self.qc_id, 50, "my_video", True, True, True, False)
        self.add_published(self.product_id)
        self.assertEqual(plan.sync(self.connection)["created"], 1)
        job = self.connection.execute(
            "SELECT status, commission_rate, roi_target, reason FROM qianchuan_plan_jobs WHERE product_id=?",
            (self.product_id,),
        ).fetchone()
        self.assertEqual(job["status"], "blocked")
        self.assertEqual(job["commission_rate"], 0)
        self.assertEqual(job["roi_target"], 0)
        self.assertIn("佣金率", job["reason"] or "")

    def test_account_commission_save_failure_does_not_affect_other_data(self) -> None:
        """模拟保存失败：无效参数只抛错，不改已有加车相关表数据。"""
        before_products = self.connection.execute("SELECT COUNT(*) FROM baiying_products").fetchone()[0]
        before_queue = self.connection.execute("SELECT COUNT(*) FROM publish_queue").fetchone()[0]
        with self.assertRaises(ValueError):
            baiying_cache.upsert_account_commission(self.path, self.account_id, "bad-id", 15.0)
        with self.assertRaises(ValueError):
            baiying_cache.upsert_account_commission(self.path, 0, self.product_id, 15.0)
        with self.assertRaises(ValueError):
            baiying_cache.upsert_account_commission(self.path, self.account_id, self.product_id, 0)
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM baiying_products").fetchone()[0],
            before_products,
        )
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM publish_queue").fetchone()[0],
            before_queue,
        )
        self.assertIsNone(
            self.connection.execute(
                "SELECT 1 FROM baiying_account_commissions WHERE product_id=?",
                (self.product_id,),
            ).fetchone()
        )

    def test_fallback_to_same_account_baiying_products_still_works(self) -> None:
        baiying_cache.upsert_product(
            self.path, self.product_id, "商品", "", 20.0, account_id=self.account_id
        )
        self.assertEqual(plan._commission_rate_for(self.connection, self.account_id, self.product_id), 20.0)
        plan.save_settings(self.connection, self.qc_id, 50, "my_video", True, True, True, False)
        self.add_published(self.product_id)
        self.assertEqual(plan.sync(self.connection)["created"], 1)
        job = self.connection.execute(
            "SELECT status, commission_rate, roi_target FROM qianchuan_plan_jobs WHERE product_id=?",
            (self.product_id,),
        ).fetchone()
        self.assertEqual((job["status"], job["commission_rate"], job["roi_target"]), ("ready", 20.0, 5.0))

    def test_cli_upsert_account_commission(self) -> None:
        output = io.StringIO()
        with patch.object(
            sys,
            "argv",
            [
                "baiying_cache.py",
                "--db",
                str(self.path),
                "upsert-account-commission",
                "--account-id",
                str(self.account_id),
                "--product-id",
                self.product_id,
                "--cos-ratio",
                "15",
                "--source",
                "商品详情",
            ],
        ):
            with redirect_stdout(output):
                self.assertEqual(baiying_cache.main(), 0)
        payload = json.loads(output.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["commission"]["cos_ratio"], 15.0)


    def _run_cache_cli(self, *args: str) -> dict:
        output = io.StringIO()
        with patch.object(sys, "argv", ["baiying_cache.py", "--db", str(self.path), *args]):
            with redirect_stdout(output):
                self.assertEqual(baiying_cache.main(), 0)
        return json.loads(output.getvalue())

    def test_cart_commission_keeps_shared_upsert_and_adds_account_record(self) -> None:
        """确认加车佣金保存：共享缓存仍走原 upsert，另存是额外写入。"""
        login = Path(__file__).resolve().parents[1] / "desktop" / "src" / "main" / "login.ts"
        source = login.read_text(encoding="utf-8")
        start = source.index("async function cacheVerifiedCartCommissions")
        end = source.index("export function registerLoginIpc", start)
        fn = source[start:end]
        self.assertIn("item.cartAdded !== true", fn)
        self.assertIn("sources?.commissionRate !== '商品详情'", fn)
        shared_call = (
            "'--db', getClientPaths().databasePath, 'upsert',\n"
            "          '--product-id', productId, '--account-id', String(accountId),\n"
            "          '--cos-ratio', String(rate)"
        )
        account_call = (
            "'--db', getClientPaths().databasePath, 'upsert-account-commission',\n"
            "          '--product-id', productId, '--account-id', String(accountId),\n"
            "          '--cos-ratio', String(rate), '--source', '商品详情'"
        )
        self.assertIn(shared_call, fn)
        self.assertIn(account_call, fn)
        self.assertLess(fn.index("'upsert',"), fn.index("'upsert-account-commission'"))
        self.assertEqual(fn.count("try {"), 2)
        self.assertEqual(fn.count("} catch (error) {"), 2)
        self.assertIn("warnings.push(warning)", fn)
        self.assertNotIn("throw error", fn)

        baiying_cache.upsert_product(
            self.path,
            self.product_id,
            "原标题",
            "https://example.test/cover.jpg",
            12.0,
            account_id=self.account_id,
        )
        before = self.connection.execute(
            "SELECT title, cover_url FROM baiying_products WHERE product_id=?",
            (self.product_id,),
        ).fetchone()
        self.assertEqual(before["title"], "原标题")
        self.assertEqual(before["cover_url"], "https://example.test/cover.jpg")

        shared = self._run_cache_cli(
            "upsert",
            "--product-id",
            self.product_id,
            "--account-id",
            str(self.account_id),
            "--cos-ratio",
            "15",
        )
        self.assertTrue(shared["ok"])
        product = self.connection.execute(
            "SELECT account_id, cos_ratio, title, cover_url FROM baiying_products WHERE product_id=?",
            (self.product_id,),
        ).fetchone()
        self.assertEqual(product["account_id"], self.account_id)
        self.assertEqual(product["cos_ratio"], 15.0)
        self.assertIsNone(product["title"])
        self.assertIsNone(product["cover_url"])

        saved = self._run_cache_cli(
            "upsert-account-commission",
            "--product-id",
            self.product_id,
            "--account-id",
            str(self.account_id),
            "--cos-ratio",
            "15",
            "--source",
            "商品详情",
        )
        self.assertTrue(saved["ok"])
        account_row = self.connection.execute(
            "SELECT account_id, product_id, cos_ratio, source FROM baiying_account_commissions "
            "WHERE account_id=? AND product_id=?",
            (self.account_id, self.product_id),
        ).fetchone()
        self.assertEqual(account_row["cos_ratio"], 15.0)
        self.assertEqual(account_row["source"], "商品详情")

        overwritten = self._run_cache_cli(
            "upsert",
            "--product-id",
            self.product_id,
            "--account-id",
            str(self.other_account_id),
            "--cos-ratio",
            "19",
        )
        self.assertTrue(overwritten["ok"])
        shared_after = self.connection.execute(
            "SELECT account_id, cos_ratio FROM baiying_products WHERE product_id=?",
            (self.product_id,),
        ).fetchone()
        self.assertEqual(shared_after["account_id"], self.other_account_id)
        self.assertEqual(shared_after["cos_ratio"], 19.0)
        kept = self.connection.execute(
            "SELECT cos_ratio, source FROM baiying_account_commissions "
            "WHERE account_id=? AND product_id=?",
            (self.account_id, self.product_id),
        ).fetchone()
        self.assertEqual(kept["cos_ratio"], 15.0)
        self.assertEqual(kept["source"], "商品详情")
        self.assertEqual(plan._commission_rate_for(self.connection, self.account_id, self.product_id), 15.0)


if __name__ == "__main__":
    unittest.main()
