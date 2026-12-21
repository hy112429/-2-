"""千川素材上传的独立 CDP 执行器。

只连接已打开且校验归属的千川或抖音账号专属 profile。页面结构未获得实页证据时，
选择器必须唯一，提交结果必须回读远端素材 ID；不确定的写入一律隔离待核查。
"""

from __future__ import annotations

try:
    from .browser_page_budget import new_budgeted_page, page_capacity_error
except ImportError:
    from browser_page_budget import new_budgeted_page, page_capacity_error

import argparse
import json
import queue
import random
import re
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from contextlib import closing, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import urlopen


QIANCHUAN_HOST = "qianchuan.jinritemai.com"
OCEANENGINE_LOGIN_HOST = "business.oceanengine.com"
SHARED_PROFILE = "qianchuan-shared"
PRINCIPAL_PROFILE_PREFIX = "qianchuan-principal-"
ACCOUNT_PICKER_TITLE = re.compile(r"^选择\s*账[户号]$")
ACCOUNT_PICKER_SEARCH = re.compile(r"^请输入\s*账[户号]名称\s*[/／]\s*ID$", re.I)
ADVERTISER_ID_TOKEN = re.compile(r"(?<!\d)\d{8,20}(?!\d)")
ACTIVE_ACCOUNT_CARD = ".account-info-container .account-info-box:visible"
CURRENT_ADVERTISER_LABEL = re.compile(r"^当前\s*(?:广告主|账户|账号)\s*(?:ID)?\s*[:：]?\s*(\d{8,20})$", re.I)
WORKBENCH_PATHS = {"", "/", "/home", "/dashboard", "/uni-prom", "/video-library"}
PLAN_CREATE_PATH = "/uni-creation/product"
PLAN_LIST_PATH = "/uni-prom"
TASK_PAGE_STORAGE_KEY = "touguang:qianchuan-task-page"
MATERIAL_PATH = re.compile(r"material|creative|asset", re.I)
WRITE_ENDPOINT = re.compile(r"(?:material|creative|asset|video).*(?:create|save|submit|add|publish)", re.I)
REMOTE_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
SUCCESS_TEXT = re.compile(r"上传成功|提交成功|保存成功|创建成功")
FAIL_TEXT = re.compile(r"上传失败|上传中断|网络异常|请求失败|操作被拦截")
UPLOAD_TRANSFER_FAILURE = re.compile(r"上传失败|上传中断")
UPLOAD_SPEC_REJECTION = re.compile(
    r"(?:素材|视频)(?:的)?(?:尺寸|高度|宽度|宽高比|分辨率|码率|时长|大小|格式|编码)[^\n]{0,45}"
    r"(?:不符合规范|不符合要求|不支持|超过限制|小于要求)[^\n]*"
)
BATCH_UPLOAD_ROW = """row => ({
    text: row.innerText,
    labels: [row, ...row.querySelectorAll('[title]')].map(el => el.getAttribute('title')).filter(Boolean),
    done: !!row.querySelector('.oc-upload-table-name-progress-success, .ovui-progress--success')
})"""
CAPTCHA_TEXT = re.compile(r"请完成验证|滑动验证|安全验证|人机验证|验证码错误")
UPLOAD_LABELS = ("点击上传", "选择视频", "上传本地视频", "上传")
FILE_TRANSFER_LIMIT_BYTES = 50 * 1024 * 1024
# Step 20 违规素材扫描与 Step 17 上传共用千川素材页导航。
# 标签只用于从已校验的千川工作台进入素材页；页面上下文仍必须由
# ``_material_context`` 通过 URL 路径再次确认，不能仅凭菜单文字判定已进入素材页。
MATERIAL_NAV_LABELS = ("素材管理", "视频库", "素材库", "违规素材")


@dataclass(frozen=True)
class UploadOptions:
    profile_path: Path
    cdp_port: int
    qianchuan_account_id: int
    asset_path: Path
    asset_name: str
    diagnostics_dir: Path
    min_delay_ms: int = 800
    max_delay_ms: int = 2_000
    upload_timeout_s: int = 600
    result_timeout_s: int = 120
    advertiser_id: str = ""
    principal_account_id: int = 0
    douyin_account_id: int = 0
    product_id: str = ""
    checkpoint_db: Path | None = None
    job_id: int = 0
    account_id: int = 0
    prepared_workbench: bool = False


class UploadStopped(RuntimeError):
    def __init__(self, reason: str, *, stage: str, manual: bool = False):
        super().__init__(reason)
        self.stage = stage
        self.manual = manual


def _result(status: str, reason: str, stage: str, submitted: bool,
            remote_id: str | None = None, screenshot: str | None = None,
            diagnostic: str | None = None) -> dict[str, Any]:
    return {
        "ok": True,  # 进程正常返回；业务结果以 status 区分。
        "status": status,
        "remoteMaterialId": remote_id,
        "reason": reason,
        "screenshotPath": screenshot,
        "diagnosticPath": diagnostic,
        "stage": stage,
        "submitAttempted": submitted,
    }


def _host(url: str) -> str:
    try:
        parsed = urlparse(url)
        return (parsed.hostname or "").lower() if parsed.scheme == "https" else ""
    except ValueError:
        return ""


def is_qianchuan_page(url: str) -> bool:
    return _host(url) == QIANCHUAN_HOST


def is_managed_qianchuan_profile(profile_path: Path) -> bool:
    name = profile_path.name.lower()
    return name == SHARED_PROFILE or bool(re.fullmatch(r"qianchuan-principal-\d+", name))


def is_login_page(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").lower()
    return host in {QIANCHUAN_HOST, OCEANENGINE_LOGIN_HOST} and "/login" in path


def read_verified_port(profile_path: Path, expected_port: int, account_id: int,
                       douyin_account_id: int = 0, principal_account_id: int = 0) -> int:
    """防止把别的账号的 CDP 端口传给本次上传。"""
    expected_name = (f"account-{douyin_account_id}" if douyin_account_id > 0
                     else f"qianchuan-{account_id}")
    principal_match = re.fullmatch(r"qianchuan-principal-(\d+)", profile_path.name.lower())
    principal_profile = bool(
        principal_match and douyin_account_id == 0 and account_id > 0
        and principal_account_id > 0 and int(principal_match.group(1)) == principal_account_id
    )
    shared = (profile_path.name.lower() == SHARED_PROFILE and douyin_account_id == 0 and account_id > 0)
    if not shared and not principal_profile and profile_path.name.lower() != expected_name:
        raise UploadStopped("千川浏览器资料目录与当前任务不匹配", stage="profile")
    try:
        actual_port = int((profile_path / "DevToolsActivePort").read_text(encoding="utf-8").splitlines()[0])
    except (OSError, ValueError, IndexError) as error:
        raise UploadStopped("千川专属浏览器未打开或 CDP 端口不可读", stage="profile") from error
    if actual_port != expected_port or not 1 <= expected_port <= 65535:
        raise UploadStopped("千川浏览器端口与账号专属目录不一致", stage="profile")
    try:
        with urlopen(f"http://127.0.0.1:{expected_port}/json/version", timeout=2) as response:
            payload = json.load(response)
        if not isinstance(payload.get("webSocketDebuggerUrl"), str):
            raise ValueError("CDP 版本响应缺少调试连接")
    except Exception as error:
        raise UploadStopped("千川专属浏览器 CDP 未连接", stage="profile") from error
    return expected_port


def _validate(options: UploadOptions) -> None:
    if options.qianchuan_account_id <= 0:
        raise UploadStopped("千川账户 ID 无效", stage="input")
    if not re.fullmatch(r"\d{8,20}", options.advertiser_id):
        raise UploadStopped("计划页上传必须有有效的千川广告主 ID", stage="input")
    if not re.fullmatch(r"\d{1,30}", options.product_id):
        raise UploadStopped("计划页上传必须有精确商品 ID", stage="input")
    if options.asset_path.parent.name != options.product_id:
        raise UploadStopped("本地视频不在该商品 ID 文件夹中，未选择上传文件", stage="input")
    if options.douyin_account_id and (options.douyin_account_id <= 0 or not options.advertiser_id):
        raise UploadStopped("复用抖音账号浏览器时必须指定账号和千川广告主 ID", stage="input")
    if is_managed_qianchuan_profile(options.profile_path) and options.profile_path.name.lower() != SHARED_PROFILE:
        match = re.fullmatch(r"qianchuan-principal-(\d+)", options.profile_path.name.lower())
        if not match or int(match.group(1)) != options.principal_account_id:
            raise UploadStopped("千川主体 profile 与任务保存的主体 ID 不一致", stage="profile")
    if options.checkpoint_db is not None and (
        not options.checkpoint_db.is_file() or options.job_id <= 0 or options.account_id <= 0
        or not re.fullmatch(r"TG-[0-9a-f]{24}", options.asset_name)
    ):
        raise UploadStopped("缺少有效的上传核验检查点，未交接视频", stage="input")
    if not options.asset_name.strip():
        raise UploadStopped("素材名称为空", stage="input")
    if options.asset_path.suffix.lower() != ".mp4" or not options.asset_path.is_file():
        raise UploadStopped("仅接受已存在的本地 MP4 素材", stage="input")
    if options.asset_path.stat().st_size <= 0:
        raise UploadStopped("本地 MP4 素材为空文件", stage="input")
    if options.min_delay_ms < 0 or options.max_delay_ms < options.min_delay_ms:
        raise UploadStopped("随机延时配置无效", stage="input")
    if options.upload_timeout_s <= 0 or options.result_timeout_s <= 0:
        raise UploadStopped("等待超时配置无效", stage="input")


def _delay(options: UploadOptions) -> None:
    time.sleep(random.uniform(options.min_delay_ms, options.max_delay_ms) / 1000)


def _visible_count(locator: Any) -> int:
    return sum(1 for index in range(locator.count()) if locator.nth(index).is_visible())


def _one_visible(locator: Any) -> Any | None:
    visible = [locator.nth(index) for index in range(locator.count()) if locator.nth(index).is_visible()]
    if len(visible) > 1:
        raise UploadStopped(f"页面控件定位不唯一：{len(visible)} 个可见匹配", stage="locate")
    return visible[0] if visible else None


def _named_control(page: Any, label: str, *, scope: Any | None = None) -> Any | None:
    root = scope or page
    for role in ("button", "link", "menuitem"):
        found = _one_visible(root.get_by_role(role, name=label, exact=True))
        if found is not None:
            return found
    return _one_visible(root.get_by_text(label, exact=True))


def _page_text(page: Any) -> str:
    return page.locator("body").inner_text(timeout=5_000)[:30_000]


def _material_context(page: Any) -> bool:
    """只在千川素材相关 URL 上确认素材页上下文。

    违规扫描和删除回读都需要确认仍停留在素材列表。菜单文案可能在任意
    工作台页面中存在，因此不能把页面文字当作唯一证据；这里优先使用已
    校验的千川域名和素材路径，无法确认时返回 False。
    """
    try:
        parsed = urlparse(page.url)
    except Exception:
        return False
    return (
        parsed.hostname == QIANCHUAN_HOST
        and "/openapi/" not in parsed.path
        and bool(MATERIAL_PATH.search(parsed.path))
    )


def _is_account_picker(page: Any) -> bool:
    location = urlparse(page.url)
    return (
        location.scheme == "https" and location.hostname in {QIANCHUAN_HOST, OCEANENGINE_LOGIN_HOST}
        and "/openapi/" not in location.path
        and _visible_count(page.get_by_text(ACCOUNT_PICKER_TITLE)) > 0
        and _visible_count(page.get_by_placeholder(ACCOUNT_PICKER_SEARCH)) > 0
    )


def _dismiss_inefficient_plan_notice(page: Any, stage: str) -> None:
    from playwright.sync_api import Error as PlaywrightError

    error_message = "千川「低效计划清理通知」未能安全关闭，请点击通知右上角的 × 后继续"
    close_selectors = (
        '[aria-label="关闭"],[aria-label="close" i],[title="关闭"],[title="close" i],'
        '[class*="modal-close" i],[class*="dialog-close" i]'
    )
    try:
        for attempt in range(3):
            titles = page.get_by_text("低效计划清理通知", exact=True)
            if not _visible_count(titles):
                return
            title = _one_visible(titles)
            if title is None:
                raise UploadStopped(error_message, stage=stage, manual=True)
            # 优先完整语义对话框，不能把 modal-body/content 等内层误作弹窗。
            dialog = _one_visible(title.locator(
                "xpath=ancestor::*[self::dialog or @role='dialog' or @aria-modal='true'][1]"
            ))
            if dialog is not None:
                panels = [dialog]
            else:
                ancestors = title.locator(
                    "xpath=ancestor::*[contains(@class,'modal') or contains(@class,'dialog') "
                    "or contains(@class,'Modal') or contains(@class,'Dialog')]"
                    "[.//*[normalize-space(.)='去删除']]"
                )
                # Playwright返回文档顺序；从最内层向外寻找含右上角关闭控件的容器。
                panels = [ancestors.nth(i) for i in reversed(range(ancestors.count()))]
            for panel in panels:
                if not panel.is_visible() or not _visible_count(panel.get_by_text("去删除", exact=True)):
                    continue
                box = panel.bounding_box(timeout=2_000)
                if box is None:
                    continue
                named_buttons = panel.get_by_role(
                    "button", name=re.compile(r"^(?:关闭(?:弹窗|对话框)?|close|[×✕✖])$", re.I),
                )
                close_icons = panel.locator(f":is({close_selectors}):not(svg, svg *, :is({close_selectors}) *)")
                top_right = []
                for controls in (named_buttons, close_icons):
                    for index in range(controls.count()):
                        control = controls.nth(index)
                        position = control.bounding_box(timeout=1_000)
                        if position is None:
                            continue
                        center_x = position["x"] + position["width"] / 2 - box["x"]
                        center_y = position["y"] + position["height"] / 2 - box["y"]
                        if box["width"] * 0.75 <= center_x <= box["width"] and 0 <= center_y <= min(75, box["height"] / 3):
                            top_right.append(control)
                    if top_right:
                        break
                if len(top_right) > 1:
                    raise UploadStopped(error_message, stage=stage, manual=True)
                if not top_right:
                    continue
                top_right[0].click(timeout=3_500)
                # 只等通知本身消失，容器可能保留供其他通知复用。
                title.wait_for(state="hidden", timeout=4_500)
                if _visible_count(titles):
                    raise UploadStopped(error_message, stage=stage, manual=True)
                return
            if attempt < 2:
                page.wait_for_timeout(250)
        raise UploadStopped(error_message, stage=stage, manual=True)
    except PlaywrightError as error:
        raise UploadStopped(error_message, stage=stage, manual=True) from error


def _check_page_gate(page: Any, stage: str) -> None:
    url = page.url
    if is_login_page(url):
        raise UploadStopped("千川登录态失效，请在该账户专属浏览器人工登录", stage=stage, manual=True)
    if not is_qianchuan_page(url):
        raise UploadStopped(f"当前页面不是千川工作台：{url}", stage=stage, manual=True)
    _check_auth_controls(page, stage)
    if _is_account_picker(page):
        raise UploadStopped("千川仍停在选择账户页面，请先进入目标广告主工作台", stage=stage, manual=True)
    _dismiss_inefficient_plan_notice(page, stage)


def _auth_control_issue(page: Any) -> tuple[str, str] | None:
    text = _page_text(page)
    dialogs = page.get_by_role("dialog")
    challenge_dialog = any(
        CAPTCHA_TEXT.search(dialogs.nth(index).inner_text())
        for index in range(dialogs.count()) if dialogs.nth(index).is_visible()
    )
    challenge_iframe = _visible_count(page.locator('iframe[src*="captcha"],iframe[src*="verify"]')) > 0
    if challenge_dialog or challenge_iframe or re.search(r"请完成验证|滑动验证|安全验证|人机验证", text):
        return "verification_required", "千川页面要求人工完成验证"
    if re.search(r"当前账号(?:无权|没有权限)|无访问权限|权限不足|无权限访问", text):
        return "unknown", "千川账户无上传页面权限，请账户管理员核实授权"
    if _visible_count(page.locator('input[type="password"]')) > 0 and "登录" in text:
        return "login_required", "千川页面显示登录表单，请人工登录"
    return None


def _check_auth_controls(page: Any, stage: str) -> None:
    issue = _auth_control_issue(page)
    if issue:
        raise UploadStopped(issue[1], stage=stage, manual=True)


def qianchuan_web_login_state(page: Any) -> dict[str, str]:
    """只确认主体网页会话，允许停在已登录的广告主选择页。"""
    url = page.url
    location = urlparse(url)
    if _host(url) not in {QIANCHUAN_HOST, OCEANENGINE_LOGIN_HOST} or "/openapi/" in location.path:
        return {"state": "unknown", "message": "未识别到千川登录页面或工作台。"}
    issue = _auth_control_issue(page)
    if issue and issue[0] == "verification_required":
        return {"state": issue[0], "message": issue[1]}
    if is_login_page(url):
        return {"state": "login_required", "message": "千川显示登录页面，请在主体专属 Chrome 中登录。"}
    if issue:
        message = "千川页面提示当前账号无访问权限。" if issue[0] == "unknown" else issue[1]
        return {"state": issue[0], "message": message}
    if _is_account_picker(page):
        return {"state": "logged_in", "message": "千川已显示登录后的账户选择页。"}
    if _is_shared_workbench(page):
        cards = page.locator(ACTIVE_ACCOUNT_CARD).all_inner_texts()
        if len(cards) == 1 and len(set(ADVERTISER_ID_TOKEN.findall(cards[0]))) == 1:
            return {"state": "logged_in", "message": "千川已显示登录后的工作台账户信息。"}
        labels = page.get_by_text(CURRENT_ADVERTISER_LABEL)
        if _visible_count(labels) == 1:
            return {"state": "logged_in", "message": "千川已显示登录后的工作台账户信息。"}
    if _visible_count(page.get_by_text(re.compile(r"^(?:扫码登录|手机号登录|账号密码登录|请先登录)$"))):
        return {"state": "login_required", "message": "千川显示登录入口，请在主体专属 Chrome 中登录。"}
    return {"state": "unknown", "message": "页面未显示足以确认登录的千川账户信息。"}


def has_active_advertiser(page: Any, advertiser_id: str) -> bool:
    """从工作台页头或明确标记的当前账户读取 ID。"""
    location = urlparse(page.url)
    if (not is_qianchuan_page(page.url) or is_login_page(page.url)
            or "/openapi/" in location.path or _is_account_picker(page)):
        return False
    declared = parse_qs(location.query).get("aavid", [])
    if declared and declared != [advertiser_id]:
        return False
    cards = page.locator(ACTIVE_ACCOUNT_CARD).all_inner_texts()
    if cards:
        return len(cards) == 1 and set(ADVERTISER_ID_TOKEN.findall(cards[0])) == {advertiser_id}
    header = page.locator('header:visible, [role="banner"]:visible')
    visible_ids = set(ADVERTISER_ID_TOKEN.findall("\n".join(header.all_inner_texts())))
    current_labels = page.get_by_text(CURRENT_ADVERTISER_LABEL)
    for index in range(current_labels.count()):
        label = current_labels.nth(index)
        if label.is_visible():
            match = CURRENT_ADVERTISER_LABEL.fullmatch(label.inner_text().strip())
            if match:
                visible_ids.add(match.group(1))
    return visible_ids == {advertiser_id}


def _select_shared_advertiser(page: Any, advertiser_id: str) -> None:
    _check_auth_controls(page, "account")
    search = _one_visible(page.get_by_placeholder(ACCOUNT_PICKER_SEARCH))
    if search is None:
        raise UploadStopped("千川账户搜索框已关闭，请核对当前页面", stage="account", manual=True)
    search.fill(advertiser_id, timeout=5_000)
    account_id_text = re.compile(rf"^ID\s*[:：]\s*{re.escape(advertiser_id)}$", re.I)
    matches = page.get_by_text(account_id_text)
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        visible = [matches.nth(index) for index in range(matches.count()) if matches.nth(index).is_visible()]
        if len(visible) > 1:
            raise UploadStopped(f"千川账户列表中有多个匹配的广告主 {advertiser_id}，请核对",
                                stage="account", manual=True)
        if visible:
            _check_auth_controls(page, "account")
            visible[0].click(timeout=5_000)
            return
        time.sleep(0.25)
    _check_auth_controls(page, "account")
    raise UploadStopped(f"千川账户列表中未找到广告主 {advertiser_id}，请核对绑定及访问权限",
                        stage="account", manual=True)


def _advertiser_matches_page(page: Any, advertiser_id: str) -> bool:
    parsed = urlparse(page.url)
    declared = parse_qs(parsed.query).get("aavid", [])
    if declared:
        return declared == [advertiser_id]
    if "/openapi/" in parsed.path:
        return False
    try:
        return advertiser_id in _page_text(page)
    except Exception:
        return False


def _select_page(browser: Any, advertiser_id: str = "") -> Any:
    contexts = browser.contexts
    if len(contexts) != 1:
        raise UploadStopped(f"千川浏览器上下文数量异常：{len(contexts)}", stage="connect")
    pages = contexts[0].pages
    candidates = [page for page in pages if is_qianchuan_page(page.url)
                  and "/openapi/" not in urlparse(page.url).path]
    if advertiser_id:
        candidates = [page for page in candidates
                      if _advertiser_matches_page(page, advertiser_id)]
    if not candidates:
        login_pages = [page for page in pages if is_login_page(page.url)]
        if len(login_pages) == 1:
            return login_pages[0]  # 由登录闸门拦下，并留下登录页截图。
        reason = ("专属浏览器未显示目标千川广告主，请核对右上角账户 ID"
                  if advertiser_id else
                  "千川登录页不唯一，请人工核对" if login_pages else "千川工作台页面未打开")
        raise UploadStopped(reason, stage="connect", manual=bool(login_pages))
    material_pages = [page for page in candidates if MATERIAL_PATH.search(urlparse(page.url).path)]
    chosen = material_pages if material_pages else candidates
    if len(chosen) != 1:
        raise UploadStopped(f"千川页面有 {len(chosen)} 个候选标签，无法唯一定位", stage="connect")
    return chosen[0]


def _check_upload_account(page: Any, advertiser_id: str) -> None:
    from qianchuan_plan_browser import check_account

    check_account(page, advertiser_id)


def _is_shared_workbench(page: Any) -> bool:
    path = urlparse(page.url).path.rstrip("/")
    return is_qianchuan_page(page.url) and (path in WORKBENCH_PATHS or "/video-library" in path)


def _confirmed_workbench_advertiser(page: Any) -> str:
    if page.is_closed() or not _is_shared_workbench(page):
        return ""
    from playwright.sync_api import Error as PlaywrightError

    try:
        return page.evaluate("() => window.__touguangQianchuanAccount?.current() || ''")
    except PlaywrightError:
        return ""


def _confirm_shared_workbench(page: Any, advertiser_id: str) -> bool:
    """账号卡的确认仅在原标签、文档和账号卡有效。"""
    if not _is_shared_workbench(page) or _is_account_picker(page):
        return False
    declared = parse_qs(urlparse(page.url).query).get("aavid", [])
    if declared and declared != [advertiser_id]:
        return False
    cards = page.locator(ACTIVE_ACCOUNT_CARD)
    if cards.count() != 1:
        return False
    confirmed = cards.evaluate(
        r"""(card, advertiserId) => {
          const ids = new Set(card.innerText.match(/(?<!\d)\d{8,20}(?!\d)/g) || [])
          if (ids.size !== 1 || !ids.has(advertiserId)) return false
          const url = location.href
          let changed = false
          const observer = new MutationObserver(() => { changed = true })
          const clear = () => {
            changed = true
            observer.disconnect()
            window.removeEventListener('pagehide', clear)
          }
          window.__touguangQianchuanAccount?.clear()
          observer.observe(card, {subtree: true, childList: true, characterData: true})
          window.addEventListener('pagehide', clear, {once: true})
          window.__touguangQianchuanAccount = {
            current: () => {
              if (observer.takeRecords().length || !card.isConnected || location.href !== url) clear()
              return changed ? '' : advertiserId
            },
            clear
          }
          return true
        }""", advertiser_id, timeout=4_000,
    )
    if confirmed:
        # 换号后撤销其他标签的确认，切回时由工作台重新确认。
        for other in page.context.pages:
            if other is not page and _confirmed_workbench_advertiser(other):
                other.evaluate("() => window.__touguangQianchuanAccount?.clear()")
    return bool(confirmed)


def require_confirmed_qianchuan_workbench(context: Any, advertiser_id: str) -> Any:
    matches = [page for page in context.pages if _confirmed_workbench_advertiser(page) == advertiser_id]
    if len(matches) != 1:
        raise UploadStopped("本次千川账号确认已失效，请在共享窗口重新选择目标账户",
                            stage="account", manual=True)
    _check_page_gate(matches[0], "account")
    return matches[0]


def check_qianchuan_task_page(page: Any, advertiser_id: str, workbench: Any | None = None) -> None:
    if workbench is None:
        _check_upload_account(page, advertiser_id)
        _dismiss_inefficient_plan_notice(page, "account")
        return
    _check_page_gate(page, "account")
    location = urlparse(page.url)
    if (page.context is not workbench.context
            or location.path not in {PLAN_CREATE_PATH, PLAN_LIST_PATH}
            or parse_qs(location.query).get("aavid") != [advertiser_id]
            or _confirmed_workbench_advertiser(workbench) != advertiser_id):
        raise UploadStopped("本次千川账号确认或任务页目标已变化，请重新选择目标账户",
                            stage="account", manual=True)


def _wait_for_workbench(page: Any, advertiser_id: str, *, shared: bool, select_account: bool,
                        include_login_popups: bool = False) -> Any:
    context = page.context
    existing_tabs = set(context.pages)
    selected = False
    deadline = time.monotonic() + 12
    related_tabs = []
    while time.monotonic() < deadline:
        related_tabs = [tab for tab in context.pages if tab is not page and not tab.is_closed()
                        and ((selected and tab not in existing_tabs)
                             or (include_login_popups and tab.opener() is page))]
        for candidate in [*related_tabs, page]:
            if candidate.is_closed():
                continue
            if _is_account_picker(candidate):
                if not select_account:
                    raise UploadStopped("千川仍停在选择账户页面，请先进入目标广告主工作台",
                                        stage="account", manual=True)
                if not selected:
                    existing_tabs = set(context.pages)
                    _select_shared_advertiser(candidate, advertiser_id)
                    selected = True
                    deadline = time.monotonic() + 15
                continue
            if shared:
                if not _is_shared_workbench(candidate):
                    continue
                if (_confirmed_workbench_advertiser(candidate) == advertiser_id
                        or (select_account and _confirm_shared_workbench(candidate, advertiser_id))):
                    _check_page_gate(candidate, "connect")
                    return candidate
                continue
            if has_active_advertiser(candidate, advertiser_id):
                _check_page_gate(candidate, "connect")
                _check_upload_account(candidate, advertiser_id)
                return candidate
        time.sleep(0.25)
    for candidate in [*related_tabs, page]:
        if not candidate.is_closed() and not (selected and _is_account_picker(candidate)):
            _check_page_gate(candidate, "connect")
    raise UploadStopped(f"千川工作台未确认当前广告主为 {advertiser_id}，请核对当前账户",
                        stage="account", manual=True)


def _one_visible_account_picker(context: Any) -> Any | None:
    pages = [page for page in context.pages if not page.is_closed() and _is_account_picker(page)]
    if len(pages) > 1:
        raise UploadStopped("共享浏览器打开了多个千川账户选择页，请保留一个后再试",
                            stage="account", manual=True)
    return pages[0] if pages else None


def _upload_workbench(browser: Any, advertiser_id: str, *, prepare: bool = False,
                      shared: bool = False) -> Any:
    """取得可实际回读广告主的工作台，已有标签只用于核验与导航。"""
    if len(browser.contexts) != 1:
        raise UploadStopped("千川浏览器上下文不唯一，无法准备上传页面", stage="connect")
    context = browser.contexts[0]
    pages = [page for page in reversed(context.pages)
             if not page.is_closed() and is_qianchuan_page(page.url)
             and not is_login_page(page.url) and "/openapi/" not in urlparse(page.url).path]
    if shared:
        pages = [page for page in pages if _is_shared_workbench(page)]
    pages.sort(key=lambda page: urlparse(page.url).path != "/home")
    current = pages[0] if shared and pages else None
    if shared:
        if not prepare:
            return require_confirmed_qianchuan_workbench(context, advertiser_id)
        page = next((candidate for candidate in pages
                     if _confirmed_workbench_advertiser(candidate) == advertiser_id), None)
        if page is None:
            candidate = next((item for item in pages if parse_qs(urlparse(item.url).query).get("aavid")
                              == [advertiser_id]), current)
            if candidate is not None and _confirm_shared_workbench(candidate, advertiser_id):
                page = candidate
            else:
                picker = _one_visible_account_picker(context)
                if picker is not None:
                    return _wait_for_workbench(picker, advertiser_id, shared=True, select_account=True)
    else:
        page = next((candidate for candidate in pages if _advertiser_matches_page(candidate, advertiser_id)), None)
    if page is None:
        login_pages = [item for item in context.pages if is_login_page(item.url)]
        if current is None and login_pages:
            if shared and prepare and len(login_pages) == 1:
                return _wait_for_workbench(login_pages[0], advertiser_id, shared=True, select_account=True)
            raise UploadStopped("千川登录态失效，请在千川浏览器人工登录", stage="connect", manual=True)
        if not prepare:
            raise UploadStopped("已准备的目标千川工作台不可用，请等待浏览器重新就绪", stage="connect")
        page = current if current is not None else new_budgeted_page(context)
        page.goto(
            f"https://{QIANCHUAN_HOST}/home?" + urlencode({"aavid": advertiser_id}),
            wait_until="domcontentloaded", timeout=30_000,
        )

    return _wait_for_workbench(page, advertiser_id, shared=shared, select_account=shared and prepare)


def _browser_tab_id(page: Any) -> str:
    session = page.context.new_cdp_session(page)
    try:
        return str(session.send("Target.getTargetInfo")["targetInfo"]["targetId"])
    finally:
        session.detach()


def _is_existing_plan_editor(url: str) -> bool:
    location = urlparse(url)
    if location.path != PLAN_CREATE_PATH:
        return False
    fields = {key.replace("_", "").lower() for key in parse_qs(location.query)}
    return bool(fields & {"adid", "planid", "promotionid", "campaignid"})


def _task_page_matches(page: Any, advertiser_id: str, paths: set[str]) -> bool:
    location = urlparse(page.url)
    query = parse_qs(location.query)
    return (is_qianchuan_page(page.url) and location.path in paths
            and query.get("aavid") == [advertiser_id] and not _is_existing_plan_editor(page.url))


def _task_page_marker(page: Any, advertiser_id: str, path: str, *, available: bool) -> str:
    return json.dumps([_browser_tab_id(page), advertiser_id, path, available])


def _set_task_page_available(page: Any, advertiser_id: str, path: str, available: bool) -> None:
    marker = _task_page_marker(page, advertiser_id, path, available=available)
    page.evaluate("([key, value]) => sessionStorage.setItem(key, value)", [TASK_PAGE_STORAGE_KEY, marker])


def _owned_task_page_marker(page: Any) -> list | None:
    if page.is_closed() or not is_qianchuan_page(page.url):
        return None
    try:
        marker = json.loads(page.evaluate("key => sessionStorage.getItem(key)", TASK_PAGE_STORAGE_KEY) or "null")
    except (TypeError, ValueError):
        return None
    if not isinstance(marker, list) or len(marker) not in (4, 5):
        return None
    tab_id, advertiser, path, available = marker[:4]
    if (not isinstance(advertiser, str) or not re.fullmatch(r"\d{8,20}", advertiser)
            or path not in (PLAN_CREATE_PATH, PLAN_LIST_PATH) or type(available) is not bool
            or not _task_page_matches(page, advertiser, {path, PLAN_LIST_PATH})
            or tab_id != _browser_tab_id(page)):
        return None
    return marker


def _claim_task_page(context: Any, advertiser_id: str, path: str, *, reuse: bool) -> Any:
    """主体锁持有期间，仅复用本客户端已释放的任务标签。"""
    if reuse:
        from playwright.sync_api import Error as PlaywrightError

        available = []
        for page in context.pages:
            try:
                marker = _owned_task_page_marker(page)
                if (marker is not None and len(marker) == 4 and marker[3] is True
                        and not _confirmed_workbench_advertiser(page)):
                    _check_page_gate(page, "navigate")
                    available.append((page, marker))
            except (PlaywrightError, UploadStopped):
                continue
        if available:
            available.sort(key=lambda item: (item[1][1] != advertiser_id, item[1][2] != path))
            page, marker = available[0]
            _set_task_page_available(page, marker[1], marker[2], False)
            for extra, _ in available[1:]:
                with suppress(PlaywrightError):
                    extra.close()
            return page
    return new_budgeted_page(context)

def _load_task_page(page: Any, advertiser_id: str, path: str, workbench: Any | None) -> None:
    target_url = f"https://{QIANCHUAN_HOST}{path}?" + urlencode({"aavid": advertiser_id})
    if page.url == target_url:
        page.reload(wait_until="domcontentloaded", timeout=30_000)
    else:
        page.goto(target_url, wait_until="domcontentloaded", timeout=30_000)
    if path == PLAN_CREATE_PATH and _is_existing_plan_editor(page.url):
        raise UploadStopped("千川进入了已有计划编辑页，请核查该标签", stage="navigate", manual=True)
    if workbench is not None:
        check_qianchuan_task_page(page, advertiser_id, workbench)
        if urlparse(page.url).path == path:
            _set_task_page_available(page, advertiser_id, path, False)


def _workflow_page(context: Any, tab_id: str, reuse_opened_login: bool, advertiser_id: str) -> Any:
    pages = [page for page in context.pages if not page.is_closed()
             and "/openapi/" not in urlparse(page.url).path
             and (is_qianchuan_page(page.url) or is_login_page(page.url)
                  or _is_account_picker(page))]
    if tab_id:
        for page in pages:
            if _browser_tab_id(page) == tab_id:
                return page
        raise UploadStopped("本轮千川标签页已关闭或已离开千川，请重新开始本轮", stage="connect", manual=True)
    workbenches = [(page, _confirmed_workbench_advertiser(page)) for page in pages if _is_shared_workbench(page)]
    confirmed = [page for page, active in workbenches if active == advertiser_id]
    if len(confirmed) > 1:
        raise UploadStopped("已确认的目标千川工作台不唯一，请在共享窗口核对账户", stage="account", manual=True)
    if confirmed:
        return confirmed[0]
    previously_confirmed = [page for page, active in workbenches if active]
    if len(previously_confirmed) == 1:
        return previously_confirmed[0]
    home = [page for page, _ in workbenches if urlparse(page.url).path == "/home"]
    matching_home = [page for page in home if parse_qs(urlparse(page.url).query).get("aavid") == [advertiser_id]]
    if matching_home or home:
        return (matching_home or home)[0]  # URL is only a hint; the actual account card is checked next.
    if reuse_opened_login:
        landing = [page for page in pages if page.url == f"https://{QIANCHUAN_HOST}/dashboard"
                   or is_login_page(page.url) or _is_account_picker(page)]
        if len(landing) == 1:
            return landing[0]
    return new_budgeted_page(context)


def prepare_upload_browser(profile_path: Path, cdp_port: int, qianchuan_account_id: int,
                           advertiser_id: str, douyin_account_id: int = 0,
                           principal_account_id: int = 0, *,
                           workflow_tab_id: str | None = None,
                           reuse_opened_login: bool = False) -> dict[str, Any]:
    if qianchuan_account_id < 1 or not re.fullmatch(r"\d{8,20}", advertiser_id):
        return {"ok": True, "status": "waiting", "stage": "input",
                "manualActionRequired": True, "reason": "千川账号或广告主 ID 无效"}
    tab_result: dict[str, str] = {}
    try:
        from playwright.sync_api import sync_playwright

        port = read_verified_port(profile_path, cdp_port, qianchuan_account_id,
                                  douyin_account_id, principal_account_id)
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{port}", timeout=15_000)
            shared = is_managed_qianchuan_profile(profile_path)
            if workflow_tab_id is None:
                _upload_workbench(browser, advertiser_id, prepare=True, shared=shared)
            else:
                if not shared or len(browser.contexts) != 1:
                    raise UploadStopped("本轮千川标签页必须使用共享登录窗口", stage="connect")
                page = _workflow_page(browser.contexts[0], workflow_tab_id, reuse_opened_login, advertiser_id)
                tab_result["workflowTabId"] = _browser_tab_id(page)
                page.bring_to_front()
                target_url = f"https://{QIANCHUAN_HOST}/home?" + urlencode({"aavid": advertiser_id})
                if not (_is_account_picker(page) or is_login_page(page.url)
                        or _confirmed_workbench_advertiser(page) == advertiser_id
                        or _confirm_shared_workbench(page, advertiser_id)) and page.url != target_url:
                    if is_qianchuan_page(page.url):
                        _check_auth_controls(page, "account")
                    page.goto(target_url, wait_until="domcontentloaded", timeout=30_000)
                target_page = _wait_for_workbench(
                    page, advertiser_id, shared=True, select_account=True, include_login_popups=True)
                target_page.bring_to_front()
                tab_result["workflowTabId"] = _browser_tab_id(target_page)
    except UploadStopped as error:
        return {"ok": True, "status": "waiting", "stage": error.stage,
                "manualActionRequired": error.manual, "reason": str(error), **tab_result}
    except Exception as error:
        return {"ok": True, "status": "waiting", "stage": "connect",
                "reason": str(error) if page_capacity_error(error) else
                    f"千川工作台准备失败（{type(error).__name__}），请检查浏览器连接", **tab_result}
    return {"ok": True, "status": "ready", "stage": "connect", **tab_result}


def _has_upload_action(page: Any) -> bool:
    scope = _upload_dialog(page)
    if any(_named_control(page, label, scope=scope) is not None for label in UPLOAD_LABELS):
        return True
    inputs = scope.locator('input[type="file"]')
    return any(inputs.nth(index).is_visible() for index in range(inputs.count()))


def _upload_dialog(page: Any) -> Any:
    """优先在当前可见的添加视频弹窗/抽屉中定位上传控件。"""
    dialogs = page.get_by_role("dialog")
    visible = [dialogs.nth(index) for index in range(dialogs.count()) if dialogs.nth(index).is_visible()]
    return visible[-1] if visible else page.locator("body")


def _saved_upload_delivery_mode(options: UploadOptions) -> str:
    """只读该千川账户已保存并应用的投放方式；没有记录或没有检查点库时沿用默认控成本投放。"""
    default = "控成本投放"
    if options.checkpoint_db is None:
        return default
    uri = options.checkpoint_db.resolve().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as connection:
            row = connection.execute(
                "SELECT delivery_mode FROM qianchuan_plan_settings WHERE qianchuan_account_id=?",
                (options.qianchuan_account_id,),
            ).fetchone()
    except sqlite3.OperationalError as error:
        if "no such table" in str(error):
            return default
        raise UploadStopped(f"无法只读该千川账户已保存的投放方式：{error}", stage="settings") from error
    except sqlite3.Error as error:
        raise UploadStopped(f"无法只读该千川账户已保存的投放方式：{error}", stage="settings") from error
    if row is None:
        return default
    mode = row[0]
    if mode not in ("控成本投放", "放量投放"):
        raise UploadStopped(f"该千川账户已保存的投放方式无效：{mode!r}，已停止上传，未改选其他投放方式",
                            stage="settings")
    return mode


def _open_material_area(anchor: Any, plan_page: Any, options: UploadOptions) -> None:
    """在本次任务的创编页选定两处商品，再打开上传视频页签。"""
    workbench = anchor if is_managed_qianchuan_profile(options.profile_path) else None
    if workbench is not None:
        if _confirmed_workbench_advertiser(workbench) != options.advertiser_id:
            raise UploadStopped("本次千川账号确认已失效，请重新选择目标账户", stage="account", manual=True)
    elif not _advertiser_matches_page(anchor, options.advertiser_id):
        raise UploadStopped("当前千川浏览器不是目标广告主", stage="navigate", manual=True)
    _load_task_page(plan_page, options.advertiser_id, PLAN_CREATE_PATH, workbench)
    _check_page_gate(plan_page, "navigate")
    if workbench is None:
        plan_page.get_by_text(options.advertiser_id, exact=False).first.wait_for(
            state="visible", timeout=15_000)
    if urlparse(plan_page.url).path != PLAN_CREATE_PATH:
        raise UploadStopped("没有进入商品全域投放创编页", stage="navigate", manual=True)
    # 执行器之间只共享已核对的页面定位；延迟导入避免初始化时循环引用。
    from qianchuan_plan_browser import (
        check_global_delivery, exact, one, select_material_product,
        select_product, select_radio,
    )
    check_qianchuan_task_page(plan_page, options.advertiser_id, workbench)
    check_global_delivery(plan_page)
    exact(plan_page, "添加商品").wait_for(state="visible", timeout=10_000)
    select_product(plan_page, options.product_id, advertiser=options.advertiser_id)
    select_radio(plan_page, _saved_upload_delivery_mode(options))
    exact(plan_page, "自选投放素材").click(timeout=8_000)
    select_material_product(plan_page, options.product_id)
    add_video = exact(plan_page, "添加视频")
    if not add_video.is_enabled():
        raise UploadStopped("素材所属商品选中后仍无法添加视频", stage="navigate")
    add_video.click(timeout=8_000)
    upload_tabs = plan_page.get_by_text("上传视频", exact=True)
    upload_tabs.first.wait_for(state="visible", timeout=15_000)
    upload_tab = one(upload_tabs, "上传视频页签")
    upload_tab.click(timeout=8_000)
    # 弹窗内容异步切换；必须看到上传面板自己的控件后才允许选择本地文件。
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline and not _has_upload_action(plan_page):
        _check_page_gate(plan_page, "file_input")
        time.sleep(0.25)
    if not _has_upload_action(plan_page):
        raise UploadStopped("计划页上传视频页签没有唯一可用的文件入口", stage="file_input")
    check_qianchuan_task_page(plan_page, options.advertiser_id, workbench)


def _finish_task_page(page: Any | None, advertiser_id: str, path: str, *, reuse: bool,
                      submitted: bool, confirmed: bool = False) -> None:
    """释放已安全结束的自动化页，保留人工操作页及结果不明的页面。"""
    if page is None or (submitted and not confirmed):
        return
    try:
        if (page.is_closed() or is_login_page(page.url) or _is_account_picker(page)
                or _is_existing_plan_editor(page.url)):
            return
        if is_qianchuan_page(page.url) and _auth_control_issue(page):
            return
        if reuse and _task_page_matches(page, advertiser_id, {path, PLAN_LIST_PATH}):
            _set_task_page_available(page, advertiser_id, path, True)
        else:
            page.close()
    except Exception:
        pass  # 浏览器断连或关页失败不影响已取得的回执。


def _mark_upload_task_page(page: Any, options: UploadOptions, job_ids: list[int],
                           diagnostic: str = "", *, confirmed: bool = False, stage: str = "") -> None:
    marker = json.loads(_task_page_marker(page, options.advertiser_id, PLAN_CREATE_PATH, available=False))
    marker.append({"jobs": job_ids, "diagnostic": diagnostic, "confirmed": confirmed, "stage": stage})
    page.evaluate("([key, value]) => sessionStorage.setItem(key, value)",
                  [TASK_PAGE_STORAGE_KEY, json.dumps(marker)])


def _upload_task_page_idle(page: Any, *, confirmed: bool, verify_stage: bool, expected_count: int | None) -> bool:
    """需要明确的空上传面板或确认回执，单纯没有进度条不能释放待核查页。"""
    return page.evaluate(r"""([confirmed, verifyStage, expectedCount]) => {
      const visible = el => el.getClientRects().length > 0 && getComputedStyle(el).visibility === 'visible';
      const text = document.body?.innerText || '';
      if (document.readyState !== 'complete' || /正在上传|上传中(?!断)|文件处理中|解析中/.test(text)) return false;
      const active = [...document.querySelectorAll(
        '[role="progressbar"],progress,.oc-upload-table-name-progress,.ovui-spin,[aria-busy="true"]'
      )].some(el => visible(el) && !el.closest('.oc-upload-table-name-progress-success,.ovui-progress--success')
        && !/^100\s*%$/.test(el.innerText?.trim() || ''));
      if (active) return false;
      if (confirmed) return true;
      const panel = [...document.querySelectorAll('[role="dialog"],[class*="drawer"],[class*="Drawer"]')]
        .filter(visible)
        .filter(el => /文件名称/.test(el.innerText) && /点击上传/.test(el.innerText)).at(-1) || document.body;
      const upload = panel?.innerText || '';
      const uploadPanel = /上传视频/.test(text) && /文件名称/.test(upload) && /点击上传/.test(upload);
      if (!uploadPanel) {
        return verifyStage && /添加商品/.test(text) && /添加视频/.test(text) && !/文件名称/.test(text);
      }
      if (/暂无数据/.test(upload) && /已选择\s*0\s*\/\s*\d+/.test(upload)) return true;
      const rows = [...panel.querySelectorAll('tr,[role="row"]')].filter(visible)
        .filter(row => /\.(?:mp4|mov|webm)\b/i.test(row.innerText) ||
          [...row.querySelectorAll('[title]')].some(el => /\.(?:mp4|mov|webm)$/i.test(el.title.trim())));
      return (expectedCount === null ? rows.length > 0 : rows.length === expectedCount)
        && rows.every(row => /上传失败|上传中断|上传成功|100\s*%|(?:素材|视频)[^\n]{0,45}(?:不符合规范|不符合要求|不支持|超过限制|小于要求)/.test(row.innerText)
        || row.querySelector('.oc-upload-table-name-progress-success,.ovui-progress--success'));
    }""", [confirmed, verify_stage, expected_count]) is True


def _upload_transfer_in_progress(page: Any) -> bool:
    return page.evaluate(r"""() => {
      const visible = el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible';
      const panel = [...document.querySelectorAll('[role="dialog"],[class*="drawer"],[class*="Drawer"]')]
        .filter(visible).filter(el => /文件名称|点击上传|上传视频/.test(el.innerText)).at(-1) || document.body;
      if (!/已选择\s*\d+\s*\/|点击上传|文件名称/.test(panel.innerText)) return false;
      return /正在上传|上传中(?!断)|文件处理中|解析中/.test(panel.innerText) ||
        [...panel.querySelectorAll('[role="progressbar"],progress,.oc-upload-table-name-progress')]
          .some(el => visible(el) && !el.closest('.oc-upload-table-name-progress-success,.ovui-progress--success')
            && !/上传失败|上传中断|不符合规范|不符合要求/.test(el.closest('tr,[role="row"]')?.innerText || '')
            && !/^100\s*%$/.test(el.innerText?.trim() || ''));
    }""") is True


def _upload_page_checkpoints_saved(connection: sqlite3.Connection, checkpoint_db: Path,
                                   principal_id: int, advertiser_id: str, saved: dict) -> bool:
    ids, diagnostic = saved.get("jobs"), saved.get("diagnostic")
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 10
            or any(type(job) is not int or job <= 0 for job in ids) or len(set(ids)) != len(ids)
            or not isinstance(diagnostic, str) or not diagnostic):
        return False
    path = Path(diagnostic)
    root = (checkpoint_db.parent / "diagnostics" / "qianchuan-upload").resolve()
    if path.suffix != ".json" or path.resolve().parent != root or not path.is_file():
        return False
    placeholders = ",".join("?" for _ in ids)
    count = connection.execute(f"""SELECT COUNT(*) FROM qianchuan_upload_jobs j
        WHERE j.principal_account_id=? AND j.advertiser_id=?
        AND j.id IN ({placeholders}) AND EXISTS (SELECT 1 FROM qianchuan_upload_events e
            WHERE e.job_id=j.id AND e.reason=? AND (
                (j.submit_attempted=1 AND ((j.status='succeeded' AND j.remote_material_id<>'') OR j.status='needs_review'))
                OR (j.status='queued' AND j.submit_attempted=0 AND EXISTS (
                    SELECT 1 FROM qianchuan_upload_events r WHERE r.job_id=j.id
                    AND r.id>e.id AND r.stage='manual_review' AND r.outcome='queued'
                ))
            ))""",
        (principal_id, advertiser_id, *ids, f"浏览器诊断文件：{diagnostic}"),
    ).fetchone()[0]
    return count == len(ids)


def _release_saved_upload_task_pages(context: Any, connection: sqlite3.Connection,
                                     checkpoint_db: Path, principal_id: int, *,
                                     target: tuple[int, str, int, int, str] | None = None) -> dict:
    from playwright.sync_api import Error as PlaywrightError

    released = waiting = active = parked = unverified = 0
    for page in context.pages:
        marker = None
        try:
            marker = _owned_task_page_marker(page)
            if marker is None or marker[2] != PLAN_CREATE_PATH or marker[3] is not False:
                continue
            _check_page_gate(page, "upload_page_cleanup")
            if _upload_transfer_in_progress(page):
                active += 1
                continue
            saved = marker[4] if len(marker) == 5 else None
            if not isinstance(saved, dict) and target is None:
                continue
            advertiser, path = marker[1:3]
            checkpoints_saved = isinstance(saved, dict) and _upload_page_checkpoints_saved(
                connection, checkpoint_db, principal_id, advertiser, saved)
            stage = saved.get("stage") if checkpoints_saved else None
            confirmed = checkpoints_saved and saved.get("confirmed") is True
            releasable = confirmed or stage in ("upload_wait", "upload_refill", "submit", "verify")
            idle_options = {
                "confirmed": confirmed,
                "verify_stage": not releasable or stage in ("submit", "verify"),
                "expected_count": len(saved["jobs"]) if releasable else None,
            }
            settled = False
            if (releasable or target is not None) and _upload_task_page_idle(page, **idle_options):
                page.wait_for_timeout(250)
                settled = (_owned_task_page_marker(page) == marker
                           and _upload_task_page_idle(page, **idle_options))
            if not settled or not releasable:
                waiting += 1
                if not settled:
                    unverified += 1
                continue
            _check_page_gate(page, "upload_page_cleanup")
            if not confirmed:
                parked += 1
                continue
            _set_task_page_available(page, advertiser, path, True)
            released += 1
        except (OSError, PlaywrightError, UploadStopped):
            if marker is not None and len(marker) == 5:
                waiting += 1
            unverified += 1
    result = {"ok": True, "released": released, "waiting": waiting, "active": active, "parked": parked}
    if target is not None:
        pending = connection.execute(
            """SELECT 1 FROM qianchuan_upload_jobs
               WHERE account_id=? AND product_id=? AND qianchuan_account_id=?
                 AND principal_account_id=? AND advertiser_id=? AND remote_material_id=''
                 AND (status='uploading' OR (submit_attempted=1 AND status IN ('queued', 'needs_review')))
               LIMIT 1""", target,
        ).fetchone() is not None
        result.update(targetUploadPending=pending, canStartFresh=not (active or unverified or pending))
    return result


def release_saved_upload_task_pages(profile: Path, port: int, qc_id: int, principal_id: int,
                                    checkpoint_db: Path, *, account_id: int = 0, product_id: str = "",
                                    advertiser_id: str = "") -> dict:
    from playwright.sync_api import sync_playwright

    verified_port = read_verified_port(profile, port, qc_id, principal_account_id=principal_id)
    if principal_id < 1 or profile.name.lower() != f"{PRINCIPAL_PROFILE_PREFIX}{principal_id}":
        raise UploadStopped("只回收已核对主体的千川上传页", stage="upload_page_cleanup")
    target = None
    if account_id or product_id or advertiser_id:
        if account_id < 1 or not re.fullmatch(r"\d{8,20}", product_id) or not re.fullmatch(r"\d{8,20}", advertiser_id):
            raise UploadStopped("重新上传前必须核对商品和广告主", stage="upload_page_cleanup")
        target = (account_id, product_id, qc_id, principal_id, advertiser_id)
    uri = checkpoint_db.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as connection, sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{verified_port}", timeout=15_000)
        if len(browser.contexts) != 1:
            raise UploadStopped("千川浏览器上下文不唯一，暂不回收上传页", stage="upload_page_cleanup")
        return _release_saved_upload_task_pages(browser.contexts[0], connection, checkpoint_db, principal_id, target=target)


def _file_input(page: Any) -> Any | None:
    all_inputs = _upload_dialog(page).locator('input[type="file"]')
    candidates = []
    for index in range(all_inputs.count()):
        item = all_inputs.nth(index)
        accept = (item.get_attribute("accept") or "").lower()
        if not accept or "video" in accept or "mp4" in accept:
            candidates.append(item)
    if len(candidates) > 1:
        raise UploadStopped(f"页面有 {len(candidates)} 个视频文件控件，无法唯一定位", stage="file_input")
    return candidates[0] if candidates else None


def _is_large_file_transfer_error(error: BaseException) -> bool:
    return bool(re.search(
        r"cannot transfer files larger than 50\s*mb|larger than 50\s*mb",
        str(error),
        flags=re.IGNORECASE,
    ))



@dataclass
class _FileHandoffLog:
    attempt: int = 0
    context: dict[str, Any] = field(default_factory=dict)
    stages: list[dict[str, Any]] = field(default_factory=list)


_FILE_HANDOFF_LOG: ContextVar[_FileHandoffLog | None] = ContextVar("file_handoff_log", default=None)
# Windows 助手 stdout 协议。未知回复只记录固定状态，原始回复仍用于原有分支判断。
_HELPER_REPLIES = {
    "READY", "BUSY", "FILLED", "OPENED", "BAD_PATHS", "NO_BROWSER", "NO_CHROME_PATH",
    "MULTI_DIALOG", "NO_DIALOG", "DIALOG_MISMATCH", "FOREGROUND_LOST", "PATH_NOT_WRITTEN",
    "BAD_OPEN_CMD", "OPEN_VERIFY_FAILED", "DIALOG_REMAINED", "ERROR",
}


def _upload_diagnostic_ids(options: UploadOptions) -> dict[str, int | str]:
    account_ids = {"qianchuanAccountId": options.qianchuan_account_id, "accountId": options.account_id}
    identifiers: dict[str, int | str] = {key: value for key, value in account_ids.items()
                                        if type(value) is int and value > 0}
    if isinstance(options.advertiser_id, str) and re.fullmatch(r"[0-9]{8,20}", options.advertiser_id):
        identifiers["advertiserId"] = options.advertiser_id
    if isinstance(options.product_id, str) and re.fullmatch(r"[0-9]{1,30}", options.product_id):
        identifiers["productId"] = options.product_id
    return identifiers


def _begin_file_handoff_attempt(chunk: list[UploadOptions], kind: str) -> None:
    log = _FILE_HANDOFF_LOG.get()
    if log is None:
        return
    log.attempt += 1
    log.context = {
        **_upload_diagnostic_ids(chunk[0]),
        "attempt": log.attempt,
        "attemptKind": kind,
        "jobIds": [item.job_id for item in chunk if type(item.job_id) is int and item.job_id > 0],
        "assetCount": len(chunk),
    }
    _log_file_handoff_stage(handoff_path="choose_files", step="attempt", result="started")


def _helper_reply_token(value: str) -> str:
    text = (value or "").strip()
    return text if text in _HELPER_REPLIES else ("UNEXPECTED_REPLY" if text else "NO_REPLY")


def _log_file_handoff_stage(*, handoff_path: str, step: str, result: str, **extra: Any) -> None:
    """记录文件交接阶段。沿用 stderr 进度通道，不污染 stdout 终态 JSON。"""
    log = _FILE_HANDOFF_LOG.get()
    if log is None:
        return
    record: dict[str, Any] = {
        "tag": "qianchuan-file-handoff",
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        **log.context,
        "handoffPath": handoff_path,
        "step": step,
        "result": result,
    }
    for key in ("readyReply", "postClickReply"):
        if isinstance(extra.get(key), str):
            record[key] = _helper_reply_token(extra[key])
    for key in ("helperStarted", "helperReady", "uploadClicked", "dialogMatched", "pathWritten", "stopNoFallback"):
        if type(extra.get(key)) is bool:
            record[key] = extra[key]
    if extra.get("method") == "playwright":
        record["method"] = "playwright"
    log.stages.append(record)
    with suppress(OSError, ValueError):
        print(json.dumps(record, ensure_ascii=False), file=sys.stderr, flush=True)


def _attach_file_handoff_stages(result: dict[str, Any]) -> dict[str, Any]:
    log = _FILE_HANDOFF_LOG.get()
    if log is not None and log.stages:
        result["fileHandoffStages"] = list(log.stages)
    return result


def _requires_local_cdp(paths: list[Path]) -> bool:
    """总大小超过 Playwright 传输上限时，在本机浏览器内设置文件。"""
    total_size = 0
    for path in paths:
        try:
            total_size += path.stat().st_size
            if total_size > FILE_TRANSFER_LIMIT_BYTES:
                return True
        except OSError:
            # 输入校验会在真正上传前报告文件不存在；这里不吞掉后续的
            # Playwright/CDP 错误，便于旧测试控件和诊断路径继续工作。
            continue
    return False


def _set_files_via_local_cdp(page: Any, element_handle: Any, paths: list[Path],
                             before_write: Callable[[], None] | None = None) -> None:
    """在本机浏览器上通过 CDP 设置文件，绕过 Playwright 远程传输 50 MB 限制。

    仅在浏览器和客户端位于同一台电脑时可用；远程浏览器会抛出原始异常，
    由上层把任务保留为待核查，避免把传输失败误记成上传成功。
    """
    _log_file_handoff_stage(
        handoff_path="local_cdp", step="enter", result="started",
    )
    marker = f"touguang-file-input-{uuid.uuid4().hex}"
    element_handle.evaluate(
        "(element, value) => element.setAttribute('data-touguang-file-input', value)",
        marker,
    )
    session = None
    try:
        session = page.context.new_cdp_session(page)
        document = session.send("DOM.getDocument", {"depth": -1, "pierce": True})
        root_node_id = int(document["root"]["nodeId"])
        selector = f'[data-touguang-file-input="{marker}"]'
        match = session.send("DOM.querySelector", {"nodeId": root_node_id, "selector": selector})
        node_id = int(match.get("nodeId") or 0)
        if node_id <= 0:
            _log_file_handoff_stage(
                handoff_path="local_cdp", step="locate_input", result="failed",
                pathWritten=False,
            )
            raise RuntimeError("CDP 未找到千川视频文件控件")
        if before_write is not None:
            before_write()
        session.send("DOM.setFileInputFiles", {
            "nodeId": node_id,
            "files": [str(path) for path in paths],
        })
        _log_file_handoff_stage(
            handoff_path="local_cdp", step="set_files", result="ok",
            pathWritten=True,
        )
    finally:
        try:
            element_handle.evaluate(
                "element => element.removeAttribute('data-touguang-file-input')"
            )
        except Exception:
            pass
        if session is not None:
            try:
                session.detach()
            except Exception:
                pass


def _set_file_input_files(page: Any, file_input: Any, paths: list[Path], timeout: int,
                          before_write: Callable[[], None] | None = None) -> str:
    _log_file_handoff_stage(
        handoff_path="file_input", step="enter", result="started",
    )
    if len(paths) > 1 and not file_input.evaluate("(input) => input.multiple"):
        _log_file_handoff_stage(
            handoff_path="file_input", step="validate_multiple", result="failed",
        )
        raise UploadStopped("千川上传控件当前不允许多选", stage="file_input", manual=True)
    if _requires_local_cdp(paths):
        element_handle = file_input.element_handle()
        if element_handle is None:
            _log_file_handoff_stage(
                handoff_path="file_input", step="prefer_local_cdp", result="failed",
                pathWritten=False,
            )
            raise RuntimeError("大文件上传需要本机 CDP，但未找到视频文件控件")
        _log_file_handoff_stage(
            handoff_path="file_input", step="prefer_local_cdp", result="delegate",
        )
        _set_files_via_local_cdp(page, element_handle, paths, before_write)
        return "local_cdp"
    try:
        if before_write is not None:
            before_write()
        file_input.set_input_files(
            [str(path) for path in paths] if len(paths) > 1 else str(paths[0]),
            timeout=timeout,
        )
        _log_file_handoff_stage(
            handoff_path="file_input", step="set_input_files", result="ok",
            method="playwright", pathWritten=True,
        )
        return "playwright"
    except Exception as error:
        if not _is_large_file_transfer_error(error):
            _log_file_handoff_stage(
                handoff_path="file_input", step="set_input_files", result="failed",
                pathWritten=False,
            )
            raise
        element_handle = file_input.element_handle()
        if element_handle is None:
            _log_file_handoff_stage(
                handoff_path="file_input", step="fallback_local_cdp", result="failed",
                pathWritten=False,
            )
            raise
        _log_file_handoff_stage(
            handoff_path="file_input", step="fallback_local_cdp", result="delegate",
        )
        _set_files_via_local_cdp(page, element_handle, paths, before_write)
        return "local_cdp"


def _set_file_chooser_files(page: Any, chooser: Any, paths: list[Path], timeout: int,
                          before_write: Callable[[], None] | None = None) -> str:
    _log_file_handoff_stage(
        handoff_path="file_chooser", step="enter", result="started",
    )
    if len(paths) > 1 and not chooser.is_multiple():
        _log_file_handoff_stage(
            handoff_path="file_chooser", step="validate_multiple", result="failed",
        )
        raise UploadStopped("千川文件选择器当前不允许多选", stage="file_input", manual=True)
    if _requires_local_cdp(paths):
        element_handle = getattr(chooser, "element", None)
        if element_handle is None:
            _log_file_handoff_stage(
                handoff_path="file_chooser", step="prefer_local_cdp", result="failed",
                pathWritten=False,
            )
            raise RuntimeError("大文件上传需要本机 CDP，但文件选择器没有关联控件")
        _log_file_handoff_stage(
            handoff_path="file_chooser", step="prefer_local_cdp", result="delegate",
        )
        _set_files_via_local_cdp(page, element_handle, paths, before_write)
        return "local_cdp"
    try:
        if before_write is not None:
            before_write()
        chooser.set_files(
            [str(path) for path in paths] if len(paths) > 1 else str(paths[0]),
            timeout=timeout,
        )
        _log_file_handoff_stage(
            handoff_path="file_chooser", step="set_files", result="ok",
            method="playwright", pathWritten=True,
        )
        return "playwright"
    except Exception as error:
        if not _is_large_file_transfer_error(error):
            _log_file_handoff_stage(
                handoff_path="file_chooser", step="set_files", result="failed",
                pathWritten=False,
            )
            raise
        element_handle = getattr(chooser, "element", None)
        if element_handle is None:
            _log_file_handoff_stage(
                handoff_path="file_chooser", step="fallback_local_cdp", result="failed",
                pathWritten=False,
            )
            raise
        _log_file_handoff_stage(
            handoff_path="file_chooser", step="fallback_local_cdp", result="delegate",
        )
        _set_files_via_local_cdp(page, element_handle, paths, before_write)
        return "local_cdp"


def _choose_files_from_upload_control(page: Any, trigger: Any, paths: list[Path],
                                      mark_selection_started: Callable[[], None]) -> str | None:
    """从实际点击触发的 Windows 或浏览器文件选择器交接素材。"""
    _log_file_handoff_stage(
        handoff_path="upload_control", step="enter", result="started",
    )
    if _choose_files_in_windows_dialog(page, trigger, paths, mark_selection_started):
        _log_file_handoff_stage(
            handoff_path="windows_file_dialog", step="path_selected", result="ok",
        )
        return "windows_file_dialog"
    _log_file_handoff_stage(
        handoff_path="local_cdp", step="fallback_after_windows", result="started",
    )
    session = page.context.new_cdp_session(page)
    events: list[dict[str, Any]] = []
    session.on("Page.fileChooserOpened", lambda event: events.append(event))
    try:
        session.send("Page.enable")
        session.send("Page.setInterceptFileChooserDialog", {"enabled": True})
        trigger.click(timeout=5_000)
        _log_file_handoff_stage(
            handoff_path="local_cdp", step="click_upload", result="clicked",
            uploadClicked=True,
        )
        deadline = time.monotonic() + 5
        while not events and time.monotonic() < deadline:
            page.wait_for_timeout(50)
        if not events:
            _log_file_handoff_stage(
                handoff_path="local_cdp", step="file_chooser_event", result="none",
                uploadClicked=True, pathWritten=False,
            )
            return None
        if len(events) != 1 or not events[0].get("backendNodeId"):
            _log_file_handoff_stage(
                handoff_path="local_cdp", step="file_chooser_event", result="failed",
                dialogMatched=False,
            )
            raise UploadStopped("上传入口未返回唯一可核对的文件控件", stage="file_input", manual=True)
        chooser = events[0]
        if len(paths) > 1 and chooser.get("mode") != "selectMultiple":
            _log_file_handoff_stage(
                handoff_path="local_cdp", step="validate_multiple", result="failed",
            )
            raise UploadStopped("千川文件选择器当前不允许多选", stage="file_input", manual=True)
        node = {"backendNodeId": chooser["backendNodeId"]}
        control = session.send("DOM.describeNode", node)["node"]
        attributes = control.get("attributes", [])
        fields = dict(zip(attributes[::2], attributes[1::2]))
        accept = fields.get("accept", "").lower()
        if (control.get("nodeName", "").lower() != "input" or fields.get("type", "").lower() != "file"
                or (accept and "video" not in accept and "mp4" not in accept)):
            _log_file_handoff_stage(
                handoff_path="local_cdp", step="validate_control", result="failed",
                dialogMatched=False,
            )
            raise UploadStopped("本次文件选择器不是千川视频上传控件", stage="file_input", manual=True)
        mark_selection_started()
        session.send("DOM.setFileInputFiles", {**node, "files": [str(path) for path in paths]})
        _log_file_handoff_stage(
            handoff_path="local_cdp", step="set_files", result="ok",
            dialogMatched=True, pathWritten=True,
        )
        return "local_cdp"
    finally:
        with suppress(Exception):
            session.send("Page.setInterceptFileChooserDialog", {"enabled": False})
        with suppress(Exception):
            session.detach()

def _choose_files_in_windows_dialog(page: Any, trigger: Any, paths: list[Path],
                                    mark_selection_started: Callable[[], None]) -> bool:
    _log_file_handoff_stage(
        handoff_path="windows_file_dialog", step="enter", result="started",
    )
    if sys.platform != "win32":
        _log_file_handoff_stage(
            handoff_path="windows_file_dialog", step="platform_check", result="skip",
            helperStarted=False,
        )
        return False
    helper = Path(__file__).parent / "resources" / "qianchuan_upload_file_dialog.ps1"
    browser = page.context.browser
    if browser is None or not helper.is_file():
        _log_file_handoff_stage(
            handoff_path="windows_file_dialog", step="helper_available", result="skip",
            helperStarted=False,
        )
        return False
    session = None
    try:
        session = browser.new_browser_cdp_session()
        processes = session.send("SystemInfo.getProcessInfo")["processInfo"]
        browser_ids = [int(process["id"]) for process in processes if process["type"] == "browser"]
        if len(browser_ids) != 1 or browser_ids[0] <= 0:
            _log_file_handoff_stage(
                handoff_path="windows_file_dialog", step="browser_id", result="skip",
                helperStarted=False,
            )
            return False
        page.bring_to_front()
        paths_to_open = [str(path.resolve(strict=True)) for path in paths]
        helper_process = subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(helper)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", creationflags=subprocess.CREATE_NO_WINDOW,
        )
        _log_file_handoff_stage(
            handoff_path="windows_file_dialog", step="helper_start", result="ok",
            helperStarted=True,
        )
    except (OSError, RuntimeError, KeyError, ValueError):
        _log_file_handoff_stage(
            handoff_path="windows_file_dialog", step="helper_start", result="skip",
            helperStarted=False,
        )
        return False
    finally:
        if session is not None:
            with suppress(Exception):
                session.detach()

    replies: queue.Queue[str] = queue.Queue()

    def read_replies() -> None:
        try:
            for line in helper_process.stdout:
                replies.put(line.strip())
        except (OSError, ValueError):
            # 无法读取助手回复时仍按原有空回复处理，不把线程异常写入 stderr。
            pass
        finally:
            replies.put("")

    def send_command(value: str) -> None:
        helper_process.stdin.write(value + "\n")
        helper_process.stdin.flush()

    def reply(timeout: float) -> str:
        try:
            return replies.get(timeout=timeout)
        except queue.Empty:
            return ""

    reader = threading.Thread(target=read_replies, daemon=True)
    reader.start()
    clicked = False
    try:
        send_command(json.dumps({"browserId": browser_ids[0], "paths": paths_to_open}))
        ready = reply(10)
        _log_file_handoff_stage(
            handoff_path="windows_file_dialog", step="helper_ready",
            result="ok" if ready == "READY" else ("busy" if ready == "BUSY" else "not_ready"),
            helperStarted=True, helperReady=(ready == "READY"),
            readyReply=ready,
        )
        if ready == "BUSY":
            raise UploadStopped("目标千川窗口已有文件选择框，请核对后继续", stage="file_input", manual=True)
        if ready != "READY":
            # 点击前未就绪：返回否，调用方仍可改走本机 CDP。
            return False
        clicked = True
        trigger.click(timeout=5_000, no_wait_after=True)
        _log_file_handoff_stage(
            handoff_path="windows_file_dialog", step="click_upload", result="clicked",
            uploadClicked=True, helperReady=True,
        )
        filled = reply(14)
        dialog_matched = (True if filled in {"FILLED", "PATH_NOT_WRITTEN", "FOREGROUND_LOST"} else
                          False if filled in {"NO_DIALOG", "DIALOG_MISMATCH", "MULTI_DIALOG"} else None)
        _log_file_handoff_stage(
            handoff_path="windows_file_dialog", step="after_click",
            result="ok" if filled == "FILLED" else "failed",
            uploadClicked=True, postClickReply=filled,
            dialogMatched=dialog_matched,
            pathWritten=filled == "FILLED",
            stopNoFallback=True,
        )
        if filled != "FILLED":
            # 已经点击之后失败：直接停止，不再试第二条路。
            raise UploadStopped("点击上传后未能核对本次千川文件选择框和素材路径", stage="file_input", manual=True)
        if len(paths) > 1:
            file_input = _file_input(page)
            if file_input is not None and not file_input.evaluate("(input) => input.multiple"):
                _log_file_handoff_stage(
                    handoff_path="windows_file_dialog", step="validate_multiple", result="failed",
                )
                raise UploadStopped("千川上传控件当前不允许多选", stage="file_input", manual=True)
        mark_selection_started()
        send_command("OPEN")
        opened = reply(12)
        _log_file_handoff_stage(
            handoff_path="windows_file_dialog", step="open_confirm",
            result="ok" if opened == "OPENED" else "failed",
            postClickReply=opened, pathWritten=True, dialogMatched=True,
        )
        if opened != "OPENED":
            raise UploadStopped("Windows 未确认文件选择框已完成交接", stage="file_input", manual=True)
        return True
    except OSError as error:
        if not clicked:
            _log_file_handoff_stage(
                handoff_path="windows_file_dialog", step="os_error_before_click", result="skip",
                helperStarted=True, uploadClicked=False,
            )
            return False
        _log_file_handoff_stage(
            handoff_path="windows_file_dialog", step="os_error_after_click", result="failed",
            uploadClicked=True, stopNoFallback=True,
        )
        raise UploadStopped("Windows 文件选择交接中断", stage="file_input", manual=True) from error
    finally:
        with suppress(OSError):
            helper_process.stdin.close()
        try:
            helper_process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            helper_process.kill()
            helper_process.wait(timeout=3)
        reader.join(timeout=1)
        helper_process.stdout.close()

def _choose_files(page: Any, paths: list[Path], file_timeout_ms: int,
                  mark_selection_started: Callable[[], None]) -> str:
    _log_file_handoff_stage(
        handoff_path="choose_files", step="enter", result="started",
    )
    upload_control = _named_control(page, "点击上传", scope=_upload_dialog(page))
    if upload_control is not None:
        method = _choose_files_from_upload_control(page, upload_control, paths, mark_selection_started)
        if method is not None:
            return method
        file_input = _file_input(page)
        if file_input is None:
            raise UploadStopped("「点击上传」后没有出现可用的文件选择器或视频控件", stage="file_input")
        return _set_file_input_files(page, file_input, paths, file_timeout_ms, mark_selection_started)

    file_input = _file_input(page)
    if file_input is not None:
        return _set_file_input_files(page, file_input, paths, file_timeout_ms, mark_selection_started)
    # 千川视频库先弹上传窗口，“上传视频”抽屉内的“点击上传”才打开原生文件选择器。
    trigger = next((control for label in UPLOAD_LABELS[1:]
                    if (control := _named_control(page, label)) is not None), None)
    if trigger is None:
        raise UploadStopped("素材页没有可唯一定位的上传入口", stage="file_input")
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    try:
        with page.expect_file_chooser(timeout=5_000) as chooser:
            trigger.click(timeout=5_000)
    except PlaywrightTimeoutError as error:
        # 有些版本点击后只打开弹窗，未立即弹原生文件选择器。
        file_input = _file_input(page)
        if file_input is not None:
            return _set_file_input_files(page, file_input, paths, file_timeout_ms, mark_selection_started)
        inner_trigger = _named_control(page, "点击上传", scope=_upload_dialog(page))
        if inner_trigger is None:
            raise UploadStopped(f"点击上传入口后未出现文件控件：{error}", stage="file_input") from error
        method = _choose_files_from_upload_control(page, inner_trigger, paths, mark_selection_started)
        if method is None:
            raise UploadStopped("上传弹窗未打开文件选择器", stage="file_input") from error
        return method
    # 已收到文件选择事件后若设置文件失败，不再尝试第二次，避免重复上传。
    return _set_file_chooser_files(page, chooser.value, paths, file_timeout_ms, mark_selection_started)


def _choose_file(page: Any, options: UploadOptions, mark_selection_started: Callable[[], None]) -> str:
    _begin_file_handoff_attempt([options], "initial")
    return _choose_files(page, [options.asset_path], options.upload_timeout_s * 1_000, mark_selection_started)


def _upload_ready(page: Any, asset_path: Path) -> tuple[bool, str]:
    text = _page_text(page)
    if FAIL_TEXT.search(text):
        return False, "页面提示上传失败或网络中断"
    name_visible = asset_path.name in text or asset_path.stem in text
    success_visible = bool(SUCCESS_TEXT.search(text))
    hundred_percent = bool(re.search(r"(?:^|\s)100\s*%", text))
    if name_visible and (success_visible or hundred_percent):
        return True, "页面显示文件名和上传完成标记"
    # 实页上传完成时仅显示绿色完成图标；“确定”此前保持禁用。
    confirm = _one_visible(page.get_by_role("button", name="确定", exact=True))
    one_selected = re.search(r"已选择\s*1\s*/\s*[1-9]\d*", text)
    if name_visible and one_selected and confirm is not None and confirm.is_enabled():
        return True, "页面显示文件名且上传窗口允许确认"
    return False, "上传中或未出现文件名与完成标记"


def _wait_upload_ready(page: Any, options: UploadOptions) -> None:
    # 文件选择后页面可能短暂重绘，单次 body 读取超时不代表上传失败。
    # 只在原任务的等待窗口内重读页面，不重新选择文件或发起第二次上传。
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    deadline = time.monotonic() + options.upload_timeout_s
    while time.monotonic() < deadline:
        try:
            _check_page_gate(page, "upload_wait")
            ready, note = _upload_ready(page, options.asset_path)
        except PlaywrightTimeoutError:
            time.sleep(1)
            continue
        if ready:
            return
        if note.startswith("页面提示"):
            raise UploadStopped(note, stage="upload_wait", manual=True)
        time.sleep(1)
    raise UploadStopped(f"等待上传完成超时 {options.upload_timeout_s} 秒", stage="upload_wait", manual=True)


def _fill_name(page: Any, name: str) -> bool:
    selectors = (
        'input[placeholder*="素材名称"]', 'input[placeholder="名称"]',
        'input[aria-label="素材名称"]', 'textarea[placeholder*="素材名称"]',
    )
    for selector in selectors:
        target = _one_visible(page.locator(selector))
        if target is None:
            continue
        target.fill(name, timeout=5_000)
        if target.input_value() != name:
            raise UploadStopped("素材名称填写后回读不一致", stage="name")
        return True
    # Some layouts keep the filename and never expose a material-name control.
    return False


def _json_remote_id(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    for key in ("materialId", "material_id", "creativeId", "creative_id"):
        value = payload.get(key)
        if REMOTE_ID.fullmatch(str(value or "")):
            return str(value)
    for key in ("data", "result"):
        found = _json_remote_id(payload.get(key))
        if found:
            return found
    return None


def _successful_write_payload(response: Any) -> dict[str, Any] | None:
    request = response.request
    if request.method.upper() not in {"POST", "PUT"} or not 200 <= response.status < 300:
        return None
    if not is_qianchuan_page(response.url) or not WRITE_ENDPOINT.search(urlparse(response.url).path):
        return None
    try:
        payload = response.json()
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    code = payload.get("code", payload.get("err_no", payload.get("status")))
    if code is not None and code not in (0, "0", 200, "200"):
        return None
    if code is None and payload.get("success") is not True:
        return None
    return payload


def confirmed_response_id(responses: list[Any]) -> tuple[str | None, str | None]:
    """只认可提交/创建类响应，不把分片上传或预签名 ID 当成素材 ID。"""
    for response in responses:
        remote_id = _json_remote_id(_successful_write_payload(response))
        if remote_id:
            return remote_id, response.url
    return None, None


def _wait_confirmation(page: Any, responses: list[Any], options: UploadOptions) -> tuple[str | None, str | None]:
    """仅从本次上传后的成功响应取得素材 ID；同名旧素材不能充当回执。"""
    deadline = time.monotonic() + options.result_timeout_s
    while time.monotonic() < deadline:
        _check_page_gate(page, "verify")
        text = _page_text(page)
        if FAIL_TEXT.search(text):
            raise UploadStopped("千川返回上传/提交失败，需核对是否已创建素材", stage="verify", manual=True)
        remote_id, endpoint = confirmed_response_id(responses)
        same_material_visible = (
            options.asset_name in text or options.asset_path.name in text or options.asset_path.stem in text
        )
        if remote_id and same_material_visible:
            return remote_id, endpoint
        time.sleep(1)
    return None, None


def _upload_diagnostic_result(result: dict[str, Any]) -> dict[str, Any]:
    """只复制可供定位的结构化字段，业务返回中的原始文案留给原调用方。"""
    flags = ("ok", "submitAttempted", "manualActionRequired", "verificationNameApplied", "transferFailureSaved")
    safe = {key: result[key] for key in flags if type(result.get(key)) is bool}
    if type(result.get("jobId")) is int and result["jobId"] > 0:
        safe["jobId"] = result["jobId"]
    status, stage = result.get("status"), result.get("stage")
    if isinstance(status, str) and status in {
        "succeeded", "partial", "needs_review", "failed", "rejected_quality", "queued", "waiting", "retry_wait",
    }:
        safe["status"] = status
    if isinstance(stage, str) and stage in {
        "input", "profile", "locate", "account", "connect", "navigate", "file_input", "upload_wait", "name",
        "submit", "verify", "upload_resume", "upload_resume_missing", "upload_refill", "upload_transfer",
    }:
        safe["stage"] = stage
    if isinstance(result.get("items"), list):
        safe["items"] = [_upload_diagnostic_result(item) for item in result["items"] if isinstance(item, dict)]
    return safe


def _save_evidence(page: Any | None, options: UploadOptions, result: dict[str, Any],
                   endpoint: str | None = None, *, upload_jobs: list[int] | None = None) -> dict[str, Any]:
    try:
        options.diagnostics_dir.mkdir(parents=True, exist_ok=True)
        stem = f"qianchuan-upload-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
        screenshot = options.diagnostics_dir / f"{stem}.png"
        diagnostic = options.diagnostics_dir / f"{stem}.json"
        if page is not None:
            try:
                page.screenshot(path=str(screenshot), full_page=True, timeout=8_000)
                result["screenshotPath"] = str(screenshot)
            except Exception:
                pass  # 浏览器断连时无法截图，仍保留诊断 JSON。
        details: dict[str, Any] = {
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            **_upload_diagnostic_ids(options),
            "responseObserved": bool(endpoint),
            "result": _upload_diagnostic_result(result),
        }
        _attach_file_handoff_stages(details)
        if page is not None:
            try:
                ready_state = page.evaluate("document.readyState")
                if ready_state in ("loading", "interactive", "complete"):
                    details["readyState"] = ready_state
            except Exception:
                details["pageReadError"] = "浏览器断连或页面已关闭"
        result["diagnosticPath"] = str(diagnostic)
        diagnostic.write_text(json.dumps(details, ensure_ascii=False, indent=2), encoding="utf-8")
        if page is not None and upload_jobs:
            _mark_upload_task_page(page, options, upload_jobs, str(diagnostic),
                                    confirmed=result["status"] == "succeeded",
                                    stage=str(result.get("stage", "")))
            result["uploadTaskParked"] = True
    except Exception as error:
        result["reason"] = f"{result.get('reason', '')}；诊断或上传标签检查点保存失败：{error}"
    return result


def upload_material(options: UploadOptions) -> dict[str, Any]:
    stage = "input"
    page = playwright = None
    submitted = confirmed = False
    reuse = False
    transfer_method: str | None = None

    def save_result(result: dict, endpoint: str | None = None) -> dict:
        _attach_file_handoff_stages(result)
        if reuse and submitted and options.checkpoint_db is not None:
            return _save_evidence(page, options, result, endpoint, upload_jobs=[options.job_id])
        if endpoint is not None:
            return _save_evidence(page, options, result, endpoint)
        return _save_evidence(page, options, result)

    handoff_log = _FILE_HANDOFF_LOG.set(_FileHandoffLog())
    try:
        _validate(options)
        port = read_verified_port(options.profile_path, options.cdp_port,
                                  options.qianchuan_account_id, options.douyin_account_id,
                                  options.principal_account_id)
        # 延迟导入使输入校验/协议单测不依赖本机安装 Playwright 浏览器。
        from playwright.sync_api import sync_playwright

        playwright = sync_playwright().start()
        stage = "connect"
        browser = playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{port}", timeout=15_000)
        if options.prepared_workbench:
            anchor = _upload_workbench(browser, options.advertiser_id,
                                       shared=is_managed_qianchuan_profile(options.profile_path))
        else:
            anchor = _select_page(browser, options.advertiser_id)
            _check_page_gate(anchor, stage)
        workbench = anchor if is_managed_qianchuan_profile(options.profile_path) else None
        reuse = workbench is not None
        responses: list[Any] = []
        stage = "navigate"
        page = _claim_task_page(anchor.context, options.advertiser_id, PLAN_CREATE_PATH, reuse=reuse)
        _open_material_area(anchor, page, options)
        if workbench is None and options.advertiser_id and not _advertiser_matches_page(page, options.advertiser_id):
            raise UploadStopped("素材页未显示目标千川广告主，已停止文件选择", stage="navigate")
        page.on("response", lambda response: responses.append(response))
        _delay(options)
        # 计划页的同名行未必属于当前商品，不能凭文件名冒充本次上传回执。
        responses.clear()  # 不把打开计划页时的旧响应当成本次上传回执。
        stage = "file_input"
        # 找不到控件时明确未提交；真正设置文件前开始保守隔离窗口。
        def mark_selection_started() -> None:
            nonlocal submitted
            if submitted:
                return
            if workbench is not None:
                check_qianchuan_task_page(page, options.advertiser_id, workbench)
            if options.checkpoint_db is not None:
                from db import connect
                from qianchuan_upload import mark_upload_handoff

                with connect(options.checkpoint_db) as db:
                    mark_upload_handoff(
                        db, options.job_id, options.asset_name, options.account_id,
                        options.qianchuan_account_id, options.product_id, options.asset_path,
                        options.advertiser_id,
                    )
            submitted = True
            if reuse and options.checkpoint_db is not None:
                _mark_upload_task_page(page, options, [options.job_id])
        transfer_method = _choose_file(page, options, mark_selection_started)
        stage = "upload_wait"
        _wait_upload_ready(page, options)
        _delay(options)
        stage = "name"
        verification_name_applied = _fill_name(page, options.asset_name)
        _delay(options)
        stage = "submit"
        # 这里只能确认“上传视频”弹窗；绝不触碰计划页的“发布计划”。
        control = _one_visible(page.get_by_role("button", name="确定", exact=True))
        if control is None or not control.is_enabled():
            raise UploadStopped("上传视频弹窗没有唯一可确认的确定按钮", stage="submit", manual=True)
        if options.checkpoint_db is not None:
            responses.clear()
        if workbench is not None:
            check_qianchuan_task_page(page, options.advertiser_id, workbench)
        control.click(timeout=5_000)
        stage = "verify"
        remote_id, endpoint = _wait_confirmation(page, responses, options)
        if remote_id:
            result = _result("succeeded", "千川上传结果已确认", stage, submitted, remote_id)
            result["fileTransferMethod"] = transfer_method
            result["verificationNameApplied"] = verification_name_applied is True
            confirmed = True
            return save_result(result, endpoint)
        reason = "素材文件已交给千川，但未回读到明确的远端素材 ID；恢复连接后继续核验"
        result = _result("needs_review", reason, stage, submitted)
        result["fileTransferMethod"] = transfer_method
        return save_result(result)
    except UploadStopped as error:
        status = "needs_review" if submitted else "failed"
        result = _result(status, str(error), error.stage, submitted)
        result["manualActionRequired"] = error.manual
        result["fileTransferMethod"] = transfer_method
        return save_result(result)
    except Exception as error:
        status = "needs_review" if submitted or page_capacity_error(error) else "failed"
        result = _result(status, f"千川上传在 {stage} 阶段异常：{error}", stage, submitted)
        result["fileTransferMethod"] = transfer_method
        return save_result(result)
    finally:
        _FILE_HANDOFF_LOG.reset(handoff_log)
        _finish_task_page(page, options.advertiser_id, PLAN_CREATE_PATH, reuse=reuse,
                          submitted=submitted, confirmed=confirmed and not (reuse and options.checkpoint_db))
        if playwright is not None:
            playwright.stop()


def _upload_row_matches(row: dict[str, Any], name: str) -> bool:
    names = (name, Path(name).stem)
    return (any(label.strip() in names for label in row["labels"]) or
            any(re.search(rf"(?<![\w.-]){re.escape(value)}(?![\w.-])", row["text"]) for value in names))


def _batch_upload_rows(scope: Any) -> Any:
    return scope.locator('tr:visible, [role="row"]:visible')


UPLOAD_SELECTED_COUNT = re.compile(r"已选择\s*(\d+)\s*/\s*[1-9]\d*")


def _batch_upload_panel(page: Any) -> Any | None:
    """按选中计数、文件列表和确定按钮定位同一个抽屉，可以没有 dialog 标识。"""
    counter = page.get_by_text(re.compile(rf"^{UPLOAD_SELECTED_COUNT.pattern}\s*[:：]?$")).filter(visible=True)
    if counter.count() != 1:
        return None
    confirm = page.get_by_role("button", name="确定", exact=True).filter(visible=True)
    rows = _batch_upload_rows(page)
    dialog = counter.locator("xpath=ancestor::*[@role='dialog' or self::dialog]").filter(
        has=confirm,
    ).filter(has=rows).last
    if dialog.count() == 1:
        return dialog

    # 没有角色标识时要求计数与按钮同处底栏，避免把创编页上的其他确定按钮当成上传按钮。
    ancestors = "xpath=ancestor::*[not(self::body or self::html)]"
    footer = counter.locator(ancestors).filter(has=confirm, has_not=rows).last
    panel = footer.locator(ancestors).filter(has=rows).last
    return panel if panel.count() == 1 else None


def _upload_row_done(row: dict[str, Any]) -> bool:
    return bool(row["done"] or SUCCESS_TEXT.search(row["text"]) or re.search(r"(?:^|\s)100\s*%", row["text"]))


def _wait_full_batch_round(page: Any, options: list[UploadOptions], deadline: float, *,
                          wait_for_active: bool = True) -> dict[str, str]:
    """以逐条完成、规格拒绝或传输失败为准，仍有明确进度就继续等待。"""
    while True:
        _check_page_gate(page, "upload_refill")
        scope = _batch_upload_panel(page)
        rows = _batch_upload_rows(scope).evaluate_all(f"rows => rows.map({BATCH_UPLOAD_ROW})") if scope is not None else []
        complete: set[str] = set()
        rejected: dict[str, str] = {}
        for item in options:
            name = item.asset_path.name
            matches = [row for row in rows if _upload_row_matches(row, name)]
            if len(matches) > 1:
                raise UploadStopped(f"上传面板出现多条同名文件：{name}，需核查", stage="upload_refill", manual=True)
            if not matches:
                continue
            row = matches[0]
            rejection = UPLOAD_SPEC_REJECTION.search(row["text"])
            transfer_error = UPLOAD_TRANSFER_FAILURE.search(row["text"])
            done = _upload_row_done(row)
            if rejection and not done:
                rejected[name] = rejection.group().strip()[:250]
            elif transfer_error and not done:
                rejected[name] = transfer_error.group()
            elif FAIL_TEXT.search(row["text"]) or rejection:
                raise UploadStopped(f"{name} 的上传结果需核查", stage="upload_refill", manual=True)
            elif done:
                complete.add(name)
        selected = UPLOAD_SELECTED_COUNT.findall(scope.inner_text(timeout=5_000)) if scope is not None else []
        if len(complete) + len(rejected) == len(options) and selected == [str(len(complete))]:
            return rejected
        if time.monotonic() >= deadline and not (wait_for_active and _upload_transfer_in_progress(page)):
            break
        page.wait_for_timeout(350)
    raise UploadStopped("未能确认每条素材的上传结果和选中数量，保留当前面板", stage="upload_refill", manual=True)


def _remove_rejected_upload_row(page: Any, name: str,
                                failure_pattern: re.Pattern[str] = UPLOAD_SPEC_REJECTION) -> None:
    scope = _batch_upload_panel(page)
    if scope is None:
        raise UploadStopped("未能确认上传视频抽屉，暂不删除文件", stage="upload_refill", manual=True)
    handles = _batch_upload_rows(scope).element_handles()
    matches = [row for row in handles if _upload_row_matches(row.evaluate(BATCH_UPLOAD_ROW), name)]
    if len(matches) != 1:
        raise UploadStopped(f"无法唯一定位被拒文件 {name}", stage="upload_refill", manual=True)
    row = matches[0]
    details = row.evaluate(BATCH_UPLOAD_ROW)
    controls = [control for control in row.query_selector_all('text="删除"') if control.is_visible()]
    if (not _upload_row_matches(details, name) or _upload_row_done(details) or
            not failure_pattern.search(details["text"]) or len(controls) != 1):
        raise UploadStopped(f"被拒文件 {name} 的行状态或删除控件已变化", stage="upload_refill", manual=True)
    controls[0].click(timeout=5_000)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        rows = _batch_upload_rows(scope).evaluate_all(f"rows => rows.map({BATCH_UPLOAD_ROW})")
        if (not any(_upload_row_matches(current, name) for current in rows) and
                UPLOAD_SELECTED_COUNT.search(scope.inner_text(timeout=3_000))):
            return
        page.wait_for_timeout(150)
    raise UploadStopped(f"未确认被拒文件 {name} 已从本轮移除", stage="upload_refill", manual=True)


def _named_material_ids(value: Any, names: dict[str, str], found: dict[str, set[str]]) -> None:
    if isinstance(value, list):
        for item in value:
            _named_material_ids(item, names, found)
    elif isinstance(value, dict):
        code = value.get("code", value.get("err_no"))
        if code not in (None, 0, "0", 200, "200") or value.get("success") is False:
            return
        keys = ("fileName", "file_name", "filename", "materialName", "material_name",
                "originName", "originalFileName", "original_file_name", "name", "title")
        exact = {names[name.casefold()] for key in keys
                 if isinstance(name := value.get(key), str) and name.casefold() in names}
        remote = {str(value[key]) for key in ("materialId", "material_id", "creativeId", "creative_id")
                  if key in value and re.fullmatch(r"\d{8,20}", str(value[key]))}
        if len(exact) == 1:
            found.setdefault(next(iter(exact)), set()).update(remote)
        for child in value.values():
            if isinstance(child, (dict, list)):
                _named_material_ids(child, names, found)


def _batch_receipts(page: Any, responses: list[Any], complete: set[str], timeout: int) -> dict[str, str]:
    from playwright.sync_api import Error as PlaywrightError

    names = {alias.casefold(): name for name in complete for alias in (name, Path(name).stem)}
    found: dict[str, set[str]] = {}
    ids: dict[str, str] = {}
    cursor = 0
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pending = responses[cursor:]
        cursor += len(pending)
        for response in pending:
            payload = _successful_write_payload(response)
            if payload is not None:
                _named_material_ids(payload, names, found)
        ids = {name: next(iter(values)) for name, values in found.items() if len(values) == 1}
        ids = {name: remote_id for name, remote_id in ids.items()
               if sum(remote_id in values for values in found.values()) == 1}
        if set(ids) == complete:
            break
        try:
            _check_page_gate(page, "verify")
        except (UploadStopped, PlaywrightError):
            break  # 已确认的文件结果仍须保存，其余文件保留待核查。
        time.sleep(1)
    return ids


def _resume_saved_upload_panel(workbench: Any, options: UploadOptions) -> tuple[Any, list[UploadOptions]]:
    from db import connect
    from qianchuan_upload import legacy_upload_batches, resume_upload_batch

    target = (options.account_id, options.product_id, options.qianchuan_account_id,
              options.principal_account_id, options.advertiser_id)
    matches = []
    found_target = False
    with connect(options.checkpoint_db) as connection:
        legacy = legacy_upload_batches(connection, target)
        for candidate in workbench.context.pages:
            marker = _owned_task_page_marker(candidate)
            if (marker is None or marker[1:4] != [options.advertiser_id, PLAN_CREATE_PATH, False]
                    or not _task_page_matches(candidate, options.advertiser_id, {PLAN_CREATE_PATH})):
                continue
            product = candidate.get_by_text(re.compile(rf"^ID\s*[:：]\s*{re.escape(options.product_id)}$"))
            visible_products = _visible_count(product)
            if not visible_products:
                continue
            found_target = True
            if visible_products != 1:
                continue
            check_qianchuan_task_page(candidate, options.advertiser_id, workbench)
            panel = _batch_upload_panel(candidate)
            if panel is None or not _one_visible(panel.get_by_role("button", name="确定", exact=True)):
                continue
            rows = _batch_upload_rows(panel).evaluate_all(f"rows => rows.map({BATCH_UPLOAD_ROW})")
            candidates = [marker[4]] if len(marker) == 5 else legacy
            for saved in candidates:
                if not isinstance(saved, dict) or saved.get("confirmed") is True:
                    continue
                job_ids, diagnostic = saved.get("jobs"), saved.get("diagnostic")
                stage = saved.get("stage", "upload_wait" if len(marker) == 4 else "")
                if (not isinstance(job_ids, list) or stage not in ("upload_wait", "upload_refill")
                        or (stage == "upload_wait" and len(job_ids) != 10)):
                    continue
                if not _upload_page_checkpoints_saved(connection, options.checkpoint_db, options.principal_account_id,
                                                      options.advertiser_id, saved):
                    continue
                try:
                    jobs = resume_upload_batch(connection, job_ids, target, diagnostic)
                except ValueError:
                    continue
                originals = [replace(options, job_id=job["id"], asset_path=Path(job["filePath"]),
                                     asset_name=job["verificationName"]) for job in jobs]
                names = [item.asset_path.name for item in originals]
                file_rows = [row for row in rows if any(_upload_row_matches(row, name) for name in names)
                             or re.search(r"删除|\.(?:mp4|mov|webm)\b", row["text"], re.I)]
                if (len(file_rows) == len(names) and len({name.casefold() for name in names}) == len(names)
                        and all(sum(_upload_row_matches(row, name) for row in file_rows) == 1 for name in names)
                        and all(sum(_upload_row_matches(row, name) for name in names) == 1 for row in file_rows)):
                    matches.append((candidate, marker, saved, originals))
    if len(matches) != 1:
        stage = "upload_resume" if found_target else "upload_resume_missing"
        raise UploadStopped("未找到唯一可续传的原上传面板，请核对原商品与素材", stage=stage, manual=True)
    page, marker, saved, originals = matches[0]
    _wait_full_batch_round(page, originals, time.monotonic() + 2, wait_for_active=False)
    check_qianchuan_task_page(page, options.advertiser_id, workbench)
    if _owned_task_page_marker(page) != marker:
        raise UploadStopped("原上传面板检查点已变化", stage="upload_resume", manual=True)
    with connect(options.checkpoint_db) as connection:
        resume_upload_batch(connection, saved["jobs"], target, saved["diagnostic"], activate=True)
    return page, originals


def upload_material_batch(options_list: list[UploadOptions], *, fill_to_ten: bool = False,
                          replacement_ids: list[int] | None = None,
                          resume_saved_panel: bool = False) -> dict[str, Any]:
    """同一商品在计划页一次选择多文件，确认一次并逐条收集素材 ID。"""
    if not 1 <= len(options_list) <= 10:
        return {"ok": False, "status": "failed", "items": []}
    first = options_list[0]
    options_list = [] if resume_saved_panel else list(options_list)
    page = playwright = None
    handed_off: set[int] = set()
    removed: dict[int, str] = {}
    transfer_failures: dict[int, dict[str, Any]] = {}
    verification_name_applied = False
    stage = "input"
    handoff_log = _FILE_HANDOFF_LOG.set(_FileHandoffLog())
    try:
        target = (first.profile_path, first.cdp_port, first.account_id, first.qianchuan_account_id, first.principal_account_id,
                  first.advertiser_id, first.product_id, first.checkpoint_db)
        names = {item.asset_path.stem.casefold() for item in options_list}
        if (first.checkpoint_db is None or not is_managed_qianchuan_profile(first.profile_path)
                or len(names) != len(options_list) or len({item.job_id for item in options_list}) != len(options_list)):
            raise UploadStopped("批量素材缺少共享会话或唯一任务和文件名", stage=stage)
        for item in options_list:
            _validate(item)
            if (item.profile_path, item.cdp_port, item.account_id, item.qianchuan_account_id, item.principal_account_id,
                    item.advertiser_id, item.product_id, item.checkpoint_db) != target:
                raise UploadStopped("批量素材必须属于同一账号、广告主和商品", stage=stage)
        from db import connect
        from qianchuan_upload import (
            claim_upload_refills, mark_batch_upload_handoff, record_removed_transfer_failure, reject_batch_video_spec,
        )
        from playwright.sync_api import sync_playwright

        stage = "connect"
        port = read_verified_port(first.profile_path, first.cdp_port, first.qianchuan_account_id,
                                  principal_account_id=first.principal_account_id)
        playwright = sync_playwright().start()
        browser = playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{port}", timeout=15_000)
        workbench = _upload_workbench(browser, first.advertiser_id, shared=True)
        if resume_saved_panel:
            stage = "upload_resume"
            page, options_list = _resume_saved_upload_panel(workbench, first)
            handed_off.update(item.job_id for item in options_list)
            first = options_list[0]
        else:
            stage = "navigate"
            page = _claim_task_page(workbench.context, first.advertiser_id, PLAN_CREATE_PATH, reuse=True)
            _open_material_area(workbench, page, first)
            stage = "file_input"
        responses: list[Any] = []
        page.on("response", lambda response: responses.append(response))

        def choose(chunk: list[UploadOptions], kind: str, mark_retry_handoff: Callable[[], None] | None = None) -> None:
            _begin_file_handoff_attempt(chunk, kind)
            for item in chunk:
                _validate(item)

            def mark_handoff() -> None:
                chunk_ids = {item.job_id for item in chunk}
                check_qianchuan_task_page(page, first.advertiser_id, workbench)
                if mark_retry_handoff:
                    mark_retry_handoff()
                if chunk_ids <= handed_off:
                    return
                with connect(first.checkpoint_db) as connection:
                    mark_batch_upload_handoff(
                        connection, [(item.job_id, item.asset_name, item.asset_path) for item in chunk],
                        first.account_id, first.qianchuan_account_id, first.product_id, first.advertiser_id,
                    )
                if not handed_off:
                    responses.clear()
                handed_off.update(chunk_ids)
                _mark_upload_task_page(page, first, sorted(handed_off))

            _choose_files(page, [item.asset_path for item in chunk], first.upload_timeout_s * 1_000, mark_handoff)

        if not resume_saved_panel:
            choose(options_list, "initial")
        stage = "upload_refill"
        active = list(options_list)
        while active or fill_to_ten:
            failures = _wait_full_batch_round(page, active, time.monotonic() + first.upload_timeout_s) if active else {}
            retry_in_panel = []
            failed_transfer_names = {name.casefold(): name for name, reason in failures.items()
                                     if reason in ("上传失败", "上传中断")}
            receipt_candidates: dict[str, set[str]] = {}
            if failed_transfer_names:
                for response in responses:
                    payload = _successful_write_payload(response)
                    if payload is not None:
                        _named_material_ids(payload, failed_transfer_names, receipt_candidates)
            for item in active:
                name = item.asset_path.name
                reason = failures.get(name)
                if not reason:
                    continue
                check_qianchuan_task_page(page, first.advertiser_id, workbench)
                if name.casefold() not in failed_transfer_names:
                    _remove_rejected_upload_row(page, item.asset_path.name)
                    with connect(first.checkpoint_db) as connection:
                        reject_batch_video_spec(connection, item.job_id, item.asset_name, reason)
                    removed[item.job_id] = reason
                    continue
                if receipt_candidates.get(name):
                    raise UploadStopped(f"{name} 同时出现失败和远端回执，保留待核查", stage=stage, manual=True)
                _remove_rejected_upload_row(page, name, UPLOAD_TRANSFER_FAILURE)
                with connect(first.checkpoint_db) as connection:
                    outcome = record_removed_transfer_failure(connection, item.job_id, item.asset_name, reason)
                if outcome["outcome"] == "same_panel":
                    retry_in_panel.append(item)
                else:
                    transfer_failures[item.job_id] = outcome["job"]
                    handed_off.discard(item.job_id)
            active = [item for item in active if item.job_id not in removed and item.job_id not in transfer_failures]
            if retry_in_panel:
                retry_started = False

                def mark_retry_handoff() -> None:
                    nonlocal retry_started
                    retry_started = True

                try:
                    choose(retry_in_panel, "reselect", mark_retry_handoff)
                except UploadStopped as error:
                    if retry_started or error.stage != "file_input":
                        raise
                    # A failed row was removed, and the replacement picker never received the file.
                    for item in retry_in_panel:
                        with connect(first.checkpoint_db) as connection:
                            outcome = record_removed_transfer_failure(
                                connection, item.job_id, item.asset_name, f"原上传面板无法重新选文件：{error}")
                        transfer_failures[item.job_id] = outcome["job"]
                        handed_off.discard(item.job_id)
                    active = [item for item in active if item.job_id not in transfer_failures]
                else:
                    continue
            if not fill_to_ten or len(active) == 10:
                break
            with connect(first.checkpoint_db) as connection:
                jobs = claim_upload_refills(connection, first.job_id, tuple(item.job_id for item in active),
                                            replacement_ids or [],
                                            {item.asset_path.stem.casefold() for item in options_list},
                                            10 - len(active))
            if not jobs:
                raise UploadStopped(f"本轮已有 {len(active)}/10 条已选中，可用替补不足，已保留上传面板",
                                    stage="upload_refill", manual=True)
            chunk = [replace(first, job_id=job["id"], asset_path=Path(job["filePath"]),
                             asset_name=job["verificationName"]) for job in jobs]
            options_list.extend(chunk)
            active.extend(chunk)
            choose(chunk, "replacement")
        complete = {item.asset_path.name for item in active}
        if not complete:
            raise UploadStopped("本轮没有待确认的合格素材", stage="upload_transfer")
        discarded_names = {item.asset_path.name for item in options_list
                           if item.job_id in removed or item.job_id in transfer_failures}
        if _wait_full_batch_round(page, active, time.monotonic(), wait_for_active=False):
            raise UploadStopped("已选素材状态发生变化，请核对上传抽屉", stage="upload_refill", manual=True)
        scope = _batch_upload_panel(page)
        if scope is None:
            raise UploadStopped("没有唯一可核对的上传视频抽屉", stage="upload_refill", manual=True)
        if discarded_names:
            rows = _batch_upload_rows(scope).evaluate_all(f"rows => rows.map({BATCH_UPLOAD_ROW})")
            if any(_upload_row_matches(row, name) for row in rows for name in discarded_names):
                raise UploadStopped("上传面板重新显示已移除的失败项，先核对当前选择", stage="upload_refill", manual=True)
        single = len(options_list) == 1
        if single:
            stage = "name"
            verification_name_applied = _fill_name(scope, active[0].asset_name)
        stage = "submit"
        check_qianchuan_task_page(page, first.advertiser_id, workbench)
        confirm = _one_visible(scope.get_by_role("button", name="确定", exact=True))
        if confirm is None or not confirm.is_enabled():
            raise UploadStopped("没有唯一可用的批量上传确认按钮", stage=stage, manual=True)
        if single:
            responses.clear()
        confirm.click(timeout=5_000)
        stage = "verify"
        confirm.wait_for(state="hidden", timeout=15_000)
        if single:
            remote_id, _ = _wait_confirmation(page, responses, active[0])
            receipts = {active[0].asset_path.name: remote_id} if remote_id else {}
        else:
            receipts = _batch_receipts(page, responses, complete, first.result_timeout_s)
        items = []
        for option in options_list:
            name = option.asset_path.name
            remote_id = receipts.get(name)
            reason = ("千川上传结果已确认" if remote_id else
                      "本次上传未回读到与此文件唯一对应的素材 ID，先核对平台回执")
            if option.job_id in removed:
                result = _result("rejected_quality", removed[option.job_id], "upload_wait", True)
            elif option.job_id in transfer_failures:
                job = transfer_failures[option.job_id]
                result = {**_result(job["status"], job["reason"], "upload_transfer", False), "transferFailureSaved": True}
            else:
                result = _result("succeeded" if remote_id else "needs_review", reason, stage, True, remote_id)
            items.append({"jobId": option.job_id, "assetName": option.asset_name,
                          "verificationNameApplied": verification_name_applied, **result})
        full_result = len(receipts) == 10 if fill_to_ten else not removed and not transfer_failures
        status = ("succeeded" if len(receipts) == len(complete) and full_result
                  else "partial" if receipts else "needs_review")
        return _save_evidence(page, first, {"ok": bool(receipts), "status": status, "stage": stage, "items": items},
                              upload_jobs=sorted(handed_off.difference(removed)))
    except Exception as error:
        if isinstance(error, UploadStopped):
            stage = error.stage
        reason = str(error)
        manual = isinstance(error, UploadStopped) and error.manual
        status = "needs_review" if handed_off or page_capacity_error(error) else "failed"
        items = [{"jobId": item.job_id, "assetName": item.asset_name, "manualActionRequired": manual,
                  "verificationNameApplied": verification_name_applied,
                  **(_result("rejected_quality", removed[item.job_id], "upload_wait", True) if item.job_id in removed else
                     {**_result(transfer_failures[item.job_id]["status"], transfer_failures[item.job_id]["reason"],
                                "upload_transfer", False), "transferFailureSaved": True}
                     if item.job_id in transfer_failures else
                     _result("needs_review" if item.job_id in handed_off else "failed", reason, stage, item.job_id in handed_off))}
                 for item in options_list]
        return _save_evidence(page, first, {"ok": False, "status": status, "stage": stage, "reason": reason,
                                           "manualActionRequired": manual, "items": items},
                              upload_jobs=sorted(handed_off.difference(removed)) or None)
    finally:
        _FILE_HANDOFF_LOG.reset(handoff_log)
        _finish_task_page(page, first.advertiser_id, PLAN_CREATE_PATH, reuse=True, submitted=bool(handed_off))
        if playwright is not None:
            playwright.stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="通过 Step 11 千川专属 Chrome 只执行一次素材上传")
    parser.add_argument("upload", choices=["prepare-upload", "upload", "batch-upload", "release-upload-pages"])
    parser.add_argument("--profile-path", type=Path, required=True)
    parser.add_argument("--cdp-port", type=int, required=True)
    parser.add_argument("--qianchuan-account-id", type=int, required=True)
    parser.add_argument("--advertiser-id", default="")
    parser.add_argument("--principal-account-id", type=int, default=0)
    parser.add_argument("--douyin-account-id", type=int, default=0)
    parser.add_argument("--asset-path", type=Path)
    parser.add_argument("--asset-name", default="")
    parser.add_argument("--product-id", default="")
    parser.add_argument("--batch-assets-json", default="[]")
    parser.add_argument("--fill-to-ten", action="store_true")
    parser.add_argument("--resume-saved-panel", action="store_true")
    parser.add_argument("--replacement-ids-json", default="[]")
    parser.add_argument("--checkpoint-db", type=Path)
    parser.add_argument("--job-id", type=int, default=0)
    parser.add_argument("--account-id", type=int, default=0)
    parser.add_argument("--diagnostics-dir", type=Path)
    parser.add_argument("--prepared-workbench", action="store_true")
    parser.add_argument("--workflow-tab-id")
    parser.add_argument("--reuse-opened-login", action="store_true")
    parser.add_argument("--min-delay-ms", type=int, default=800)
    parser.add_argument("--max-delay-ms", type=int, default=2_000)
    parser.add_argument("--upload-timeout-s", type=int, default=600)
    parser.add_argument("--result-timeout-s", type=int, default=120)
    args = parser.parse_args(argv)
    if args.upload == "release-upload-pages":
        if args.checkpoint_db is None:
            parser.error("回收上传标签必须提供 --checkpoint-db")
        try:
            result = release_saved_upload_task_pages(args.profile_path, args.cdp_port, args.qianchuan_account_id,
                                                     args.principal_account_id, args.checkpoint_db,
                                                     account_id=args.account_id, product_id=args.product_id,
                                                     advertiser_id=args.advertiser_id)
        except Exception as error:
            result = {"ok": False, "reason": str(error)}
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return 0
    if args.upload == "prepare-upload":
        result = prepare_upload_browser(args.profile_path, args.cdp_port, args.qianchuan_account_id,
                                        args.advertiser_id, args.douyin_account_id,
                                        args.principal_account_id,
                                        workflow_tab_id=args.workflow_tab_id,
                                        reuse_opened_login=args.reuse_opened_login)
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return 0
    if args.diagnostics_dir is None:
        parser.error("上传执行必须提供 --diagnostics-dir")
    if args.upload == "upload" and args.asset_path is None:
        parser.error("单条上传必须提供 --asset-path")
    if args.upload == "batch-upload":
        try:
            assets = json.loads(args.batch_assets_json)
            if not isinstance(assets, list) or not 1 <= len(assets) <= 10:
                raise ValueError("本轮初始素材数量无效")
            replacements = json.loads(args.replacement_ids_json)
            if (not isinstance(replacements, list) or len(replacements) > 500 or
                    any(type(item) is not int or item <= 0 for item in replacements)):
                raise ValueError("补位任务 ID 列表无效")
            options_list = [UploadOptions(
                profile_path=args.profile_path, cdp_port=args.cdp_port,
                qianchuan_account_id=args.qianchuan_account_id,
                asset_path=Path(item["filePath"]), asset_name=item["materialName"],
                diagnostics_dir=args.diagnostics_dir, min_delay_ms=args.min_delay_ms,
                max_delay_ms=args.max_delay_ms, upload_timeout_s=args.upload_timeout_s,
                result_timeout_s=args.result_timeout_s, advertiser_id=args.advertiser_id,
                principal_account_id=args.principal_account_id,
                douyin_account_id=args.douyin_account_id,
                product_id=str(item.get("productId", args.product_id)), checkpoint_db=args.checkpoint_db,
                job_id=int(item["jobId"]), account_id=args.account_id, prepared_workbench=args.prepared_workbench)
                for item in assets]
        except (ValueError, TypeError, KeyError) as error:
            parser.error(f"批量素材参数无效：{error}")
        if args.resume_saved_panel and not args.fill_to_ten:
            parser.error("续传原面板必须按 10 条合格素材确认")
        result = (upload_material_batch(options_list, fill_to_ten=True, replacement_ids=replacements,
                                        **({"resume_saved_panel": True} if args.resume_saved_panel else {}))
                  if args.fill_to_ten else upload_material_batch(options_list))
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return 0
    options = UploadOptions(
        profile_path=args.profile_path, cdp_port=args.cdp_port,
        qianchuan_account_id=args.qianchuan_account_id,
        asset_path=args.asset_path, asset_name=args.asset_name,
        diagnostics_dir=args.diagnostics_dir,
        min_delay_ms=args.min_delay_ms, max_delay_ms=args.max_delay_ms,
        upload_timeout_s=args.upload_timeout_s, result_timeout_s=args.result_timeout_s,
        advertiser_id=args.advertiser_id, douyin_account_id=args.douyin_account_id,
        principal_account_id=args.principal_account_id,
        product_id=args.product_id, checkpoint_db=args.checkpoint_db,
        job_id=args.job_id, account_id=args.account_id, prepared_workbench=args.prepared_workbench,
    )
    result = upload_material(options)
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    # 计划页会按模块名导入 UploadStopped，复用脚本中的同一个异常类型。
    sys.modules["qianchuan_browser"] = sys.modules[__name__]
    sys.exit(main())
