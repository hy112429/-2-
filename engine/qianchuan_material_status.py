"""只读查询千川视频库的审核状态与素材评估，并按远端 ID 写回本机上传任务。"""

from __future__ import annotations

import argparse
import re
import sqlite3
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from db import connect, emit, now_text
from qianchuan_browser import (
    PLAN_CREATE_PATH, UploadStopped, _advertiser_matches_page, _check_page_gate,
    _check_upload_account, _named_control, _one_visible, _select_page, is_qianchuan_page, read_verified_port,
)
from qianchuan_upload import begin_upload_verification, complete, ensure_schema


REMOTE_ID = re.compile(r"\d{8,20}")


def _visible_status_row(page: Any, remote_id: str, verification_name: str = "") -> dict[str, str] | None:
    """Match the exact material ID, or a previously stored unique upload name."""
    result = page.evaluate(r"""({ remoteId, verificationName }) => {
      const tables = [...document.querySelectorAll('table')].filter(t => t.getClientRects().length);
      const matches = [];
      let schemaFound = false;
      for (const table of tables) {
        const headers = [...table.querySelectorAll('thead tr:first-child th')]
          .map(th => (th.innerText || '').trim());
        if (headers[1] !== '视频' || headers[3] !== '审核状态' || headers[4] !== '素材评估') continue;
        schemaFound = true;
        for (const row of table.querySelectorAll('tbody tr')) {
          if (!row.getClientRects().length) continue;
          const cells = [...row.querySelectorAll('td')];
          if (cells.length < 5) continue;
          const displayedId = (cells[1].innerText || '').match(/ID[：:]\s*(\d{8,20})/)?.[1];
          const name = (cells[1].querySelector('.title')?.textContent || '').trim();
          if (!displayedId || (remoteId ? displayedId !== remoteId : name !== verificationName)) continue;
          matches.push({
            remoteMaterialId: displayedId,
            materialName: name,
            reviewStatus: (cells[3].innerText || '').trim(),
            materialEvaluation: (cells[4].innerText || '').trim()
          });
        }
      }
      return {schemaFound, matches};
    }""", {"remoteId": remote_id, "verificationName": verification_name})
    if not result.get("schemaFound"):
        raise UploadStopped("千川视频库列名已变化，无法确认审核状态和素材评估", stage="status_read")
    matches = result.get("matches") or []
    if len(matches) > 1:
        raise UploadStopped("千川视频库存在多个匹配素材，未写回上传结果", stage="status_read")
    return matches[0] if matches else None


def _open_video_library(browser: Any, advertiser_id: str) -> Any:
    """Navigate only through the read-side library menu, never the plan upload drawer."""
    contexts = browser.contexts
    if len(contexts) != 1:
        raise UploadStopped("千川视频库的浏览器上下文不唯一", stage="status_connect")
    context = contexts[0]

    def matching_pages(*, library: bool) -> list[Any]:
        candidates = []
        for page in context.pages:
            if page.is_closed() or not is_qianchuan_page(page.url):
                continue
            path = urlparse(page.url).path
            if (library and "/video-library" not in path) or (
                not library and (path == PLAN_CREATE_PATH or "/openapi/" in path)
            ):
                continue
            if _advertiser_matches_page(page, advertiser_id):
                candidates.append(page)
        return candidates

    def library_page() -> Any | None:
        pages = matching_pages(library=True)
        if len(pages) > 1:
            raise UploadStopped("存在多个匹配广告主的千川视频库页面，未进行核验", stage="status_connect")
        return pages[0] if pages else None

    existing = library_page()
    if existing is not None:
        return existing
    candidates = matching_pages(library=False)
    page = candidates[0] if len(candidates) == 1 else _select_page(browser, advertiser_id)
    used_labels: set[str] = set()
    for _ in range(4):
        _check_page_gate(page, "status_connect")
        if not _advertiser_matches_page(page, advertiser_id):
            raise UploadStopped("进入视频库前无法核实广告主", stage="status_connect")
        found = next(((label, control) for label in ("视频库", "素材管理", "全域投放", "工具")
                      if label not in used_labels and (control := _named_control(page, label)) is not None), None)
        if found is None:
            break
        label, control = found
        used_labels.add(label)
        previous = set(context.pages)
        control.click(timeout=5_000)
        deadline = time.monotonic() + (6 if label == "视频库" else 1)
        while time.monotonic() < deadline:
            existing = library_page()
            if existing is not None:
                return existing
            new_pages = [candidate for candidate in context.pages if candidate not in previous]
            if len(new_pages) == 1:
                current = new_pages[0]
                if is_qianchuan_page(current.url) and _advertiser_matches_page(current, advertiser_id):
                    page = current
            page.wait_for_timeout(200)
    raise UploadStopped("未找到目标广告主的视频库，上传结果继续核验", stage="status_connect")


def _read_status(page: Any, remote_id: str, material_name: str = "", *,
                 verification_name: str = "") -> dict[str, str] | None:
    if "/video-library" not in urlparse(page.url).path:
        raise UploadStopped("未进入千川视频库，不能读取素材判定", stage="status_read")
    search = _one_visible(page.locator('input[placeholder*="视频名称/ID搜索"]'))
    if search is None:
        raise UploadStopped("千川视频库搜索框未找到", stage="status_read")
    # 千川视频库对新上传素材的完整文件名搜索更稳定；无论用哪个条件查询，
    # 只接受同一行显示的精确远端 ID，避免把相似文件名的判定写错账号。
    queries = ([verification_name] if verification_name else
               list(dict.fromkeys(query for query in (material_name, remote_id) if query)))
    for query in queries:
        search.fill(query, timeout=5_000)
        search.press("Enter", timeout=5_000)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            _check_page_gate(page, "status_read")
            row = (_visible_status_row(page, "", verification_name) if verification_name
                   else _visible_status_row(page, remote_id))
            if row is not None:
                return row
            time.sleep(0.5)
    if verification_name:
        # Empty, incomplete and eventually consistent search results cannot prove absence.
        return None
    raise UploadStopped("千川视频库没有查到此素材 ID，原判定保持不变", stage="status_read")


def save_status_for_remote(db: sqlite3.Connection, qc_id: int,
                           row: dict[str, str], checked_at: str) -> None:
    """同一个远端 ID 被多个本地任务引用时，判定必须一致。"""
    db.commit()
    db.execute("BEGIN IMMEDIATE")
    try:
        updated = db.execute(
            "UPDATE qianchuan_upload_jobs SET review_status=?, material_evaluation=?, "
            "evaluation_checked_at=? WHERE status='succeeded' AND remote_material_id=? "
            "AND qianchuan_account_id=?",
            (row["reviewStatus"], row["materialEvaluation"], checked_at,
             row["remoteMaterialId"], qc_id),
        )
        if updated.rowcount < 1:
            raise ValueError("上传任务已变化，平台判定未写回")
        db.commit()
    except Exception:
        db.rollback()
        raise


def refresh_status(db: sqlite3.Connection, args: argparse.Namespace) -> dict[str, Any]:
    ensure_schema(db)
    job = db.execute("SELECT * FROM qianchuan_upload_jobs WHERE id=?", (args.job_id,)).fetchone()
    verifying = getattr(args, "recover_upload", False)
    if job is None:
        raise ValueError("找不到千川上传任务")
    verification_name = str(job["verification_name"] or "") if verifying else ""
    if verifying:
        if job["status"] != "needs_review" or not re.fullmatch(r"TG-[0-9a-f]{24}", verification_name):
            return {"ok": True, "confirmed": False, "reason": "任务没有可唯一关联的上传核验标识"}
    elif job["status"] != "succeeded" or not REMOTE_ID.fullmatch(job["remote_material_id"]):
        raise ValueError("仅能查询已有远端素材 ID 的成功上传任务")
    qc_id = int(job["qianchuan_account_id"])
    account_id = int(job["account_id"])
    principal_id = int(job["principal_account_id"] or 0)
    advertiser_id = str(job["advertiser_id"] or "").strip()
    if principal_id < 1 or not REMOTE_ID.fullmatch(advertiser_id):
        raise ValueError("历史上传任务缺少主体和广告主快照，需人工核对后再查询")
    if args.principal_account_id and args.principal_account_id != principal_id:
        raise ValueError("所选主体与上传任务保存的主体不一致")
    if args.advertiser_id != advertiser_id:
        raise ValueError("所选广告主与上传任务保存的广告主不一致")
    profile = db.execute("SELECT qc_id FROM qianchuan_accounts WHERE id=?", (qc_id,)).fetchone()
    principal = db.execute("SELECT 1 FROM qianchuan_principal_accounts WHERE id=?", (principal_id,)).fetchone()
    if not profile or str(profile["qc_id"] or "").strip() != advertiser_id or not principal:
        raise ValueError("上传任务保存的主体或广告主档案已不存在或发生变化")
    if args.douyin_account_id and args.douyin_account_id != account_id:
        raise ValueError("浏览器资料目录与上传任务账号不一致")
    port = read_verified_port(args.profile_path, args.cdp_port, qc_id,
                              args.douyin_account_id, principal_id)
    if verifying and not begin_upload_verification(db, args.job_id, verification_name):
        return {"ok": True, "confirmed": False, "reason": "上传核验状态已发生变化"}
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{port}", timeout=15_000)
        page = _open_video_library(browser, args.advertiser_id)
        _check_page_gate(page, "status_connect")
        _check_upload_account(page, args.advertiser_id)
        row = (_read_status(page, "", verification_name=verification_name) if verifying else
               _read_status(page, job["remote_material_id"], job["material_name"]))

    if row is None:
        return {"ok": True, "confirmed": False, "reason": "千川暂未返回唯一匹配素材，继续只读核验"}
    if verifying:
        if row["materialName"] != verification_name:
            raise UploadStopped("素材名称与上传核验标识不符", stage="status_read")
        complete(db, args.job_id, row["remoteMaterialId"], verification_name)
    checked_at = now_text()
    save_status_for_remote(db, qc_id, row, checked_at)
    return {"ok": True, "confirmed": True, "jobId": args.job_id, "remoteMaterialId": row["remoteMaterialId"],
            "reviewStatus": row["reviewStatus"], "materialEvaluation": row["materialEvaluation"],
            "checkedAt": checked_at}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="只读刷新千川视频库单条素材判定")
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--job-id", type=int, required=True)
    parser.add_argument("--profile-path", type=Path, required=True)
    parser.add_argument("--cdp-port", type=int, required=True)
    parser.add_argument("--advertiser-id", required=True)
    parser.add_argument("--principal-account-id", type=int, default=0)
    parser.add_argument("--douyin-account-id", type=int, default=0)
    parser.add_argument("--recover-upload", action="store_true")
    args = parser.parse_args(argv)
    if not args.db.is_file() or args.job_id < 1 or not REMOTE_ID.fullmatch(args.advertiser_id):
        return emit({"ok": False, "error": "数据库、任务 ID 或千川广告主 ID 无效"}, 1)
    try:
        with connect(args.db) as db:
            return emit(refresh_status(db, args))
    except UploadStopped as error:
        return emit({"ok": False, "error": str(error), "manualActionRequired": error.manual}, 1)
    except ValueError as error:
        return emit({"ok": False, "error": str(error)}, 1)
    except Exception as error:
        return emit({"ok": False, "error": f"读取千川素材判定失败：{error}"}, 1)


if __name__ == "__main__":
    raise SystemExit(main())
