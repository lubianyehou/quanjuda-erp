import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class WbFullStoreSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["ERP_DB_PATH"] = str(Path(self.tmp.name) / "test.db")
        from erp.db import init_db

        init_db()

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("ERP_DB_PATH", None)

    def test_unmanaged_store_sku_gets_daily_metrics(self):
        from erp.db import connect, transaction
        from erp.sync import sync_platform

        with transaction() as conn:
            conn.execute(
                """INSERT INTO skus
                   (account_id,internal_sku,platform_sku,name,managed)
                   VALUES(2,'WB-UNMANAGED','WB-UNMANAGED','全店未分配商品',0)"""
            )

        def fake_collect(start, end, platform_skus, account):
            daily = {}
            for day in ("2026-10-01", "2026-10-02"):
                daily[day] = {
                    sku: {
                        "units": 1 if sku == "WB-UNMANAGED" else 0,
                        "orders": 1 if sku == "WB-UNMANAGED" else 0,
                        "sales": 100 if sku == "WB-UNMANAGED" else 0,
                        "ad_spend": 0,
                    }
                    for sku in platform_skus
                }
            return {
                "identity": account["identity_expected"],
                "items": {},
                "daily_items": daily,
                "unmatched": [],
                "raw_summary": {"cards": len(platform_skus)},
            }

        with patch("erp.sync.collect_wb", side_effect=fake_collect) as collector:
            run_id = sync_platform("2026-10-01", "2026-10-02", "wb")

        self.assertEqual(collector.call_count, 1)
        self.assertIn("WB-UNMANAGED", collector.call_args.args[2])
        with connect() as conn:
            metrics = conn.execute(
                """SELECT d.date,d.orders,d.sales FROM daily_metrics d
                   JOIN skus s ON s.id=d.sku_id
                   WHERE s.account_id=2 AND s.platform_sku='WB-UNMANAGED'
                   ORDER BY d.date"""
            ).fetchall()
            run = conn.execute(
                "SELECT status,failed FROM sync_runs WHERE id=?", (run_id,)
            ).fetchone()

        self.assertEqual(len(metrics), 2)
        self.assertEqual([(row["orders"], row["sales"]) for row in metrics], [(1, 100), (1, 100)])
        self.assertEqual(run["status"], "success")
        self.assertEqual(run["failed"], 0)

    def test_shifted_range_only_fetches_missing_stable_day(self):
        from erp.sync import sync_platform

        def fake_collect(start, end, platform_skus, account):
            first = __import__("datetime").date.fromisoformat(start)
            last = __import__("datetime").date.fromisoformat(end)
            daily = {}
            current = first
            while current <= last:
                daily[current.isoformat()] = {
                    sku: {"units": 1, "orders": 1, "sales": 100, "ad_spend": 0}
                    for sku in platform_skus
                }
                current += __import__("datetime").timedelta(days=1)
            return {
                "identity": account["identity_expected"],
                "items": {},
                "daily_items": daily,
                "unmatched": [],
            }

        with patch("erp.sync.collect_wb", side_effect=fake_collect) as collector:
            sync_platform("2026-10-01", "2026-10-02", "wb")
            sync_platform("2026-10-02", "2026-10-03", "wb")

        self.assertEqual(collector.call_count, 2)
        self.assertEqual(collector.call_args_list[1].args[:2], ("2026-10-03", "2026-10-03"))

    def test_newly_added_catalog_sku_invalidates_stale_daily_cache(self):
        from erp.db import connect, transaction
        from erp.sync import sync_platform

        def fake_collect(start, end, platform_skus, account):
            return {
                "identity": account["identity_expected"],
                "items": {},
                "daily_items": {
                    start: {
                        sku: {
                            "units": 3 if sku == "WB-NEW-PLAYPEN" else 1,
                            "orders": 3 if sku == "WB-NEW-PLAYPEN" else 1,
                            "sales": 990 if sku == "WB-NEW-PLAYPEN" else 100,
                            "ad_spend": 0,
                        }
                        for sku in platform_skus
                    }
                },
                "unmatched": [],
            }

        with patch("erp.sync.collect_wb", side_effect=fake_collect) as collector:
            sync_platform("2026-10-01", "2026-10-01", "wb")
            self.assertEqual(collector.call_count, 1)
            # Same catalog -> hits cache
            sync_platform("2026-10-01", "2026-10-01", "wb")
            self.assertEqual(collector.call_count, 1)

            # New SKU added to catalog after snapshot -> cache must refresh
            with transaction() as conn:
                conn.execute(
                    """INSERT INTO skus
                       (account_id,internal_sku,platform_sku,name,managed)
                       VALUES(2,'WB-NEW-PLAYPEN','WB-NEW-PLAYPEN','新款围栏',0)"""
                )
            sync_platform("2026-10-01", "2026-10-01", "wb")
            self.assertEqual(collector.call_count, 2)

        with connect() as conn:
            row = conn.execute(
                """SELECT d.units,d.sales,s.managed
                     FROM daily_metrics d JOIN skus s ON s.id=d.sku_id
                    WHERE s.platform_sku='WB-NEW-PLAYPEN' AND d.date='2026-10-01'"""
            ).fetchone()
        self.assertEqual((row["units"], row["sales"], row["managed"]), (3, 990, 1))

    def test_wb_collector_exposes_daily_partition(self):
        from erp.collectors import collect_wb

        payload = {
            "identity": "Росточек",
            "matched": [{"sku": "SKU-1", "nmId": 123, "c": 3, "e": 900, "g": 30}],
            "daily": [
                {"date": "2026-10-01", "sku": "SKU-1", "nmId": 123, "c": 1, "e": 300, "g": 10},
                {"date": "2026-10-02", "sku": "SKU-1", "nmId": 123, "c": 2, "e": 600, "g": 20},
            ],
            "unmatched": [],
            "cards": 1,
            "promotionIds": 1,
        }
        with patch.dict(os.environ, {"WB_API_TOKEN": "test"}), patch(
            "erp.collectors._run", return_value=payload
        ):
            result = collect_wb("2026-10-01", "2026-10-02", ["SKU-1"])

        self.assertEqual(result["daily_items"]["2026-10-01"]["SKU-1"]["orders"], 1)
        self.assertEqual(result["daily_items"]["2026-10-02"]["SKU-1"]["sales"], 600)

    def test_wb_collector_labels_supplier_orders_fallback(self):
        from erp.collectors import collect_wb

        payload = {
            "identity": "Росточек",
            "matched": [],
            "daily": [
                {
                    "date": "2026-10-01",
                    "sku": "SKU-1",
                    "nmId": 123,
                    "c": 1,
                    "e": 299,
                    "g": 0,
                    "source": "supplier-orders",
                }
            ],
            "unmatched": [],
            "cards": 1,
            "promotionIds": 0,
            "salesSource": "supplier-orders",
            "salesWarning": "invalid start day",
        }
        with patch.dict(os.environ, {"WB_API_TOKEN": "test"}), patch(
            "erp.collectors._run", return_value=payload
        ):
            result = collect_wb("2026-10-01", "2026-10-01", ["SKU-1"])

        item = result["daily_items"]["2026-10-01"]["SKU-1"]
        self.assertEqual(item["orders"], 1)
        self.assertIn("supplier/orders", item["note"])
        self.assertEqual(result["raw_summary"]["salesSource"], "supplier-orders")

    def test_wb_collector_preserves_ad_spend_when_fullstats_failed(self):
        from erp.collectors import collect_wb

        payload = {
            "identity": "Росточек",
            "matched": [{"sku": "SKU-1", "nmId": 123, "c": 2, "e": 600, "g": None}],
            "daily": [
                {"date": "2026-10-21", "sku": "SKU-1", "nmId": 123, "c": 2, "e": 600, "g": None}
            ],
            "unmatched": [],
            "cards": 1,
            "promotionIds": 52,
            "adsState": "failed",
            "adsError": "WB HTTP 429",
        }
        with patch.dict(os.environ, {"WB_API_TOKEN": "test"}), patch(
            "erp.collectors._run", return_value=payload
        ):
            result = collect_wb("2026-10-21", "2026-10-21", ["SKU-1"])

        item = result["daily_items"]["2026-10-21"]["SKU-1"]
        self.assertIsNone(item["ad_spend"])
        self.assertIn("保留原值", item["note"])
        self.assertEqual(result["ads_state"], "failed")
        self.assertEqual(result["ads_error"], "WB HTTP 429")

    def test_wb_fullstats_batches_at_api_limit(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "WbCollector.ps1"
        source = script.read_text(encoding="utf-8")

        self.assertIn("$i+=50", source)
        self.assertIn("$i+49", source)
        self.assertNotIn("$i+=100", source)

    def test_wb_json_is_read_as_utf8_under_windows_powershell(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "WbCollector.ps1"
        source = script.read_text(encoding="utf-8")

        self.assertIn(
            "Get-Content -Raw -Encoding UTF8 -LiteralPath $tmp.FullName",
            source,
        )
        self.assertIn("[System.IO.File]::WriteAllText", source)
        self.assertIn("'--data-binary'", source)
        self.assertNotIn("@('--data-raw',$BodyJson)", source)
        self.assertIn("nmIds=$batchIds", source)
        self.assertNotIn("nmIds=@($ids[$i..$last])", source)
        self.assertIn("$funnel += @(Expand-JsonArray -Value $batch)", source)

        wrapper = Path(__file__).resolve().parents[1] / "scripts" / "Run-WbCollector.ps1"
        wrapper_source = wrapper.read_text(encoding="utf-8")
        self.assertIn("$parsedWanted | ForEach-Object { [string]$_ }", wrapper_source)
        self.assertNotIn("$wanted = @($WantedJson | ConvertFrom-Json)", wrapper_source)

    def test_wb_sync_prioritizes_managed_skus_and_tolerates_unmanaged_rate_limit(self):
        from erp.db import connect, transaction
        from erp.sync import sync_platform

        with transaction() as conn:
            conn.execute(
                """INSERT INTO skus
                   (account_id,internal_sku,platform_sku,name,managed)
                   VALUES(2,'WB-UNMANAGED-LATE','WB-UNMANAGED-LATE','未纳入商品',0)"""
            )

        seen_order = []

        def fake_collect(start, end, platform_skus, account):
            seen_order.extend(platform_skus)
            daily = {
                "2026-10-01": {
                    sku: {"units": 1, "orders": 1, "sales": 200, "ad_spend": 0}
                    for sku in platform_skus
                    if sku != "WB-UNMANAGED-LATE"
                }
            }
            return {
                "identity": account["identity_expected"],
                "items": {},
                "daily_items": daily,
                "unmatched": [],
                "rate_limited_skus": ["WB-UNMANAGED-LATE"],
                "sales_rate_limited": True,
                "raw_summary": {"salesRateLimited": True, "rateLimitedSkus": ["WB-UNMANAGED-LATE"]},
            }

        with patch("erp.sync.collect_wb", side_effect=fake_collect):
            run_id = sync_platform("2026-10-01", "2026-10-01", "wb")

        self.assertEqual(seen_order[-1], "WB-UNMANAGED-LATE")
        with connect() as conn:
            run = conn.execute(
                "SELECT status,failed FROM sync_runs WHERE id=?", (run_id,)
            ).fetchone()
        self.assertEqual(run["status"], "success")
        self.assertEqual(run["failed"], 0)


if __name__ == "__main__":
    unittest.main()
