#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""向已有千川商品全域计划追加一条素材；保存结果必须回读原计划。"""
from __future__ import annotations

try:
    from .browser_page_budget import new_budgeted_page
except ImportError:
    from browser_page_budget import new_budgeted_page

import argparse
import json
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

from playwright.sync_api import sync_playwright

from db import emit
from qianchuan_browser import (
    UploadStopped, check_qianchuan_task_page, is_managed_qianchuan_profile, read_verified_port,
    require_confirmed_qianchuan_workbench,
)
from qianchuan_plan import SUPPLEMENT_TARGET, check_supplement
from qianchuan_plan_browser import CREATE_PATH, exact, one, video_drawer


def job_data(db_path: Path, supplement_id: int, dry_run: bool, session_started_at: str) -> dict:
    uri = db_path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=15)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        job = check_supplement(db, supplement_id, session_started_at, appending=not dry_run)
        plan = db.execute("SELECT applied_material_ids_json FROM qianchuan_plan_jobs WHERE id=?",
                          (job["plan_job_id"],)).fetchone()
        uploads = db.execute("""SELECT material_name FROM qianchuan_upload_jobs
            WHERE remote_material_id=? AND account_id=? AND qianchuan_account_id=? AND principal_account_id=?
            AND advertiser_id=? AND product_id=? AND status='succeeded'""",
            (job["remote_material_id"], job["account_id"], job["qianchuan_account_id"],
             job["principal_account_id"], job["advertiser_id"], job["product_id"])).fetchall()
        if len(uploads) != 1 or not str(uploads[0]["material_name"] or "").strip():
            raise ValueError("待追加素材缺少唯一可核对的千川上传记录")
        return {**job, "applied_material_ids_json": plan["applied_material_ids_json"],
                "material_name": uploads[0]["material_name"]}


def edit_url(job: dict) -> str:
    return "https://qianchuan.jinritemai.com" + CREATE_PATH + "?" + urlencode({
        "aavid": job["advertiser_id"], "adId": job["remote_plan_id"], "type": "edit"})


def read_verified_edit(page, job: dict, workbench=None) -> list[str]:
    observations: set[tuple[str, ...]] = set()

    def capture(response):
        location = urlparse(response.url)
        if (location.hostname != "qianchuan.jinritemai.com" or
                location.path != "/ad/api/creation/v1/ad/adDetail" or not response.ok):
            return
        try:
            requested = parse_qs(location.query).get("adId")
            if response.request.frame != page.main_frame or (requested and requested != [str(job["remote_plan_id"])]):
                return
            payload = response.json()
            details = payload["data"]["adDetailInfo"]["createMultiProductsCreative"]
            if payload.get("code") not in (None, 0, "0") or len(details) != 1:
                return
            videos = details[0]["createCreativeInfo"]["proceduralCreative"]["videoMaterial"]
            found = [str(video["legoMid"]) for video in videos]
            if found and all(re.fullmatch(r"\d{8,20}", value) for value in found):
                observations.add(tuple(found))
        except (KeyError, TypeError, ValueError, IndexError):
            pass

    page.on("response", capture)
    try:
        page.goto(edit_url(job), wait_until="domcontentloaded", timeout=45_000)
        advertiser = str(job["advertiser_id"])
        parsed = urlparse(page.url)
        query = parse_qs(parsed.query)
        if (parsed.hostname != "qianchuan.jinritemai.com" or parsed.path != CREATE_PATH
                or query.get("aavid") != [advertiser] or query.get("adId") != [str(job["remote_plan_id"])]
                or query.get("type") != ["edit"]):
            raise UploadStopped("未进入指定原计划的编辑页", stage="plan")
        if workbench is None:
            page.get_by_text(advertiser, exact=False).first.wait_for(state="visible", timeout=25_000)
        check_qianchuan_task_page(page, advertiser, workbench)
        try:
            page.wait_for_function(
                r"id => new RegExp('(^|[^0-9])' + id + '([^0-9]|$)').test(document.body.innerText)",
                arg=str(job["product_id"]), timeout=20_000)
        except Exception as error:
            raise UploadStopped("原计划的商品 ID 不匹配或详情未加载", stage="plan") from error
        label = one(page.get_by_text("计划名称", exact=True), "计划名称标签")
        name = one(label.locator("xpath=ancestor::*[.//input][1]").locator("input"), "计划名称输入框")
        if name.input_value() != job["plan_name"]:
            raise UploadStopped("原计划名称不匹配", stage="plan")
        deadline = time.monotonic() + 12
        while not observations and time.monotonic() < deadline:
            page.wait_for_timeout(400)
        if len(observations) != 1:
            raise UploadStopped("原计划未回读到唯一素材 ID 列表", stage="plan")
        ids = list(next(iter(observations)))
        if len(ids) != len(set(ids)):
            raise UploadStopped("原计划素材 ID 重复，无法核对唯一素材 ID 列表", stage="plan")
        count = re.search(r"视频\s*[（(]\s*(\d+)\s*[）)]", page.locator("body").inner_text())
        if not count or int(count.group(1)) != len(ids):
            raise UploadStopped("原计划素材 ID 与页面视频数量不一致", stage="plan")
        return ids
    finally:
        page.remove_listener("response", capture)


def append_material(db_path: Path, supplement_id: int, profile_path: Path, port: int,
                    diagnostics_dir: Path, douyin_account_id: int = 0,
                    dry_run: bool = False, session_started_at: str = "") -> dict:
    try:
        job = job_data(db_path, supplement_id, dry_run, session_started_at)
    except ValueError as error:
        return {"ok": True, "status": "deferred", "submitAttempted": False, "reason": str(error)}
    advertiser_id = str(job["advertiser_id"])
    material_id = str(job["remote_material_id"])
    submitted = False
    screenshot = diagnostics_dir / f"supplement-{supplement_id}.png"
    try:
        if douyin_account_id and douyin_account_id != int(job["account_id"]):
            raise UploadStopped("浏览器资料与素材所属账号不一致", stage="profile")
        read_verified_port(profile_path, port, int(job["qianchuan_account_id"]),
                           douyin_account_id, int(job["principal_account_id"]))
        diagnostics_dir.mkdir(parents=True, exist_ok=True)
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{port}", timeout=60_000)
            if len(browser.contexts) != 1:
                raise UploadStopped("千川浏览器上下文不唯一", stage="connect")
            context = browser.contexts[0]
            workbench = (require_confirmed_qianchuan_workbench(context, advertiser_id)
                         if is_managed_qianchuan_profile(profile_path) else None)
            page = new_budgeted_page(context)
            try:
                before = read_verified_edit(page, job, workbench)
                applied = set(json.loads(job["applied_material_ids_json"] or "[]"))
                if not applied.issubset(before):
                    raise UploadStopped("原计划素材与上次核查记录不一致，已停止自动追加", stage="plan")
                receipt = {"ok": True, "submitAttempted": False,
                           "observedMaterialIds": before, "remotePlanId": str(job["remote_plan_id"])}
                if dry_run:
                    return {**receipt, "status": "readback_verified"}
                if job["baseline_pending"]:
                    return {**receipt, "status": "baseline_verified", "reason": f"已回读原计划实际挂载 {len(before)} 条素材"}
                if material_id in before:
                    return {**receipt, "status": "already_present", "reason": "原计划已包含对应素材 ID"}
                if len(before) >= SUPPLEMENT_TARGET:
                    return {**receipt, "status": "target_met", "reason": "千川原计划已达到素材数量目标"}
                if not video_drawer(page, "uploaded", str(job["material_name"]),
                                    material_id, len(before) + 1, allow_missing=True):
                    return {"ok": True, "status": "waiting", "submitAttempted": False,
                            "reason": "素材库已有该素材，但原计划编辑页尚不可选；24 小时后重查"}
                save = exact(page, "保存")
                if not save.is_enabled():
                    raise UploadStopped("千川原计划保存按钮不可用", stage="save")
                check_qianchuan_task_page(page, advertiser_id, workbench)
                try:
                    current = job_data(db_path, supplement_id, False, session_started_at)
                    if current != job:
                        raise ValueError("原计划、素材或本地追加检查点已变化")
                except ValueError as error:
                    return {"ok": True, "status": "deferred", "submitAttempted": False, "reason": str(error)}
                submitted = True
                save.click(timeout=8_000)
                page.wait_for_timeout(8_000)
                page.screenshot(path=str(screenshot), full_page=True)
                after = read_verified_edit(page, job, workbench)
                if material_id in after and len(after) == len(before) + 1 and set(before).issubset(after):
                    return {**receipt, "status": "applied", "submitAttempted": True, "observedMaterialIds": after,
                            "screenshotPath": str(screenshot), "reason": "原计划编辑页已回读新增素材 ID"}
                return {"ok": True, "status": "needs_review", "submitAttempted": True,
                        "screenshotPath": str(screenshot),
                        "reason": "已点击保存，原计划尚未回读到预期素材列表，等待核查"}
            except Exception:
                if not screenshot.exists():
                    try:
                        page.screenshot(path=str(screenshot), full_page=True, timeout=5_000)
                    except Exception:
                        pass
                raise
            finally:
                if not page.is_closed():
                    page.close()
    except Exception as error:
        return {"ok": True, "status": "needs_review" if submitted else "blocked",
                "submitAttempted": submitted,
                "screenshotPath": str(screenshot) if screenshot.exists() else "",
                "reason": str(error)[:500]}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--supplement-id", type=int, required=True)
    parser.add_argument("--profile-path", type=Path, required=True)
    parser.add_argument("--cdp-port", type=int, required=True)
    parser.add_argument("--diagnostics-dir", type=Path, required=True)
    parser.add_argument("--douyin-account-id", type=int, default=0)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--session-started-at", default="")
    args = parser.parse_args()
    try:
        return emit(append_material(args.db, args.supplement_id, args.profile_path,
                                    args.cdp_port, args.diagnostics_dir,
                                    args.douyin_account_id, args.dry_run, args.session_started_at))
    except Exception as error:
        return emit({"ok": False, "error": str(error)[:500]}, 1)


if __name__ == "__main__":
    raise SystemExit(main())
