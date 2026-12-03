#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""发布成功后的千川素材编排状态；只存本机状态，不访问平台。"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from db import DEFAULT_DB_PATH, connect, emit, now_text

STATUSES = {
    "running", "disabled", "blocked_auth", "blocked_binding", "skipped_no_video",
    "skipped_quota", "failed_query", "failed_download", "needs_review", "enqueued",
    "awaiting_upload", "needs_fill", "candidate_exhausted", "completed",
}
RETRYABLE = {
    "disabled", "blocked_auth", "blocked_binding", "skipped_no_video", "skipped_quota",
    "failed_query", "failed_download", "needs_review", "needs_fill", "candidate_exhausted",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS post_publish_material_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    enabled INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS post_publish_material_runs (
    publish_queue_id INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL,
    product_id TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    attempt_count INTEGER NOT NULL DEFAULT 1,
    video_count INTEGER NOT NULL DEFAULT 0,
    asset_ids_json TEXT NOT NULL DEFAULT '[]',
    upload_job_ids_json TEXT NOT NULL DEFAULT '[]',
    qianchuan_account_id INTEGER,
    principal_account_id INTEGER,
    advertiser_id TEXT NOT NULL DEFAULT '',
    trigger_source TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_post_publish_material_runs_updated
    ON post_publish_material_runs(updated_at DESC);
CREATE TABLE IF NOT EXISTS post_publish_material_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    publish_queue_id INTEGER NOT NULL,
    attempt_count INTEGER NOT NULL,
    status TEXT NOT NULL,
    stage TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_post_publish_material_events_queue
    ON post_publish_material_events(publish_queue_id, id);
"""


def ensure_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(SCHEMA)
    connection.execute("BEGIN IMMEDIATE")
    columns = {row[1] for row in connection.execute("PRAGMA table_info(post_publish_material_runs)")}
    if "qianchuan_account_id" not in columns:
        connection.execute("ALTER TABLE post_publish_material_runs ADD COLUMN qianchuan_account_id INTEGER")
    if "principal_account_id" not in columns:
        connection.execute("ALTER TABLE post_publish_material_runs ADD COLUMN principal_account_id INTEGER")
    if "advertiser_id" not in columns:
        connection.execute("ALTER TABLE post_publish_material_runs ADD COLUMN advertiser_id TEXT NOT NULL DEFAULT ''")
    connection.execute(
        "INSERT OR IGNORE INTO post_publish_material_settings(id, enabled, updated_at) VALUES (1, 1, ?)",
        (now_text(),),
    )
    connection.commit()


def _settings(connection: sqlite3.Connection) -> Dict[str, Any]:
    row = connection.execute(
        "SELECT enabled, updated_at FROM post_publish_material_settings WHERE id = 1"
    ).fetchone()
    return {"ok": True, "enabled": bool(row["enabled"]), "updatedAt": row["updated_at"]}


def settings_set(connection: sqlite3.Connection, enabled: bool) -> Dict[str, Any]:
    connection.execute(
        "UPDATE post_publish_material_settings SET enabled = ?, updated_at = ? WHERE id = 1",
        (int(enabled), now_text()),
    )
    connection.commit()
    return _settings(connection)


def _published_task(connection: sqlite3.Connection, queue_id: int) -> sqlite3.Row:
    row = connection.execute(
        "SELECT id, account_id, product_id, product_name, platform_status, published_at "
        "FROM publish_queue WHERE id = ?", (queue_id,),
    ).fetchone()
    if not row:
        raise ValueError(f"发布队列任务不存在：{queue_id}")
    if str(row["platform_status"]) != "published":
        raise ValueError("只有 platform_status=published 的任务可以启动发布后千川编排")
    if not str(row["product_id"] or "").strip():
        raise ValueError("发布队列任务缺少商品 ID")
    return row


MaterialTarget = tuple[int, int, int, str]


def _validate_saved_target(connection: sqlite3.Connection, target: MaterialTarget) -> None:
    _account_id, qianchuan_id, principal_id, advertiser_id = target
    if not re.fullmatch(r"[0-9]{8,20}", advertiser_id) or principal_id < 1:
        raise ValueError("已保存的千川主体或广告主目标不完整，需人工核对")
    principal = connection.execute(
        "SELECT 1 FROM qianchuan_principal_accounts WHERE id=?", (principal_id,)
    ).fetchone()
    profiles = connection.execute(
        "SELECT id FROM qianchuan_accounts WHERE trim(coalesce(qc_id,''))=? ORDER BY id",
        (advertiser_id,),
    ).fetchall()
    if not principal or len(profiles) != 1 or int(profiles[0]["id"]) != qianchuan_id:
        raise ValueError("已保存的千川主体或广告主档案已不存在或不唯一，任务已停止")


def _current_target(connection: sqlite3.Connection, account_id: int) -> MaterialTarget:
    account = connection.execute(
        "SELECT status,qianchuan_id,qianchuan_principal_id FROM accounts WHERE id=?", (account_id,)
    ).fetchone()
    if not account or account["status"] != "active":
        raise ValueError("百应账号不存在或未启用")
    advertiser_id = str(account["qianchuan_id"] or "").strip()
    principal_id = int(account["qianchuan_principal_id"] or 0)
    profiles = connection.execute(
        "SELECT id FROM qianchuan_accounts WHERE trim(coalesce(qc_id,''))=? ORDER BY id", (advertiser_id,)
    ).fetchall()
    legacy = connection.execute(
        "SELECT qianchuan_row_id FROM account_qianchuan WHERE account_row_id=? ORDER BY id", (account_id,)
    ).fetchall()
    if (not re.fullmatch(r"[0-9]{8,20}", advertiser_id) or principal_id < 1 or
            not connection.execute("SELECT 1 FROM qianchuan_principal_accounts WHERE id=?", (principal_id,)).fetchone() or
            len(profiles) != 1 or len(legacy) != 1 or int(legacy[0]["qianchuan_row_id"]) != int(profiles[0]["id"])):
        raise ValueError("百应账号的主体、广告主 ID 或唯一广告主档案尚未完成绑定")
    return account_id, int(profiles[0]["id"]), principal_id, advertiser_id


def _check_target_binding(connection: sqlite3.Connection, target: MaterialTarget) -> None:
    account_id, qianchuan_id, principal_id, advertiser_id = target
    if _current_target(connection, account_id) != target:
        raise ValueError("本轮所选抖音账号与千川广告主的绑定已变化，请重新确认执行范围")


def _check_task_target(
    connection: sqlite3.Connection, task: sqlite3.Row, target: MaterialTarget,
) -> None:
    account_id, qianchuan_id, principal_id, advertiser_id = target
    if int(task["account_id"]) != account_id or int(task["id"]) in {38, 39}:
        raise ValueError("该发布任务不在本轮账号范围内")
    pinned = connection.execute(
        "SELECT qianchuan_account_id, principal_account_id, advertiser_id FROM post_publish_material_runs WHERE publish_queue_id=?",
        (task["id"],),
    ).fetchone()
    if pinned and pinned["qianchuan_account_id"] is not None:
        if (int(pinned["qianchuan_account_id"]), int(pinned["principal_account_id"] or 0),
                str(pinned["advertiser_id"])) != (qianchuan_id, principal_id, advertiser_id):
            if int(pinned["principal_account_id"] or 0) != 0 or \
                    (int(pinned["qianchuan_account_id"]), str(pinned["advertiser_id"])) != (qianchuan_id, advertiser_id):
                raise ValueError(f"素材任务已固定至主体 {pinned['principal_account_id'] or '待核对'} / 广告主 {pinned['advertiser_id']}，请按原目标继续")
    tables = {row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name IN ('qianchuan_upload_jobs','qianchuan_plan_jobs')"
    )}
    if "qianchuan_upload_jobs" in tables:
        upload = connection.execute(
            "SELECT j.id,q.qc_id FROM qianchuan_upload_jobs j "
            "LEFT JOIN qianchuan_accounts q ON q.id=j.qianchuan_account_id "
        "WHERE j.account_id=? AND j.product_id=? AND (j.qianchuan_account_id<>? "
        "OR coalesce(j.principal_account_id,0)<>? OR trim(coalesce(j.advertiser_id,''))<>?) "
        "ORDER BY j.id LIMIT 1",
        (account_id, task["product_id"], qianchuan_id, principal_id, advertiser_id),
        ).fetchone()
        if upload:
            raise ValueError(f"原素材上传任务 #{upload[0]} 属于广告主 {upload[1] or '未知'}，请先处理原任务")
    if "qianchuan_plan_jobs" in tables:
        plan = connection.execute(
            "SELECT id,advertiser_id FROM qianchuan_plan_jobs "
            "WHERE account_id=? AND product_id=? AND (qianchuan_account_id<>? OR "
            "coalesce(principal_account_id,0)<>? OR advertiser_id<>?) "
            "AND (submit_attempted=1 OR status IN ('submitting','submission_uncertain','published') "
            "OR coalesce(remote_plan_id,'')<>'') ORDER BY id LIMIT 1",
            (account_id, task["product_id"], qianchuan_id, principal_id, advertiser_id),
        ).fetchone()
        if plan:
            raise ValueError(f"原千川计划 #{plan[0]} 属于广告主 {plan[1]}，请先核对原计划")


def check_targets(
    connection: sqlite3.Connection, queue_ids: List[int], target: MaterialTarget,
) -> Dict[str, Any]:
    rows = []
    for queue_id in dict.fromkeys(queue_ids):
        try:
            task = _published_task(connection, queue_id)
            pinned = connection.execute(
                "SELECT qianchuan_account_id,principal_account_id,advertiser_id "
                "FROM post_publish_material_runs WHERE publish_queue_id=?", (queue_id,)
            ).fetchone()
            if pinned and pinned["qianchuan_account_id"] is not None and pinned["principal_account_id"]:
                saved = (int(task["account_id"]), int(pinned["qianchuan_account_id"]),
                         int(pinned["principal_account_id"]), str(pinned["advertiser_id"] or ""))
                if target != saved:
                    raise ValueError(f"原素材任务固定至主体 {saved[2]} / 广告主 {saved[3]}，不能更改执行目标")
                _validate_saved_target(connection, saved)
            else:
                _check_target_binding(connection, target)
            _check_task_target(connection, task, target)
        except ValueError as error:
            rows.append({"publishQueueId": queue_id, "reason": str(error)})
    return {"ok": True, "rows": rows}


def _record_event(
    connection: sqlite3.Connection, queue_id: int, attempt: int, status: str,
    stage: str, reason: str = "", details: Optional[Dict[str, Any]] = None,
) -> None:
    connection.execute(
        "INSERT INTO post_publish_material_events "
        "(publish_queue_id, attempt_count, status, stage, reason, details_json, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (queue_id, attempt, status, stage, reason[:2000],
         json.dumps(details or {}, ensure_ascii=False), now_text()),
    )


def _payload(row: sqlite3.Row, stage: str = "") -> Dict[str, Any]:
    try:
        asset_ids = json.loads(row["asset_ids_json"] or "[]")
    except (TypeError, json.JSONDecodeError):
        asset_ids = []
    try:
        upload_ids = json.loads(row["upload_job_ids_json"] or "[]")
    except (TypeError, json.JSONDecodeError):
        upload_ids = []
    return {
        "publishQueueId": int(row["publish_queue_id"]),
        "accountId": int(row["account_id"]),
        "productId": str(row["product_id"]),
        "qianchuanAccountId": row["qianchuan_account_id"],
        "principalAccountId": row["principal_account_id"],
        "advertiserId": str(row["advertiser_id"]),
        "productName": str(row["product_name"] or ""),
        "status": str(row["status"]),
        "stage": stage,
        "reason": str(row["reason"] or ""),
        "attemptCount": int(row["attempt_count"]),
        "videoCount": int(row["video_count"]),
        "assetIds": asset_ids if isinstance(asset_ids, list) else [],
        "uploadJobIds": upload_ids if isinstance(upload_ids, list) else [],
        "triggerSource": str(row["trigger_source"] or ""),
        "createdAt": str(row["created_at"]),
        "updatedAt": str(row["updated_at"]),
        "canRetry": str(row["status"]) in RETRYABLE,
    }


def _latest_event_stage(connection: sqlite3.Connection, queue_id: int) -> str:
    row = connection.execute(
        "SELECT stage FROM post_publish_material_events WHERE publish_queue_id = ? ORDER BY id DESC LIMIT 1",
        (queue_id,),
    ).fetchone()
    return str(row["stage"] or "") if row else ""


def begin(
    connection: sqlite3.Connection, queue_id: int, trigger_source: str, target: Optional[MaterialTarget] = None,
) -> Dict[str, Any]:
    explicit_target = target is not None
    connection.commit()
    connection.execute("BEGIN IMMEDIATE")
    try:
        task = _published_task(connection, queue_id)
        existing = connection.execute(
            "SELECT r.*, p.product_name FROM post_publish_material_runs r "
            "JOIN publish_queue p ON p.id = r.publish_queue_id WHERE r.publish_queue_id = ?", (queue_id,)
        ).fetchone()
        target_error = ""
        if target is None:
            if existing and existing["qianchuan_account_id"] is not None and existing["principal_account_id"]:
                target = (int(task["account_id"]), int(existing["qianchuan_account_id"]),
                          int(existing["principal_account_id"]), str(existing["advertiser_id"] or ""))
                _validate_saved_target(connection, target)
            elif not existing or (str(existing["status"]) == "enqueued" and int(existing["attempt_count"]) == 0
                                  and existing["qianchuan_account_id"] is None
                                  and not str(existing["advertiser_id"] or "")):
                try:
                    target = _current_target(connection, int(task["account_id"]))
                except ValueError as error:
                    target_error = str(error)
            else:
                target_error = "旧素材任务缺少完整千川主体快照；请人工核对后重新指定目标"
        if target:
            if existing and existing["qianchuan_account_id"] is not None and existing["principal_account_id"]:
                _validate_saved_target(connection, target)
            else:
                _check_target_binding(connection, target)
            _check_task_target(connection, task, target)
        target_id, principal_id, advertiser_id = target[1:] if target else (None, None, "")
        if existing:
            status = str(existing["status"])
            # 等待上传/补位/候选耗尽只能由 reconcile 在检测到外部进展后恢复；
            # 重复的发布成功通知必须保持幂等，不能再次增加 attempt_count。
            resumable = status == "enqueued" or (
                trigger_source == "reconcile" and
                status in {"awaiting_upload", "needs_fill", "candidate_exhausted"}
            )
            if status == "running":
                resumable = datetime.now() - datetime.fromisoformat(existing["updated_at"]) >= timedelta(minutes=30)
            if resumable:
                enabled = explicit_target or (target is not None and bool(_settings(connection)["enabled"]))
                new_status = "running" if enabled else "blocked_binding" if target_error else "disabled"
                timestamp = now_text()
                connection.execute(
                    "UPDATE post_publish_material_runs SET status=?, attempt_count=attempt_count+1, "
                    "reason=?, trigger_source=?, updated_at=?, qianchuan_account_id=coalesce(?,qianchuan_account_id), "
                    "principal_account_id=coalesce(?,principal_account_id), "
                    "advertiser_id=CASE WHEN ? IS NOT NULL THEN ? ELSE advertiser_id END WHERE publish_queue_id=?",
                    (new_status, target_error, trigger_source[:80], timestamp, target_id, principal_id,
                     target_id, advertiser_id, queue_id),
                )
                _record_event(connection, queue_id, int(existing["attempt_count"]) + 1,
                              new_status, "reconcile", target_error, {"trigger": trigger_source})
                refreshed = connection.execute(
                    "SELECT r.*, p.product_name FROM post_publish_material_runs r "
                    "JOIN publish_queue p ON p.id=r.publish_queue_id WHERE r.publish_queue_id=?",
                    (queue_id,),
                ).fetchone()
                connection.commit()
                return {"ok": True, "shouldRun": enabled, "alreadyStarted": False,
                        "run": _payload(refreshed, _latest_event_stage(connection, queue_id))}
            connection.commit()
            return {"ok": True, "shouldRun": False, "alreadyStarted": True,
                    "run": _payload(existing, _latest_event_stage(connection, queue_id))}
        enabled = explicit_target or (target is not None and bool(_settings(connection)["enabled"]))
        status = "running" if enabled else "blocked_binding" if target_error else "disabled"
        timestamp = now_text()
        connection.execute(
            "INSERT INTO post_publish_material_runs "
            "(publish_queue_id, account_id, product_id, status, reason, attempt_count, trigger_source, created_at, "
            "updated_at, qianchuan_account_id, principal_account_id, advertiser_id) "
            "VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?)",
            (queue_id, int(task["account_id"]), str(task["product_id"]), status,
             target_error or ("" if enabled else "全局自动下视频开关已关闭"), trigger_source[:80], timestamp, timestamp,
             target_id, principal_id, advertiser_id),
        )
        _record_event(connection, queue_id, 1, status, "trigger",
                      target_error or ("" if enabled else "全局自动下视频开关已关闭"), {"trigger": trigger_source})
        run = connection.execute(
            "SELECT r.*, p.product_name FROM post_publish_material_runs r "
            "JOIN publish_queue p ON p.id = r.publish_queue_id WHERE r.publish_queue_id = ?", (queue_id,)
        ).fetchone()
        connection.commit()
        return {"ok": True, "shouldRun": enabled, "alreadyStarted": False,
                "run": _payload(run, _latest_event_stage(connection, queue_id))}
    except Exception:
        connection.rollback()
        raise


def queue_pending(connection: sqlite3.Connection, queue_id: int, trigger_source: str) -> Dict[str, Any]:
    """发布确认后只登记待办，不启动下载、查询或 Step17 上传。"""
    task = _published_task(connection, queue_id)
    existing = connection.execute(
        "SELECT r.*, p.product_name FROM post_publish_material_runs r "
        "JOIN publish_queue p ON p.id=r.publish_queue_id WHERE r.publish_queue_id=?", (queue_id,)
    ).fetchone()
    if existing:
        return {"ok": True, "queued": False,
                "run": _payload(existing, _latest_event_stage(connection, queue_id))}
    timestamp = now_text()
    insert = connection.execute(
        "INSERT OR IGNORE INTO post_publish_material_runs "
        "(publish_queue_id, account_id, product_id, status, reason, attempt_count, trigger_source, created_at, updated_at) "
        "VALUES (?, ?, ?, 'enqueued', ?, 0, ?, ?, ?)",
        (queue_id, int(task["account_id"]), str(task["product_id"]),
         "已登记千川待办；仅在该商品抖音发布确认后继续素材流程。", trigger_source[:80], timestamp, timestamp),
    )
    if insert.rowcount:
        _record_event(connection, queue_id, 0, "enqueued", "queue", "等待该商品抖音发布确认", {"trigger": trigger_source})
    row = connection.execute(
        "SELECT r.*, p.product_name FROM post_publish_material_runs r "
        "JOIN publish_queue p ON p.id=r.publish_queue_id WHERE r.publish_queue_id=?", (queue_id,)
    ).fetchone()
    connection.commit()
    return {"ok": True, "queued": bool(insert.rowcount),
            "run": _payload(row, _latest_event_stage(connection, queue_id))}


def retry(
    connection: sqlite3.Connection, queue_id: int, trigger_source: str = "manual_retry",
    target: Optional[MaterialTarget] = None,
) -> Dict[str, Any]:
    explicit_target = target is not None
    connection.commit()
    connection.execute("BEGIN IMMEDIATE")
    try:
        task = _published_task(connection, queue_id)
        existing = connection.execute(
            "SELECT * FROM post_publish_material_runs WHERE publish_queue_id = ?", (queue_id,)
        ).fetchone()
        if not existing:
            connection.rollback()
            return begin(connection, queue_id, trigger_source, target)
        if target is None:
            if existing["qianchuan_account_id"] is not None and existing["principal_account_id"]:
                target = (int(task["account_id"]), int(existing["qianchuan_account_id"]),
                          int(existing["principal_account_id"]), str(existing["advertiser_id"] or ""))
                _validate_saved_target(connection, target)
            elif existing["qianchuan_account_id"] is None and not str(existing["advertiser_id"] or ""):
                target = _current_target(connection, int(task["account_id"]))
            else:
                raise ValueError("旧素材任务已有广告主但缺少主体快照；请手动指定与原广告主一致的主体")
        else:
            pinned = existing["qianchuan_account_id"]
            if pinned is not None and existing["principal_account_id"]:
                if target != (int(task["account_id"]), int(pinned), int(existing["principal_account_id"]),
                              str(existing["advertiser_id"] or "")):
                    raise ValueError("素材任务已固定主体和广告主；不能通过重试更改目标")
                _validate_saved_target(connection, target)
            else:
                _check_target_binding(connection, target)
        _check_task_target(connection, task, target)
        target_id, principal_id, advertiser_id = target[1:]
        current_status = str(existing["status"])
        if current_status == "enqueued":
            raise ValueError("素材已进入 Step17 上传队列，不可重复启动")
        if current_status == "running":
            raise ValueError("该任务仍在处理中；请等状态更新后再重试")
        if current_status not in RETRYABLE:
            raise ValueError(f"当前状态 {current_status} 不支持重试")
        attempt = int(existing["attempt_count"]) + 1
        enabled = explicit_target or bool(_settings(connection)["enabled"])
        status = "running" if enabled else "disabled"
        reason = "" if enabled else "全局自动下视频开关已关闭"
        timestamp = now_text()
        connection.execute(
            "UPDATE post_publish_material_runs SET account_id = ?, product_id = ?, status = ?, reason = ?, "
            "attempt_count = ?, video_count = 0, asset_ids_json = '[]', upload_job_ids_json = '[]', "
            "trigger_source = ?, updated_at = ?, qianchuan_account_id=coalesce(?,qianchuan_account_id), "
            "principal_account_id=coalesce(?,principal_account_id), "
            "advertiser_id=CASE WHEN ? IS NOT NULL THEN ? ELSE advertiser_id END WHERE publish_queue_id = ?",
            (int(task["account_id"]), str(task["product_id"]), status, reason, attempt,
             trigger_source[:80], timestamp, target_id, principal_id, target_id, advertiser_id, queue_id),
        )
        _record_event(connection, queue_id, attempt, status, "retry", reason, {"trigger": trigger_source})
        run = connection.execute(
            "SELECT r.*, p.product_name FROM post_publish_material_runs r "
            "JOIN publish_queue p ON p.id = r.publish_queue_id WHERE r.publish_queue_id = ?", (queue_id,)
        ).fetchone()
        connection.commit()
        return {"ok": True, "shouldRun": enabled, "alreadyStarted": False,
                "run": _payload(run, _latest_event_stage(connection, queue_id))}
    except Exception:
        connection.rollback()
        raise


def update_run(
    connection: sqlite3.Connection, queue_id: int, status: str, reason: str = "",
    video_count: int = 0, asset_ids: Optional[List[int]] = None,
    upload_job_ids: Optional[List[int]] = None, stage: str = "",
) -> Dict[str, Any]:
    if status not in STATUSES:
        raise ValueError("未知的发布后素材状态")
    if video_count < 0 or video_count > 5000:
        raise ValueError("视频条数超出范围")
    task = connection.execute(
        "SELECT publish_queue_id, attempt_count FROM post_publish_material_runs WHERE publish_queue_id = ?",
        (queue_id,),
    ).fetchone()
    if not task:
        raise ValueError(f"发布后素材任务不存在：{queue_id}")
    assets = [int(item) for item in (asset_ids or []) if int(item) > 0]
    jobs = [int(item) for item in (upload_job_ids or []) if int(item) > 0]
    timestamp = now_text()
    connection.execute(
        "UPDATE post_publish_material_runs SET status = ?, reason = ?, video_count = ?, "
        "asset_ids_json = ?, upload_job_ids_json = ?, updated_at = ? WHERE publish_queue_id = ?",
        (status, reason[:2000], video_count, json.dumps(assets), json.dumps(jobs), timestamp, queue_id),
    )
    _record_event(connection, queue_id, int(task["attempt_count"]), status,
                  stage or status, reason, {"videoCount": video_count, "assetIds": assets, "uploadJobIds": jobs})
    connection.commit()
    row = connection.execute(
        "SELECT r.*, p.product_name FROM post_publish_material_runs r "
        "JOIN publish_queue p ON p.id = r.publish_queue_id WHERE r.publish_queue_id = ?", (queue_id,)
    ).fetchone()
    return {"ok": True, "run": _payload(row, _latest_event_stage(connection, queue_id))}


def get_run(connection: sqlite3.Connection, queue_id: int) -> Dict[str, Any]:
    row = connection.execute(
        "SELECT r.*, p.product_name FROM post_publish_material_runs r "
        "JOIN publish_queue p ON p.id = r.publish_queue_id WHERE r.publish_queue_id = ?", (queue_id,)
    ).fetchone()
    return {"ok": True, "run": _payload(row, _latest_event_stage(connection, queue_id)) if row else None}


def _with_cart_state(connection: sqlite3.Connection, row: sqlite3.Row) -> Dict[str, Any]:
    current_stage = row["current_stage"] if "current_stage" in row.keys() else _latest_event_stage(connection, int(row["publish_queue_id"]))
    item = _payload(row, str(current_stage or ""))
    table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='baiying_cart_video_downloads'"
    ).fetchone()
    if table:
        cart = connection.execute(
            "SELECT status, target_count, unique_count, available_count, error, next_retry_at "
            "FROM baiying_cart_video_downloads WHERE account_id=? AND product_id=?",
            (item["accountId"], item["productId"]),
        ).fetchone()
        if cart:
            item["cartDownload"] = {
                "status": cart["status"], "targetCount": cart["target_count"],
                "uniqueCount": cart["unique_count"], "availableCount": cart["available_count"],
                "error": cart["error"], "nextRetryAt": cart["next_retry_at"],
            }
    return item


def list_runs(connection: sqlite3.Connection, limit: int = 30, *, all_rows: bool = False) -> Dict[str, Any]:
    bounded = -1 if all_rows else min(max(int(limit), 1), 200)
    rows = connection.execute(
        "SELECT r.*, p.product_name, COALESCE((SELECT e.stage FROM post_publish_material_events e "
        "WHERE e.publish_queue_id = r.publish_queue_id ORDER BY e.id DESC LIMIT 1), '') AS current_stage "
        "FROM post_publish_material_runs r "
        "JOIN publish_queue p ON p.id = r.publish_queue_id "
        "ORDER BY r.updated_at DESC, r.publish_queue_id DESC LIMIT ?", (bounded,)
    ).fetchall()
    return {"ok": True, "rows": [_with_cart_state(connection, row) for row in rows]}


def due_runs(
    connection: sqlite3.Connection, limit: int = 30, *, publish_queue_ids: Optional[List[int]] = None,
) -> Dict[str, Any]:
    """只恢复确实有外部进展的发布后素材编排。

    ``enqueued`` 是已发布商品的待办，必须允许它按商品进入编排；
    ``awaiting_upload`` 和 ``needs_fill`` 是等待态，不是失败态。旧逻辑只要
    状态超过一分钟就再次调用 ``begin``，导致每分钟把 ``attempt_count`` 加一，
    即使上传队列和百应下载都没有任何变化也会形成重试风暴。这里要求对应的
    上传任务、百应下载检查点或已登记素材有新进展，才把任务交给 reconcile。
    """
    if publish_queue_ids is not None:
        if not isinstance(publish_queue_ids, list) or any(
            type(queue_id) is not int or not 1 <= queue_id <= 2**63 - 1 for queue_id in publish_queue_ids
        ):
            raise ValueError("发布后素材查询的队列 ID 无效")
        if not publish_queue_ids:
            return {"ok": True, "rows": []}
    scope_filter = " AND r.publish_queue_id IN (SELECT value FROM json_each(?))" if publish_queue_ids is not None else ""
    scope_parameters = [json.dumps(publish_queue_ids)] if publish_queue_ids is not None else []
    cutoff = (datetime.now() - timedelta(seconds=60)).isoformat(timespec="seconds")
    settings = _settings(connection)
    # 绑定修复后自动恢复一次之前被挡住的任务。必须是启用账号、唯一关联、
    # 广告主 ID 为 8-20 位纯数字；自动下载总开关关闭时绝不触发。
    valid_binding = (
        "EXISTS (SELECT 1 FROM accounts a "
        "JOIN qianchuan_principal_accounts principal ON principal.id=a.qianchuan_principal_id "
        "JOIN qianchuan_accounts q ON trim(coalesce(q.qc_id,''))=trim(coalesce(a.qianchuan_id,'')) "
        "WHERE a.id=r.account_id AND a.status='active' "
        "AND length(trim(coalesce(a.qianchuan_id,''))) BETWEEN 8 AND 20 "
        "AND trim(a.qianchuan_id) NOT GLOB '*[^0-9]*' "
        "AND (SELECT COUNT(*) FROM qianchuan_accounts q2 "
        "WHERE trim(coalesce(q2.qc_id,''))=trim(coalesce(a.qianchuan_id,'')))=1 "
        "AND (SELECT COUNT(*) FROM account_qianchuan aq WHERE aq.account_row_id=a.id)=1 "
        "AND EXISTS (SELECT 1 FROM account_qianchuan aq WHERE aq.account_row_id=a.id "
        "AND aq.qianchuan_row_id=q.id) "
        "AND ((r.qianchuan_account_id IS NULL AND r.principal_account_id IS NULL "
        "AND coalesce(r.advertiser_id,'')='') OR "
        "(r.qianchuan_account_id=q.id AND r.principal_account_id=principal.id "
        "AND r.advertiser_id=trim(q.qc_id))))"
    )
    # 下载与上传可在本次编排落库前完成，从本次开始时刻检查这些结果。
    attempt_started = (
        "COALESCE((SELECT MIN(e.created_at) FROM post_publish_material_events e "
        "WHERE e.publish_queue_id=r.publish_queue_id AND e.attempt_count=r.attempt_count "
        "AND e.status='running'),r.updated_at)"
    )
    upload_columns = {str(row["name"]) for row in connection.execute("PRAGMA table_info(qianchuan_upload_jobs)")}
    completed_during_attempt = (f"OR (j.completed_at IS NOT NULL AND j.completed_at>={attempt_started})"
                                if "completed_at" in upload_columns else "")
    upload_changed = (
        "EXISTS (SELECT 1 FROM qianchuan_upload_jobs j "
        "WHERE j.account_id=r.account_id AND j.product_id=r.product_id "
        "AND (r.qianchuan_account_id IS NULL OR j.qianchuan_account_id=r.qianchuan_account_id) "
        f"AND (j.updated_at>r.updated_at {completed_during_attempt}))"
        if {"account_id", "product_id", "qianchuan_account_id", "updated_at"} <= upload_columns else "0"
    )
    has_cart_downloads = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='baiying_cart_video_downloads'"
    ).fetchone() is not None
    cart_changed = (
        "EXISTS (SELECT 1 FROM baiying_cart_video_downloads d "
        "WHERE d.account_id=r.account_id AND d.product_id=r.product_id "
        "AND d.updated_at>r.updated_at)"
        if has_cart_downloads else "0"
    )
    asset_columns = {str(row["name"]) for row in connection.execute("PRAGMA table_info(assets)")}
    asset_changed = (
        "EXISTS (SELECT 1 FROM assets a WHERE a.account_id=r.account_id "
        "AND a.product_id=r.product_id AND a.source_type='web_download' AND a.status='ready' "
        f"AND a.created_at>={attempt_started})"
        if {"account_id", "product_id", "source_type", "status", "created_at"} <= asset_columns else "0"
    )
    stale_cutoff = (datetime.now() - timedelta(minutes=30)).isoformat(timespec="seconds")
    rows = connection.execute(
        "SELECT r.*, p.product_name FROM post_publish_material_runs r "
        "JOIN publish_queue p ON p.id=r.publish_queue_id "
        "WHERE p.platform_status='published' AND (r.status='enqueued' "
        f"OR (r.status='awaiting_upload' AND ({upload_changed} OR {asset_changed})) "
        f"OR (r.status IN ('needs_fill','candidate_exhausted') "
        f"AND ({upload_changed} OR {cart_changed} OR {asset_changed})) "
        "OR (r.status='running' AND r.updated_at<=?) "
        f"OR (r.status='blocked_binding' AND r.attempt_count < 2 AND {valid_binding} AND ?=1)) "
        "AND r.updated_at<=?" + scope_filter + " ORDER BY r.updated_at, r.publish_queue_id LIMIT ?",
        (stale_cutoff, int(settings["enabled"]), cutoff, *scope_parameters, min(max(limit, 1), 100)),
    ).fetchall()
    return {"ok": True, "rows": [_payload(row) for row in rows]}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="发布成功后的千川素材本机状态")
    parser.add_argument("--db", type=Path, default=Path(DEFAULT_DB_PATH))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("settings-get")
    setting = commands.add_parser("settings-set")
    setting.add_argument("--enabled", type=int, choices=(0, 1), required=True)
    start = commands.add_parser("begin")
    start.add_argument("--publish-queue-id", type=int, required=True)
    start.add_argument("--trigger", default="published")
    queue = commands.add_parser("queue")
    queue.add_argument("--publish-queue-id", type=int, required=True)
    queue.add_argument("--trigger", default="published")
    again = commands.add_parser("retry")
    again.add_argument("--publish-queue-id", type=int, required=True)
    again.add_argument("--trigger", default="manual_retry")
    update = commands.add_parser("update")
    update.add_argument("--publish-queue-id", type=int, required=True)
    update.add_argument("--status", choices=sorted(STATUSES), required=True)
    update.add_argument("--reason", default="")
    update.add_argument("--video-count", type=int, default=0)
    update.add_argument("--asset-ids-json", default="[]")
    update.add_argument("--upload-job-ids-json", default="[]")
    update.add_argument("--stage", default="")
    scope = commands.add_parser("check-targets")
    scope.add_argument("--publish-queue-ids-json", required=True)
    for command in (start, again, scope):
        command.add_argument("--account-id", type=int)
        command.add_argument("--qianchuan-account-id", type=int)
        command.add_argument("--principal-account-id", type=int)
        command.add_argument("--advertiser-id", default="")
    get = commands.add_parser("get")
    get.add_argument("--publish-queue-id", type=int, required=True)
    listing = commands.add_parser("list")
    listing.add_argument("--limit", type=int, default=30)
    listing.add_argument("--all-rows", action="store_true")
    due = commands.add_parser("due")
    due.add_argument("--limit", type=int, default=30)
    due.add_argument("--scope-to-stdin", action="store_true", help="从标准输入读取待查询的发布队列 ID 数组")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        target = None
        if args.command in {"begin", "retry", "check-targets"} and (
            args.account_id is not None or args.qianchuan_account_id is not None or
            args.principal_account_id is not None or args.advertiser_id
        ):
            if not (args.account_id and args.account_id > 0 and args.qianchuan_account_id
                    and args.qianchuan_account_id > 0 and args.principal_account_id
                    and args.principal_account_id > 0 and args.advertiser_id):
                raise ValueError("须同时指定抖音账号、千川账户、主体账号与广告主 ID")
            target = (args.account_id, args.qianchuan_account_id, args.principal_account_id, args.advertiser_id)
        with connect(args.db) as connection:
            ensure_schema(connection)
            if args.command == "settings-get":
                result = _settings(connection)
            elif args.command == "settings-set":
                result = settings_set(connection, bool(args.enabled))
            elif args.command == "begin":
                result = begin(connection, args.publish_queue_id, args.trigger, target)
            elif args.command == "queue":
                result = queue_pending(connection, args.publish_queue_id, args.trigger)
            elif args.command == "retry":
                result = retry(connection, args.publish_queue_id, args.trigger, target)
            elif args.command == "check-targets":
                queue_ids = json.loads(args.publish_queue_ids_json)
                if target is None or not isinstance(queue_ids, list) or len(queue_ids) > 500 or any(
                    type(value) is not int or value < 1 for value in queue_ids
                ):
                    raise ValueError("请选择有效的广告主和本轮发布任务")
                result = check_targets(connection, queue_ids, target)
            elif args.command == "update":
                assets = json.loads(args.asset_ids_json)
                jobs = json.loads(args.upload_job_ids_json)
                if not isinstance(assets, list) or not isinstance(jobs, list):
                    raise ValueError("素材 ID 与上传任务 ID 必须是 JSON 数组")
                result = update_run(connection, args.publish_queue_id, args.status, args.reason,
                                    args.video_count, assets, jobs, args.stage)
            elif args.command == "get":
                result = get_run(connection, args.publish_queue_id)
            elif args.command == "list":
                result = list_runs(connection, args.limit, all_rows=args.all_rows)
            elif args.command == "due":
                queue_ids = json.load(sys.stdin) if args.scope_to_stdin else None
                if args.scope_to_stdin and not isinstance(queue_ids, list):
                    raise ValueError("发布后素材查询需要队列 ID 数组")
                result = due_runs(connection, args.limit, publish_queue_ids=queue_ids)
            else:
                raise ValueError("未知命令")
        return emit(result)
    except (ValueError, OSError, sqlite3.Error, json.JSONDecodeError) as error:
        return emit({"ok": False, "error": str(error)}, 1)


if __name__ == "__main__":
    sys.exit(main())
