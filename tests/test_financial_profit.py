import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class FinancialProfitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["ERP_DB_PATH"] = str(Path(self.tmp.name) / "test.db")
        from erp.db import init_db

        init_db()

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("ERP_DB_PATH", None)

    def _prepare_sku(self, day="2026-11-01"):
        from erp.costs import recalculate_range
        from erp.db import transaction

        with transaction() as conn:
            sku = conn.execute(
                "SELECT id FROM skus WHERE account_id=2 ORDER BY id LIMIT 1"
            ).fetchone()
            sku_id = int(sku["id"])
            conn.execute("DELETE FROM cost_items WHERE sku_id=?", (sku_id,))
            conn.execute(
                """INSERT INTO cost_items
                   (sku_id,category,label,amount,currency,allocation_method,effective_from)
                   VALUES(?, 'purchase','进货价',10,'CNY','per_unit','2026-01-01')""",
                (sku_id,),
            )
            conn.execute(
                """INSERT INTO cost_items
                   (sku_id,category,label,amount,currency,allocation_method,effective_from)
                   VALUES(?, 'international_freight','头程',5,'CNY','per_unit','2026-01-01')""",
                (sku_id,),
            )
            conn.execute(
                """INSERT INTO cost_items
                   (sku_id,category,label,amount,currency,allocation_method,effective_from)
                   VALUES(?, 'commission','预估佣金',35,'RUB','percentage_of_sale','2026-01-01')""",
                (sku_id,),
            )
            conn.execute(
                """INSERT INTO daily_metrics
                   (date,sku_id,units,orders,sales,sales_currency,ad_spend,ad_currency,
                    source_status)
                   VALUES(?,?,2,2,2000,'RUB',50,'RUB','success')
                   ON CONFLICT(date,sku_id) DO UPDATE SET ad_spend=50""",
                (day, sku_id),
            )
            code = conn.execute(
                "SELECT platform_sku FROM skus WHERE id=?", (sku_id,)
            ).fetchone()["platform_sku"]
            recalculate_range(conn, day, day, "wb")
        return sku_id, code

    def test_actual_profit_uses_settlement_and_does_not_double_charge_commission(self):
        from erp.costs import exchange_rate
        from erp.db import connect
        from erp.financial import import_wb_financial_rows

        sku_id, code = self._prepare_sku()
        rows = [
            {
                "rrdId": 1,
                "rrDate": "2026-11-01",
                "vendorCode": code,
                "currency": "RUB",
                "sellerOperName": "Продажа",
                "docTypeName": "Продажа",
                "quantity": 2,
                "forPay": 1600,
                "retailAmount": 2000,
            },
            {
                "rrdId": 2,
                "rrDate": "2026-11-01",
                "vendorCode": code,
                "currency": "RUB",
                "sellerOperName": "Возврат",
                "docTypeName": "Возврат",
                "quantity": 1,
                "forPay": 800,
                "retailAmount": 1000,
            },
            {
                "rrdId": 3,
                "rrDate": "2026-11-01",
                "vendorCode": code,
                "currency": "RUB",
                "sellerOperName": "Доставка",
                "deliveryService": 100,
            },
            {
                "rrdId": 4,
                "rrDate": "2026-11-01",
                "vendorCode": code,
                "currency": "RUB",
                "sellerOperName": "Штраф",
                "penalty": 20,
            },
        ]
        result = import_wb_financial_rows(2, rows, "2026-11-01", "2026-11-01")
        self.assertEqual(result["matched"], 1)
        with connect() as conn:
            metric = conn.execute(
                "SELECT * FROM financial_metrics WHERE date='2026-11-01' AND sku_id=?",
                (sku_id,),
            ).fetchone()
            cny_to_rub = exchange_rate(conn, "CNY", "RUB", "2026-11-01")
        expected_fixed = 15 * cny_to_rub
        expected_profit = 800 - 100 - 20 - 50 - expected_fixed
        self.assertEqual(metric["realized_units"], 1)
        self.assertEqual(metric["settlement_revenue"], 800)
        self.assertAlmostEqual(metric["fixed_cost"], expected_fixed, places=5)
        self.assertAlmostEqual(metric["actual_profit"], expected_profit, places=5)
        self.assertEqual(metric["cost_status"], "complete")

    def test_unreported_financial_day_stays_unsettled_not_zero(self):
        from erp.db import connect
        from erp.financial import import_wb_financial_rows

        sku_id, _ = self._prepare_sku("2026-11-02")
        import_wb_financial_rows(2, [], "2026-11-02", "2026-11-02")
        with connect() as conn:
            metric = conn.execute(
                "SELECT source_status,actual_profit FROM financial_metrics WHERE date='2026-11-02' AND sku_id=?",
                (sku_id,),
            ).fetchone()
        self.assertEqual(metric["source_status"], "unsettled")
        self.assertIsNone(metric["actual_profit"])

    def test_dashboard_has_independent_financial_basis(self):
        from erp.financial import import_wb_financial_rows
        from server import _dashboard

        _, code = self._prepare_sku()
        import_wb_financial_rows(
            2,
            [
                {
                    "rrdId": 10,
                    "rrDate": "2026-11-01",
                    "vendorCode": code,
                    "currency": "RUB",
                    "sellerOperName": "Продажа",
                    "docTypeName": "Продажа",
                    "quantity": 1,
                    "forPay": 900,
                    "retailAmount": 1000,
                }
            ],
            "2026-11-01",
            "2026-11-01",
        )
        result = _dashboard(
            {
                "start": ["2026-11-01"],
                "end": ["2026-11-01"],
                "basis": ["financial"],
                "account_ids": ["2"],
            }
        )
        self.assertEqual(result["basis"], "financial")
        self.assertEqual(result["supported_platforms"], ["wb", "ozon"])
        row = next(item for item in result["rows"] if item["platform_sku"] == code)
        self.assertIsNotNone(row["profit"])
        self.assertIsNotNone(row["profit_cny"])
        self.assertEqual(row["fee_comparison"]["status"], "complete")
        self.assertAlmostEqual(row["fee_comparison"]["erp_rate"], 35.0)
        self.assertAlmostEqual(row["fee_comparison"]["actual_rate"], 10.0)
        self.assertAlmostEqual(row["fee_comparison"]["gap_pp"], -25.0)

    def test_partial_period_still_shows_settled_profit_amount(self):
        from erp.costs import recalculate_range
        from erp.db import transaction
        from erp.financial import import_wb_financial_rows
        from server import _dashboard

        sku_id, code = self._prepare_sku("2026-11-01")
        with transaction() as conn:
            conn.execute(
                """INSERT INTO daily_metrics
                   (date,sku_id,units,orders,sales,sales_currency,ad_spend,ad_currency,
                    source_status)
                   VALUES('2026-11-02',?,1,1,1000,'RUB',0,'RUB','success')""",
                (sku_id,),
            )
            recalculate_range(conn, "2026-11-02", "2026-11-02", "wb")
        import_wb_financial_rows(
            2,
            [
                {
                    "rrdId": 20,
                    "rrDate": "2026-11-01",
                    "vendorCode": code,
                    "currency": "RUB",
                    "sellerOperName": "Продажа",
                    "docTypeName": "Продажа",
                    "quantity": 1,
                    "forPay": 900,
                    "retailAmount": 1000,
                }
            ],
            "2026-11-01",
            "2026-11-01",
        )
        import_wb_financial_rows(2, [], "2026-11-02", "2026-11-02")

        result = _dashboard(
            {
                "start": ["2026-11-01"],
                "end": ["2026-11-02"],
                "basis": ["financial"],
                "account_ids": ["2"],
            }
        )
        row = next(item for item in result["rows"] if item["platform_sku"] == code)
        self.assertEqual(row["source_status"], "partial")
        self.assertIsNotNone(row["profit"])
        self.assertIsNotNone(row["profit_cny"])
        self.assertIsNotNone(row["profit_rate"])
        self.assertIsNotNone(result["totals_by_currency"]["RUB"]["profit_cny"])
        self.assertEqual(result["profit_amount_scope"], "settled_only")

    def test_fee_comparison_positive_gap_means_erp_underestimated(self):
        from server import _fee_comparison

        comparison = _fee_comparison(
            "wb",
            {
                "sales": 1000,
                "settlement_revenue": 800,
                "logistics": 0,
                "storage": 0,
                "acceptance": 0,
                "penalties": 0,
                "deductions": 0,
                "other_adjustments": 0,
                "sales_currency": "RUB",
            },
            {
                "sales": 1000,
                "covered_rows": 1,
                "parts": {
                    "selling": 100,
                    "logistics": 0,
                    "storage": 0,
                    "acceptance": 0,
                    "penalty": 0,
                    "other": 0,
                },
            },
        )
        self.assertEqual(comparison["status"], "complete")
        self.assertAlmostEqual(comparison["gap_pp"], 10.0)
        self.assertAlmostEqual(comparison["gap_amount"], 100.0)

    def test_fee_comparison_fixed_last_mile_is_converted_to_sales_rate(self):
        from server import _fee_comparison

        comparison = _fee_comparison(
            "wb",
            {
                "sales": 1000,
                "settlement_revenue": 1000,
                "logistics": 100,
                "storage": 0,
                "acceptance": 0,
                "penalties": 0,
                "deductions": 0,
                "other_adjustments": 0,
                "sales_currency": "RUB",
            },
            {
                "sales": 1000,
                "covered_rows": 1,
                "parts": {
                    "selling": 0,
                    "logistics": 200,
                    "storage": 0,
                    "acceptance": 0,
                    "penalty": 0,
                    "other": 0,
                },
            },
        )
        logistics = next(part for part in comparison["parts"] if part["key"] == "logistics")
        self.assertAlmostEqual(logistics["erp_rate"], 20.0)
        self.assertAlmostEqual(logistics["actual_rate"], 10.0)
        self.assertAlmostEqual(logistics["gap_pp"], -10.0)

    def test_fee_comparison_without_estimated_breakdown_is_unavailable(self):
        from server import _fee_comparison

        comparison = _fee_comparison(
            "wb", {"sales": 1000, "sales_currency": "RUB"}, None
        )
        self.assertEqual(comparison["status"], "unavailable")
        self.assertEqual(comparison["parts"], [])

    def test_financial_controls_are_exposed_in_dashboard(self):
        root = Path(__file__).resolve().parents[1]
        html = (root / "static" / "index.html").read_text(encoding="utf-8")
        script = (root / "static" / "app.js").read_text(encoding="utf-8")
        server = (root / "server.py").read_text(encoding="utf-8")
        self.assertIn('id="dashBasis"', html)
        self.assertIn('value="financial"', html)
        self.assertIn("财务实际利润", script)
        self.assertIn("settlement_revenue", script)
        self.assertIn('id="feeCompareDialog"', html)
        self.assertIn("feeComparisonCell", script)
        self.assertIn("差异=财务实际费率－ERP预计费率", server)
        self.assertIn('name="force_refresh"', html)
        self.assertIn("cache_hit_days", script)
        self.assertIn('body.get("force_refresh", False)', server)
        self.assertIn("profitAvailable", script)
        self.assertIn("人民币利润按已结算且汇率可用部分汇总", script)

    def test_wb_sync_can_update_financials_without_overwriting_sales_result(self):
        from erp.db import connect
        from erp.sync import sync_platform

        finance_result = {
            "accounts": [
                {
                    "account_id": 2,
                    "store_name": "Росточек",
                    "status": "success",
                    "matched": 3,
                    "incomplete_cost": 1,
                }
            ]
        }
        with patch("erp.sync._sync_wb_range", return_value=(3, 3, 0)), patch(
            "erp.sync.sync_wb_financial_accounts", return_value=finance_result
        ) as financial_sync:
            run_id = sync_platform(
                "2026-11-01", "2026-11-01", "wb", include_financial=True
            )
        financial_sync.assert_called_once()
        with connect() as conn:
            run = conn.execute(
                "SELECT status,success,details_json FROM sync_runs WHERE id=?", (run_id,)
            ).fetchone()
        self.assertEqual(run["status"], "success")
        self.assertEqual(run["success"], 3)
        self.assertIn('"financial"', run["details_json"])


if __name__ == "__main__":
    unittest.main()
