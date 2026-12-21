from __future__ import annotations

import json
from datetime import date, timedelta

from erp.db import APP_ROOT, connect, init_db
from erp.sync import sync_many


CALENDAR_PATH = APP_ROOT / "config" / "calendar.json"
PLATFORMS = ["ozon", "wb", "kaspi"]


def load_calendar() -> dict:
    if not CALENDAR_PATH.exists():
        return {"holidays": [], "extra_workdays": []}
    return json.loads(CALENDAR_PATH.read_text(encoding="utf-8"))


def is_workday(day: date, calendar: dict) -> bool:
    value = day.isoformat()
    if value in set(calendar.get("extra_workdays", [])):
        return True
    return day.weekday() < 5 and value not in set(calendar.get("holidays", []))


def start_for_platform(platform: str, yesterday: date, rolling_days: int) -> date:
    with connect() as conn:
        row = conn.execute(
            """SELECT end_date FROM sync_runs
               WHERE platform=? AND status IN ('success','partial')
               ORDER BY end_date DESC,id DESC LIMIT 1""",
            (platform,),
        ).fetchone()
    catchup = date.fromisoformat(row["end_date"]) + timedelta(days=1) if row else yesterday
    rolling = yesterday - timedelta(days=max(rolling_days - 1, 0))
    return min(catchup, rolling)


def main() -> None:
    init_db()
    today = date.today()
    calendar = load_calendar()
    if not is_workday(today, calendar):
        print(f"{today}: 非工作日，跳过")
        return
    yesterday = today - timedelta(days=1)
    with connect() as conn:
        row = conn.execute("SELECT value_json FROM settings WHERE key='schedule'").fetchone()
    schedule = json.loads(row["value_json"]) if row else {}
    rolling_days = int(schedule.get("rolling_refresh_days", 7))
    for platform in PLATFORMS:
        start = start_for_platform(platform, yesterday, rolling_days)
        print(f"{platform}: {start} -> {yesterday}", flush=True)
        sync_many(start.isoformat(), yesterday.isoformat(), [platform])


if __name__ == "__main__":
    main()
