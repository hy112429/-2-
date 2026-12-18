# -*- coding: utf-8 -*-
"""千川商品全域投放计划：账户配置、资格检查和幂等任务状态。"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from math import isfinite
from pathlib import Path
from typing import Any

from db import DEFAULT_DB_PATH, connect, emit, now_text
from qianchuan_upload import (
    EXISTING_PRODUCT_PLAN_SKIP,
    ensure_schema as ensure_upload_schema,
    existing_product_plan_skip_condition,
    material_review_progress,
    skips_existing_product_plan,
)

COST_MODE = "控成本投放"
SCALE_MODE = "放量投放"
SMART_SOURCE = "smart"
SUPPLEMENT_TARGET = 10
UPLOAD_SOURCES = {"uploaded", "both"}
CUSTOM_SOURCES = UPLOAD_SOURCES | {"my_video"}
STRATEGIES = {
    "cost_custom": (COST_MODE, True),
    "cost_smart": (COST_MODE, False),
    "scale_custom": (SCALE_MODE, True),
    "scale_smart": (SCALE_MODE, False),
}
STRATEGY_DEFAULTS = {
    "delivery_start_date": "", "delivery_end_date": "", "home_visibility": "", "roi_override": 0,
    "review_before_publish": 0,
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS qianchuan_plan_settings (
  qianchuan_account_id INTEGER PRIMARY KEY REFERENCES qianchuan_accounts(id),
  enabled INTEGER NOT NULL DEFAULT 0,
  supplement_enabled INTEGER NOT NULL DEFAULT 1,
  daily_budget_yuan INTEGER NOT NULL DEFAULT 0,
  video_source TEXT NOT NULL DEFAULT 'both',
  delivery_mode TEXT NOT NULL DEFAULT '控成本投放',
  long_running INTEGER NOT NULL DEFAULT 1,
  smart_coupon INTEGER NOT NULL DEFAULT 1,
  aigc_enabled INTEGER NOT NULL DEFAULT 0,
  delivery_start_date TEXT NOT NULL DEFAULT '',
  delivery_end_date TEXT NOT NULL DEFAULT '',
  home_visibility TEXT NOT NULL DEFAULT '',
  roi_override REAL NOT NULL DEFAULT 0,
  review_before_publish INTEGER NOT NULL DEFAULT 0,
  strategy_profiles_json TEXT NOT NULL DEFAULT '{}',
  activated_at TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS qianchuan_plan_jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  publish_queue_id INTEGER NOT NULL REFERENCES publish_queue(id),
  account_id INTEGER NOT NULL REFERENCES accounts(id),
  qianchuan_account_id INTEGER NOT NULL REFERENCES qianchuan_accounts(id),
  principal_account_id INTEGER,
  advertiser_id TEXT NOT NULL,
  product_id TEXT NOT NULL,
  product_name TEXT NOT NULL DEFAULT '',
  published_video_title TEXT NOT NULL DEFAULT '',
  plan_name TEXT NOT NULL,
  creation_source TEXT NOT NULL DEFAULT 'auto',
  scheduled_at TEXT NOT NULL DEFAULT '',
  schedule_state TEXT NOT NULL DEFAULT '',
  schedule_snapshot_json TEXT NOT NULL DEFAULT '{}',
  strategy_snapshot_json TEXT NOT NULL DEFAULT '{}',
  daily_budget_yuan INTEGER NOT NULL DEFAULT 0,
  commission_rate REAL NOT NULL DEFAULT 0,
  roi_target REAL NOT NULL DEFAULT 0,
  material_ids_json TEXT NOT NULL DEFAULT '[]',
  selected_material_ids_json TEXT NOT NULL DEFAULT '[]',
  applied_material_ids_json TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL DEFAULT 'ready',
  submit_attempted INTEGER NOT NULL DEFAULT 0,
  remote_plan_id TEXT NOT NULL DEFAULT '',
  reason TEXT NOT NULL DEFAULT '',
  screenshot_path TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(account_id, qianchuan_account_id, product_id)
);
CREATE INDEX IF NOT EXISTS idx_qc_plan_jobs_status ON qianchuan_plan_jobs(status, id);
CREATE TABLE IF NOT EXISTS qianchuan_plan_supplements (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  plan_job_id INTEGER NOT NULL REFERENCES qianchuan_plan_jobs(id),
  remote_material_id TEXT NOT NULL,
  scheduled_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'scheduled',
  submit_attempted INTEGER NOT NULL DEFAULT 0,
  reason TEXT NOT NULL DEFAULT '',
  screenshot_path TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(plan_job_id, remote_material_id)
);
CREATE INDEX IF NOT EXISTS idx_qc_plan_supplements_due
  ON qianchuan_plan_supplements(status, scheduled_at);
CREATE TABLE IF NOT EXISTS qianchuan_plan_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  plan_job_id INTEGER NOT NULL REFERENCES qianchuan_plan_jobs(id),
  supplement_id INTEGER NOT NULL DEFAULT 0,
  event_type TEXT NOT NULL,
  stage TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT '',
  message TEXT NOT NULL DEFAULT '',
  detail TEXT NOT NULL DEFAULT '',
  remote_plan_id TEXT NOT NULL DEFAULT '',
  screenshot_path TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_qc_plan_events_job_time
  ON qianchuan_plan_events(plan_job_id, created_at, id);
CREATE INDEX IF NOT EXISTS idx_qc_plan_events_type_time
  ON qianchuan_plan_events(event_type, created_at);
"""


def ensure_schema(db: sqlite3.Connection) -> None:
    ensure_upload_schema(db)
    db.executescript(SCHEMA)
    columns = {row["name"] for row in db.execute("PRAGMA table_info(qianchuan_plan_settings)")}
    if "activated_at" not in columns:
        db.execute("ALTER TABLE qianchuan_plan_settings ADD COLUMN activated_at TEXT NOT NULL DEFAULT ''")
        # 旧版本若曾启用，迁移时从当前时刻开始；禁止将历史作品批量建成付费计划。
        db.execute("UPDATE qianchuan_plan_settings SET activated_at=? WHERE enabled=1", (now_text(),))
    for name, definition in (
        ("delivery_start_date", "TEXT NOT NULL DEFAULT ''"),
        ("delivery_end_date", "TEXT NOT NULL DEFAULT ''"),
        ("home_visibility", "TEXT NOT NULL DEFAULT ''"),
        ("roi_override", "REAL NOT NULL DEFAULT 0"),
        ("review_before_publish", "INTEGER NOT NULL DEFAULT 0"),
        ("strategy_profiles_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("supplement_enabled", "INTEGER NOT NULL DEFAULT 1"),
    ):
        if name not in columns:
            db.execute(f"ALTER TABLE qianchuan_plan_settings ADD COLUMN {name} {definition}")
    if "strategy_profiles_json" not in columns:
        db.execute("UPDATE qianchuan_plan_settings SET delivery_mode=? WHERE delivery_mode<>?", (COST_MODE, COST_MODE))
    if "supplement_enabled" not in columns:
        # 迁移保留已有账户的自动追加授权，新账户配置独立开关。
        db.execute("UPDATE qianchuan_plan_settings SET supplement_enabled=enabled")
    plan_columns = {row["name"] for row in db.execute("PRAGMA table_info(qianchuan_plan_jobs)")}
    for name, default in (
        ("scheduled_at", ""), ("schedule_state", ""), ("schedule_snapshot_json", "{}"),
        ("strategy_snapshot_json", "{}"),
    ):
        if name not in plan_columns:
            db.execute(f"ALTER TABLE qianchuan_plan_jobs ADD COLUMN {name} TEXT NOT NULL DEFAULT '{default}'")
    db.execute("CREATE INDEX IF NOT EXISTS idx_qc_plan_schedule ON qianchuan_plan_jobs(schedule_state,status,scheduled_at,id)")
    for name in ("selected_material_ids_json", "applied_material_ids_json"):
        if name not in plan_columns:
            db.execute(f"ALTER TABLE qianchuan_plan_jobs ADD COLUMN {name} TEXT NOT NULL DEFAULT '[]'")
    if "commission_rate" not in plan_columns:
        db.execute("ALTER TABLE qianchuan_plan_jobs ADD COLUMN commission_rate REAL NOT NULL DEFAULT 0")
    if "roi_target" not in plan_columns:
        db.execute("ALTER TABLE qianchuan_plan_jobs ADD COLUMN roi_target REAL NOT NULL DEFAULT 0")
    if "creation_source" not in plan_columns:
        db.execute("ALTER TABLE qianchuan_plan_jobs ADD COLUMN creation_source TEXT NOT NULL DEFAULT 'auto'")
    if "daily_budget_yuan" not in plan_columns:
        db.execute("ALTER TABLE qianchuan_plan_jobs ADD COLUMN daily_budget_yuan INTEGER NOT NULL DEFAULT 0")
    if "principal_account_id" not in plan_columns:
        db.execute("ALTER TABLE qianchuan_plan_jobs ADD COLUMN principal_account_id INTEGER")
    # 旧计划没有记录独立主体，不能借用账号当前新绑定悄悄执行。
    db.execute("""UPDATE qianchuan_plan_jobs SET status='blocked',
        reason='历史计划缺少主体登录身份快照，需按原广告主人工核对后重新创建',updated_at=?
        WHERE principal_account_id IS NULL AND status='ready' AND submit_attempted=0
          AND coalesce(remote_plan_id,'')=''""", (now_text(),))
    supplement_columns = {row["name"] for row in db.execute("PRAGMA table_info(qianchuan_plan_supplements)")}
    if supplement_columns:
        db.execute("""UPDATE qianchuan_plan_supplements SET status='blocked',
            reason='历史追加任务缺少主体登录身份快照，需人工核对原计划',updated_at=?
            WHERE status='scheduled' AND EXISTS (
              SELECT 1 FROM qianchuan_plan_jobs p WHERE p.id=qianchuan_plan_supplements.plan_job_id
                AND p.principal_account_id IS NULL)""", (now_text(),))
    # 首次升级时为旧计划补一条“历史快照”，避免日志页对已有任务显示为空。
    legacy_rows = db.execute("""SELECT p.id,p.status,p.remote_plan_id,p.reason,p.created_at
        FROM qianchuan_plan_jobs p
        WHERE NOT EXISTS (SELECT 1 FROM qianchuan_plan_events e WHERE e.plan_job_id=p.id)""").fetchall()
    for row in legacy_rows:
        status = str(row["status"] or "")
        event_type = {
            "published": "PLAN_PUBLISHED",
            "needs_review": "PLAN_SUBMISSION_UNCERTAIN",
            "blocked": "PLAN_BLOCKED",
            "submitting": "PLAN_RECOVERED_TO_REVIEW",
        }.get(status, "PLAN_HISTORY_SNAPSHOT")
        message = {
            "published": "历史计划已记录为已发布",
            "needs_review": "历史计划当前待核查，请先核对千川页面",
            "blocked": "历史计划当时在提交前停止",
            "submitting": "历史计划处于提交中，当前日志只保留快照",
        }.get(status, "历史计划状态快照")
        record_event(db, int(row["id"]), event_type, "migration", status, message,
                     str(row["reason"] or ""), str(row["remote_plan_id"] or ""))


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row else None


def _account_target_snapshot(db: sqlite3.Connection, account_id: int, qc_id: int,
                             expected_advertiser: str = "") -> tuple[int, str]:
    rows = db.execute("""SELECT a.qianchuan_id,a.qianchuan_principal_id,
        (SELECT COUNT(*) FROM qianchuan_accounts x WHERE trim(coalesce(x.qc_id,''))=trim(coalesce(a.qianchuan_id,''))) profile_count,
        (SELECT COUNT(*) FROM account_qianchuan m WHERE m.account_row_id=a.id) binding_count,
        q.qc_id profile_advertiser
        FROM accounts a JOIN account_qianchuan m ON m.account_row_id=a.id
        JOIN qianchuan_accounts q ON q.id=m.qianchuan_row_id
        WHERE a.id=? AND q.id=? AND a.status='active'""", (account_id, qc_id)).fetchall()
    if len(rows) != 1:
        raise ValueError("百应账号与目标广告主档案未建立唯一绑定")
    row = rows[0]
    advertiser = str(row["qianchuan_id"] or "").strip()
    principal_id = int(row["qianchuan_principal_id"] or 0)
    if not re.fullmatch(r"\d{8,20}", advertiser) or str(row["profile_advertiser"] or "").strip() != advertiser:
        raise ValueError("百应账号保存的广告主 ID 与广告主档案不一致")
    if int(row["profile_count"] or 0) != 1 or int(row["binding_count"] or 0) != 1:
        raise ValueError("广告主 ID 对应关系不唯一，请先处理旧关联")
    if principal_id < 1 or not db.execute(
        "SELECT 1 FROM qianchuan_principal_accounts WHERE id=?", (principal_id,)
    ).fetchone():
        raise ValueError("请先为百应账号绑定主体千川登录账号")
    if expected_advertiser and advertiser != expected_advertiser:
        raise ValueError("目标广告主 ID 已变化，请刷新后重新确认")
    return principal_id, advertiser


def _validate_plan_target_snapshot(db: sqlite3.Connection, row: sqlite3.Row) -> tuple[int, str]:
    principal_id = int(row["principal_account_id"] or 0)
    advertiser_id = str(row["advertiser_id"] or "").strip()
    if principal_id < 1 or not re.fullmatch(r"\d{8,20}", advertiser_id):
        raise ValueError("历史计划缺少主体登录身份或广告主 ID 快照，禁止自动执行")
    if not db.execute("SELECT 1 FROM qianchuan_principal_accounts WHERE id=?", (principal_id,)).fetchone():
        raise ValueError("计划任务保存的主体千川账号已不存在")
    profile = db.execute("SELECT qc_id FROM qianchuan_accounts WHERE id=?",
                         (row["qianchuan_account_id"],)).fetchone()
    if not profile or str(profile["qc_id"] or "").strip() != advertiser_id:
        raise ValueError("计划任务保存的广告主档案已不存在或 ID 发生变化")
    return principal_id, advertiser_id


def record_event(db: sqlite3.Connection, plan_job_id: int, event_type: str,
                 stage: str = "", status: str = "", message: str = "",
                 detail: str = "", remote_plan_id: str = "",
                 screenshot_path: str = "", supplement_id: int = 0) -> None:
    """写入千川计划时间线；只保存运行元数据，不保存 Cookie、Token 或请求正文。"""
    db.execute("""INSERT INTO qianchuan_plan_events
        (plan_job_id,supplement_id,event_type,stage,status,message,detail,
         remote_plan_id,screenshot_path,created_at)
        VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (plan_job_id, supplement_id, event_type[:80], stage[:80], status[:40],
         message[:2000], detail[:4000], remote_plan_id[:80], screenshot_path[:500], now_text()))


def _upload_log_summary(db: sqlite3.Connection, account_id: int, qianchuan_account_id: int,
                        product_id: str) -> dict[str, Any]:
    """为计划日志补充素材上传结果；只读本机状态，不读取平台凭据或请求正文。"""
    table = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='qianchuan_upload_jobs'"
    ).fetchone()
    if not table:
        return {"total": 0, "succeeded": 0, "needsReview": 0, "failed": 0,
                "pending": 0, "remoteMaterialIds": [], "lastFailure": ""}
    rows = db.execute("""SELECT status,remote_material_id,error_message,failure_stage,updated_at
        FROM qianchuan_upload_jobs
        WHERE account_id=? AND qianchuan_account_id=? AND product_id=?
        ORDER BY id""", (account_id, qianchuan_account_id, product_id)).fetchall()
    ids = list(dict.fromkeys(str(row["remote_material_id"] or "") for row in rows
                            if str(row["remote_material_id"] or "")))
    failures = [
        f"{str(row['failure_stage'] or 'upload')}: {str(row['error_message'] or '上传失败')}"
        for row in rows if str(row["status"] or "") in {"failed", "needs_review", "rejected_quality"}
    ]
    return {
        "total": len(rows),
        "succeeded": sum(str(row["status"] or "") == "succeeded" for row in rows),
        "needsReview": sum(str(row["status"] or "") == "needs_review" for row in rows),
        "failed": sum(str(row["status"] or "") in {"failed", "rejected_quality"} for row in rows),
        "pending": sum(str(row["status"] or "") in {"queued", "uploading"} for row in rows),
        "remoteMaterialIds": ids,
        "lastFailure": failures[-1][:2000] if failures else "",
    }


def account_needs_review(db: sqlite3.Connection, qianchuan_account_id: int) -> bool:
    """Only an indeterminate paid plan blocks new plan submissions for the advertiser."""
    return db.execute("""SELECT 1 FROM qianchuan_plan_jobs
        WHERE qianchuan_account_id=? AND status='needs_review' LIMIT 1""",
        (qianchuan_account_id,)).fetchone() is not None


def _untouched_legacy_plan(row: sqlite3.Row | None) -> bool:
    return bool(row and row["status"] == "waiting_selection" and not row["submit_attempted"]
                and not row["remote_plan_id"] and row["schedule_state"] in ("", "cancelled"))


def _settings(db: sqlite3.Connection, qc_id: int) -> dict[str, Any]:
    if not db.execute("SELECT 1 FROM qianchuan_accounts WHERE id=?", (qc_id,)).fetchone():
        raise ValueError("千川账户不存在")
    row = _row(db.execute("SELECT * FROM qianchuan_plan_settings WHERE qianchuan_account_id=?", (qc_id,)).fetchone())
    return row or {
        "qianchuan_account_id": qc_id, "enabled": 0, "supplement_enabled": 1, "daily_budget_yuan": 0,
        "video_source": "both", "delivery_mode": COST_MODE, "long_running": 1,
        "smart_coupon": 1, "aigc_enabled": 0, "activated_at": "", "strategy_profiles_json": "{}",
        **STRATEGY_DEFAULTS,
    }


def save_supplement_settings(db: sqlite3.Connection, qc_id: int, enabled: bool) -> dict[str, Any]:
    _settings(db, qc_id)
    with db:
        db.execute("""INSERT INTO qianchuan_plan_settings(qianchuan_account_id,supplement_enabled,updated_at)
            VALUES (?,?,?) ON CONFLICT(qianchuan_account_id) DO UPDATE SET
            supplement_enabled=excluded.supplement_enabled,updated_at=excluded.updated_at""",
            (qc_id, int(enabled), now_text()))
    return _settings(db, qc_id)


SCHEDULE_TZ = timezone(timedelta(hours=8))


def _strategy_key(settings: dict[str, Any]) -> str:
    mode = "scale" if settings["delivery_mode"] == SCALE_MODE else "cost"
    material = "smart" if settings["video_source"] == SMART_SOURCE else "custom"
    return f"{mode}_{material}"


def _profile(settings: dict[str, Any]) -> dict[str, Any]:
    return {
        **STRATEGY_DEFAULTS, **{name: settings[name] for name in STRATEGY_DEFAULTS if name in settings},
        **{name: settings[name] for name in (
            "delivery_mode", "video_source", "daily_budget_yuan", "long_running", "smart_coupon", "aigc_enabled"
        )},
    }


def _rate(value: Any) -> float:
    try:
        rate = float(value)
    except (TypeError, ValueError):
        return 0
    return rate if 0 < rate <= 100 else 0



def _has_table_columns(db: sqlite3.Connection, table: str, required: set[str]) -> bool:
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is None:
        return False
    columns = {str(row["name"]) for row in db.execute(f"PRAGMA table_info({table})")}
    return required.issubset(columns)


def _commission_sql(db: sqlite3.Connection) -> tuple[str, str]:
    """优先同账号详情佣金另存表，再回落到同账号 baiying_products。"""
    db.create_function("valid_commission_rate", 1, _rate, deterministic=True)
    columns = {"account_id", "product_id", "cos_ratio"}
    joins: list[str] = []
    rates: list[str] = []
    for table, alias in (("baiying_account_commissions", "ac"), ("baiying_products", "b")):
        if _has_table_columns(db, table, columns):
            joins.append(
                f"LEFT JOIN {table} {alias} ON {alias}.product_id=p.product_id AND {alias}.account_id=p.account_id"
            )
            rates.append(f"NULLIF(valid_commission_rate({alias}.cos_ratio), 0)")
    expression = f"COALESCE({', '.join(rates)}, 0)" if rates else "0"
    return expression, " ".join(joins)


def _commission_rate_for(db: sqlite3.Connection, account_id: int, product_id: str) -> float:
    commission, joins = _commission_sql(db)
    row = db.execute(
        f"SELECT {commission} FROM (SELECT ? AS account_id, ? AS product_id) p {joins}",
        (account_id, str(product_id or "")),
    ).fetchone()
    return float(row[0])


def _parameters(settings: dict[str, Any], commission_rate: float) -> dict[str, Any]:
    profile = _profile(settings)
    rate = commission_rate if settings["delivery_mode"] == COST_MODE else 0.0
    roi = float(settings["roi_override"] or round(100 / rate, 2)) if rate else 0.0
    return {**profile, "commission_rate": rate, "roi_target": roi}


def _job_parameters(job: sqlite3.Row, settings: dict[str, Any]) -> dict[str, Any]:
    snapshot = json.loads(job["strategy_snapshot_json"] or "{}")
    if snapshot:
        return {**STRATEGY_DEFAULTS, **snapshot}
    profiles = json.loads(settings["strategy_profiles_json"])
    legacy = profiles.get("cost_custom", settings)
    return {
        **_profile(legacy), **STRATEGY_DEFAULTS,
        "delivery_mode": COST_MODE, "video_source": legacy["video_source"] if legacy["video_source"] in CUSTOM_SOURCES else "both",
        "long_running": 1,
        "daily_budget_yuan": int(job["daily_budget_yuan"] or legacy["daily_budget_yuan"]),
        "commission_rate": float(job["commission_rate"] or 0), "roi_target": float(job["roi_target"] or 0),
    }


def _date_issue(settings: dict[str, Any], day: date) -> str:
    if not settings["long_running"] and date.fromisoformat(settings["delivery_start_date"]) < day:
        return "计划投放开始日期早于执行日期，请更新投放日期"
    return ""


def _plan_setting_profile(budget: int, source: str, long_running: bool, coupon: bool, aigc: bool,
                          strategy: dict[str, Any] | None) -> tuple[str, dict[str, Any]]:
    strategy = strategy or {}
    key = str(strategy.get("strategyKey") or "cost_custom")
    if key not in STRATEGIES:
        raise ValueError("千川计划组合无效")
    mode, custom = STRATEGIES[key]
    review_before_publish = strategy.get("reviewBeforePublish") is True
    if review_before_publish and (not custom or source != "uploaded"):
        raise ValueError("审核后投放须使用智能优选加自选，且自选素材来源须为已上传视频")
    if not 0 <= budget <= 10000000:
        raise ValueError("每账户日预算须在 0 至 10000000 元之间")
    if custom and source not in CUSTOM_SOURCES:
        raise ValueError("视频来源无效")
    visibility = str(strategy.get("homeVisibility") or "") if custom else ""
    if visibility not in {"", "first", "always"}:
        raise ValueError("抖音主页可见性无效")
    roi = float(strategy.get("roiOverride") or 0) if mode == COST_MODE else 0
    if not isfinite(roi) or roi < 0 or round(roi, 2) != roi:
        raise ValueError("ROI 目标须为非负数，最多两位小数；留空沿用保本 ROI")
    start = end = ""
    if not long_running:
        start, end = str(strategy.get("deliveryStartDate") or ""), str(strategy.get("deliveryEndDate") or "")
        if not all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) for value in (start, end)):
            raise ValueError("请选择投放开始和结束日期")
        if date.fromisoformat(start) < datetime.now(SCHEDULE_TZ).date() or date.fromisoformat(end) < date.fromisoformat(start):
            raise ValueError("投放起止日期无效，请选择从今天起的有效区间")
    return key, {
        "delivery_mode": mode, "video_source": source if custom else SMART_SOURCE,
        "daily_budget_yuan": budget, "long_running": int(long_running),
        "smart_coupon": int(coupon and mode == COST_MODE), "aigc_enabled": int(aigc),
        "delivery_start_date": start, "delivery_end_date": end, "home_visibility": visibility, "roi_override": roi,
        "review_before_publish": int(review_before_publish),
    }


def _write_plan_settings(db: sqlite3.Connection, qc_id: int, key: str, profile: dict[str, Any],
                         *, activate: bool, enabled: bool | None) -> None:
    previous = _settings(db, qc_id)
    old_profile = _profile(previous)
    current_key = _strategy_key(previous)
    auto = enabled if activate and enabled is not None else bool(previous["enabled"])
    if activate and auto and profile["daily_budget_yuan"] < 50:
        raise ValueError("启用自动发布时须设置每账户日预算，至少 50 元")
    if activate and db.execute(
        "SELECT 1 FROM qianchuan_plan_jobs WHERE qianchuan_account_id=? AND status='submitting' LIMIT 1", (qc_id,)
    ).fetchone():
        raise ValueError("该账户有计划正在提交，请等结果明确后再修改执行组合")
    if not activate and key == current_key:
        raise ValueError("当前执行组合，请用「保存并应用」更新")
    profiles = json.loads(previous["strategy_profiles_json"])
    profiles[current_key] = old_profile
    profiles[key] = profile
    selected = profile if activate else old_profile
    activated_at = (
        str(previous["activated_at"] or "") if previous["enabled"] and selected == old_profile
        else now_text()
    ) if auto else ""
    db.execute("""INSERT INTO qianchuan_plan_settings
            (qianchuan_account_id,enabled,daily_budget_yuan,video_source,delivery_mode,
             long_running,smart_coupon,aigc_enabled,delivery_start_date,delivery_end_date,
             home_visibility,roi_override,review_before_publish,strategy_profiles_json,activated_at,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(qianchuan_account_id) DO UPDATE SET
            enabled=excluded.enabled,daily_budget_yuan=excluded.daily_budget_yuan,
            video_source=excluded.video_source,delivery_mode=excluded.delivery_mode,
            long_running=excluded.long_running,smart_coupon=excluded.smart_coupon,
            aigc_enabled=excluded.aigc_enabled,delivery_start_date=excluded.delivery_start_date,
            delivery_end_date=excluded.delivery_end_date,home_visibility=excluded.home_visibility,
            roi_override=excluded.roi_override,review_before_publish=excluded.review_before_publish,
            strategy_profiles_json=excluded.strategy_profiles_json,
            activated_at=excluded.activated_at,updated_at=excluded.updated_at""",
            (qc_id, int(auto), selected["daily_budget_yuan"], selected["video_source"], selected["delivery_mode"],
             selected["long_running"], selected["smart_coupon"], selected["aigc_enabled"], selected["delivery_start_date"],
             selected["delivery_end_date"], selected["home_visibility"], selected["roi_override"], selected["review_before_publish"],
             json.dumps(profiles, ensure_ascii=False), activated_at, now_text()))


def save_settings(db: sqlite3.Connection, qc_id: int, budget: int, source: str,
                  enabled: bool, long_running: bool, coupon: bool, aigc: bool,
                  strategy: dict[str, Any] | None = None) -> dict[str, Any]:
    activate = (strategy or {}).get("activateStrategy", True) is True
    key, profile = _plan_setting_profile(budget, source, long_running, coupon, aigc, strategy)
    if activate and enabled and budget < 50:
        raise ValueError("启用自动发布时须设置每账户日预算，至少 50 元")
    db.commit()
    db.execute("BEGIN IMMEDIATE")
    with db:
        _write_plan_settings(db, qc_id, key, profile, activate=activate, enabled=enabled)
        if activate:
            sync_schedules(db)
        return _settings(db, qc_id)


def apply_batch_settings(db: sqlite3.Connection, targets: Any, budget: int, source: str,
                         long_running: bool, coupon: bool, aigc: bool,
                         strategy: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(targets, list) or not targets:
        raise ValueError("请选择已绑定的千川账户")
    key, profile = _plan_setting_profile(budget, source, long_running, coupon, aigc, strategy)
    accounts: dict[int, str] = {}
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    with db:
        for target in targets:
            if not isinstance(target, dict):
                raise ValueError("千川账户绑定参数无效")
            account_id = target.get("accountId")
            qc_id = target.get("qianchuanAccountId")
            principal_id = target.get("principalAccountId")
            advertiser = target.get("advertiserId")
            if (any(type(identifier) is not int or identifier < 1 for identifier in (account_id, qc_id, principal_id))
                    or not isinstance(advertiser, str) or not re.fullmatch(r"\d{8,20}", advertiser)):
                raise ValueError("千川账户绑定参数无效")
            try:
                if _account_target_snapshot(db, account_id, qc_id, advertiser)[0] != principal_id:
                    raise ValueError("主体千川账号已变化，请刷新后重新确认")
            except ValueError as error:
                raise ValueError(f"广告主 {advertiser}（抖音账号 {account_id}）：{error}") from error
            accounts[qc_id] = advertiser
        for qc_id, advertiser in accounts.items():
            try:
                _write_plan_settings(db, qc_id, key, profile, activate=True, enabled=None)
            except (ValueError, sqlite3.Error) as error:
                raise ValueError(f"广告主 {advertiser}：{error}") from error
        schedules = sync_schedules(db, qc_ids=tuple(accounts))
        return {
            "ok": True, "appliedCount": len(accounts), "pausedSchedules": schedules["paused"],
            "settings": [_settings(db, qc_id) for qc_id in accounts],
        }


def schedule_context(db: sqlite3.Connection, queue_id: int, qc_id: int) -> dict[str, Any]:
    """定时只确认商品、绑定与预算；素材未就绪仍可保存待办。"""
    if queue_id in {38, 39, 42}:
        raise ValueError("该发布队列任务受保护，不支持改为千川定时任务")
    row = db.execute("""SELECT p.*,a.name account_name,a.qianchuan_principal_id,q.qc_name,q.qc_id advertiser_id
        FROM publish_queue p JOIN accounts a ON a.id=p.account_id
        JOIN account_qianchuan aq ON aq.account_row_id=p.account_id
        JOIN qianchuan_accounts q ON q.id=aq.qianchuan_row_id
        WHERE p.id=? AND q.id=? AND a.status='active' AND p.platform_status='published'
        AND p.product_id<>''""", (queue_id, qc_id)).fetchone()
    if not row or not re.fullmatch(r"\d{8,20}", str(row["advertiser_id"] or "")):
        raise ValueError("商品发布回执、启用账号或千川广告主绑定已变化，请重新核对")
    principal_id, advertiser_id = _account_target_snapshot(
        db, int(row["account_id"]), qc_id, str(row["advertiser_id"] or ""))
    settings = _settings(db, qc_id)
    if not 50 <= int(settings["daily_budget_yuan"]) <= 10000000:
        raise ValueError("请先保存至少 50 元的日预算，再设置定时")
    params = _parameters(settings, _commission_rate_for(db, int(row["account_id"]), str(row["product_id"])))
    if params["delivery_mode"] == COST_MODE and not params["roi_target"]:
        raise ValueError("商品佣金率缺失或无效，不能确认定时预算与 ROI")
    if settings["video_source"] == "my_video" and not str(row["title"] or "").strip():
        raise ValueError("已发布作品标题缺失，无法核对我的视频")
    snapshot = {
        "publish_queue_id": queue_id, "account_id": int(row["account_id"]),
        "qianchuan_account_id": qc_id, "advertiser_id": str(row["advertiser_id"]),
        "principal_account_id": principal_id,
        "product_id": str(row["product_id"]), "published_video_title": str(row["title"] or ""),
        **params,
    }
    return {"ok": True, "snapshot": snapshot,
            "confirmationJson": json.dumps(snapshot, ensure_ascii=False, sort_keys=True),
            "productName": str(row["product_name"] or ""), "accountName": str(row["account_name"]),
            "qcName": str(row["qc_name"] or "")}


def _schedule_problem(db: sqlite3.Connection, row: sqlite3.Row) -> str:
    try:
        current = schedule_context(db, int(row["publish_queue_id"]), int(row["qianchuan_account_id"]))["snapshot"]
        saved = {**STRATEGY_DEFAULTS, **json.loads(row["schedule_snapshot_json"] or "{}")}
        if current != saved:
            return "定时确认后的预算、佣金率/ROI、账号绑定或计划设置已变化，请重新确认定时"
        execution_day = max(datetime.fromisoformat(row["scheduled_at"]), datetime.now(SCHEDULE_TZ)).date()
        issue = _date_issue(current, execution_day)
        if issue:
            return issue
    except (ValueError, TypeError, sqlite3.Error) as error:
        return f"定时条件已变化，请重新确认：{error}"
    return ""


def _pause_schedule(db: sqlite3.Connection, row: sqlite3.Row, reason: str) -> None:
    updated = db.execute("""UPDATE qianchuan_plan_jobs SET schedule_state='confirm_required',reason=?,updated_at=?
        WHERE id=? AND schedule_state='scheduled' AND status='ready' AND submit_attempted=0""",
        (reason[:2000], now_text(), row["id"]))
    if updated.rowcount:
        record_event(db, int(row["id"]), "PLAN_SCHEDULE_CONFIRM_REQUIRED", "schedule", "ready",
                     "定时授权暂停，需重新确认", reason)


def sync_schedules(db: sqlite3.Connection, *, qc_ids: tuple[int, ...] = ()) -> dict[str, Any]:
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    account_filter = f" AND qianchuan_account_id IN ({','.join('?' for _ in qc_ids)})" if qc_ids else ""
    rows = db.execute("SELECT * FROM qianchuan_plan_jobs WHERE schedule_state='scheduled' AND status='ready' "
                      "AND submit_attempted=0" + account_filter, qc_ids).fetchall()
    changed = 0
    for row in rows:
        reason = _schedule_problem(db, row)
        if reason:
            _pause_schedule(db, row, reason)
            changed += 1
    return {"ok": True, "paused": changed}


def save_schedule(db: sqlite3.Connection, queue_id: int, qc_id: int,
                  scheduled_at: str, confirmation_json: str) -> dict[str, Any]:
    due = datetime.fromisoformat(scheduled_at)
    if due.tzinfo is None or due <= datetime.now(SCHEDULE_TZ):
        raise ValueError("请选择未来的北京时间（UTC+8）")
    due_text = due.astimezone(SCHEDULE_TZ).isoformat(timespec="seconds")
    db.commit()
    db.execute("BEGIN IMMEDIATE")
    try:
        context = schedule_context(db, queue_id, qc_id)
        snapshot = context["snapshot"]
        issue = _date_issue(snapshot, due.astimezone(SCHEDULE_TZ).date())
        if issue:
            raise ValueError(issue)
        if {**STRATEGY_DEFAULTS, **json.loads(confirmation_json)} != snapshot:
            raise ValueError("确认期间商品、预算或 ROI 已变化，请刷新摘要后重新确认")
        row = db.execute("SELECT * FROM qianchuan_plan_jobs WHERE account_id=? AND qianchuan_account_id=? AND product_id=?",
                         (snapshot["account_id"], qc_id, snapshot["product_id"])).fetchone()
        if row and (row["status"] not in {"ready", "blocked"} or row["submit_attempted"] or row["remote_plan_id"]):
            raise ValueError("任务已经执行、发布中或待核查，不能设置或修改定时")
        if row and int(row["publish_queue_id"]) != queue_id:
            raise ValueError("同一商品已有其他作品的计划任务，请在原计划中继续处理")
        if not row:
            cursor = db.execute("""INSERT INTO qianchuan_plan_jobs
                (publish_queue_id,account_id,qianchuan_account_id,principal_account_id,advertiser_id,product_id,
                 product_name,published_video_title,plan_name,creation_source,status,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?, 'manual','ready',?,?)""",
                (queue_id, snapshot["account_id"], qc_id, snapshot["principal_account_id"], snapshot["advertiser_id"], snapshot["product_id"],
                 context["productName"], snapshot["published_video_title"],
                 f"{due_text[:10]}_商品全域投放_{snapshot['product_id']}"[:50], now_text(), now_text()))
            job_id = int(cursor.lastrowid)
        else:
            job_id = int(row["id"])
        db.execute("""UPDATE qianchuan_plan_jobs SET creation_source='manual',status='ready',
            principal_account_id=?,advertiser_id=?,published_video_title=?,product_name=?,
            scheduled_at=?,schedule_state='scheduled',schedule_snapshot_json=?,strategy_snapshot_json=?,daily_budget_yuan=?,
            commission_rate=?,roi_target=?,reason='已保存定时；到设定时间后自动创建并提交千川计划',updated_at=? WHERE id=?""",
            (snapshot["principal_account_id"], snapshot["advertiser_id"], snapshot["published_video_title"], context["productName"],
             due_text, context["confirmationJson"], json.dumps(_parameters(snapshot, snapshot["commission_rate"]), ensure_ascii=False),
             snapshot["daily_budget_yuan"], snapshot["commission_rate"],
             snapshot["roi_target"], now_text(), job_id))
        record_event(db, job_id, "PLAN_SCHEDULE_SAVED", "schedule", "ready", "已确认到点自动创建并提交千川计划",
                     f"北京时间={due_text}; " + context["confirmationJson"])
        db.commit()
        return {"ok": True, "job": _row(db.execute("SELECT * FROM qianchuan_plan_jobs WHERE id=?", (job_id,)).fetchone())}
    except Exception:
        db.rollback()
        raise


def cancel_schedule(db: sqlite3.Connection, job_id: int) -> dict[str, Any]:
    db.commit()
    db.execute("BEGIN IMMEDIATE")
    try:
        row = db.execute("SELECT * FROM qianchuan_plan_jobs WHERE id=?", (job_id,)).fetchone()
        if (not row or row["status"] not in {"ready", "blocked"} or row["submit_attempted"]
                or row["remote_plan_id"] or row["schedule_state"] not in {"scheduled", "confirm_required"}):
            raise ValueError("只有尚未提交的定时任务可以取消；发布中或结果待核查请先核对平台")
        db.execute("""UPDATE qianchuan_plan_jobs SET schedule_state='cancelled',creation_source='manual',
            reason='定时已取消；草稿保留，等待手动发布或重新设置定时',updated_at=? WHERE id=?""", (now_text(), job_id))
        record_event(db, job_id, "PLAN_SCHEDULE_CANCELLED", "schedule", str(row["status"]),
                     "已取消定时并保留手动草稿", "不会自动恢复该商品的立即提交")
        db.commit()
        return {"ok": True}
    except Exception:
        db.rollback()
        raise


MATERIAL_WAIT_PREFIX = "千川页面尚未允许提交，等待新增可用素材。"
REVIEW_COLLECTION_WAIT = "等待第一阶段素材准备"
REVIEW_RESULT_WAIT = "等待素材审核"


def plan_materials(db: sqlite3.Connection, account_id: int, qc_id: int, product_id: str,
                   params: dict[str, Any], *, require_collection: bool = True
                   ) -> tuple[list[str], str, dict[str, Any] | None]:
    if require_collection and params["video_source"] not in UPLOAD_SOURCES:
        return [], "", None
    if not params.get("review_before_publish"):
        return usable_material_ids(db, account_id, qc_id, product_id), "", None
    try:
        principal_id, advertiser_id = _account_target_snapshot(db, account_id, qc_id)
    except ValueError as error:
        return [], str(error), None
    audit = material_review_progress(db, account_id, qc_id, product_id, principal_id, advertiser_id)
    approved = audit.pop("approvedIds")
    audit["approvedCount"] = len(approved)
    if require_collection:
        quota = (db.execute("SELECT video_limit FROM baiying_promotion_video_quota WHERE account_id=?", (account_id,)).fetchone()
                 if db.execute("SELECT 1 FROM sqlite_master WHERE name='baiying_promotion_video_quota'").fetchone() else None)
        target = int(quota["video_limit"]) if quota else 10
        audit["targetCount"] = target
        exhausted = (db.execute("""SELECT 1 FROM post_publish_material_runs
            WHERE account_id=? AND qianchuan_account_id=? AND product_id=? AND principal_account_id=?
            AND advertiser_id=? AND status='candidate_exhausted' LIMIT 1""",
            (account_id, qc_id, product_id, principal_id, advertiser_id)).fetchone()
            if not audit["pendingUploadCount"] and db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='post_publish_material_runs'").fetchone() else None)
        if audit["uploadedCount"] < target and not exhausted:
            return [], f"{REVIEW_COLLECTION_WAIT}：已上传 {audit['uploadedCount']}/{target} 条", audit
    if not approved:
        reason = (f"{REVIEW_RESULT_WAIT}：{audit['pendingReviewCount']} 条待回读"
                  if audit["pendingReviewCount"] else "当前没有审核通过且可投放的素材")
        return [], reason, audit
    return approved, "", audit


def material_wait_reason(row: sqlite3.Row, ids: list[str]) -> str:
    reason = str(row["reason"] or "")
    if reason.startswith(MATERIAL_WAIT_PREFIX) and not set(ids).difference(json.loads(row["material_ids_json"])):
        return reason
    return ""


def schedule_preflight(db: sqlite3.Connection, job_id: int) -> dict[str, Any]:
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    row = db.execute("SELECT * FROM qianchuan_plan_jobs WHERE id=?", (job_id,)).fetchone()
    if not row or row["status"] != "ready" or row["schedule_state"] != "scheduled" or row["submit_attempted"]:
        return {"ok": True, "ready": False, "reason": "定时状态已变化，等待重新确认或核查"}
    if _stored_plan_already_exists(db, row):
        return {"ok": True, "ready": False, "reason": EXISTING_PRODUCT_PLAN_SKIP}
    reason = _schedule_problem(db, row)
    if reason:
        _pause_schedule(db, row, reason)
        return {"ok": True, "ready": False, "reason": reason}
    snapshot = json.loads(row["schedule_snapshot_json"])
    if datetime.fromisoformat(row["scheduled_at"]) > datetime.now(SCHEDULE_TZ):
        reason = "素材可提前准备；尚未到设定时间，届时自动创建并提交计划"
    elif snapshot["video_source"] in UPLOAD_SOURCES:
        account, qc_id, product = int(row["account_id"]), int(row["qianchuan_account_id"]), str(row["product_id"])
        if duplicate_material_ids(db, account, qc_id, product):
            reason = "远端素材 ID 存在重复，请先核查素材归属"
        else:
            ids, reason, _ = plan_materials(db, account, qc_id, product, snapshot)
            reason = reason or material_wait_reason(row, ids)
            if not reason and not ids:
                reason = "已到定时时间，等待该商品的可用已上传素材"
    return {"ok": True, "ready": not reason, "reason": reason}


def plan_candidates(db: sqlite3.Connection, account_id: int = 0,
                    qianchuan_account_id: int = 0, before_publish_queue_id: int = 0) -> dict[str, Any]:
    """列出已发布且绑定目标千川账户的商品，并说明是否可手动建计划或设定到点自动创建。"""
    commission, commission_join = _commission_sql(db)
    filters = ["p.platform_status='published'", "a.status='active'", "p.product_id<>''"]
    params: list[Any] = []
    if account_id:
        filters.append("p.account_id=?")
        params.append(account_id)
    if qianchuan_account_id:
        filters.append("q.id=?")
        params.append(qianchuan_account_id)
    if before_publish_queue_id:
        filters.append("p.id < ?")
        params.append(before_publish_queue_id)
    page_size = 500
    query = f"""SELECT p.id publish_queue_id,p.account_id,p.product_id,p.product_name,p.title,
        a.qianchuan_principal_id principal_account_id,q.id qianchuan_account_id,q.qc_id advertiser_id,
        {commission} commission_rate
        FROM publish_queue p JOIN accounts a ON a.id=p.account_id
        JOIN account_qianchuan aq ON aq.account_row_id=p.account_id
        JOIN qianchuan_accounts q ON q.id=aq.qianchuan_row_id
        {commission_join}
        WHERE {' AND '.join(filters)}
        AND p.id=(SELECT MAX(p2.id) FROM publish_queue p2
          WHERE p2.account_id=p.account_id AND p2.product_id=p.product_id
          AND p2.platform_status='published')
        ORDER BY p.id DESC LIMIT ?"""
    rows = db.execute(query, (*params, page_size)).fetchall()
    result: list[dict[str, Any]] = []
    review_by_account: dict[int, bool] = {}
    account_settings: dict[int, dict[str, Any]] = {}
    for row in rows:
        account = int(row["account_id"])
        qc_id = int(row["qianchuan_account_id"])
        product_id = str(row["product_id"])
        queue_id = int(row["publish_queue_id"])
        advertiser = str(row["advertiser_id"] or "")
        principal_id = int(row["principal_account_id"] or 0)
        if qc_id not in account_settings:
            account_settings[qc_id] = _settings(db, qc_id)
        settings = account_settings[qc_id]
        fresh = _parameters(settings, _rate(row["commission_rate"]))
        existing = db.execute("""SELECT * FROM qianchuan_plan_jobs
            WHERE account_id=? AND qianchuan_account_id=? AND product_id=?""",
            (account, qc_id, product_id)).fetchone()
        params = _job_parameters(existing, settings) if existing and not _untouched_legacy_plan(existing) else fresh
        source = params["video_source"]
        uses_uploads = source in UPLOAD_SOURCES
        ids, material_reason, review_progress = plan_materials(db, account, qc_id, product_id, params)
        duplicate_ids = duplicate_material_ids(db, account, qc_id, product_id) if uses_uploads else []
        date_issue = _date_issue(params, datetime.now(SCHEDULE_TZ).date())
        if qc_id not in review_by_account:
            review_by_account[qc_id] = account_needs_review(db, qc_id)
        reason = ""
        target_ready = False
        if not principal_id or not db.execute(
            "SELECT 1 FROM qianchuan_principal_accounts WHERE id=?", (principal_id,)
        ).fetchone():
            reason = "请先为百应账号绑定主体千川登录账号"
        elif not re.fullmatch(r"\d{8,20}", advertiser):
            reason = "所选千川档案的广告主 ID 未填写或格式无效（需 8–20 位数字）；请核对账号管理中的千川账户档案并刷新。"
        else:
            try:
                principal_id, advertiser = _account_target_snapshot(db, account, qc_id, advertiser)
                target_ready = True
            except ValueError as error:
                reason = str(error)
        platform_existing_plan = target_ready and skips_existing_product_plan(
            db, account, principal_id, advertiser, product_id,
        )
        if not reason:
            if platform_existing_plan:
                reason = EXISTING_PRODUCT_PLAN_SKIP
            elif review_by_account[qc_id]:
                reason = "同一千川账户存在计划提交结果待核查，请先核对远端结果"
            elif date_issue:
                reason = date_issue
            elif duplicate_ids:
                reason = "远端素材 ID 重复，暂不可建计划：" + ",".join(duplicate_ids[:5])
            elif source == "my_video" and not str(row["title"] or "").strip():
                reason = "抖音已发布作品缺少可核对标题，无法在计划页选择我的视频"
            elif uses_uploads and not ids:
                reason = material_reason or "该商品在目标千川账户没有可用的已上传素材"
            elif params["delivery_mode"] == COST_MODE and not params["roi_target"]:
                reason = "该账号该商品佣金率缺失或无效，暂不能计算 ROI"
            elif int(params["daily_budget_yuan"]) < 50:
                reason = "请先在本页设置至少 50 元的计划日预算"
        if not reason and existing and uses_uploads:
            reason = material_wait_reason(existing, ids)
        preflight_ready = not reason
        existing_runnable = bool(preflight_ready and existing and
            str(existing["status"] or "") == "ready" and
            not int(existing["submit_attempted"] or 0) and
            not str(existing["remote_plan_id"] or "") and
            str(existing["schedule_state"] or "") in {"", "cancelled"})
        if existing and not reason and not _untouched_legacy_plan(existing):
            reason = f"已有计划任务 #{int(existing['id'])}（{existing['status']}），请在计划列表继续处理"
        result.append({
            "publishQueueId": queue_id, "accountId": account,
            "qianchuanAccountId": qc_id, "principalAccountId": principal_id, "advertiserId": advertiser,
            "productId": product_id, "productName": str(row["product_name"] or ""),
            "publishedVideoTitle": str(row["title"] or ""),
            "dailyBudgetYuan": int(params["daily_budget_yuan"]),
            "commissionRate": params["commission_rate"], "roiTarget": params["roi_target"],
            "deliveryMode": params["delivery_mode"], "dateIssue": date_issue,
            "videoSource": source, "materialCount": len(ids), "remoteMaterialIds": ids,
            "materialReviewProgress": review_progress,
            "existingPlanId": int(existing["id"]) if existing else 0,
            "existingPlanStatus": str(existing["status"]) if existing else "",
            "platformExistingPlan": platform_existing_plan,
            "existingPlanRunnable": existing_runnable,
            "planReviewRequired": review_by_account[qc_id],
            "scheduleState": str(existing["schedule_state"]) if existing else "",
            "scheduledAt": str(existing["scheduled_at"]) if existing else "",
            "canSchedule": (not platform_existing_plan and queue_id not in {38, 39, 42} and
                            (not existing or (str(existing["status"] or "") in {"ready", "blocked"}
                                               and not int(existing["submit_attempted"] or 0)
                                               and not str(existing["remote_plan_id"] or "")
                                               and str(existing["schedule_state"] or "") not in {"scheduled", "confirm_required"}))
                            and target_ready and principal_id > 0 and bool(re.fullmatch(r"\d{8,20}", advertiser))
                            and (fresh["delivery_mode"] != COST_MODE or fresh["roi_target"] > 0)
                            and int(fresh["daily_budget_yuan"]) >= 50),
            "canCreate": not reason, "reason": reason,
        })
    next_cursor = int(rows[-1]["publish_queue_id"]) if len(rows) == page_size else 0
    return {"ok": True, "rows": result, "nextBeforePublishQueueId": next_cursor}


def create_manual_plan(db: sqlite3.Connection, publish_queue_id: int,
                       qianchuan_account_id: int) -> dict[str, Any]:
    """由千川计划工作区显式创建本地待发布任务；不触发平台提交。"""
    commission_column, commission_join = _commission_sql(db)
    row = db.execute(f"""SELECT p.id publish_queue_id,p.account_id,p.product_id,p.product_name,p.title,
        a.qianchuan_principal_id,
        q.id qianchuan_account_id,q.qc_id advertiser_id,{commission_column} commission_rate
        FROM publish_queue p JOIN accounts a ON a.id=p.account_id
        JOIN account_qianchuan aq ON aq.account_row_id=p.account_id
        JOIN qianchuan_accounts q ON q.id=aq.qianchuan_row_id
        {commission_join}
        WHERE p.id=? AND q.id=? AND p.platform_status='published' AND a.status='active'
        AND p.product_id<>''""", (publish_queue_id, qianchuan_account_id)).fetchone()
    if not row:
        raise ValueError("所选作品未确认发布、账号已停用，或该抖音账号没有绑定目标千川账户")
    account_id = int(row["account_id"])
    qc_id = int(row["qianchuan_account_id"])
    product_id = str(row["product_id"])
    advertiser = str(row["advertiser_id"] or "")
    principal_id, advertiser = _account_target_snapshot(db, account_id, qc_id, advertiser)
    if skips_existing_product_plan(db, account_id, principal_id, advertiser, product_id):
        raise ValueError(EXISTING_PRODUCT_PLAN_SKIP)
    settings = _settings(db, qc_id)
    params = _parameters(settings, _rate(row["commission_rate"]))
    source, roi_target = params["video_source"], params["roi_target"]
    commission_rate = params["commission_rate"]
    if params["delivery_mode"] == COST_MODE and not roi_target:
        raise ValueError("该账号该商品佣金率缺失或无效，请先同步百应商品数据")
    issue = _date_issue(params, datetime.now(SCHEDULE_TZ).date())
    if issue:
        raise ValueError(issue)
    snapshot_json = json.dumps(params, ensure_ascii=False)
    if int(settings["daily_budget_yuan"] or 0) < 50:
        raise ValueError("请先在千川计划工作区设置日预算，至少 50 元")
    if not re.fullmatch(r"\d{8,20}", advertiser):
        raise ValueError("目标千川档案的广告主 ID 未填写或格式无效（需 8–20 位数字）；请核对账号管理中的千川账户档案")
    duplicate_ids = (duplicate_material_ids(db, account_id, qc_id, product_id)
                     if source in UPLOAD_SOURCES else [])
    if duplicate_ids:
        raise ValueError("目标千川账户内发现重复远端素材 ID，暂不可建计划：" + ",".join(duplicate_ids[:5]))
    material_ids, material_reason, _ = plan_materials(db, account_id, qc_id, product_id, params)
    if source in UPLOAD_SOURCES and not material_ids:
        raise ValueError(material_reason or "该商品在目标千川账户没有可用的已上传素材")
    if source == "my_video" and not str(row["title"] or "").strip():
        raise ValueError("抖音已发布作品缺少可核对标题，无法在计划页选择我的视频")
    if account_needs_review(db, qc_id):
        raise ValueError("同一千川账户存在计划提交结果待核查，请先核对远端结果")
    existing = db.execute("""SELECT id,status,submit_attempted,remote_plan_id,schedule_state FROM qianchuan_plan_jobs
        WHERE account_id=? AND qianchuan_account_id=? AND product_id=?""",
        (account_id, qc_id, product_id)).fetchone()
    if _untouched_legacy_plan(existing):
        with db:
            job_id = int(existing["id"])
            updated = db.execute("""UPDATE qianchuan_plan_jobs SET status='ready',creation_source='manual',
                publish_queue_id=?,principal_account_id=?,advertiser_id=?,product_name=?,published_video_title=?,daily_budget_yuan=?,
                commission_rate=?,roi_target=?,strategy_snapshot_json=?,material_ids_json=?,reason='',updated_at=?
                WHERE id=? AND status='waiting_selection' AND submit_attempted=0 AND remote_plan_id=''
                AND schedule_state IN ('','cancelled')""",
                (publish_queue_id, principal_id, advertiser, row["product_name"], row["title"], int(settings["daily_budget_yuan"]),
                 commission_rate, roi_target, snapshot_json, json.dumps(material_ids), now_text(), job_id))
            if updated.rowcount != 1:
                raise ValueError("历史草稿状态已改变，请刷新后继续")
            record_event(db, job_id, "PLAN_DRAFT_RESUMED", "draft", "ready",
                         "已接续旧待办草稿，尚未触发千川提交")
        return {"ok": True, "job": _row(db.execute("SELECT * FROM qianchuan_plan_jobs WHERE id=?", (job_id,)).fetchone())}
    if existing:
        raise ValueError(f"该商品已有计划任务 #{int(existing['id'])}（{existing['status']}），请在计划列表继续处理")
    name = f"{date.today().isoformat()}_商品全域投放_{product_id}"[:50]
    with db:
        cursor = db.execute("""INSERT INTO qianchuan_plan_jobs
            (publish_queue_id,account_id,qianchuan_account_id,principal_account_id,advertiser_id,product_id,
             product_name,published_video_title,plan_name,creation_source,daily_budget_yuan,commission_rate,
             roi_target,strategy_snapshot_json,material_ids_json,status,reason,created_at,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'ready','',?,?)""",
            (publish_queue_id, account_id, qc_id, principal_id, advertiser, product_id,
             row["product_name"], row["title"], name, "manual", int(settings["daily_budget_yuan"]), commission_rate,
             roi_target, snapshot_json, json.dumps(material_ids), now_text(), now_text()))
        if cursor.rowcount != 1:
            raise ValueError("计划任务未能创建，请刷新列表后核对")
        record_event(db, int(cursor.lastrowid), "PLAN_DRAFT_CREATED", "draft", "ready",
                     "已生成本地待发布计划，尚未触发千川提交",
                      f"来源=manual; 商品 ID={product_id}; 素材上传结果=已确认 {len(material_ids)} 条; "
                      f"远端素材 ID={','.join(material_ids)}; 日预算={int(settings['daily_budget_yuan'])}; "
                      f"配置={snapshot_json}")
    return {"ok": True, "job": _row(db.execute(
        "SELECT * FROM qianchuan_plan_jobs WHERE id=?", (cursor.lastrowid,)).fetchone())}


def usable_material_ids(db: sqlite3.Connection, account_id: int, qc_id: int, product_id: str) -> list[str]:
    try:
        principal, advertiser = _account_target_snapshot(db, account_id, qc_id)
    except ValueError:
        return []
    rows = db.execute("""SELECT remote_material_id, material_evaluation, review_status
        FROM qianchuan_upload_jobs WHERE account_id=? AND qianchuan_account_id=?
        AND product_id=? AND principal_account_id=? AND advertiser_id=?
        AND status='succeeded' AND remote_material_id<>'' ORDER BY id""",
        (account_id, qc_id, product_id, principal, advertiser)).fetchall()
    seen: set[str] = set()
    result: list[str] = []
    for row in rows:
        material_id = str(row["remote_material_id"])
        if not re.fullmatch(r"\d{8,20}", material_id) or material_id in seen:
            continue
        if "搬运" in str(row["material_evaluation"] or "") or re.search("不通过|拒绝|违规", str(row["review_status"] or "")):
            continue
        seen.add(material_id)
        result.append(material_id)
    return result


def duplicate_material_ids(db: sqlite3.Connection, account_id: int, qc_id: int,
                           product_id: str) -> list[str]:
    """在目标千川主体和广告主范围内发现远端素材 ID 的重复登记。"""
    try:
        principal, advertiser = _account_target_snapshot(db, account_id, qc_id)
    except ValueError:
        return []
    rows = db.execute("""SELECT DISTINCT remote_material_id FROM qianchuan_upload_jobs
        WHERE account_id=? AND qianchuan_account_id=? AND product_id=?
        AND principal_account_id=? AND advertiser_id=?
        AND status='succeeded' AND remote_material_id<>''""",
        (account_id, qc_id, product_id, principal, advertiser)).fetchall()
    material_ids = sorted({str(row["remote_material_id"]) for row in rows
                           if re.fullmatch(r"\d{8,20}", str(row["remote_material_id"]))})
    if not material_ids:
        return []
    placeholders = ",".join("?" for _ in material_ids)
    duplicates = db.execute(f"""SELECT remote_material_id FROM qianchuan_upload_jobs
        WHERE qianchuan_account_id=? AND principal_account_id=? AND advertiser_id=? AND status='succeeded'
        AND remote_material_id IN ({placeholders})
        GROUP BY remote_material_id HAVING COUNT(*)>1""",
        [qc_id, principal, advertiser, *material_ids]).fetchall()
    return sorted(str(row["remote_material_id"]) for row in duplicates)


def supplement_due_at(latest_upload_at: str) -> str:
    return (datetime.fromisoformat(latest_upload_at) + timedelta(hours=24)).isoformat(timespec="seconds")


def _supplement_progress(db: sqlite3.Connection, plan: sqlite3.Row, session_started_at: str = "",
                         *, active_id: int = 0) -> dict[str, Any]:
    """同一结果用于排程、提交前复核和计划列表。"""
    tasks = db.execute("""SELECT id,remote_material_id,status,scheduled_at,reason,screenshot_path
        FROM qianchuan_plan_supplements WHERE plan_job_id=? ORDER BY id DESC""", (plan["id"],)).fetchall()
    try:
        saved_materials = json.loads(plan["applied_material_ids_json"] or "[]")
        strategy = json.loads(plan["strategy_snapshot_json"] or "{}")
    except (ValueError, TypeError):
        saved_materials, strategy = None, None
    applied = {value for value in saved_materials if isinstance(value, str) and re.fullmatch(r"\d{8,20}", value)
               } if isinstance(saved_materials, list) else set()
    remaining = max(0, SUPPLEMENT_TARGET - len(applied))
    progress = {"target": SUPPLEMENT_TARGET, "confirmed": len(applied), "remaining": remaining,
                "latestUploadAt": "", "eligibleAt": "", "nextAt": "", "state": "", "reason": "",
                "baselinePending": False, "uploadedCount": 0, "pendingUploadCount": 0, "eligibleCount": 0,
                "tasks": [dict(task) for task in tasks[:30]], "eligible": {}}

    def state(value: str, reason: str) -> dict[str, Any]:
        return {**progress, "state": value, "reason": reason}

    if not isinstance(strategy, dict) or not isinstance(saved_materials, list) or len(applied) != len(saved_materials):
        return state("blocked", "原计划设置或素材回读记录无法核对")
    params = {"video_source": "both", **strategy}
    if params["video_source"] == SMART_SOURCE:
        return state("not_applicable", "仅智能优选计划没有自选素材追加")
    account_id, qc_id = int(plan["account_id"]), int(plan["qianchuan_account_id"])
    product_id, advertiser_id = str(plan["product_id"]), str(plan["advertiser_id"])
    if not re.fullmatch(r"\d{8,20}", str(plan["remote_plan_id"] or "")):
        return state("blocked", "缺少可核对的原计划 ID")
    progress["baselinePending"] = not applied or (
        remaining > 0 and params["video_source"] in {"my_video", "both"} and not db.execute(
            """SELECT 1 FROM qianchuan_plan_events WHERE plan_job_id=? AND event_type=?
               LIMIT 1""", (plan["id"], "SUPPLEMENT_BASELINE_VERIFIED")
        ).fetchone()
    )
    if any(task["status"] == "needs_review" for task in tasks):
        return state("needs_review", "此前追加保存结果待核查")
    if any(task["status"] == "appending" and task["id"] != active_id for task in tasks):
        return state("appending", "正在原计划编辑页追加并回读")
    if receipt_conflicts(db, int(plan["id"]), str(plan["remote_plan_id"])):
        return state("blocked", "远端计划 ID 对应多个本地计划")
    if not remaining:
        return state("complete", "原计划已达到素材目标")
    if plan["publish_queue_id"] in {38, 39} or not db.execute("""SELECT 1 FROM publish_queue WHERE id=? AND account_id=?
        AND product_id=? AND platform_status='published'""",
        (plan["publish_queue_id"], account_id, product_id)).fetchone():
        return state("blocked", "抖音发布回执或商品归属需核对")
    try:
        principal_id, advertiser_id = _validate_plan_target_snapshot(db, plan)
        if _account_target_snapshot(db, account_id, qc_id, advertiser_id) != (principal_id, advertiser_id):
            return state("blocked", "主体登录身份已变化，需核对原计划")
        settings = _settings(db, qc_id)
    except ValueError as error:
        return state("blocked", str(error))
    uploads = db.execute("""SELECT status,remote_material_id,completed_at FROM qianchuan_upload_jobs
        WHERE account_id=? AND qianchuan_account_id=? AND principal_account_id=? AND advertiser_id=?
        AND product_id=?""", (account_id, qc_id, principal_id, advertiser_id, product_id)).fetchall()
    successful = {str(row["remote_material_id"]): str(row["completed_at"] or "") for row in uploads
                  if row["status"] == "succeeded" and re.fullmatch(r"\d{8,20}", str(row["remote_material_id"] or ""))}
    progress["uploadedCount"] = len(successful)
    progress["pendingUploadCount"] = sum(row["status"] in {"queued", "uploading", "needs_review"} for row in uploads)
    if not settings["supplement_enabled"]:
        return state("disabled", "已关闭自动补料")
    if duplicate_material_ids(db, account_id, qc_id, product_id):
        return state("blocked", "远端素材 ID 存在重复登记，需核对归属")
    try:
        upload_times = [datetime.fromisoformat(value) for value in successful.values() if value]
        finished_at = max((value.astimezone().replace(tzinfo=None) if value.tzinfo else value
                           for value in upload_times), default=None)
    except ValueError:
        return state("blocked", "最近一次成功上传时间无法核对")
    if finished_at is None:
        return state("waiting_material", "等待带成功时间的千川上传回执")
    progress["latestUploadAt"] = finished_at.isoformat(timespec="seconds")
    earliest = supplement_due_at(progress["latestUploadAt"])
    progress["eligibleAt"] = earliest
    candidates, review_reason, _ = plan_materials(db, account_id, qc_id, product_id, params, require_collection=False)
    by_material = {str(task["remote_material_id"]): task for task in tasks}
    eligible = {}
    for material_id in candidates:
        if material_id in applied or not successful.get(material_id):
            continue
        task = by_material.get(material_id)
        if task and (task["status"] not in {"scheduled", "waiting_slot"} and
                     not (task["status"] == "appending" and task["id"] == active_id)):
            continue
        if task and session_started_at and task["scheduled_at"] <= session_started_at:
            # 已经过期的旧任务保持原排期，避免重启复活旧任务。
            continue
        eligible[material_id] = max(earliest, str(task["scheduled_at"]) if task and task["reason"]
                                    and task["status"] in {"scheduled", "appending"} else "")
    progress["eligibleCount"] = len(eligible)
    progress["eligible"] = dict(sorted(eligible.items(), key=lambda item: item[1])[:remaining])
    if eligible:
        progress["nextAt"] = min(progress["eligible"].values())
        if session_started_at and progress["nextAt"] <= session_started_at:
            return state("held", "到期时间早于本次启动，旧任务保留待核查")
        now = now_text()
        if earliest > now:
            return state("scheduled", "等待最近一次成功上传满 24 小时")
        if progress["nextAt"] > now:
            return state("scheduled", "等待素材重新检查")
        return state("ready", "已到期，等待千川工作台执行")
    if any(task["status"] == "scheduled" for task in tasks):
        if any(session_started_at and task["scheduled_at"] <= session_started_at for task in tasks
               if task["status"] == "scheduled"):
            return state("held", "到期时间早于本次启动，旧任务保留待核查")
    if progress["pendingUploadCount"]:
        return state("waiting_material", "存在排期、上传中或待核查的素材")
    material_columns = {row["name"] for row in db.execute("PRAGMA table_info(post_publish_material_runs)")}
    if {"qianchuan_account_id", "principal_account_id", "advertiser_id"} <= material_columns:
        download = db.execute("""SELECT reason FROM post_publish_material_runs WHERE publish_queue_id=?
            AND account_id=? AND qianchuan_account_id=? AND principal_account_id=? AND advertiser_id=? AND product_id=?
            AND status IN ('needs_fill','candidate_exhausted','failed_query','failed_download','blocked_binding')""",
            (plan["publish_queue_id"], account_id, qc_id, principal_id, advertiser_id, product_id)).fetchone()
        if download and download["reason"]:
            return state("waiting_material", str(download["reason"]))
    return state("waiting_material", review_reason or "暂无可追加的同商品合格素材")


def sync_supplements(db: sqlite3.Connection, session_started_at: str = "") -> dict[str, Any]:
    created = 0
    db.commit()
    db.execute("BEGIN IMMEDIATE")
    with db:
        plans = db.execute("""SELECT p.* FROM qianchuan_plan_jobs p
            JOIN accounts a ON a.id=p.account_id
            JOIN qianchuan_plan_settings cfg ON cfg.qianchuan_account_id=p.qianchuan_account_id
            WHERE p.status='published' AND cfg.supplement_enabled=1
            AND p.remote_plan_id<>'' AND a.status='active' ORDER BY p.id""").fetchall()
        for plan in plans:
            progress = _supplement_progress(db, plan, session_started_at)
            if progress["state"] in {"scheduled", "ready"}:
                eligible = progress["eligible"]
            elif progress["state"] in {"complete", "waiting_material"}:
                eligible = {}
            else:
                continue
            old_rows = db.execute("""SELECT id,remote_material_id,scheduled_at
                FROM qianchuan_plan_supplements WHERE plan_job_id=? AND status='scheduled'""", (plan["id"],)).fetchall()
            timestamp = now_text()
            for task in old_rows:
                if task["scheduled_at"] > session_started_at and task["remote_material_id"] not in eligible:
                    db.execute("""UPDATE qianchuan_plan_supplements SET status='waiting_slot',updated_at=?
                        WHERE id=?""", (timestamp, task["id"]))
            for material_id, due in eligible.items():
                if due <= session_started_at:
                    continue
                cursor = db.execute("""INSERT OR IGNORE INTO qianchuan_plan_supplements
                    (plan_job_id,remote_material_id,scheduled_at,created_at,updated_at)
                    VALUES (?,?,?,?,?)""", (plan["id"], material_id, due, timestamp, timestamp))
                created += int(cursor.rowcount > 0)
                db.execute("""UPDATE qianchuan_plan_supplements SET status='scheduled',scheduled_at=?,updated_at=?
                    WHERE plan_job_id=? AND remote_material_id=? AND status IN ('scheduled','waiting_slot')
                    AND (status<>'scheduled' OR scheduled_at<>?)""",
                    (due, timestamp, plan["id"], material_id, due))
    return {"ok": True, "created": created}


def check_supplement(db: sqlite3.Connection, supplement_id: int, session_started_at: str = "",
                     *, appending: bool = False) -> dict[str, Any]:
    job = db.execute("""SELECT s.*,p.account_id,p.qianchuan_account_id,p.principal_account_id,p.advertiser_id,
        p.product_id,p.plan_name,p.remote_plan_id FROM qianchuan_plan_supplements s
        JOIN qianchuan_plan_jobs p ON p.id=s.plan_job_id WHERE s.id=?""", (supplement_id,)).fetchone()
    now = now_text()
    expected_status = "appending" if appending else "scheduled"
    if not job or job["status"] != expected_status or job["scheduled_at"] > now:
        raise ValueError("追加任务未到期或状态已改变")
    parent = db.execute("SELECT * FROM qianchuan_plan_jobs WHERE id=?", (job["plan_job_id"],)).fetchone()
    if not parent or parent["status"] != "published":
        raise ValueError("原千川计划尚未确认发布")
    progress = _supplement_progress(db, parent, session_started_at, active_id=supplement_id if appending else 0)
    due = progress["eligible"].get(job["remote_material_id"])
    if progress["state"] != "ready" or not due or due > now or due <= session_started_at:
        raise ValueError(progress["reason"] or "追加等待素材或重新排期")
    return {**dict(job), "baseline_pending": progress["baselinePending"]}


def claim_supplement(db: sqlite3.Connection, supplement_id: int, session_started_at: str = "") -> dict[str, Any]:
    db.commit()
    db.execute("BEGIN IMMEDIATE")
    try:
        job = check_supplement(db, supplement_id, session_started_at)
        db.execute("UPDATE qianchuan_plan_supplements SET status='appending',updated_at=? WHERE id=?",
                   (now_text(), supplement_id))
        record_event(db, int(job["plan_job_id"]), "SUPPLEMENT_SUBMIT_STARTED", "supplement", "appending",
                     f"开始向原计划追加素材 {job['remote_material_id']}",
                     f"追加任务 #{supplement_id}; 素材 ID={job['remote_material_id']}",
                     str(job["remote_plan_id"] or ""), supplement_id=supplement_id)
        db.commit()
        return {"ok": True, "job": dict(job)}
    except Exception:
        db.rollback()
        raise


def finish_supplement(db: sqlite3.Connection, supplement_id: int, status: str,
                      submitted: bool, reason: str = "", screenshot: str = "",
                      observed_ids: list[str] | None = None, observed_plan_id: str = "") -> dict[str, Any]:
    receipt_states = {"applied", "already_present", "target_met", "baseline_verified"}
    retry_states = {"waiting", "deferred", "baseline_verified"}
    if status not in receipt_states | retry_states | {"needs_review", "blocked"}:
        raise ValueError("追加任务终态无效")
    if submitted and status not in {"applied", "needs_review"}:
        raise ValueError("已提交的追加任务须核查远端结果")
    with db:
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        row = db.execute("""SELECT s.*,p.status AS plan_status,p.remote_plan_id,p.applied_material_ids_json
            FROM qianchuan_plan_supplements s JOIN qianchuan_plan_jobs p ON p.id=s.plan_job_id
            WHERE s.id=?""", (supplement_id,)).fetchone()
        if not row or row["status"] != "appending":
            raise ValueError("追加任务状态已改变，禁止覆盖")
        if status in receipt_states:
            applied = json.loads(row["applied_material_ids_json"] or "[]")
            valid_receipt = (
                row["plan_status"] == "published" and re.fullmatch(r"\d{8,20}", observed_plan_id)
                and observed_plan_id == row["remote_plan_id"]
                and not receipt_conflicts(db, int(row["plan_job_id"]), observed_plan_id)
                and isinstance(observed_ids, list) and observed_ids
                and all(isinstance(value, str) and re.fullmatch(r"\d{8,20}", value) for value in observed_ids)
                and len(observed_ids) == len(set(observed_ids)) and set(applied).issubset(observed_ids)
            )
            if status == "applied":
                valid_receipt = (valid_receipt and submitted and row["remote_material_id"] not in applied
                                 and row["remote_material_id"] in observed_ids and len(observed_ids) <= SUPPLEMENT_TARGET)
            elif status == "already_present":
                valid_receipt = valid_receipt and row["remote_material_id"] in observed_ids
            elif status == "target_met":
                valid_receipt = valid_receipt and len(observed_ids) >= SUPPLEMENT_TARGET
            if not valid_receipt:
                status, reason = "needs_review", "原计划素材回执缺失或无法核对，保留上次已确认的素材数量"
        elif observed_ids is not None:
            raise ValueError("该追加状态不能记录素材回执")
        timestamp = now_text()
        due = supplement_due_at(timestamp) if status == "waiting" else row["scheduled_at"]
        updated = db.execute("""UPDATE qianchuan_plan_supplements SET status=?,submit_attempted=?,reason=?,
            screenshot_path=?,scheduled_at=?,updated_at=? WHERE id=? AND status='appending'""",
            ("scheduled" if status in retry_states else status, int(submitted), reason[:2000],
             screenshot, due, timestamp, supplement_id))
        if updated.rowcount != 1:
            raise ValueError("追加任务状态已改变，禁止覆盖")
        if status in receipt_states:
            db.execute("UPDATE qianchuan_plan_jobs SET applied_material_ids_json=?,updated_at=? WHERE id=?",
                       (json.dumps(observed_ids), timestamp, row["plan_job_id"]))
        event_type, message = {
            "applied": ("SUPPLEMENT_APPLIED", "追加素材已确认写入原千川计划"),
            "already_present": ("SUPPLEMENT_ALREADY_PRESENT", "平台已存在该素材，未重复追加"),
            "target_met": ("SUPPLEMENT_TARGET_MET", "平台回读已达到原计划素材目标"),
            "baseline_verified": ("SUPPLEMENT_BASELINE_VERIFIED", "已只读核对原计划当前素材数量"),
            "deferred": ("SUPPLEMENT_DEFERRED", "追加条件变化，暂未保存原计划"),
            "waiting": ("SUPPLEMENT_WAITING", "追加暂未执行，已重新排队等待下一次处理"),
            "needs_review": ("SUPPLEMENT_SUBMISSION_UNCERTAIN", "原计划追加结果待核查"),
            "blocked": ("SUPPLEMENT_BLOCKED", "追加在保存前停止"),
        }[status]
        record_event(db, int(row["plan_job_id"]), event_type, "supplement", status,
                     message, reason or message, str(row["remote_plan_id"] or ""),
                     screenshot_path=screenshot, supplement_id=supplement_id)
    return {"ok": True, "job": _row(db.execute(
        "SELECT * FROM qianchuan_plan_supplements WHERE id=?", (supplement_id,)).fetchone())}


def automatic_material_jobs(db: sqlite3.Connection) -> dict[str, Any]:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='post_publish_material_runs'").fetchone():
        return {"ok": True, "rows": []}
    skip_condition = existing_product_plan_skip_condition(db, "j")
    rows = db.execute(f"""SELECT j.id,j.account_id,j.qianchuan_account_id,j.product_id,j.principal_account_id,j.advertiser_id,
        p.id plan_id,p.status plan_status,p.reason,p.material_ids_json,p.strategy_snapshot_json
        FROM qianchuan_upload_jobs j
        JOIN accounts a ON a.id=j.account_id AND a.status='active'
        JOIN account_qianchuan aq ON aq.account_row_id=j.account_id AND aq.qianchuan_row_id=j.qianchuan_account_id
        JOIN qianchuan_accounts q ON q.id=aq.qianchuan_row_id
        JOIN qianchuan_plan_settings s ON s.qianchuan_account_id=q.id
        LEFT JOIN qianchuan_plan_jobs p ON p.account_id=j.account_id
          AND p.qianchuan_account_id=q.id AND p.product_id=j.product_id
        WHERE j.status='queued' AND j.scheduled_date<=?
        AND j.principal_account_id=a.qianchuan_principal_id AND j.advertiser_id=q.qc_id
        AND NOT (j.submit_attempted=0 AND j.remote_material_id='' AND {skip_condition})
        AND (j.next_retry_at IS NULL OR j.next_retry_at<=?)
        AND ((s.enabled=1 AND s.video_source IN ('uploaded','both') AND s.daily_budget_yuan>=50)
          OR (p.status='published' AND p.remote_plan_id<>'' AND s.supplement_enabled=1))
        AND (p.id IS NULL OR p.schedule_state IN ('','cancelled','completed'))
        AND EXISTS (SELECT 1 FROM post_publish_material_settings WHERE id=1 AND enabled=1)
        AND EXISTS (SELECT 1 FROM post_publish_material_runs r JOIN publish_queue pq ON pq.id=r.publish_queue_id
            WHERE r.account_id=j.account_id AND r.product_id=j.product_id AND pq.platform_status='published'
            AND ((s.activated_at<>'' AND pq.published_at>s.activated_at)
                OR (p.status='published' AND p.remote_plan_id<>'')))
        ORDER BY j.account_id,j.id""", (date.today().isoformat(), now_text())).fetchall()
    result: dict[int, dict[str, Any]] = {}
    for row in rows:
        snapshot = json.loads(row["strategy_snapshot_json"] or "{}")
        if snapshot.get("video_source") == SMART_SOURCE:
            continue
        if row["plan_status"] == "published" and row["plan_id"]:
            current = db.execute("SELECT * FROM qianchuan_plan_jobs WHERE id=?", (row["plan_id"],)).fetchone()
            progress = _supplement_progress(db, current)
            if progress["state"] in {"complete", "blocked", "needs_review", "appending", "disabled", "not_applicable"}:
                continue
        qc_id, account = int(row["qianchuan_account_id"]), int(row["account_id"])
        if qc_id in result:
            continue
        if row["plan_status"] == "ready" and row["plan_id"]:
            params = snapshot or _settings(db, qc_id)
            product = str(row["product_id"])
            ids = (plan_materials(db, account, qc_id, product, params)[0] if params.get("review_before_publish")
                   else usable_material_ids(db, account, qc_id, product))
            if ids and not material_wait_reason(row, ids):
                continue
        result[qc_id] = dict(row)
    return {"ok": True, "rows": list(result.values())}


def sync(db: sqlite3.Connection) -> dict[str, Any]:
    """仅为已发布作品、已配置预算且有可识别素材的商品生成一个任务。"""
    commission_column, commission_join = _commission_sql(db)
    candidates = db.execute(f"""SELECT p.id publish_queue_id,p.account_id,p.product_id,
        p.product_name,p.title,a.qianchuan_principal_id principal_account_id,
        q.id qianchuan_account_id,q.qc_id advertiser_id,
        {commission_column} commission_rate FROM publish_queue p
        JOIN accounts a ON a.id=p.account_id
        JOIN account_qianchuan aq ON aq.account_row_id=p.account_id
        JOIN qianchuan_accounts q ON q.id=aq.qianchuan_row_id
        JOIN qianchuan_plan_settings s ON s.qianchuan_account_id=q.id
        {commission_join}
        LEFT JOIN qianchuan_plan_jobs existing ON existing.account_id=p.account_id
        AND existing.qianchuan_account_id=q.id AND existing.product_id=p.product_id
        WHERE p.platform_status='published' AND a.status='active' AND s.enabled=1 AND s.daily_budget_yuan>=50
        AND s.activated_at<>'' AND p.published_at>s.activated_at
        AND p.product_id<>'' AND (existing.id IS NULL OR
            (existing.status IN ('ready','blocked') AND existing.submit_attempted=0 AND existing.creation_source='auto'
             AND existing.schedule_snapshot_json='{{}}'))
        ORDER BY p.id""").fetchall()
    created = 0
    account_settings: dict[int, dict[str, Any]] = {}
    for row in candidates:
        account_id, qc_id, product_id = int(row["account_id"]), int(row["qianchuan_account_id"]), str(row["product_id"])
        advertiser_id = str(row["advertiser_id"] or "")
        principal_id = int(row["principal_account_id"] or 0)
        target_error = ""
        try:
            principal_id, advertiser_id = _account_target_snapshot(db, account_id, qc_id, advertiser_id)
        except ValueError as error:
            target_error = str(error)
        if not target_error and skips_existing_product_plan(db, account_id, principal_id, advertiser_id, product_id):
            continue
        if qc_id not in account_settings:
            account_settings[qc_id] = _settings(db, qc_id)
        settings = account_settings[qc_id]
        params = _parameters(settings, _rate(row["commission_rate"]))
        source, roi_target = params["video_source"], params["roi_target"]
        commission_rate = params["commission_rate"]
        snapshot = json.dumps(params, ensure_ascii=False)
        if source in UPLOAD_SOURCES and duplicate_material_ids(db, account_id, qc_id, product_id):
            with db:
                db.execute("""UPDATE qianchuan_plan_jobs SET status='blocked',
                    reason='目标千川账户内发现重复远端素材 ID，请先核对素材归属',updated_at=?
                    WHERE account_id=? AND qianchuan_account_id=? AND product_id=?
                    AND status IN ('ready','blocked') AND creation_source='auto'
                    AND submit_attempted=0 AND schedule_snapshot_json='{}'""",
                    (now_text(), account_id, qc_id, product_id))
            continue
        ids, _, _ = plan_materials(db, account_id, qc_id, product_id, params)
        if source in UPLOAD_SOURCES and not ids:
            continue
        if source == "my_video" and not str(row["title"] or "").strip():
            continue
        name = f"{date.today().isoformat()}_商品全域投放_{product_id}"[:50]
        reason = target_error or _date_issue(params, datetime.now(SCHEDULE_TZ).date())
        if not reason and params["delivery_mode"] == COST_MODE and not roi_target:
            reason = "无法计算保本 ROI：百应商品佣金率缺失或无效，请先同步商品数据。"
        status = "blocked" if reason else "ready"
        with db:
            cursor = db.execute("""INSERT OR IGNORE INTO qianchuan_plan_jobs
                (publish_queue_id,account_id,qianchuan_account_id,principal_account_id,advertiser_id,product_id,
                 product_name,published_video_title,plan_name,daily_budget_yuan,commission_rate,roi_target,
                 material_ids_json,strategy_snapshot_json,status,reason,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (row["publish_queue_id"], account_id, qc_id, principal_id or None, advertiser_id, product_id,
                 row["product_name"], row["title"], name, int(params["daily_budget_yuan"]), commission_rate, roi_target,
                 json.dumps(ids), snapshot, status, reason, now_text(), now_text()))
            created += int(cursor.rowcount > 0)
            if cursor.rowcount > 0:
                record_event(db, int(cursor.lastrowid), "PLAN_DRAFT_CREATED", "draft", status,
                             "自动调度已生成千川计划待发布任务",
                              f"来源=auto; 商品 ID={product_id}; 素材上传结果=已确认 {len(ids)} 条; "
                              f"远端素材 ID={','.join(ids)}; 配置={snapshot}")
            if cursor.rowcount == 0:
                previous = db.execute("""SELECT * FROM qianchuan_plan_jobs
                    WHERE account_id=? AND qianchuan_account_id=? AND product_id=?""",
                    (account_id, qc_id, product_id)).fetchone()
                if not previous or _profile(_job_parameters(previous, settings)) != _profile(params):
                    continue
                db.execute("""UPDATE qianchuan_plan_jobs SET daily_budget_yuan=?,commission_rate=?,roi_target=?,
                    strategy_snapshot_json=?,
                    status=CASE WHEN ?<>'' THEN 'blocked'
                        WHEN reason LIKE '无法计算保本 ROI：%' OR reason LIKE '计划投放开始日期%' THEN 'ready' ELSE status END,
                    reason=CASE WHEN ?<>'' THEN ?
                        WHEN reason LIKE '无法计算保本 ROI：%' OR reason LIKE '计划投放开始日期%' THEN '' ELSE reason END,
                    updated_at=? WHERE account_id=? AND qianchuan_account_id=? AND product_id=? AND creation_source='auto'
                    AND status IN ('ready','blocked') AND submit_attempted=0 AND schedule_snapshot_json='{}'
                    AND strategy_snapshot_json=?""",
                    (params["daily_budget_yuan"], commission_rate, roi_target, snapshot, reason, reason, reason,
                     now_text(), account_id, qc_id, product_id, previous["strategy_snapshot_json"]))
    return {"ok": True, "created": created}


def _stored_plan_already_exists(db: sqlite3.Connection, row: sqlite3.Row) -> bool:
    return skips_existing_product_plan(db, int(row["account_id"]), int(row["principal_account_id"] or 0),
                                       str(row["advertiser_id"]), str(row["product_id"]))


def plan_release_wait(db: sqlite3.Connection, row: sqlite3.Row, *, single_product: bool = False) -> str:
    queue_id, account_id, product_id = int(row["publish_queue_id"]), int(row["account_id"]), str(row["product_id"])
    if queue_id in {38, 39} or (queue_id == 42 and row["schedule_state"] == "scheduled"):
        return "该发布队列任务受保护，不能用于当前千川执行"
    if not db.execute(
        "SELECT 1 FROM publish_queue WHERE id=? AND account_id=? AND product_id=? AND platform_status='published'",
        (queue_id, account_id, product_id),
    ).fetchone():
        return "抖音作品未确认发布或商品已变化"
    if single_product and row["schedule_state"] in {"", "cancelled"}:
        return ""
    tables = {item["name"] for item in db.execute(
        "SELECT name FROM sqlite_master WHERE name IN ('selection_run_accounts','selection_run_batches')"
    )}
    owners = db.execute("""SELECT DISTINCT b.batch_id,b.state FROM selection_run_accounts a
        JOIN selection_run_batches b ON b.batch_id=a.batch_id
        JOIN json_each(CASE WHEN json_valid(a.completed_json) THEN a.completed_json ELSE '[]' END) item
        WHERE a.account_id=? AND item.type='object'
        AND CAST(json_extract(CASE WHEN item.type='object' THEN item.value ELSE '{}' END,
            '$.publishQueueTaskId') AS TEXT)=?
        AND CAST(json_extract(CASE WHEN item.type='object' THEN item.value ELSE '{}' END,
            '$.productId') AS TEXT)=?""", (account_id, str(queue_id), product_id)).fetchall() if len(tables) == 2 else []
    if len(owners) != 1:
        detail = "有多个匹配批次" if owners else "缺少可核对的批次归属"
        return f"等待核对所属抖音批次：发布队列 #{queue_id} {detail}，可手动确认单品投放"
    batch = owners[0]
    if batch["state"] == "completed":
        return ""
    label = {"in_progress": "进行中", "needs_retry": "待恢复", "abandoned": "已结束",
             "failed": "失败"}.get(batch["state"], str(batch["state"]))
    return f"等待所属抖音批次完成：{batch['batch_id']}（{label}）"


def claim(db: sqlite3.Connection, job_id: int, expected_daily_budget_yuan: int = 0,
          expected_scheduled_at: str = "", expected_strategy_json: str = "",
          *, single_product: bool = False) -> dict[str, Any]:
    db.commit()
    db.execute("BEGIN IMMEDIATE")
    try:
        row = db.execute("SELECT * FROM qianchuan_plan_jobs WHERE id=?", (job_id,)).fetchone()
        if not row or row["status"] != "ready":
            raise ValueError("计划任务不存在或已执行；不会重复发布")
        if row["submit_attempted"] or row["remote_plan_id"]:
            raise ValueError("该计划已有提交记录，不能再次提交")
        if _stored_plan_already_exists(db, row):
            raise ValueError(EXISTING_PRODUCT_PLAN_SKIP)
        if single_product and (expected_daily_budget_yuan < 50 or not expected_strategy_json):
            raise ValueError("手动单品发布须确认日预算与投放设置")
        wait_reason = plan_release_wait(db, row, single_product=single_product)
        if wait_reason:
            db.rollback()
            saved = defer(db, job_id, wait_reason)
            return {**saved, "waiting": True}
        try:
            principal_id, advertiser = _validate_plan_target_snapshot(db, row)
            if _account_target_snapshot(db, int(row["account_id"]), int(row["qianchuan_account_id"]), advertiser) != (principal_id, advertiser):
                raise ValueError("当前账号绑定主体已变化，请刷新后重新确认")
        except ValueError as error:
            reason = str(error)
            db.execute("UPDATE qianchuan_plan_jobs SET status='blocked',reason=?,updated_at=? WHERE id=?",
                       (reason, now_text(), job_id))
            record_event(db, job_id, "PLAN_TARGET_SNAPSHOT_BLOCKED", "target_snapshot", "blocked", reason)
            db.commit()
            return {"ok": True, "blocked": True,
                    "job": _row(db.execute("SELECT * FROM qianchuan_plan_jobs WHERE id=?", (job_id,)).fetchone())}
        if account_needs_review(db, int(row["qianchuan_account_id"])):
            raise ValueError("同一千川账户存在计划提交结果待核查，请先核对远端结果")
        if db.execute("SELECT 1 FROM qianchuan_plan_jobs WHERE qianchuan_account_id=? AND status='submitting' LIMIT 1",
                      (row["qianchuan_account_id"],)).fetchone():
            raise ValueError("同一千川账户已有计划正在提交")
        if expected_scheduled_at and (row["schedule_state"] != "scheduled" or row["scheduled_at"] != expected_scheduled_at):
            raise ValueError("定时已取消或改期，本次调度停止")
        if row["schedule_state"] not in {"", "cancelled"}:
            if row["schedule_state"] != "scheduled":
                raise ValueError("定时授权已暂停，请重新确认定时后再提交")
            problem = _schedule_problem(db, row)
            if problem:
                _pause_schedule(db, row, problem)
                db.commit()
                raise ValueError(problem)
            if datetime.fromisoformat(row["scheduled_at"]) > datetime.now(SCHEDULE_TZ):
                raise ValueError("尚未到设定的千川提交时间")
        settings = _settings(db, int(row["qianchuan_account_id"]))
        params = _job_parameters(row, settings)
        automatic = str(row["creation_source"] or "auto") != "manual"
        current_budget = int(params["daily_budget_yuan"])
        if (automatic and not settings["enabled"]) or current_budget < 50:
            raise ValueError("该千川账户未启用自动发布或未配置至少 50 元日预算")
        if automatic and _profile(settings) != _profile(params):
            reason = "自动投放组合已变化，请在计划列表核对原参数后手动处理"
            db.execute("UPDATE qianchuan_plan_jobs SET status='blocked',reason=?,updated_at=? WHERE id=?",
                       (reason, now_text(), job_id))
            record_event(db, job_id, "PLAN_STRATEGY_CHANGED", "settings", "blocked", reason)
            db.commit()
            return {"ok": True, "blocked": True,
                    "job": _row(db.execute("SELECT * FROM qianchuan_plan_jobs WHERE id=?", (job_id,)).fetchone())}
        if expected_daily_budget_yuan and current_budget != expected_daily_budget_yuan:
            raise ValueError("计划预算已变化，请刷新设置并重新确认后再发布")
        if expected_strategy_json and {**STRATEGY_DEFAULTS, **json.loads(expected_strategy_json)} != params:
            raise ValueError("计划组合或参数已变化，请刷新后重新确认")
        issue = _date_issue(params, datetime.now(SCHEDULE_TZ).date())
        if issue:
            raise ValueError(issue)
        if params["delivery_mode"] == COST_MODE:
            has_commission_store = (
                _has_table_columns(db, "baiying_account_commissions", {"account_id", "product_id", "cos_ratio"})
                or _has_table_columns(db, "baiying_products", {"account_id", "product_id", "cos_ratio"})
            )
            if not has_commission_store:
                raise ValueError("百应佣金率缓存不可用，请先同步商品数据")
            current_rate = _commission_rate_for(db, int(row["account_id"]), str(row["product_id"]))
            if not current_rate:
                raise ValueError("商品佣金率未就绪，无法计算控成本投放 ROI")
            if current_rate != params["commission_rate"] or _parameters(params, current_rate)["roi_target"] != params["roi_target"]:
                raise ValueError("商品佣金率已变化，请先同步计划任务和 ROI")
        account = db.execute("SELECT status FROM accounts WHERE id=?", (row["account_id"],)).fetchone()
        if not account or account["status"] != "active":
            raise ValueError("抖音账号已停用")
        source = params["video_source"]
        uses_uploads = source in UPLOAD_SOURCES
        account_id, qc_id, product_id = int(row["account_id"]), int(row["qianchuan_account_id"]), str(row["product_id"])
        if uses_uploads and duplicate_material_ids(db, account_id, qc_id, product_id):
            raise ValueError("目标千川账户内发现重复远端素材 ID，请先核对素材归属")
        ids, material_reason, _ = plan_materials(db, account_id, qc_id, product_id, params)
        if source == "my_video" and not str(row["published_video_title"] or "").strip():
            raise ValueError("抖音作品标题缺失，无法在计划页选择我的视频")
        if uses_uploads and not ids:
            raise ValueError(material_reason or "已上传素材尚未就绪")
        if uses_uploads:
            waiting_reason = material_wait_reason(row, ids)
            if waiting_reason:
                raise ValueError(waiting_reason)
        snapshot = json.dumps(params, ensure_ascii=False)
        db.execute("""UPDATE qianchuan_plan_jobs SET status='submitting',daily_budget_yuan=?,
            strategy_snapshot_json=?,material_ids_json=?,reason='',updated_at=? WHERE id=?""",
            (current_budget, snapshot, json.dumps(ids), now_text(), job_id))
        record_event(db, job_id, "PLAN_SUBMIT_STARTED", "submit", "submitting",
                     "已通过发布前校验，开始进入千川计划提交页面",
                     f"广告主 ID={row['advertiser_id']}; 配置={snapshot}; 已确认上传素材={','.join(ids)}")
        db.commit()
        job = _row(db.execute("SELECT * FROM qianchuan_plan_jobs WHERE id=?", (job_id,)).fetchone())
        return {"ok": True, "job": job, "settings": {**settings, **params}}
    except Exception:
        db.rollback()
        raise


def defer(db: sqlite3.Connection, job_id: int, reason: str, *, material_wait: bool = False) -> dict[str, Any]:
    """记录可自动恢复的本地前置等待，不把未提交任务误标成发布失败。"""
    message = reason.strip()[:2000] or "等待千川账号浏览器就绪"
    row = db.execute("SELECT status,submit_attempted,reason FROM qianchuan_plan_jobs WHERE id=?",
                     (job_id,)).fetchone()
    if not row or row["status"] != "ready" or row["submit_attempted"]:
        raise ValueError("只有尚未提交的待发布计划可以记录等待原因")
    if str(row["reason"] or "") != message:
        with db:
            updated = db.execute("UPDATE qianchuan_plan_jobs SET reason=?,updated_at=? WHERE id=? AND status='ready' AND submit_attempted=0",
                                 (message, now_text(), job_id))
            if updated.rowcount != 1:
                raise ValueError("计划任务已变化，不能覆盖当前状态")
            event = "PLAN_DEFERRED"
            if material_wait:
                event = "PLAN_WAITING_MATERIALS"
            elif message.startswith(("等待所属抖音批次", "等待核对所属抖音批次")):
                event = "PLAN_WAITING_BATCH"
            record_event(db, job_id, event, "automatic_preflight", "ready",
                         "计划暂缓执行并保留在队列中", message)
    return {"ok": True, "job": _row(db.execute(
        "SELECT * FROM qianchuan_plan_jobs WHERE id=?", (job_id,)).fetchone())}


def receipt_conflicts(db: sqlite3.Connection, job_id: int, remote_id: str) -> bool:
    return db.execute("SELECT 1 FROM qianchuan_plan_jobs WHERE id<>? AND remote_plan_id=? LIMIT 1",
                      (job_id, remote_id)).fetchone() is not None


def finish(db: sqlite3.Connection, job_id: int, status: str, submitted: bool,
           remote_id: str = "", reason: str = "", screenshot: str = "",
           selected_material_ids: list[str] | None = None) -> dict[str, Any]:
    if status in {"waiting_materials", "waiting_release"}:
        if submitted or remote_id:
            raise ValueError("有提交记录的计划不能退回发布前等待")
        materials = status == "waiting_materials"
        message = ((MATERIAL_WAIT_PREFIX if materials else "") + reason)[:2000]
        with db:
            updated = db.execute("""UPDATE qianchuan_plan_jobs SET status='ready',reason=?,
                screenshot_path=?,updated_at=? WHERE id=? AND status='submitting'
                AND submit_attempted=0 AND remote_plan_id=''""",
                (message, screenshot, now_text(), job_id))
            if updated.rowcount != 1:
                raise ValueError("计划任务状态已改变，禁止覆盖")
            record_event(db, job_id, "PLAN_WAITING_MATERIALS" if materials else "PLAN_WAITING_BATCH",
                         "pre_submit", "ready", "计划未提交，等待条件满足再执行", message,
                         screenshot_path=screenshot)
        return {"ok": True, "job": _row(db.execute(
            "SELECT * FROM qianchuan_plan_jobs WHERE id=?", (job_id,)).fetchone())}
    if status not in {"published", "needs_review", "blocked"}:
        raise ValueError("计划终态无效")
    if status == "published" and (not submitted or not re.fullmatch(r"\d{8,20}", remote_id)):
        raise ValueError("没有可核对的千川计划 ID，不能标记已发布")
    if submitted and status == "blocked":
        raise ValueError("已点击发布的任务必须待核查")
    selected = list(dict.fromkeys(selected_material_ids or []))
    if any(not re.fullmatch(r"\d{8,20}", material_id) for material_id in selected):
        raise ValueError("计划所选素材 ID 无效")
    row = db.execute("SELECT material_ids_json FROM qianchuan_plan_jobs WHERE id=?", (job_id,)).fetchone()
    if not row or not set(selected).issubset(set(json.loads(row["material_ids_json"] or "[]"))):
        raise ValueError("所选素材不属于该计划候选集")
    with db:
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        receipt_conflict = status == "published" and receipt_conflicts(db, job_id, remote_id)
        if receipt_conflict:
            status, submitted, reason = "needs_review", True, f"计划 ID {remote_id} 已被其他任务登记，待核查"
            remote_id = ""
        updated = db.execute("""UPDATE qianchuan_plan_jobs SET status=?,submit_attempted=?,
            remote_plan_id=?,reason=?,screenshot_path=?,selected_material_ids_json=?,
            applied_material_ids_json=CASE WHEN ?='published' THEN ? ELSE applied_material_ids_json END,
            updated_at=? WHERE id=? AND status='submitting'""",
            (status, int(submitted), remote_id, reason[:2000], screenshot, json.dumps(selected),
             status, json.dumps(selected), now_text(), job_id))
        if updated.rowcount != 1:
            raise ValueError("计划任务状态已改变，禁止覆盖")
        db.execute("""UPDATE qianchuan_plan_jobs SET schedule_state=CASE
            WHEN ?='published' THEN 'completed' WHEN ?='blocked' THEN 'confirm_required'
            ELSE schedule_state END WHERE id=? AND schedule_state='scheduled'""", (status, status, job_id))
        event_type = {
            "published": "PLAN_PUBLISHED",
            "needs_review": "PLAN_SUBMISSION_UNCERTAIN",
            "blocked": "PLAN_BLOCKED",
        }[status]
        if receipt_conflict:
            event_type = "PLAN_RECEIPT_CONFLICT"
        if status == "published":
            message = f"千川计划已发布，计划 ID：{remote_id}"
        elif status == "needs_review":
            message = "千川提交结果不明确，已暂停后续自动操作，等待人工核查"
        else:
            message = "计划在提交前停止，未触发千川付费投放"
        record_event(db, job_id, event_type, "result", status, message,
                     reason or "浏览器执行器已返回终态", remote_id, screenshot)
    return {"ok": True, "job": _row(db.execute("SELECT * FROM qianchuan_plan_jobs WHERE id=?", (job_id,)).fetchone())}


def list_plan_logs(db: sqlite3.Connection, account_id: int = 0,
                   qianchuan_account_id: int = 0, status: str = "",
                   start_date: str = "", end_date: str = "", offset: int = 0,
                   limit: int = 25) -> dict[str, Any]:
    """按计划查看发布历史摘要；详情由 plan_log_details 返回。"""
    conditions: list[str] = []
    params: list[Any] = []
    if account_id:
        conditions.append("p.account_id=?")
        params.append(account_id)
    if qianchuan_account_id:
        conditions.append("p.qianchuan_account_id=?")
        params.append(qianchuan_account_id)
    if status:
        conditions.append("p.status=?")
        params.append(status)
    if start_date:
        conditions.append("substr(p.created_at,1,10)>=?")
        params.append(start_date)
    if end_date:
        conditions.append("substr(p.created_at,1,10)<=?")
        params.append(end_date)
    where = (" WHERE " + " AND ".join(conditions)) if conditions else ""
    total = int(db.execute("SELECT COUNT(*) FROM qianchuan_plan_jobs p" + where, params).fetchone()[0])
    query = """SELECT p.*,a.name account_name,q.qc_name,
        (SELECT COUNT(*) FROM qianchuan_plan_events e WHERE e.plan_job_id=p.id) event_count,
        (SELECT MAX(e.created_at) FROM qianchuan_plan_events e WHERE e.plan_job_id=p.id) last_event_at
        FROM qianchuan_plan_jobs p
        LEFT JOIN accounts a ON a.id=p.account_id
        LEFT JOIN qianchuan_accounts q ON q.id=p.qianchuan_account_id""" + where + \
        " ORDER BY COALESCE(last_event_at,p.updated_at) DESC,p.id DESC LIMIT ? OFFSET ?"
    rows = []
    for row in db.execute(query, [*params, min(max(limit, 1), 10000), max(offset, 0)]):
        item = dict(row)
        item["upload_summary"] = _upload_log_summary(
            db, int(item["account_id"]), int(item["qianchuan_account_id"]), str(item["product_id"])
        )
        rows.append(item)
    account_rows = db.execute("""SELECT DISTINCT p.account_id,COALESCE(a.name,'') account_name
        FROM qianchuan_plan_jobs p LEFT JOIN accounts a ON a.id=p.account_id
        ORDER BY account_name,p.account_id""").fetchall()
    return {"ok": True, "items": rows, "total": total,
            "offset": max(offset, 0), "limit": min(max(limit, 1), 10000),
            "accountOptions": [{"accountId": int(row["account_id"]),
                                 "accountName": str(row["account_name"] or "")}
                                for row in account_rows]}


def plan_log_details(db: sqlite3.Connection, job_id: int) -> dict[str, Any]:
    job = db.execute("""SELECT p.*,a.name account_name,q.qc_name
        FROM qianchuan_plan_jobs p
        LEFT JOIN accounts a ON a.id=p.account_id
        LEFT JOIN qianchuan_accounts q ON q.id=p.qianchuan_account_id
        WHERE p.id=?""", (job_id,)).fetchone()
    if not job:
        raise ValueError("千川计划任务不存在")
    events = [dict(row) for row in db.execute(
        "SELECT * FROM qianchuan_plan_events WHERE plan_job_id=? ORDER BY created_at,id",
        (job_id,)).fetchall()]
    item = dict(job)
    item["upload_summary"] = _upload_log_summary(
        db, int(item["account_id"]), int(item["qianchuan_account_id"]), str(item["product_id"])
    )
    return {"ok": True, "job": item, "events": events}


def _product_log_sources(db: sqlite3.Connection, tables: set[str]) -> str:
    # Older databases may have publication receipts before the material/plan tables existed.
    queue = """SELECT id,account_id,product_id,product_name,platform_status,
        published_at,updated_at,screenshot_path FROM publish_queue""" if "publish_queue" in tables else """
        SELECT NULL id,NULL account_id,'' product_id,'' product_name,'' platform_status,
               NULL published_at,NULL updated_at,'' screenshot_path WHERE 0"""
    if "qianchuan_plan_jobs" in tables:
        columns = {row["name"] for row in db.execute("PRAGMA table_info(qianchuan_plan_jobs)")}
        principal = "p.principal_account_id" if "principal_account_id" in columns else "NULL"
        strategy = "p.strategy_snapshot_json" if "strategy_snapshot_json" in columns else "'{}'"
        last_event = """(SELECT MAX(e.created_at) FROM qianchuan_plan_events e
            WHERE e.plan_job_id=p.id)""" if "qianchuan_plan_events" in tables else "NULL"
        plan = f"""SELECT p.id,p.publish_queue_id,p.account_id,p.qianchuan_account_id,
            {principal} principal_account_id,p.advertiser_id,p.product_id,p.product_name,
            p.status,p.reason,p.remote_plan_id,{strategy} strategy_json,p.created_at,MAX(p.updated_at,
            COALESCE({last_event},'')) updated_at FROM qianchuan_plan_jobs p"""
    else:
        plan = """SELECT NULL id,NULL publish_queue_id,NULL account_id,NULL qianchuan_account_id,
            NULL principal_account_id,'' advertiser_id,'' product_id,'' product_name,
            '' status,'' reason,'' remote_plan_id,'{}' strategy_json,NULL created_at,NULL updated_at WHERE 0"""
    if "post_publish_material_runs" in tables:
        columns = {row["name"] for row in db.execute("PRAGMA table_info(post_publish_material_runs)")}
        binding = [name if name in columns else f"NULL AS {name}"
                   for name in ("qianchuan_account_id", "principal_account_id", "advertiser_id")]
        runs = f"""SELECT publish_queue_id,account_id,product_id,status,reason,asset_ids_json,
            updated_at,{','.join(binding)} FROM post_publish_material_runs"""
    else:
        runs = """SELECT NULL publish_queue_id,NULL account_id,'' product_id,'' status,'' reason,
            '[]' asset_ids_json,NULL updated_at,NULL qianchuan_account_id,
            NULL principal_account_id,'' advertiser_id WHERE 0"""
    return f"""WITH queue AS ({queue}), plans AS ({plan}), runs AS ({runs}),
        receipts AS (
            SELECT remote_plan_id,COUNT(*) receipt_count FROM plans
            WHERE status='published' AND remote_plan_id<>'' GROUP BY remote_plan_id
        ), joined_queue AS (
            SELECT q.*,r.status run_status,r.reason run_reason,r.asset_ids_json,r.updated_at run_at,
                   r.qianchuan_account_id,r.principal_account_id,COALESCE(r.advertiser_id,'') advertiser_id
            FROM queue q LEFT JOIN runs r ON r.publish_queue_id=q.id
                AND r.account_id=q.account_id AND r.product_id=q.product_id
        ), product_logs AS (
            SELECT p.id plan_id,p.publish_queue_id,p.account_id,p.product_id,
                COALESCE(NULLIF(p.product_name,''), q.product_name,'') product_name,
                p.qianchuan_account_id,p.principal_account_id,p.advertiser_id,
                p.status plan_status,p.reason plan_reason,p.remote_plan_id,p.strategy_json,
                COALESCE(receipts.receipt_count,0) receipt_count,
                receipt.platform_status,receipt.published_at,receipt.updated_at queue_at,
                receipt.screenshot_path queue_screenshot,p.created_at,
                p.updated_at plan_at,q.run_status,q.run_reason,q.asset_ids_json,q.run_at
            FROM plans p LEFT JOIN receipts ON receipts.remote_plan_id=p.remote_plan_id
            LEFT JOIN queue receipt ON receipt.id=p.publish_queue_id
                AND receipt.account_id=p.account_id AND receipt.product_id=p.product_id
            LEFT JOIN joined_queue q ON q.id=receipt.id
                AND q.account_id=p.account_id AND q.product_id=p.product_id
                AND (COALESCE(q.qianchuan_account_id,0)=0 OR (q.qianchuan_account_id=p.qianchuan_account_id
                    AND q.principal_account_id IS p.principal_account_id AND q.advertiser_id=p.advertiser_id))
            UNION ALL
            SELECT NULL,q.id,q.account_id,q.product_id,q.product_name,q.qianchuan_account_id,
                   q.principal_account_id,q.advertiser_id,'','','','{{}}',0,q.platform_status,q.published_at,
                   q.updated_at,q.screenshot_path,COALESCE(NULLIF(q.published_at,''),q.updated_at),NULL,q.run_status,q.run_reason,q.asset_ids_json,q.run_at
            FROM joined_queue q
            WHERE q.platform_status='published' AND q.product_id<>''
              AND NOT EXISTS (SELECT 1 FROM plans p WHERE p.publish_queue_id=q.id
                AND p.account_id=q.account_id AND p.product_id=q.product_id
                AND (COALESCE(q.qianchuan_account_id,0)=0 OR (q.qianchuan_account_id=p.qianchuan_account_id
                    AND q.principal_account_id IS p.principal_account_id AND q.advertiser_id=p.advertiser_id)))
        )"""


def _product_log_uploads(db: sqlite3.Connection, sources: str, params: list[Any],
                         tables: set[str]) -> dict[tuple, list[sqlite3.Row]]:
    if "qianchuan_upload_jobs" not in tables:
        return {}
    columns = {row["name"] for row in db.execute("PRAGMA table_info(qianchuan_upload_jobs)")}
    if "advertiser_id" not in columns:
        return {}
    principal = "u.principal_account_id" if "principal_account_id" in columns else "NULL"
    rows = db.execute(sources + f""", scopes AS (
        SELECT DISTINCT account_id,product_id,qianchuan_account_id,principal_account_id,advertiser_id
        FROM logs WHERE qianchuan_account_id>0 AND advertiser_id<>''
    )
    SELECT s.*,u.id,u.asset_id,u.status,u.remote_material_id,u.error_message,u.failure_stage,
           u.screenshot_path,u.updated_at
    FROM scopes s JOIN qianchuan_upload_jobs u ON u.account_id=s.account_id
        AND u.product_id=s.product_id AND u.qianchuan_account_id=s.qianchuan_account_id
        AND {principal} IS s.principal_account_id AND u.advertiser_id=s.advertiser_id
    ORDER BY u.updated_at,u.id""", params)
    grouped: dict[tuple, list[sqlite3.Row]] = {}
    for row in rows:
        grouped.setdefault(_product_log_scope(row), []).append(row)
    return grouped


def _product_log_scope(row: sqlite3.Row) -> tuple:
    return tuple(row[key] for key in ("account_id", "product_id", "qianchuan_account_id",
                                      "principal_account_id", "advertiser_id"))


def _product_log_item(row: sqlite3.Row, uploads: list[sqlite3.Row], review_reason: str = "") -> dict[str, Any]:
    receipt = str(row["remote_plan_id"] or "")
    plan_status = row["plan_status"]
    if plan_status == "published" and not (re.fullmatch(r"[0-9]{8,20}", receipt) and row["receipt_count"] == 1):
        plan_status = "needs_review"
    confirmed = list(dict.fromkeys(
        u["remote_material_id"] for u in uploads if u["status"] == "succeeded"
        and re.fullmatch(r"[0-9]{8,20}", u["remote_material_id"] or "")
    ))
    issues = [u for u in uploads if u["status"] in {"needs_review", "failed", "rejected_quality"}
              or (u["status"] == "succeeded" and u["remote_material_id"] not in confirmed)]
    review_count = sum(u["status"] in {"needs_review", "succeeded"} for u in issues)
    queued_count = sum(u["status"] == "queued" for u in uploads)
    uploading_count = sum(u["status"] == "uploading" for u in uploads)
    pending_count = queued_count + uploading_count
    upload_issues: dict[tuple[str, str, str], dict[str, Any]] = {}
    for issue in reversed(issues):
        state = "needs_review" if issue["status"] in {"needs_review", "succeeded"} else "failed"
        step = issue["failure_stage"] or ""
        reason = issue["error_message"] or ("上传回执待核查" if state == "needs_review" else "上传未完成")
        group = upload_issues.setdefault((state, step, reason), {
            "status": state, "stage": step, "reason": reason, "count": 0, "screenshotPath": "",
        })
        group["count"] += 1
        group["screenshotPath"] = group["screenshotPath"] or issue["screenshot_path"] or ""
    issue_groups = sorted(upload_issues.values(), key=lambda issue: issue["status"] != "needs_review")
    upload_reason = issue_groups[0]["reason"] if issue_groups else ""
    upload_status = ("needs_review" if review_count else "failed" if issues else
                     "running" if uploading_count else
                     "waiting" if pending_count or not confirmed else "complete")
    try:
        run_assets = json.loads(row["asset_ids_json"] or "[]")
    except (TypeError, ValueError):
        run_assets = []
    assets = {u["asset_id"] for u in uploads if u["asset_id"] > 0}
    if isinstance(run_assets, list):
        assets.update(asset for asset in run_assets if type(asset) is int and asset > 0)
    downloaded = max(len(assets), row["download_count"] or 0)
    run_status = row["run_status"]
    download_reason = row["run_reason"] or row["download_error"] or ""
    if run_status in {"failed_query", "failed_download"} or row["download_status"] == "failed":
        download_status = "partial" if downloaded else "failed"
    elif run_status in {"blocked_auth", "blocked_binding", "disabled"}:
        download_status = "blocked"
    elif run_status == "needs_review":
        download_status = "needs_review"
    elif run_status in {"needs_fill", "candidate_exhausted", "skipped_no_video"}:
        download_status = "partial" if downloaded else "waiting"
    elif run_status == "running" or row["download_status"] == "running":
        download_status = "running"
    else:
        download_status = "complete" if downloaded else "waiting"

    if row["plan_id"] and download_status == "waiting" and not uploads:
        try:
            strategy = json.loads(row["strategy_json"] or "{}")
        except (TypeError, ValueError):
            strategy = {}
        if isinstance(strategy, dict) and strategy.get("video_source") in {"smart", "my_video"}:
            download_status = upload_status = "not_required"
        elif row["plan_status"] == "published":
            download_status = upload_status = "unknown"

    plan_reason = row["plan_reason"] or ""
    if row["plan_status"] == "published" and plan_status == "needs_review":
        plan_reason = "计划回执缺少有效且唯一的千川计划 ID"
    elif not row["plan_id"] and review_reason and not pending_count and not issues:
        plan_status, plan_reason = "awaiting_review", review_reason
    douyin_status = "complete" if row["platform_status"] == "published" else "unknown"
    if row["plan_id"]:
        stage, status, reason = "plan", plan_status, plan_reason
    elif upload_status in {"needs_review", "failed", "running"} or pending_count:
        stage, status, reason = "upload", upload_status, upload_reason or (
            f"{uploading_count} 条正在上传或回读素材 ID" if uploading_count else f"{queued_count} 条素材在上传队列"
        )
    elif plan_status == "awaiting_review":
        stage, status, reason = "plan", plan_status, plan_reason
    elif confirmed:
        stage, status, reason = "plan", "waiting", "已回读素材 ID，等待建计划条件满足"
    elif download_status == "complete":
        stage, status, reason = "upload", "waiting", "本地已有素材，等待加入千川上传队列"
    else:
        stage, status, reason = "download", download_status, download_reason or "等待素材准备"

    return {
        "key": f"plan:{row['plan_id']}" if row["plan_id"] else f"queue:{row['publish_queue_id']}",
        "planId": row["plan_id"], "publishQueueId": row["publish_queue_id"],
        "accountId": row["account_id"], "accountName": row["account_name"],
        "productId": row["product_id"], "productName": row["product_name"],
        "advertiserId": row["advertiser_id"], "remotePlanId": receipt if plan_status == "published" else "",
        "publishedAt": row["published_at"], "updatedAt": max(
            row["queue_at"] or "", row["run_at"] or "", row["plan_at"] or "",
            row["download_at"] or "", uploads[-1]["updated_at"] if uploads else ""),
        "stage": stage, "status": status, "reason": reason,
        "stages": {"douyin": douyin_status, "download": download_status, "upload": upload_status,
                   "plan": plan_status or "waiting"},
        "downloaded": downloaded, "downloadTarget": row["download_target"] or 0,
        "downloadReason": download_reason, "uploadReason": upload_reason, "uploadIssues": issue_groups,
        "planReason": plan_reason,
        "uploadSummary": {"total": len(uploads), "succeeded": len(confirmed), "needsReview": review_count,
                          "failed": len(issues) - review_count, "pending": pending_count,
                          "queued": queued_count, "uploading": uploading_count,
                          "remoteMaterialIds": confirmed},
    }


def _product_log_details(db: sqlite3.Connection, item: dict[str, Any], row: sqlite3.Row,
                         uploads: list[sqlite3.Row], tables: set[str]) -> dict[str, Any]:
    events: list[dict[str, Any]] = []
    if row["platform_status"] == "published":
        events.append({"id": "douyin", "stage": "douyin", "status": "complete",
                       "message": "抖音已确认发布", "created_at": row["published_at"] or row["queue_at"],
                       "screenshot_path": row["queue_screenshot"]})
    if row["run_status"] and "post_publish_material_events" in tables:
        for event in db.execute("""SELECT id,stage,status,reason,created_at
            FROM post_publish_material_events WHERE publish_queue_id=? ORDER BY id DESC LIMIT 100""",
                                (row["publish_queue_id"],)):
            events.append({**dict(event), "id": f"material:{event['id']}", "stage": "download",
                           "step": event["stage"], "message": event["reason"]})
    if "qianchuan_upload_events" in tables and uploads:
        # Upload records were already restricted to the exact saved target.
        upload_ids = json.dumps([upload["id"] for upload in uploads])
        for event in db.execute("""SELECT id,job_id,stage,outcome,reason,screenshot_path,created_at
            FROM qianchuan_upload_events WHERE job_id IN (SELECT value FROM json_each(?))
            ORDER BY created_at DESC,id DESC LIMIT 100""", (upload_ids,)):
            events.append({**dict(event), "id": f"upload:{event['id']}", "stage": "upload",
                           "step": event["stage"], "status": event["outcome"], "message": event["reason"]})
    for upload in [u for u in uploads if u["error_message"] or u["screenshot_path"]][-20:]:
        events.append({"id": f"upload-result:{upload['id']}", "job_id": upload["id"],
                       "stage": "upload", "step": upload["failure_stage"], "status": upload["status"],
                       "message": upload["error_message"], "screenshot_path": upload["screenshot_path"],
                       "created_at": upload["updated_at"]})
    plan = None
    if row["plan_id"]:
        plan = dict(db.execute("SELECT * FROM qianchuan_plan_jobs WHERE id=?", (row["plan_id"],)).fetchone())
        if "qianchuan_plan_events" in tables:
            for event in db.execute("""SELECT * FROM qianchuan_plan_events WHERE plan_job_id=?
                ORDER BY created_at,id""", (row["plan_id"],)):
                events.append({**dict(event), "id": f"plan:{event['id']}", "stage": "plan",
                               "step": event["stage"]})
    events.sort(key=lambda event: event["created_at"] or "", reverse=True)
    return {"ok": True, "item": item, "plan": plan, "events": events}


def product_plan_logs(db: sqlite3.Connection, args: argparse.Namespace) -> dict[str, Any]:
    tables = {row["name"] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    sources = _product_log_sources(db, tables)
    filters: list[str] = []
    params: list[Any] = []
    for column, value in (("plan_id", args.id), ("account_id", args.account_id),
                          ("qianchuan_account_id", args.qianchuan_account_id)):
        if value:
            filters.append(f"{column}=?")
            params.append(value)
    if args.publish_queue_id:
        filters.append("publish_queue_id=? AND plan_id IS NULL")
        params.append(args.publish_queue_id)
    if args.log_keyword:
        filters.append("(instr(product_id,?)>0 OR instr(lower(product_name),lower(?))>0)")
        params.extend([args.log_keyword] * 2)
    for operator, value in ((">=", args.start_date), ("<=", args.end_date)):
        if value:
            filters.append(f"substr(created_at,1,10){operator}?")
            params.append(value)
    where = " WHERE " + " AND ".join(filters) if filters else ""
    sources += ", logs AS (SELECT * FROM product_logs" + where + ")"
    accounts = " LEFT JOIN accounts a ON a.id=l.account_id" if "accounts" in tables else ""
    name = "COALESCE(a.name,'')" if accounts else "''"
    cart = "baiying_cart_video_downloads"
    download = (f" LEFT JOIN {cart} d ON d.account_id=l.account_id AND d.product_id=l.product_id"
                if cart in tables else "")
    download_fields = ("d.status,d.available_count,d.target_count,d.error,d.updated_at" if download
                       else "NULL,NULL,NULL,NULL,NULL").split(",")
    fields = ", ".join(f"{value} AS download_{key}" for value, key in
                       zip(download_fields, ("status", "count", "target", "error", "at")))
    rows = db.execute(sources + f""" SELECT l.*,{name} account_name,{fields} FROM logs l
        {accounts} {download}""", params).fetchall()
    uploads = _product_log_uploads(db, sources, params, tables) if rows else {}
    settings_columns = {column["name"] for column in db.execute("PRAGMA table_info(qianchuan_plan_settings)")}
    review_settings = {
        setting["qianchuan_account_id"]: dict(setting) for setting in db.execute(
            "SELECT * FROM qianchuan_plan_settings WHERE review_before_publish=1")
        if setting["video_source"] in UPLOAD_SOURCES
    } if {"review_before_publish", "video_source"}.issubset(settings_columns) else {}
    if review_settings:
        upload_columns = {column["name"] for column in db.execute("PRAGMA table_info(qianchuan_upload_jobs)")}
        required = {"principal_account_id", "review_status", "material_evaluation"}
        if not required.issubset(upload_columns):
            review_settings.clear()

    def build_item(row: sqlite3.Row, jobs: list[sqlite3.Row]) -> dict[str, Any]:
        review_reason = ""
        settings = review_settings.get(row["qianchuan_account_id"])
        if not row["plan_id"] and settings and any(job["status"] == "succeeded" for job in jobs):
            account_id, product_id, qc_id, principal_id, advertiser_id = _product_log_scope(row)
            try:
                saved_target = _account_target_snapshot(db, account_id, qc_id, advertiser_id)
            except (ValueError, sqlite3.OperationalError):
                saved_target = None
            if saved_target == (principal_id, advertiser_id):
                try:
                    _, reason, _ = plan_materials(db, account_id, qc_id, product_id, settings)
                except sqlite3.OperationalError:
                    reason = ""  # Historical schemas can lack audit prerequisites.
                if reason.startswith(REVIEW_RESULT_WAIT):
                    review_reason = reason
        return _product_log_item(row, jobs, review_reason)

    if args.id or args.publish_queue_id:
        if not rows:
            raise ValueError("该商品日志已更新，请刷新列表")
        row = rows[0]
        jobs = uploads.get(_product_log_scope(row), [])
        return _product_log_details(db, build_item(row, jobs), row, jobs, tables)

    items = [build_item(row, uploads.get(_product_log_scope(row), [])) for row in rows]
    matching_statuses = {"waiting", "awaiting_review"} if args.status == "waiting" else {args.status}
    items = [item for item in items if (not args.log_stage or args.log_stage == item["stage"])
             and (not args.status or item["status"] in matching_statuses)]
    items.sort(key=lambda item: (item["updatedAt"], item["publishQueueId"], item["planId"] or 0), reverse=True)
    account_options = [dict(row) for row in db.execute(
        "SELECT id accountId,name accountName FROM accounts ORDER BY name,id")] if accounts else []
    page = items[args.offset:args.offset + args.limit]
    for item in page:
        item["uploadSummary"].pop("remoteMaterialIds")
    return {"ok": True, "items": page, "total": len(items), "accountOptions": account_options}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=Path(DEFAULT_DB_PATH))
    parser.add_argument("command", choices=["settings", "set-settings", "apply-batch-settings", "sync", "candidates", "create-manual", "jobs", "logs", "claim", "finish", "defer", "recover", "retry-blocked", "resolve-present", "resolve-absent", "sync-supplements", "supplement-jobs", "supplement-preflight", "set-supplement-enabled", "claim-supplement", "finish-supplement", "schedule-context", "save-schedule", "cancel-schedule", "sync-schedules", "schedule-preflight", "material-preflight", "release-preflight", "automatic-material-jobs", "pause-schedule"])
    parser.add_argument("--binding-targets-json", default="[]")
    parser.add_argument("--scheduled-at", default="")
    parser.add_argument("--confirmation-json", default="{}")
    parser.add_argument("--expected-scheduled-at", default="")
    parser.add_argument("--strategy-json", default="{}")
    parser.add_argument("--expected-strategy-json", default="")
    parser.add_argument("--single-product", action="store_true")
    parser.add_argument("--material-wait", action="store_true")
    parser.add_argument("--scheduled-only", action="store_true")
    parser.add_argument("--account-id", type=int, default=0)
    parser.add_argument("--publish-queue-id", type=int, default=0)
    parser.add_argument("--before-publish-queue-id", type=int, default=0)
    parser.add_argument("--qianchuan-account-id", type=int, default=0)
    parser.add_argument("--daily-budget-yuan", type=int, default=0)
    parser.add_argument("--expected-daily-budget-yuan", type=int, default=0)
    parser.add_argument("--video-source", default="both")
    parser.add_argument("--enabled", type=int, choices=[0, 1], default=0)
    parser.add_argument("--long-running", type=int, choices=[0, 1], default=1)
    parser.add_argument("--smart-coupon", type=int, choices=[0, 1], default=1)
    parser.add_argument("--aigc-enabled", type=int, choices=[0, 1], default=0)
    parser.add_argument("--id", type=int, default=0)
    parser.add_argument("--status", default="")
    parser.add_argument("--due-only", action="store_true")
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--limit", type=int, default=200)
    parser.add_argument("--all-rows", action="store_true")
    parser.add_argument("--include-supplement-progress", action="store_true")
    parser.add_argument("--session-started-at", default="")
    parser.add_argument("--observed-material-ids-json", default="")
    parser.add_argument("--submit-attempted", type=int, choices=[0, 1], default=0)
    parser.add_argument("--remote-plan-id", default="")
    parser.add_argument("--reason", default="")
    parser.add_argument("--screenshot-path", default="")
    parser.add_argument("--selected-material-ids-json", default="[]")
    parser.add_argument("--product-logs", action="store_true")
    parser.add_argument("--log-keyword", default="")
    parser.add_argument("--log-stage", choices=("", "douyin", "download", "upload", "plan"), default="")
    parser.add_argument("--start-date", default="")
    parser.add_argument("--end-date", default="")
    args = parser.parse_args()
    try:
        max_limit = 10000 if args.command in ("jobs", "logs") and not args.due_only else 200
        if args.offset < 0 or not 1 <= args.limit <= max_limit:
            raise ValueError("任务列表分页参数无效")
        if args.command == "logs" and args.product_logs:
            if not args.db.is_file() and not (args.id or args.publish_queue_id):
                return emit({"ok": True, "items": [], "total": 0, "accountOptions": []})
            uri = args.db.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=15)) as db:
                db.row_factory = sqlite3.Row
                db.execute("BEGIN")
                return emit(product_plan_logs(db, args))
        with connect(args.db) as db:
            ensure_schema(db)
            if args.command == "settings":
                result = {"ok": True, "settings": _settings(db, args.qianchuan_account_id)}
            elif args.command == "set-supplement-enabled":
                result = {"ok": True, "settings": save_supplement_settings(db, args.qianchuan_account_id, bool(args.enabled))}
            elif args.command == "set-settings":
                result = {"ok": True, "settings": save_settings(db, args.qianchuan_account_id,
                    args.daily_budget_yuan, args.video_source, bool(args.enabled), bool(args.long_running),
                    bool(args.smart_coupon), bool(args.aigc_enabled), json.loads(args.strategy_json))}
            elif args.command == "apply-batch-settings":
                result = apply_batch_settings(db, json.loads(args.binding_targets_json), args.daily_budget_yuan,
                    args.video_source, bool(args.long_running), bool(args.smart_coupon), bool(args.aigc_enabled),
                    json.loads(args.strategy_json))
            elif args.command == "sync":
                result = sync(db)
            elif args.command == "automatic-material-jobs":
                result = automatic_material_jobs(db)
            elif args.command == "sync-schedules":
                with db:
                    result = sync_schedules(db)
            elif args.command == "schedule-context":
                result = schedule_context(db, args.publish_queue_id, args.qianchuan_account_id)
            elif args.command == "save-schedule":
                result = save_schedule(db, args.publish_queue_id, args.qianchuan_account_id,
                                       args.scheduled_at, args.confirmation_json)
            elif args.command == "cancel-schedule":
                result = cancel_schedule(db, args.id)
            elif args.command == "schedule-preflight":
                with db:
                    result = schedule_preflight(db, args.id)
            elif args.command == "release-preflight":
                row = db.execute("SELECT * FROM qianchuan_plan_jobs WHERE id=? AND status='ready'", (args.id,)).fetchone()
                reason = (plan_release_wait(db, row, single_product=args.single_product) if row else
                          "计划任务已变化，请刷新后重新确认")
                result = {"ok": True, "ready": not reason, "reason": reason}
            elif args.command == "material-preflight":
                row = db.execute("SELECT * FROM qianchuan_plan_jobs WHERE id=?", (args.id,)).fetchone()
                reason = ""
                if row and _stored_plan_already_exists(db, row):
                    reason = EXISTING_PRODUCT_PLAN_SKIP
                elif row:
                    qc_id = int(row["qianchuan_account_id"])
                    params = _job_parameters(row, _settings(db, qc_id))
                    if params["video_source"] in UPLOAD_SOURCES:
                        ids, reason, _ = plan_materials(db, int(row["account_id"]), qc_id, str(row["product_id"]), params)
                        reason = reason or material_wait_reason(row, ids)
                        if not reason and not ids:
                            reason = "等待该商品的可用已上传素材"
                result = {"ok": True, "ready": not reason, "reason": reason}
            elif args.command == "pause-schedule":
                db.commit()
                db.execute("BEGIN IMMEDIATE")
                with db:
                    row = db.execute("SELECT * FROM qianchuan_plan_jobs WHERE id=?", (args.id,)).fetchone()
                    if row:
                        _pause_schedule(db, row, args.reason[:2000] or "定时任务需要人工处理并重新确认")
                result = {"ok": True}
            elif args.command == "candidates":
                result = plan_candidates(db, args.account_id, args.qianchuan_account_id, args.before_publish_queue_id)
            elif args.command == "create-manual":
                result = create_manual_plan(db, args.publish_queue_id, args.qianchuan_account_id)
            elif args.command == "sync-supplements":
                result = sync_supplements(db, args.session_started_at)
            elif args.command == "jobs":
                query = "SELECT * FROM qianchuan_plan_jobs AS target"
                filters: list[Any] = []
                conditions: list[str] = []
                if args.qianchuan_account_id:
                    conditions.append("qianchuan_account_id=?")
                    filters.append(args.qianchuan_account_id)
                if args.account_id:
                    conditions.append("account_id=?")
                    filters.append(args.account_id)
                if args.id:
                    conditions.append("id=?")
                    filters.append(args.id)
                if args.status:
                    conditions.append("status=?")
                    filters.append(args.status)
                if args.scheduled_only:
                    conditions.append("schedule_state='scheduled' AND submit_attempted=0 AND status='ready'")
                    conditions.append(f"NOT {existing_product_plan_skip_condition(db, 'target')}")
                if conditions:
                    query += " WHERE " + " AND ".join(conditions)
                order = "ASC" if args.status == "ready" else "DESC"
                limit = -1 if args.all_rows and not (args.scheduled_only or args.due_only) else args.limit
                count_query = "SELECT COUNT(*) FROM qianchuan_plan_jobs AS target"
                if conditions:
                    count_query += " WHERE " + " AND ".join(conditions)
                total = int(db.execute(count_query, filters).fetchone()[0])
                rows = db.execute(
                    query + (" ORDER BY scheduled_at,id" if args.scheduled_only else f" ORDER BY id {order}") + " LIMIT ? OFFSET ?",
                    [*filters, limit, args.offset]).fetchall()
                account_settings: dict[int, dict[str, Any]] = {}
                items = []
                for row in rows:
                    item = dict(row)
                    if row["status"] == "ready":
                        qc_id = int(row["qianchuan_account_id"])
                        if qc_id not in account_settings:
                            try:
                                account_settings[qc_id] = _settings(db, qc_id)
                            except ValueError:
                                items.append(item)
                                continue
                        item["execution_strategy_json"] = json.dumps(
                            _job_parameters(row, account_settings[qc_id]), ensure_ascii=False)
                    if args.include_supplement_progress and row["status"] == "published":
                        progress = _supplement_progress(db, row, args.session_started_at)
                        progress.pop("eligible")
                        item["supplement_progress"] = progress
                    items.append(item)
                result = {"ok": True, "rows": items, "total": total, "offset": args.offset, "limit": args.limit}
            elif args.command == "logs":
                if args.id:
                    result = plan_log_details(db, args.id)
                else:
                    result = list_plan_logs(db, args.account_id, args.qianchuan_account_id,
                                            args.status, args.start_date, args.end_date,
                                            args.offset, args.limit)
            elif args.command == "supplement-jobs":
                query = """
                    SELECT s.*,p.account_id,p.qianchuan_account_id,p.principal_account_id,p.advertiser_id,
                    p.product_id,p.plan_name,p.remote_plan_id FROM qianchuan_plan_supplements s
                    JOIN qianchuan_plan_jobs p ON p.id=s.plan_job_id
                """
                conditions = []
                filters = []
                if args.id:
                    conditions.append("s.id=?")
                    filters.append(args.id)
                if args.status:
                    conditions.append("s.status=?")
                    filters.append(args.status)
                if args.due_only:
                    conditions.append("""s.scheduled_at<=? AND EXISTS (
                        SELECT 1 FROM qianchuan_plan_settings cfg WHERE cfg.qianchuan_account_id=p.qianchuan_account_id
                        AND cfg.supplement_enabled=1)""")
                    filters.append(now_text())
                if conditions:
                    query += " WHERE " + " AND ".join(conditions)
                query += (" ORDER BY s.scheduled_at ASC,s.id ASC LIMIT 200 OFFSET ?" if args.due_only
                          else " ORDER BY s.id DESC LIMIT 200 OFFSET ?")
                result = {"ok": True, "rows": [dict(r) for r in db.execute(query, [*filters, args.offset])]}
            elif args.command == "claim":
                result = claim(db, args.id, args.expected_daily_budget_yuan,
                               args.expected_scheduled_at, args.expected_strategy_json,
                               single_product=args.single_product)
            elif args.command == "defer":
                result = defer(db, args.id, args.reason, material_wait=args.material_wait)
            elif args.command == "supplement-preflight":
                result = {"ok": True, "job": dict(check_supplement(db, args.id, args.session_started_at))}
            elif args.command == "claim-supplement":
                result = claim_supplement(db, args.id, args.session_started_at)
            elif args.command == "recover":
                with db:
                    recovering = db.execute("""SELECT id FROM qianchuan_plan_jobs WHERE status='submitting'""").fetchall()
                    changed = db.execute("""UPDATE qianchuan_plan_jobs SET status='needs_review',
                        reason='客户端曾在计划提交阶段中断；请先到千川核对是否已发布',updated_at=?
                        WHERE status='submitting'""", (now_text(),)).rowcount
                    for row in recovering:
                        record_event(db, int(row["id"]), "PLAN_RECOVERED_TO_REVIEW", "recovery", "needs_review",
                                     "客户端重启发现计划提交阶段中断，已转为待核查",
                                     "必须先在千川核对是否已创建计划，禁止盲目重传")
                    supplement_rows = db.execute("""SELECT id,plan_job_id,remote_material_id
                        FROM qianchuan_plan_supplements WHERE status='appending'""").fetchall()
                    supplements = db.execute("""UPDATE qianchuan_plan_supplements
                        SET status='needs_review',reason='客户端曾在追加原计划素材时中断；请先核查远端',
                        updated_at=? WHERE status='appending'""", (now_text(),)).rowcount
                    for row in supplement_rows:
                        record_event(db, int(row["plan_job_id"]), "SUPPLEMENT_RECOVERED_TO_REVIEW", "recovery", "needs_review",
                                     "客户端重启发现追加素材阶段中断，已转为待核查",
                                     f"追加任务 #{row['id']}; 素材 ID={row['remote_material_id']}",
                                     supplement_id=int(row["id"]))
                result = {"ok": True, "recovered": changed, "supplementsRecovered": supplements}
            elif args.command in ("retry-blocked", "resolve-present", "resolve-absent"):
                with db:
                    if not db.in_transaction:
                        db.execute("BEGIN IMMEDIATE")
                    row = db.execute("SELECT * FROM qianchuan_plan_jobs WHERE id=?", (args.id,)).fetchone()
                    if not row:
                        raise ValueError("计划任务不存在")
                    if args.command == "retry-blocked":
                        if row["schedule_state"] == "confirm_required":
                            raise ValueError("定时授权已暂停，请使用重新确认定时入口")
                        if row["status"] != "blocked" or row["submit_attempted"]:
                            raise ValueError("只有发布前停止的计划可直接重试")
                        params = _job_parameters(row, _settings(db, int(row["qianchuan_account_id"])))
                        if params["delivery_mode"] == COST_MODE and not params["roi_target"]:
                            raise ValueError("商品佣金率未同步，暂时无法计算 ROI；同步百应商品数据后再试")
                        status, remote_id = "ready", ""
                    else:
                        if row["status"] != "needs_review":
                            raise ValueError("只有待核查计划可录入平台结论")
                        if len(args.reason.strip()) < 6:
                            raise ValueError("请填写至少 6 字的千川核查依据")
                        if args.command == "resolve-present":
                            if not re.fullmatch(r"\d{8,20}", args.remote_plan_id):
                                raise ValueError("请填写千川页面核实的计划 ID")
                            if receipt_conflicts(db, args.id, args.remote_plan_id):
                                raise ValueError("该计划 ID 已被其他任务登记，请核对平台回执")
                            status, remote_id = "published", args.remote_plan_id
                        else:
                            status, remote_id = "ready", ""
                            db.execute("""UPDATE qianchuan_plan_jobs SET submit_attempted=0,creation_source='manual'
                                WHERE id=?""", (args.id,))
                    db.execute("""UPDATE qianchuan_plan_jobs SET status=?,remote_plan_id=?,
                        reason=?,applied_material_ids_json=CASE WHEN ?='published'
                            AND selected_material_ids_json<>'[]' THEN selected_material_ids_json
                            ELSE applied_material_ids_json END,updated_at=? WHERE id=?""",
                        (status, remote_id, args.reason.strip()[:2000], status, now_text(), args.id))
                    if row["schedule_snapshot_json"] != "{}" and args.command in {"resolve-present", "resolve-absent"}:
                        db.execute("UPDATE qianchuan_plan_jobs SET schedule_state=?,submit_attempted=? WHERE id=?",
                                   ("completed" if status == "published" else "confirm_required",
                                    int(status == "published"), args.id))
                    if args.command == "retry-blocked":
                        record_event(db, args.id, "PLAN_RETRY_QUEUED", "recovery", "ready",
                                     "发布前停止的计划已重新排队，等待再次确认预算后提交",
                                     args.reason.strip()[:400])
                    elif status == "published":
                        record_event(db, args.id, "PLAN_MANUALLY_RESOLVED", "review", "published",
                                     f"人工核查确认千川计划已存在，计划 ID：{remote_id}",
                                     args.reason.strip()[:400], remote_id)
                    else:
                        record_event(db, args.id, "PLAN_MANUALLY_RESOLVED", "review", "ready",
                                     "人工核查确认远端不存在，计划重新回到待发布",
                                     args.reason.strip()[:400])
                result = {"ok": True, "job": _row(db.execute("SELECT * FROM qianchuan_plan_jobs WHERE id=?", (args.id,)).fetchone())}
            elif args.command == "finish-supplement":
                observed_ids = json.loads(args.observed_material_ids_json) if args.observed_material_ids_json else None
                if observed_ids is not None and not isinstance(observed_ids, list):
                    raise ValueError("原计划素材回执格式无效")
                result = finish_supplement(db, args.id, args.status, bool(args.submit_attempted),
                                           args.reason, args.screenshot_path, observed_ids, args.remote_plan_id)
            else:
                result = finish(db, args.id, args.status, bool(args.submit_attempted),
                                args.remote_plan_id, args.reason, args.screenshot_path,
                                json.loads(args.selected_material_ids_json))
        return emit(result)
    except Exception as error:
        return emit({"ok": False, "error": str(error)}, 1)


if __name__ == "__main__":
    raise SystemExit(main())
