# -*- coding: utf-8 -*-
"""成功发布窗口收尾：只使用临时库、替身会话和独立无头浏览器。"""
import tempfile
import sqlite3
from contextlib import closing
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from playwright.sync_api import sync_playwright
import browser_cdp as cdp


class PublishBrowserCleanupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='publish-browser-cleanup-')
        self.db = Path(self.temp.name) / 'isolated.db'
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('CREATE TABLE publish_queue(id INTEGER PRIMARY KEY, account_id INTEGER, product_id TEXT, status TEXT, platform_status TEXT)')
            db.execute("INSERT INTO publish_queue VALUES(7,1,'123456789','published','published')")
        self.page = MagicMock()
        self.page.url = 'https://creator.douyin.com/creator-micro/content/manage'
        self.page.frames = []
        self.page.is_closed.return_value = False
        self.page._touguang_publish_owned = True
        self.page.get_by_role.return_value.count.return_value = 0
        self.context = SimpleNamespace(pages=[self.page])
        receipt = (self.page, 1, 7)
        self.context._touguang_published_creator_page = receipt
        self.page._touguang_published_creator_receipt = receipt
        self.browser = MagicMock()
        self.browser.contexts = [self.context]
        self.browser.new_browser_cdp_session.return_value.send.return_value = {'processInfo':[{'type':'browser','id':1234}]}
        self.command = {'completedPublish':{'accountId':1,'queueId':7,'productId':'123456789'},
                        'databasePath':str(self.db),'browserProcessId':1234}
        self.login = patch.object(cdp, '_login_page_state', return_value={'state':'logged_in'})
        self.snapshot = patch.object(cdp, '_read_login_page_snapshot', return_value=(self.page.url, '作品管理', None))
        self.login.start(); self.snapshot.start()

    def tearDown(self):
        self.login.stop(); self.snapshot.stop()
        self.assertTrue(Path(self.temp.name).resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()))
        self.temp.cleanup()

    def run_cleanup(self):
        before = self.db.read_bytes()
        result = cdp._recycle_completed_publish_browser(self.context, self.browser, self.command)
        self.assertEqual(self.db.read_bytes(), before, '回收不得写业务数据库')
        return result

    def assert_kept(self, result):
        self.assertFalse(result['browserClosed']); self.assertFalse(result['pageClosed'])
        self.page.close.assert_not_called()
        self.assertNotIn(('Browser.close',), [c.args for c in self.browser.new_browser_cdp_session.return_value.send.call_args_list])

    def test_saved_publication_and_managed_start_allow_whole_window_close(self):
        blank = MagicMock(); blank.url = cdp.MANAGED_START_PAGE; blank.is_closed.return_value = False
        self.context.pages.append(blank)
        result = self.run_cleanup()
        self.assertTrue(result['browserClosed'])
        self.browser.new_browser_cdp_session.return_value.send.assert_any_call('Browser.close')
        self.page.close.assert_not_called()

    def test_same_task_reuse_remains_forbidden_outside_explicit_cleanup(self):
        receipt = self.context._touguang_published_creator_page
        self.assertIsNone(cdp._reusable_published_creator_page(self.context, receipt, 1, 7))
        self.assertIs(cdp._reusable_published_creator_page(self.context, receipt, 1, 8), self.page)

    def test_unknown_user_or_login_page_is_kept_only_completed_owned_page_released(self):
        for url in ['https://example.invalid/document', 'https://buyin.jinritemai.com/mpa/account/login', 'chrome://newtab/']:
            with self.subTest(url=url):
                self.page.reset_mock(); self.page.is_closed.return_value = False
                other = MagicMock(); other.url = url; other.is_closed.return_value = False
                self.context.pages = [self.page, other]
                self.context._touguang_published_creator_page = (self.page,1,7)
                result = self.run_cleanup()
                self.assertFalse(result['browserClosed']); self.assertTrue(result['pageClosed'])
                self.page.close.assert_called_once(); other.close.assert_not_called()
                self.assertIsNone(self.context._touguang_published_creator_page)

    def test_verification_login_or_dialog_on_receipt_page_keeps_it(self):
        for state in ['verification_required','login_required']:
            with self.subTest(state=state), patch.object(cdp, '_login_page_state', return_value={'state':state}):
                self.assert_kept(self.run_cleanup())
        self.page.get_by_role.return_value.count.return_value = 1
        self.page.get_by_role.return_value.nth.return_value.is_visible.return_value = True
        self.assert_kept(self.run_cleanup())

    def test_verification_frame_or_unpublished_draft_keeps_page(self):
        self.page.frames = [SimpleNamespace(url='https://example.invalid/captcha')]
        self.assert_kept(self.run_cleanup())
        self.page.frames = []
        with patch.object(cdp,'_read_login_page_snapshot',return_value=(self.page.url,'作品管理 你还有上次未发布的视频',None)):
            self.assert_kept(self.run_cleanup())

    def test_result_not_saved_wrong_product_or_reviewed_status_never_close(self):
        for delta in ["product_id='987654321'", "account_id=2", "status='scheduled'", "platform_status='needs_review'", "platform_status='submitted_review'"]:
            with self.subTest(delta=delta):
                with closing(sqlite3.connect(self.db)) as db, db:
                    db.execute("UPDATE publish_queue SET product_id='123456789',account_id=1,status='published',platform_status='published'")
                    db.execute('UPDATE publish_queue SET '+delta)
                self.assert_kept(self.run_cleanup())

    def test_other_uncertain_or_prepared_task_keeps_account_window(self):
        for status in ['needs_review','submission_uncertain','uploaded_waiting_publish','uploading','submitting']:
            with self.subTest(status=status):
                with closing(sqlite3.connect(self.db)) as db, db:
                    db.execute('INSERT OR REPLACE INTO publish_queue VALUES(8,1,?, ?, ?)',('987654321','scheduled',status))
                self.assert_kept(self.run_cleanup())

    def test_selection_account_in_progress_keeps_reuse_and_window(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('CREATE TABLE selection_run_batches(batch_id TEXT,state TEXT)')
            db.execute('CREATE TABLE selection_run_accounts(batch_id TEXT,account_id INTEGER,state TEXT)')
            db.execute("INSERT INTO selection_run_batches VALUES('test','in_progress')")
            db.execute("INSERT INTO selection_run_accounts VALUES('test',1,'in_progress')")
        result = self.run_cleanup(); self.assertEqual(result['reason'],'busy'); self.assert_kept(result)

    def test_wrong_pid_context_or_missing_ownership_never_close(self):
        self.command['browserProcessId'] = 999
        self.assert_kept(self.run_cleanup())
        self.command['browserProcessId'] = 1234; self.browser.contexts.append(SimpleNamespace(pages=[]))
        self.assert_kept(self.run_cleanup())
        self.browser.contexts = [self.context]; self.page._touguang_publish_owned = False
        self.assert_kept(self.run_cleanup())

    def test_receipt_replaced_protected_queue_or_unknown_database_keeps_page(self):
        self.context._touguang_published_creator_page = (self.page,1,9)
        self.assert_kept(self.run_cleanup())
        self.context._touguang_published_creator_page = (self.page,1,7)
        for qid in [38,39,0,True]:
            self.command['completedPublish']['queueId'] = qid
            self.assert_kept(self.run_cleanup())
        self.command['completedPublish']['queueId'] = 7
        self.command['databasePath'] = str(self.db.parent/'missing.db')
        self.assert_kept(self.run_cleanup()); self.assertFalse((self.db.parent/'missing.db').exists())

    def test_old_only_launch_page_policy_stays_strict(self):
        for url in ['about:blank','chrome://newtab/',self.page.url]:
            self.assertEqual(cdp._close_browser_only_launch_page_decision([url]),'refuse_busy')
        self.assertEqual(cdp._close_browser_only_launch_page_decision([cdp.MANAGED_START_PAGE]),'close')

    def test_real_isolated_browser_releases_only_owned_page_and_then_window(self):
        # 独立无头Edge，所有网页请求本地拦截，不使用用户profile或真实登录。
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel='msedge',headless=True)
            try:
                context = browser.new_context()
                context.route('**/*',lambda route:route.fulfill(status=200,content_type='text/html',body='<html><body>作品管理 视频管理</body></html>'))
                page = context.new_page(); page.goto('https://creator.douyin.com/creator-micro/content/manage')
                page._touguang_publish_owned = True
                context._touguang_published_creator_page = (page,1,7)
                other = context.new_page(); other.goto('https://example.invalid/user-document')
                command = {**self.command,'browserProcessId':cdp._product_video_browser_pid(browser)}
                with patch.object(cdp,'_read_login_page_snapshot',return_value=(page.url,'作品管理',None)):
                    result = cdp._recycle_completed_publish_browser(context,browser,command)
                self.assertTrue(result['pageClosed']); self.assertFalse(result['browserClosed'])
                self.assertTrue(page.is_closed()); self.assertFalse(other.is_closed()); self.assertTrue(browser.is_connected())
                # 仅在此测试自己的浏览器中移除演示用户页，验证整窗分支。
                other.close(); page = context.new_page(); page.goto('https://creator.douyin.com/creator-micro/content/manage')
                page._touguang_publish_owned = True; context._touguang_published_creator_page = (page,1,7)
                with patch.object(cdp,'_read_login_page_snapshot',return_value=(page.url,'作品管理',None)):
                    result = cdp._recycle_completed_publish_browser(context,browser,command)
                self.assertTrue(result['browserClosed'])
            finally:
                if browser.is_connected(): browser.close()


if __name__ == '__main__':
    unittest.main()
