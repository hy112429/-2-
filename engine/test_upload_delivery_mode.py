"""上传打开创编页时按该千川账户已保存投放方式选择的隔离回归。

全部使用临时 SQLite 和假的页面对象，不连接浏览器，不访问真实千川。
"""

from __future__ import annotations

import hashlib
import inspect
import sqlite3
import tempfile
import types
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import MagicMock, patch

import qianchuan_browser as qc
import qianchuan_plan_browser as plan_browser


PLAN_URL = "https://qianchuan.jinritemai.com/uni-creation/product"


class UploadDeliveryModeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db = self.root / "client.db"
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute(
                "CREATE TABLE qianchuan_plan_settings (qianchuan_account_id INTEGER PRIMARY KEY, delivery_mode TEXT)"
            )
            connection.executemany(
                "INSERT INTO qianchuan_plan_settings VALUES (?, ?)",
                [(3, "控成本投放"), (5, "放量投放"), (7, "智能投放"), (8, "")],
            )
        self.product_dir = self.root / "3843225043328958672"
        self.product_dir.mkdir()
        self.asset = self.product_dir / "a.mp4"
        self.asset.write_bytes(b"x")

    def tearDown(self):
        self._tmp.cleanup()

    def options(self, qc_id: int, checkpoint_db):
        return qc.UploadOptions(
            profile_path=self.root / "account-1", cdp_port=1, qianchuan_account_id=qc_id,
            asset_path=self.asset, asset_name="a.mp4", diagnostics_dir=self.root,
            advertiser_id="1234567890", product_id="3843225043328958672", checkpoint_db=checkpoint_db,
        )

    def open_area(self, options):
        """运行 _open_material_area，记录页面动作顺序；返回 (动作列表, 异常)。"""
        actions: list[tuple] = []
        page = MagicMock()
        page.url = PLAN_URL

        def exact(_page, label):
            locator = MagicMock()
            locator.click.side_effect = lambda **_k: actions.append(("click", label))
            locator.is_enabled.return_value = True
            return locator

        tab = MagicMock()
        tab.click.side_effect = lambda **_k: actions.append(("click", "上传视频"))
        page.get_by_text.return_value = MagicMock(first=tab)

        with ExitStack() as stack:
            stack.enter_context(patch.object(qc, "is_managed_qianchuan_profile", return_value=False))
            stack.enter_context(patch.object(qc, "_advertiser_matches_page", return_value=True))
            stack.enter_context(patch.object(qc, "_load_task_page"))
            stack.enter_context(patch.object(qc, "_check_page_gate"))
            stack.enter_context(patch.object(qc, "check_qianchuan_task_page"))
            stack.enter_context(patch.object(qc, "_has_upload_action", return_value=True))
            stack.enter_context(patch.object(plan_browser, "check_global_delivery"))
            stack.enter_context(patch.object(plan_browser, "exact", side_effect=exact))
            stack.enter_context(patch.object(plan_browser, "one", side_effect=lambda locator, _label: tab))
            stack.enter_context(patch.object(plan_browser, "select_product",
                                             side_effect=lambda *_a, **_k: actions.append(("select_product",))))
            stack.enter_context(patch.object(plan_browser, "select_material_product",
                                             side_effect=lambda *_a, **_k: actions.append(("select_material_product",))))
            stack.enter_context(patch.object(plan_browser, "select_radio",
                                             side_effect=lambda _p, label: actions.append(("radio", label))))
            error = None
            try:
                qc._open_material_area(MagicMock(), page, options)
            except qc.UploadStopped as stopped:
                error = stopped
        return actions, error

    def digest(self):
        return hashlib.sha256(self.db.read_bytes()).hexdigest()

    def radios(self, actions):
        return [a[1] for a in actions if a[0] == "radio"]

    def test_saved_scale_mode_selects_scale(self):
        before = self.digest()
        actions, error = self.open_area(self.options(5, self.db))
        self.assertIsNone(error)
        self.assertEqual(self.radios(actions), ["放量投放"])
        self.assertEqual(self.digest(), before, "读取投放方式不应写库")

    def test_saved_cost_mode_selects_cost(self):
        actions, error = self.open_area(self.options(3, self.db))
        self.assertIsNone(error)
        self.assertEqual(self.radios(actions), ["控成本投放"])

    def test_no_settings_row_defaults_to_cost(self):
        actions, error = self.open_area(self.options(9, self.db))
        self.assertIsNone(error)
        self.assertEqual(self.radios(actions), ["控成本投放"])

    def test_missing_settings_table_defaults_to_cost(self):
        empty = self.root / "notable.db"
        with closing(sqlite3.connect(empty)) as connection, connection:
            connection.execute("CREATE TABLE other (id INTEGER)")
        actions, error = self.open_area(self.options(5, empty))
        self.assertIsNone(error)
        self.assertEqual(self.radios(actions), ["控成本投放"])

    def test_no_checkpoint_db_defaults_to_cost(self):
        actions, error = self.open_area(self.options(5, None))
        self.assertIsNone(error)
        self.assertEqual(self.radios(actions), ["控成本投放"])

    def test_invalid_saved_value_stops_without_selecting(self):
        for qc_id in (7, 8):
            with self.subTest(qc_id=qc_id):
                actions, error = self.open_area(self.options(qc_id, self.db))
                self.assertIsNotNone(error)
                self.assertIn("投放方式无效", str(error))
                self.assertEqual(self.radios(actions), [])
                self.assertNotIn(("click", "自选投放素材"), actions)

    def test_unreadable_db_stops_without_selecting(self):
        broken = self.root / "broken.db"
        broken.write_bytes(b"not a sqlite database" * 20)
        actions, error = self.open_area(self.options(5, broken))
        self.assertIsNotNone(error)
        self.assertEqual(self.radios(actions), [])

    def test_only_this_qianchuan_account_is_used(self):
        self.assertEqual(qc._saved_upload_delivery_mode(self.options(5, self.db)), "放量投放")
        self.assertEqual(qc._saved_upload_delivery_mode(self.options(3, self.db)), "控成本投放")
        # 账户 9 没有记录，不能借用账户 5 的放量投放。
        self.assertEqual(qc._saved_upload_delivery_mode(self.options(9, self.db)), "控成本投放")

    def test_custom_material_and_upload_tab_unchanged(self):
        for qc_id, mode in ((5, "放量投放"), (3, "控成本投放"), (9, "控成本投放")):
            with self.subTest(qc_id=qc_id):
                actions, error = self.open_area(self.options(qc_id, self.db))
                self.assertIsNone(error)
                self.assertEqual(actions, [
                    ("select_product",),
                    ("radio", mode),
                    ("click", "自选投放素材"),
                    ("select_material_product",),
                    ("click", "添加视频"),
                    ("click", "上传视频"),
                ])

    def test_resume_saved_panel_does_not_open_material_area(self):
        source = inspect.getsource(qc.upload_material_batch)
        resume = source.index("if resume_saved_panel:")
        otherwise = source.index("else:", resume)
        open_call = source.index("_open_material_area(", otherwise)
        self.assertNotIn("_open_material_area(", source[resume:otherwise])
        self.assertIn("_resume_saved_upload_panel(", source[resume:otherwise])
        self.assertGreater(open_call, otherwise)
        self.assertNotIn("_saved_upload_delivery_mode", inspect.getsource(qc._resume_saved_upload_panel))


if __name__ == "__main__":
    unittest.main()
