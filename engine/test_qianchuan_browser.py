"""千川浏览器上传的保守判定与防重复回归。"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import types
import unittest
from contextlib import closing
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, patch

import qianchuan_browser as qc


class FakeResponse:
    def __init__(self, url: str, payload: dict, *, method: str = "POST", status: int = 200):
        self.url = url
        self._payload = payload
        self.request = types.SimpleNamespace(method=method)
        self.status = status

    def json(self):
        return self._payload


class FakePlaywrightContext:
    def __enter__(self):
        browser = types.SimpleNamespace(contexts=[])
        return types.SimpleNamespace(chromium=types.SimpleNamespace(connect_over_cdp=lambda *a, **k: browser))

    def __exit__(self, *_args):
        return False


class FakeTaskPage:
    def __init__(self, tab_id, path="", advertiser="123456789", context=None):
        self.tab_id = tab_id
        self.url = f"https://{qc.QIANCHUAN_HOST}{path}?aavid={advertiser}" if path else "about:blank"
        self.context = context
        self.marker = None
        self.closed = False
        self.active_advertiser = ""
        self.idle = True

    def is_closed(self):
        return self.closed

    def close(self):
        self.closed = True

    def goto(self, url, **_kwargs):
        self.url = url

    def reload(self, **_kwargs):
        pass

    def wait_for_timeout(self, _milliseconds):
        pass

    def evaluate(self, expression, value=None):
        if "sessionStorage.setItem" in expression:
            self.marker = value[1]
            return None
        if "sessionStorage.getItem" in expression:
            return self.marker
        if "__touguangQianchuanAccount" in expression:
            return self.active_advertiser
        raise AssertionError(expression)


class QianchuanBrowserTests(unittest.TestCase):
    def test_serial_jobs_share_one_tab_across_advertisers(self):
        context = types.SimpleNamespace(pages=[])
        anchor = FakeTaskPage("home", "/home")
        manual = FakeTaskPage("manual", qc.PLAN_CREATE_PATH)
        context.pages.extend([anchor, manual])

        def new_page():
            page = FakeTaskPage("worker", context=context)
            context.pages.append(page)
            return page

        context.new_page = MagicMock(side_effect=new_page)
        with patch.object(qc, "_browser_tab_id", side_effect=lambda page: page.tab_id), \
             patch.object(qc, "_check_page_gate"), patch.object(qc, "_auth_control_issue", return_value=None), \
             patch.object(qc, "_is_account_picker", return_value=False), patch.object(qc, "check_qianchuan_task_page"):
            for index, advertiser in enumerate(["123456789", "123456789", "234567890", "123456789", "234567890"]):
                with self.subTest(index=index):
                    page = qc._claim_task_page(context, advertiser, qc.PLAN_CREATE_PATH, reuse=True)
                    qc._load_task_page(page, advertiser, qc.PLAN_CREATE_PATH, anchor)
                    qc._finish_task_page(page, advertiser, qc.PLAN_CREATE_PATH, reuse=True, submitted=False)
                    self.assertTrue(json.loads(page.marker)[3])
        self.assertEqual(len(context.pages), 3)
        context.new_page.assert_called_once()
        self.assertFalse(manual.closed)
        self.assertFalse(anchor.closed)

    def test_workflow_switch_reuses_confirmed_workbench(self):
        anchor = FakeTaskPage("existing", "/home")
        anchor.active_advertiser = "123456789"
        context = types.SimpleNamespace(pages=[anchor, FakeTaskPage("manual", qc.PLAN_CREATE_PATH)], new_page=MagicMock())
        with patch.object(qc, "_is_account_picker", return_value=False):
            self.assertIs(qc._workflow_page(context, "", False, "234567890"), anchor)
        context.new_page.assert_not_called()

    def test_saved_upload_cleanup_requires_every_receipt_and_an_idle_owned_tab(self):
        with tempfile.TemporaryDirectory() as temp, closing(sqlite3.connect(":memory:")) as connection:
            root = Path(temp)
            db_path = root / "ad_client.db"
            diagnostics = root / "diagnostics" / "qianchuan-upload"
            diagnostics.mkdir(parents=True)
            diagnostic = diagnostics / "upload.json"
            diagnostic.write_text("{}", encoding="utf-8")
            connection.executescript("""
                CREATE TABLE qianchuan_upload_jobs(id,principal_account_id,advertiser_id,submit_attempted,
                                                   status,remote_material_id);
                CREATE TABLE qianchuan_upload_events(id INTEGER PRIMARY KEY,job_id,reason,stage,outcome);
                INSERT INTO qianchuan_upload_jobs VALUES
                    (11,1,'123456789',1,'needs_review',''),(12,1,'123456789',1,'uploading','');
            """)
            connection.executemany("INSERT INTO qianchuan_upload_events(job_id,reason) VALUES (?,?)",
                                   [(11, f"浏览器诊断文件：{diagnostic}"), (12, f"浏览器诊断文件：{diagnostic}")])
            options = qc.UploadOptions(root / "qianchuan-principal-1", 51040, 1, root / "clip.mp4", "clip",
                                       diagnostics, advertiser_id="123456789", principal_account_id=1)
            active = FakeTaskPage("task", qc.PLAN_CREATE_PATH)
            manual = FakeTaskPage("manual", qc.PLAN_CREATE_PATH)
            copied = FakeTaskPage("copy", qc.PLAN_CREATE_PATH)
            legacy = FakeTaskPage("legacy", qc.PLAN_CREATE_PATH)
            legacy.marker = json.dumps(["legacy", "123456789", qc.PLAN_CREATE_PATH, False])
            context = types.SimpleNamespace(pages=[manual, copied, active, legacy])
            with patch.object(qc, "_browser_tab_id", side_effect=lambda page: page.tab_id), \
                 patch.object(qc, "_check_page_gate") as gate, \
                 patch.object(qc, "_upload_task_page_idle", side_effect=lambda page, **_kwargs: page.idle) as idle:
                qc._mark_upload_task_page(active, options, [11, 12], str(diagnostic), stage="upload_wait")
                copied.marker = active.marker  # copied sessionStorage cannot transfer ownership to another CDP tab.
                check = lambda: qc._release_saved_upload_task_pages(context, connection, db_path, 1)
                self.assertEqual(check(), {"ok": True, "released": 0, "waiting": 1})
                idle.assert_not_called()
                connection.execute("UPDATE qianchuan_upload_jobs SET status='needs_review' WHERE id=12")
                active.idle = False
                self.assertEqual(check()["waiting"], 1)
                active.idle = True
                gate.side_effect = qc.UploadStopped("验证", stage="connect", manual=True)
                self.assertEqual(check()["waiting"], 1)
                gate.side_effect = None
                self.assertEqual(check(), {"ok": True, "released": 1, "waiting": 0})
                self.assertEqual(connection.execute("SELECT status FROM qianchuan_upload_jobs").fetchall(),
                                 [("needs_review",), ("needs_review",)])
                self.assertIs(qc._claim_task_page(context, "234567890", qc.PLAN_CREATE_PATH, reuse=True), active)
                # 已由人工确认远端不存在并重排时，仍能回收上一次上传的闲置页。
                connection.execute("UPDATE qianchuan_upload_jobs SET status='queued',submit_attempted=0 WHERE id=12")
                qc._mark_upload_task_page(active, options, [11, 12], str(diagnostic), stage="upload_wait")
                self.assertEqual(check()["waiting"], 1)
                connection.execute("INSERT INTO qianchuan_upload_events(job_id,stage,outcome) VALUES (12,'manual_review','queued')")
                self.assertEqual(check()["released"], 1)
            self.assertFalse(manual.closed)
            self.assertFalse(copied.closed)
            self.assertFalse(legacy.closed)

    def test_plan_result_check_closes_its_temporary_list_tab(self):
        import qianchuan_plan_browser as plan

        page = MagicMock(url=f"https://{qc.QIANCHUAN_HOST}{qc.PLAN_LIST_PATH}?aavid=123456789")
        context = types.SimpleNamespace(new_page=MagicMock(return_value=page))
        anchor = MagicMock()
        with patch.object(plan, "_load_task_page"), patch.object(plan, "check_qianchuan_task_page"), \
             patch.object(plan, "plan_id_in_list_text", return_value="987654321"), \
             patch.object(qc, "_is_account_picker", return_value=False), patch.object(qc, "_auth_control_issue", return_value=None):
            page.is_closed.return_value = False
            result = plan.verify_created_plan(context, {"advertiser_id": "123456789", "plan_name": "测试计划"}, 100, anchor)
        self.assertEqual(result, "987654321")
        context.new_page.assert_called_once()
        page.close.assert_called_once()
        anchor.close.assert_not_called()


    def test_login_and_workbench_hosts_are_distinct(self):
        self.assertTrue(qc.is_login_page("https://business.oceanengine.com/login?appKey=80"))
        self.assertFalse(qc.is_qianchuan_page("https://business.oceanengine.com/login?appKey=80"))
        self.assertTrue(qc.is_qianchuan_page("https://qianchuan.jinritemai.com/dashboard"))
        self.assertFalse(qc.is_qianchuan_page("http://qianchuan.jinritemai.com/dashboard"))

    def test_account_permission_gate_requires_manual_action(self):
        page = types.SimpleNamespace(
            url="https://qianchuan.jinritemai.com/dashboard",
            get_by_role=lambda *_args: types.SimpleNamespace(count=lambda: 0),
            locator=lambda *_args: object(),
        )
        with patch.object(qc, "_page_text", return_value="当前账号权限不足"), \
             patch.object(qc, "_visible_count", return_value=0), \
             self.assertRaises(qc.UploadStopped) as error:
            qc._check_page_gate(page, "navigate")
        self.assertTrue(error.exception.manual)

    def test_only_successful_create_response_with_material_id_counts(self):
        responses = [
            FakeResponse("https://qianchuan.jinritemai.com/api/material/upload", {"code": 0, "data": {"materialId": "123456789"}}),
            FakeResponse("https://qianchuan.jinritemai.com/api/material/create", {"code": 11001, "data": {"materialId": "234567890"}}),
        ]
        self.assertEqual(qc.confirmed_response_id(responses), (None, None))
        responses.append(FakeResponse(
            "https://qianchuan.jinritemai.com/api/material/create",
            {"code": 0, "data": {"materialId": "345678901"}},
        ))
        self.assertEqual(qc.confirmed_response_id(responses)[0], "345678901")

    def test_other_domain_or_http_error_cannot_confirm(self):
        responses = [
            FakeResponse("https://other.example/api/material/create", {"code": 0, "materialId": "123456789"}),
            FakeResponse("https://qianchuan.jinritemai.com/api/material/create",
                         {"code": 0, "materialId": "123456789"}, status=500),
            FakeResponse("https://qianchuan.jinritemai.com/api/material/create",
                         {"code": 11001, "success": True, "materialId": "123456789"}),
        ]
        self.assertEqual(qc.confirmed_response_id(responses), (None, None))

    def test_mismatched_account_profile_stops_before_connect(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            profile = Path(temp_dir) / "qianchuan-2"
            profile.mkdir()
            (profile / "DevToolsActivePort").write_text("51040\n", encoding="utf-8")
            with self.assertRaises(qc.UploadStopped):
                qc.read_verified_port(profile, 51040, 1)

    def test_reused_account_profile_requires_matching_advertiser(self):
        matching = types.SimpleNamespace(
            url="https://qianchuan.jinritemai.com/home?aavid=1878909235499335")
        other = types.SimpleNamespace(
            url="https://qianchuan.jinritemai.com/home?aavid=1875414412067016")
        oauth = types.SimpleNamespace(
            url="https://qianchuan.jinritemai.com/openapi/qc/audit/oauth.html")
        browser = types.SimpleNamespace(contexts=[types.SimpleNamespace(
            pages=[oauth, other, matching])])
        self.assertIs(qc._select_page(browser, "1878909235499335"), matching)
        with self.assertRaises(qc.UploadStopped):
            qc._select_page(browser, "1879582387470400")
        with tempfile.TemporaryDirectory() as temp_dir:
            profile = Path(temp_dir) / "account-5"
            profile.mkdir()
            with self.assertRaises(qc.UploadStopped):
                qc.read_verified_port(profile, 51040, 4, 4)

    def test_invalid_file_writes_failure_diagnostic_without_browser(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = qc.UploadOptions(root / "qianchuan-1", 51040, 1,
                                       root / "missing.mp4", "素材", root / "evidence")
            result = qc.upload_material(options)
            self.assertEqual(result["status"], "failed")
            self.assertFalse(result["submitAttempted"])
            self.assertTrue(Path(result["diagnosticPath"]).is_file())

    def test_file_selection_exception_is_isolated_for_manual_review(self):
        def select_then_disconnect(_page, _options, mark_selection_started):
            mark_selection_started()
            raise qc.UploadStopped("选择文件后断线", stage="file_input")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            video = root / "video.mp4"
            video.write_bytes(b"test")
            options = qc.UploadOptions(root / "qianchuan-1", 51040, 1,
                                       video, "视频素材", root / "evidence")
            fake_page = types.SimpleNamespace(on=lambda *_args: None)
            fake_module = types.ModuleType("playwright.sync_api")
            fake_module.sync_playwright = FakePlaywrightContext
            with patch.dict("sys.modules", {"playwright": types.ModuleType("playwright"),
                                            "playwright.sync_api": fake_module}), \
                 patch.object(qc, "read_verified_port", return_value=51040), \
                 patch.object(qc, "_select_page", return_value=fake_page), \
                 patch.object(qc, "_check_page_gate"), \
                 patch.object(qc, "_open_material_area", return_value=fake_page), \
                 patch.object(qc, "_dom_remote_id", return_value=None), \
                 patch.object(qc, "_search_material_id", return_value=None), \
                 patch.object(qc, "_delay"), \
                 patch.object(qc, "_choose_file", side_effect=select_then_disconnect), \
                 patch.object(qc, "_save_evidence", side_effect=lambda page, options, result: result):
                result = qc.upload_material(options)
            self.assertEqual(result["status"], "needs_review")
            self.assertTrue(result["submitAttempted"])
            self.assertIsNone(result["remoteMaterialId"])

    def test_large_file_input_uses_local_cdp_fallback(self):
        calls = []

        class Element:
            def evaluate(self, expression, *args):
                calls.append(("evaluate", expression, args))

        element = Element()

        class Input:
            def set_input_files(self, *_args, **_kwargs):
                raise RuntimeError("Cannot transfer files larger than 50Mb to a browser not co-located with the server")

            def element_handle(self):
                return element

        class Session:
            def send(self, method, params):
                calls.append((method, params))
                if method == "DOM.getDocument":
                    return {"root": {"nodeId": 1}}
                if method == "DOM.querySelector":
                    return {"nodeId": 7}
                return {}

            def detach(self):
                calls.append(("detach",))

        page = types.SimpleNamespace(
            context=types.SimpleNamespace(new_cdp_session=lambda _page: Session())
        )
        qc._set_file_input_files(page, Input(), [Path("D:/video-large.mp4")], 5_000)
        methods = [call[0] for call in calls]
        self.assertIn("DOM.setFileInputFiles", methods)
        set_call = next(call for call in calls if call[0] == "DOM.setFileInputFiles")
        self.assertEqual(set_call[1]["nodeId"], 7)
        self.assertEqual(set_call[1]["files"], ["D:\\video-large.mp4"])

    def test_large_file_input_prefers_local_cdp_before_playwright(self):
        calls = []

        class Element:
            def evaluate(self, *_args):
                calls.append("evaluate")

        class Input:
            def set_input_files(self, *_args, **_kwargs):
                raise AssertionError("大文件不应先走 Playwright 文件传输")

            def element_handle(self):
                return Element()

        class Session:
            def send(self, method, _params):
                calls.append(method)
                if method == "DOM.getDocument":
                    return {"root": {"nodeId": 1}}
                if method == "DOM.querySelector":
                    return {"nodeId": 7}
                return {}

            def detach(self):
                calls.append("detach")

        page = types.SimpleNamespace(
            context=types.SimpleNamespace(new_cdp_session=lambda _page: Session())
        )
        with patch.object(Path, "stat", return_value=types.SimpleNamespace(
                st_size=qc.FILE_TRANSFER_LIMIT_BYTES + 1)):
            method = qc._set_file_input_files(page, Input(), [Path("D:/video-large.mp4")], 5_000)
        self.assertEqual(method, "local_cdp")
        self.assertIn("DOM.setFileInputFiles", calls)

    def test_large_file_chooser_without_local_cdp_stays_uncertain(self):
        class Chooser:
            element = None

            def set_files(self, *_args, **_kwargs):
                raise RuntimeError("Cannot transfer files larger than 50Mb to a browser not co-located with the server")

        with self.assertRaisesRegex(RuntimeError, "50Mb"):
            qc._set_file_chooser_files(object(), Chooser(), [Path("D:/video-large.mp4")], 5_000)

    def test_upload_wait_recovers_from_one_transient_page_timeout(self):
        class FakePlaywrightTimeout(Exception):
            pass

        fake_module = types.ModuleType("playwright.sync_api")
        fake_module.TimeoutError = FakePlaywrightTimeout
        options = qc.UploadOptions(Path("qianchuan-1"), 51040, 1,
                                   Path("video.mp4"), "video.mp4", Path("evidence"),
                                   upload_timeout_s=30)
        with patch.dict("sys.modules", {"playwright": types.ModuleType("playwright"),
                                        "playwright.sync_api": fake_module}), \
             patch.object(qc, "_check_page_gate", side_effect=[FakePlaywrightTimeout(), None]) as gate, \
             patch.object(qc, "_upload_ready", return_value=(True, "已完成")) as ready, \
             patch.object(qc.time, "sleep"):
            qc._wait_upload_ready(object(), options)
        self.assertEqual(gate.call_count, 2)
        self.assertEqual(ready.call_count, 1)

    def test_existing_remote_material_is_reused_without_upload(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            video = root / "video.mp4"
            video.write_bytes(b"test")
            options = qc.UploadOptions(root / "qianchuan-1", 51040, 1,
                                       video, "video.mp4", root / "evidence")
            fake_page = types.SimpleNamespace(on=lambda *_args: None)
            fake_module = types.ModuleType("playwright.sync_api")
            fake_module.sync_playwright = FakePlaywrightContext
            with patch.dict("sys.modules", {"playwright": types.ModuleType("playwright"),
                                            "playwright.sync_api": fake_module}), \
                 patch.object(qc, "read_verified_port", return_value=51040), \
                 patch.object(qc, "_select_page", return_value=fake_page), \
                 patch.object(qc, "_check_page_gate"), \
                 patch.object(qc, "_open_material_area", return_value=fake_page), \
                 patch.object(qc, "_search_material_id", return_value="7702637375117262889"), \
                 patch.object(qc, "_delay"), \
                 patch.object(qc, "_choose_file") as choose_file, \
                 patch.object(qc, "_save_evidence", side_effect=lambda page, options, result, *a: result):
                result = qc.upload_material(options)
            self.assertEqual(result["status"], "succeeded")
            self.assertEqual(result["remoteMaterialId"], "7702637375117262889")
            self.assertFalse(result["submitAttempted"])
            choose_file.assert_not_called()

    def test_missing_file_control_before_selection_is_recoverable_failure(self):
        def no_control(_page, _options, _mark_selection_started):
            raise qc.UploadStopped("未识别上传控件", stage="file_input")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            video = root / "video.mp4"
            video.write_bytes(b"test")
            options = qc.UploadOptions(root / "qianchuan-1", 51040, 1,
                                       video, "视频素材", root / "evidence")
            fake_page = types.SimpleNamespace(on=lambda *_args: None)
            fake_module = types.ModuleType("playwright.sync_api")
            fake_module.sync_playwright = FakePlaywrightContext
            with patch.dict("sys.modules", {"playwright": types.ModuleType("playwright"),
                                            "playwright.sync_api": fake_module}), \
                 patch.object(qc, "read_verified_port", return_value=51040), \
                 patch.object(qc, "_select_page", return_value=fake_page), \
                 patch.object(qc, "_check_page_gate"), \
                 patch.object(qc, "_open_material_area", return_value=fake_page), \
                 patch.object(qc, "_dom_remote_id", return_value=None), \
                 patch.object(qc, "_search_material_id", return_value=None), \
                 patch.object(qc, "_delay"), \
                 patch.object(qc, "_choose_file", side_effect=no_control), \
                 patch.object(qc, "_save_evidence", side_effect=lambda page, options, result: result):
                result = qc.upload_material(options)
            self.assertEqual(result["status"], "failed")
            self.assertFalse(result["submitAttempted"])

    def test_login_required_before_file_selection_releases_quota(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            video = root / "video.mp4"
            video.write_bytes(b"test")
            options = qc.UploadOptions(root / "qianchuan-1", 51040, 1,
                                       video, "视频素材", root / "evidence")
            fake_module = types.ModuleType("playwright.sync_api")
            fake_module.sync_playwright = FakePlaywrightContext
            with patch.dict("sys.modules", {"playwright": types.ModuleType("playwright"),
                                            "playwright.sync_api": fake_module}), \
                 patch.object(qc, "read_verified_port", return_value=51040), \
                 patch.object(qc, "_select_page", return_value=object()), \
                 patch.object(qc, "_check_page_gate", side_effect=qc.UploadStopped(
                     "请人工登录", stage="connect", manual=True)), \
                 patch.object(qc, "_save_evidence", side_effect=lambda page, options, result: result):
                result = qc.upload_material(options)
            self.assertEqual(result["status"], "failed")
            self.assertFalse(result["submitAttempted"])
            self.assertTrue(result["manualActionRequired"])

    def test_classified_business_failure_exits_zero_for_queue(self):
        arguments = [
            "upload", "--profile-path", "D:/browser-profiles/qianchuan-1",
            "--cdp-port", "51040", "--qianchuan-account-id", "1",
            "--asset-path", "D:/missing.mp4", "--asset-name", "素材",
            "--diagnostics-dir", "D:/diagnostics",
        ]
        with patch.object(qc, "upload_material", return_value=qc._result("failed", "输入无效", "input", False)), \
             patch("sys.stdout", new_callable=StringIO) as output:
            self.assertEqual(qc.main(arguments), 0)
        self.assertIn('"ok": true', output.getvalue())
        self.assertIn('"status": "failed"', output.getvalue())

    def test_batch_refuses_single_file_input_before_selecting_any_file(self):
        input_control = types.SimpleNamespace(get_attribute=lambda _name: None)
        option = qc.UploadOptions(Path("qianchuan-1"), 51040, 1,
                                  Path("one.mp4"), "one.mp4", Path("evidence"))
        selected = []
        with patch.object(qc, "_file_input", return_value=input_control), \
             self.assertRaisesRegex(qc.UploadStopped, "不支持多选"):
            qc._choose_files(object(), option, [Path("one.mp4"), Path("two.mp4")],
                             lambda: selected.append(True))
        self.assertEqual(selected, [])

    def test_batch_partial_remote_confirmation_is_per_material(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = []
            for name in ("one.mp4", "two.mp4"):
                path = root / name
                path.write_bytes(b"isolated video")
                options.append(qc.UploadOptions(root / "qianchuan-1", 51040, 1,
                                                path, name, root / "evidence"))
            fake_page = types.SimpleNamespace()
            fake_module = types.ModuleType("playwright.sync_api")
            fake_module.sync_playwright = FakePlaywrightContext

            def select_files(_page, _options, paths, started):
                self.assertEqual([path.name for path in paths], ["one.mp4", "two.mp4"])
                started()

            responses = [None, None, "7700000000000000001", None]
            with patch.dict("sys.modules", {"playwright": types.ModuleType("playwright"),
                                            "playwright.sync_api": fake_module}), \
                 patch.object(qc, "read_verified_port", return_value=51040), \
                 patch.object(qc, "_select_page", return_value=fake_page), \
                 patch.object(qc, "_check_page_gate"), \
                 patch.object(qc, "_open_material_area", return_value=fake_page), \
                 patch.object(qc, "_search_material_id", side_effect=responses), \
                 patch.object(qc, "_delay"), \
                 patch.object(qc, "_choose_files", side_effect=select_files), \
                 patch.object(qc, "_wait_batch_ready"), \
                 patch.object(qc, "_submit_control", return_value=types.SimpleNamespace(click=lambda **_k: None)), \
                 patch.object(qc.time, "monotonic", side_effect=[0, 1, 121]), \
                 patch.object(qc.time, "sleep"), \
                 patch.object(qc, "_save_evidence", side_effect=lambda page, option, result: result):
                result = qc.upload_material_batch(options)
            self.assertEqual([item["status"] for item in result["items"]],
                             ["succeeded", "needs_review"])
            self.assertEqual(result["items"][0]["remoteMaterialId"], "7700000000000000001")
            self.assertTrue(result["items"][1]["submitAttempted"])

    def test_batch_duplicate_remote_ids_are_not_marked_as_unique_successes(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = []
            for name in ("one.mp4", "two.mp4"):
                path = root / name
                path.write_bytes(b"same content")
                options.append(qc.UploadOptions(root / "qianchuan-1", 51040, 1,
                                                path, name, root / "evidence"))
            fake_page = types.SimpleNamespace()
            fake_module = types.ModuleType("playwright.sync_api")
            fake_module.sync_playwright = FakePlaywrightContext
            def choose_files(_page, _options, _paths, started):
                started()
            with patch.dict("sys.modules", {"playwright": types.ModuleType("playwright"),
                                            "playwright.sync_api": fake_module}), \
                 patch.object(qc, "read_verified_port", return_value=51040), \
                 patch.object(qc, "_select_page", return_value=fake_page), \
                 patch.object(qc, "_check_page_gate"), \
                 patch.object(qc, "_open_material_area", return_value=fake_page), \
                 patch.object(qc, "_search_material_id", side_effect=[None, None,
                                                                         "7700000000000000001",
                                                                         "7700000000000000001"]), \
                 patch.object(qc, "_delay"), \
                 patch.object(qc, "_choose_files", side_effect=choose_files), \
                 patch.object(qc, "_wait_batch_ready"), \
                 patch.object(qc, "_submit_control", return_value=types.SimpleNamespace(click=lambda **_k: None)), \
                 patch.object(qc.time, "monotonic", side_effect=[0, 1, 121]), \
                 patch.object(qc.time, "sleep"), \
                 patch.object(qc, "_save_evidence", side_effect=lambda page, option, result: result):
                result = qc.upload_material_batch(options)
            self.assertEqual([item["status"] for item in result["items"]],
                             ["needs_review", "needs_review"])
            self.assertEqual([item["remoteMaterialId"] for item in result["items"]], [None, None])
            self.assertEqual([item["submitAttempted"] for item in result["items"]], [True, True])

    def test_batch_failure_before_file_selection_is_safe_for_single_fallback(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = []
            for name in ("one.mp4", "two.mp4"):
                path = root / name
                path.write_bytes(b"isolated video")
                options.append(qc.UploadOptions(root / "qianchuan-1", 51040, 1,
                                                path, name, root / "evidence"))
            fake_page = types.SimpleNamespace()
            fake_module = types.ModuleType("playwright.sync_api")
            fake_module.sync_playwright = FakePlaywrightContext
            with patch.dict("sys.modules", {"playwright": types.ModuleType("playwright"),
                                            "playwright.sync_api": fake_module}), \
                 patch.object(qc, "read_verified_port", return_value=51040), \
                 patch.object(qc, "_select_page", return_value=fake_page), \
                 patch.object(qc, "_check_page_gate"), \
                 patch.object(qc, "_open_material_area", return_value=fake_page), \
                 patch.object(qc, "_search_material_id", return_value=None), \
                 patch.object(qc, "_delay"), \
                 patch.object(qc, "_choose_files", side_effect=qc.UploadStopped(
                     "上传窗口未打开", stage="file_input")), \
                 patch.object(qc, "_save_evidence", side_effect=lambda page, option, result: result):
                result = qc.upload_material_batch(options)
            self.assertEqual(result["status"], "failed")
            self.assertEqual([item["status"] for item in result["items"]], ["failed", "failed"])
            self.assertEqual([item["submitAttempted"] for item in result["items"]], [False, False])

    def test_batch_reuses_all_existing_materials_without_selecting_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = []
            for name in ("one.mp4", "two.mp4"):
                path = root / name
                path.write_bytes(b"isolated video")
                options.append(qc.UploadOptions(root / "qianchuan-1", 51040, 1,
                                                path, name, root / "evidence"))
            fake_page = types.SimpleNamespace()
            fake_module = types.ModuleType("playwright.sync_api")
            fake_module.sync_playwright = FakePlaywrightContext
            with patch.dict("sys.modules", {"playwright": types.ModuleType("playwright"),
                                            "playwright.sync_api": fake_module}), \
                 patch.object(qc, "read_verified_port", return_value=51040), \
                 patch.object(qc, "_select_page", return_value=fake_page), \
                 patch.object(qc, "_check_page_gate"), \
                 patch.object(qc, "_open_material_area", return_value=fake_page), \
                 patch.object(qc, "_search_material_id", side_effect=["7700000000000000001", "7700000000000000002"]), \
                 patch.object(qc, "_delay"), \
                 patch.object(qc, "_choose_files") as choose_files, \
                 patch.object(qc, "_save_evidence", side_effect=lambda page, option, result: result):
                result = qc.upload_material_batch(options)
            self.assertEqual([item["status"] for item in result["items"]],
                             ["succeeded", "succeeded"])
            choose_files.assert_not_called()

    def test_failure_with_page_saves_screenshot_and_diagnostic(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = qc.UploadOptions(root / "qianchuan-1", 51040, 1,
                                       root / "video.mp4", "视频素材", root / "evidence")

            class Page:
                url = "https://qianchuan.jinritemai.com/dashboard"

                def title(self):
                    return "巨量千川"

                def evaluate(self, expression):
                    return "complete" if expression == "document.readyState" else {"buttons": [], "fileInputs": []}

                def screenshot(self, *, path, **_kwargs):
                    Path(path).write_bytes(b"screenshot")

            result = qc._save_evidence(Page(), options, qc._result("failed", "未找到入口", "navigate", False))
            self.assertTrue(Path(result["screenshotPath"]).is_file())
            self.assertTrue(Path(result["diagnosticPath"]).is_file())


class QianchuanNoticeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright

        playwright = cls.enterClassContext(sync_playwright())
        installed = [
            Path(root) / "Google/Chrome/Application/chrome.exe"
            for name in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")
            if (root := os.environ.get(name))
        ]
        chrome = next((path for path in [Path(playwright.chromium.executable_path), *installed] if path.is_file()), None)
        if chrome is None:
            raise unittest.SkipTest("未找到本机 Chromium 或 Chrome")
        cls.browser = playwright.chromium.launch(
            executable_path=str(chrome), args=["--disable-background-networking"],
        )
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        context = self.browser.new_context()
        self.addCleanup(context.close)
        context.route("**/*", lambda route: route.abort())
        self.page = context.new_page()

    def show_notice(self, *, title="低效计划清理通知", role='role="dialog"',
                    cross='<button class="upper-right" aria-label="关闭">×</button>',
                    close_removes=True):
        self.page.set_content(f"""
          <style>
            .fixture-modal {{ position: absolute; top: 30px; left: 40px; width: 600px; height: 260px; }}
            .upper-right {{ position: absolute; right: 18px; top: 16px; width: 26px; height: 26px; cursor: pointer; }}
            .footer {{ position: absolute; right: 18px; bottom: 18px; }}
          </style>
          <button id="continue">继续任务</button>
          <div id="notification" {role} class="fixture-modal">
            <h2>{title}</h2>
            {cross}
            <div class="footer"><button id="delete">去删除</button><button id="other-close">关闭</button></div>
          </div>
          <script>
            document.querySelector(".upper-right")?.addEventListener("click", () => {{
              document.body.dataset.action = "closed";
              {"document.querySelector('#notification').remove();" if close_removes else ""}
            }});
            for (const id of ["continue", "delete", "other-close"]) {{
              document.getElementById(id).onclick = () => {{ document.body.dataset[id === "continue" ? "continued" : "action"] = id; }};
            }}
          </script>
        """)

    def run_page_gate(self, stage="navigate"):
        with patch.object(qc, "is_qianchuan_page", return_value=True):
            qc._check_page_gate(self.page, stage)

    def run_upload_drawer_fixture(self, *, count=2, resume=False, receive_ids=True,
                                  change_selection=False, enable_after_ms=800,
                                  dialog_role=True, unexpected_file=False):
        temp_dir = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(temp_dir)
        product_id = "1234567890123456789"
        asset_dir = root / product_id
        asset_dir.mkdir()
        checkpoint = root / "checkpoint.db"
        checkpoint.touch()
        options = []
        for index in range(1, count + 1):
            asset_path = asset_dir / f"material-{index}.mp4"
            asset_path.write_bytes(b"isolated file")
            options.append(qc.UploadOptions(
                root / qc.SHARED_PROFILE, 51040, 1, asset_path, f"TG-{index:024x}", root,
                advertiser_id="123456789", product_id=product_id, account_id=1,
                checkpoint_db=checkpoint, job_id=index, result_timeout_s=1,
            ))
        rows = "".join(f'<tr><td title="{item.asset_path.name}">{item.asset_path.name}</td>'
                       '<td><span class="oc-upload-table-name-progress-success"></span></td></tr>'
                       for item in options)
        if unexpected_file:
            rows += '<tr><td>other-batch.mp4</td><td>上传成功</td></tr>'
        self.page.set_content(f"""
          <button id="outside">确定</button>
          <section id="upload" {'role="dialog"' if dialog_role else ''}>
            <table>{rows}</table>
            {'<input placeholder="素材名称">' if count == 1 else ''}
            <footer><span id="selected">已选择 {count}/500</span><button id="confirm" disabled>确定</button></footer>
          </section>
          <script>
            window.confirmClicks = [];
            document.querySelector('#outside').onclick = () => window.confirmClicks.push('outside');
            document.querySelector('#confirm').onclick = () => {{
              window.confirmClicks.push('upload');
              window.confirmedName = document.querySelector('input[placeholder="素材名称"]')?.value;
              document.querySelector('#upload').remove();
            }};
          </script>
        """)

        def schedule_enable(*_args):
            self.page.evaluate("""([delay, change, count]) => {
              if (window.enableScheduled) return;
              window.enableScheduled = true;
              if (change) setTimeout(() => {
                document.querySelector('#selected').textContent = '已选择 ' + (count - 1) + '/500';
              }, 100);
              if (delay !== null) setTimeout(() => {
                document.querySelector('#confirm').disabled = false;
              }, delay);
            }""", [enable_after_ms, change_selection, count])

        def hand_off(_page, paths, _timeout, mark_handoff):
            self.assertEqual(paths, [item.asset_path for item in options])
            mark_handoff()

        # Let the upload and receipt code run against the isolated page.
        # Substitute only profile discovery, the file picker, and the platform receipt.
        guards = self.enterContext(patch.object(qc, "check_qianchuan_task_page"))
        guard_calls_before_submit = 0 if resume else 1

        def when_checked(*args):
            if guards.call_count > guard_calls_before_submit:
                schedule_enable(*args)

        guards.side_effect = when_checked
        self.enterContext(patch("playwright.sync_api.sync_playwright"))
        self.enterContext(patch.object(qc, "read_verified_port", return_value=51040))
        self.enterContext(patch.object(qc, "_upload_workbench", return_value=types.SimpleNamespace(
            context=self.page.context)))
        self.enterContext(patch.object(qc, "_claim_task_page", return_value=self.page))
        self.enterContext(patch.object(qc, "_open_material_area"))
        self.enterContext(patch.object(qc, "_check_page_gate"))
        self.enterContext(patch.object(qc, "_choose_files", side_effect=hand_off))
        self.enterContext(patch.object(qc, "_resume_saved_upload_panel", return_value=(self.page, options)))
        self.enterContext(patch("qianchuan_upload.mark_batch_upload_handoff"))
        self.enterContext(patch.object(qc, "_mark_upload_task_page"))
        self.enterContext(patch.object(qc, "_finish_task_page"))
        self.enterContext(patch.object(qc, "_save_evidence", side_effect=lambda _page, _options, result, **_: result))
        receipts = {item.asset_path.name: f"material_{item.job_id}" for item in options} if receive_ids else {}
        self.enterContext(patch.object(qc, "_batch_receipts", return_value=receipts))
        self.enterContext(patch.object(qc, "_wait_confirmation", return_value=(
            receipts.get(options[0].asset_path.name), None)))
        return qc.upload_material_batch(options, fill_to_ten=resume, resume_saved_panel=resume)

    def test_upload_drawer_waits_for_confirm_and_clicks_only_inside(self):
        result = self.run_upload_drawer_fixture(dialog_role=False)
        self.assertEqual(result["status"], "succeeded", result)
        self.assertEqual(self.page.evaluate("window.confirmClicks"), ["upload"])

    def test_single_file_upload_keeps_verification_name_when_confirm_is_delayed(self):
        result = self.run_upload_drawer_fixture(count=1)
        self.assertEqual(result["status"], "succeeded", result)
        self.assertTrue(result["items"][0]["verificationNameApplied"])
        self.assertEqual(self.page.evaluate("window.confirmedName"), f"TG-{1:024x}")
        self.assertEqual(self.page.evaluate("window.confirmClicks"), ["upload"])

    def test_upload_drawer_stops_when_it_contains_an_unexpected_file(self):
        result = self.run_upload_drawer_fixture(unexpected_file=True)
        self.assertEqual(result["status"], "needs_review", result)
        self.assertIn("出现本轮以外的文件", result["reason"])
        self.assertEqual(self.page.evaluate("window.confirmClicks"), [])

    def test_resumed_upload_drawer_waits_for_confirm_and_keeps_missing_receipts_pending(self):
        result = self.run_upload_drawer_fixture(count=10, resume=True, receive_ids=False)
        self.assertEqual(result["stage"], "verify", result)
        self.assertTrue(all(item["status"] == "needs_review" and item["submitAttempted"]
                            for item in result["items"]))
        self.assertEqual(self.page.evaluate("window.confirmClicks"), ["upload"])

    def test_upload_drawer_stops_when_selection_changes_while_waiting(self):
        result = self.run_upload_drawer_fixture(change_selection=True)
        self.assertEqual(result["status"], "needs_review", result)
        self.assertEqual(result["stage"], "submit", result)
        self.assertIn("上传结果或选中数量发生变化", result["reason"])
        self.assertEqual(self.page.evaluate("window.confirmClicks"), [])
        self.assertTrue(self.page.locator("#upload").is_visible())

    def test_upload_drawer_keeps_panel_when_confirm_stays_disabled(self):
        with patch.object(qc, "BATCH_CONFIRM_WAIT_S", 0.35):
            result = self.run_upload_drawer_fixture(enable_after_ms=None)
        self.assertEqual(result["status"], "needs_review", result)
        self.assertEqual(result["stage"], "submit", result)
        self.assertIn("确定按钮仍不可用", result["reason"])
        self.assertEqual(self.page.evaluate("window.confirmClicks"), [])
        self.assertTrue(self.page.locator("#upload").is_visible())

    def show_plan_video_drawer(self, *, selected_before=0, button_delay=500,
                               refresh_delay=400, outside_confirm=False, change_selection=False,
                               dialog_role=True):
        self.page.set_content(f"""
          <button id="add">添加视频</button>
          <span id="total">视频 ({selected_before})</span>
          {'<button id="outside">确定</button>' if outside_confirm else ''}
          <section id="picker" {'role="dialog"' if dialog_role else ''} hidden>
            <div>我的视频</div>
            <div class="ovui-select">来源：</div>
            <div>本地上传</div>
            <div>抖音号主页素材</div>
            <input placeholder="视频名称/ID搜索">
            <div class="oc-create-material-card-wrapper" title="视频一"><span>视频一</span></div>
            <div class="oc-create-material-card-wrapper" title="视频二"><span>视频二</span></div>
            <footer><span id="selection">已选择 0/10</span><button id="confirm" disabled>确定</button></footer>
          </section>
          <script>
            const picker = document.getElementById('picker');
            const counter = document.getElementById('selection');
            const confirm = document.getElementById('confirm');
            let count = {selected_before};
            let enableTimer;
            window.confirmClicks = [];
            document.getElementById('add').onclick = () => {{ picker.hidden = false; }};
            if (document.getElementById('outside')) {{
              document.getElementById('outside').onclick = () => window.confirmClicks.push('outside');
            }}
            for (const card of picker.querySelectorAll('.oc-create-material-card-wrapper')) {{
              card.onclick = () => {{
                count += 1;
                counter.textContent = '已选择 ' + count + '/10';
                clearTimeout(enableTimer);
                const delay = {json.dumps(button_delay)};
                confirm.disabled = delay !== 0;
                if (delay !== null && delay !== 0) {{
                  enableTimer = setTimeout(() => {{ confirm.disabled = false; }}, delay);
                }}
                if ({json.dumps(change_selection)}) {{
                  setTimeout(() => {{ counter.textContent = '已选择 ' + (count - 1) + '/10'; }}, 150);
                }}
              }};
            }}
            confirm.onclick = () => {{
              window.confirmClicks.push('picker');
              picker.hidden = true;
              const delay = {json.dumps(refresh_delay)};
              if (delay !== null) setTimeout(() => {{
                document.getElementById('total').textContent = '视频（' + count + '）';
              }}, delay);
            }};
          </script>
        """)

    def test_plan_video_drawer_waits_for_single_confirm_to_enable(self):
        from qianchuan_plan_browser import video_drawer

        self.show_plan_video_drawer(refresh_delay=0)
        self.assertTrue(video_drawer(self.page, "my_video", "视频一", "", 1))
        self.assertEqual(self.page.evaluate("window.confirmClicks"), ["picker"])

    def test_plan_video_drawer_confirms_batch_inside_the_picker_only(self):
        from qianchuan_plan_browser import video_drawer_batch

        self.show_plan_video_drawer(selected_before=1, outside_confirm=True, dialog_role=False)
        materials = [("11111111", "视频一"), ("22222222", "视频二")]
        self.assertEqual(video_drawer_batch(self.page, materials, 1), (["11111111", "22222222"], []))
        self.assertEqual(self.page.evaluate("window.confirmClicks"), ["picker"])

    def test_plan_video_drawer_waits_for_plan_count_after_confirm(self):
        from qianchuan_plan_browser import video_drawer

        self.show_plan_video_drawer(button_delay=0)
        self.assertTrue(video_drawer(self.page, "my_video", "视频一", "", 1))
        self.assertEqual(self.page.evaluate("window.confirmClicks"), ["picker"])

    def test_plan_video_drawer_stops_if_selection_changes_before_click(self):
        from qianchuan_plan_browser import video_drawer

        self.show_plan_video_drawer(change_selection=True)
        with self.assertRaisesRegex(qc.UploadStopped, "选中数量已变化"):
            video_drawer(self.page, "my_video", "视频一", "", 1)
        self.assertEqual(self.page.evaluate("window.confirmClicks"), [])
        self.assertTrue(self.page.locator("#picker").is_visible())

    def test_plan_video_drawer_does_not_repeat_click_when_plan_count_is_missing(self):
        from qianchuan_plan_browser import video_drawer

        self.show_plan_video_drawer(button_delay=0, refresh_delay=None)
        with patch("qianchuan_plan_browser.PLAN_VIDEO_COUNT_WAIT_MS", 500):
            with self.assertRaisesRegex(qc.UploadStopped, "未回读到计划中的 1 条视频") as error:
                video_drawer(self.page, "my_video", "视频一", "", 1)
        self.assertEqual(error.exception.stage, "video_confirm")
        self.assertEqual(self.page.evaluate("window.confirmClicks"), ["picker"])

    def test_page_gate_closes_notice_then_continues(self):
        self.show_notice()
        self.run_page_gate()
        self.assertFalse(self.page.locator("#notification").count())
        self.assertEqual(self.page.locator("body").get_attribute("data-action"), "closed")
        self.page.locator("#continue").click()
        self.assertEqual(self.page.locator("body").get_attribute("data-continued"), "continue")

    def test_legacy_task_page_closes_unlabeled_dialog_icon(self):
        self.show_notice(
            role="",
            cross='<span class="upper-right arco-modal-close"><span class="arco-modal-close-icon">×</span></span>',
        )
        with patch.object(qc, "_check_upload_account") as verify:
            qc.check_qianchuan_task_page(self.page, "123456789")
        verify.assert_called_once_with(self.page, "123456789")
        self.assertFalse(self.page.locator("#notification").count())
        self.assertEqual(self.page.locator("body").get_attribute("data-action"), "closed")

    def test_other_notification_is_ignored(self):
        self.show_notice(title="其他通知")
        self.run_page_gate()
        self.assertTrue(self.page.locator("#notification").is_visible())
        self.assertIsNone(self.page.locator("body").get_attribute("data-action"))

    def test_missing_corner_close_never_clicks_footer_buttons(self):
        self.show_notice(cross="")
        with self.assertRaisesRegex(qc.UploadStopped, "未能安全关闭") as error:
            self.run_page_gate()
        self.assertTrue(error.exception.manual)
        self.assertIsNone(self.page.locator("body").get_attribute("data-action"))

    def test_page_gate_waits_for_notice_to_close(self):
        self.show_notice(close_removes=False)
        with self.assertRaisesRegex(qc.UploadStopped, "未能安全关闭"):
            self.run_page_gate("upload_wait")
        self.assertTrue(self.page.locator("#notification").is_visible())
        self.assertEqual(self.page.locator("body").get_attribute("data-action"), "closed")

    def test_verification_is_checked_before_dismissing_notice(self):
        self.show_notice()
        self.page.evaluate("document.body.insertAdjacentHTML('beforeend', '<p>请完成验证</p>')")
        with self.assertRaisesRegex(qc.UploadStopped, "要求人工完成验证"):
            self.run_page_gate()
        self.assertTrue(self.page.locator("#notification").is_visible())
        self.assertIsNone(self.page.locator("body").get_attribute("data-action"))


if __name__ == "__main__":
    unittest.main()
