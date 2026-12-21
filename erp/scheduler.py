from __future__ import annotations

import json
import threading
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from .catalog import sync_account_catalog
from .db import connect, transaction
from .finance_sync import sync_financial_reports
from .interactions import read_cs_config, sync_customer_interactions
from .rates import ensure_daily_rates_fresh
from .sync import sync_many


_STOP = threading.Event()


def _read_setting(key: str) -> dict:
    with connect() as conn:
        row = conn.execute(
            "SELECT value_json FROM settings WHERE key=?", (key,)
        ).fetchone()
    return json.loads(row["value_json"]) if row else {}


def _save_setting(key: str, value: dict) -> None:
    with transaction() as conn:
        conn.execute(
            """INSERT INTO settings(key,value_json,updated_at) VALUES(?,?,CURRENT_TIMESTAMP)
               ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,
                                              updated_at=CURRENT_TIMESTAMP""",
            (key, json.dumps(value, ensure_ascii=False)),
        )


def _daily_time(value: object) -> time:
    raw = str(value or "12:00")
    try:
        parsed = datetime.strptime(raw, "%H:%M")
    except ValueError as exc:
        raise ValueError("自动更新时间必须是 HH:MM 格式") from exc
    return time(parsed.hour, parsed.minute)


def _last_run(value: dict, tz: ZoneInfo) -> datetime | None:
    raw = value.get("last_auto_run_at")
    last = datetime.fromisoformat(raw) if raw else None
    if last and last.tzinfo is None:
        return last.replace(tzinfo=tz)
    return last.astimezone(tz) if last else None


def schedule_status(
    schedule: dict | None = None, *, now: datetime | None = None
) -> dict:
    value = dict(schedule or _read_setting("schedule"))
    tz = ZoneInfo(value.get("timezone") or "Asia/Shanghai")
    current = now.astimezone(tz) if now else datetime.now(tz)
    run_time = _daily_time(value.get("time"))
    last = _last_run(value, tz)
    if last:
        next_at = datetime.combine(last.date(), run_time, tzinfo=tz)
        if next_at <= last:
            next_at += timedelta(days=1)
    else:
        next_at = datetime.combine(current.date(), run_time, tzinfo=tz)
        if next_at <= current:
            next_at += timedelta(days=1)
    if value.get("weekdays_only", True):
        while next_at.weekday() >= 5:
            next_at += timedelta(days=1)
    value["mode"] = "daily"
    value["time"] = run_time.strftime("%H:%M")
    value["next_auto_run_at"] = next_at.isoformat(timespec="seconds")
    return value


def financial_schedule_status(
    schedule: dict | None = None, *, now: datetime | None = None
) -> dict:
    value = dict(schedule or _read_setting("financial_schedule"))
    tz = ZoneInfo(value.get("timezone") or "Asia/Shanghai")
    current = now.astimezone(tz) if now else datetime.now(tz)
    run_time = _daily_time(value.get("time") or "14:00")
    try:
        weekday = int(value.get("weekday", 0))
    except (TypeError, ValueError) as exc:
        raise ValueError("财务更新星期必须是0到6") from exc
    if weekday < 0 or weekday > 6:
        raise ValueError("财务更新星期必须是0到6")
    try:
        lookback = int(value.get("lookback_days") or 15)
    except (TypeError, ValueError) as exc:
        raise ValueError("财务报告回溯天数必须是数字") from exc
    if lookback < 7 or lookback > 93:
        raise ValueError("财务报告回溯天数必须在7到93天之间")
    candidate_date = current.date() + timedelta(days=(weekday - current.weekday()) % 7)
    candidate = datetime.combine(candidate_date, run_time, tzinfo=tz)
    last = _last_run(value, tz)
    if last and candidate <= last:
        candidate += timedelta(days=7)
    elif not last and candidate <= current:
        candidate += timedelta(days=7)
    value.update(
        mode="weekly",
        weekday=weekday,
        time=run_time.strftime("%H:%M"),
        lookback_days=lookback,
        next_auto_run_at=candidate.isoformat(timespec="seconds"),
    )
    return value


def _run_daily_if_due() -> None:
    schedule = _read_setting("schedule")
    if not schedule.get("enabled", True):
        return
    status = schedule_status(schedule)
    tz = ZoneInfo(status.get("timezone") or "Asia/Shanghai")
    now = datetime.now(tz)
    if datetime.fromisoformat(status["next_auto_run_at"]) > now:
        return
    if status.get("weekdays_only", True) and now.weekday() >= 5:
        return
    days = max(1, min(31, int(status.get("rolling_refresh_days") or 7)))
    end = now.date() - timedelta(days=1)
    start = end - timedelta(days=days - 1)
    ensure_daily_rates_fresh(now.date().isoformat())
    try:
        run_ids = sync_many(start.isoformat(), end.isoformat(), ["ozon", "wb", "kaspi"])
        with connect() as conn:
            placeholders = ",".join("?" for _ in run_ids)
            states = [
                row["status"]
                for row in conn.execute(
                    f"SELECT status FROM sync_runs WHERE id IN ({placeholders})", run_ids
                )
            ]
        if states and all(item == "success" for item in states):
            status["last_auto_status"] = "success"
        elif any(item == "failed" for item in states):
            status["last_auto_status"] = "failed"
        else:
            status["last_auto_status"] = "partial"
        status.pop("last_auto_error", None)
    except Exception as exc:
        status["last_auto_status"] = "failed"
        status["last_auto_error"] = str(exc)
    status["last_auto_run_at"] = now.isoformat(timespec="seconds")
    status.pop("next_auto_run_at", None)
    _save_setting("schedule", status)


def _run_finance_if_due() -> None:
    schedule = _read_setting("financial_schedule")
    if not schedule.get("enabled", True):
        return
    status = financial_schedule_status(schedule)
    tz = ZoneInfo(status.get("timezone") or "Asia/Shanghai")
    now = datetime.now(tz)
    if datetime.fromisoformat(status["next_auto_run_at"]) > now:
        return
    days = int(status.get("lookback_days") or 15)
    end = now.date() - timedelta(days=1)
    start = end - timedelta(days=days - 1)
    try:
        run_id = sync_financial_reports(
            start.isoformat(),
            end.isoformat(),
            auto_calibrate_costs=True,
        )
        with connect() as conn:
            row = conn.execute(
                "SELECT status,details_json FROM sync_runs WHERE id=?", (run_id,)
            ).fetchone()
        status["last_auto_status"] = row["status"] if row else "failed"
        status.pop("last_auto_error", None)
        if row and row["details_json"]:
            detail = json.loads(row["details_json"])
            status["last_calibration_changed"] = int(
                (detail.get("calibration") or {}).get("changed") or 0
            )
    except Exception as exc:
        status["last_auto_status"] = "failed"
        status["last_auto_error"] = str(exc)
    status["last_auto_run_at"] = now.isoformat(timespec="seconds")
    status.pop("next_auto_run_at", None)
    _save_setting("financial_schedule", status)


def catalog_schedule_status(
    schedule: dict | None = None, *, now: datetime | None = None
) -> dict:
    value = dict(schedule or _read_setting("catalog_schedule"))
    tz = ZoneInfo(value.get("timezone") or "Asia/Shanghai")
    current = now.astimezone(tz) if now else datetime.now(tz)
    run_time = _daily_time(value.get("time") or "07:30")
    last = _last_run(value, tz)
    if last:
        next_at = datetime.combine(last.date(), run_time, tzinfo=tz)
        if next_at <= last:
            next_at += timedelta(days=1)
    else:
        next_at = datetime.combine(current.date(), run_time, tzinfo=tz)
        if next_at <= current:
            next_at += timedelta(days=1)
    value.update(
        enabled=bool(value.get("enabled", True)),
        mode="daily",
        timezone=str(value.get("timezone") or "Asia/Shanghai"),
        time=run_time.strftime("%H:%M"),
        next_auto_run_at=next_at.isoformat(timespec="seconds"),
    )
    return value


def sync_all_account_catalogs() -> dict:
    """Sequentially sync store SKU catalogs across all enabled accounts."""
    with connect() as conn:
        accounts = [
            dict(row)
            for row in conn.execute(
                "SELECT id, platform, name FROM accounts WHERE enabled=1 ORDER BY id"
            ).fetchall()
        ]
    run_ids: list[int] = []
    errors: list[dict[str, object]] = []
    succeeded = 0
    failed = 0
    for account in accounts:
        account_id = int(account["id"])
        try:
            run_id = sync_account_catalog(account_id)
            run_ids.append(run_id)
            with connect() as conn:
                row = conn.execute(
                    "SELECT status, details_json FROM catalog_sync_runs WHERE id=?",
                    (run_id,),
                ).fetchone()
            if row and row["status"] == "success":
                succeeded += 1
            else:
                failed += 1
                err_msg = "抓取失败"
                if row and row["details_json"]:
                    try:
                        err_msg = str((json.loads(row["details_json"]) or {}).get("error") or err_msg)
                    except Exception:
                        pass
                errors.append(
                    {
                        "account_id": account_id,
                        "store_name": account["name"],
                        "error": err_msg,
                    }
                )
        except Exception as exc:
            failed += 1
            errors.append(
                {
                    "account_id": account_id,
                    "store_name": account["name"],
                    "error": str(exc),
                }
            )
    status = "success" if failed == 0 else ("partial" if succeeded > 0 else "failed")
    return {
        "status": status,
        "total": len(accounts),
        "succeeded": succeeded,
        "failed": failed,
        "run_ids": run_ids,
        "errors": errors,
    }


def _run_catalog_if_due(*, now: datetime | None = None) -> dict | None:
    schedule = _read_setting("catalog_schedule")
    if schedule and not schedule.get("enabled", True):
        return None
    status = catalog_schedule_status(schedule, now=now)
    tz = ZoneInfo(status.get("timezone") or "Asia/Shanghai")
    current = now.astimezone(tz) if now else datetime.now(tz)
    if datetime.fromisoformat(status["next_auto_run_at"]) > current:
        return None
    try:
        result = sync_all_account_catalogs()
        status["last_auto_status"] = result["status"]
        status["last_auto_summary"] = (
            f"{result['succeeded']}/{result['total']} 家店铺同步成功"
        )
        if result["errors"]:
            status["last_auto_error"] = "; ".join(
                f"{item['store_name']}: {item['error']}" for item in result["errors"][:3]
            )[:300]
        else:
            status.pop("last_auto_error", None)
    except Exception as exc:
        result = {"status": "failed", "total": 0, "succeeded": 0, "failed": 1, "errors": [{"error": str(exc)}]}
        status["last_auto_status"] = "failed"
        status["last_auto_error"] = str(exc)[:300]
    status["last_auto_run_at"] = current.isoformat(timespec="seconds")
    status.pop("next_auto_run_at", None)
    _save_setting("catalog_schedule", status)
    return result


def _run_interactions_if_due() -> None:
    cfg = read_cs_config()
    if not cfg.get("enabled", True):
        return
    interval_min = max(15, int(cfg.get("interval_minutes") or 60))
    now = datetime.now().astimezone()
    last_raw = cfg.get("last_sync_at")
    if last_raw:
        try:
            last_dt = datetime.fromisoformat(str(last_raw))
            if last_dt.tzinfo is None:
                last_dt = last_dt.astimezone()
            if (now - last_dt).total_seconds() < interval_min * 60:
                return
        except (TypeError, ValueError):
            pass
    try:
        sync_customer_interactions()
    except Exception:
        pass


def _runner() -> None:
    while not _STOP.wait(30):
        _run_catalog_if_due()
        _run_daily_if_due()
        _run_finance_if_due()
        _run_interactions_if_due()


def _initialize_last_run(key: str, default_time: str) -> None:
    value = _read_setting(key)
    if value.get("last_auto_run_at"):
        return
    tz = ZoneInfo(value.get("timezone") or "Asia/Shanghai")
    value.setdefault("time", default_time)
    value["last_auto_run_at"] = datetime.now(tz).isoformat(timespec="seconds")
    value["last_auto_status"] = "waiting"
    _save_setting(key, value)


def start_scheduler() -> threading.Thread:
    _initialize_last_run("catalog_schedule", "07:30")
    _initialize_last_run("schedule", "12:00")
    _initialize_last_run("financial_schedule", "14:00")
    thread = threading.Thread(target=_runner, name="erp-scheduler", daemon=True)
    thread.start()
    return thread
