import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class FloatingRateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["ERP_DB_PATH"] = str(Path(self.tmp.name) / "test.db")
        from erp.db import init_db

        init_db()

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("ERP_DB_PATH", None)

    def test_sync_latest_rates_applies_spread_and_preserves_manual(self):
        from erp.costs import exchange_rate
        from erp.db import connect, transaction
        from erp.rates import sync_latest_rates

        fake_live = {
            "provider": "er_api",
            "provider_label": "国际市场(ER-API)",
            "as_of": "2026-12-03",
            "rates": {"RUB": 12.5, "KZT": 68.0, "USD": 0.14},
        }
        with transaction() as conn:
            conn.execute(
                """INSERT INTO exchange_rates
                   (base_currency,quote_currency,rate,effective_from,source,locked,note)
                   VALUES('CNY','KZT',70.0,'2026-12-03','manual',1,'手工锁定')"""
            )

        with patch("erp.rates.fetch_live_rates", return_value=fake_live):
            result = sync_latest_rates(
                target_date="2026-12-03", spread_percent=2.0, recalculate=False
            )

        self.assertEqual(result["skipped_manual"], ["KZT"])
        written_quotes = {item["quote_currency"]: item["rate"] for item in result["written"]}
        self.assertAlmostEqual(written_quotes["RUB"], 12.75, places=6)
        self.assertAlmostEqual(written_quotes["USD"], 0.1428, places=6)

        with connect() as conn:
            self.assertAlmostEqual(exchange_rate(conn, "CNY", "RUB", "2026-12-03"), 12.75, places=6)
            self.assertAlmostEqual(exchange_rate(conn, "CNY", "KZT", "2026-12-03"), 70.0, places=6)
            # Historical dates before 2026-12-03 still use the historical rate.
            self.assertAlmostEqual(exchange_rate(conn, "CNY", "RUB", "2026-11-30"), 1 / 0.0779, places=4)

    def test_fetch_live_rates_falls_back_to_second_provider(self):
        from erp.rates import fetch_live_rates

        backup_payload = {
            "provider": "cbr",
            "provider_label": "俄罗斯央行(CBR)",
            "as_of": "2026-12-03",
            "rates": {"RUB": 12.43, "KZT": 68.2, "USD": 0.15},
        }
        with patch("erp.rates._fetch_er_api", side_effect=TimeoutError("timeout")), patch(
            "erp.rates._fetch_cbr", return_value=backup_payload
        ):
            fetched = fetch_live_rates("auto")

        self.assertEqual(fetched["provider"], "cbr")
        self.assertAlmostEqual(fetched["rates"]["RUB"], 12.43)

    def test_same_day_auto_rate_updates_when_spread_changes(self):
        from erp.costs import exchange_rate
        from erp.db import connect
        from erp.rates import sync_latest_rates

        fake_live = {
            "provider": "cbr",
            "provider_label": "俄罗斯央行(CBR)",
            "as_of": "2026-12-03",
            "rates": {"RUB": 12.4, "KZT": 68.0, "USD": 0.15},
        }
        with patch("erp.rates.fetch_live_rates", return_value=fake_live):
            sync_latest_rates(target_date="2026-12-03", spread_percent=0.0, recalculate=False)
            sync_latest_rates(target_date="2026-12-03", spread_percent=1.5, recalculate=False)

        with connect() as conn:
            self.assertAlmostEqual(exchange_rate(conn, "CNY", "RUB", "2026-12-03"), 12.586, places=6)

    def test_dashboard_totals_cny_combines_multiple_currencies(self):
        from erp.db import transaction
        from server import _dashboard

        with transaction() as conn:
            conn.execute(
                """INSERT INTO exchange_rates
                   (base_currency,quote_currency,rate,effective_from,source,locked)
                   VALUES('CNY','RUB',10.0,'2026-12-03','manual',1)"""
            )
            acc_cny = int(
                conn.execute(
                    "INSERT INTO accounts(platform,name,settlement_currency) VALUES('wb','CNY店','CNY')"
                ).lastrowid
            )
            sku_cny = int(
                conn.execute(
                    """INSERT INTO skus(account_id,internal_sku,platform_sku,name,managed)
                       VALUES(?,'CNY-1','CNY-1','人民币商品',1)""",
                    (acc_cny,),
                ).lastrowid
            )
            sku_rub = int(
                conn.execute(
                    """SELECT s.id FROM skus s JOIN accounts a ON a.id=s.account_id
                       WHERE a.settlement_currency='RUB' ORDER BY s.id LIMIT 1"""
                ).fetchone()["id"]
            )
            conn.execute(
                """INSERT INTO daily_metrics
                   (date,sku_id,units,orders,sales,sales_currency,ad_spend,ad_currency,
                    unit_cost,total_cost,profit,profit_currency,cost_status,source_status)
                   VALUES('2026-12-03',?,2,2,1000,'RUB',50,'RUB',300,600,350,'RUB','complete','success')""",
                (sku_rub,),
            )
            conn.execute(
                """INSERT INTO daily_metrics
                   (date,sku_id,units,orders,sales,sales_currency,ad_spend,ad_currency,
                    unit_cost,total_cost,profit,profit_currency,cost_status,source_status)
                   VALUES('2026-12-03',?,3,3,300,'CNY',20,'CNY',60,180,100,'CNY','complete','success')""",
                (sku_cny,),
            )

        res = _dashboard({"start": ["2026-12-03"], "end": ["2026-12-03"]})
        cny = res["totals_cny"]
        # 1000 RUB / 10 + 300 CNY = 400 CNY; ad 5 + 20 = 25; cost 60 + 180 = 240; profit 35 + 100 = 135
        self.assertEqual(cny["units"], 5.0)
        self.assertEqual(cny["sales"], 400.0)
        self.assertEqual(cny["ad_spend"], 25.0)
        self.assertEqual(cny["total_cost"], 240.0)
        self.assertEqual(cny["unit_cost"], 48.0)
        self.assertEqual(cny["profit_cny"], 135.0)
        self.assertEqual(cny["profit_rate"], 33.75)

    def test_sales_only_still_includes_zero_sales_ad_spend_in_totals(self):
        from erp.db import transaction
        from server import _dashboard

        with transaction() as conn:
            conn.execute(
                """INSERT INTO exchange_rates
                   (base_currency,quote_currency,rate,effective_from,source,locked)
                   VALUES('CNY','RUB',10.0,'2026-12-06','manual',1)"""
            )
            acc = int(
                conn.execute(
                    "INSERT INTO accounts(platform,name,settlement_currency) VALUES('wb','测试跨境','CNY')"
                ).lastrowid
            )
            sku_sold = int(
                conn.execute(
                    """INSERT INTO skus(account_id,internal_sku,platform_sku,name,managed)
                       VALUES(?,'S1','S1','有销量商品',1)""",
                    (acc,),
                ).lastrowid
            )
            sku_zero_ad = int(
                conn.execute(
                    """INSERT INTO skus(account_id,internal_sku,platform_sku,name,managed)
                       VALUES(?,'S2','S2','无销量有推广商品',1)""",
                    (acc,),
                ).lastrowid
            )
            sku_zero_nocost = int(
                conn.execute(
                    """INSERT INTO skus(account_id,internal_sku,platform_sku,name,managed)
                       VALUES(?,'S3','S3','无销量无成本有推广商品',1)""",
                    (acc,),
                ).lastrowid
            )
            conn.execute(
                """INSERT INTO daily_metrics
                   (date,sku_id,units,orders,sales,sales_currency,ad_spend,ad_currency,
                    unit_cost,total_cost,profit,profit_currency,cost_status,source_status)
                   VALUES('2026-12-06',?,2,2,200,'CNY',20,'CNY',50,100,80,'CNY','complete','success')""",
                (sku_sold,),
            )
            conn.execute(
                """INSERT INTO daily_metrics
                   (date,sku_id,units,orders,sales,sales_currency,ad_spend,ad_currency,
                    unit_cost,total_cost,profit,profit_currency,cost_status,source_status)
                   VALUES('2026-12-06',?,0,0,0,'CNY',15,'CNY',50,0,-15,'CNY','complete','success')""",
                (sku_zero_ad,),
            )
            # Zero-sales SKU with missing unit cost (profit=NULL) still spent 10 CNY on ads
            conn.execute(
                """INSERT INTO daily_metrics
                   (date,sku_id,units,orders,sales,sales_currency,ad_spend,ad_currency,
                    unit_cost,total_cost,profit,profit_currency,cost_status,source_status)
                   VALUES('2026-12-06',?,0,0,0,'CNY',10,'CNY',NULL,NULL,NULL,'CNY','missing','success')""",
                (sku_zero_nocost,),
            )

        res = _dashboard(
            {
                "start": ["2026-12-06"],
                "end": ["2026-12-06"],
                "account_ids": [str(acc)],
                "sales_only": ["1"],
            }
        )
        # Only the sold SKU is shown in rows
        self.assertEqual(len(res["rows"]), 1)
        self.assertEqual(res["rows"][0]["platform_sku"], "S1")
        # Totals include ad spend and negative profit from both zero-sales SKUs
        cny = res["totals_cny"]
        self.assertEqual(res["hidden_zero_sales_cost_rows"], 2)
        self.assertEqual(cny["hidden_zero_sales_cost_rows"], 2)
        self.assertEqual(cny["units"], 2.0)
        self.assertEqual(cny["sales"], 200.0)
        self.assertEqual(cny["ad_spend"], 45.0)
        self.assertEqual(cny["profit_cny"], 55.0)
        self.assertEqual(cny["profit_rate"], 27.5)


if __name__ == "__main__":
    unittest.main()
