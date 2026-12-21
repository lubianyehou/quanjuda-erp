import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class KaspiSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["ERP_DB_PATH"] = str(Path(self.tmp.name) / "test.db")
        from erp.db import init_db

        init_db()

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("ERP_DB_PATH", None)

    def test_range_is_collected_once_and_new_sku_sale_is_saved(self):
        from erp.db import connect
        from erp.sync import sync_platform

        result = {
            "identity": "Kaspi",
            "items": {
                "NEW-KASPI-1": {
                    "units": 1,
                    "orders": 1,
                    "sales": 25000,
                    "ad_spend": None,
                    "name": "新发现商品",
                }
            },
            "daily_items": {
                "2026-10-01": {
                    "NEW-KASPI-1": {
                        "units": 1,
                        "orders": 1,
                        "sales": 25000,
                        "ad_spend": None,
                        "name": "新发现商品",
                    }
                },
                "2026-10-02": {},
            },
            "daily_summary": {
                "2026-10-01": {"valid_orders": 1, "products": 1},
                "2026-10-02": {"valid_orders": 0, "products": 0},
            },
            "raw_summary": {
                "basis": "kaspiDelivery.courierTransmissionDate",
                "timezone": "Asia/Almaty (UTC+5)",
            },
        }

        with patch("erp.sync.collect_kaspi", return_value=result) as collector:
            run_id = sync_platform("2026-10-01", "2026-10-02", "kaspi")

        self.assertEqual(collector.call_count, 1)
        with connect() as conn:
            sku = conn.execute(
                "SELECT id,managed FROM skus WHERE account_id=3 AND platform_sku=?",
                ("NEW-KASPI-1",),
            ).fetchone()
            metric = conn.execute(
                "SELECT units,orders,sales FROM daily_metrics WHERE date=? AND sku_id=?",
                ("2026-10-01", sku["id"]),
            ).fetchone()
            next_day = conn.execute(
                "SELECT units,orders,sales FROM daily_metrics WHERE date=? AND sku_id=?",
                ("2026-10-02", sku["id"]),
            ).fetchone()
            run = conn.execute(
                "SELECT status,failed FROM sync_runs WHERE id=?", (run_id,)
            ).fetchone()

        self.assertEqual(sku["managed"], 1)
        self.assertEqual((metric["units"], metric["orders"], metric["sales"]), (1, 1, 25000))
        self.assertEqual(
            (next_day["units"], next_day["orders"], next_day["sales"]),
            (0, 0, 0),
        )
        self.assertEqual(run["status"], "success")
        self.assertEqual(run["failed"], 0)

    def test_collector_exposes_daily_product_partition(self):
        from erp.collectors import collect_kaspi

        payload = {
            "products": [
                {"offer_code": "SKU-1", "name": "商品", "qty": 2, "orders": 1, "sales": 5000}
            ],
            "daily_products": {
                "2026-10-01": [
                    {"offer_code": "SKU-1", "name": "商品", "qty": 2, "orders": 1, "sales": 5000}
                ]
            },
            "daily_summary": {"2026-10-01": {"valid_orders": 1, "products": 1}},
            "basis": "kaspiDelivery.courierTransmissionDate",
            "timezone": "Asia/Almaty (UTC+5)",
            "all_orders_fetched": 1,
            "valid_orders": 1,
            "query_windows": [{"start": "2026-09-01", "end": "2026-09-13"}],
        }
        with patch("erp.collectors._run", return_value=payload):
            result = collect_kaspi("2026-10-01", "2026-10-01")

        item = result["daily_items"]["2026-10-01"]["SKU-1"]
        self.assertEqual((item["units"], item["orders"], item["sales"]), (2, 1, 5000))
        self.assertEqual(result["daily_summary"]["2026-10-01"]["valid_orders"], 1)


if __name__ == "__main__":
    unittest.main()
