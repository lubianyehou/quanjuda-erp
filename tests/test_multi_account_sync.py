import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class MultiAccountSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["ERP_DB_PATH"] = str(Path(self.tmp.name) / "test.db")
        from erp.db import init_db
        init_db()

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("ERP_DB_PATH", None)

    def test_same_platform_accounts_are_collected_separately(self):
        from erp.db import connect, transaction
        from erp.sync import sync_platform
        with transaction() as conn:
            account_id = conn.execute(
                """INSERT INTO accounts
                   (platform,name,settlement_currency,identity_expected,credential_ref,ads_supported)
                   VALUES('wb','第二WB店','RUB','第二WB店','data/credentials/test.dpapi.json',1)"""
            ).lastrowid
            conn.execute(
                """INSERT INTO skus(account_id,internal_sku,platform_sku,name,managed)
                   VALUES(?,?,?,?,1)""",
                (account_id, "SECOND-001", "SECOND-001", "测试商品"),
            )

        def fake_collect(start, end, platform_skus, account):
            return {
                "identity": account["identity_expected"],
                "items": {
                    sku: {"units": 1, "orders": 1, "sales": 100, "ad_spend": 0}
                    for sku in platform_skus
                },
            }

        with patch("erp.sync.collect_wb", side_effect=fake_collect) as collector:
            run_id = sync_platform("2026-10-15", "2026-10-15", "wb")
        self.assertEqual(collector.call_count, 2)
        with connect() as conn:
            run = conn.execute("SELECT status,failed FROM sync_runs WHERE id=?", (run_id,)).fetchone()
            rows = conn.execute(
                """SELECT COUNT(*) FROM daily_metrics d JOIN skus s ON s.id=d.sku_id
                   JOIN accounts a ON a.id=s.account_id
                   WHERE d.date='2026-10-15' AND a.platform='wb'"""
            ).fetchone()[0]
        self.assertEqual(run["status"], "success")
        self.assertEqual(run["failed"], 0)
        self.assertEqual(rows, 26)


if __name__ == "__main__":
    unittest.main()
