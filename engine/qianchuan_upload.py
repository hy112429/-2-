#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Step 17 千川素材上传本地队列：资格、独立配额和可核查的结果检查点。

本模块不访问千川。浏览器执行器只在 claim 后处理单条任务，再以 complete/fail
写回。SQLite 的 BEGIN IMMEDIATE 保证同一数据库文件内的预占与状态迁移串行；
多台电脑各自持有数据库时不能据此承诺全局配额，部署时需要共享登记服务。
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import subprocess
import sys
from uuid import uuid4
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from db import DEFAULT_DB_PATH, connect, emit, now_text
from moving_watermark_quality import ALGORITHM_VERSION, inspect_video


DEFAULT_LIMITS = {
    "perProductVideos": 10,
    "perAccountProducts": 5,
    "perAccountVideos": 50,
    "perGroupProducts": 25,
    "perGroupVideos": 250,
    "maxConcurrentUploads": 1,
    "minStepDelayMs": 800,
    "maxStepDelayMs": 2000,
}
OCCUPIED_STATUSES = ("queued", "uploading", "needs_review", "succeeded")
MAX_DEFER_DAYS = 366
AUTO_RETRY_DELAYS_MINUTES = (5, 15, 60)
MAX_UPLOAD_VIDEO_BYTES = 1_000_000_000
VIDEO_SPEC_VERSION = 1
VIDEO_SPEC_TIMEOUT = "文件规格读取超时，请核对原片"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS qianchuan_quota_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS qianchuan_quota_group_members (
    account_id INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
    group_id INTEGER NOT NULL REFERENCES qianchuan_quota_groups(id),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS qianchuan_quota_settings (
    account_id INTEGER PRIMARY KEY,
    per_product_videos INTEGER NOT NULL,
    per_account_products INTEGER NOT NULL,
    per_account_videos INTEGER NOT NULL,
    per_group_products INTEGER NOT NULL,
    per_group_videos INTEGER NOT NULL,
    max_concurrent_uploads INTEGER NOT NULL DEFAULT 1,
    min_step_delay_ms INTEGER NOT NULL DEFAULT 800,
    max_step_delay_ms INTEGER NOT NULL DEFAULT 2000,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS qianchuan_upload_preferences (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    auto_retry_enabled INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS qianchuan_upload_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    asset_id INTEGER NOT NULL,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    qianchuan_account_id INTEGER NOT NULL REFERENCES qianchuan_accounts(id),
    principal_account_id INTEGER,
    advertiser_id TEXT NOT NULL DEFAULT '',
    quota_group_id INTEGER NOT NULL REFERENCES qianchuan_quota_groups(id),
    product_id TEXT NOT NULL,
    file_path TEXT NOT NULL,
    material_name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    scheduled_date TEXT NOT NULL,
    remote_material_id TEXT NOT NULL DEFAULT '',
    review_status TEXT NOT NULL DEFAULT '',
    material_evaluation TEXT NOT NULL DEFAULT '',
    evaluation_checked_at TEXT NOT NULL DEFAULT '',
    error_code TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT '',
    failure_stage TEXT NOT NULL DEFAULT '',
    screenshot_path TEXT NOT NULL DEFAULT '',
    submit_attempted INTEGER NOT NULL DEFAULT 0,
    auto_retry_count INTEGER NOT NULL DEFAULT 0,
    next_retry_at TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(asset_id, account_id)
);
CREATE INDEX IF NOT EXISTS idx_qc_jobs_schedule
    ON qianchuan_upload_jobs(status, scheduled_date, account_id);
CREATE INDEX IF NOT EXISTS idx_qc_jobs_status_id
    ON qianchuan_upload_jobs(status, id);
CREATE INDEX IF NOT EXISTS idx_qc_jobs_review_account
    ON qianchuan_upload_jobs(status, qianchuan_account_id);
CREATE INDEX IF NOT EXISTS idx_qc_jobs_quota
    ON qianchuan_upload_jobs(quota_group_id, scheduled_date, product_id);
CREATE TABLE IF NOT EXISTS qianchuan_upload_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES qianchuan_upload_jobs(id),
    stage TEXT NOT NULL,
    outcome TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    screenshot_path TEXT NOT NULL DEFAULT '',
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_qc_events_job ON qianchuan_upload_events(job_id, id);
CREATE TABLE IF NOT EXISTS qianchuan_asset_quality_checks (
    asset_id INTEGER PRIMARY KEY,
    file_path TEXT NOT NULL,
    file_size INTEGER NOT NULL,
    file_mtime_ns INTEGER NOT NULL,
    algorithm_version INTEGER NOT NULL,
    verdict TEXT NOT NULL,
    reason TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    checked_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS qianchuan_asset_video_specs (
    asset_id INTEGER PRIMARY KEY,
    file_path TEXT NOT NULL,
    file_size INTEGER NOT NULL,
    file_mtime_ns INTEGER NOT NULL,
    spec_version INTEGER NOT NULL,
    reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS qianchuan_product_upload_status (
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    product_id TEXT NOT NULL,
    status TEXT NOT NULL,
    uploaded_count INTEGER NOT NULL DEFAULT 0,
    last_remote_material_id TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY(account_id, product_id)
);
"""


def ensure_schema(connection: sqlite3.Connection) -> None:
    """只新增千川专用表，不改动抖音发布及选品旧表。"""
    connection.executescript(SCHEMA_SQL)
    settings_columns = {str(row["name"]) for row in connection.execute("PRAGMA table_info(qianchuan_quota_settings)")}
    for column, ddl in (
        ("max_concurrent_uploads", "INTEGER NOT NULL DEFAULT 1"),
        ("min_step_delay_ms", "INTEGER NOT NULL DEFAULT 800"),
        ("max_step_delay_ms", "INTEGER NOT NULL DEFAULT 2000"),
    ):
        if column not in settings_columns:
            connection.execute(f"ALTER TABLE qianchuan_quota_settings ADD COLUMN {column} {ddl}")
    job_columns = {str(row["name"]) for row in connection.execute("PRAGMA table_info(qianchuan_upload_jobs)")}
    for column, ddl in (
        ("principal_account_id", "INTEGER"),
        ("advertiser_id", "TEXT NOT NULL DEFAULT ''"),
        ("auto_retry_count", "INTEGER NOT NULL DEFAULT 0"),
        ("next_retry_at", "TEXT"),
        ("review_status", "TEXT NOT NULL DEFAULT ''"),
        ("material_evaluation", "TEXT NOT NULL DEFAULT ''"),
        ("evaluation_checked_at", "TEXT NOT NULL DEFAULT ''"),
        ("verification_name", "TEXT NOT NULL DEFAULT ''"),
        ("verification_checked_at", "TEXT NOT NULL DEFAULT ''"),
    ):
        if column not in job_columns:
            connection.execute(f"ALTER TABLE qianchuan_upload_jobs ADD COLUMN {column} {ddl}")
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_qc_jobs_evaluation "
        "ON qianchuan_upload_jobs(status, evaluation_checked_at, id)"
    )
    connection.execute(
        "INSERT OR IGNORE INTO qianchuan_upload_preferences (id, auto_retry_enabled, updated_at) "
        "VALUES (1, 1, ?)", (now_text(),),
    )
    connection.execute(
        "INSERT OR IGNORE INTO qianchuan_quota_settings "
        "(account_id, per_product_videos, per_account_products, per_account_videos, "
        "per_group_products, per_group_videos, max_concurrent_uploads, "
        "min_step_delay_ms, max_step_delay_ms, updated_at) "
        "VALUES (0, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (*DEFAULT_LIMITS.values(), now_text()),
    )
    connection.commit()


def retry_config(connection: sqlite3.Connection, enabled: Optional[bool] = None) -> Dict[str, Any]:
    if enabled is not None:
        connection.commit()
        connection.execute("BEGIN IMMEDIATE")
        try:
            timestamp = now_text()
            connection.execute(
                "UPDATE qianchuan_upload_preferences SET auto_retry_enabled = ?, updated_at = ? WHERE id = 1",
                (1 if enabled else 0, timestamp),
            )
            if not enabled:
                waiting = connection.execute(
                    "SELECT id FROM qianchuan_upload_jobs "
                    "WHERE status = 'queued' AND next_retry_at IS NOT NULL"
                ).fetchall()
                for row in waiting:
                    job_id = int(row["id"])
                    connection.execute(
                        "UPDATE qianchuan_upload_jobs SET status = 'failed', next_retry_at = NULL, "
                        "error_code = 'AUTO_RETRY_DISABLED', completed_at = ?, updated_at = ? WHERE id = ?",
                        (timestamp, timestamp, job_id),
                    )
                    _event(connection, job_id, "auto_retry", "disabled", "自动重试已关闭，等待人工处理",
                           details={"quotaHeld": False})
            connection.commit()
        except Exception:
            connection.rollback()
            raise
    row = connection.execute(
        "SELECT auto_retry_enabled FROM qianchuan_upload_preferences WHERE id = 1"
    ).fetchone()
    return {"ok": True, "autoRetryEnabled": bool(row[0]) if row else True,
            "retryDelaysMinutes": list(AUTO_RETRY_DELAYS_MINUTES)}


def _table_exists(connection: sqlite3.Connection, table: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone() is not None


def _asset_columns(connection: sqlite3.Connection) -> set[str]:
    if not _table_exists(connection, "assets"):
        return set()
    return {str(row["name"]) for row in connection.execute("PRAGMA table_info(assets)")}


def _required_asset_schema(connection: sqlite3.Connection) -> None:
    needed = {"id", "file_path", "file_name", "status", "product_id", "account_id", "source_type"}
    missing = needed - _asset_columns(connection)
    if missing:
        raise ValueError("素材库尚未完成 Step 17 字段迁移：" + ", ".join(sorted(missing)))


def _event(
    connection: sqlite3.Connection, job_id: int, stage: str, outcome: str,
    reason: str = "", screenshot_path: str = "", details: Optional[Dict[str, Any]] = None,
) -> None:
    connection.execute(
        "INSERT INTO qianchuan_upload_events "
        "(job_id, stage, outcome, reason, screenshot_path, details_json, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (job_id, stage, outcome, reason[:2000], screenshot_path,
         json.dumps(details or {}, ensure_ascii=False), now_text()),
    )


def record_event(
    connection: sqlite3.Connection, job_id: int, stage: str, outcome: str,
    reason: str = "", screenshot_path: str = "", details: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if not connection.execute("SELECT 1 FROM qianchuan_upload_jobs WHERE id = ?", (job_id,)).fetchone():
        raise ValueError(f"千川上传任务不存在：{job_id}")
    if not stage.strip() or not outcome.strip():
        raise ValueError("阶段和结果不能为空")
    _event(connection, job_id, stage.strip(), outcome.strip(), reason, screenshot_path, details)
    connection.commit()
    return {"ok": True, "jobId": job_id, "stage": stage, "outcome": outcome}


def _limits(connection: sqlite3.Connection, account_id: int) -> Dict[str, int]:
    row = connection.execute(
        "SELECT * FROM qianchuan_quota_settings WHERE account_id IN (0, ?) "
        "ORDER BY account_id DESC LIMIT 1", (account_id,),
    ).fetchone()
    if row is None:
        return DEFAULT_LIMITS.copy()
    return {
        "perProductVideos": int(row["per_product_videos"]),
        "perAccountProducts": int(row["per_account_products"]),
        "perAccountVideos": int(row["per_account_videos"]),
        "perGroupProducts": int(row["per_group_products"]),
        "perGroupVideos": int(row["per_group_videos"]),
        "maxConcurrentUploads": int(row["max_concurrent_uploads"]),
        "minStepDelayMs": int(row["min_step_delay_ms"]),
        "maxStepDelayMs": int(row["max_step_delay_ms"]),
    }


def quota_config(
    connection: sqlite3.Connection, account_id: int = 0,
    updates: Optional[Dict[str, int]] = None,
) -> Dict[str, Any]:
    if account_id < 0:
        raise ValueError("账号 ID 不能为负")
    if account_id and not connection.execute("SELECT 1 FROM accounts WHERE id = ?", (account_id,)).fetchone():
        raise ValueError(f"账号不存在：{account_id}")
    if updates:
        if not set(updates).issubset(DEFAULT_LIMITS):
            raise ValueError("未知配额字段")
        if any(not isinstance(value, int) for value in updates.values()):
            raise ValueError("配置必须为整数")
        values = _limits(connection, account_id)
        values.update(updates)
        if any(values[key] < 1 for key in (
            "perProductVideos", "perAccountProducts", "perAccountVideos",
            "perGroupProducts", "perGroupVideos", "maxConcurrentUploads",
        )) or values["minStepDelayMs"] < 1 or values["maxStepDelayMs"] < values["minStepDelayMs"]:
            raise ValueError("配额/并发须为正整数，步骤延时须满足 1 ≤ 最小值 ≤ 最大值")
        connection.execute(
            "INSERT INTO qianchuan_quota_settings "
            "(account_id, per_product_videos, per_account_products, per_account_videos, "
            "per_group_products, per_group_videos, max_concurrent_uploads, "
            "min_step_delay_ms, max_step_delay_ms, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(account_id) DO UPDATE SET "
            "per_product_videos=excluded.per_product_videos, "
            "per_account_products=excluded.per_account_products, "
            "per_account_videos=excluded.per_account_videos, "
            "per_group_products=excluded.per_group_products, "
            "per_group_videos=excluded.per_group_videos, "
            "max_concurrent_uploads=excluded.max_concurrent_uploads, "
            "min_step_delay_ms=excluded.min_step_delay_ms, "
            "max_step_delay_ms=excluded.max_step_delay_ms, updated_at=excluded.updated_at",
            (account_id, *values.values(), now_text()),
        )
        connection.commit()
    return {"ok": True, "accountId": account_id, "limits": _limits(connection, account_id),
            "quotaScope": "local_sqlite"}


def _group_for_account(connection: sqlite3.Connection, account_id: int) -> int:
    row = connection.execute(
        "SELECT group_id FROM qianchuan_quota_group_members WHERE account_id = ?", (account_id,)
    ).fetchone()
    if row:
        return int(row["group_id"])
    # 固定登记分组，避免按数据库 ID 临时重算引起配额漂移。一个组最多五个账号。
    group = connection.execute(
        "SELECT g.id FROM qianchuan_quota_groups g "
        "LEFT JOIN qianchuan_quota_group_members m ON m.group_id = g.id "
        "GROUP BY g.id HAVING COUNT(m.account_id) < 5 ORDER BY g.id LIMIT 1"
    ).fetchone()
    if group:
        group_id = int(group["id"])
    else:
        cursor = connection.execute(
            "INSERT INTO qianchuan_quota_groups(name, created_at) VALUES (?, ?)",
            ("千川配额组-" + datetime.now().strftime("%Y%m%d%H%M%S%f"), now_text()),
        )
        group_id = int(cursor.lastrowid)
    connection.execute(
        "INSERT INTO qianchuan_quota_group_members(account_id, group_id, created_at) VALUES (?, ?, ?)",
        (account_id, group_id, now_text()),
    )
    return group_id


def list_targets(connection: sqlite3.Connection) -> Dict[str, Any]:
    rows = connection.execute(
        """SELECT a.id AS account_id, a.name AS account_name, a.douyin_id,
                  a.status AS account_status, a.qianchuan_id AS advertiser_id,
                  a.qianchuan_principal_id AS principal_account_id, p.name AS principal_name,
                  q.id AS qianchuan_account_id, q.qc_name, q.qc_id, q.login_state,
                  (SELECT COUNT(*) FROM qianchuan_accounts x
                   WHERE trim(coalesce(x.qc_id,''))=trim(coalesce(a.qianchuan_id,''))) AS advertiser_profile_count,
                  (SELECT COUNT(*) FROM account_qianchuan aq WHERE aq.account_row_id=a.id) AS active_legacy_binding_count,
                  m.group_id AS quota_group_id
           FROM accounts a
           LEFT JOIN qianchuan_principal_accounts p ON p.id=a.qianchuan_principal_id
           LEFT JOIN qianchuan_accounts q ON q.id=(SELECT MIN(x.id) FROM qianchuan_accounts x
               WHERE trim(coalesce(x.qc_id,''))=trim(coalesce(a.qianchuan_id,'')))
           LEFT JOIN qianchuan_quota_group_members m ON m.account_id=a.id
           ORDER BY a.id"""
    ).fetchall()
    result = []
    for raw in rows:
        row = dict(raw)
        advertiser_id = str(row.get("advertiser_id") or "").strip()
        if int(row["active_legacy_binding_count"] or 0) > 1:
            reason = "旧广告主关联存在多绑，需要人工核对"
        elif not re.fullmatch(r"\d{8,20}", advertiser_id):
            reason = "请填写 8–20 位千川广告主 ID"
        elif int(row["advertiser_profile_count"] or 0) != 1:
            reason = "广告主 ID 对应的本机档案不唯一"
        elif not row.get("qianchuan_account_id") or int(row["active_legacy_binding_count"] or 0) != 1:
            reason = "广告主档案尚未唯一绑定到百应账号"
        elif not row.get("principal_account_id") or not row.get("principal_name"):
            reason = "请为百应账号绑定主体千川登录账号"
        elif str(row.get("qc_id") or "").strip() != advertiser_id:
            reason = "广告主档案与百应账号保存的 ID 不一致"
        else:
            reason = ""
        row["target_error"] = reason
        row["target_ready"] = not reason and row["account_status"] == "active"
        result.append(row)
    return {"ok": True, "rows": result, "quotaScope": "local_sqlite"}


def product_quota_remaining(
    connection: sqlite3.Connection, account_id: int, product_id: str,
    today: Optional[date] = None,
) -> Dict[str, Any]:
    """只读计算 Step17 当日可为该商品预占的素材条数。"""
    product_id = str(product_id or "").strip()
    if account_id < 1 or not product_id:
        raise ValueError("抖音账号 ID 与商品 ID 必填")
    if not connection.execute("SELECT 1 FROM accounts WHERE id = ?", (account_id,)).fetchone():
        raise ValueError(f"账号不存在：{account_id}")
    today = today or date.today()
    limits = _limits(connection, account_id)
    group_row = connection.execute(
        "SELECT group_id FROM qianchuan_quota_group_members WHERE account_id = ?", (account_id,)
    ).fetchone()
    group_id = int(group_row["group_id"]) if group_row else 0
    if group_id:
        members = connection.execute(
            "SELECT account_id FROM qianchuan_quota_group_members WHERE group_id = ?", (group_id,)
        ).fetchall()
        group_limits = [_limits(connection, int(member["account_id"])) for member in members]
    else:
        # 尚未分组时，enqueue 会为该账号创建新组；新组目前仅含此账号。
        group_limits = [limits]
    group_product_cap = min(item["perGroupProducts"] for item in group_limits)
    group_video_cap = min(item["perGroupVideos"] for item in group_limits)
    usage = _quota_usage(connection, account_id, group_id, product_id, today.isoformat())
    product_remaining = max(0, limits["perProductVideos"] - usage["productVideos"])
    account_remaining = max(0, limits["perAccountVideos"] - usage["accountVideos"])
    group_remaining = max(0, group_video_cap - usage["groupVideos"])
    if usage["newAccountProduct"] and usage["accountProducts"] >= limits["perAccountProducts"]:
        account_remaining = 0
    if usage["newGroupProduct"] and usage["groupProducts"] >= group_product_cap:
        group_remaining = 0
    remaining = min(product_remaining, account_remaining, group_remaining)
    return {
        "ok": True, "accountId": account_id, "productId": product_id,
        "date": today.isoformat(), "remaining": remaining,
        "limits": limits,
        "usage": usage,
        "quotaGroupId": group_id or None,
        "quotaScope": "local_sqlite",
    }


def material_review_progress(connection: sqlite3.Connection, account_id: int, qc_id: int,
                             product_id: str, principal_id: int, advertiser_id: str) -> Dict[str, Any]:
    rows = connection.execute("""SELECT status, remote_material_id, review_status, material_evaluation
        FROM qianchuan_upload_jobs WHERE account_id=? AND qianchuan_account_id=? AND product_id=?
        AND principal_account_id=? AND advertiser_id=? ORDER BY id""",
        (account_id, qc_id, product_id, principal_id, advertiser_id)).fetchall()
    uploaded: set[str] = set()
    pending: set[str] = set()
    decided: set[str] = set()
    approved: dict[str, int] = {}
    for row in rows:
        material_id = str(row["remote_material_id"] or "")
        if row["status"] != "succeeded" or not re.fullmatch(r"\d{8,20}", material_id):
            continue
        uploaded.add(material_id)
        review = str(row["review_status"] or "").strip()
        evaluation = str(row["material_evaluation"] or "").strip()
        rejected = re.search("搬运|低质|劣质|违规|不通过|未通过|审核失败|拒绝|驳回", review + " " + evaluation)
        if rejected:
            decided.add(material_id)
            approved[material_id] = -1
        elif review in {"审核通过", "已通过", "通过"}:
            decided.add(material_id)
            tags = set(re.split(r"[\s、,，|/；;]+", evaluation))
            priority = int(bool(tags & {"优质", "优质素材", "首发", "首发素材"}))
            if approved.get(material_id, 0) >= 0:
                approved[material_id] = max(approved.get(material_id, 0), priority)
        else:
            pending.add(material_id)
    ranked = sorted((material_id for material_id, priority in approved.items() if priority >= 0),
                    key=approved.__getitem__, reverse=True)
    return {"uploadedCount": len(uploaded), "pendingReviewCount": len(pending - decided),
            "approvedIds": ranked,
            "pendingUploadCount": sum(row["status"] in {"queued", "uploading", "needs_review"} for row in rows),
            "activeUploadCount": sum(row["status"] in {"queued", "uploading"} for row in rows)}


def product_progress(connection: sqlite3.Connection, account_id: int,
                     product_id: str, qianchuan_account_id: int | None = None) -> Dict[str, Any]:
    """仅将已确认素材和实际上传中的新任务计入补料进度。"""
    if account_id < 1 or not product_id.strip():
        raise ValueError("抖音账号 ID 与商品 ID 必填")
    params: list[Any] = [account_id, product_id]
    scope = ""
    if qianchuan_account_id is not None:
        scope = " AND qianchuan_account_id=?"
        params.append(_target(connection, account_id, qianchuan_account_id))
    rows = connection.execute(
        "SELECT id, status, remote_material_id, material_evaluation, review_status FROM qianchuan_upload_jobs "
        "WHERE account_id=? AND product_id=?" + scope + " ORDER BY id",
        params,
    ).fetchall()
    remote_ids = {str(row["remote_material_id"]) for row in rows
                  if row["status"] == "succeeded" and row["remote_material_id"]
                  and (qianchuan_account_id is None or (
                      re.fullmatch(r"\d{8,20}", row["remote_material_id"])
                      and "搬运" not in (row["material_evaluation"] or "")
                      and not re.search("不通过|拒绝|违规", row["review_status"] or "")
                  ))}
    pending = [int(row["id"]) for row in rows
               if row["status"] in ("queued", "uploading", "needs_review")]
    review = [int(row["id"]) for row in rows if row["status"] == "needs_review"]
    active = sum(row["status"] in ("queued", "uploading") for row in rows)
    received: dict[str, Any] = {}
    settings_columns = {row["name"] for row in connection.execute("PRAGMA table_info(qianchuan_plan_settings)")}
    review_mode = (connection.execute("SELECT review_before_publish FROM qianchuan_plan_settings WHERE qianchuan_account_id=?",
                                      (qianchuan_account_id,)).fetchone()
                   if qianchuan_account_id is not None and "review_before_publish" in settings_columns else None)
    if review_mode and review_mode["review_before_publish"]:
        target = connection.execute(
            "SELECT qianchuan_principal_id,qianchuan_id FROM accounts WHERE id=?", (account_id,)).fetchone()
        audit = material_review_progress(connection, account_id, qianchuan_account_id, product_id,
                                         int(target["qianchuan_principal_id"]), str(target["qianchuan_id"]).strip())
        received = {"reviewBeforePublish": True, "receivedUniqueCount": audit["uploadedCount"],
                    "scopedActiveUploadCount": audit["activeUploadCount"]}
    return {"ok": True, "accountId": account_id, "productId": product_id, **received,
            "uploadedUniqueCount": len(remote_ids), "pendingCount": len(pending),
            "activePendingCount": active, "pendingJobIds": pending, "needsReviewJobIds": review,
            "successfulJobCount": sum(row["status"] == "succeeded" for row in rows)}


def _quality_fingerprint(path: Path) -> tuple[str, int, int]:
    stat = path.stat()
    return str(path), stat.st_size, stat.st_mtime_ns


def _cached_quality(connection: sqlite3.Connection, asset_id: int, path: Path) -> Optional[sqlite3.Row]:
    row = connection.execute(
        "SELECT * FROM qianchuan_asset_quality_checks WHERE asset_id = ?", (asset_id,)
    ).fetchone()
    if row is None:
        return None
    try:
        fingerprint = _quality_fingerprint(path)
    except OSError:
        return None
    if (row["file_path"], row["file_size"], row["file_mtime_ns"]) != fingerprint:
        return None
    return row if row["algorithm_version"] == ALGORITHM_VERSION else None


def _check_quality(connection: sqlite3.Connection, asset_id: int, path: Path) -> None:
    """OCR 在数据库写锁外执行；只缓存当前文件和当前规则的结果。"""
    if _cached_quality(connection, asset_id, path) is not None:
        return
    before = _quality_fingerprint(path)
    result = inspect_video(path)
    if before != _quality_fingerprint(path):
        raise ValueError(f"素材 {asset_id} 在质检期间发生变化，请重新入队")
    connection.execute(
        "INSERT INTO qianchuan_asset_quality_checks "
        "(asset_id, file_path, file_size, file_mtime_ns, algorithm_version, verdict, "
        "reason, evidence_json, checked_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(asset_id) DO UPDATE SET file_path=excluded.file_path, "
        "file_size=excluded.file_size, file_mtime_ns=excluded.file_mtime_ns, "
        "algorithm_version=excluded.algorithm_version, verdict=excluded.verdict, "
        "reason=excluded.reason, evidence_json=excluded.evidence_json, checked_at=excluded.checked_at",
        (asset_id, *before, ALGORITHM_VERSION, result["verdict"], result["reason"],
         json.dumps(result.get("evidence", {}), ensure_ascii=False), now_text()),
    )
    connection.commit()


def _quality_reason(connection: sqlite3.Connection, asset_id: int, path: Path) -> Optional[str]:
    row = _cached_quality(connection, asset_id, path)
    if row is None:
        raise ValueError(f"素材 {asset_id} 移动水印质检未完成，请重新尝试")
    return f"劣质：{row['reason']}" if row["verdict"] == "poor_quality" else None


def _cached_video_spec(connection: sqlite3.Connection, asset_id: int,
                       fingerprint: tuple[str, int, int]) -> Optional[str]:
    row = connection.execute("""SELECT reason FROM qianchuan_asset_video_specs
        WHERE asset_id=? AND file_path=? AND file_size=? AND file_mtime_ns=? AND spec_version=?""",
        (asset_id, *fingerprint, VIDEO_SPEC_VERSION)).fetchone()
    return row["reason"] if row else None


def eligible_assets(connection: sqlite3.Connection, account_id: int, limit: int = 200, *, all_rows: bool = False) -> Dict[str, Any]:
    _required_asset_schema(connection)
    account = connection.execute("SELECT name FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if not account:
        raise ValueError(f"账号不存在：{account_id}")
    publish_join = (
        "LEFT JOIN publish_queue p ON p.id = (SELECT MAX(id) FROM publish_queue "
        "WHERE account_id = a.account_id AND product_id = a.product_id "
        "AND platform_status = 'published') "
        if _table_exists(connection, "publish_queue")
        else "LEFT JOIN (SELECT NULL AS id, NULL AS published_at) p ON 1 = 0 "
    )
    rows = connection.execute(
        "SELECT a.id AS assetId, a.file_path AS filePath, a.file_name AS fileName, "
        "a.product_id AS productId, a.account_id AS accountId, a.source_type AS sourceType, "
        "p.id AS publishedTaskId, p.published_at AS publishedAt, "
        "j.id AS jobId, j.status AS uploadStatus "
        "FROM assets a "
        + publish_join +
        "LEFT JOIN qianchuan_upload_jobs j ON j.asset_id = a.id AND j.account_id = a.account_id "
        "WHERE a.account_id = ? AND a.source_type = 'web_download' "
        "AND a.status = 'ready' AND TRIM(COALESCE(a.product_id, '')) <> '' "
        "ORDER BY a.id DESC LIMIT ?", (account_id, -1 if all_rows else min(max(limit, 1), 1000)),
    ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        file_path = Path(item["filePath"])
        quality = _cached_quality(connection, int(item["assetId"]), file_path)
        item["qualityVerdict"] = quality["verdict"] if quality else "unchecked"
        item["eligible"] = bool(item["publishedTaskId"] and item["jobId"] is None
                                and file_path.suffix.lower() == ".mp4" and file_path.is_file()
                                and item["qualityVerdict"] != "poor_quality")
        if not item["publishedTaskId"]:
            item["reason"] = "该账号同商品尚未确认抖音发布"
        elif item["jobId"] is not None:
            item["reason"] = "已有千川上传任务"
        elif file_path.suffix.lower() != ".mp4" or not file_path.is_file():
            item["reason"] = "本地素材缺少可上传的 MP4 文件"
        elif item["qualityVerdict"] == "poor_quality":
            item["reason"] = f"劣质：{quality['reason']}"
            item["reasonCode"] = "moving_watermark"
        else:
            try:
                spec_reason = _cached_video_spec(connection, int(item["assetId"]), _quality_fingerprint(file_path))
            except OSError:
                spec_reason = None
            if spec_reason:
                item.update(eligible=False, reason=spec_reason, reasonCode="video_spec")
        result.append(item)
    return {"ok": True, "accountId": account_id, "rows": result}


def _validated_asset(connection: sqlite3.Connection, asset_id: int, account_id: int) -> sqlite3.Row:
    _required_asset_schema(connection)
    asset = connection.execute("SELECT * FROM assets WHERE id = ?", (asset_id,)).fetchone()
    if not asset:
        raise ValueError(f"素材不存在：{asset_id}")
    if asset["account_id"] is None or int(asset["account_id"]) != account_id:
        raise ValueError(f"素材 {asset_id} 账号归属不匹配或尚未核实")
    if str(asset["source_type"]) != "web_download":
        raise ValueError(f"素材 {asset_id} 不是已确认的网页下载素材")
    if str(asset["status"]) != "ready":
        raise ValueError(f"素材 {asset_id} 尚未就绪")
    product_id = str(asset["product_id"] or "").strip()
    if not product_id:
        raise ValueError(f"素材 {asset_id} 缺少商品 ID")
    file_path = Path(str(asset["file_path"]))
    if file_path.suffix.lower() != ".mp4" or not file_path.is_file():
        raise ValueError(f"素材 {asset_id} 缺少可上传的 MP4 文件")
    if not _table_exists(connection, "publish_queue") or not connection.execute(
        "SELECT 1 FROM publish_queue WHERE account_id = ? AND product_id = ? "
        "AND platform_status = 'published' LIMIT 1", (account_id, product_id),
    ).fetchone():
        raise ValueError(f"素材 {asset_id} 同账号商品尚未确认抖音发布")
    return asset


def _target(connection: sqlite3.Connection, account_id: int, qianchuan_account_id: Optional[int]) -> int:
    account = connection.execute(
        "SELECT id, status, qianchuan_id, qianchuan_principal_id FROM accounts WHERE id = ?", (account_id,)
    ).fetchone()
    if not account or account["status"] != "active":
        raise ValueError(f"账号不存在或未启用：{account_id}")
    advertiser_id = str(account["qianchuan_id"] or "").strip()
    if not re.fullmatch(r"\d{8,20}", advertiser_id):
        raise ValueError(f"百应账号 {account_id} 缺少有效的千川广告主 ID")
    principal_id = int(account["qianchuan_principal_id"] or 0)
    if principal_id < 1 or not connection.execute(
        "SELECT 1 FROM qianchuan_principal_accounts WHERE id=?", (principal_id,)
    ).fetchone():
        raise ValueError(f"百应账号 {account_id} 尚未绑定主体千川登录账号")
    profiles = connection.execute(
        "SELECT id FROM qianchuan_accounts WHERE trim(coalesce(qc_id,''))=? ORDER BY id",
        (advertiser_id,),
    ).fetchall()
    if len(profiles) != 1:
        raise ValueError(f"广告主 ID {advertiser_id} 对应本机档案 {len(profiles)} 个，必须唯一")
    target_id = int(profiles[0]["id"])
    bindings = connection.execute(
        "SELECT qianchuan_row_id FROM account_qianchuan WHERE account_row_id=? ORDER BY id",
        (account_id,),
    ).fetchall()
    if len(bindings) != 1 or int(bindings[0]["qianchuan_row_id"]) != target_id:
        raise ValueError(f"百应账号 {account_id} 的广告主档案关联尚未唯一确认")
    if qianchuan_account_id is not None and int(qianchuan_account_id) != target_id:
        raise ValueError(f"所选广告主档案已不属于百应账号 {account_id} 当前绑定")
    return target_id


def _validate_job_target_snapshot(connection: sqlite3.Connection, row: sqlite3.Row) -> tuple[int, str, int]:
    profile_id = int(row["qianchuan_account_id"])
    advertiser_id = str(row["advertiser_id"] or "").strip()
    principal_id = int(row["principal_account_id"] or 0)
    if not re.fullmatch(r"\d{8,20}", advertiser_id) or principal_id < 1:
        raise ValueError("历史上传任务缺少主体或广告主快照，已阻止自动执行；请人工确认原目标")
    profile = connection.execute(
        "SELECT qc_id FROM qianchuan_accounts WHERE id=?", (profile_id,)
    ).fetchone()
    principal = connection.execute(
        "SELECT 1 FROM qianchuan_principal_accounts WHERE id=?", (principal_id,)
    ).fetchone()
    if not profile or str(profile["qc_id"] or "").strip() != advertiser_id or not principal:
        raise ValueError("上传任务保存的主体或广告主档案已不存在或发生变化，需人工核查")
    return profile_id, advertiser_id, principal_id


def _block_missing_target_snapshot(connection: sqlite3.Connection, rows: Iterable[sqlite3.Row], reason: str) -> None:
    timestamp = now_text()
    for row in rows:
        job_id = int(row["id"])
        connection.execute(
            "UPDATE qianchuan_upload_jobs SET status='needs_review', error_code='TARGET_SNAPSHOT_MISSING', "
            "error_message=?, failure_stage='target_snapshot', updated_at=? WHERE id=? AND status='queued'",
            (reason, timestamp, job_id),
        )
        _event(connection, job_id, "target_snapshot", "needs_review", reason,
               details={"remoteWriteAttempted": False, "automaticRetry": False})


def _quota_usage(
    connection: sqlite3.Connection, account_id: int, group_id: int,
    product_id: str, day: str,
) -> Dict[str, int]:
    placeholders = ",".join("?" for _ in OCCUPIED_STATUSES)
    base = f"status IN ({placeholders}) AND scheduled_date = ?"
    # 平台会把字节相同的不同文件归并为同一个素材 ID；成功任务按远端 ID
    # 去重计数，尚未确认远端结果的任务仍各占一个预留槽位。
    video_count = (
        "COUNT(DISTINCT CASE WHEN status = 'succeeded' AND remote_material_id <> '' "
        "THEN 'remote:' || qianchuan_account_id || ':' || product_id || ':' || remote_material_id "
        "ELSE 'job:' || id END)"
    )
    account = connection.execute(
        f"SELECT {video_count} AS videos, COUNT(DISTINCT product_id) AS products "
        f"FROM qianchuan_upload_jobs WHERE {base} AND account_id = ?",
        (*OCCUPIED_STATUSES, day, account_id),
    ).fetchone()
    group = connection.execute(
        f"SELECT {video_count} AS videos, COUNT(DISTINCT product_id) AS products "
        f"FROM qianchuan_upload_jobs WHERE {base} AND quota_group_id = ?",
        (*OCCUPIED_STATUSES, day, group_id),
    ).fetchone()
    product = connection.execute(
        f"SELECT {video_count} AS videos FROM qianchuan_upload_jobs "
        f"WHERE {base} AND account_id = ? AND product_id = ?",
        (*OCCUPIED_STATUSES, day, account_id, product_id),
    ).fetchone()
    has_account_product = connection.execute(
        f"SELECT 1 FROM qianchuan_upload_jobs WHERE {base} "
        "AND account_id = ? AND product_id = ? LIMIT 1",
        (*OCCUPIED_STATUSES, day, account_id, product_id),
    ).fetchone() is not None
    has_group_product = connection.execute(
        f"SELECT 1 FROM qianchuan_upload_jobs WHERE {base} "
        "AND quota_group_id = ? AND product_id = ? LIMIT 1",
        (*OCCUPIED_STATUSES, day, group_id, product_id),
    ).fetchone() is not None
    return {
        "productVideos": int(product["videos"]),
        "accountVideos": int(account["videos"]),
        "accountProducts": int(account["products"]),
        "groupVideos": int(group["videos"]),
        "groupProducts": int(group["products"]),
        "newAccountProduct": 0 if has_account_product else 1,
        "newGroupProduct": 0 if has_group_product else 1,
    }


def _reserve_date(
    connection: sqlite3.Connection, account_id: int, group_id: int,
    product_id: str, from_day: date,
) -> date:
    limits = _limits(connection, account_id)
    # 同组账号各自可能有个性化值。按最严格成员口径执行组配额，不能因换一个
    # 账号入队就绕过已经占用的五账号组上限。
    members = connection.execute(
        "SELECT account_id FROM qianchuan_quota_group_members WHERE group_id = ?",
        (group_id,),
    ).fetchall()
    group_limits = [_limits(connection, int(member["account_id"])) for member in members]
    group_product_cap = min(item["perGroupProducts"] for item in group_limits)
    group_video_cap = min(item["perGroupVideos"] for item in group_limits)
    for offset in range(MAX_DEFER_DAYS):
        candidate = from_day + timedelta(days=offset)
        usage = _quota_usage(connection, account_id, group_id, product_id, candidate.isoformat())
        if (
            usage["productVideos"] < limits["perProductVideos"]
            and usage["accountVideos"] < limits["perAccountVideos"]
            and usage["accountProducts"] + usage["newAccountProduct"] <= limits["perAccountProducts"]
            and usage["groupVideos"] < group_video_cap
            and usage["groupProducts"] + usage["newGroupProduct"] <= group_product_cap
        ):
            return candidate
    raise ValueError("未来一年千川配额均已占用，请调整额度或人工核查")


EXISTING_PRODUCT_PLAN_SKIP = "已跳过 · 已有投放计划"


def existing_product_plan_skip_condition(connection: sqlite3.Connection, target: str) -> str:
    """只复用同一主体、广告主、百应账号和商品的明确平台提示。"""
    scope = (f"prior.account_id={target}.account_id AND prior.principal_account_id={target}.principal_account_id "
             f"AND prior.advertiser_id={target}.advertiser_id AND prior.product_id={target}.product_id")
    evidence = f"""EXISTS (SELECT 1 FROM qianchuan_upload_jobs prior WHERE {scope}
        AND prior.status='failed' AND prior.failure_stage='product_existing_plan'
        AND prior.error_code='MANUAL_ACTION_REQUIRED' AND prior.submit_attempted=0
        AND prior.remote_material_id='')"""
    plan_columns = {row[1] for row in connection.execute("PRAGMA table_info(qianchuan_plan_jobs)")}
    if "principal_account_id" in plan_columns:
        # 计划页也会保存同一个明确提示；已核实原计划 ID 的商品仍可走补料流程。
        evidence = f"""({evidence} OR EXISTS (SELECT 1 FROM qianchuan_plan_jobs prior WHERE {scope}
            AND prior.status='blocked' AND prior.submit_attempted=0 AND prior.remote_plan_id=''
            AND prior.reason='product 阶段：商品 ' || {target}.product_id || ' 在当前抖音号已有千川全域计划，请核对原计划归属和计划 ID'))
            AND NOT EXISTS (SELECT 1 FROM qianchuan_plan_jobs prior WHERE {scope}
            AND prior.status='published' AND length(prior.remote_plan_id) BETWEEN 8 AND 20
            AND prior.remote_plan_id NOT GLOB '*[^0-9]*'
            AND (SELECT COUNT(*) FROM qianchuan_plan_jobs other
                 WHERE other.status='published' AND other.remote_plan_id=prior.remote_plan_id)=1)"""
    return (f"({target}.principal_account_id>0 AND length({target}.advertiser_id) BETWEEN 8 AND 20 "
            f"AND {target}.advertiser_id NOT GLOB '*[^0-9]*' AND {evidence})")


def skips_existing_product_plan(connection: sqlite3.Connection, account_id: int,
                                principal_id: int, advertiser_id: str, product_id: str) -> bool:
    condition = existing_product_plan_skip_condition(connection, "target")
    return bool(connection.execute(
        f"SELECT 1 FROM (SELECT ? account_id, ? principal_account_id, ? advertiser_id, ? product_id) target "
        f"WHERE {condition}", (account_id, principal_id, advertiser_id, product_id),
    ).fetchone())


def _check_upload_existing_plan(connection: sqlite3.Connection, row: sqlite3.Row) -> None:
    if row["status"] == "queued" and not row["submit_attempted"] and not row["remote_material_id"]:
        if skips_existing_product_plan(connection, int(row["account_id"]), int(row["principal_account_id"] or 0),
                                       str(row["advertiser_id"]), str(row["product_id"])):
            raise ValueError(EXISTING_PRODUCT_PLAN_SKIP)


def enqueue(
    connection: sqlite3.Connection, account_id: int, asset_ids: Iterable[int],
    qianchuan_account_id: Optional[int] = None, today: Optional[date] = None,
    principal_account_id: Optional[int] = None, advertiser_id: Optional[str] = None,
) -> Dict[str, Any]:
    ids = list(dict.fromkeys(int(value) for value in asset_ids))
    if not ids:
        raise ValueError("请选择至少一条素材")
    today = today or date.today()
    connection.commit()
    spec_checks: dict[int, tuple[tuple[str, int, int] | None, str, str]] = {}
    for asset_id in ids:
        asset = connection.execute(
            "SELECT file_path FROM assets a WHERE id = ? AND account_id = ? "
            "AND source_type = 'web_download' AND status = 'ready' AND NOT EXISTS ("
            "SELECT 1 FROM qianchuan_upload_jobs j WHERE j.asset_id=a.id AND j.account_id=a.account_id)",
            (asset_id, account_id),
        ).fetchone()
        if asset:
            path = Path(str(asset["file_path"]))
            if path.suffix.lower() == ".mp4" and path.is_file():
                try:
                    fingerprint = _quality_fingerprint(path)
                    reason = _cached_video_spec(connection, asset_id, fingerprint)
                    code = "video_spec"
                    if reason is None:
                        issues = _upload_video_spec_issues(path, fingerprint[1])
                        reason = "千川视频规格未通过：" + "；".join(issues) if issues else ""
                        if _quality_fingerprint(path) != fingerprint:
                            raise ValueError("本地视频文件在规格检查期间发生变化")
                        if VIDEO_SPEC_TIMEOUT in issues:
                            code = "video_spec_unavailable"
                        else:
                            connection.execute("""INSERT OR REPLACE INTO qianchuan_asset_video_specs
                                (asset_id,file_path,file_size,file_mtime_ns,spec_version,reason)
                                VALUES (?,?,?,?,?,?)""", (asset_id, *fingerprint, VIDEO_SPEC_VERSION, reason))
                            connection.commit()
                    spec_checks[asset_id] = (fingerprint, code, reason)
                except (OSError, ValueError) as error:
                    spec_checks[asset_id] = (None, "video_spec_unavailable", str(error))
                    continue
                if reason:
                    continue
                _check_quality(connection, asset_id, path)
    connection.execute("BEGIN IMMEDIATE")
    try:
        if principal_account_id is None and advertiser_id is None:
            target_id = _target(connection, account_id, qianchuan_account_id)
            account_target = connection.execute(
                "SELECT qianchuan_id, qianchuan_principal_id FROM accounts WHERE id=?",
                (account_id,),
            ).fetchone()
            advertiser_snapshot = str(account_target["qianchuan_id"] or "").strip()
            principal_id = int(account_target["qianchuan_principal_id"] or 0)
        else:
            advertiser_snapshot = str(advertiser_id or "").strip()
            principal_id = int(principal_account_id or 0)
            if (qianchuan_account_id is None or principal_id < 1 or
                    not re.fullmatch(r"\d{8,20}", advertiser_snapshot)):
                raise ValueError("固定千川任务目标必须同时包含广告主档案、主体账号和有效广告主 ID")
            account_state = connection.execute(
                "SELECT status FROM accounts WHERE id=?", (account_id,)
            ).fetchone()
            principal_exists = connection.execute(
                "SELECT 1 FROM qianchuan_principal_accounts WHERE id=?", (principal_id,)
            ).fetchone()
            profile = connection.execute(
                "SELECT qc_id FROM qianchuan_accounts WHERE id=?", (qianchuan_account_id,)
            ).fetchone()
            duplicate_profiles = connection.execute(
                "SELECT COUNT(*) FROM qianchuan_accounts WHERE trim(coalesce(qc_id,''))=?",
                (advertiser_snapshot,),
            ).fetchone()[0]
            if (not account_state or account_state["status"] != "active" or not principal_exists or
                    not profile or str(profile["qc_id"] or "").strip() != advertiser_snapshot or
                    int(duplicate_profiles) != 1):
                raise ValueError("已固定的千川主体或广告主档案不存在或不唯一，未创建上传任务")
            target_id = int(qianchuan_account_id)
        group_id = _group_for_account(connection, account_id)
        jobs: List[Dict[str, Any]] = []
        rejected: List[Dict[str, Any]] = []
        for asset_id in ids:
            existing = connection.execute(
                "SELECT id, status, scheduled_date FROM qianchuan_upload_jobs "
                "WHERE asset_id = ? AND account_id = ?", (asset_id, account_id),
            ).fetchone()
            if existing:
                rejected.append({"assetId": asset_id, "reason": "该素材已有千川上传记录，禁止重复提交", "jobId": existing["id"]})
                continue
            try:
                asset = _validated_asset(connection, asset_id, account_id)
                product_id = str(asset["product_id"]).strip()
                if skips_existing_product_plan(connection, account_id, principal_id, advertiser_snapshot, product_id):
                    raise ValueError(EXISTING_PRODUCT_PLAN_SKIP)
                path = Path(str(asset["file_path"]))
                snapshot, spec_code, spec_reason = spec_checks.get(
                    asset_id, (None, "video_spec_unavailable", "素材规格尚未核对"))
                if snapshot is not None and snapshot != _quality_fingerprint(path):
                    snapshot, spec_code, spec_reason = None, "video_spec_unavailable", "素材文件已变化，需重新核对规格"
                if snapshot is None or spec_reason:
                    rejected.append({"assetId": asset_id, "code": spec_code, "reason": spec_reason})
                    continue
                poor_reason = _quality_reason(connection, asset_id, path)
                if poor_reason:
                    rejected.append({"assetId": asset_id, "code": "moving_watermark", "reason": poor_reason})
                    continue
                scheduled = _reserve_date(connection, account_id, group_id, product_id, today)
            except (OSError, ValueError) as error:
                rejected.append({"assetId": asset_id, "reason": str(error)})
                continue
            timestamp = now_text()
            cursor = connection.execute(
                "INSERT INTO qianchuan_upload_jobs "
                "(asset_id, account_id, qianchuan_account_id, principal_account_id, advertiser_id, quota_group_id, product_id, "
                "file_path, material_name, scheduled_date, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (asset_id, account_id, target_id, principal_id, advertiser_snapshot, group_id, product_id,
                 str(asset["file_path"]), str(asset["file_name"]), scheduled.isoformat(),
                 timestamp, timestamp),
            )
            job_id = int(cursor.lastrowid)
            deferred = scheduled > today
            _event(connection, job_id, "quota_reservation", "deferred" if deferred else "queued",
                   "当日配额已满，顺延至次日或后续日期" if deferred else "", details={
                       "scheduledDate": scheduled.isoformat(), "accountId": account_id,
                       "quotaGroupId": group_id, "limits": _limits(connection, account_id),
                   })
            jobs.append({"id": job_id, "assetId": asset_id, "status": "queued",
                         "scheduledDate": scheduled.isoformat(), "deferred": deferred})
        connection.commit()
        return {"ok": True, "jobs": jobs, "rejected": rejected,
                "acceptedCount": len(jobs), "rejectedCount": len(rejected),
                "accountId": account_id, "qianchuanAccountId": target_id,
                "quotaGroupId": group_id, "quotaScope": "local_sqlite"}
    except Exception:
        connection.rollback()
        raise


def _job(connection: sqlite3.Connection, job_id: int) -> sqlite3.Row:
    row = connection.execute("SELECT * FROM qianchuan_upload_jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        raise ValueError(f"千川上传任务不存在：{job_id}")
    return row


def _job_payload(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "id": int(row["id"]), "assetId": int(row["asset_id"]),
        "accountId": int(row["account_id"]),
        "qianchuanAccountId": int(row["qianchuan_account_id"]),
        "principalAccountId": int(row["principal_account_id"] or 0),
        "advertiserId": str(row["advertiser_id"] or ""),
        "quotaGroupId": int(row["quota_group_id"]),
        "productId": row["product_id"], "filePath": row["file_path"],
        "materialName": row["material_name"], "status": row["status"],
        "scheduledDate": row["scheduled_date"],
        "remoteMaterialId": row["remote_material_id"],
        "reviewStatus": row["review_status"],
        "materialEvaluation": row["material_evaluation"],
        "evaluationCheckedAt": row["evaluation_checked_at"],
        "reason": row["error_message"], "stage": row["failure_stage"],
        "screenshotPath": row["screenshot_path"],
        "submitAttempted": bool(row["submit_attempted"]),
        "verificationName": row["verification_name"],
        "verificationCheckedAt": row["verification_checked_at"],
        "autoRetryCount": int(row["auto_retry_count"]),
        "nextRetryAt": row["next_retry_at"],
        "createdAt": row["created_at"], "updatedAt": row["updated_at"],
    }


def _decimal_measure(value: Any) -> Decimal | None:
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _upload_video_spec_issues(path: Path, size: int) -> list[str]:
    if size > MAX_UPLOAD_VIDEO_BYTES:
        return [f"文件大小 {size:,} 字节，最大允许 {MAX_UPLOAD_VIDEO_BYTES:,} 字节（1000 MB）"]
    if path.suffix.lower() != ".mp4" or size <= 0:
        return ["文件需要为非空 MP4"]

    from download_queue import _ffprobe

    try:
        result = subprocess.run([
            _ffprobe(), "-v", "error", "-select_streams", "V:0", "-show_entries",
            "stream=width,height,sample_aspect_ratio,bit_rate,duration:stream_tags=rotate:"
            "stream_side_data=rotation:format=duration", "-of", "json", str(path),
        ], capture_output=True, encoding="utf-8", errors="replace", timeout=25, check=False,
           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except FileNotFoundError as error:
        raise ValueError("找不到 FFprobe，无法核对千川素材规格") from error
    except subprocess.TimeoutExpired:
        return [VIDEO_SPEC_TIMEOUT]
    if result.returncode != 0:
        return ["无法读取视频规格，请核对原片是否可播放"]
    try:
        data = json.loads(result.stdout)
        stream = data["streams"][0]
        width, height = int(stream["width"]), int(stream["height"])
        sar_text = stream.get("sample_aspect_ratio")
        sar = Fraction(1) if sar_text in (None, "N/A", "0:1") else Fraction(sar_text.replace(":", "/"))
        rotation = _decimal_measure(next((side["rotation"] for side in stream.get("side_data_list", [])
                                          if "rotation" in side), stream.get("tags", {}).get("rotate", 0)))
        if min(width, height, sar) <= 0 or rotation is None:
            raise ValueError("invalid video geometry")
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, ZeroDivisionError):
        return ["无法读取视频宽高、像素宽高比或旋转信息"]

    issues: list[str] = []
    if rotation % 90:
        issues.append(f"视频旋转角度为 {rotation}°，无法核对横竖画幅")
    display_ratio = width * sar / height
    if abs(rotation) % 180 == 90:
        width, height = height, width
        display_ratio = 1 / display_ratio
    landscape = display_ratio >= 1
    required_ratio = Fraction(16, 9) if landscape else Fraction(9, 16)
    min_width, min_height, max_width, max_height = (1280, 720, 2560, 1440) if landscape else (720, 1280, 1440, 2560)
    if display_ratio != required_ratio:
        issues.append(f"画幅 {display_ratio.numerator}:{display_ratio.denominator}，要求横版 16:9 或竖版 9:16")
    if not (min_width <= width <= max_width and min_height <= height <= max_height):
        issues.append(f"分辨率 {width}×{height}，要求 {min_width}×{min_height} 至 {max_width}×{max_height}")

    bitrate = _decimal_measure(stream.get("bit_rate"))
    if bitrate is None or bitrate <= 0:
        issues.append("无法核对视频流码率，要求至少 516 kbps")
    elif bitrate < 516_000:
        issues.append(f"视频码率 {bitrate / 1000:.3f} kbps，要求至少 516 kbps")
    duration = _decimal_measure(data.get("format", {}).get("duration"))
    if duration is None:
        duration = _decimal_measure(stream.get("duration"))
    if duration is None:
        issues.append("无法核对视频时长，要求 4～300 秒")
    elif not 4 <= duration <= 300:
        issues.append(f"时长 {duration:f} 秒，要求 4～300 秒")
    return issues


def _video_spec_snapshot(path: Path) -> list[str | int]:
    filename, size, modified = _quality_fingerprint(path)
    return [filename, size, str(modified)]


def preflight_video_specs(connection: sqlite3.Connection, job_ids: list[int]) -> Dict[str, Any]:
    """在打开浏览器前核对原文件，将明确不合格的到期任务逐条退出上传队列。"""
    if not 1 <= len(job_ids) <= 10 or len(set(job_ids)) != len(job_ids) or any(i <= 0 for i in job_ids):
        raise ValueError("规格检查须提供 1–10 个不重复的上传任务 ID")
    connection.commit()
    rows = [_job(connection, job_id) for job_id in job_ids]
    scope = ("account_id", "product_id", "qianchuan_account_id", "principal_account_id", "advertiser_id")
    first_scope = tuple(rows[0][key] for key in scope)
    checked_at = now_text()
    checks = []
    for row in rows:
        if tuple(row[key] for key in scope) != first_scope:
            raise ValueError("批量素材必须属于同一账号、商品和千川广告主")
        if (row["status"] != "queued" or row["submit_attempted"] or row["remote_material_id"]
                or row["scheduled_date"] > checked_at[:10]
                or (row["next_retry_at"] and row["next_retry_at"] > checked_at)):
            raise ValueError(f"素材任务 {row['id']} 未到期或状态已变化")
        _check_upload_existing_plan(connection, row)
        path = Path(row["file_path"])
        try:
            snapshot = _video_spec_snapshot(path)
        except FileNotFoundError:
            checks.append((row, None, ["本地视频文件不存在"]))
            continue
        issues = _upload_video_spec_issues(path, int(snapshot[1]))
        checks.append((row, snapshot, issues))

    ready: dict[str, list[str | int]] = {}
    rejected = []
    connection.execute("BEGIN IMMEDIATE")
    try:
        for row, snapshot, issues in checks:
            job_id = int(row["id"])
            current = _job(connection, job_id)
            if tuple(current) != tuple(row):
                raise ValueError(f"素材任务 {job_id} 在规格检查期间已变化，请重新检查")
            _check_upload_existing_plan(connection, current)
            path = Path(row["file_path"])
            if snapshot is None:
                if path.exists():
                    raise ValueError(f"素材任务 {job_id} 的文件已更新，请重新检查")
            elif snapshot != _video_spec_snapshot(path):
                raise ValueError(f"素材任务 {job_id} 的文件已更新，请重新检查")
            if not issues:
                ready[str(job_id)] = snapshot
                continue
            reason = "千川视频规格未通过：" + "；".join(issues)
            timestamp = now_text()
            connection.execute(
                "UPDATE qianchuan_upload_jobs SET status='rejected_quality', error_code='VIDEO_SPEC', "
                "error_message=?, failure_stage='video_spec', next_retry_at=NULL, completed_at=?, updated_at=? WHERE id=?",
                (reason, timestamp, timestamp, job_id),
            )
            _event(connection, job_id, "video_spec", "rejected_quality", reason,
                   details={"remoteWriteAttempted": False, "quotaHeld": False})
            rejected.append(_job_payload(_job(connection, job_id)))
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    return {"ok": True, "checkedFiles": ready, "rejectedJobs": rejected}


def _verify_video_spec_snapshot(row: sqlite3.Row, checked_files: dict | None) -> None:
    if checked_files is None:
        return
    if not isinstance(checked_files, dict):
        raise ValueError("上传文件规格检查结果格式无效")
    try:
        unchanged = checked_files.get(str(row["id"])) == _video_spec_snapshot(Path(row["file_path"]))
    except OSError:
        unchanged = False
    if not unchanged:
        raise ValueError(f"素材任务 {row['id']} 的文件在规格检查后已变化，请重新检查")


def _other_upload_count(connection: sqlite3.Connection, continuing_ids: tuple[int, ...]) -> int:
    return int(connection.execute(
        "SELECT COUNT(*) FROM qianchuan_upload_jobs WHERE status='uploading' "
        "AND id NOT IN (SELECT value FROM json_each(?))", (json.dumps(continuing_ids),),
    ).fetchone()[0])


def claim(connection: sqlite3.Connection, job_id: int, today: Optional[date] = None,
          now: Optional[datetime] = None, *, track_handoff: bool = False,
          checked_files: dict | None = None, continuing_ids: tuple[int, ...] = ()) -> Dict[str, Any]:
    now = now or datetime.now()
    today = today or now.date()
    connection.commit()
    candidate = _job(connection, job_id)
    _check_upload_existing_plan(connection, candidate)
    if candidate["status"] == "queued":
        _verify_video_spec_snapshot(candidate, checked_files)
        path = Path(str(candidate["file_path"]))
        if path.is_file():
            _check_quality(connection, int(candidate["asset_id"]), path)
    connection.execute("BEGIN IMMEDIATE")
    try:
        row = _job(connection, job_id)
        if row["status"] != "queued":
            raise ValueError(f"任务状态为 {row['status']}，不可再次领取")
        _check_upload_existing_plan(connection, row)
        if row["scheduled_date"] > today.isoformat():
            raise ValueError(f"该素材配额已顺延至 {row['scheduled_date']}")
        if row["next_retry_at"] and row["next_retry_at"] > now.isoformat(timespec="seconds"):
            raise ValueError(f"任务等待自动重试，预计 {row['next_retry_at']}")
        _verify_video_spec_snapshot(row, checked_files)
        try:
            _validate_job_target_snapshot(connection, row)
        except ValueError as error:
            reason = str(error)
            _block_missing_target_snapshot(connection, [row], reason)
            connection.commit()
            return {"ok": False, "blocked": True, "error": reason,
                    "job": _job_payload(_job(connection, job_id))}
        running = _other_upload_count(connection, continuing_ids)
        concurrency = _limits(connection, int(row["account_id"]))["maxConcurrentUploads"]
        if running >= concurrency:
            raise ValueError(f"当前上传并发已达 {concurrency}，稍后重试领取")
        asset = _validated_asset(connection, int(row["asset_id"]), int(row["account_id"]))
        if str(asset["file_path"]) != str(row["file_path"]):
            raise ValueError("任务素材路径与素材库不一致，停止上传")
        poor_reason = _quality_reason(connection, int(row["asset_id"]), Path(str(row["file_path"])))
        if poor_reason:
            timestamp = now_text()
            connection.execute(
                "UPDATE qianchuan_upload_jobs SET status = 'rejected_quality', "
                "error_code = 'MOVING_WATERMARK', error_message = ?, "
                "failure_stage = 'local_quality', next_retry_at = NULL, "
                "completed_at = ?, updated_at = ? WHERE id = ?",
                (poor_reason, timestamp, timestamp, job_id),
            )
            _event(connection, job_id, "local_quality", "rejected_quality", poor_reason,
                   details={"remoteWriteAttempted": False, "quotaHeld": False})
            connection.commit()
            return {"ok": False, "rejected": True, "error": poor_reason,
                    "job": _job_payload(_job(connection, job_id))}
        # 跨日未执行任务在真正上传日重新预占，旧日期的预占不跨日冒充额度。
        if row["scheduled_date"] < today.isoformat():
            scheduled = _reserve_date(connection, int(row["account_id"]),
                                      int(row["quota_group_id"]), row["product_id"], today)
            connection.execute(
                "UPDATE qianchuan_upload_jobs SET scheduled_date = ?, updated_at = ? WHERE id = ?",
                (scheduled.isoformat(), now_text(), job_id),
            )
            if scheduled > today:
                _event(connection, job_id, "quota_reservation", "deferred", "跨日重排后当日额度不足",
                       details={"scheduledDate": scheduled.isoformat()})
                connection.commit()
                return {"ok": False, "deferred": True,
                        "error": f"当日千川配额已满，任务顺延至 {scheduled.isoformat()}",
                        "job": _job_payload(_job(connection, job_id))}
        if not Path(row["file_path"]).is_file():
            raise ValueError("任务素材文件已不存在，停止上传")
        connection.execute(
            "UPDATE qianchuan_upload_jobs SET status = 'uploading', next_retry_at = NULL, "
            "started_at = ?, updated_at = ? "
            "WHERE id = ? AND status = 'queued'", (now_text(), now_text(), job_id),
        )
        verification_name = "TG-" + uuid4().hex[:24] if track_handoff else ""
        connection.execute(
            "UPDATE qianchuan_upload_jobs SET verification_name=?, verification_checked_at='', "
            "submit_attempted=0 WHERE id=?", (verification_name, job_id),
        )
        _event(connection, job_id, "upload_claim", "started")
        connection.commit()
        return {"ok": True, "job": _job_payload(_job(connection, job_id)),
                "quotaScope": "local_sqlite"}
    except Exception:
        connection.rollback()
        raise


def claim_batch(connection: sqlite3.Connection, job_ids: List[int],
                today: Optional[date] = None, now: Optional[datetime] = None, *, track_handoff: bool = False,
                checked_files: dict | None = None, continuing_ids: tuple[int, ...] = ()) -> Dict[str, Any]:
    """同一账号、商品和千川账户的多条任务共用一次浏览器提交。"""
    if not 2 <= len(job_ids) <= 10 or len(set(job_ids)) != len(job_ids) or any(i <= 0 for i in job_ids):
        raise ValueError("批量上传须提供 2–10 个不重复的任务 ID")
    now = now or datetime.now()
    today = today or now.date()
    connection.commit()
    # 移动水印分析较慢，放在写事务外；事务内再次确认缓存和文件归属。
    for job_id in job_ids:
        row = _job(connection, job_id)
        if row["status"] != "queued":
            raise ValueError(f"任务 {job_id} 状态已变化，不能批量领取")
        _check_upload_existing_plan(connection, row)
        _verify_video_spec_snapshot(row, checked_files)
        path = Path(str(row["file_path"]))
        if path.is_file():
            _check_quality(connection, int(row["asset_id"]), path)
    connection.execute("BEGIN IMMEDIATE")
    try:
        rows = [_job(connection, job_id) for job_id in job_ids]
        first = rows[0]
        account_id = int(first["account_id"])
        qc_id = int(first["qianchuan_account_id"])
        product_id = str(first["product_id"])
        try:
            snapshots = [_validate_job_target_snapshot(connection, row) for row in rows]
        except ValueError as error:
            reason = str(error)
            _block_missing_target_snapshot(connection, rows, reason)
            connection.commit()
            return {"ok": False, "blocked": True, "error": reason,
                    "jobs": [_job_payload(_job(connection, int(row["id"]))) for row in rows]}
        if any((int(row["account_id"]), int(row["qianchuan_account_id"]), str(row["product_id"]), snapshots[index])
               != (account_id, qc_id, product_id, snapshots[0]) for index, row in enumerate(rows)):
            raise ValueError("批量任务必须属于同一抖音账号、商品和千川账户")
        today_text = today.isoformat()
        if any(row["status"] != "queued" or
               row["scheduled_date"] > today_text or
               (row["next_retry_at"] and row["next_retry_at"] > now.isoformat(timespec="seconds"))
               for row in rows):
            raise ValueError("批量任务存在未到期或状态已变化的素材")
        for row in rows:
            _check_upload_existing_plan(connection, row)
            _verify_video_spec_snapshot(row, checked_files)
        # 重启后可能同时积压多条跨日任务。先在当前事务中把旧日期临时
        # 重排到今天，再按整批检查配额；不足时回滚，交给安全的单条路径
        # 逐条重排，避免一半任务被批量锁住。
        overdue_ids = [int(row["id"]) for row in rows if row["scheduled_date"] < today_text]
        if overdue_ids and track_handoff:
            for row in rows:
                if row["scheduled_date"] >= today_text:
                    continue
                scheduled = _reserve_date(connection, account_id, int(row["quota_group_id"]), product_id, today)
                connection.execute(
                    "UPDATE qianchuan_upload_jobs SET scheduled_date=?, updated_at=? WHERE id=?",
                    (scheduled.isoformat(), now_text(), int(row["id"])),
                )
                if scheduled > today:
                    _event(connection, int(row["id"]), "quota_reservation", "deferred", "跨日重排后当日额度不足",
                           details={"scheduledDate": scheduled.isoformat()})
            rows = [_job(connection, job_id) for job_id in job_ids]
            rows = [row for row in rows if row["scheduled_date"] <= today_text]
            if not rows:
                connection.commit()
                return {"ok": False, "deferred": True, "error": "跨日素材已按配额顺延"}
        elif overdue_ids:
            placeholders = ",".join("?" for _ in overdue_ids)
            connection.execute(
                f"UPDATE qianchuan_upload_jobs SET scheduled_date = ?, updated_at = ? "
                f"WHERE id IN ({placeholders})",
                (today_text, now_text(), *overdue_ids),
            )
            limits = _limits(connection, account_id)
            members = connection.execute(
                "SELECT account_id FROM qianchuan_quota_group_members WHERE group_id = ?",
                (int(first["quota_group_id"]),),
            ).fetchall()
            group_limits = [_limits(connection, int(member["account_id"])) for member in members]
            group_video_cap = min(item["perGroupVideos"] for item in group_limits)
            group_product_cap = min(item["perGroupProducts"] for item in group_limits)
            usage = _quota_usage(connection, account_id, int(first["quota_group_id"]),
                                 product_id, today_text)
            if (usage["productVideos"] > limits["perProductVideos"] or
                    usage["accountVideos"] > limits["perAccountVideos"] or
                    usage["accountProducts"] > limits["perAccountProducts"] or
                    usage["groupVideos"] > group_video_cap or
                    usage["groupProducts"] > group_product_cap):
                raise ValueError("跨日批量任务重排后当日配额不足")
        running = _other_upload_count(connection, continuing_ids)
        if running >= _limits(connection, account_id)["maxConcurrentUploads"]:
            raise ValueError("当前上传并发已满，稍后重试批量领取")
        paths: set[str] = set()
        names: set[str] = set()
        ready_ids: List[int] = []
        rejected: List[Dict[str, Any]] = []
        for row in rows:
            asset = _validated_asset(connection, int(row["asset_id"]), account_id)
            path = Path(str(row["file_path"]))
            name = str(row["material_name"])
            if str(asset["file_path"]) != str(path):
                raise ValueError("批量任务素材路径与素材库不一致")
            if name != path.name or name in names or str(path) in paths:
                raise ValueError("批量任务文件名必须与本地文件一致且不能重复")
            names.add(name)
            paths.add(str(path))
            poor_reason = _quality_reason(connection, int(row["asset_id"]), path)
            if poor_reason:
                timestamp = now_text()
                connection.execute(
                    "UPDATE qianchuan_upload_jobs SET status = 'rejected_quality', "
                    "error_code = 'MOVING_WATERMARK', error_message = ?, "
                    "failure_stage = 'local_quality', next_retry_at = NULL, "
                    "completed_at = ?, updated_at = ? WHERE id = ?",
                    (poor_reason, timestamp, timestamp, int(row["id"])),
                )
                _event(connection, int(row["id"]), "local_quality", "rejected_quality", poor_reason,
                       details={"remoteWriteAttempted": False, "quotaHeld": False})
                rejected_job = _job_payload(_job(connection, int(row["id"])))
                if not track_handoff:
                    connection.commit()
                    return {"ok": False, "rejected": True, "error": poor_reason, "job": rejected_job}
                rejected.append(rejected_job)
                continue
            ready_ids.append(int(row["id"]))
        for job_id in ready_ids:
            connection.execute(
                "UPDATE qianchuan_upload_jobs SET status = 'uploading', next_retry_at = NULL, "
                "started_at = ?, updated_at = ? WHERE id = ? AND status = 'queued'",
                (now_text(), now_text(), job_id),
            )
            if track_handoff:
                connection.execute(
                    "UPDATE qianchuan_upload_jobs SET verification_name=?, verification_checked_at='', "
                    "submit_attempted=0 WHERE id=?",
                    ("TG-" + uuid4().hex[:24], job_id),
                )
            _event(connection, job_id, "upload_claim", "started", details={"batchJobIds": ready_ids})
        jobs = [_job_payload(_job(connection, job_id)) for job_id in ready_ids]
        connection.commit()
        if not jobs:
            return {"ok": False, "rejected": True, "error": "本批到期素材未通过本地质量检查",
                    "rejectedJobs": rejected}
        return {"ok": True, "jobs": jobs, "rejectedJobs": rejected, "quotaScope": "local_sqlite"}
    except Exception:
        connection.rollback()
        raise


def _mark_upload_handoff(
    connection: sqlite3.Connection, job_id: int, verification_name: str,
    account_id: int, qc_id: int, product_id: str, file_path: Path, advertiser_id: str,
) -> None:
    job = _job(connection, job_id)
    if not verification_name or Path(job["file_path"]).resolve() != file_path.resolve():
        raise ValueError("上传任务文件不匹配，未交接视频")
    updated = connection.execute(
        "UPDATE qianchuan_upload_jobs SET submit_attempted=1 "
        "WHERE id=? AND status='uploading' AND verification_name=? AND account_id=? "
        "AND qianchuan_account_id=? AND product_id=? AND file_path=? AND submit_attempted=0 "
        "AND EXISTS (SELECT 1 FROM account_qianchuan aq JOIN qianchuan_accounts q ON q.id=aq.qianchuan_row_id "
        "WHERE aq.account_row_id=? AND q.id=? AND q.qc_id=?)",
        (job_id, verification_name, account_id, qc_id, product_id, job["file_path"], account_id, qc_id, advertiser_id),
    )
    if updated.rowcount != 1:
        raise ValueError("上传任务、文件或素材核验标识已变化，未交接视频")
    _event(connection, job_id, "file_handoff", "started", details={"verificationName": verification_name})


def mark_upload_handoff(
    connection: sqlite3.Connection, job_id: int, verification_name: str,
    account_id: int, qc_id: int, product_id: str, file_path: Path, advertiser_id: str,
) -> None:
    """Durably record the write boundary immediately before handing the file to Chrome."""
    with connection:
        _mark_upload_handoff(connection, job_id, verification_name, account_id, qc_id,
                             product_id, file_path, advertiser_id)


def mark_batch_upload_handoff(
    connection: sqlite3.Connection, files: List[tuple[int, str, Path]],
    account_id: int, qc_id: int, product_id: str, advertiser_id: str,
) -> None:
    """把文件选择前的整批检查点写在同一个事务里。"""
    with connection:
        for job_id, verification_name, file_path in files:
            _mark_upload_handoff(connection, job_id, verification_name, account_id, qc_id,
                                 product_id, file_path, advertiser_id)


def legacy_upload_batches(connection: sqlite3.Connection, target: tuple[int, str, int, int, str]) -> list[dict[str, Any]]:
    prefix = "浏览器诊断文件："
    rows = connection.execute("""SELECT e.reason, GROUP_CONCAT(DISTINCT j.id) jobs
        FROM qianchuan_upload_jobs j JOIN qianchuan_upload_events e ON e.job_id=j.id
        WHERE j.account_id=? AND j.product_id=? AND j.qianchuan_account_id=? AND j.principal_account_id=?
          AND j.advertiser_id=? AND j.status='needs_review' AND j.submit_attempted=1 AND j.remote_material_id=''
          AND j.failure_stage='upload_wait' AND e.stage='upload_wait' AND e.outcome='needs_review'
          AND instr(e.reason,?)=1
        GROUP BY e.reason HAVING COUNT(DISTINCT j.id)=10 ORDER BY MAX(e.id) DESC LIMIT 10""", (*target, prefix))
    return [{"jobs": [int(job) for job in row["jobs"].split(",")],
             "diagnostic": row["reason"][len(prefix):]} for row in rows]


def resume_upload_batch(connection: sqlite3.Connection, job_ids: list[int], target: tuple[int, str, int, int, str],
                        diagnostic: str, *, activate: bool = False) -> list[Dict[str, Any]]:
    """核对原上传面板的待核查任务；仅在页面身份和文件都已确认后恢复其原状态。"""
    if not 1 <= len(job_ids) <= 10 or len(set(job_ids)) != len(job_ids) or not diagnostic:
        raise ValueError("原千川批次缺少唯一任务或诊断记录")
    if activate:
        connection.execute("BEGIN IMMEDIATE")
    try:
        rows = [_job(connection, job_id) for job_id in job_ids]
        scope = ("account_id", "product_id", "qianchuan_account_id", "principal_account_id", "advertiser_id")
        if _table_exists(connection, "publish_queue") and connection.execute(
            "SELECT 1 FROM publish_queue WHERE id IN (38,39) AND account_id=? AND product_id=?", target[:2],
        ).fetchone():
            raise ValueError("原千川上传批次不在可续传范围")
        if skips_existing_product_plan(connection, target[0], target[3], target[4], target[1]):
            raise ValueError(EXISTING_PRODUCT_PLAN_SKIP)
        for row in rows:
            if (tuple(row[key] for key in scope) != target or row["status"] != "needs_review"
                    or not row["submit_attempted"] or row["remote_material_id"]
                    or row["failure_stage"] not in ("upload_wait", "upload_refill")
                    or not re.fullmatch(r"TG-[0-9a-f]{24}", row["verification_name"] or "")
                    or not connection.execute("""SELECT 1 FROM qianchuan_upload_events
                        WHERE job_id=? AND stage IN ('upload_wait','upload_refill') AND outcome='needs_review'
                        AND reason=?""", (row["id"], f"浏览器诊断文件：{diagnostic}")).fetchone()):
                raise ValueError("原上传任务、预确认阶段或诊断记录不一致")
            _validate_job_target_snapshot(connection, row)
        if activate:
            timestamp = now_text()
            for row in rows:
                connection.execute("UPDATE qianchuan_upload_jobs SET status='uploading',started_at=?,updated_at=? WHERE id=?",
                                   (timestamp, timestamp, row["id"]))
                _event(connection, row["id"], "upload_resume", "started", "已核对原上传面板，保留已交接的文件")
            connection.commit()
        return [_job_payload(row) for row in rows]
    except Exception:
        if activate:
            connection.rollback()
        raise


def reject_batch_video_spec(connection: sqlite3.Connection, job_id: int,
                            verification_name: str, reason: str) -> None:
    """记录本轮明确被千川拒绝、且已从待确认列表移除的文件。"""
    with connection:
        changed = connection.execute(
            "UPDATE qianchuan_upload_jobs SET status='rejected_quality', error_code='PLATFORM_VIDEO_SPEC', "
            "error_message=?, failure_stage='upload_wait', next_retry_at=NULL, completed_at=?, updated_at=? "
            "WHERE id=? AND status='uploading' AND submit_attempted=1 AND verification_name=? AND remote_material_id=''",
            (reason, now_text(), now_text(), job_id, verification_name),
        )
        if changed.rowcount != 1:
            raise ValueError(f"被拒素材任务 {job_id} 的上传状态已变化，需核对")
        _event(connection, job_id, "upload_wait", "rejected_quality", reason,
               details={"removedFromCurrentBatch": True, "quotaHeld": False})


def record_removed_transfer_failure(connection: sqlite3.Connection, job_id: int, verification_name: str,
                                   reason: str) -> dict[str, Any]:
    """原确认前失败行已核对并移除。保留同一任务，限制原面板和完整流程各重试一次。"""
    connection.execute("BEGIN IMMEDIATE")
    try:
        job = _job(connection, job_id)
        if (job["status"] != "uploading" or not job["submit_attempted"] or job["remote_material_id"]
                or job["verification_name"] != verification_name):
            raise ValueError("失败素材的任务归属或上传检查点已变化")
        if _table_exists(connection, "publish_queue") and connection.execute("""SELECT 1 FROM publish_queue
            WHERE id IN (38,39) AND account_id=? AND product_id=?""", (job["account_id"], job["product_id"])).fetchone():
            raise ValueError("该历史任务不在重传范围")
        _validate_job_target_snapshot(connection, job)
        prior = {e["outcome"] for e in connection.execute("""SELECT outcome FROM qianchuan_upload_events
            WHERE job_id=? AND stage='upload_transfer_retry'""", (job_id,))}
        retry_enabled = retry_config(connection)["autoRetryEnabled"]
        now = datetime.now()
        timestamp = now.isoformat(timespec="seconds")
        if retry_enabled and "same_panel" not in prior:
            outcome = "same_panel"
        else:
            outcome = "queued" if retry_enabled and "queued" not in prior else "failed"
            retry_at = (now + timedelta(minutes=AUTO_RETRY_DELAYS_MINUTES[0])).isoformat(timespec="seconds")
            connection.execute("""UPDATE qianchuan_upload_jobs SET status=?, error_code='UPLOAD_TRANSFER_FAILED',
                error_message=?, failure_stage='upload_transfer', submit_attempted=0, started_at=NULL,
                completed_at=?, next_retry_at=?, auto_retry_count=?, updated_at=? WHERE id=?""",
                (outcome, reason, timestamp if outcome == "failed" else None,
                 retry_at if outcome == "queued" else None, int(outcome == "queued"), timestamp, job_id))
        _event(connection, job_id, "upload_transfer_retry", outcome, reason,
               details={"removedBeforeConfirmation": True, "quotaHeld": outcome != "failed"})
        connection.commit()
        return {"outcome": outcome, "job": _job_payload(_job(connection, job_id))}
    except Exception:
        connection.rollback()
        raise


def claim_upload_refills(connection: sqlite3.Connection, anchor_id: int, continuing_ids: tuple[int, ...],
                         allowed_ids: list[int], used_names: set[str], limit: int) -> list[Dict[str, Any]]:
    """只从本轮授权的同商品到期任务中领取替补，复用配额与本地质检。"""
    if not 1 <= limit <= 10:
        raise ValueError("本次上传面板的替补数量无效")
    anchor = _job(connection, anchor_id)
    scope = ("account_id", "product_id", "qianchuan_account_id", "principal_account_id", "advertiser_id", "quota_group_id")
    target = tuple(anchor[key] for key in scope)
    for job_id in continuing_ids:
        current = _job(connection, job_id)
        if current["status"] != "uploading" or not current["submit_attempted"] or tuple(current[key] for key in scope) != target:
            raise ValueError("同一千川上传面板的任务状态或归属已变化")
    timestamp = now_text()
    rows = connection.execute(
        "SELECT * FROM qianchuan_upload_jobs WHERE id IN (SELECT value FROM json_each(?)) "
        "AND status='queued' AND submit_attempted=0 AND remote_material_id='' "
        "AND scheduled_date<=? AND (next_retry_at IS NULL OR next_retry_at<=?) ORDER BY scheduled_date,id",
        (json.dumps(allowed_ids), timestamp[:10], timestamp),
    ).fetchall()
    candidate_ids = []
    names = set(used_names)
    for row in rows:
        name = Path(row["file_path"]).stem.casefold()
        if name not in names and tuple(row[key] for key in scope) == target:
            names.add(name)
            candidate_ids.append(int(row["id"]))
    for offset in range(0, len(candidate_ids), limit):
        chunk = candidate_ids[offset:offset + limit]
        checks = preflight_video_specs(connection, chunk)["checkedFiles"]
        approved = [job_id for job_id in chunk if str(job_id) in checks]
        if len(approved) == 1:
            result = claim(connection, approved[0], track_handoff=True, checked_files=checks, continuing_ids=continuing_ids)
            if result["ok"]:
                return [result["job"]]
        elif approved:
            result = claim_batch(connection, approved, track_handoff=True, checked_files=checks, continuing_ids=continuing_ids)
            if result["ok"]:
                return result["jobs"]
    return []


def signal_replacement_candidates(connection: sqlite3.Connection) -> Dict[str, Any]:
    """为每组结果不明的上传任务发一次新素材准备信号。"""
    if not _table_exists(connection, "post_publish_material_runs"):
        return {"ok": True, "count": 0}
    connection.commit()
    connection.execute("BEGIN IMMEDIATE")
    try:
        rows = connection.execute(
            """WITH candidates AS (
                SELECT MAX(j.id) AS id FROM qianchuan_upload_jobs j
                JOIN account_qianchuan aq ON aq.account_row_id=j.account_id AND aq.qianchuan_row_id=j.qianchuan_account_id
                JOIN post_publish_material_runs r ON r.account_id=j.account_id AND r.product_id=j.product_id
                JOIN publish_queue p ON p.id=r.publish_queue_id AND p.platform_status='published'
                    AND p.id NOT IN (38,39)
                WHERE r.updated_at<? AND j.status='needs_review'
                AND r.status IN ('awaiting_upload','needs_fill','candidate_exhausted')
                GROUP BY j.account_id,j.qianchuan_account_id,j.product_id
            )
            SELECT c.id FROM candidates c WHERE NOT EXISTS (
                SELECT 1 FROM qianchuan_upload_events e WHERE e.job_id=c.id
                AND e.stage='replacement_available' AND e.outcome='requested'
            )""", (now_text(),)
        ).fetchall()
        for row in rows:
            job_id = int(row["id"])
            connection.execute("UPDATE qianchuan_upload_jobs SET updated_at=? WHERE id=?", (now_text(), job_id))
            _event(connection, job_id, "replacement_available", "requested", "保留旧上传记录，直接准备不同的新素材")
        connection.commit()
        return {"ok": True, "count": len(rows)}
    except Exception:
        connection.rollback()
        raise


def begin_upload_verification(connection: sqlite3.Connection, job_id: int, verification_name: str) -> bool:
    with connection:
        updated = connection.execute(
            "UPDATE qianchuan_upload_jobs SET verification_checked_at=? "
            "WHERE id=? AND status='needs_review' AND verification_name=? AND submit_attempted=1",
            (now_text(), job_id, verification_name),
        )
    return updated.rowcount == 1


def complete(connection: sqlite3.Connection, job_id: int, remote_material_id: str,
             verification_name: str = "", *, verification_name_applied: bool = True) -> Dict[str, Any]:
    remote_material_id = remote_material_id.strip()
    if not remote_material_id:
        raise ValueError("未回读千川素材 ID，不能标记上传成功")
    connection.commit()
    connection.execute("BEGIN IMMEDIATE")
    try:
        row = _job(connection, job_id)
        if verification_name:
            if (row["verification_name"] != verification_name or not row["submit_attempted"]
                    or not re.fullmatch(r"\d{8,20}", remote_material_id)):
                raise ValueError("上传核验标识或远端素材 ID 不匹配")
            if row["status"] == "succeeded" and row["remote_material_id"] == remote_material_id:
                connection.commit()
                return {"ok": True, "job": _job_payload(row)}
            if row["status"] == "needs_review" and connection.execute(
                "SELECT 1 FROM qianchuan_upload_jobs WHERE qianchuan_account_id=? "
                "AND remote_material_id=? AND status='succeeded' AND id<>?",
                (row["qianchuan_account_id"], remote_material_id, job_id),
            ).fetchone():
                raise ValueError("远端素材 ID 已绑定其他任务，不能自动确认")
        if row["status"] not in ("uploading", "needs_review"):
            raise ValueError(f"任务状态为 {row['status']}，不能标记成功")
        timestamp = now_text()
        connection.execute(
            "UPDATE qianchuan_upload_jobs SET status = 'succeeded', remote_material_id = ?, "
            "material_name=?, error_code = '', error_message = '', failure_stage = '', "
            "next_retry_at = NULL, completed_at = ?, updated_at = ? WHERE id = ?",
            (remote_material_id, verification_name if verification_name and verification_name_applied else row["material_name"],
             timestamp, timestamp, job_id),
        )
        count = connection.execute(
            "SELECT COUNT(DISTINCT remote_material_id) FROM qianchuan_upload_jobs WHERE account_id = ? AND product_id = ? "
            "AND status = 'succeeded'", (row["account_id"], row["product_id"]),
        ).fetchone()[0]
        connection.execute(
            "INSERT INTO qianchuan_product_upload_status "
            "(account_id, product_id, status, uploaded_count, last_remote_material_id, updated_at) "
            "VALUES (?, ?, 'uploaded', ?, ?, ?) "
            "ON CONFLICT(account_id, product_id) DO UPDATE SET status = 'uploaded', "
            "uploaded_count = excluded.uploaded_count, "
            "last_remote_material_id = excluded.last_remote_material_id, updated_at = excluded.updated_at",
            (row["account_id"], row["product_id"], count, remote_material_id, timestamp),
        )
        _event(connection, job_id, "remote_verify", "succeeded", details={
            "remoteMaterialId": remote_material_id, "productUploadStatus": "uploaded",
        })
        connection.commit()
        return {"ok": True, "job": _job_payload(_job(connection, job_id))}
    except Exception:
        connection.rollback()
        raise


def fail(
    connection: sqlite3.Connection, job_id: int, reason: str, stage: str,
    screenshot_path: str = "", submit_attempted: bool = False,
    uncertain: bool = False, manual_action_required: bool = False,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    if not reason.strip() or not stage.strip():
        raise ValueError("失败原因和阶段不能为空")
    now = now or datetime.now()
    connection.commit()
    connection.execute("BEGIN IMMEDIATE")
    try:
        row = _job(connection, job_id)
        if row["status"] != "uploading":
            raise ValueError(f"任务状态为 {row['status']}，不能重复登记失败")
        if row["verification_name"]:
            # The browser commits this marker before selecting the file. A lost subprocess
            # result alone cannot override that durable write boundary.
            submit_attempted = bool(row["submit_attempted"])
            uncertain = submit_attempted
        needs_review = bool(submit_attempted or uncertain)
        status = "needs_review" if needs_review else "failed"
        timestamp = now.isoformat(timespec="seconds")
        retry_count = int(row["auto_retry_count"])
        connection.execute(
            "UPDATE qianchuan_upload_jobs SET status = ?, error_code = ?, error_message = ?, "
            "failure_stage = ?, screenshot_path = ?, submit_attempted = ?, "
            "next_retry_at = NULL, completed_at = ?, updated_at = ? WHERE id = ?",
            (status, "SUBMISSION_UNCERTAIN" if needs_review else
             "MANUAL_ACTION_REQUIRED" if manual_action_required else "UPLOAD_FAILED",
             reason.strip()[:2000], stage.strip(), screenshot_path.strip(),
             1 if submit_attempted else 0, timestamp, timestamp, job_id),
        )
        _event(connection, job_id, stage.strip(), status, reason.strip(), screenshot_path.strip(), {
            "submitAttempted": bool(submit_attempted), "uncertain": bool(uncertain),
            "manualActionRequired": bool(manual_action_required), "retryCount": retry_count,
            "quotaHeld": needs_review,
        })
        enabled = retry_config(connection)["autoRetryEnabled"]
        if not needs_review and not manual_action_required and enabled and retry_count < len(AUTO_RETRY_DELAYS_MINUTES):
            delay = AUTO_RETRY_DELAYS_MINUTES[retry_count]
            try:
                scheduled = _reserve_date(connection, int(row["account_id"]),
                                          int(row["quota_group_id"]), str(row["product_id"]), now.date())
            except ValueError as error:
                _event(connection, job_id, "auto_retry", "failed", str(error), details={
                    "retryCount": retry_count, "quotaHeld": False,
                })
            else:
                retry_at = (now + timedelta(minutes=delay)).isoformat(timespec="seconds")
                connection.execute(
                    "UPDATE qianchuan_upload_jobs SET status = 'queued', scheduled_date = ?, "
                    "auto_retry_count = ?, next_retry_at = ?, completed_at = NULL, "
                    "error_code = 'AUTO_RETRY_PENDING', updated_at = ? WHERE id = ?",
                    (scheduled.isoformat(), retry_count + 1, retry_at, timestamp, job_id),
                )
                _event(connection, job_id, "auto_retry", "queued", details={
                    "retryCount": retry_count + 1, "retryAt": retry_at,
                    "scheduledDate": scheduled.isoformat(), "quotaHeld": True,
                })
        connection.commit()
        final_job = _job_payload(_job(connection, job_id))
        return {"ok": True, "job": final_job,
                "quotaHeld": final_job["status"] in ("needs_review", "queued")}
    except Exception:
        connection.rollback()
        raise


def recover_interrupted(
    connection: sqlite3.Connection, older_than_minutes: int = 30,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """隔离失去执行器的旧 uploading；不把未知远端结果重新排队。"""
    if older_than_minutes < 0:
        raise ValueError("等待分钟数不能为负")
    cutoff = (now or datetime.now()) - timedelta(minutes=older_than_minutes)
    connection.commit()
    connection.execute("BEGIN IMMEDIATE")
    try:
        rows = connection.execute(
            "SELECT id, verification_name, submit_attempted FROM qianchuan_upload_jobs WHERE status = 'uploading' "
            "AND started_at IS NOT NULL AND started_at <= ? ORDER BY id",
            (cutoff.isoformat(timespec="seconds"),),
        ).fetchall()
        recovered = [int(row["id"]) for row in rows]
        for row in rows:
            job_id = int(row["id"])
            if row["verification_name"] and not row["submit_attempted"]:
                timestamp = now_text()
                connection.execute(
                    "UPDATE qianchuan_upload_jobs SET status='failed', error_code='UPLOAD_FAILED', "
                    "error_message='上传进程在交接文件前中断，确认未上传', failure_stage='interrupted', "
                    "completed_at=?, updated_at=? WHERE id=?", (timestamp, timestamp, job_id),
                )
                _event(connection, job_id, "interrupted", "failed", "上传进程在交接文件前中断")
                continue
            connection.execute(
                "UPDATE qianchuan_upload_jobs SET status = 'needs_review', "
                "error_code = 'PROCESS_INTERRUPTED', "
                "error_message = '上传执行器中断；远端结果未确认，须核查后处理', "
                "failure_stage = 'interrupted', submit_attempted = 1, "
                "completed_at = ?, updated_at = ? WHERE id = ?",
                (now_text(), now_text(), job_id),
            )
            _event(connection, job_id, "interrupted", "needs_review",
                   "上传执行器中断；远端结果未确认，禁止自动重传",
                   details={"quotaHeld": True, "olderThanMinutes": older_than_minutes})
        connection.commit()
        return {"ok": True, "recoveredJobIds": recovered, "count": len(recovered)}
    except Exception:
        connection.rollback()
        raise


def requeue_preflight_batch(
    connection: sqlite3.Connection, job_ids: List[int],
) -> Dict[str, Any]:
    """把尚未开始选文件的批量任务安全退回队列，供单条路径回退。"""
    if not 1 <= len(job_ids) <= 10 or len(set(job_ids)) != len(job_ids) or any(i <= 0 for i in job_ids):
        raise ValueError("批量回排须提供 1–10 个不重复的任务 ID")
    connection.commit()
    connection.execute("BEGIN IMMEDIATE")
    try:
        rows = [_job(connection, job_id) for job_id in job_ids]
        if any(row["status"] != "uploading" or int(row["submit_attempted"])
               or row["remote_material_id"] for row in rows):
            raise ValueError("仅未开始平台写入且无远端回执的批量任务可安全回排")
        timestamp = now_text()
        for row in rows:
            job_id = int(row["id"])
            connection.execute(
                "UPDATE qianchuan_upload_jobs SET status = 'queued', "
                "error_code = '', error_message = '', failure_stage = '', "
                "screenshot_path = '', started_at = NULL, completed_at = NULL, "
                "updated_at = ? WHERE id = ? AND status = 'uploading'",
                (timestamp, job_id),
            )
            _event(connection, job_id, "batch_preflight", "queued",
                   "批量上传尚未选择文件，安全回退单条上传路径",
                   details={"remoteWriteAttempted": False, "fallback": "single"})
        connection.commit()
        return {"ok": True, "jobIds": job_ids, "count": len(job_ids)}
    except Exception:
        connection.rollback()
        raise


def retry_safe(
    connection: sqlite3.Connection, job_id: int, today: Optional[date] = None,
) -> Dict[str, Any]:
    """仅明确未触及远端写入的失败允许人工重排，待核查不可走此路径。"""
    today = today or date.today()
    connection.commit()
    connection.execute("BEGIN IMMEDIATE")
    try:
        row = _job(connection, job_id)
        if row["status"] != "failed" or int(row["submit_attempted"]):
            raise ValueError("仅明确未开始平台写入的失败任务可重排；待核查须先人工核实远端")
        account_id = int(row["account_id"])
        _validate_job_target_snapshot(connection, row)
        _validated_asset(connection, int(row["asset_id"]), account_id)
        scheduled = _reserve_date(connection, account_id, int(row["quota_group_id"]),
                                  str(row["product_id"]), today)
        connection.execute(
            "UPDATE qianchuan_upload_jobs SET status = 'queued', scheduled_date = ?, "
            "error_code = '', error_message = '', failure_stage = '', screenshot_path = '', "
            "auto_retry_count = 0, next_retry_at = NULL, started_at = NULL, "
            "completed_at = NULL, updated_at = ? WHERE id = ?",
            (scheduled.isoformat(), now_text(), job_id),
        )
        _event(connection, job_id, "manual_retry", "queued", details={
            "scheduledDate": scheduled.isoformat(), "remoteWriteAttempted": False,
        })
        connection.commit()
        return {"ok": True, "job": _job_payload(_job(connection, job_id))}
    except Exception:
        connection.rollback()
        raise


def resolve_review_absent(
    connection: sqlite3.Connection, job_id: int, note: str,
    today: Optional[date] = None,
) -> Dict[str, Any]:
    """人工核对千川确无素材后，才解除未知提交隔离并重新按额度排队。"""
    if len(note.strip()) < 6:
        raise ValueError("请写明已如何核实千川没有该素材（至少 6 字）")
    today = today or date.today()
    connection.commit()
    connection.execute("BEGIN IMMEDIATE")
    try:
        row = _job(connection, job_id)
        if row["status"] != "needs_review":
            raise ValueError("仅待核查任务可按人工确认未上传重新排队")
        account_id = int(row["account_id"])
        _validate_job_target_snapshot(connection, row)
        _validated_asset(connection, int(row["asset_id"]), account_id)
        # 原任务仍占用当日额度；本事务中先释放，再对新日期重新预占。
        connection.execute("UPDATE qianchuan_upload_jobs SET status = 'failed' WHERE id = ?", (job_id,))
        scheduled = _reserve_date(connection, account_id, int(row["quota_group_id"]),
                                  str(row["product_id"]), today)
        timestamp = now_text()
        connection.execute(
            "UPDATE qianchuan_upload_jobs SET status = 'queued', scheduled_date = ?, "
            "error_code = '', error_message = '', failure_stage = '', screenshot_path = '', "
            "submit_attempted = 0, auto_retry_count = 0, next_retry_at = NULL, "
            "started_at = NULL, completed_at = NULL, updated_at = ? "
            "WHERE id = ?",
            (scheduled.isoformat(), timestamp, job_id),
        )
        _event(connection, job_id, "manual_review", "queued", note.strip(), details={
            "confirmedRemoteAbsent": True, "scheduledDate": scheduled.isoformat(),
        })
        connection.commit()
        return {"ok": True, "job": _job_payload(_job(connection, job_id))}
    except Exception:
        connection.rollback()
        raise


def list_jobs(
    connection: sqlite3.Connection, account_id: Optional[int] = None,
    status: Optional[str] = None, limit: int = 200, product_id: Optional[str] = None,
    qianchuan_account_id: Optional[int] = None, due_only: bool = False,
    evaluation_due: bool = False, after_id: int = 0, evaluation_kind: str = "all", *, all_rows: bool = False,
) -> Dict[str, Any]:
    if after_id < 0:
        raise ValueError("任务游标无效")
    where: List[str] = []
    params: List[Any] = []
    if account_id is not None:
        where.append("account_id = ?")
        params.append(account_id)
    if status:
        where.append("status = ?")
        params.append(status)
    if qianchuan_account_id is not None:
        where.append("qianchuan_account_id = ?")
        params.append(qianchuan_account_id)
    if after_id:
        where.append("id > ?")
        params.append(after_id)
    if due_only:
        where.extend(("status = 'queued'", "scheduled_date <= ?",
                      "(next_retry_at IS NULL OR next_retry_at <= ?)"))
        skip_condition = existing_product_plan_skip_condition(connection, "target")
        where.append(f"NOT (submit_attempted=0 AND remote_material_id='' AND {skip_condition})")
        params.extend((date.today().isoformat(), now_text()))
    if evaluation_due:
        now = datetime.now()
        where.extend(("status = 'succeeded'", "remote_material_id <> ''", "("
            "COALESCE(evaluation_checked_at, '') = '' OR "
            "(material_evaluation <> '' AND material_evaluation <> '-' "
            "AND review_status <> '' AND review_status <> '-' AND evaluation_checked_at <= ?) OR "
            "((material_evaluation = '' OR material_evaluation = '-' OR review_status = '' OR review_status = '-') "
            "AND evaluation_checked_at <= ?))"))
        params.extend(((now - timedelta(days=1)).isoformat(timespec="seconds"),
                       (now - timedelta(minutes=30)).isoformat(timespec="seconds")))
        if evaluation_kind == "new":
            where.append("COALESCE(evaluation_checked_at, '') = ''")
        elif evaluation_kind == "recheck":
            where.append("COALESCE(evaluation_checked_at, '') <> ''")
    if product_id is not None:
        if not product_id.isdigit() or len(product_id) > 30:
            raise ValueError("商品 ID 无效")
        where.append("product_id = ?")
        params.append(product_id)
    sql = "SELECT * FROM qianchuan_upload_jobs AS target"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id ASC LIMIT ?" if due_only or evaluation_due or after_id else " ORDER BY id DESC LIMIT ?"
    bounded = -1 if all_rows and not (after_id or due_only or evaluation_due) else min(max(limit, 1), 1000)
    rows = connection.execute(sql, (*params, bounded)).fetchall()
    return {"ok": True, "rows": [_job_payload(row) for row in rows]}


def review_accounts(connection: sqlite3.Connection) -> Dict[str, Any]:
    rows = connection.execute(
        "SELECT DISTINCT qianchuan_account_id FROM qianchuan_upload_jobs WHERE status='needs_review'"
    ).fetchall()
    return {"ok": True, "qianchuanAccountIds": [int(row[0]) for row in rows]}


def list_events(connection: sqlite3.Connection, job_id: int) -> Dict[str, Any]:
    _job(connection, job_id)
    rows = connection.execute(
        "SELECT * FROM qianchuan_upload_events WHERE job_id = ? ORDER BY id", (job_id,)
    ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        try:
            item["details"] = json.loads(item.pop("details_json"))
        except json.JSONDecodeError:
            item["details"] = {}
        result.append(item)
    return {"ok": True, "jobId": job_id, "rows": result}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="千川素材上传本地队列与配额")
    parser.add_argument("--db", type=Path, default=Path(DEFAULT_DB_PATH))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("targets", help="列出抖音账号与 Step 11 千川绑定")
    assets = commands.add_parser("eligible-assets", help="列出本账号网页下载素材及资格原因")
    assets.add_argument("--account-id", type=int, required=True)
    assets.add_argument("--limit", type=int, default=200)
    assets.add_argument("--all-rows", action="store_true")
    remaining = commands.add_parser("product-quota-remaining", help="只读计算指定商品今日可用 Step17 条数")
    remaining.add_argument("--account-id", type=int, required=True)
    remaining.add_argument("--product-id", required=True)
    progress = commands.add_parser("product-progress", help="只读查询商品上传完成与在途数量")
    progress.add_argument("--account-id", type=int, required=True)
    progress.add_argument("--product-id", required=True)
    progress.add_argument("--qianchuan-account-id", type=int)
    commands.add_parser("signal-replacement-candidates", help="唤醒旧上传未确认商品的已发布素材编排")
    add = commands.add_parser("enqueue", help="批量预占配额并登记上传任务")
    add.add_argument("--account-id", type=int, required=True)
    add.add_argument("--asset-ids", required=True, help="逗号分隔的素材 ID")
    add.add_argument("--qianchuan-account-id", type=int)
    add.add_argument("--principal-account-id", type=int)
    add.add_argument("--advertiser-id")
    specs = commands.add_parser("preflight-video-specs", help="在浏览器启动前检查本地素材规格")
    specs.add_argument("--ids", required=True, help="逗号分隔的任务 ID")
    lock = commands.add_parser("claim", help="原子锁定单条到期任务；禁止重复上传")
    lock.add_argument("--id", type=int, required=True)
    lock.add_argument("--track-handoff", action="store_true")
    lock.add_argument("--checked-files", type=json.loads)
    batch_lock = commands.add_parser("claim-batch", help="原子锁定同账号同商品 2–10 条到期任务")
    batch_lock.add_argument("--ids", required=True, help="逗号分隔的任务 ID")
    batch_lock.add_argument("--track-handoff", action="store_true")
    batch_lock.add_argument("--checked-files", type=json.loads)
    one = commands.add_parser("job", help="只读查询单条任务，供浏览器前置检查")
    one.add_argument("--id", type=int, required=True)
    done = commands.add_parser("complete", help="远端 ID 回读后标记成功")
    done.add_argument("--id", type=int, required=True)
    done.add_argument("--remote-material-id", required=True)
    done.add_argument("--verification-name", default="")
    done.add_argument("--keep-material-name", action="store_true")
    failure = commands.add_parser("fail", help="登记失败；提交后不确定自动隔离待核查")
    failure.add_argument("--id", type=int, required=True)
    failure.add_argument("--reason", required=True)
    failure.add_argument("--stage", required=True)
    failure.add_argument("--screenshot-path", default="")
    failure.add_argument("--submit-attempted", action="store_true")
    failure.add_argument("--uncertain", action="store_true")
    failure.add_argument("--manual-action-required", action="store_true")
    interrupted = commands.add_parser("recover-interrupted", help="显式隔离超时的上传中任务，保留配额待人工核查")
    interrupted.add_argument("--older-than-minutes", type=int, default=30)
    requeue = commands.add_parser("requeue-preflight-batch", help="批量尚未选文件时回排，供单条路径安全回退")
    requeue.add_argument("--ids", required=True, help="逗号分隔的任务 ID")
    retry = commands.add_parser("retry-safe", help="人工重排明确未触及远端写入的失败任务")
    retry.add_argument("--id", type=int, required=True)
    review = commands.add_parser("resolve-review-absent", help="人工核对远端无素材后解除隔离并重排")
    review.add_argument("--id", type=int, required=True)
    review.add_argument("--note", required=True)
    jobs = commands.add_parser("jobs", help="查看上传任务及状态")
    jobs.add_argument("--account-id", type=int)
    jobs.add_argument("--product-id")
    jobs.add_argument("--status")
    jobs.add_argument("--limit", type=int, default=200)
    jobs.add_argument("--all-rows", action="store_true")
    jobs.add_argument("--qianchuan-account-id", type=int)
    jobs.add_argument("--due-only", action="store_true")
    jobs.add_argument("--evaluation-due", action="store_true")
    jobs.add_argument("--evaluation-kind", choices=("all", "new", "recheck"), default="all")
    jobs.add_argument("--after-id", type=int, default=0)
    commands.add_parser("review-accounts", help="列出仍有待人工核查任务的千川账户")
    events = commands.add_parser("events", help="查看单条任务的 Step 14 过程日志")
    events.add_argument("--id", type=int, required=True)
    event = commands.add_parser("event", help="记录浏览器步骤和截图证据")
    event.add_argument("--id", type=int, required=True)
    event.add_argument("--stage", required=True)
    event.add_argument("--outcome", required=True)
    event.add_argument("--reason", default="")
    event.add_argument("--screenshot-path", default="")
    quota = commands.add_parser("quota-config", help="读取/调整千川独立配额；账号 0 是默认")
    quota.add_argument("--account-id", type=int, default=0)
    quota.add_argument("--per-product-videos", type=int)
    quota.add_argument("--per-account-products", type=int)
    quota.add_argument("--per-account-videos", type=int)
    quota.add_argument("--per-group-products", type=int)
    quota.add_argument("--per-group-videos", type=int)
    quota.add_argument("--max-concurrent-uploads", type=int)
    quota.add_argument("--min-step-delay-ms", type=int)
    quota.add_argument("--max-step-delay-ms", type=int)
    retry_settings = commands.add_parser("retry-config", help="读取或设置提交前失败自动重试开关")
    retry_settings.add_argument("--enabled", type=int, choices=(0, 1))
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        with connect(args.db) as connection:
            ensure_schema(connection)
            if args.command == "targets":
                result = list_targets(connection)
            elif args.command == "eligible-assets":
                result = eligible_assets(connection, args.account_id, args.limit, all_rows=args.all_rows)
            elif args.command == "product-quota-remaining":
                result = product_quota_remaining(connection, args.account_id, args.product_id)
            elif args.command == "product-progress":
                result = product_progress(connection, args.account_id, args.product_id, args.qianchuan_account_id)
            elif args.command == "signal-replacement-candidates":
                result = signal_replacement_candidates(connection)
            elif args.command == "enqueue":
                ids = [int(value.strip()) for value in args.asset_ids.split(",") if value.strip()]
                result = enqueue(connection, args.account_id, ids, args.qianchuan_account_id,
                                 principal_account_id=args.principal_account_id, advertiser_id=args.advertiser_id)
            elif args.command == "preflight-video-specs":
                result = preflight_video_specs(connection, [int(part.strip()) for part in args.ids.split(",")])
            elif args.command == "claim":
                result = claim(connection, args.id, track_handoff=args.track_handoff, checked_files=args.checked_files)
            elif args.command == "claim-batch":
                result = claim_batch(connection, [int(part.strip()) for part in args.ids.split(",")],
                                     track_handoff=args.track_handoff, checked_files=args.checked_files)
            elif args.command == "job":
                row = _job(connection, args.id)
                _check_upload_existing_plan(connection, row)
                result = {"ok": True, "job": _job_payload(row)}
            elif args.command == "complete":
                result = complete(connection, args.id, args.remote_material_id, args.verification_name,
                                  verification_name_applied=not args.keep_material_name)
            elif args.command == "fail":
                result = fail(connection, args.id, args.reason, args.stage,
                              args.screenshot_path, args.submit_attempted, args.uncertain,
                              args.manual_action_required)
            elif args.command == "recover-interrupted":
                result = recover_interrupted(connection, args.older_than_minutes)
            elif args.command == "requeue-preflight-batch":
                result = requeue_preflight_batch(
                    connection, [int(part.strip()) for part in args.ids.split(",") if part.strip()]
                )
            elif args.command == "retry-safe":
                result = retry_safe(connection, args.id)
            elif args.command == "resolve-review-absent":
                result = resolve_review_absent(connection, args.id, args.note)
            elif args.command == "jobs":
                result = list_jobs(connection, args.account_id, args.status, args.limit, args.product_id,
                                   args.qianchuan_account_id, args.due_only, args.evaluation_due,
                                   args.after_id, args.evaluation_kind, all_rows=args.all_rows)
            elif args.command == "review-accounts":
                result = review_accounts(connection)
            elif args.command == "events":
                result = list_events(connection, args.id)
            elif args.command == "event":
                result = record_event(connection, args.id, args.stage, args.outcome,
                                      args.reason, args.screenshot_path)
            elif args.command == "quota-config":
                keys = {
                    "per_product_videos": "perProductVideos",
                    "per_account_products": "perAccountProducts",
                    "per_account_videos": "perAccountVideos",
                    "per_group_products": "perGroupProducts",
                    "per_group_videos": "perGroupVideos",
                    "max_concurrent_uploads": "maxConcurrentUploads",
                    "min_step_delay_ms": "minStepDelayMs",
                    "max_step_delay_ms": "maxStepDelayMs",
                }
                updates = {key: getattr(args, attr) for attr, key in keys.items()
                           if getattr(args, attr) is not None}
                result = quota_config(connection, args.account_id, updates or None)
            elif args.command == "retry-config":
                result = retry_config(connection, None if args.enabled is None else bool(args.enabled))
            else:
                return emit({"ok": False, "error": "未知命令"}, 2)
        # 次日额度重排是可观测的排队结论，供主进程继续显示 scheduledDate。
        return emit(result, 0 if result.get("ok") or result.get("deferred") else 1)
    except (ValueError, OSError, sqlite3.Error) as error:
        return emit({"ok": False, "error": str(error)}, 1)


if __name__ == "__main__":
    sys.exit(main())
