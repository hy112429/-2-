# -*- coding: utf-8 -*-
"""在账号专属千川 Chrome 中创建商品全域投放计划。页面不确定时停止。"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import expect, sync_playwright, TimeoutError as PlaywrightTimeoutError

from qianchuan_plan import (
    COST_MODE, SCALE_MODE, SMART_SOURCE, UPLOAD_SOURCES, _account_target_snapshot,
    _job_parameters, _profile, _schedule_problem, _settings, _validate_plan_target_snapshot,
    duplicate_material_ids, plan_materials, plan_release_wait,
)
from qianchuan_browser import (
    PLAN_CREATE_PATH, PLAN_LIST_PATH, UploadStopped,
    _claim_task_page, _finish_task_page, _load_task_page, _one_visible, _visible_count,
    check_qianchuan_task_page, has_active_advertiser,
    is_managed_qianchuan_profile, is_qianchuan_page, read_verified_port, require_confirmed_qianchuan_workbench,
)

CREATE_PATH = PLAN_CREATE_PATH


def plan_id_in_list_text(body: str, plan_name: str, budget: int,
                         delivery_mode: str = "控成本投放") -> str:
    """只接受列表里唯一的同名计划，并核对投放方式和日预算。"""
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    matches = [index for index, line in enumerate(lines) if line == plan_name]
    if len(matches) != 1:
        return ""
    index = matches[0]
    segment = lines[index:index + 18]
    id_pattern = r"ID[：:]\s*(\d{8,20})"
    next_plan_id = next((offset for offset, line in enumerate(segment[2:], 2)
                         if re.fullmatch(id_pattern, line)), len(segment) + 1)
    segment = segment[:next_plan_id - 1]
    if len(segment) < 12:
        return ""
    found = re.fullmatch(id_pattern, segment[1])
    if not found or delivery_mode not in segment:
        return ""
    if not any(re.fullmatch(r"每日预算|投放日预算|日预算", label) and re.fullmatch(rf"{budget}\s*元", value)
               for label, value in zip(segment, segment[1:])):
        return ""
    return found.group(1)


def verify_created_plan(context, job: dict, budget: int, workbench=None, *, delivery_mode: str = COST_MODE,
                        allow_missing: bool = False) -> str:
    """只读回查当前广告主的唯一计划。"""
    advertiser = str(job["advertiser_id"])
    list_page = _claim_task_page(context, advertiser, PLAN_LIST_PATH, reuse=False)
    try:
        _load_task_page(list_page, advertiser, PLAN_LIST_PATH, workbench)
        name = str(job["plan_name"])
        try:
            list_page.get_by_text(name, exact=True).first.wait_for(state="visible", timeout=20_000)
        except PlaywrightTimeoutError:
            if not allow_missing:
                raise
        check_qianchuan_task_page(list_page, advertiser, workbench)
        if urlparse(list_page.url).path != PLAN_LIST_PATH:
            raise ValueError("未进入目标广告主的计划列表")
        body = list_page.locator("body").inner_text()
        receipt = plan_id_in_list_text(body, name, budget, delivery_mode)
        if allow_missing and not receipt:
            if name in {line.strip() for line in body.splitlines()}:
                raise ValueError("列表出现同名计划，无法唯一核对计划 ID、投放方式及日预算")
            if not re.search(r"^ID[：:]\s*\d{8,20}\s*$|^暂无数据\s*$", body, re.M):
                raise ValueError("千川计划列表还未读到有效内容，请稍后核查")
        return receipt
    finally:
        _finish_task_page(list_page, advertiser, PLAN_LIST_PATH, reuse=False, submitted=False)


def one(locator, label: str):
    visible = [locator.nth(i) for i in range(locator.count()) if locator.nth(i).is_visible()]
    if len(visible) != 1:
        raise UploadStopped(f"{label}匹配到 {len(visible)} 个可见控件", stage="locate")
    return visible[0]


def _wait_product_control(page, locator, label: str, timeout: int = 5_000):
    """列表重绘时重新读取同一定位器；多个匹配仍立即停止。"""
    deadline = time.monotonic() + timeout / 1000
    while True:
        visible = [locator.nth(i) for i in range(locator.count()) if locator.nth(i).is_visible()]
        if len(visible) == 1:
            return visible[0]
        if len(visible) > 1 or time.monotonic() >= deadline:
            raise UploadStopped(f"{label}匹配到 {len(visible)} 个可见控件", stage="locate")
        page.wait_for_timeout(100)


def _maximize_product_window(page):
    session = page.context.new_cdp_session(page)
    try:
        window = session.send("Browser.getWindowForTarget")
        session.send("Browser.setWindowBounds", {
            "windowId": window["windowId"], "bounds": {"windowState": "maximized"},
        })
    finally:
        session.detach()


def _ensure_product_viewport(page):
    """千川商品抽屉在窄窗口中会将左侧复选框裁出视口。"""
    if page.evaluate("() => innerWidth") >= 1280:
        return
    original_url = page.url
    try:
        _maximize_product_window(page)
        deadline = time.monotonic() + 3
        while page.url == original_url and time.monotonic() < deadline:
            if page.evaluate("() => innerWidth") >= 1280:
                return
            page.wait_for_timeout(100)
    except Exception as error:
        raise UploadStopped("商品选择窗口过窄，未能展开原窗口，请最大化千川浏览器后重试",
                            stage="product", manual=True) from error
    raise UploadStopped("商品选择窗口仍过窄或页面已变化，未执行商品勾选",
                        stage="product", manual=True)


def exact(page, label: str):
    controls = page.get_by_role("button", name=label, exact=True)
    try:
        controls.first.wait_for(state="visible", timeout=5_000)
        return one(controls, label)
    except PlaywrightTimeoutError:
        content = page.get_by_text(label, exact=True)
        content.first.wait_for(state="visible", timeout=8_000)
        return one(content, label)


def form_job(db_path: Path, job_id: int, *, single_product: bool = False, dry_run: bool = False):
    uri = db_path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=15)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        job = db.execute("SELECT * FROM qianchuan_plan_jobs WHERE id=?", (job_id,)).fetchone()
        if not job or (job["status"] != "submitting" and not (dry_run and job["status"] == "ready")):
            raise UploadStopped("本机计划任务未取得执行锁", stage="input")
        account_id, qc_id, product_id = int(job["account_id"]), int(job["qianchuan_account_id"]), str(job["product_id"])
        principal, advertiser = _validate_plan_target_snapshot(db, job)
        if _account_target_snapshot(db, account_id, qc_id, advertiser) != (principal, advertiser):
            raise UploadStopped("投放主体绑定已变化，请重新核对", stage="target_snapshot")
        if not dry_run:
            wait = plan_release_wait(db, job, single_product=single_product)
            if wait:
                raise UploadStopped(wait, stage="plan_release")
            if job["schedule_state"] == "scheduled":
                problem = _schedule_problem(db, job)
                if problem:
                    raise UploadStopped(problem, stage="settings")
        live = _settings(db, qc_id)
        automatic = str(job["creation_source"] or "auto") != "manual"
        if int(job["daily_budget_yuan"] or 0) < 50 or (automatic and not live["enabled"]):
            raise UploadStopped("千川账户未启用自动计划，或未配置至少 50 元日预算", stage="input")
        rows = db.execute("""SELECT DISTINCT remote_material_id,material_name
            FROM qianchuan_upload_jobs WHERE account_id=? AND qianchuan_account_id=?
            AND product_id=? AND principal_account_id=? AND advertiser_id=?
            AND status='succeeded' AND remote_material_id<>''""",
            (account_id, qc_id, product_id, principal, advertiser)).fetchall()
        requested = json.loads(job["material_ids_json"])
        settings = _job_parameters(job, live)
        if automatic and not dry_run and _profile(live) != _profile(settings):
            raise UploadStopped("自动投放配置已变化，请重新确认", stage="settings")
        if (settings["daily_budget_yuan"] != int(job["daily_budget_yuan"])
                or settings["roi_target"] != float(job["roi_target"])):
            raise UploadStopped("千川计划任务快照与已锁定参数不一致", stage="input")
        if not dry_run and settings["video_source"] in UPLOAD_SOURCES:
            if duplicate_material_ids(db, account_id, qc_id, product_id):
                raise UploadStopped("目标广告主存在重复远端素材 ID，请先核对归属", stage="material_review")
            approved, reason, _ = plan_materials(
                db, account_id, qc_id, product_id, settings)
            if not requested or not set(requested).issubset(approved):
                raise UploadStopped(reason or "部分素材的审核或商品归属已变化，请重新核对", stage="material_review")
            names = {str(row["remote_material_id"]): str(row["material_name"]) for row in rows}
            if not set(requested).issubset(names):
                raise UploadStopped("已确认素材在任务锁定后发生变化", stage="material_review")
            materials = [(material_id, names[material_id]) for material_id in requested]
        else:
            requested_ids = set(requested)
            materials = [(str(row["remote_material_id"]), str(row["material_name"]))
                         for row in rows if str(row["remote_material_id"]) in requested_ids]
        return dict(job), settings, materials


def check_account(page, advertiser_id: str):
    parsed = urlparse(page.url)
    if not is_qianchuan_page(page.url):
        raise UploadStopped("当前浏览器不在千川工作台", stage="account", manual=True)
    declared = parse_qs(parsed.query).get("aavid", [])
    if declared and declared != [advertiser_id]:
        raise UploadStopped("当前页面广告主与计划任务不一致", stage="account", manual=True)
    body = page.locator("body").inner_text(timeout=10_000)
    if re.search("请登录|立即登录|人机验证|滑动验证|安全验证|无访问权限", body):
        raise UploadStopped("千川页面需要登录、验证或账户权限", stage="account", manual=True)
    if not has_active_advertiser(page, advertiser_id):
        raise UploadStopped(f"千川工作台未确认当前广告主为 {advertiser_id}", stage="account", manual=True)


def check_global_delivery(page):
    """确认当前创建页属于视频中展示的“商品全域投放”入口。"""
    try:
        page.get_by_text(re.compile(r"商品全域投放|全域投放")).first.wait_for(
            state="visible", timeout=10_000)
    except PlaywrightTimeoutError as error:
        raise UploadStopped("当前页面不是商品全域投放创建页", stage="navigate") from error
    body = page.locator("body").inner_text(timeout=10_000)
    if not re.search(r"商品全域投放|全域投放", body):
        raise UploadStopped("当前页面不是商品全域投放创建页", stage="navigate")


def _skip_product_drawer_guide(page, *, already_skipped: bool = False) -> bool:
    guide = _one_visible(page.get_by_text(re.compile(r"联盟合作.*商品\s*抽屉.*双佣金", re.DOTALL)))
    if guide is None:
        return False
    if already_skipped:
        raise UploadStopped("千川联盟合作引导跳过后再次出现，请核查页面", stage="product", manual=True)
    panel = guide.locator(
        "xpath=ancestor-or-self::*[not(self::body or self::html)"
        " and .//*[normalize-space(.)='跳过'] and .//*[normalize-space(.)='下一步']][1]"
    )
    one(panel.get_by_text("下一步", exact=True), "联盟合作引导的下一步按钮")
    skip = one(panel.get_by_text("跳过", exact=True), "联盟合作引导的跳过按钮")
    try:
        skip.click(timeout=3_000)
        guide.wait_for(state="hidden", timeout=4_000)
    except PlaywrightTimeoutError as error:
        raise UploadStopped("未能确认千川联盟合作引导已关闭，请核查页面", stage="product", manual=True) from error
    return True


def _clear_undelivered_product_filter(page) -> bool:
    label_text = "只看未投放商品"
    checkbox = _one_visible(page.get_by_role("checkbox", name=label_text, exact=True))
    label = _one_visible(page.get_by_text(label_text, exact=True))
    if checkbox is None:
        if label is None:
            return False
        container = label.locator(
            "xpath=ancestor-or-self::*[self::label or "
            "contains(concat(' ',normalize-space(@class),' '),' ovui-checkbox ')][1]"
        )
        checkbox = container.locator('input[type="checkbox"], [role="checkbox"]')
        if checkbox.count() != 1:
            return False
    if not checkbox.is_checked(timeout=3_000):
        return False
    try:
        (label if label is not None else checkbox).click(timeout=4_000)
        expect(checkbox).not_to_be_checked(timeout=4_000)
    except (PlaywrightTimeoutError, AssertionError) as error:
        raise UploadStopped("未能确认「只看未投放商品」已取消", stage="product", manual=True) from error
    return True


def _check_existing_product_plan(item, product_id: str) -> None:
    message_prefix = "当前商品在该抖音号下已存在"
    area = item.locator(
        "xpath=ancestor::*[not(self::body or self::html) and "
        f".//*[contains(normalize-space(.),'{message_prefix}')]][1]"
    )
    product_ids = area.get_by_text(re.compile(r"^ID[:：]\s*\d{8,20}\s*$"))
    if _visible_count(product_ids) != 1:
        return
    notice = area.get_by_text(re.compile(rf"{message_prefix}\s*全域推商品[^。\n]{{0,30}}?计划"))
    if _visible_count(notice):
        raise UploadStopped(
            f"商品 {product_id} 在当前抖音号已有千川全域计划，请核对原计划归属和计划 ID",
            stage="product_existing_plan", manual=True,
        )


PRODUCT_AUTHORIZATION_CONFLICT = "所选抖音号已授权给其他账户"


def _product_authorization_area(item):
    area = item.locator(
        "xpath=ancestor::*[not(self::body or self::html) and "
        f".//*[contains(normalize-space(.),'{PRODUCT_AUTHORIZATION_CONFLICT}')]][1]"
    )
    product_ids = area.get_by_text(re.compile(r"^ID[:：]\s*\d{8,20}\s*$"))
    return area if _visible_count(product_ids) == 1 else None


def _release_product_authorization(page, item, product_id: str, advertiser: str) -> bool:
    area = _product_authorization_area(item)
    if area is None:
        return False
    notice = _one_visible(area.get_by_text(PRODUCT_AUTHORIZATION_CONFLICT, exact=False))
    if notice is None:
        return False
    if not advertiser:
        raise UploadStopped(f"商品 {product_id} 存在投放授权冲突，无法核对授权调整目标", stage="product_authorization", manual=True)

    title = page.get_by_text(re.compile(r"^确定解除授权吗[？?]?$"), exact=False)
    reason = notice.inner_text()
    shop = re.search(r"商品所属店铺\s*[:：]\s*([^）)\n]+)", reason)
    if not _visible_count(title):
        _wait_product_control(page, area.get_by_text("点此解除", exact=True),
                              "目标商品的解除授权入口").click(timeout=4_000)
    title = _wait_product_control(page, title, "解除授权弹窗")
    dialog = title.locator(
        "xpath=ancestor::*[not(self::body or self::html) and "
        ".//*[normalize-space(.)='确定解除'] and .//*[normalize-space(.)='取消']][1]"
    )
    recipient = _wait_product_control(page, dialog.get_by_text("授权将回归以下账户", exact=True), "授权接收方栏目")
    revoked = _wait_product_control(page, dialog.get_by_text("以下账户权限将被解除", exact=True), "原授权账户栏目")
    # 平台可能将“ID:”前缀和数字拆成不同节点；数字仍须完整匹配且位于接收方栏。
    account = _wait_product_control(page, dialog.get_by_text(
        re.compile(rf"(?<!\d){re.escape(advertiser)}(?!\d)")), "当前广告主 ID")
    recipient_box, revoked_box, account_box = (element.bounding_box() for element in (recipient, revoked, account))
    if (not recipient_box or not revoked_box or not account_box
            or recipient_box["x"] <= revoked_box["x"]
            or account_box["x"] + account_box["width"] / 2 <= (recipient_box["x"] + revoked_box["x"]) / 2
            or account_box["y"] <= recipient_box["y"]
            or (shop and not _visible_count(dialog.get_by_text(shop.group(1).strip(), exact=False)))):
        raise UploadStopped("解除授权弹窗的接收账户或商品店铺无法核对", stage="product_authorization", manual=True)

    confirm = _wait_product_control(page, dialog.get_by_text("确定解除", exact=True), "解除授权确认按钮")
    try:
        confirm.click(timeout=4_000)
        title.wait_for(state="hidden", timeout=8_000)
    except PlaywrightTimeoutError as error:
        raise UploadStopped(f"商品 {product_id} 的解除授权结果待核查，请在千川确认后重试", stage="product_authorization", manual=True) from error
    return True


def select_product(page, product_id: str, *, advertiser: str = "", dry_run: bool = False):
    _ensure_product_viewport(page)
    exact(page, "添加商品").click(timeout=8_000)
    guide_skipped = _skip_product_drawer_guide(page)
    filter_cleared = False
    search_fields = page.locator('input[placeholder*="商品名称/ID"]')
    marker = page.get_by_text(re.compile(rf"ID[:：]\s*{re.escape(product_id)}(?!\d)"))
    for _ in range(3):
        searched = False
        try:
            search_fields.first.wait_for(state="visible", timeout=8_000)
            search = _wait_product_control(page, search_fields, "商品搜索框")
            search.fill(product_id)
            search.press("Enter")
            searched = True
            marker.first.wait_for(state="visible", timeout=15_000)
        except PlaywrightTimeoutError:
            if _skip_product_drawer_guide(page, already_skipped=guide_skipped):
                guide_skipped = True
                continue
            if searched and not filter_cleared and _clear_undelivered_product_filter(page):
                filter_cleared = True
                continue
            raise
        else:
            if not _skip_product_drawer_guide(page, already_skipped=guide_skipped):
                break
            guide_skipped = True
    item = _wait_product_control(page, marker, "商品 ID")
    _check_existing_product_plan(item, product_id)
    if dry_run:
        area = _product_authorization_area(item)
        if area is not None:
            raise UploadStopped("目标商品存在投放授权冲突，请在千川核对", stage="product_authorization", manual=True)
        if not nearest_checkbox(item, "商品选择框").is_enabled():
            raise UploadStopped("目标商品当前不可选", stage="product")
        return
    if _release_product_authorization(page, item, product_id, advertiser):
        try:
            search = _wait_product_control(page, search_fields, "解除授权后的商品搜索框")
            search.fill("")
            search.fill(product_id)
            search.press("Enter")
            marker.first.wait_for(state="visible", timeout=15_000)
            item = _wait_product_control(page, marker, "解除授权后的商品 ID")
            _check_existing_product_plan(item, product_id)
            expect(nearest_checkbox(item, "解除授权后的商品选择框")).to_be_enabled(timeout=8_000)
            area = _product_authorization_area(item)
            if area is not None:
                expect(area.get_by_text(PRODUCT_AUTHORIZATION_CONFLICT, exact=False)).to_be_hidden(timeout=3_000)
        except (PlaywrightTimeoutError, AssertionError) as error:
            raise UploadStopped(f"商品 {product_id} 解除授权后仍未回读到可选状态，请在千川核查", stage="product_authorization", manual=True) from error
    checkbox = nearest_checkbox(item, "商品选择框")
    _ensure_product_viewport(page)
    select_checkbox(checkbox, "商品选择框")
    if not page.get_by_text(re.compile(r"已选\s*1/30")).count():
        raise UploadStopped("平台未确认已选择一个商品", stage="product")
    exact(page, "确定").click(timeout=8_000)
    if not page.get_by_text(product_id).count():
        raise UploadStopped("商品选择后未回显目标 ID", stage="product")


def fill_budget(page, budget: int):
    label = one(page.get_by_text("投放日预算", exact=True), "日预算标签")
    section = label.locator("xpath=ancestor::*[.//input][1]")
    field = one(section.locator("input"), "日预算输入框")
    if field.input_value() != str(budget):
        field.fill(str(budget))
        field.press("Tab")
    if field.input_value() != str(budget):
        raise UploadStopped("平台日预算回显与账户配置不一致", stage="budget")


def fill_roi_target(page, roi_target: float):
    label = one(page.get_by_text("净成交ROI目标", exact=True), "净成交 ROI 目标标签")
    section = label.locator("xpath=ancestor::*[.//input][1]")
    field = one(section.locator("input"), "净成交 ROI 目标输入框")
    expected = f"{roi_target:.2f}".rstrip("0").rstrip(".")
    field.fill(expected)
    field.press("Tab")
    try:
        matched = abs(float(field.input_value()) - roi_target) < 0.005
    except (TypeError, ValueError):
        matched = False
    if not matched:
        raise UploadStopped("平台净成交 ROI 目标回显与本机计算值不一致", stage="roi")


def select_radio(page, label: str | re.Pattern):
    option = one(page.locator(".ovui-radio-item").filter(has_text=label), label)
    if "ovui-radio-item--checked" not in (option.get_attribute("class") or "").split():
        option.click(timeout=8_000)
    if "ovui-radio-item--checked" not in (option.get_attribute("class") or "").split():
        raise UploadStopped(f"{label} 没有被平台选中", stage="settings")


def set_switch(page, label: str, desired: bool):
    heading = one(page.get_by_text(label, exact=True), label)
    area = heading.locator("xpath=ancestor::*[.//*[contains(@class,'ovui-switch')]][1]")
    switch = one(area.locator(".ovui-switch"), label + "开关")
    current = "ovui-switch--checked" in (switch.get_attribute("class") or "").split()
    if current != desired:
        if "ovui-switch--disabled" in (switch.get_attribute("class") or "").split():
            raise UploadStopped(label + "在千川页面不可修改", stage="settings")
        switch.click()
    if ("ovui-switch--checked" in (switch.get_attribute("class") or "").split()) != desired:
        raise UploadStopped(label + "状态无法确认", stage="settings")


def set_delivery_dates(page, start_date: str, end_date: str):
    select_radio(page, "设置开始和结束日期")
    heading = one(page.get_by_text("投放时间", exact=True), "投放时间")
    group = heading.locator("xpath=ancestor::*[.//*[normalize-space(text())='设置开始和结束日期']][1]")
    fields = group.locator("input:not([type=hidden]):visible")
    try:
        expect(fields).to_have_count(2, timeout=4_000)
        for index, day in enumerate((start_date, end_date)):
            field = fields.nth(index)
            filled_value = day.replace("-", "/") if "/" in (field.get_attribute("placeholder") or "") else day
            if field.input_value() != filled_value:
                field.fill(filled_value, timeout=5_000)
                field.press("Tab")
        for index, day in enumerate((start_date, end_date)):
            year, month, number = day.split("-")
            value_pattern = re.compile(rf"^{year}[-/]{month}[-/]{number}$")
            expect(fields.nth(index)).to_have_value(value_pattern, timeout=4_000)
    except (PlaywrightTimeoutError, AssertionError) as error:
        raise UploadStopped("未能确认千川投放起止日期，已停在提交前", stage="delivery_dates", manual=True) from error


def set_custom_materials(page, enabled: bool):
    smart_heading = page.get_by_text("智能优选素材", exact=True)
    smart_heading.first.wait_for(state="visible", timeout=10_000)
    one(smart_heading, "智能优选素材")
    custom_heading = page.get_by_text("自选投放素材", exact=True)
    custom_heading.first.wait_for(state="visible", timeout=10_000)
    heading = one(custom_heading, "自选投放素材")
    scope = heading.locator("xpath=ancestor::*[.//input[@type='checkbox'] or .//*[@role='checkbox']][1]")
    checkbox = scope.locator('input[type="checkbox"], [role="checkbox"]')
    product_picker = page.get_by_text("选择要添加素材的商品", exact=True)
    if checkbox.count() == 1:
        if checkbox.is_checked() != enabled:
            heading.click(timeout=8_000)
        expect(checkbox).to_be_checked(checked=enabled, timeout=4_000)
    elif product_picker.first.is_visible() != enabled:
        heading.click(timeout=8_000)
    product_picker.first.wait_for(state="visible" if enabled else "hidden", timeout=6_000)


def nearest_checkbox(item, label: str):
    for depth in range(1, 7):
        row = item.locator(f"xpath=ancestor::*[{depth}]")
        choices = row.locator('input[type="checkbox"]')
        if choices.count() == 1:
            return one(choices, label)
    raise UploadStopped(f"{label}无法唯一定位", stage="locate")


def select_checkbox(checkbox, label: str):
    if checkbox.is_checked():
        return
    visual = checkbox.locator("xpath=ancestor::label[1]")
    if visual.count() == 1:
        visual.click(timeout=8_000)
    else:
        checkbox.check(timeout=8_000)
    if not checkbox.is_checked():
        raise UploadStopped(label + "选中状态未回显", stage="locate")


def select_material_product(page, product_id: str):
    picker = one(page.locator(".ovui-select").filter(has_text="选择商品："), "素材所属商品选择框")
    picker.click(timeout=8_000)
    one(page.get_by_text("ID:" + product_id, exact=True), "素材所属商品 ID").click(timeout=8_000)
    if page.get_by_text("请先选择要添加创意的商品", exact=True).count():
        raise UploadStopped("素材所属商品尚未选中", stage="video")


def video_drawer(page, source: str, search_term: str, remote_id: str,
                 required_count: int, allow_missing: bool = False) -> bool:
    exact(page, "添加视频").click(timeout=8_000)
    tab = page.get_by_text("我的视频", exact=True)
    tab.first.wait_for(state="visible", timeout=10_000)
    one(tab, "我的视频页签")
    page.get_by_text("来源", exact=False).first.wait_for(state="visible", timeout=10_000)
    one(page.locator(".ovui-select").filter(has_text="来源："), "素材来源筛选").click(timeout=8_000)
    category = "本地上传" if source == "uploaded" else "抖音号主页素材"
    choice = page.get_by_text(category, exact=True)
    choice.first.wait_for(state="visible", timeout=8_000)
    one(choice, "素材来源").click(timeout=8_000)
    term = search_term.strip()
    if not term:
        raise UploadStopped("视频缺少可核对的名称", stage="video")
    if source == "uploaded":
        page.locator('input[placeholder*="视频名称/ID搜索"]').first.wait_for(state="visible", timeout=10_000)
        search = one(page.locator('input[placeholder*="视频名称/ID搜索"]'), "已上传素材搜索框")
        search.fill(remote_id)
        search.press("Enter")
        candidates = page.get_by_text(term, exact=True)
    else:
        # 主页视频搜索框仅接受分享链接；本地只有作品标题，必须在可见列表中唯一匹配。
        candidates = page.get_by_text(term[:16], exact=False)
    try:
        candidates.first.wait_for(state="visible", timeout=6_000)
    except PlaywrightTimeoutError as error:
        if source == "uploaded":
            # 平台搜索有时按文件名建索引，有时按素材 ID 建索引；两者都要核对。
            search.fill(term)
            search.press("Enter")
            try:
                candidates.first.wait_for(state="visible", timeout=6_000)
            except PlaywrightTimeoutError:
                if allow_missing:
                    buttons = page.get_by_role("button", name="取消", exact=True)
                    visible = [buttons.nth(i) for i in range(buttons.count()) if buttons.nth(i).is_visible()]
                    if not visible:
                        raise UploadStopped("素材选择弹窗无法安全关闭", stage="video")
                    cancel = visible[-1]
                    cancel.click(timeout=8_000)
                    search.wait_for(state="hidden", timeout=8_000)
                    return False
                raise UploadStopped("千川计划页未找到匹配的已上传视频，请核对平台选材资格", stage="video") from error
        body = page.locator("body").inner_text(timeout=5_000)
        if source != "uploaded" and ("未获得视频授权" in body or "暂无可选视频" in body):
            raise UploadStopped("千川计划页无可选素材：请核查视频库授权、素材投放资格和所属广告主", stage="video", manual=True) from error
        if source != "uploaded":
            raise UploadStopped("千川计划页未找到匹配的视频，请核对作品标题", stage="video") from error
    item = one(candidates, "视频名称")
    card = one(item.locator("xpath=ancestor::*[contains(@class,'oc-create-material-card-wrapper')][1]"), "视频卡片")
    if source == "uploaded" and card.get_attribute("title") != term:
        raise UploadStopped("平台素材名称与本机文件名不一致", stage="video")
    card.click(timeout=8_000)
    # 每次重新打开选择框只勾选当前视频；分母会随计划中已添加的视频减少。
    page.get_by_text(re.compile(r"已选择\s*1/\d+")).first.wait_for(state="visible", timeout=5_000)
    confirm = exact(page, "确定")
    if not confirm.is_enabled():
        raise UploadStopped("平台未接受视频卡片选择", stage="video")
    confirm.click(timeout=8_000)
    # 发布前还会核对页面选择数量；本次必须严格增加，避免重复点击同一视频。
    count_text = page.get_by_text(re.compile(r"视频\s*\(\s*\d+\s*\)"))
    numbers = [int(match.group(1)) for match in
               (re.search(r"视频\s*\(\s*(\d+)\s*\)", count_text.nth(i).inner_text())
                for i in range(count_text.count())) if match]
    if required_count not in numbers:
        raise UploadStopped(f"平台视频数量未达到 {required_count} 条", stage="video")
    return True


def video_drawer_batch(page, materials: list[tuple[str, str]],
                       selected_before: int, allow_missing: bool = False) -> tuple[list[str], list[str]]:
    """在同一个选材窗口内选择多条已上传素材。

    千川计划页的“我的视频”窗口支持多选。逐条打开窗口会重复等待列表、
    搜索框和确认按钮，上传后素材较多时耗时明显；这里保持每条素材的
    ID、文件名和卡片标题核对，只把窗口打开/确认各做一次。
    """
    if not materials:
        return [], []
    exact(page, "添加视频").click(timeout=8_000)
    tab = page.get_by_text("我的视频", exact=True)
    tab.first.wait_for(state="visible", timeout=10_000)
    one(tab, "我的视频页签")
    page.get_by_text("来源", exact=False).first.wait_for(state="visible", timeout=10_000)
    one(page.locator(".ovui-select").filter(has_text="来源："), "素材来源筛选").click(timeout=8_000)
    choice = page.get_by_text("本地上传", exact=True)
    choice.first.wait_for(state="visible", timeout=8_000)
    one(choice, "素材来源").click(timeout=8_000)

    search = page.locator('input[placeholder*="视频名称/ID搜索"]').first
    search.wait_for(state="visible", timeout=10_000)
    selected: list[str] = []
    skipped: list[str] = []
    for remote_id, material_name in materials:
        term = material_name.strip()
        if not term:
            raise UploadStopped("视频缺少可核对的名称", stage="video")
        search.fill(remote_id)
        search.press("Enter")
        candidates = page.get_by_text(term, exact=True)
        try:
            candidates.first.wait_for(state="visible", timeout=6_000)
        except PlaywrightTimeoutError as error:
            # 平台有时按文件名索引，有时按素材 ID 索引；同一窗口内切换一次查询。
            search.fill(term)
            search.press("Enter")
            try:
                candidates.first.wait_for(state="visible", timeout=6_000)
            except PlaywrightTimeoutError:
                if allow_missing:
                    skipped.append(remote_id)
                    continue
                raise UploadStopped("千川计划页未找到匹配的已上传视频，请核对平台选材资格",
                                     stage="video") from error
        item = one(candidates, "视频名称")
        card = one(item.locator("xpath=ancestor::*[contains(@class,'oc-create-material-card-wrapper')][1]"),
                   "视频卡片")
        if card.get_attribute("title") != term:
            raise UploadStopped("平台素材名称与本机文件名不一致", stage="video")
        card.click(timeout=8_000)
        expected = selected_before + len(selected) + 1
        page.get_by_text(re.compile(rf"已选择\s*{expected}/\d+")).first.wait_for(
            state="visible", timeout=5_000)
        selected.append(remote_id)

    if not selected:
        buttons = page.get_by_role("button", name="取消", exact=True)
        visible = [buttons.nth(i) for i in range(buttons.count()) if buttons.nth(i).is_visible()]
        if visible:
            visible[-1].click(timeout=8_000)
        return selected, skipped
    confirm = exact(page, "确定")
    if not confirm.is_enabled():
        raise UploadStopped("平台未接受批量视频选择", stage="video")
    confirm.click(timeout=8_000)
    final_count = selected_before + len(selected)
    count_text = page.get_by_text(re.compile(r"视频\s*\(\s*\d+\s*\)"))
    numbers = [int(match.group(1)) for match in
               (re.search(r"视频\s*\(\s*(\d+)\s*\)", count_text.nth(i).inner_text())
                for i in range(count_text.count())) if match]
    if final_count not in numbers:
        raise UploadStopped(f"平台视频数量未达到 {final_count} 条", stage="video")
    return selected, skipped


def add_title(page, title: str, *, homepage_only: bool = False):
    value = title.strip()[:55]
    if not value:
        raise UploadStopped("缺少可用于投放的标题", stage="title")
    button = exact(page, "添加标题")
    if not button.is_enabled():
        body = page.locator("body").inner_text(timeout=5_000)
        if homepage_only and re.search(r"抖音主页视频[\s\S]{0,80}标题不支持更改", body):
            return False
        raise UploadStopped("平台不允许添加投放标题，请核对素材来源和标题", stage="title")
    button.click(timeout=8_000)
    field = one(page.locator('input[placeholder*="请输入标题或使用系统推荐标题"]'), "投放标题输入框")
    field.fill(value)
    field.press("Tab")
    if field.input_value() != value:
        raise UploadStopped("投放标题回显不一致", stage="title")
    return True


def disable_commission_recharge(page):
    """不接受页面默认勾选的佣金直投；无法确认关闭则停在提交前。"""
    label = _one_visible(page.get_by_text("佣金直投", exact=True))
    if label is None:
        if re.search(r"开启\s*佣金直投", page.locator("body").inner_text(timeout=5_000)):
            raise UploadStopped("佣金直投选项无法唯一定位；未提交计划", stage="payment", manual=True)
        return
    scope = label.locator("xpath=ancestor::*[.//input[@type='checkbox'] or .//*[@role='checkbox']][1]")
    checkbox = scope.locator('input[type="checkbox"], [role="checkbox"]')
    if checkbox.count() != 1:
        raise UploadStopped("佣金直投选项不唯一；未提交计划", stage="payment", manual=True)
    try:
        if checkbox.is_checked(timeout=3_000):
            if not checkbox.is_enabled():
                raise UploadStopped("佣金直投已勾选且不可关闭；未提交计划", stage="payment", manual=True)
            visual = checkbox.locator(
                "xpath=ancestor::*[self::label or "
                "contains(concat(' ',normalize-space(@class),' '),' ovui-checkbox ')][1]"
            )
            if visual.count() == 1:
                # 点击复选框左上区域，避免点到同一标签内的服务协议链接。
                visual.click(position={"x": 8, "y": 8}, timeout=4_000)
            else:
                checkbox.uncheck(timeout=4_000)
        expect(checkbox).not_to_be_checked(timeout=4_000)
    except (PlaywrightTimeoutError, AssertionError) as error:
        raise UploadStopped("未能确认佣金直投已关闭；未提交计划", stage="payment", manual=True) from error


def create_plan(db_path: Path, job_id: int, profile_path: Path, port: int,
                diagnostics_dir: Path, douyin_account_id: int = 0,
                dry_run: bool = False, single_product: bool = False) -> dict:
    try:
        job, settings, materials = form_job(db_path, job_id, dry_run=dry_run, single_product=single_product)
    except Exception as error:
        waiting = isinstance(error, UploadStopped) and error.stage == "plan_release"
        return {"ok": True, "status": "waiting_release" if waiting else "blocked",
                "submitAttempted": False, "reason": str(error)}
    advertiser = str(job["advertiser_id"])
    if douyin_account_id and douyin_account_id != int(job["account_id"]):
        raise UploadStopped("抖音浏览器与计划任务账号不一致", stage="profile")
    principal_id = int(job["principal_account_id"] or 0)
    if principal_id < 1 or not re.fullmatch(r"\d{8,20}", advertiser):
        raise UploadStopped("计划任务缺少已保存的主体或广告主 ID", stage="target_snapshot", manual=True)
    read_verified_port(profile_path, port, int(job["qianchuan_account_id"]),
                       douyin_account_id, principal_id)
    diagnostics_dir.mkdir(parents=True, exist_ok=True)
    screenshot = diagnostics_dir / f"plan-{job_id}.png"
    stage = "connect"
    page = None
    submitted = confirmed = False
    reuse = False
    submission_errors: list[str] = []
    api_events: list[dict[str, str | int]] = []
    playwright = None
    try:
        playwright = sync_playwright().start()
        browser = playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
        if len(browser.contexts) != 1:
            raise UploadStopped("千川浏览器上下文不唯一", stage=stage)
        workbench = (require_confirmed_qianchuan_workbench(browser.contexts[0], advertiser)
                     if is_managed_qianchuan_profile(profile_path) else None)
        reuse = workbench is not None
        stage = "navigate"
        page = _claim_task_page(browser.contexts[0], advertiser, CREATE_PATH, reuse=reuse)
        _load_task_page(page, advertiser, CREATE_PATH, workbench)
        if workbench is None:
            page.get_by_text(advertiser, exact=False).first.wait_for(state="visible", timeout=15_000)
        check_qianchuan_task_page(page, advertiser, workbench)
        check_global_delivery(page)
        if urlparse(page.url).path != CREATE_PATH:
            raise UploadStopped("没有进入商品全域投放创建页", stage=stage)
        exact(page, "添加商品").wait_for(state="visible", timeout=10_000)
        page.get_by_text("投放日预算", exact=True).first.wait_for(state="visible", timeout=10_000)
        stage = "product"
        select_product(page, str(job["product_id"]), advertiser=advertiser, dry_run=dry_run)
        if dry_run:
            return {"ok": True, "status": "product_verified", "submitAttempted": False}
        stage = "budget"
        delivery_mode = settings["delivery_mode"]
        if delivery_mode not in {COST_MODE, SCALE_MODE}:
            raise UploadStopped("千川投放方式无效", stage="settings")
        select_radio(page, delivery_mode)
        if delivery_mode == COST_MODE:
            stage = "roi"
            fill_roi_target(page, float(settings["roi_target"]))
        stage = "budget"
        fill_budget(page, int(settings["daily_budget_yuan"]))
        stage = "delivery_dates"
        if settings["long_running"]:
            select_radio(page, "从今天起长期投放")
        else:
            set_delivery_dates(page, settings["delivery_start_date"], settings["delivery_end_date"])
        stage = "settings"
        if delivery_mode == COST_MODE:
            set_switch(page, "智能优惠券", bool(settings["smart_coupon"]))
        if settings["aigc_enabled"] or page.get_by_text("AIGC 动态创意", exact=True).first.is_visible():
            set_switch(page, "AIGC 动态创意", bool(settings["aigc_enabled"]))
        stage = "video"
        source = str(settings["video_source"])
        custom = source != SMART_SOURCE
        set_custom_materials(page, custom)
        selected_count = 0
        uploaded_count = 0
        selected_material_ids: list[str] = []
        skipped_material_ids: list[str] = []
        if custom:
            select_material_product(page, str(job["product_id"]))
            if source in ("my_video", "both"):
                try:
                    video_drawer(page, "my_video", str(job["published_video_title"]), "", selected_count + 1)
                    selected_count += 1
                except Exception:
                    if source == "my_video":
                        raise
                    # “两种来源”允许主页作品尚未进入千川列表；此时仍使用已上传素材。
                    cancel = page.get_by_role("button", name="取消", exact=True)
                    if cancel.count() and cancel.last.is_visible():
                        cancel.last.click(timeout=8_000)
            if source in UPLOAD_SOURCES:
                if not materials:
                    raise UploadStopped("可用千川上传视频为空", stage=stage)
                remaining = materials[:max(0, 10 - selected_count)]
                selected, skipped = video_drawer_batch(
                    page, remaining, selected_count, allow_missing=True)
                selected_count += len(selected)
                uploaded_count += len(selected)
                selected_material_ids.extend(selected)
                skipped_material_ids.extend(skipped)
                if uploaded_count == 0:
                    raise UploadStopped("千川计划页尚无可选的已上传视频；已停止发布，稍后重试", stage=stage)
            if selected_count == 0:
                raise UploadStopped("千川计划页没有可确认的视频素材", stage=stage)
            stage = "title"
            add_title(page, str(job["published_video_title"] or job["product_name"]), homepage_only=source == "my_video")
            visibility = settings["home_visibility"]
            if visibility == "first":
                select_radio(page, re.compile(r"仅(?:单次|首次)展示可见"))
            elif visibility == "always":
                select_radio(page, "主页始终可见")
        stage = "plan_name"
        title = one(page.get_by_text("计划名称", exact=True), "计划名称标签")
        name_input = one(title.locator("xpath=ancestor::*[.//input][1]").locator("input"), "计划名称输入框")
        name_input.fill(str(job["plan_name"]))
        # 千川异步检查计划名称是否重复。必须失焦并等待校验结束，
        # 否则第一次点击发布只触发名称校验，不发创建请求。
        name_input.press("Tab")
        page.wait_for_timeout(2_000)
        if name_input.input_value() != job["plan_name"]:
            raise UploadStopped("计划名称回显不一致", stage=stage)
        if not re.search(rf"(?<!\d){re.escape(str(job['product_id']))}(?!\d)", page.locator("body").inner_text()):
            raise UploadStopped("提交前商品 ID 不在计划页", stage=stage)
        stage = "submit"
        # 平台介绍提示可能浮在表单上；先关闭一次性提示，
        # 否则第一次点击“发布计划”可能仅触发介绍而没有提交计划。
        acknowledgement = page.get_by_text("我知道了", exact=True)
        if acknowledgement.count() and acknowledgement.first.is_visible():
            acknowledgement.first.click(timeout=8_000)
        publish = exact(page, "发布计划")
        check_qianchuan_task_page(page, advertiser, workbench)
        form_job(db_path, job_id, single_product=single_product)
        disable_commission_recharge(page)
        if not publish.is_enabled():
            raise UploadStopped("千川发布计划按钮不可用，请检查素材、标题和预算", stage="submit")
        def capture(response):
            request = response.request
            parsed = urlparse(response.url)
            path = parsed.path
            if (request.method == "POST" and
                    (parsed.hostname or "").endswith(("jinritemai.com", "bytedance.net"))):
                try:
                    payload = response.json()
                    if len(api_events) < 80:
                        api_events.append({"path": path[:180], "httpStatus": response.status,
                                           "code": str(payload.get("code", ""))[:40] if isinstance(payload, dict) else "",
                                           "message": str(payload.get("msg") or payload.get("message") or "")[:160]
                                           if isinstance(payload, dict) else ""})
                    if isinstance(payload, dict) and payload.get("code") not in (0, "0") and re.search(
                        r"create|publish|submit", path, re.I
                    ):
                        message = str(payload.get("msg") or payload.get("message") or "")[:160]
                        if message and message.lower() not in {"ok", "success"}:
                            submission_errors.append(f"{path}: {message}")
                except Exception:
                    pass
        page.on("response", capture)
        # 点击可能已经送达平台却因导航超时抛错；从这一刻起一律先按待核查处理。
        submitted = True
        publish.click(timeout=8_000)
        confirmation = page.get_by_text("为保证全域投放的唯一性", exact=False)
        try:
            confirmation.first.wait_for(state="visible", timeout=3_000)
        except PlaywrightTimeoutError:
            pass
        if confirmation.count() and confirmation.first.is_visible():
            # 千川先打开二次确认框，此时创建请求尚未发送。确认框文案必须
            # 对应全域投放，再点最终按钮；仍按一次不确定提交处理。
            if workbench is not None:
                check_qianchuan_task_page(page, advertiser, workbench)
            form_job(db_path, job_id, single_product=single_product)
            exact(page, "确认发布").click(timeout=8_000)
        page.wait_for_timeout(12_000)
        # 点击后若平台才展示介绍，关闭它以便截图能看清表单和校验结果；
        # 这里绝不再次点击发布，首次请求是否送达仍须核查。
        if acknowledgement.count() and acknowledgement.first.is_visible():
            acknowledgement.first.click(timeout=8_000)
            page.wait_for_timeout(2_000)
        # 只保存接口路径和状态，不保存请求体、Token 或完整网址。
        (diagnostics_dir / f"plan-{job_id}-events.json").write_text(
            json.dumps(api_events, ensure_ascii=False, indent=2), encoding="utf-8")
        page.screenshot(path=str(screenshot), full_page=True)
        verified = ""
        try:
            verified = verify_created_plan(browser.contexts[0], job, int(settings["daily_budget_yuan"]),
                                           workbench, delivery_mode=delivery_mode)
        except Exception:
            # 列表暂未同步时留待核查，不能重新点击发布。
            pass
        material_note = (f"；本次选中 {selected_count} 条视频，其中已上传素材 {uploaded_count} 条，另有 "
                         f"{len(skipped_material_ids)} 条平台暂不可选：{','.join(skipped_material_ids)}"
                         if skipped_material_ids else
                         f"；本次选中 {selected_count} 条视频，其中已上传素材 {uploaded_count} 条")
        if not custom:
            material_note = "；本次使用仅智能优选素材"
        if verified:
            confirmed = True
            return {"ok": True, "status": "published", "remotePlanId": verified,
                    "submitAttempted": True, "screenshotPath": str(screenshot),
                    "selectedMaterialIds": selected_material_ids,
                    "reason": "已在目标广告主计划列表回读唯一计划 ID" + material_note}
        feedback = ("；平台提示：" + "；".join(dict.fromkeys(submission_errors))[:450]
                    if submission_errors else "")
        if not any(re.search(r"create|publish|submit", str(event.get("path")), re.I)
                   for event in api_events):
            feedback += "；发布点击后未观察到创建请求，可能仍有表单校验未完成"
        return {"ok": True, "status": "needs_review", "remotePlanId": "", "submitAttempted": True,
                "selectedMaterialIds": selected_material_ids,
                "screenshotPath": str(screenshot), "reason": "已点击发布计划，但未取得唯一计划 ID；请在千川核查，禁止自动重发" + material_note + feedback}
    except Exception as error:
        if page is not None:
            try:
                page.screenshot(path=str(screenshot), full_page=True, timeout=8_000)
            except Exception:
                pass
        if not submitted and isinstance(error, UploadStopped) and error.stage == "plan_release":
            return {"ok": True, "status": "waiting_release", "submitAttempted": False, "reason": str(error)}
        return {"ok": True, "status": "needs_review" if submitted else "blocked",
                "remotePlanId": "", "submitAttempted": submitted,
                "screenshotPath": str(screenshot) if screenshot.exists() else "",
                "reason": f"{stage} 阶段：{error}"}
    finally:
        _finish_task_page(page, advertiser, CREATE_PATH, reuse=reuse,
                          submitted=submitted, confirmed=confirmed)
        if playwright is not None:
            playwright.stop()


def read_plan_receipt(db_path: Path, job_id: int, profile_path: Path, port: int) -> str:
    uri = db_path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=15)) as db:
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT * FROM qianchuan_plan_jobs WHERE id=? AND status='needs_review'", (job_id,)).fetchone()
        if row is None:
            raise ValueError("计划已经处理或不在待核查状态")
        principal, advertiser = _validate_plan_target_snapshot(db, row)
        qc_id = int(row["qianchuan_account_id"])
        job = dict(row)
        params = _job_parameters(row, _settings(db, qc_id))
    read_verified_port(profile_path, port, qc_id, 0, principal)
    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
        if len(browser.contexts) != 1:
            raise ValueError("千川浏览器上下文不唯一")
        context = browser.contexts[0]
        workbench = (require_confirmed_qianchuan_workbench(context, advertiser)
                     if is_managed_qianchuan_profile(profile_path) else None)
        return verify_created_plan(context, job, int(params["daily_budget_yuan"]),
                                   workbench, delivery_mode=params["delivery_mode"], allow_missing=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--job-id", type=int, required=True)
    parser.add_argument("--profile-path", type=Path, required=True)
    parser.add_argument("--cdp-port", type=int, required=True)
    parser.add_argument("--douyin-account-id", type=int, default=0)
    parser.add_argument("--diagnostics-dir", type=Path)
    parser.add_argument("--dry-run", action="store_true", help="只读检查目标商品")
    parser.add_argument("--single-product", action="store_true")
    parser.add_argument("--read-receipt", action="store_true")
    args = parser.parse_args()
    if args.read_receipt:
        try:
            result = {"ok": True, "remotePlanId": read_plan_receipt(args.db, args.job_id, args.profile_path, args.cdp_port)}
        except Exception as error:
            result = {"ok": False, "reason": str(error)}
    else:
        if args.diagnostics_dir is None:
            parser.error("执行计划需要 --diagnostics-dir")
        result = create_plan(args.db, args.job_id, args.profile_path, args.cdp_port,
                             args.diagnostics_dir, args.douyin_account_id, args.dry_run, args.single_product)
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
