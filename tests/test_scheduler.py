import unittest
from datetime import datetime
from zoneinfo import ZoneInfo


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.tz = ZoneInfo("Asia/Shanghai")

    def test_first_daily_run_uses_selected_time_today(self):
        from erp.scheduler import schedule_status

        status = schedule_status(
            {"time": "17:30", "timezone": "Asia/Shanghai", "weekdays_only": False},
            now=datetime(2026, 10, 22, 9, 0, tzinfo=self.tz),
        )

        self.assertEqual(status["mode"], "daily")
        self.assertEqual(status["time"], "17:30")
        self.assertEqual(status["next_auto_run_at"], "2026-10-22T17:30:00+08:00")

    def test_daily_run_moves_to_next_day_after_selected_time(self):
        from erp.scheduler import schedule_status

        status = schedule_status(
            {"time": "12:00", "timezone": "Asia/Shanghai", "weekdays_only": False},
            now=datetime(2026, 10, 22, 13, 0, tzinfo=self.tz),
        )

        self.assertEqual(status["next_auto_run_at"], "2026-10-23T12:00:00+08:00")

    def test_weekday_schedule_skips_weekend(self):
        from erp.scheduler import schedule_status

        status = schedule_status(
            {
                "time": "12:00",
                "timezone": "Asia/Shanghai",
                "weekdays_only": True,
                "last_auto_run_at": "2026-10-23T12:00:05+08:00",
            },
            now=datetime(2026, 10, 23, 13, 0, tzinfo=self.tz),
        )

        self.assertEqual(status["next_auto_run_at"], "2026-10-26T12:00:00+08:00")

    def test_invalid_time_is_rejected(self):
        from erp.scheduler import schedule_status

        with self.assertRaisesRegex(ValueError, "HH:MM"):
            schedule_status(
                {"time": "25:00", "timezone": "Asia/Shanghai"},
                now=datetime(2026, 10, 22, 9, 0, tzinfo=self.tz),
            )

    def test_financial_weekly_schedule_uses_selected_weekday_and_time(self):
        from erp.scheduler import financial_schedule_status

        status = financial_schedule_status(
            {
                "time": "15:20",
                "weekday": 2,
                "lookback_days": 30,
                "timezone": "Asia/Shanghai",
            },
            now=datetime(2026, 11, 9, 9, 0, tzinfo=self.tz),
        )

        self.assertEqual(status["mode"], "weekly")
        self.assertEqual(status["next_auto_run_at"], "2026-11-11T15:20:00+08:00")

    def test_financial_weekly_schedule_moves_to_next_week_after_run(self):
        from erp.scheduler import financial_schedule_status

        status = financial_schedule_status(
            {
                "time": "14:00",
                "weekday": 0,
                "lookback_days": 30,
                "timezone": "Asia/Shanghai",
                "last_auto_run_at": "2026-11-09T14:00:01+08:00",
            },
            now=datetime(2026, 11, 9, 15, 0, tzinfo=self.tz),
        )

        self.assertEqual(status["next_auto_run_at"], "2026-11-16T14:00:00+08:00")

    def test_financial_schedule_defaults_to_15_day_window(self):
        from erp.scheduler import financial_schedule_status

        status = financial_schedule_status(
            {"time": "14:00", "weekday": 1, "timezone": "Asia/Shanghai"},
            now=datetime(2026, 11, 9, 9, 0, tzinfo=self.tz),
        )

        self.assertEqual(status["lookback_days"], 15)

    def test_financial_schedule_rejects_invalid_lookback(self):
        from erp.scheduler import financial_schedule_status

        with self.assertRaisesRegex(ValueError, "7到93"):
            financial_schedule_status(
                {"time": "14:00", "weekday": 1, "lookback_days": 2},
                now=datetime(2026, 11, 9, 9, 0, tzinfo=self.tz),
            )

    def test_catalog_daily_schedule_runs_every_day_including_weekends(self):
        from erp.scheduler import catalog_schedule_status

        # Friday after 07:30 -> next run is Saturday 07:30 (every day, not weekday-only)
        status = catalog_schedule_status(
            {
                "enabled": True,
                "time": "07:30",
                "timezone": "Asia/Shanghai",
                "last_auto_run_at": "2026-12-18T07:30:05+08:00",
            },
            now=datetime(2026, 12, 18, 9, 0, tzinfo=self.tz),
        )
        self.assertEqual(status["mode"], "daily")
        self.assertEqual(status["time"], "07:30")
        self.assertEqual(status["next_auto_run_at"], "2026-12-19T07:30:00+08:00")

    def test_run_catalog_if_due_syncs_all_enabled_accounts_and_skus_account_filter(self):
        import os
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        prev = os.environ.get("ERP_DB_PATH")
        os.environ["ERP_DB_PATH"] = str(Path(tmp.name) / "test.db")
        self.addCleanup(
            lambda: os.environ.pop("ERP_DB_PATH", None)
            if prev is None
            else os.environ.__setitem__("ERP_DB_PATH", prev)
        )

        from erp.db import connect, init_db, transaction
        from erp.scheduler import _run_catalog_if_due, _save_setting
        import server

        init_db()
        # 1. Verify /api/skus account_id filter works cleanly
        wb_items = server._list_skus({"account_id": ["2"]})
        self.assertTrue(wb_items)
        self.assertTrue(all(int(item["account_id"]) == 2 for item in wb_items))
        self.assertEqual(server._list_skus({"account_id": ["999999"]}), [])

        # 2. Verify daily catalog runner syncs every enabled account sequentially
        _save_setting(
            "catalog_schedule",
            {
                "enabled": True,
                "mode": "daily",
                "timezone": "Asia/Shanghai",
                "time": "07:30",
                "last_auto_run_at": "2026-12-20T07:30:05+08:00",
            },
        )
        called: list[int] = []

        def fake_sync(account_id: int) -> int:
            called.append(account_id)
            with transaction() as conn:
                cur = conn.execute(
                    """INSERT INTO catalog_sync_runs(account_id,platform,started_at,finished_at,status,fetched,created,updated)
                       VALUES(?,'wb','2026-12-21T07:30:00+08:00','2026-12-21T07:30:02+08:00','success',10,1,9)""",
                    (account_id,),
                )
                return int(cur.lastrowid)

        with connect() as conn:
            expected_ids = [
                int(r["id"])
                for r in conn.execute("SELECT id FROM accounts WHERE enabled=1 ORDER BY id")
            ]

        with patch("erp.scheduler.sync_account_catalog", side_effect=fake_sync):
            result = _run_catalog_if_due(now=datetime(2026, 12, 21, 7, 31, tzinfo=self.tz))

        self.assertIsNotNone(result)
        self.assertEqual(called, expected_ids)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["succeeded"], len(expected_ids))


if __name__ == "__main__":
    unittest.main()
