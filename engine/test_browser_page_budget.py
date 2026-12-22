"""临时数据目录和本地页面验证容量准入，不使用账号或真实平台。"""

import os
from pathlib import Path
import tempfile
import threading
import json
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

from browser_page_budget import BrowserPageCapacityError, new_budgeted_page, page_admission, page_capacity_error
from media_work_slot import media_work_slot
import browser_cdp as cdp
import baiying_promotion_videos as videos
import qianchuan_browser as qianchuan


class PageBudgetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        env = patch.dict(os.environ, {"TOUGUANG_DATA_DIR": self.temp.name})
        env.start()
        self.addCleanup(env.stop)

    def context(self, count=0):
        context = Mock()
        context.pages = [Mock(is_closed=Mock(return_value=False)) for _ in range(count)]
        def create():
            page = Mock(is_closed=Mock(return_value=False))
            context.pages.append(page)
            return page
        context.new_page.side_effect = create
        return context

    def test_parallel_creation_only_admits_four_and_preserves_every_page(self):
        context = self.context(2)
        original = list(context.pages)
        def create(_):
            try:
                return new_budgeted_page(context)
            except BrowserPageCapacityError:
                return None
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(create, range(6)))
        self.assertEqual(sum(page is not None for page in results), 2)
        self.assertEqual(len(context.pages), 4)
        self.assertEqual(context.new_page.call_count, 2)
        for page in original:
            page.close.assert_not_called()

    def test_closed_pages_do_not_count_unknown_state_still_counts(self):
        context = self.context(4)
        context.pages[0].is_closed.return_value = True
        new_budgeted_page(context)
        context.pages[1].is_closed.side_effect = RuntimeError("unknown")
        with self.assertRaises(BrowserPageCapacityError):
            new_budgeted_page(context)

    def test_existing_login_page_is_reused_at_capacity(self):
        context = self.context(4)
        page = context.pages[0]
        page._touguang_login_preflight_marker = '__touguangLoginPreflight__account_1'
        with patch.object(cdp, '_login_preflight_evaluate', return_value=page._touguang_login_preflight_marker):
            result = cdp._login_preflight_page(context, Mock(), 1)
        self.assertIs(result, page)
        context.new_page.assert_not_called()

    def test_all_creation_paths_refuse_fifth_without_closing_or_connecting(self):
        context = self.context(4)
        browser = Mock()
        for create in [lambda: cdp._create_background_page(context, browser),
                       lambda: videos.background_page(browser, context),
                       lambda: cdp._tracked_new_page(context, 'fixture')]:
            with self.assertRaises(BrowserPageCapacityError):
                create()
        context.new_page.assert_not_called()
        browser.new_browser_cdp_session.assert_not_called()
        for page in context.pages:
            page.close.assert_not_called()

    def test_login_preflight_returns_resource_wait_without_misreporting_logged_out(self):
        context = self.context(4)
        with patch.object(cdp, '_login_preflight_evaluate', return_value=''):
            result = cdp.check_account_login_states(context, Mock(), 1)
        self.assertTrue(result['resourceWait'])
        self.assertEqual(result['baiying']['state'], 'unknown')
        self.assertIn('BROWSER_PAGE_LIMIT', result['creatorCenter']['message'])
        for page in context.pages:
            page.close.assert_not_called()

    def test_nested_creation_and_failure_release_only_page_lock(self):
        context = self.context()
        with page_admission(context):
            new_budgeted_page(context)
        with self.assertRaisesRegex(RuntimeError, 'fixture'):
            with page_admission(context):
                raise RuntimeError('fixture')
        new_budgeted_page(context)
        entered = threading.Event()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with media_work_slot():
                future = pool.submit(lambda: (new_budgeted_page(context), entered.set()))
                self.assertTrue(entered.wait(2), '媒体计算不能堵住页面准入')
            future.result(timeout=3)

    def test_wrapped_capacity_error_keeps_resource_classification(self):
        original = BrowserPageCapacityError()
        wrapped = RuntimeError('navigation wrapper')
        wrapped.__cause__ = original
        self.assertIs(page_capacity_error(wrapped), original)
        self.assertTrue(cdp._selection_error_requires_pause(wrapped))
        self.assertEqual(cdp._classify_selection_failure('', {}, {}, [], set(), set(), wrapped), 'BROWSER_PAGE_LIMIT')

    def test_publish_capacity_receipt_requires_explicit_before_file_phase(self):
        command = {"accountId": 1, "queueId": 7, "productId": "123456789"}
        for phase in (None, False, True):
            if phase is not None:
                command["_fileSelectionAttempted"] = phase
            result = cdp._creator_page_capacity_failure(BrowserPageCapacityError(), command)
            self.assertEqual(result["fileSelectionAttempted"], phase if phase is not None else True)
            self.assertEqual(result["queueId"], 7)
            self.assertFalse(result["submissionAttempted"])
        self.assertEqual(cdp._creator_page_capacity_failure(RuntimeError("普通错误"), command), {})

    def test_prepare_resets_file_phase_and_resume_is_never_fresh(self):
        for resume in (False, True):
            command = {"accountId": 0, "resumeAfterUpload": resume, "_fileSelectionAttempted": not resume}
            with self.assertRaisesRegex(RuntimeError, "账号 ID 无效"):
                cdp.prepare_douyin_publish(self.context(4), command)
            self.assertIs(command["_fileSelectionAttempted"], resume)

    def test_resource_probe_preserves_protected_pages_and_detects_released_slot(self):
        context = self.context(4)
        self.assertFalse(cdp._publish_page_resource_available(context))
        context.pages[-1].is_closed.return_value = True
        self.assertTrue(cdp._publish_page_resource_available(context))
        context.new_page.assert_not_called()
        for page in context.pages:
            page.close.assert_not_called()
            page.goto.assert_not_called()

    def test_prepare_capacity_before_and_during_file_selection_have_different_receipts(self):
        from test_browser_cdp_recovery import CreatorUploadLoginTests
        for during_file in (False, True):
            fixture = CreatorUploadLoginTests()
            self.addCleanup(fixture.doCleanups)
            page = Mock(url=cdp.DOUYIN_CREATOR_UPLOAD_URL)
            page.locator.return_value.count.return_value = 1
            page.locator.return_value.nth.return_value.get_attribute.return_value = 'video/mp4'
            context, command, bind = fixture._prepare_fixture(page)
            if during_file:
                page.locator.return_value.nth.return_value.set_input_files.side_effect = BrowserPageCapacityError()
                stage = patch.object(cdp, '_login_page_state', return_value={'state': 'unknown'})
            else:
                stage = patch.object(cdp, '_copy_baiying_product_link', side_effect=BrowserPageCapacityError())
            with stage:
                with self.assertRaises(BrowserPageCapacityError) as raised:
                    cdp.prepare_douyin_publish(context, command)
            self.assertIs(cdp._creator_page_capacity_failure(raised.exception, command)['fileSelectionAttempted'], during_file)
            if not during_file:
                bind.assert_not_called()
            fixture.doCleanups()

    def test_qianchuan_reuses_owned_available_page_when_four_pages_exist(self):
        from test_qianchuan_browser import FakeTaskPage
        from types import SimpleNamespace
        page = FakeTaskPage('worker', qianchuan.PLAN_CREATE_PATH)
        context = SimpleNamespace(pages=[page]+[FakeTaskPage(f'protected-{i}') for i in range(3)], new_page=Mock())
        marker = ['worker', '123456789', qianchuan.PLAN_CREATE_PATH, True]
        with patch.object(qianchuan, '_owned_task_page_marker', side_effect=lambda item: marker if item is page else None), \
             patch.object(qianchuan, '_confirmed_workbench_advertiser', return_value=''), \
             patch.object(qianchuan, '_check_page_gate'), \
             patch.object(qianchuan, '_browser_tab_id', side_effect=lambda item: item.tab_id):
            self.assertIs(qianchuan._claim_task_page(context, '123456789', qianchuan.PLAN_CREATE_PATH, reuse=True), page)
        context.new_page.assert_not_called()
        self.assertTrue(all(not item.closed for item in context.pages))

    def test_qianchuan_capacity_keeps_single_and_batch_upload_for_review(self):
        from test_qianchuan_browser import upload_fixture
        for batch in (False, True):
            with upload_fixture(batch=batch) as (options, chosen, confirmed), \
                 patch.object(qianchuan, '_claim_task_page', side_effect=BrowserPageCapacityError()):
                result = qianchuan.upload_material_batch(options) if batch else qianchuan.upload_material(options[0])
                self.assertEqual(result['status'], 'needs_review')
                self.assertIn('BROWSER_PAGE_LIMIT', result['reason'])
                self.assertFalse(chosen)
                self.assertFalse(confirmed)

    def test_real_local_browser_four_pages_preserved_and_slot_recovers(self):
        from playwright.sync_api import sync_playwright
        with tempfile.TemporaryDirectory() as profile, sync_playwright() as pw:
            context = pw.chromium.launch_persistent_context(profile, channel='msedge', headless=True)
            try:
                context.route('**/*', lambda route: route.fulfill(status=200, body='<p>local fixture</p>'))
                while len(context.pages) < 4:
                    new_budgeted_page(context)
                for index, page in enumerate(context.pages):
                    page.goto(f'https://fixture.invalid/protected-{index}')
                urls = [page.url for page in context.pages]
                with self.assertRaises(BrowserPageCapacityError):
                    cdp._create_background_page(context, context.browser)
                self.assertEqual([page.url for page in context.pages], urls)
                context.pages[-1].close()  # 仅关闭本测试创建的本地页面。
                page = cdp._create_background_page(context, context.browser)
                self.assertEqual(len(context.pages), 4)
                self.assertFalse(page.is_closed())
            finally:
                context.close()

    def test_two_cdp_processes_cannot_both_take_last_page_slot(self):
        from playwright.sync_api import sync_playwright
        with tempfile.TemporaryDirectory() as profile, sync_playwright() as pw:
            context = pw.chromium.launch_persistent_context(
                profile, channel='msedge', headless=True, args=['--remote-debugging-port=0'])
            children = []
            try:
                while len(context.pages) < 3:
                    new_budgeted_page(context)
                port = int((Path(profile) / 'DevToolsActivePort').read_text().splitlines()[0])
                source = '''
import sys,time,json
from pathlib import Path
from playwright.sync_api import sync_playwright
from browser_page_budget import new_budgeted_page,BrowserPageCapacityError
with sync_playwright() as pw:
 browser=pw.chromium.connect_over_cdp('http://127.0.0.1:'+sys.argv[1])
 context=browser.contexts[0]
 before=len(context.pages)
 ready=Path(sys.argv[2]);ready.write_text(str(before))
 while not Path(sys.argv[3]).exists():time.sleep(.02)
 try:
  new_budgeted_page(context);print(json.dumps({'created':True,'before':before}),flush=True)
 except BrowserPageCapacityError:
  print(json.dumps({'created':False,'before':before}),flush=True)
'''
                gate = Path(self.temp.name) / 'gate'
                for index in range(2):
                    ready = Path(self.temp.name) / f'ready-{index}'
                    child = subprocess.Popen([sys.executable, '-B', '-c', source, str(port), str(ready), str(gate)],
                                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                    children.append((child, ready))
                deadline = time.monotonic() + 25
                while not all(ready.exists() for _, ready in children):
                    if time.monotonic() > deadline:
                        self.fail('隔离CDP进程未准备好')
                    time.sleep(.03)
                gate.touch()
                results = []
                for child, _ in children:
                    out, err = child.communicate(timeout=20)
                    self.assertEqual(child.returncode, 0, err)
                    results.append(json.loads(out))
                self.assertEqual(sum(result['created'] for result in results), 1)
                self.assertTrue(all(result['before'] == 3 for result in results))
                session = context.browser.new_browser_cdp_session()
                try:
                    targets = session.send('Target.getTargets')['targetInfos']
                    self.assertEqual(sum(target.get('type') == 'page' for target in targets), 4)
                finally:
                    session.detach()
            finally:
                for child, _ in children:
                    if child.poll() is None:
                        child.kill()
                        child.communicate(timeout=5)
                context.close()


if __name__ == '__main__':
    unittest.main()
