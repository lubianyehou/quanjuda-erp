import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class AllStoreSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["ERP_DB_PATH"] = str(Path(self.tmp.name) / "test.db")
        from erp.db import init_db

        init_db()

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("ERP_DB_PATH", None)

    def test_ozon_unmanaged_catalog_sku_is_collected(self):
        from erp.db import connect, transaction
        from erp.sync import sync_platform

        with transaction() as conn:
            conn.execute(
                """INSERT INTO skus
                   (account_id,internal_sku,platform_sku,name,managed)
                   VALUES(1,'OZON-UNMANAGED','OZON-UNMANAGED','未分配Ozon商品',0)"""
            )

        def fake_collect(start, end, platform_skus, bindings, account):
            return {
                "identity": account["identity_expected"],
                "items": {
                    sku: {
                        "units": 1 if sku == "OZON-UNMANAGED" else 0,
                        "orders": 1 if sku == "OZON-UNMANAGED" else 0,
                        "sales": 500 if sku == "OZON-UNMANAGED" else 0,
                        "ad_spend": None,
                    }
                    for sku in platform_skus
                },
            }

        with patch("erp.sync.collect_ozon", side_effect=fake_collect) as collector:
            run_id = sync_platform("2026-10-14", "2026-10-14", "ozon")

        self.assertIn("OZON-UNMANAGED", collector.call_args.args[2])
        with connect() as conn:
            metric = conn.execute(
                """SELECT d.orders,d.sales,s.managed FROM daily_metrics d
                   JOIN skus s ON s.id=d.sku_id
                   WHERE s.account_id=1 AND s.platform_sku='OZON-UNMANAGED'
                     AND d.date='2026-10-14'"""
            ).fetchone()
            run = conn.execute(
                "SELECT status,failed FROM sync_runs WHERE id=?", (run_id,)
            ).fetchone()

        self.assertEqual((metric["orders"], metric["sales"]), (1, 500))
        self.assertEqual(metric["managed"], 1)
        self.assertEqual((run["status"], run["failed"]), ("success", 0))

    def test_zero_sale_and_placeholder_skus_stay_unmanaged_while_sold_skus_auto_enable(self):
        from erp.db import (
            auto_enable_managed_for_existing_sales,
            connect,
            transaction,
        )
        from erp.sync import sync_platform

        with transaction() as conn:
            conn.execute(
                """INSERT INTO skus
                   (account_id,internal_sku,platform_sku,name,managed)
                   VALUES
                     (1,'OZON-ZERO','OZON-ZERO','无销量Ozon商品',0),
                     (1,'__OZON_FINANCE_UNMATCHED__','__OZON_FINANCE_UNMATCHED__','系统占位',0),
                     (2,'WB-SOLD','WB-SOLD','有销量WB商品',0),
                     (2,'WB-ZERO','WB-ZERO','无销量WB商品',0)"""
            )

        def fake_ozon(start, end, platform_skus, bindings, account):
            return {
                "identity": account["identity_expected"],
                "items": {
                    sku: {"units": 0, "orders": 0, "sales": 0, "ad_spend": None}
                    for sku in platform_skus
                },
            }

        def fake_wb(start, end, platform_skus, account):
            return {
                "identity": account["identity_expected"],
                "daily_items": {
                    start: {
                        sku: {
                            "units": 2 if sku == "WB-SOLD" else 0,
                            "orders": 2 if sku == "WB-SOLD" else 0,
                            "sales": 300 if sku == "WB-SOLD" else 0,
                            "ad_spend": 0,
                        }
                        for sku in platform_skus
                    }
                },
            }

        with patch("erp.sync.collect_ozon", side_effect=fake_ozon):
            sync_platform("2026-10-15", "2026-10-15", "ozon")
        with patch("erp.sync.collect_wb", side_effect=fake_wb):
            sync_platform("2026-10-15", "2026-10-15", "wb")

        with transaction() as conn:
            placeholder_id = conn.execute(
                "SELECT id FROM skus WHERE platform_sku='__OZON_FINANCE_UNMATCHED__'"
            ).fetchone()["id"]
            conn.execute(
                """INSERT INTO financial_metrics
                   (date,sku_id,sale_units,return_units,realized_units,settlement_revenue,sales,currency)
                   VALUES('2026-10-15',?,5,0,5,1000,1200,'RUB')""",
                (placeholder_id,),
            )
            conn.execute(
                """INSERT INTO skus
                   (account_id,internal_sku,platform_sku,name,managed)
                   VALUES(2,'WB-HIST','WB-HIST','历史有销量WB商品',0)"""
            )
            hist_id = conn.execute(
                "SELECT id FROM skus WHERE platform_sku='WB-HIST'"
            ).fetchone()["id"]
            conn.execute(
                """INSERT INTO daily_metrics
                   (date,sku_id,units,orders,sales,sales_currency)
                   VALUES('2026-10-10',?,1,1,150,'RUB')""",
                (hist_id,),
            )
            backfilled = auto_enable_managed_for_existing_sales(conn)

        self.assertEqual(backfilled, 1)
        with connect() as conn:
            states = {
                row["platform_sku"]: row["managed"]
                for row in conn.execute(
                    """SELECT platform_sku,managed FROM skus
                       WHERE platform_sku IN (
                         'OZON-ZERO','__OZON_FINANCE_UNMATCHED__','WB-SOLD','WB-ZERO','WB-HIST'
                       )"""
                ).fetchall()
            }
        self.assertEqual(states["OZON-ZERO"], 0)
        self.assertEqual(states["__OZON_FINANCE_UNMATCHED__"], 0)
        self.assertEqual(states["WB-SOLD"], 1)
        self.assertEqual(states["WB-ZERO"], 0)
        self.assertEqual(states["WB-HIST"], 1)

    def test_daily_cache_reuses_stable_day_and_force_refresh_keeps_new_version(self):
        from erp.db import connect
        from erp.sync import sync_platform

        def fake_collect(start, end, platform_skus, bindings, account):
            return {
                "identity": account["identity_expected"],
                "items": {
                    sku: {"units": 1, "orders": 1, "sales": 500, "ad_spend": None}
                    for sku in platform_skus
                },
            }

        with patch("erp.sync.collect_ozon", side_effect=fake_collect) as collector:
            sync_platform("2026-10-14", "2026-10-14", "ozon")
            sync_platform("2026-10-14", "2026-10-14", "ozon")
            self.assertEqual(collector.call_count, 1)
            sync_platform(
                "2026-10-14", "2026-10-14", "ozon", force_refresh=True
            )
            self.assertEqual(collector.call_count, 2)

        with connect() as conn:
            latest = conn.execute(
                """SELECT COUNT(*) AS count FROM api_fetch_cache_days
                   WHERE account_id=1 AND dataset='ozon_daily'"""
            ).fetchone()["count"]
            versions = conn.execute(
                """SELECT COUNT(*) AS count FROM api_fetch_snapshots
                   WHERE account_id=1 AND dataset='ozon_daily'"""
            ).fetchone()["count"]

        self.assertEqual(latest, 1)
        self.assertEqual(versions, 2)


if __name__ == "__main__":
    unittest.main()
