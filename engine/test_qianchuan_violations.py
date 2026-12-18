#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Step 20 删除清单与误删保护的隔离数据库回归；不连接千川。"""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import qianchuan_violations as violations
import qianchuan_browser
import db
from db import now_text


class ViolationSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        database = self.root / 'isolated.sqlite'
        db.init_db(database)
        self.db = sqlite3.connect(database)
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.account_id = int(db.add_account(self.db, '隔离账号', 'douyin', None)['account']['id'])
        self.advertiser = '1234567890123456'
        self.db.execute("INSERT INTO qianchuan_accounts(id,qc_id,created_at) VALUES (7,?,?)",
                        (self.advertiser, now_text()))
        self.db.execute("INSERT INTO qianchuan_principal_accounts(id,name,created_at,updated_at) VALUES (1,'隔离主体',?,?)",
                        (now_text(), now_text()))
        self.db.execute("UPDATE accounts SET qianchuan_id=?,qianchuan_principal_id=1 WHERE id=?",
                        (self.advertiser, self.account_id))
        self.db.execute("INSERT INTO account_qianchuan(account_row_id,qianchuan_row_id,created_at) VALUES (?,7,?)",
                        (self.account_id, now_text()))
        violations.ensure_schema(self.db)
        self.material_id = "1234567890123456"
        self.db.execute("INSERT INTO qianchuan_violation_materials "
                        "(qianchuan_account_id,remote_material_id,material_name,verdict,reason,detected_at,deletable,last_seen_at) "
                        "VALUES (7,?,'测试素材','违规','页面判定原因','2026-11-03',1,?)",
                        (self.material_id, now_text()))
        self.db.commit()

    def save_scan(self, complete: bool) -> None:
        self.db.execute(
            "INSERT INTO qianchuan_violation_scans "
            "(qianchuan_account_id,completed_at,complete,account_id,principal_account_id,advertiser_id) "
            "VALUES (7,?,?,?,1,?)", (now_text(), int(complete), self.account_id, self.advertiser))
        self.db.commit()

    def prepare(self):
        return violations.prepare(self.db, 7, self.account_id, 1, self.advertiser,
                                  [self.material_id], self.root)

    def test_browser_material_navigation_contract_is_importable(self) -> None:
        self.assertTrue(qianchuan_browser.MATERIAL_NAV_LABELS)
        self.assertIn("视频库", qianchuan_browser.MATERIAL_NAV_LABELS)

    def test_material_context_requires_verified_qianchuan_material_path(self) -> None:
        class Page:
            def __init__(self, url: str) -> None:
                self.url = url

        self.assertTrue(violations._material_context(
            Page("https://qianchuan.jinritemai.com/material/video")))
        self.assertFalse(violations._material_context(
            Page("https://qianchuan.jinritemai.com/uni-creation/product")))
        self.assertFalse(violations._material_context(
            Page("https://example.invalid/material/video")))

    def test_prepare_requires_complete_recent_scan(self) -> None:
        with self.assertRaisesRegex(ValueError, "完整刷新"):
            self.prepare()
        self.save_scan(False)
        with self.assertRaisesRegex(ValueError, "完整刷新"):
            self.prepare()

    def test_manifest_and_uncertain_deletion_cannot_repeat(self) -> None:
        self.save_scan(True)
        result = self.prepare()
        self.assertEqual(result["count"], 1)
        manifest = Path(result["batch"]["manifest_path"])
        self.assertTrue(manifest.is_file())
        self.assertIn(self.material_id, manifest.read_text(encoding="utf-8-sig"))
        item_id = result["items"][0]["id"]
        self.db.execute("UPDATE qianchuan_violation_items SET status='needs_review' WHERE id=?", (item_id,))
        self.db.commit()
        with self.assertRaisesRegex(ValueError, "禁止重复提交"):
            self.prepare()

    def test_unidentified_row_cannot_enter_batch(self) -> None:
        self.save_scan(True)
        self.db.execute("UPDATE qianchuan_violation_materials SET deletable=0")
        self.db.commit()
        with self.assertRaisesRegex(ValueError, "违规列表中确认"):
            self.prepare()

    def test_interrupted_deletion_isolated_without_retry(self) -> None:
        self.save_scan(True)
        result = self.prepare()
        self.db.execute("UPDATE qianchuan_violation_items SET status='deleting',updated_at='2020-01-01T00:00:00' "
                        "WHERE batch_id=?", (result["batch"]["id"],))
        self.db.commit()
        recovered = violations.batch_detail(self.db, result["batch"]["id"])
        self.assertEqual(recovered["items"][0]["status"], "needs_review")
        with self.assertRaisesRegex(ValueError, "禁止重复提交"):
            self.prepare()

    def test_missing_remote_row_never_clicks(self) -> None:
        with patch.object(violations, "_check_page_gate"), patch.object(violations, "_find_target_row", return_value=None):
            status, reason = violations._delete_remote(object(), self.material_id)
        self.assertEqual(status, "failed")
        self.assertIn("未点击删除", reason)


if __name__ == "__main__":
    unittest.main()
