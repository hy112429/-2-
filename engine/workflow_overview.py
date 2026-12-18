# -*- coding: utf-8 -*-
"""Read the local, persisted workflow checkpoints for the workbench."""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Any

from db import DEFAULT_DB_PATH, emit


PLATFORM_ID = re.compile(r"\d{8,20}\Z")
AFTER_PRODUCT = {"budget", "roi", "delivery_dates", "settings", "video", "title", "plan_name", "submit"}
PENDING_UPLOAD = {"queued", "uploading", "needs_review"}
ACCOUNT_ACTION_LABELS = {
    "login": "重新登录",
    "verification": "完成验证码或安全验证",
    "permission": "核实账号权限",
}
COLLECTOR_BLOCKED = "WARNING_CANDIDATE_COLLECTOR_PAGE_BLOCKED"
COLLECTOR_RECOVERED = "INFO_CANDIDATE_COLLECTOR_PAGE_RECOVERED"
ACCOUNT_MANUAL_ACTION = "WARNING_SELECTION_ACCOUNT_MANUAL_ACTION"
LOGIN_PASSED = "INFO_ACCOUNT_LOGIN_CHECK_PASSED"
LOGIN_UNCONFIRMED = "WARNING_ACCOUNT_LOGIN_CHECK_UNCONFIRMED"


def json_value(raw: str | None, default: Any) -> Any:
    try:
        value = json.loads(raw or "")
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def reason_text(value: Any) -> str:
    return re.sub(r'https?://[^\s<>"]+', "[链接已省略]", str(value or "")).strip()[:240]


class Overview:
    def __init__(self, db: sqlite3.Connection):
        self.db = db
        self.tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def accounts(self) -> list[dict[str, Any]]:
        if "accounts" not in self.tables:
            return []
        columns = {row["name"] for row in self.db.execute("PRAGMA table_info(accounts)")}
        followers = "follower_count" if "follower_count" in columns else "NULL"
        return [dict(row) for row in self.db.execute(
            f"SELECT id,name,status,{followers} AS followers FROM accounts ORDER BY id")]

    def batches(self) -> list[dict[str, Any]]:
        if "selection_run_batches" not in self.tables:
            return []
        return [dict(row) for row in self.db.execute("""SELECT batch_id,state,created_at,updated_at
            FROM selection_run_batches ORDER BY (state IN ('in_progress','needs_retry')) DESC, created_at DESC LIMIT 20""")]

    def selection_attention(self, batch_id: str) -> list[dict[str, Any]]:
        if not batch_id or "selection_run_accounts" not in self.tables:
            return []
        tasks = {row["account_id"]: row for row in self.db.execute(
            "SELECT account_id, account_name, state, error FROM selection_run_accounts WHERE batch_id=?",
            (batch_id,))}
        names = {row["id"]: row["name"] for row in self.accounts()}
        names.update({account_id: task["account_name"] for account_id, task in tasks.items()})
        collectors: dict[int, str] = {}
        execution: dict[int, tuple[str, str]] = {}
        execution_recorded: set[int] = set()
        last_preflight: dict[int, str] = {}
        if "selection_run_logs" in self.tables:
            for log in self.db.execute("""SELECT account_id, code, detail FROM selection_run_logs WHERE batch_id=?
                    AND code IN (?, ?, ?, ?, ?, 'SUCCESS_ACCOUNT_COMPLETED',
                        'SUCCESS_PRODUCT_CART_ADDED', 'INFO_SELECTION_ACCOUNT_PUBLISH_CONFIRMED',
                        'SUCCESS_CART_ROW_RETRY_PUBLISHED') ORDER BY log_id""",
                    (batch_id, COLLECTOR_BLOCKED, COLLECTOR_RECOVERED, ACCOUNT_MANUAL_ACTION,
                     LOGIN_PASSED, LOGIN_UNCONFIRMED)):
                account_id, code, detail = log
                detail = detail or ""
                if code in (COLLECTOR_BLOCKED, COLLECTOR_RECOVERED):
                    collector = re.match(r"collectorId=(\d+)\b", detail)
                    if not collector:
                        continue
                    account_id = int(collector[1])
                    if code == COLLECTOR_RECOVERED:
                        collectors.pop(account_id, None)
                    else:
                        manual = re.search(r"\bmanual=(login|verification|permission)\b", detail)
                        if manual:
                            collectors[account_id] = manual[1]
                        elif re.search(r"\bloginLost=1\b", detail):
                            collectors[account_id] = "login"
                elif code == ACCOUNT_MANUAL_ACTION:
                    action, _, source = detail.partition(":")
                    if action in ACCOUNT_ACTION_LABELS and source in ("preflight", "selection", "publish"):
                        execution_recorded.add(account_id)
                        execution[account_id] = (action, source)
                elif code == LOGIN_PASSED:
                    last_preflight.pop(account_id, None)
                    if execution.get(account_id) in (("login", "preflight"), ("verification", "preflight")):
                        execution.pop(account_id)
                elif code == LOGIN_UNCONFIRMED:
                    last_preflight[account_id] = detail
                elif code == "SUCCESS_ACCOUNT_COMPLETED":
                    execution.pop(account_id, None)
                elif code == "SUCCESS_PRODUCT_CART_ADDED":
                    if execution.get(account_id) in (("login", "selection"), ("verification", "selection")):
                        execution.pop(account_id)
                elif code in ("INFO_SELECTION_ACCOUNT_PUBLISH_CONFIRMED", "SUCCESS_CART_ROW_RETRY_PUBLISHED"):
                    if execution.get(account_id) in (("login", "publish"), ("verification", "publish")):
                        execution.pop(account_id)
        for account_id, task in tasks.items():
            if task["state"] == "completed":
                execution.pop(account_id, None)
            elif account_id not in execution_recorded and task["state"] in ("failed", "needs_retry"):
                error = task["error"] or ""
                if error.startswith("ACCOUNT_SWITCH_CAPTCHA"):
                    execution[account_id] = ("verification", "execution")
                elif error.startswith("ACCOUNT_SWITCH_LOGIN") and "[login_required]" in last_preflight.get(account_id, ""):
                    execution[account_id] = ("login", "preflight")
        return [
            {"accountId": account_id, "accountName": names.get(account_id, f"账号 {account_id}"),
             "reasons": list(dict.fromkeys(
                 f"{role}：{ACCOUNT_ACTION_LABELS[action]}" for role, action in
                 (("采集", collectors.get(account_id)), ("执行", execution.get(account_id, ("", ""))[0])) if action))}
            for account_id in sorted(collectors.keys() | execution.keys())
        ]

    def active_selection_attention(self) -> list[dict[str, Any]]:
        if "selection_run_batches" not in self.tables:
            return []
        batch = self.db.execute("""SELECT batch_id FROM selection_run_batches
            WHERE state IN ('in_progress','needs_retry') ORDER BY updated_at DESC LIMIT 1""").fetchone()
        return self.selection_attention(batch["batch_id"]) if batch else []

    def selection(self, batch_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        batch = self.db.execute("SELECT * FROM selection_run_batches WHERE batch_id=?", (batch_id,)).fetchone()
        if batch is None:
            raise ValueError("该选品批次已无法读取")
        payload = json_value(batch["payload_json"], {})
        pool = payload.get("candidatePool")
        pool = pool if isinstance(pool, dict) else {}
        pool_rows = pool.get("rows")
        pool_count = (len({str(row.get("productId")) for row in pool_rows
                           if isinstance(row, dict) and PLATFORM_ID.fullmatch(str(row.get("productId", "")))})
                      if isinstance(pool_rows, list) else None)
        settings = payload.get("settingsSnapshot")
        settings = settings if isinstance(settings, dict) else {}
        contexts = payload.get("accountContexts")
        contexts = contexts if isinstance(contexts, dict) else {}
        accounts = []
        tasks = self.db.execute("""SELECT * FROM selection_run_accounts WHERE batch_id=? ORDER BY sequence_no,account_id""",
                                (batch_id,)) if "selection_run_accounts" in self.tables else []
        for task in tasks:
            account_id = task["account_id"]
            context = contexts.get(str(account_id))
            account_settings = context.get("settings") if isinstance(context, dict) else None
            target = account_settings.get("candidateLimit") if isinstance(account_settings, dict) else None
            if not isinstance(target, int) or not 1 <= target <= 10:
                target = settings.get("candidateLimit")
            target = target if isinstance(target, int) and 1 <= target <= 10 else None
            selected = json_value(task["selected_indexes_json"], [])
            items = {}
            for row in json_value(task["candidates_json"], []):
                if isinstance(row, dict) and row.get("cardIndex") in selected:
                    items[str(row.get("productId", ""))] = row
            for row in json_value(task["completed_json"], []):
                if isinstance(row, dict):
                    product_id = str(row.get("productId", ""))
                    previous = items.get(product_id, {})
                    item = {**previous, **row}
                    if previous.get("cartAdded") is True:
                        item["cartAdded"] = True
                    if previous.get("publishQueueTaskId") and not item.get("publishQueueTaskId"):
                        item["publishQueueTaskId"] = previous["publishQueueTaskId"]
                    items[product_id] = item
            accounts.append({"id": account_id, "name": task["account_name"], "target": target,
                             "state": task["state"], "stage": task["stage"], "reason": reason_text(task["error"]),
                             "products": [self.product(account_id, product_id, item, batch["created_at"])
                                          for product_id, item in items.items() if PLATFORM_ID.fullmatch(product_id)]})
        pool_target = pool.get("target", settings.get("candidatePoolTarget"))
        return {"poolCount": pool_count, "poolTarget": pool_target if isinstance(pool_target, int) and pool_target > 0
                else None, "manualPause": bool(payload.get("manualPause"))}, accounts

    def product(self, account_id: int, product_id: str, item: dict[str, Any], started_at: str) -> dict[str, Any]:
        queue_id = item.get("publishQueueTaskId")
        queue = (self.db.execute("""SELECT id,platform_status,platform_error,created_at FROM publish_queue
                    WHERE id=? AND account_id=? AND product_id=?""", (queue_id, account_id, product_id)).fetchone()
                 if "publish_queue" in self.tables and isinstance(queue_id, (int, str)) and str(queue_id).isdigit() else None)
        publish_status = queue["platform_status"] if queue else str(item.get("publishQueueStatus") or "")
        run = (self.db.execute("""SELECT * FROM post_publish_material_runs WHERE publish_queue_id=? AND account_id=?
                              AND product_id=?""", (queue["id"], account_id, product_id)).fetchone()
               if queue and "post_publish_material_runs" in self.tables else None)
        download = (self.db.execute("""SELECT status,unique_count,target_count,error FROM baiying_cart_video_downloads
            WHERE account_id=? AND product_id=? AND updated_at>=?""", (account_id, product_id, started_at)).fetchone()
                    if item.get("cartAdded") is True and "baiying_cart_video_downloads" in self.tables else None)
        plans = (self.db.execute("""SELECT * FROM qianchuan_plan_jobs WHERE publish_queue_id=? AND account_id=?
                              AND product_id=? ORDER BY updated_at DESC,id DESC""",
                                 (queue["id"], account_id, product_id)).fetchall()
                 if queue and "qianchuan_plan_jobs" in self.tables else [])
        confirmed_plans = [row for row in plans if row["status"] == "published"
                           and PLATFORM_ID.fullmatch(str(row["remote_plan_id"] or ""))
                           and self.db.execute("""SELECT COUNT(*) FROM qianchuan_plan_jobs
                               WHERE status='published' AND remote_plan_id=?""", (row["remote_plan_id"],)).fetchone()[0] == 1]
        published_plans = {str(row["remote_plan_id"]) for row in confirmed_plans}
        plan_stages = {str(row["reason"] or "").partition(" 阶段：")[0] for row in plans}
        qc_status = ("published" if published_plans else "added" if AFTER_PRODUCT & plan_stages else
                     "blocked" if "product" in plan_stages else
                     "existing" if "product_existing_plan" in plan_stages else "unknown" if plans or run else "")
        uploads = self.uploads(account_id, product_id, queue, run, plans)
        uploaded = {(row["advertiser_id"], row["remote_material_id"]) for row in uploads
                    if row["status"] == "succeeded" and PLATFORM_ID.fullmatch(str(row["remote_material_id"] or ""))}
        supplement = self.supplements(confirmed_plans)
        last_upload_problem = next((row["error_message"] for row in uploads
                                    if row["status"] in {"failed", "needs_review", "rejected_quality"}
                                    and row["error_message"]), "")
        return {
            "id": product_id, "title": str(item.get("title") or "")[:200],
            "cartAdded": item.get("cartAdded") is True, "skipped": item.get("skipped") is True,
            "cartAttempted": item.get("cartAttempted") is True, "publishStatus": publish_status,
            "download": {"status": download["status"], "count": download["unique_count"],
                         "target": download["target_count"], "reason": reason_text(download["error"])} if download else None,
            "materialRunStatus": run["status"] if run else "", "qianchuanStatus": qc_status,
            "planIds": sorted(published_plans), "uploadSucceeded": len(uploaded),
            "uploadPending": sum(row["status"] in PENDING_UPLOAD for row in uploads),
            "uploadFailed": sum(row["status"] in {"failed", "rejected_quality"} for row in uploads),
            "uploadReview": sum(row["status"] == "needs_review" for row in uploads),
            "supplement": supplement,
            "reasons": [f"{label}｜{value}" for label, value in (
                ("选品", reason_text(item.get("error"))),
                ("抖音", reason_text(queue["platform_error"]) if queue and publish_status != "published" else ""),
                ("素材", reason_text(run["reason"]) if run and run["status"] != "completed" else ""),
                ("千川添加", reason_text(plans[0]["reason"]) if plans and not published_plans else ""),
                ("上传", reason_text(last_upload_problem)),
            ) if value],
        }

    def uploads(self, account_id: int, product_id: str, queue: sqlite3.Row | None,
                run: sqlite3.Row | None, plans: list[sqlite3.Row]) -> list[dict[str, Any]]:
        if not queue or "qianchuan_upload_jobs" not in self.tables:
            return []
        ids = {int(value) for value in json_value(run["upload_job_ids_json"], [])
               if isinstance(value, (int, str)) and str(value).isdigit()} if run else set()
        scope_keys = ("qianchuan_account_id", "principal_account_id", "advertiser_id")
        targets = set()
        legacy_targets = {}
        for source in ([run] if run else []) + plans:
            record = dict(source)
            target = tuple(record.get(key) for key in scope_keys)
            if all(target):
                targets.add(target)
            elif (record.get("remote_plan_id") and record.get("status") == "published" and target[0] and target[2]
                  and "qianchuan_accounts" in self.tables
                  and self.db.execute("SELECT 1 FROM qianchuan_accounts WHERE id=? AND qc_id=?",
                                      (target[0], target[2])).fetchone()):
                # 旧上传表没有主体快照。只通过该发布队列的原计划和仍一致的广告主档案补关联。
                legacy_targets[target[0]] = target[2]
        rows = self.db.execute("""SELECT * FROM qianchuan_upload_jobs
            WHERE account_id=? AND product_id=? ORDER BY updated_at DESC,id DESC""", (account_id, product_id))
        uploads = []
        for row in rows:
            record = dict(row)
            qc_id, principal_id, advertiser_id = (record.get(key) for key in scope_keys)
            legacy_advertiser = legacy_targets.get(qc_id) if not principal_id and not advertiser_id else None
            in_scope = (qc_id, principal_id, advertiser_id) in targets or bool(legacy_advertiser)
            if row["id"] in ids or (in_scope and row["created_at"] >= queue["created_at"]):
                uploads.append({"status": row["status"], "advertiser_id": advertiser_id or legacy_advertiser or qc_id,
                                "remote_material_id": row["remote_material_id"], "error_message": row["error_message"]})
        return uploads

    def supplements(self, plans: list[sqlite3.Row]) -> list[dict[str, Any]]:
        results = []
        for row in plans:
            plan = dict(row)
            if json_value(plan.get("strategy_snapshot_json"), {}).get("video_source") == "smart":
                continue
            rows = (self.db.execute("""SELECT remote_material_id,status,scheduled_at,reason
                FROM qianchuan_plan_supplements WHERE plan_job_id=? ORDER BY id DESC""", (plan["id"],)).fetchall()
                    if "qianchuan_plan_supplements" in self.tables else [])
            applied = {str(value) for value in json_value(plan.get("applied_material_ids_json"), [])
                       if PLATFORM_ID.fullmatch(str(value))}
            statuses = Counter(str(row["status"]) for row in rows)
            if not applied and not statuses:
                continue
            results.append({"planId": plan["remote_plan_id"], "confirmed": len(applied) if applied else None,
                            "target": 10, "applied": len({row["remote_material_id"] for row in rows if row["status"] == "applied"}),
                            "pending": statuses["scheduled"] + statuses["appending"] + statuses["waiting_slot"],
                            "review": statuses["needs_review"], "reason": reason_text(rows[0]["reason"]) if rows else ""})
        return results

    def removals(self) -> dict[str, Any]:
        if not {"qianchuan_violation_batches", "qianchuan_violation_items"} <= self.tables:
            return {"totals": [], "recent": []}
        columns = {row["name"] for row in self.db.execute("PRAGMA table_info(qianchuan_violation_batches)")}
        account = "b.account_id" if "account_id" in columns else "NULL"
        advertiser = "b.advertiser_id" if "advertiser_id" in columns else "NULL"
        base = " FROM qianchuan_violation_items i JOIN qianchuan_violation_batches b ON b.id=i.batch_id"
        totals = self.db.execute(f"""SELECT {account} AS accountId,i.status,COUNT(*) AS count{base}
            GROUP BY accountId,i.status""").fetchall()
        recent = self.db.execute(f"""SELECT i.id,{account} AS accountId,{advertiser} AS advertiserId,
            i.remote_material_id AS materialId,i.status,i.outcome_reason AS reason,i.updated_at AS updatedAt
            {base} ORDER BY i.updated_at DESC,i.id DESC LIMIT 50""").fetchall()
        return {"totals": [dict(row) for row in totals],
                "recent": [{**dict(row), "reason": reason_text(row["reason"])} for row in recent]}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=Path(DEFAULT_DB_PATH))
    parser.add_argument("--batch-id", default="")
    parser.add_argument("--selection-attention-only", action="store_true")
    args = parser.parse_args()
    try:
        if not args.db.is_file():
            if args.selection_attention_only:
                return emit({"ok": True, "selectionAttention": []})
            return emit({"ok": True, "batches": [], "batchId": "", "batch": None, "accounts": [],
                         "batchAccounts": [], "selectionAttention": [], "removals": {"totals": [], "recent": []}})
        with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True, timeout=8)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            reader = Overview(db)
            if args.selection_attention_only:
                return emit({"ok": True, "selectionAttention": reader.active_selection_attention()})
            batches = reader.batches()
            batch_id = args.batch_id or (batches[0]["batch_id"] if batches else "")
            batch, accounts = reader.selection(batch_id) if batch_id else (None, [])
            return emit({"ok": True, "batches": batches, "batchId": batch_id, "batch": batch,
                         "accounts": reader.accounts(), "batchAccounts": accounts,
                         "selectionAttention": reader.active_selection_attention(), "removals": reader.removals()})
    except (ValueError, sqlite3.Error) as error:
        return emit({"ok": False, "error": str(error)}, 1)


if __name__ == "__main__":
    raise SystemExit(main())
