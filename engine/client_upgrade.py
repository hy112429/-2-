# -*- coding: utf-8 -*-
"""Restore a verified installer snapshot before any background task starts."""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import tempfile
from typing import Any
from uuid import uuid4

from db import emit


DATABASE = Path("data/ad_client.db")
PROTECTED_QUEUE = (38, 39, 42)
PATH_COLUMNS = {
    "assets": ("file_path",),
    "videos": ("file_path",),
    "publish_queue": ("video_path",),
    "qianchuan_upload_jobs": ("file_path",),
}


def load_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError(f"记录格式无效：{path}")
    return value


def write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as out:
        temporary = Path(out.name)
        json.dump(value, out, ensure_ascii=False, indent=2)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def columns(db: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})")}


def snapshot_db(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as temporary:
        staged = Path(temporary.name)
    try:
        with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as old:
            with closing(sqlite3.connect(staged)) as copy:
                old.backup(copy)
                if copy.execute("PRAGMA quick_check").fetchone() != ("ok",):
                    raise ValueError("升级备份数据库未通过完整性检查")
        if target.exists():
            raise ValueError(f"目标数据库已存在，保留两份资料：{target}")
        staged.replace(target)
    finally:
        staged.unlink(missing_ok=True)


def copy_missing(source: Path, target: Path, backup: Path) -> None:
    if source.is_symlink() or not source.exists() or not source.resolve().is_relative_to(backup):
        return
    if source.is_dir():
        if target.is_symlink() or (target.exists() and not target.is_dir()):
            return
        target.mkdir(parents=True, exist_ok=True)
        for child in source.iterdir():
            if child.name not in {"SingletonLock", "SingletonSocket", "SingletonCookie", "DevToolsActivePort", "LOCK"}:
                copy_missing(child, target / child.name, backup)
    elif not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)


def available_path(value: str, copies: list[tuple[Path, Path]]) -> str:
    path = Path(value)
    if not path.is_absolute() or path.exists():
        return value
    for original, saved in copies:
        if path.is_relative_to(original):
            candidate = saved / path.relative_to(original)
            if candidate.exists() and candidate.resolve().is_relative_to(saved):
                return str(candidate)
    return value


def rewrite_missing_paths(db: sqlite3.Connection, copies: list[tuple[Path, Path]]) -> None:
    for table, keys in PATH_COLUMNS.items():
        present = columns(db, table)
        for key in keys:
            if key not in present:
                continue
            for row_id, old in db.execute(f"SELECT id,{key} FROM {table} WHERE {key}<>''").fetchall():
                if table == "publish_queue" and row_id in PROTECTED_QUEUE:
                    continue
                new = available_path(old, copies)
                if old == new:
                    continue
                if table == "assets" and db.execute("SELECT 1 FROM assets WHERE file_path=?", (new,)).fetchone():
                    continue
                db.execute(f"UPDATE {table} SET {key}=? WHERE id=?", (new, row_id))


def pause_old_work(db: sqlite3.Connection, timestamp: str) -> None:
    if {"auto_publish", "platform_status"} <= columns(db, "publish_queue"):
        db.execute("""UPDATE publish_queue SET auto_publish=0 WHERE coalesce(platform_status,'')<>'published'
            AND id NOT IN (38,39,42) AND auto_publish<>0""")
    if {"batch_id", "state", "payload_json"} <= columns(db, "selection_run_batches"):
        for batch_id, raw in db.execute("""SELECT batch_id,payload_json FROM selection_run_batches
            WHERE state IN ('in_progress','needs_retry')""").fetchall():
            saved = json.loads(raw or "{}")
            if not isinstance(saved, dict):
                raise ValueError("旧选品批次的检查点无法读取")
            pause = saved.get("manualPause")
            if not isinstance(pause, dict) or pause.get("active") is not True:
                saved["manualPause"] = {"active": True, "requestedAt": timestamp, "resumedAt": ""}
                db.execute("UPDATE selection_run_batches SET payload_json=? WHERE batch_id=?",
                           (json.dumps(saved, ensure_ascii=False), batch_id))
    if {"schedule_state", "status", "reason", "publish_queue_id"} <= columns(db, "qianchuan_plan_jobs"):
        db.execute("""UPDATE qianchuan_plan_jobs SET schedule_state='confirm_required',reason='升级前的旧定时需重新确认'
            WHERE schedule_state='scheduled' AND status='ready' AND publish_queue_id NOT IN (38,39,42)""")
    settings = columns(db, "qianchuan_plan_settings")
    if "activated_at" in settings:
        db.execute("UPDATE qianchuan_plan_settings SET activated_at=? WHERE enabled=1", (timestamp,))
    if "supplement_enabled" in settings:
        db.execute("UPDATE qianchuan_plan_settings SET supplement_enabled=0 WHERE supplement_enabled<>0")


def apply_upgrade(user_data: Path) -> dict[str, Any]:
    marker = user_data / "pending-legacy-upgrade.json"
    if not marker.is_file():
        return {"ok": True, "changed": False}
    plan = load_json(marker)
    backup = Path(plan["backup"]).resolve(strict=True)
    target_root = user_data / "client-data"
    target_db = target_root / DATABASE
    copies: list[tuple[Path, Path]] = []
    candidates: list[tuple[Path, Path, Path]] = []
    current_session = None
    for entry in plan["sources"]:
        original = Path(entry["original"])
        saved = Path(entry["snapshot"]).resolve(strict=True)
        if not saved.is_relative_to(backup):
            raise ValueError("旧资料备份路径无法核对")
        copies.append((original, saved))
        if entry["kind"] == "current-userdata":
            current_session = saved
        for base in (saved / "client-data", saved):
            if (base / DATABASE).is_file():
                candidates.append((base / DATABASE, base, saved))
                break

    session_source = current_session
    source_db = None
    if not target_db.exists() and candidates:
        source_db, source_root, session_source = candidates[0]
        for name in ("browser-profiles", "downloads"):
            copy_missing(source_root / name, target_root / name, backup)
    if session_source is not None:
        source = session_source
        copy_missing(source / "app-settings.json", user_data / "app-settings.json", backup)
        copy_missing(source / "selection-schedule.json", user_data / "selection-schedule.json", backup)
        copy_missing(source / "session-data", user_data / "session-data", backup)
        for name in ("Partitions", "Local State", "Preferences", "Local Storage", "Network"):
            copy_missing(source / name, user_data / "session-data" / name, backup)
    if source_db is not None:
        snapshot_db(source_db, target_db)

    if target_db.exists():
        before = backup / "before-task-pause.db"
        if not before.exists():
            snapshot_db(target_db, before)
        timestamp = datetime.now().isoformat(timespec="seconds")
        with closing(sqlite3.connect(target_db, timeout=15)) as db, db:
            rewrite_missing_paths(db, copies)
            pause_old_work(db, timestamp)
    schedule = user_data / "selection-schedule.json"
    if schedule.is_file():
        data = load_json(schedule)
        write_json(schedule, {**data, "enabled": False, "pendingDue": None})
    app_settings = user_data / "app-settings.json"
    if app_settings.is_file():
        saved = load_json(app_settings)
        for key in ("downloadDir", "lastPublishVideoDir", "lastAccountDownloadDir", "lastProfileDir"):
            if isinstance(saved.get(key), str):
                saved[key] = available_path(str(saved[key]), copies)
        write_json(app_settings, saved)
    write_json(backup / "applied-upgrade.json", plan)
    marker.unlink()
    return {"ok": True, "changed": True, "backup": str(backup), "databaseSources": len(candidates)}


def prune_local_tasks(db: sqlite3.Connection) -> tuple[dict[str, int], list[str], list[str]]:
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    counts: dict[str, int] = {}

    def remove(table: str, where: str = "1") -> None:
        if table in tables:
            counts[table] = db.execute(f"DELETE FROM {table} WHERE {where}").rowcount

    def add_products(query: str) -> None:
        db.execute(f"INSERT OR IGNORE INTO keep_products {query}")

    file_columns = {**PATH_COLUMNS, "assets": ("file_path", "thumb_path"),
                    "publish_queue": ("video_path", "screenshot_path"), "publish_queue_events": ("screenshot_path",),
                    "qianchuan_plan_jobs": ("screenshot_path",), "qianchuan_plan_events": ("screenshot_path",),
                    "qianchuan_plan_supplements": ("screenshot_path",),
                    "qianchuan_upload_jobs": ("file_path", "screenshot_path"), "qianchuan_upload_events": ("screenshot_path",)}
    known_files = [path for table, keys in file_columns.items() for key in set(keys) & columns(db, table)
                   for path, in db.execute(f"SELECT {key} FROM {table} WHERE {key}<>''")]
    db.execute("CREATE TEMP TABLE keep_products (account_id INTEGER NOT NULL, product_id TEXT NOT NULL, PRIMARY KEY(account_id, product_id))")
    db.execute("CREATE TEMP TABLE keep_queue (id INTEGER PRIMARY KEY)")
    db.execute("CREATE TEMP TABLE keep_plans (id INTEGER PRIMARY KEY)")
    db.execute("CREATE TEMP TABLE keep_uploads (id INTEGER PRIMARY KEY)")
    db.execute("CREATE TEMP TABLE keep_files (path TEXT PRIMARY KEY COLLATE NOCASE)")

    published = 0
    if "publish_queue" in tables:
        published = db.execute("SELECT count(*) FROM publish_queue WHERE platform_status='published'").fetchone()[0]
        db.execute("""INSERT INTO keep_queue SELECT id FROM publish_queue
            WHERE id IN (38,39,42) OR platform_status IN
                ('published','submitted_review','submission_uncertain','submitting','uploading','uploaded_waiting_publish')
               OR (platform_status='needs_review' AND id IN (
                   SELECT task_id FROM publish_queue_events WHERE stage='抖音发布' AND outcome IN ('started','needs_review')
               ))""" if "publish_queue_events" in tables else """INSERT INTO keep_queue SELECT id FROM publish_queue
            WHERE id IN (38,39,42) OR platform_status IN
                ('published','submitted_review','submission_uncertain','submitting','uploading','uploaded_waiting_publish','needs_review')""")
        add_products("SELECT account_id,product_id FROM publish_queue WHERE id IN (SELECT id FROM keep_queue)")
        db.execute("UPDATE publish_queue SET auto_publish=0 WHERE id NOT IN (38,39,42) AND platform_status<>'published'")
    if "qianchuan_plan_jobs" in tables:
        db.execute("""INSERT INTO keep_plans SELECT id FROM qianchuan_plan_jobs
            WHERE publish_queue_id IN (38,39,42) OR submit_attempted<>0 OR remote_plan_id<>''""")
        add_products("SELECT account_id,product_id FROM qianchuan_plan_jobs WHERE id IN (SELECT id FROM keep_plans)")
        if "publish_queue" in tables:
            db.execute("""INSERT OR IGNORE INTO keep_queue SELECT publish_queue_id FROM qianchuan_plan_jobs
                WHERE id IN (SELECT id FROM keep_plans) AND publish_queue_id IS NOT NULL""")
        db.execute("""UPDATE qianchuan_plan_jobs SET schedule_state='confirm_required'
            WHERE id IN (SELECT id FROM keep_plans) AND coalesce(publish_queue_id,0) NOT IN (38,39,42)
            AND schedule_state='scheduled' AND remote_plan_id=''""")
    if "qianchuan_upload_jobs" in tables:
        db.execute("""INSERT INTO keep_uploads SELECT id FROM qianchuan_upload_jobs
            WHERE submit_attempted<>0 OR remote_material_id<>''""")
        add_products("SELECT account_id,product_id FROM qianchuan_upload_jobs WHERE id IN (SELECT id FROM keep_uploads)")
        db.execute("""UPDATE qianchuan_upload_jobs SET next_retry_at='9999-12-31T00:00:00'
            WHERE id IN (SELECT id FROM keep_uploads) AND remote_material_id=''""")
    if {"products", "videos"} <= tables:
        add_products("""SELECT p.account_row_id,p.product_id FROM products p JOIN videos v
            ON v.product_row_id=p.id WHERE v.published<>0""")

    def product_match(account: str = "account_id") -> str:
        return f"({account},product_id) NOT IN (SELECT account_id,product_id FROM keep_products)"

    remove("publish_queue_events", "task_id NOT IN (SELECT id FROM keep_queue)")
    remove("qianchuan_plan_events", "plan_job_id NOT IN (SELECT id FROM keep_plans)")
    remove("qianchuan_plan_supplements", """plan_job_id NOT IN (SELECT id FROM keep_plans) OR (
        status<>'published' AND submit_attempted=0 AND plan_job_id NOT IN
        (SELECT id FROM qianchuan_plan_jobs WHERE publish_queue_id IN (38,39,42)))""")
    remove("qianchuan_plan_jobs", "id NOT IN (SELECT id FROM keep_plans)")
    remove("qianchuan_upload_events", "job_id NOT IN (SELECT id FROM keep_uploads)")
    remove("qianchuan_upload_jobs", "id NOT IN (SELECT id FROM keep_uploads)")
    remove("publish_queue", "id NOT IN (SELECT id FROM keep_queue)")
    for table in ("post_publish_material_events", "post_publish_material_runs"):
        remove(table, "publish_queue_id NOT IN (38,39,42)")
    for table in ("product_list_rows", "selection_quota_events", "selection_daily_usage", "qianchuan_product_upload_status"):
        remove(table, product_match())
    remove("selection_local_registry", """state NOT IN ('COMMITTED','ATTEMPTING','UNCERTAIN') AND
        (account_key,product_id) NOT IN (SELECT 'local:' || account_id,product_id FROM keep_products)""")
    for table in ("selection_run_logs", "selection_run_accounts", "selection_run_batches", "selection_category_catalog",
                  "baiying_products", "baiying_cart_video_downloads", "tasks", "qianchuan_violation_events",
                  "qianchuan_violation_items", "qianchuan_violation_batches", "qianchuan_violation_materials",
                  "qianchuan_violation_scans"):
        remove(table)
    remove("videos", "coalesce(published,0)=0")
    retained_video_products = " AND id NOT IN (SELECT product_row_id FROM videos WHERE product_row_id IS NOT NULL)" if "videos" in tables else ""
    remove("products", product_match("account_row_id") + retained_video_products)

    for table, keys in file_columns.items():
        if table == "assets":
            continue
        for key in set(keys) & columns(db, table):
            db.execute(f"INSERT OR IGNORE INTO keep_files SELECT replace({key},char(92),'/') FROM {table} WHERE {key}<>''")

    if "assets" in tables:
        to_remove = "replace(file_path,char(92),'/') COLLATE NOCASE NOT IN (SELECT path FROM keep_files)"
        if "qianchuan_upload_jobs" in tables:
            to_remove += " AND id NOT IN (SELECT asset_id FROM qianchuan_upload_jobs WHERE asset_id IS NOT NULL)"
        for table in ("asset_tags", "qianchuan_asset_quality_checks"):
            remove(table, f"asset_id IN (SELECT id FROM assets WHERE {to_remove})")
        remove("assets", to_remove)
        for key in ("file_path", "thumb_path"):
            if key in columns(db, "assets"):
                db.execute(f"INSERT OR IGNORE INTO keep_files SELECT {key} FROM assets WHERE {key}<>''")

    for table, key in (("publish_settings", "auto_publish_enabled"), ("post_publish_material_settings", "enabled"),
                       ("qianchuan_plan_settings", "enabled"), ("qianchuan_plan_settings", "supplement_enabled"),
                       ("qianchuan_upload_preferences", "auto_retry_enabled")):
        if key in columns(db, table):
            db.execute(f"UPDATE {table} SET {key}=0 WHERE {key}<>0")
    for key in ("auto_publish_default_applied", "auto_publish_ui_default_applied"):
        if key in columns(db, "publish_settings"):
            db.execute(f"UPDATE publish_settings SET {key}=1 WHERE {key}=0")

    summary = {"published": published, "protected": db.execute("SELECT count(*) FROM keep_queue").fetchone()[0] - published,
               "batches": counts.get("selection_run_batches", 0), "tasks": sum(counts.get(name, 0) for name in (
                   "publish_queue", "baiying_cart_video_downloads", "qianchuan_plan_jobs", "qianchuan_upload_jobs", "tasks")),
               "assets": counts.get("assets", 0)}
    return summary, [row[0] for row in db.execute("SELECT path FROM keep_files")], known_files


CLEANUP_ROOTS = (Path("downloads"), Path("data/diagnostics"))


def cleanup_file_path(root: Path, relative: Path) -> Path:
    if relative.is_absolute() or ".." in relative.parts or not any(
        relative != folder and relative.is_relative_to(folder) for folder in CLEANUP_ROOTS
    ):
        raise ValueError("清理文件不在客户端管理的目录内")
    path = root / relative
    for parent in (path, *path.parents):
        if parent == root:
            break
        if parent.exists() and (parent.is_symlink() or getattr(parent.lstat(), "st_file_attributes", 0)
                                & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError(f"清理路径包含链接或重解析点：{parent}")
    return path


def cleanup_files(root: Path, kept: list[str], known: list[str]) -> list[dict[str, Any]]:
    keep = {str(Path(path).resolve()).casefold() for path in kept if Path(path).is_absolute()}
    registered = {str(Path(path).resolve()).casefold() for path in known if Path(path).is_absolute()}
    files = []
    for folder in CLEANUP_ROOTS:
        for directory, dirs, names in os.walk(root / folder, followlinks=False):
            base = Path(directory)
            dirs[:] = [name for name in dirs if not (base / name).is_symlink() and not (
                getattr((base / name).lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)]
            for name in names:
                path = base / name
                relative = path.relative_to(root)
                try:
                    attributes = cleanup_file_path(root, relative).lstat()
                except (ValueError, FileNotFoundError):
                    continue
                canonical = str(path.resolve()).casefold()
                if stat.S_ISREG(attributes.st_mode) and canonical not in keep and (
                    canonical in registered or folder == Path("data/diagnostics")
                ):
                    files.append({"path": relative.as_posix(), "bytes": attributes.st_size})
    return files


def run_local_cleanup(action: str, user_data: Path, database: Path) -> dict[str, Any]:
    marker = user_data / "pending-task-cleanup.json"
    root = database.resolve().parent.parent
    backup_root = root / "task-cleanup-backups"
    if action == "schedule":
        if not database.is_file() or marker.exists():
            raise ValueError("数据库不可用或已有清理任务待执行")
        write_json(marker, {"id": datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid4().hex[:8]})
        return {"ok": True}
    if action == "preview":
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as source:
            with closing(sqlite3.connect(":memory:")) as copy:
                source.backup(copy)
                summary, kept, known = prune_local_tasks(copy)
        files = cleanup_files(root, kept, known)
        return {"ok": True, **summary, "files": len(files), "bytes": sum(f["bytes"] for f in files)}
    if not marker.is_file():
        return {"ok": True, "changed": False}

    batch = load_json(marker)["id"]
    if not isinstance(batch, str) or Path(batch).name != batch or not batch.replace("-", "").isalnum():
        raise ValueError("清理批次无效")
    backup = backup_root / batch
    if any(path.is_symlink() or (path.exists() and getattr(path.lstat(), "st_file_attributes", 0)
           & stat.FILE_ATTRIBUTE_REPARSE_POINT) for path in (backup_root, backup, backup / "files")):
        raise ValueError("清理备份目录包含重解析点")
    snapshot = backup / "ad_client.db"
    if not snapshot.exists():
        snapshot_db(database, snapshot)
    schedule = user_data / "selection-schedule.json"
    schedule_copy = backup / schedule.name
    if schedule.is_file() and not schedule_copy.exists():
        shutil.copy2(schedule, schedule_copy)

    manifest = backup / "cleanup.json"
    with closing(sqlite3.connect(database, timeout=15)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        summary, kept, known = prune_local_tasks(db)
        plan = load_json(manifest) if manifest.is_file() else {"summary": summary, "files": cleanup_files(root, kept, known)}
        if not manifest.is_file():
            write_json(manifest, plan)
        for entry in plan["files"]:
            relative = Path(entry["path"])
            original = cleanup_file_path(root, relative)
            moved = cleanup_file_path(backup / "files", relative)
            if moved.exists():
                if original.exists():
                    raise ValueError(f"清理文件在原处与备份内同时存在：{relative}")
                continue
            if original.is_file():
                moved.parent.mkdir(parents=True, exist_ok=True)
                original.replace(moved)
        if schedule.is_file():
            write_json(schedule, {**load_json(schedule), "enabled": False, "pendingDue": None})
    write_json(user_data / "last-task-cleanup.json", {"backup": str(backup), **plan["summary"],
                                                     "files": len(plan["files"])})
    marker.unlink()
    return {"ok": True, "changed": True, "backup": str(backup)}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--user-data", type=Path, required=True)
    parser.add_argument("--cleanup", choices=("preview", "schedule", "apply"))
    parser.add_argument("--db", type=Path)
    args = parser.parse_args()
    try:
        if args.cleanup:
            if args.db is None:
                raise ValueError("缺少客户端数据库路径")
            return emit(run_local_cleanup(args.cleanup, args.user_data, args.db))
        return emit(apply_upgrade(args.user_data))
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as error:
        return emit({"ok": False, "error": str(error)}, 1)


if __name__ == "__main__":
    raise SystemExit(main())
