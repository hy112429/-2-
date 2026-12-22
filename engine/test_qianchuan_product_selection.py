"""只在本地 Chrome 页面验证商品定位，不连接真实平台。"""
import unittest
from unittest.mock import MagicMock, patch

from playwright.sync_api import sync_playwright

import qianchuan_plan_browser as target
from qianchuan_browser import UploadStopped


PRODUCT = "3843200123819655595"
ADVERTISER = "1878909235499335"


class ProductSelectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch(channel="chrome", headless=True)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.context = self.browser.new_context(viewport={"width": 1400, "height": 900})
        self.addCleanup(self.context.close)
        self.page = self.context.new_page()

    def test_homepage_video_keeps_its_read_only_title(self):
        self.page.set_content("""<button disabled onclick='window.clicked=true'>添加标题</button>
            <span>抖音主页视频 &amp; 抖音主页图文标题不支持更改</span>""")
        self.assertFalse(target.add_title(self.page, "原作品标题", homepage_only=True))
        self.assertIsNone(self.page.evaluate("window.clicked"))
        with self.assertRaises(UploadStopped):
            target.add_title(self.page, "上传视频仍需标题")

    def test_disabled_title_without_platform_explanation_stops(self):
        self.page.set_content("<button disabled>添加标题</button>")
        with self.assertRaises(UploadStopped):
            target.add_title(self.page, "原作品标题", homepage_only=True)

    def test_uploaded_video_still_adds_and_verifies_title(self):
        self.page.set_content("""<button onclick="document.querySelector('input').hidden=false">添加标题</button>
            <input hidden placeholder='请输入标题或使用系统推荐标题'>""")
        self.assertTrue(target.add_title(self.page, "测试商品标题"))
        self.assertEqual(self.page.locator('input').input_value(), "测试商品标题")

    def commission_page(self, checked=True, disabled=False):
        self.page.set_content(f"""<style>label{{display:inline-block;padding:0;height:24px;line-height:24px}}</style>
            <script>window.agreements=0;window.changes=0;</script>
            <label class='ovui-checkbox'><input type='checkbox' {'checked' if checked else ''}
            {'disabled' if disabled else ''} onchange='changes++'>开启<a href='#agreement'
            onclick='agreements++;event.preventDefault()'>佣金直投</a></label>""")

    def test_default_commission_recharge_is_disabled_without_opening_agreement(self):
        self.commission_page()
        target.disable_commission_recharge(self.page)
        self.assertFalse(self.page.locator('input').is_checked())
        self.assertEqual(self.page.evaluate('agreements'), 0)
        self.assertEqual(self.page.evaluate('changes'), 1)
        target.disable_commission_recharge(self.page)
        self.assertEqual(self.page.evaluate('changes'), 1)

    def test_unchecked_commission_recharge_is_not_toggled_on(self):
        self.commission_page(checked=False)
        target.disable_commission_recharge(self.page)
        self.assertFalse(self.page.locator('input').is_checked())
        self.assertEqual(self.page.evaluate('changes'), 0)

    def test_hidden_checkbox_uses_its_visual_control_not_the_agreement(self):
        self.page.set_content("""<script>window.agreements=0</script>
            <div class='ovui-checkbox' style='width:300px;height:30px'
            onclick="if(event.target.tagName !== 'A')document.querySelector('input').checked=false">
              <input type='checkbox' checked style='display:none'>开启
              <a href='#agreement' onclick='agreements++;event.preventDefault()'>佣金直投</a>
            </div>""")
        target.disable_commission_recharge(self.page)
        self.assertFalse(self.page.locator('input').is_checked())
        self.assertEqual(self.page.evaluate('agreements'), 0)

    def test_ambiguous_commission_checkboxes_stop_without_changing_either(self):
        self.page.set_content("<div>开启<span>佣金直投</span><input type='checkbox' checked><input type='checkbox' checked></div>")
        with self.assertRaises(UploadStopped):
            target.disable_commission_recharge(self.page)
        self.assertEqual(self.page.locator('input:checked').count(), 2)

    def test_locked_commission_recharge_stops_before_submission(self):
        self.commission_page(disabled=True)
        with self.assertRaises(UploadStopped) as stopped:
            target.disable_commission_recharge(self.page)
        self.assertEqual(stopped.exception.stage, 'payment')
        self.assertTrue(self.page.locator('input').is_checked())

    def test_missing_commission_control_does_not_guess_another_checkbox(self):
        self.page.set_content("<div>开启佣金直投</div><input type='checkbox' checked>")
        with self.assertRaises(UploadStopped):
            target.disable_commission_recharge(self.page)
        self.assertTrue(self.page.locator('input').is_checked())
        self.page.set_content("<input type='checkbox' checked><div>其他设置</div>")
        target.disable_commission_recharge(self.page)
        self.assertTrue(self.page.locator('input').is_checked())

    def test_waits_for_repainted_id_without_reissuing_search(self):
        self.page.set_content("<div id='row'></div><script>window.searches=1;</script>")
        locator = self.page.get_by_text("ID: " + PRODUCT, exact=True)
        with self.assertRaises(UploadStopped):
            target.one(locator, "商品 ID")
        self.page.evaluate("id => setTimeout(()=>document.querySelector('#row').textContent='ID: '+id,150)", PRODUCT)
        found = target._wait_product_control(self.page, locator, "商品 ID", 1000)
        self.assertEqual(found.inner_text(), "ID: " + PRODUCT)
        self.assertEqual(self.page.evaluate("searches"), 1)

    def test_ambiguous_and_absent_controls_do_not_pass(self):
        self.page.set_content("<span>相同</span><span>相同</span>")
        with self.assertRaisesRegex(UploadStopped, "2 个"):
            target._wait_product_control(self.page, self.page.get_by_text("相同", exact=True), "商品 ID", 100)
        with self.assertRaisesRegex(UploadStopped, "0 个"):
            target._wait_product_control(self.page, self.page.get_by_text("不存在", exact=True), "商品 ID", 100)

    def product_page(self):
        self.page.set_content("""
          <button onclick="document.querySelector('#drawer').style.display='block'">添加商品</button>
          <div id="selected"></div>
          <section id="drawer" style="display:none;position:fixed;right:0;top:0;width:1100px;background:white">
            <input placeholder="商品名称/ID" onkeydown="if(event.key==='Enter'){
              window.searches=(window.searches||0)+1;
              setTimeout(()=>document.querySelector('#identity').textContent='ID: '+this.value,100)}">
            <article style="display:flex;gap:20px;padding:20px">
              <label><input type="checkbox" onchange="document.querySelector('#count').textContent=this.checked?'已选 1/30':'已选 0/30'"></label>
              <div id="identity"></div>
            </article>
            <div id="count">已选 0/30</div>
            <button onclick="document.querySelector('#selected').textContent=document.querySelector('#identity').textContent;
              document.querySelector('#drawer').style.display='none'">确定</button>
          </section>
        """)

    def test_full_selection_in_narrow_window_expands_original_window(self):
        self.page.set_viewport_size({"width": 930, "height": 900})
        self.product_page()
        with patch.object(target, "_maximize_product_window", side_effect=lambda page:
                          page.set_viewport_size({"width": 1400, "height": 900})) as expand:
            target.select_product(self.page, PRODUCT, advertiser=ADVERTISER)
        expand.assert_called_once_with(self.page)
        self.assertTrue(self.page.locator('input[type="checkbox"]').is_checked())
        self.assertEqual(self.page.evaluate("searches"), 1)
        self.assertIn(PRODUCT, self.page.locator("#selected").inner_text())

    def test_wide_window_does_not_change_window(self):
        self.product_page()
        with patch.object(target, "_maximize_product_window") as expand:
            target.select_product(self.page, PRODUCT, advertiser=ADVERTISER)
        expand.assert_not_called()
        self.assertIn(PRODUCT, self.page.locator("#selected").inner_text())

    def test_window_resize_failure_does_not_select_product(self):
        self.page.set_viewport_size({"width": 930, "height": 900})
        self.product_page()
        with patch.object(target, "_maximize_product_window", side_effect=RuntimeError("CDP unavailable")):
            with self.assertRaisesRegex(UploadStopped, "窗口过窄"):
                target.select_product(self.page, PRODUCT, advertiser=ADVERTISER)
        self.assertFalse(self.page.locator('input[type="checkbox"]').is_checked())

    def test_maximize_uses_original_cdp_window_and_detaches(self):
        page = MagicMock()
        session = page.context.new_cdp_session.return_value
        session.send.return_value = {"windowId": 17}
        target._maximize_product_window(page)
        session.send.assert_any_call("Browser.setWindowBounds", {
            "windowId": 17, "bounds": {"windowState": "maximized"}})
        session.detach.assert_called_once()

    def authorization_page(self, *, already_open=False, wrong_column=False, wrong_shop=False):
        left_id, right_id = (ADVERTISER, "1850921735966731") if wrong_column else ("1850921735966731", ADVERTISER)
        self.page.set_content(f"""
          <article><span>ID: {PRODUCT}</span>
            <p>所选抖音号已授权给其他账户（商品所属店铺：测试店）</p>
            <button onclick="window.opens++;document.querySelector('#dialog').style.display='block'">点此解除</button>
          </article>
          <div id="dialog" role="dialog" style="display:{'block' if already_open else 'none'};position:fixed;left:100px;top:200px;width:1000px;background:white">
            <h3>确定解除授权吗？</h3><span>{'其他店' if wrong_shop else '测试店'}</span>
            <div style="display:grid;grid-template-columns:1fr 1fr">
              <div><p>以下账户权限将被解除</p><span>ID:</span><span>{left_id}</span></div>
              <div><p>授权将回归以下账户</p><span>ID:</span><span>{right_id}</span></div>
            </div>
            <button>取消</button>
            <button onclick="window.confirmed++;document.querySelector('#dialog').style.display='none'">确定解除</button>
          </div><script>window.confirmed=0;window.opens=0;</script>
        """)
        return self.page.get_by_text("ID: " + PRODUCT, exact=True)

    def test_split_advertiser_id_confirms_only_recipient_column(self):
        item = self.authorization_page()
        self.assertTrue(target._release_product_authorization(self.page, item, PRODUCT, ADVERTISER))
        self.assertEqual(self.page.evaluate("confirmed"), 1)
        self.assertEqual(self.page.evaluate("opens"), 1)

    def test_matching_existing_dialog_is_resumed_without_opening_again(self):
        item = self.authorization_page(already_open=True)
        self.assertTrue(target._release_product_authorization(self.page, item, PRODUCT, ADVERTISER))
        self.assertEqual(self.page.evaluate("confirmed"), 1)
        self.assertEqual(self.page.evaluate("opens"), 0)

    def test_wrong_recipient_or_shop_never_confirms(self):
        for options in ({"wrong_column": True}, {"wrong_shop": True}):
            with self.subTest(options=options):
                item = self.authorization_page(**options)
                with self.assertRaises(UploadStopped):
                    target._release_product_authorization(self.page, item, PRODUCT, ADVERTISER)
                self.assertEqual(self.page.evaluate("confirmed"), 0)


if __name__ == "__main__":
    unittest.main()
