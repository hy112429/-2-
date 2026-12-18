# -*- coding: utf-8 -*-
"""投稿页购物车标签识别的隔离回归用例，不访问抖音平台。"""

import unittest
from pathlib import Path
from unittest.mock import patch

import browser_cdp
from playwright.sync_api import sync_playwright


class _Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def advance(self, milliseconds):
        self.now += milliseconds / 1000 + 0.01


class _Matches:
    def __init__(self, items):
        self.items = items

    def count(self):
        return len(self.items)

    def nth(self, index):
        return self.items[index]

    @property
    def first(self):
        return self.items[0]


class _Element:
    def __init__(self, page, kind, metadata=None):
        self.page = page
        self.kind = kind
        self.metadata = metadata or {}

    def is_visible(self):
        return True

    def evaluate(self, _script):
        return self.metadata

    def click(self, **_kwargs):
        self.page.clicks.append(self.kind)
        if self.kind == "location":
            self.page.menu_open = True
        elif self.kind == "cart_option":
            self.page.selected_tag = "购物车"
            self.page.menu_open = False


class _CreatorPage:
    def __init__(self, selected_tag="位置", cart_available=True, inputs=()):
        self.selected_tag = selected_tag
        self.cart_available = cart_available
        self.menu_open = False
        self.clicks = []
        self.clock = _Clock()
        self.inputs = [_Element(self, "link_input", metadata) for metadata in inputs]

    def locator(self, selector):
        assert selector.startswith("input:not([type='file'])")
        return _Matches(self.inputs if self.selected_tag == "购物车" else [])

    def get_by_text(self, text, exact=False):
        assert exact is True
        if text == "位置" and self.selected_tag == "位置":
            return _Matches([_Element(self, "location")])
        if text == "购物车" and self.menu_open and self.cart_available:
            return _Matches([_Element(self, "cart_option")])
        if text == "购物车" and self.selected_tag == "购物车":
            return _Matches([_Element(self, "cart_selected")])
        return _Matches([])

    def get_by_role(self, role, name=None, exact=False):
        assert role == "option" and name == "购物车" and exact is True
        return _Matches([_Element(self, "cart_option")] if self.menu_open and self.cart_available else [])

    def wait_for_timeout(self, milliseconds):
        self.clock.advance(milliseconds)


def _input_metadata(value="", *, context="购物车 添加链接", attrs="", same_row_add_link=True):
    return {
        "value": value,
        "context": context,
        "attrs": attrs,
        "sameRowAddLink": same_row_add_link,
    }


class CreatorCartTagTests(unittest.TestCase):
    def _select(self, page):
        with patch.object(browser_cdp.time, "monotonic", page.clock.monotonic):
            return browser_cdp._select_creator_cart_tag(page)

    def test_second_tag_click_stops_with_new_blocker_text_and_no_third_attempt(self):
        page = _CreatorPage(inputs=[_input_metadata()])
        blocked = browser_cdp.PlaywrightTimeoutError("another element intercepts pointer events")
        with (
            patch.object(_Element, "click", side_effect=blocked) as click,
            patch.object(browser_cdp, "_creator_move_off_cart_tag_hint", side_effect=[False, True]) as move,
            patch.object(browser_cdp, "_creator_cart_tag_blocker_text", return_value="新的实际遮挡提示"),
        ):
            with self.assertRaisesRegex(RuntimeError, "新的实际遮挡提示"):
                self._select(page)
        self.assertEqual(click.call_count, 2)
        self.assertEqual(move.call_count, 2)
        self.assertEqual(page.selected_tag, "位置")

    def test_already_selected_cart_accepts_empty_link_field(self):
        page = _CreatorPage(selected_tag="购物车", inputs=[_input_metadata()])

        field = self._select(page)

        self.assertIs(field, page.inputs[0])
        self.assertEqual(page.clicks, [])

    def test_already_selected_cart_accepts_existing_link_field(self):
        page = _CreatorPage(
            selected_tag="购物车",
            inputs=[_input_metadata("https://haohuo.jinritemai.com/views/product/item2?id=123")],
        )

        field = self._select(page)

        self.assertIs(field, page.inputs[0])
        self.assertEqual(page.clicks, [])

    def test_location_dropdown_can_select_cart(self):
        page = _CreatorPage(
            selected_tag="位置",
            inputs=[_input_metadata(attrs="商品链接")],
        )

        field = self._select(page)

        self.assertIs(field, page.inputs[0])
        self.assertEqual(page.clicks, ["location", "cart_option"])

    def test_no_cart_option_stops_without_link_or_publish_action(self):
        page = _CreatorPage(selected_tag="位置", cart_available=False)

        with self.assertRaisesRegex(RuntimeError, "购物车"):
            self._select(page)

        self.assertEqual(page.clicks, ["location"])

    def test_two_equally_plausible_empty_link_fields_stay_ambiguous(self):
        page = _CreatorPage(
            selected_tag="购物车",
            inputs=[_input_metadata(), _input_metadata()],
        )

        with self.assertRaises(RuntimeError):
            self._select(page)

        self.assertEqual(page.clicks, [])

    def test_outer_ancestor_text_without_same_row_action_is_not_a_link_field(self):
        unrelated = _input_metadata(context="购物车 添加链接", same_row_add_link=False)
        actual = _input_metadata(context="购物车 添加链接", same_row_add_link=True)
        page = _CreatorPage(selected_tag="购物车", inputs=[unrelated, actual])

        field = self._select(page)

        self.assertIs(field, page.inputs[1])
        self.assertEqual(page.clicks, [])


class CreatorAddLinkControlDomTests(unittest.TestCase):
    """复现平台当前 DOM：添加链接是与输入框同父的 span，不是 button。"""

    @classmethod
    def setUpClass(cls):
        chrome = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
        if not chrome.is_file():
            raise unittest.SkipTest("本机没有可用于隔离 DOM 测试的 Chrome")
        cls.playwright = sync_playwright().start()
        try:
            cls.browser = cls.playwright.chromium.launch(executable_path=str(chrome), headless=True)
        except Exception:
            cls.playwright.stop()
            raise

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.page = self.browser.new_page()

    def tearDown(self):
        self.page.close()

    def _load(self, extra="", same_row_actions=1):
        actions = "".join(
            '<span class="cart-mybtn-jPFx5X" '
            f'onclick="window.clicked.push(\'same-{index}\')">添加链接</span>'
            for index in range(same_row_actions)
        )
        self.page.set_content(
            "<script>window.clicked=[]</script>"
            '<div class="cart-part-_ykMSd"><div class="input-gOtpFB">'
            '<input placeholder="粘贴商品链接" class="input-inner-JYpXOO" '
            'value="https://haohuo.jinritemai.com/views/product/item2?id=123">'
            + actions + "</div></div>" + extra
        )
        return self.page.locator("input[placeholder='粘贴商品链接']")

    def test_real_span_dom_has_no_button_role_but_control_is_found(self):
        field = self._load()
        self.assertEqual(self.page.get_by_role("button", name="添加链接", exact=True).count(), 0)
        self.assertEqual(self.page.get_by_text("添加链接", exact=True).count(), 1)

        control = browser_cdp._creator_add_link_control(self.page, field)
        control.click()

        self.assertEqual(self.page.evaluate("window.clicked"), ["same-0"])

    def test_unrelated_same_text_elsewhere_does_not_redirect_click(self):
        field = self._load('<span onclick="window.clicked.push(\'outside\')">添加链接</span>')
        self.assertEqual(self.page.get_by_text("添加链接", exact=True).count(), 2)

        control = browser_cdp._creator_add_link_control(self.page, field)
        control.click()

        self.assertEqual(self.page.evaluate("window.clicked"), ["same-0"])

    def test_ambiguous_actions_in_same_link_row_stop_safely(self):
        field = self._load(same_row_actions=2)

        with self.assertRaises(RuntimeError):
            browser_cdp._creator_add_link_control(self.page, field)

        self.assertEqual(self.page.evaluate("window.clicked"), [])



class CreatorCartTagHintDomTests(unittest.TestCase):
    """隔离页面复现挡住添加标签的提示，不访问抖音平台。"""

    @classmethod
    def setUpClass(cls):
        chrome = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
        if not chrome.is_file():
            raise unittest.SkipTest("本机没有可用于隔离 DOM 测试的 Chrome")
        cls.playwright = sync_playwright().start()
        try:
            cls.browser = cls.playwright.chromium.launch(executable_path=str(chrome), headless=True)
        except Exception:
            cls.playwright.stop()
            raise

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.page = self.browser.new_page(viewport={"width": 900, "height": 600})

    def tearDown(self):
        self.page.close()

    def _load(self, hint_html, dismiss_on_move=True):
        hide = "hint.remove()" if dismiss_on_move else ""
        self.page.set_content(
            "<style>body{margin:0} #tag{position:absolute;left:200px;top:200px;width:80px;height:32px}"
            "#hint{position:absolute;left:180px;top:180px;width:220px;height:48px;background:#222;color:#fff;z-index:5}"
            "</style>"
            "<button id='tag' onclick=\"window.tagClicks++;document.getElementById('cart').hidden=false\">位置</button>"
            "<button id='cover' onclick=\"window.coverClicks=(window.coverClicks||0)+1\">设置封面</button>"
            "<button id='cart' hidden onclick=\"document.getElementById('link').hidden=false\">购物车</button>"
            "<div id='link' hidden><input placeholder='商品链接'><span>添加链接</span></div>"
            + hint_html
            + "<script>window.coverClicks=0;window.hintClicks=[];window.tagClicks=0;"
            "document.addEventListener('mousemove', (event) => {"
            "  if (event.clientX <= 2 && event.clientY <= 2) {"
            f"    const hint = document.getElementById('hint'); if (hint) {{ {hide} }}"
            "  }"
            "});</script>"
        )
        return self.page.locator("#tag")

    def test_cocreate_hint_still_moves_mouse_away(self):
        target = self._load('<div id="hint" class="semi-portal">邀请多人共同完成作品</div>')
        moved = browser_cdp._creator_move_off_cart_tag_hint(self.page, target)
        self.assertTrue(moved)
        self.assertEqual(self.page.locator("#hint").count(), 0)
        self.assertEqual(self.page.evaluate("window.coverClicks"), 0)

    def test_cocreate_hint_that_stays_blocked_keeps_its_stop_reason(self):
        target = self._load(
            '<div id="hint" role="tooltip">邀请多人共同完成作品</div>', dismiss_on_move=False,
        )
        with self.assertRaisesRegex(RuntimeError, "仍被共创提示遮挡：邀请多人共同完成作品"):
            browser_cdp._creator_move_off_cart_tag_hint(self.page, target)

    def test_smart_cover_hint_leaves_without_clicking_cover(self):
        target = self._load('<div id="hint" class="semi-portal">智能封面已上线，快来体验吧</div>')
        moved = browser_cdp._creator_move_off_cart_tag_hint(self.page, target)
        self.assertTrue(moved)
        self.assertEqual(self.page.locator("#hint").count(), 0)
        self.assertEqual(self.page.evaluate("window.coverClicks"), 0)

    def test_smart_cover_hint_uses_its_own_unique_close(self):
        target = self._load(
            '<div class="semi-portal"><div id="hint" role="tooltip">智能封面已上线，快来体验吧'
            '<button aria-label="关闭" onclick="window.hintClicks.push(\'close\'); this.parentElement.remove()">×</button>'
            '</div><div id="other" role="tooltip">其他浮层'
            '<button aria-label="关闭" onclick="window.hintClicks.push(\'other\')">×</button></div></div>',
            dismiss_on_move=False,
        )
        moved = browser_cdp._creator_move_off_cart_tag_hint(self.page, target)
        self.assertTrue(moved)
        self.assertEqual(self.page.evaluate("window.hintClicks"), ["close"])
        self.assertEqual(self.page.evaluate("window.coverClicks"), 0)
        self.assertTrue(self.page.locator("#other").is_visible())

    def test_shared_container_without_an_owned_close_preserves_the_other_hint(self):
        for smart in (
            '<div id="hint" role="tooltip">智能封面已上线，快来体验吧</div>',
            '<div id="hint">智能封面已上线，快来体验吧</div>',
        ):
            with self.subTest(smart=smart):
                target = self._load(
                    '<div class="semi-portal">' + smart +
                    '<div id="other" role="tooltip">其他浮层'
                    '<button aria-label="关闭" onclick="window.hintClicks.push(\'other\')">×</button></div></div>',
                    dismiss_on_move=False,
                )
                with self.assertRaisesRegex(RuntimeError, "智能封面已上线，快来体验吧"):
                    browser_cdp._creator_move_off_cart_tag_hint(self.page, target)
                self.assertEqual(self.page.evaluate("window.hintClicks"), [])
                self.assertTrue(self.page.locator("#other").is_visible())

    def test_smart_cover_copy_inside_a_shared_portal_is_not_the_actual_blocker(self):
        target = self._load(
            '<div class="semi-portal"><div>智能封面已上线，快来体验吧</div>'
            '<div id="hint">实际挡住标签的浮层</div></div>'
        )
        self.assertFalse(browser_cdp._creator_move_off_cart_tag_hint(self.page, target))
        self.assertEqual(browser_cdp._creator_cart_tag_blocker_text(target), "实际挡住标签的浮层")
        self.assertTrue(target.is_visible())
        self.assertTrue(self.page.locator("#hint").is_visible())

    def test_ambiguous_or_cover_action_buttons_are_not_clicked(self):
        for buttons in (
            '<button aria-label="关闭">×</button><button aria-label="关闭">×</button>',
            '<button aria-label="关闭" onclick="window.coverClicks++">设置封面</button>',
            '<button aria-label="关闭" title="选择封面" onclick="window.coverClicks++">×</button>',
            '<div role="tooltip" style="position:fixed;left:450px">嵌套的其他提示'
            '<button aria-label="关闭" onclick="window.hintClicks.push(\'other\')">×</button></div>',
        ):
            with self.subTest(buttons=buttons):
                target = self._load(
                    '<div id="hint" class="semi-popover">智能封面已上线，快来体验吧' + buttons + '</div>',
                    dismiss_on_move=False,
                )
                with self.assertRaisesRegex(RuntimeError, "智能封面已上线，快来体验吧"):
                    browser_cdp._creator_move_off_cart_tag_hint(self.page, target)
                self.assertTrue(self.page.locator("#hint").is_visible())
                self.assertEqual(self.page.evaluate("window.hintClicks"), [])
                self.assertEqual(self.page.evaluate("window.coverClicks"), 0)

    def test_replaced_close_node_is_not_clicked(self):
        target = self._load(
            '<div id="hint" role="tooltip">智能封面已上线，快来体验吧'
            '<button aria-label="关闭" onclick="window.hintClicks.push(\'close\')">×</button></div>',
            dismiss_on_move=False,
        )
        evaluate = target.evaluate

        def redraw(script, arg=None):
            if arg and arg.get("mode") == "recheck":
                self.page.locator("#hint button").evaluate("button => button.replaceWith(button.cloneNode(true))")
            return evaluate(script, arg)

        with patch.object(target, "evaluate", side_effect=redraw):
            with self.assertRaisesRegex(RuntimeError, "智能封面已上线，快来体验吧"):
                browser_cdp._creator_move_off_cart_tag_hint(self.page, target)
        self.assertEqual(self.page.evaluate("window.hintClicks"), [])

    def test_replacement_blocker_after_safe_close_reports_actual_text_and_stops(self):
        self._load(
            '<div id="hint" role="tooltip">智能封面已上线，快来体验吧'
            '<button aria-label="关闭" onclick="window.hintClicks.push(\'close\'); '
            'this.parentElement.textContent=\'新的实际浮层\'">×</button></div>',
            dismiss_on_move=False,
        )
        with self.assertRaisesRegex(RuntimeError, "新的实际浮层"):
            browser_cdp._select_creator_cart_tag(self.page)
        self.assertEqual(self.page.evaluate("window.hintClicks"), ["close"])
        self.assertEqual(self.page.evaluate("window.tagClicks"), 0)

    def test_hover_dismissal_clicks_add_tag_once_and_never_changes_cover(self):
        self._load(
            '<div id="hint" role="tooltip">智能封面已上线，快来体验吧'
            '<button aria-label="关闭" onclick="window.hintClicks.push(\'close\')">×</button>'
            '<button onclick="window.coverClicks++">更换封面</button></div>'
        )
        field = browser_cdp._select_creator_cart_tag(self.page)
        self.assertEqual(field.get_attribute("placeholder"), "商品链接")
        self.assertEqual(self.page.evaluate("window.tagClicks"), 1)
        self.assertEqual(self.page.evaluate("window.hintClicks"), [])
        self.assertEqual(self.page.evaluate("window.coverClicks"), 0)

    def test_smart_cover_hint_without_safe_close_stops_with_actual_text(self):
        target = self._load(
            '<div id="hint" class="semi-portal">智能封面已上线，快来体验吧</div>',
            dismiss_on_move=False,
        )
        with self.assertRaisesRegex(RuntimeError, "智能封面已上线，快来体验吧"):
            browser_cdp._creator_move_off_cart_tag_hint(self.page, target)
        self.assertEqual(self.page.locator("#hint").count(), 1)
        self.assertEqual(self.page.evaluate("window.coverClicks"), 0)

    def test_unrelated_overlay_is_not_clicked(self):
        target = self._load(
            '<div id="hint" class="semi-portal" onclick="window.hintClicks.push(\'hint\')">其他提示</div>',
            dismiss_on_move=False,
        )
        moved = browser_cdp._creator_move_off_cart_tag_hint(self.page, target)
        self.assertFalse(moved)
        self.assertEqual(self.page.evaluate("window.hintClicks"), [])
        self.assertEqual(browser_cdp._creator_cart_tag_blocker_text(target), "其他提示")


if __name__ == "__main__":
    unittest.main()
