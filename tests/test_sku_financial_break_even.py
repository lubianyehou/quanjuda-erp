import os
import tempfile
import unittest
from pathlib import Path


class SkuFinancialBreakEvenTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["ERP_DB_PATH"] = str(Path(self.tmp.name) / "test.db")
        from erp.db import init_db

        init_db()

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("ERP_DB_PATH", None)

    def _prepare_wb_financials(self):
        from erp.db import transaction

        with transaction() as conn:
            sku = conn.execute(
                """SELECT s.id,s.platform_sku FROM skus s JOIN accounts a ON a.id=s.account_id
                   WHERE a.platform='wb' ORDER BY s.id LIMIT 1"""
            ).fetchone()
            sku_id = int(sku["id"])
            conn.execute("DELETE FROM cost_items WHERE sku_id=?", (sku_id,))
            for category, label, amount in (
                ("purchase", "进货价", 10),
                ("international_freight", "头程运费", 5),
                ("outbound_fee", "出库费", 100),
            ):
                conn.execute(
                    """INSERT INTO cost_items
                       (sku_id,category,label,amount,currency,allocation_method,effective_from)
                       VALUES(?,?,?,?, 'CNY','per_unit','2026-01-01')""",
                    (sku_id, category, label, amount),
                )
            conn.execute(
                """INSERT INTO cost_items
                   (sku_id,category,label,amount,currency,allocation_method,effective_from)
                   VALUES(?, 'tariff','关税',50,'RUB','percentage_of_sale','2026-01-01')""",
                (sku_id,),
            )
            conn.execute(
                """INSERT INTO daily_metrics
                   (date,sku_id,units,orders,sales,sales_currency,ad_spend,ad_currency,
                    source_status)
                   VALUES('2026-11-01',?,2,2,2000,'RUB',500,'RUB','success')""",
                (sku_id,),
            )
        return sku_id, str(sku["platform_sku"])

    def test_sku_list_break_even_excludes_ads_outbound_and_tariff(self):
        from erp.costs import exchange_rate
        from erp.db import connect
        from erp.financial import import_wb_financial_rows
        from server import _list_skus

        sku_id, code = self._prepare_wb_financials()
        import_wb_financial_rows(
            2,
            [
                {
                    "rrdId": 1,
                    "rrDate": "2026-11-01",
                    "vendorCode": code,
                    "currency": "RUB",
                    "sellerOperName": "Продажа",
                    "docTypeName": "Продажа",
                    "quantity": 2,
                    "retailPriceWithDisc": 1000,
                    "forPay": 1600,
                    "retailAmount": 2000,
                },
                {
                    "rrdId": 2,
                    "rrDate": "2026-11-01",
                    "vendorCode": code,
                    "currency": "RUB",
                    "sellerOperName": "Доставка",
                    "deliveryService": 100,
                    "penalty": 20,
                },
            ],
            "2026-11-01",
            "2026-11-01",
        )
        with connect() as conn:
            fx = exchange_rate(conn, "CNY", "RUB", "2026-11-01")
        expected = (120 + (10 + 5) * fx * 2) / 0.8 / 2
        row = next(item for item in _list_skus({}) if int(item["id"]) == sku_id)
        self.assertEqual(row["financial_break_even_status"], "complete")
        self.assertAlmostEqual(row["financial_break_even_price"], round(expected, 2), places=2)
        self.assertIn(
            "不含推广费、出库费和海外仓杂费+店铺维度费用",
            row["financial_break_even_note"],
        )

    def test_sku_list_does_not_turn_missing_financial_data_into_zero(self):
        from server import _list_skus

        missing = next(item for item in _list_skus({}) if item["platform"] == "wb")
        self.assertIsNone(missing["financial_break_even_price"])
        self.assertEqual(missing["financial_break_even_status"], "unavailable")

    def test_ozon_impossible_financial_retention_is_not_displayed(self):
        from erp.db import transaction
        from server import _list_skus

        with transaction() as conn:
            sku = conn.execute(
                """SELECT s.id FROM skus s JOIN accounts a ON a.id=s.account_id
                   WHERE a.platform='ozon' ORDER BY s.id LIMIT 1"""
            ).fetchone()
            sku_id = int(sku["id"])
            conn.execute("DELETE FROM cost_items WHERE sku_id=?", (sku_id,))
            for category, amount in (("purchase", 10), ("international_freight", 5)):
                conn.execute(
                    """INSERT INTO cost_items
                       (sku_id,category,label,amount,currency,allocation_method,effective_from)
                       VALUES(?,?,?,?,'RUB','per_unit','2026-01-01')""",
                    (sku_id, category, category, amount),
                )
            conn.execute(
                """INSERT INTO financial_metrics
                   (date,sku_id,sale_units,return_units,realized_units,settlement_revenue,sales,
                    logistics,storage,acceptance,penalties,deductions,other_adjustments,ad_spend,
                    fixed_cost,platform_fees,total_cost,actual_profit,currency,cost_status,
                    source_status,source_note)
                   VALUES('2026-11-01',?,1,0,1,130,100,0,0,0,0,0,0,0,
                          15,0,15,115,'RUB','complete','success','test')""",
                (sku_id,),
            )

        row = next(item for item in _list_skus({}) if int(item["id"]) == sku_id)
        self.assertIsNone(row["financial_break_even_price"])
        self.assertEqual(row["financial_break_even_status"], "invalid_financial_data")
        self.assertIn("高于100%", row["financial_break_even_note"])

    def test_sku_page_exposes_financial_break_even_column(self):
        root = Path(__file__).resolve().parents[1]
        html = (root / "static" / "index.html").read_text(encoding="utf-8")
        script = (root / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn("财务保本价", html)
        self.assertIn("financial_break_even_price", script)
        self.assertIn("不含推广/出库", script)
        self.assertIn("财务数据异常", script)


if __name__ == "__main__":
    unittest.main()
