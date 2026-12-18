"""千川浏览器上传的保守判定与防重复回归。"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import types
import unittest
from contextlib import closing, contextmanager, ExitStack, redirect_stderr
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

    def start(self):
        return self.__enter__()

    def stop(self):
        pass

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
        if "oc-upload-table-name-progress" in expression:
            return not self.idle
        raise AssertionError(expression)



@contextmanager
def upload_fixture(*, batch=False, receipts=None, fail_at=None, resume=False):
    """按当前共享主体/商品检查点协议构造隔离上传环境，保留真实回执解析。"""
    import playwright.sync_api as api
    import qianchuan_upload as uploads
    with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
        root = Path(temp); folder = root / '3855839521082048595'; folder.mkdir()
        checkpoint = root / 'checkpoint.db'; checkpoint.touch()
        options = []
        for index, name in enumerate(('one.mp4', 'two.mp4') if batch else ('one.mp4',)):
            path = folder / name; path.write_bytes(b'isolated fixture')
            options.append(qc.UploadOptions(root / 'qianchuan-principal-1', 51040, 4, path,
                'TG-' + format(index + 1, '024x'), root / 'evidence', account_id=4,
                principal_account_id=1, advertiser_id='1878909235499335', product_id=folder.name,
                job_id=index+1, checkpoint_db=checkpoint))
        handlers = {}; chosen = []; confirmed = []
        page = types.SimpleNamespace(context=object(), on=lambda name, handler: handlers.update({name: handler}))
        confirm = MagicMock(); confirm.is_visible.return_value=True; confirm.is_enabled.return_value=True
        def click(**_kwargs):
            confirmed.append(True)
            if 'response' in handlers:
                handlers['response'](FakeResponse('https://qianchuan.jinritemai.com/api/material/create',
                    {'code':0,'data':receipts or []}))
        confirm.click.side_effect=click
        page.get_by_role=lambda *a,**k:confirm
        scope = types.SimpleNamespace(get_by_role=lambda *a, **k: confirm)
        def gate(_page, stage):
            if fail_at=='login': raise qc.UploadStopped('请重新登录',stage=stage,manual=True)
            if stage=='verify': raise qc.UploadStopped('核验窗口结束',stage=stage)
        def choose(_page, paths, timeout, started):
            if fail_at=='before': raise qc.UploadStopped('未识别上传控件',stage='file_input')
            chosen.extend(paths); started()
            if fail_at=='after': raise RuntimeError('连接在选择文件后断开')
            return 'file_input'
        def choose_one(_page, option, started):
            return choose(_page,[option.asset_path],5000,started)
        for name, value in {
            'read_verified_port':51040, '_select_page':page, '_upload_workbench':page,
            '_claim_task_page':page, '_open_material_area':None, '_delay':None,
            '_wait_upload_ready':None, '_wait_full_batch_round':{}, '_batch_upload_panel':scope,
            '_fill_name':True,
            '_resume_saved_upload_panel':(page,options), '_finish_task_page':None,
            '_mark_upload_task_page':None,
        }.items(): stack.enter_context(patch.object(qc,name,return_value=value))
        stack.enter_context(patch.object(qc,'_one_visible',side_effect=lambda locator: locator))
        stack.enter_context(patch.object(qc,'_check_page_gate',side_effect=gate))
        stack.enter_context(patch.object(qc,'check_qianchuan_task_page'))
        stack.enter_context(patch.object(qc,'_choose_files',side_effect=choose))
        stack.enter_context(patch.object(qc,'_choose_file',side_effect=choose_one))
        stack.enter_context(patch.object(qc,'_wait_confirmation',return_value=(None,None)))
        stack.enter_context(patch.object(qc,'_save_evidence',side_effect=lambda page,opt,result,*a,**k:result))
        stack.enter_context(patch.object(uploads,'mark_batch_upload_handoff'))
        stack.enter_context(patch.object(uploads,'mark_upload_handoff'))
        fake = types.SimpleNamespace(start=lambda:types.SimpleNamespace(chromium=types.SimpleNamespace(connect_over_cdp=lambda *a,**k:object()),stop=lambda:None),stop=lambda:None)
        stack.enter_context(patch.object(api,'sync_playwright',return_value=fake))
        yield options, chosen, confirmed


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
                self.assertEqual(check(), {"ok": True, "released": 0, "waiting": 1, "active": 0, "parked": 0})
                idle.assert_not_called()
                connection.execute("UPDATE qianchuan_upload_jobs SET status='needs_review' WHERE id=12")
                active.idle = False
                self.assertEqual(check()["active"], 1)
                active.idle = True
                gate.side_effect = qc.UploadStopped("验证", stage="connect", manual=True)
                self.assertEqual(check()["waiting"], 1)
                gate.side_effect = None
                self.assertEqual(check(), {"ok": True, "released": 0, "waiting": 0, "active": 0, "parked": 1})
                qc._mark_upload_task_page(active, options, [11, 12], str(diagnostic), confirmed=True, stage="verify")
                self.assertEqual(check()["released"], 1)
                self.assertEqual(connection.execute("SELECT status FROM qianchuan_upload_jobs").fetchall(),
                                 [("needs_review",), ("needs_review",)])
                self.assertIs(qc._claim_task_page(context, "234567890", qc.PLAN_CREATE_PATH, reuse=True), active)
                # 已由人工确认远端不存在并重排时，仍能回收上一次上传的闲置页。
                connection.execute("UPDATE qianchuan_upload_jobs SET status='queued',submit_attempted=0 WHERE id=12")
                qc._mark_upload_task_page(active, options, [11, 12], str(diagnostic), stage="upload_wait")
                self.assertEqual(check()["waiting"], 1)
                connection.execute("INSERT INTO qianchuan_upload_events(job_id,stage,outcome) VALUES (12,'manual_review','queued')")
                self.assertEqual(check()["parked"], 1)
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
        with upload_fixture(fail_at='after') as (options, chosen, confirmed):
            result=qc.upload_material(options[0])
        self.assertEqual(result['status'],'needs_review')
        self.assertTrue(result['submitAttempted'])
        self.assertEqual(len(chosen),1)
        self.assertEqual(confirmed,[])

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

    def test_existing_filename_does_not_prove_current_upload_receipt(self):
        with upload_fixture() as (options, chosen, confirmed):
            result=qc.upload_material(options[0])
        self.assertEqual(result['status'],'needs_review')
        self.assertIsNone(result['remoteMaterialId'])
        self.assertTrue(result['submitAttempted'])
        self.assertEqual(len(chosen),1)

    def test_missing_file_control_before_selection_is_recoverable_failure(self):
        with upload_fixture(fail_at='before') as (options, chosen, confirmed):
            result=qc.upload_material(options[0])
        self.assertEqual(result['status'],'failed')
        self.assertFalse(result['submitAttempted'])
        self.assertEqual(chosen,[])

    def test_login_required_before_file_selection_releases_quota(self):
        with upload_fixture(fail_at='login') as (options, chosen, confirmed):
            result=qc.upload_material(options[0])
        self.assertEqual(result['status'],'failed')
        self.assertFalse(result['submitAttempted'])
        self.assertTrue(result['manualActionRequired'])
        self.assertEqual(chosen,[])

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
        input_control = types.SimpleNamespace(evaluate=lambda _expression: False)
        option = qc.UploadOptions(Path("qianchuan-1"), 51040, 1,
                                  Path("one.mp4"), "one.mp4", Path("evidence"))
        selected = []
        with patch.object(qc, "_named_control", return_value=None), \
             patch.object(qc, "_upload_dialog", return_value=None), \
             patch.object(qc, "_file_input", return_value=input_control), \
             self.assertRaisesRegex(qc.UploadStopped, "不允许多选|不支持多选|不支持多文件"):
            qc._choose_files(object(), [Path("one.mp4"), Path("two.mp4")], 5000,
                             lambda: selected.append(True))
        self.assertEqual(selected, [])

    def test_batch_partial_remote_confirmation_is_per_material(self):
        with upload_fixture(batch=True,receipts=[{'fileName':'one.mp4','materialId':'7700000000000000001'}]) as (options, chosen, confirmed):
            result=qc.upload_material_batch(options)
        self.assertEqual([r['status']for r in result['items']],['succeeded','needs_review'])
        self.assertEqual(result['items'][0]['remoteMaterialId'],'7700000000000000001')
        self.assertTrue(result['items'][1]['submitAttempted'])
        self.assertEqual(len(chosen),2)
        self.assertEqual(len(confirmed),1)

    def test_batch_duplicate_remote_ids_are_not_marked_as_unique_successes(self):
        receipts=[{'fileName':name,'materialId':'7700000000000000001'}for name in ['one.mp4','two.mp4']]
        with upload_fixture(batch=True,receipts=receipts) as (options, chosen, confirmed):
            result=qc.upload_material_batch(options)
        self.assertEqual([r['status']for r in result['items']],['needs_review','needs_review'])
        self.assertEqual([r['remoteMaterialId']for r in result['items']],[None,None])
        self.assertTrue(all(r['submitAttempted']for r in result['items']))

    def test_batch_failure_before_file_selection_is_safe_for_single_fallback(self):
        with upload_fixture(batch=True,fail_at='before') as (options, chosen, confirmed):
            result=qc.upload_material_batch(options)
        self.assertEqual([r['status']for r in result['items']],['failed','failed'])
        self.assertFalse(any(r['submitAttempted']for r in result['items']))
        self.assertEqual(chosen,[])

    def test_batch_resumes_saved_owned_panel_without_selecting_files_again(self):
        receipts=[{'fileName':name,'materialId':str(7700000000000000001+i)}for i,name in enumerate(['one.mp4','two.mp4'])]
        with upload_fixture(batch=True,receipts=receipts) as (options, chosen, confirmed):
            result=qc.upload_material_batch(options,resume_saved_panel=True)
        self.assertEqual([r['status']for r in result['items']],['succeeded','succeeded'])
        self.assertEqual(chosen,[])
        self.assertEqual(len(confirmed),1)

    def test_batch_diagnostic_retains_initial_reselect_and_replacement_attempts(self):
        original_save = qc._save_evidence
        with upload_fixture(batch=True) as (options, chosen, confirmed), ExitStack() as stack:
            fixture_choose = qc._choose_files.side_effect

            def select_chunk(page, paths, timeout, mark_started):
                method = fixture_choose(page, paths, timeout, mark_started)
                qc._log_file_handoff_stage(handoff_path="file_input", step="set_input_files", result="ok", pathWritten=True)
                return method

            replacements = []
            for job_id in range(101, 109):
                path = options[0].asset_path.with_name(f"replacement-{job_id}.mp4")
                path.write_bytes(b"isolated replacement")
                replacements.append({"id": job_id, "filePath": str(path), "verificationName": f"TG-{job_id:024x}"})
            stack.enter_context(patch.object(qc, "_save_evidence", original_save))
            stack.enter_context(patch.object(qc, "_choose_files", side_effect=select_chunk))
            stack.enter_context(patch.object(qc, "_wait_full_batch_round", side_effect=[{"two.mp4": "上传失败"}, {}, {}, {}]))
            stack.enter_context(patch.object(qc, "_remove_rejected_upload_row"))
            stack.enter_context(patch("qianchuan_upload.record_removed_transfer_failure", return_value={"outcome": "same_panel"}))
            stack.enter_context(patch("qianchuan_upload.claim_upload_refills", return_value=replacements))
            stderr = stack.enter_context(redirect_stderr(StringIO()))
            result = qc.upload_material_batch(options, fill_to_ten=True)
            records = json.loads(Path(result["diagnosticPath"]).read_text(encoding="utf-8"))["fileHandoffStages"]
            self.assertEqual(records, [json.loads(line) for line in stderr.getvalue().splitlines()])
            self.assertEqual([(r["attempt"], r["attemptKind"], r["jobIds"], r["assetCount"])
                              for r in records if r["step"] == "attempt"], [
                (1, "initial", [1, 2], 2),
                (2, "reselect", [2], 1),
                (3, "replacement", list(range(101, 109)), 8),
            ])
            self.assertEqual([(r["attempt"], r["jobIds"]) for r in records if r.get("pathWritten")], [
                (1, [1, 2]), (2, [2]), (3, list(range(101, 109))),
            ])
            self.assertEqual([item.name for item in chosen],
                             ["one.mp4", "two.mp4", "two.mp4", *[f"replacement-{job_id}.mp4" for job_id in range(101, 109)]])
            self.assertEqual(confirmed, [True])
            self.assertNotIn("fileHandoffStages", result)

        with upload_fixture(batch=True) as (options, _, _), \
             patch.object(qc, "_save_evidence", original_save), redirect_stderr(StringIO()):
            result = qc.upload_material_batch(options)
            records = json.loads(Path(result["diagnosticPath"]).read_text(encoding="utf-8"))["fileHandoffStages"]
            self.assertEqual([(r["attempt"], r["jobIds"]) for r in records], [(1, [1, 2])])

        original_choose_one = qc._choose_file
        with upload_fixture() as (options, _, _), \
             patch.object(qc, "_choose_file", original_choose_one), \
             patch.object(qc, "_save_evidence", original_save), redirect_stderr(StringIO()):
            result = qc.upload_material(options[0])
            records = json.loads(Path(result["diagnosticPath"]).read_text(encoding="utf-8"))["fileHandoffStages"]
            self.assertEqual(result["fileHandoffStages"], records)
            self.assertEqual([(r["attempt"], r["attemptKind"], r["jobIds"]) for r in records], [(1, "initial", [1])])

    def test_handoff_exception_and_upload_result_logs_keep_only_allowed_state(self):
        original_save = qc._save_evidence
        payload = r'Bearer secret-token {"Cookie":"secret-cookie"} D:\private-folder\secret.mp4'
        file_input = MagicMock()
        file_input.evaluate.return_value = True
        file_input.set_input_files.side_effect = RuntimeError(payload)

        def set_files(page, paths, timeout, before_write):
            return qc._set_file_input_files(page, file_input, paths, timeout, before_write)

        with upload_fixture(batch=True) as (options, _, confirmed), \
             patch.object(qc, "_choose_files", side_effect=set_files), \
             patch.object(qc, "_save_evidence", original_save), redirect_stderr(StringIO()) as stderr:
            result = qc.upload_material_batch(options)
            raw_diagnostic = Path(result["diagnosticPath"]).read_text(encoding="utf-8")
            diagnostic = json.loads(raw_diagnostic)
            records = [json.loads(line) for line in stderr.getvalue().splitlines()]
            self.assertEqual(payload, result["reason"])
            self.assertEqual(records, diagnostic["fileHandoffStages"])
            self.assertEqual((records[-1]["step"], records[-1]["result"], records[-1]["pathWritten"]),
                             ("set_input_files", "failed", False))
            self.assertEqual([item["jobId"] for item in diagnostic["result"]["items"]], [1, 2])
            for sensitive in ("secret-token", "secret-cookie", "private-folder", "secret.mp4", "one.mp4", "two.mp4"):
                self.assertNotIn(sensitive, raw_diagnostic)
                self.assertNotIn(sensitive, stderr.getvalue())
            self.assertNotIn("reason", diagnostic["result"])
            self.assertNotIn("reason", diagnostic["result"]["items"][0])
            self.assertEqual(confirmed, [])

    def test_windows_handoff_diagnostics_never_change_the_fallback_boundary(self):
        with upload_fixture() as (options, _, _):
            for replies, expected_reply, falls_back in (
                ("NO_BROWSER\n", "NO_BROWSER", True),
                ("READY\n", "NO_REPLY", False),
                ("READY\nPATH_NOT_WRITTEN\n", "PATH_NOT_WRITTEN", False),
                ("READY\nPRIVATE_DEBUG_TOKEN\n", "UNEXPECTED_REPLY", False),
                ('READY\nBearer secret-token {"Cookie":"secret-cookie"}\n', "UNEXPECTED_REPLY", False),
            ):
                with self.subTest(expected_reply=expected_reply, falls_back=falls_back):
                    helper = MagicMock(stdin=StringIO(), stdout=StringIO(replies))
                    page, trigger, started = MagicMock(), MagicMock(), MagicMock()
                    context_cdp = page.context.new_cdp_session.return_value
                    browser_cdp = page.context.browser.new_browser_cdp_session.return_value
                    browser_cdp.send.return_value = {"processInfo": [{"id": 321, "type": "browser"}]}
                    context_cdp.send.return_value = {"node": {"nodeName": "INPUT", "attributes": ["type", "file"]}}
                    trigger.click.side_effect = lambda **kwargs: (
                        context_cdp.on.call_args.args[1]({"backendNodeId": 20}) if falls_back else None
                    )
                    log = qc._FileHandoffLog()
                    token = qc._FILE_HANDOFF_LOG.set(log)
                    try:
                        with (
                            patch.object(qc.sys, "platform", "win32"),
                            patch.object(qc.subprocess, "CREATE_NO_WINDOW", 0, create=True),
                            patch.object(qc.subprocess, "Popen", return_value=helper),
                            redirect_stderr(StringIO()) as stderr,
                        ):
                            qc._begin_file_handoff_attempt(options, "initial")
                            args = (page, trigger, [options[0].asset_path], started)
                            if falls_back:
                                self.assertEqual(qc._choose_files_from_upload_control(*args), "local_cdp")
                                started.assert_called_once()
                                page.context.new_cdp_session.assert_called_once_with(page)
                                trigger.click.assert_called_once_with(timeout=5_000)
                                phases = [r for r in log.stages if r["step"] == "helper_ready"]
                                self.assertEqual(phases[0]["readyReply"], expected_reply)
                            else:
                                with self.assertRaisesRegex(qc.UploadStopped, "点击上传后未能核对") as error:
                                    qc._choose_files_from_upload_control(*args)
                                self.assertEqual(error.exception.stage, "file_input")
                                started.assert_not_called()
                                page.context.new_cdp_session.assert_not_called()
                                trigger.click.assert_called_once_with(timeout=5_000, no_wait_after=True)
                                self.assertEqual(log.stages[-1]["postClickReply"], expected_reply)
                                self.assertTrue(log.stages[-1]["stopNoFallback"])
                                self.assertFalse(log.stages[-1]["pathWritten"])
                            for secret in ("PRIVATE_DEBUG_TOKEN", "secret-token", "secret-cookie", "one.mp4"):
                                self.assertNotIn(secret, stderr.getvalue())
                    finally:
                        qc._FILE_HANDOFF_LOG.reset(token)

    def test_failure_with_page_saves_screenshot_and_diagnostic(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            options = qc.UploadOptions(root / "qianchuan-1", 51040, 1,
                                       root / "video.mp4", "视频素材", root / "evidence")

            class Page:
                url = "https://qianchuan.jinritemai.com/dashboard?token=private-url-token"

                def title(self):
                    return "private-page-title"

                def evaluate(self, expression):
                    return "complete" if expression == "document.readyState" else {"buttons": [], "fileInputs": []}

                def screenshot(self, *, path, **_kwargs):
                    Path(path).write_bytes(b"screenshot")

            result = qc._save_evidence(Page(), options, qc._result("failed", "未找到入口", "navigate", False),
                                       "https://qianchuan.jinritemai.com/api?token=private-endpoint-token")
            self.assertTrue(Path(result["screenshotPath"]).is_file())
            raw = Path(result["diagnosticPath"]).read_text(encoding="utf-8")
            self.assertTrue(json.loads(raw)["responseObserved"])
            self.assertNotIn("private-", raw)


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

    def test_nested_modal_body_does_not_hide_header_close(self):
        self.show_notice()
        self.page.evaluate("""() => {
          const modal = document.querySelector('#notification');
          const body = document.createElement('div'); body.className = 'arco-modal-body';
          for (const child of [...modal.children]) {
            if (!child.classList.contains('upper-right')) body.append(child);
          }
          modal.append(body);
        }""")
        self.run_page_gate()
        self.assertFalse(self.page.locator('#notification').count())
        self.assertEqual(self.page.locator('body').get_attribute('data-action'), 'closed')

    def test_roleless_nested_modal_uses_container_with_corner_close(self):
        self.show_notice(role='')
        self.page.evaluate("""() => {
          const modal = document.querySelector('#notification');
          const body = document.createElement('div'); body.className = 'arco-modal-body';
          for (const child of [...modal.children]) {
            if (!child.classList.contains('upper-right')) body.append(child);
          }
          modal.append(body);
        }""")
        self.run_page_gate()
        self.assertFalse(self.page.locator('#notification').count())
        self.assertEqual(self.page.locator('body').get_attribute('data-action'), 'closed')

    def test_close_control_is_relocated_after_delayed_render(self):
        self.show_notice()
        self.page.evaluate("""() => {
          const close = document.querySelector('.upper-right'); close.remove();
          setTimeout(() => document.querySelector('#notification').append(close), 150);
        }""")
        self.run_page_gate()
        self.assertFalse(self.page.locator('#notification').count())
        self.assertEqual(self.page.locator('body').get_attribute('data-action'), 'closed')

    def test_retained_dialog_container_is_not_mistaken_for_open_notice(self):
        self.show_notice(close_removes=False)
        self.page.evaluate("""() => {
          document.querySelector('.upper-right').addEventListener('click', () => {
            document.querySelector('#notification').replaceChildren();
          });
        }""")
        self.run_page_gate()
        self.assertTrue(self.page.locator('#notification').is_visible())
        self.assertEqual(self.page.locator('body').get_attribute('data-action'), 'closed')

    def test_ambiguous_corner_buttons_never_click_delete_or_other_close(self):
        self.show_notice()
        self.page.evaluate("""() => {
          const clone = document.querySelector('.upper-right').cloneNode(true);
          clone.style.right = '55px'; document.querySelector('#notification').append(clone);
        }""")
        with self.assertRaisesRegex(qc.UploadStopped, '未能安全关闭'):
            self.run_page_gate()
        self.assertIsNone(self.page.locator('body').get_attribute('data-action'))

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
