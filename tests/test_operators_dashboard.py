import os
import tempfile
import unittest
from pathlib import Path


class OperatorDashboardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["ERP_DB_PATH"] = str(Path(self.tmp.name) / "test.db")
        from erp.db import init_db
        init_db()

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("ERP_DB_PATH", None)

    def test_legacy_operator_migrates_and_assignment_round_trips(self):
        from erp.db import connect, transaction
        with connect() as conn:
            operator = conn.execute("SELECT id,name FROM operators WHERE name='孙顺吉'").fetchone()
            self.assertIsNotNone(operator)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM skus WHERE operator_id=?", (operator["id"],)).fetchone()[0], 39)
        with transaction() as conn:
            new_id = conn.execute("INSERT INTO operators(name) VALUES('验收运营')").lastrowid
            sku_id = conn.execute("SELECT id FROM skus ORDER BY id LIMIT 1").fetchone()[0]
            conn.execute("UPDATE skus SET operator_id=?,operator='验收运营' WHERE id=?", (new_id, sku_id))
        with connect() as conn:
            row = conn.execute("SELECT o.name FROM skus s JOIN operators o ON o.id=s.operator_id WHERE s.id=?", (sku_id,)).fetchone()
            self.assertEqual(row["name"], "验收运营")

    def test_dashboard_groups_by_operator_without_mixing_currency(self):
        from server import _dashboard
        result = _dashboard({"start": ["2026-10-13"], "end": ["2026-10-13"], "group_by": ["operator"]})
        currencies = {row["sales_currency"] for row in result["rows"]}
        self.assertIn("RUB", currencies)
        self.assertIn("KZT", currencies)
        self.assertEqual(result["group_by"], "operator")

    def test_dashboard_multi_select_filters(self):
        from server import _dashboard
        wb_only = _dashboard(
            {"start": ["2026-10-13"], "end": ["2026-10-13"], "platforms": ["wb"]}
        )
        self.assertTrue(wb_only["rows"])
        self.assertEqual({row["platform"] for row in wb_only["rows"]}, {"wb"})
        none = _dashboard(
            {"start": ["2026-10-13"], "end": ["2026-10-13"], "platforms": ["__none__"]}
        )
        self.assertEqual(none["rows"], [])

    def test_dashboard_operator_and_sales_filters(self):
        from erp.db import connect
        from server import _dashboard
        with connect() as conn:
            operator_id = conn.execute("SELECT id FROM operators WHERE name='孙顺吉'").fetchone()[0]
        filtered = _dashboard(
            {
                "start": ["2026-10-13"],
                "end": ["2026-10-13"],
                "operator_ids": [str(operator_id)],
                "sales_only": ["1"],
            }
        )
        self.assertTrue(filtered["rows"])
        self.assertEqual({row["operator_id"] for row in filtered["rows"]}, {operator_id})
        self.assertTrue(all(row["units"] > 0 for row in filtered["rows"]))

    def test_sku_scope_filters_by_named_operator_or_unassigned(self):
        from erp.db import connect, transaction
        from server import _list_skus

        with transaction() as conn:
            operator_id = conn.execute(
                "SELECT id FROM operators WHERE name='孙顺吉'"
            ).fetchone()[0]
            unassigned_id = conn.execute(
                "SELECT id FROM skus ORDER BY id DESC LIMIT 1"
            ).fetchone()[0]
            conn.execute(
                "UPDATE skus SET operator_id=NULL,operator=NULL WHERE id=?",
                (unassigned_id,),
            )
        assigned = _list_skus({"operator_id": [str(operator_id)]})
        unassigned = _list_skus({"operator_id": ["unassigned"]})
        self.assertTrue(assigned)
        self.assertTrue(unassigned)
        self.assertEqual({row["operator_id"] for row in assigned}, {operator_id})
        self.assertEqual({row["operator_id"] for row in unassigned}, {None})

    def test_sku_scope_page_uses_operator_filter_not_my_operation(self):
        root = Path(__file__).resolve().parents[1]
        html = (root / "static" / "index.html").read_text(encoding="utf-8")
        script = (root / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn('id="skuOperatorFilter"', html)
        self.assertNotIn('id="skuManaged"', html)
        self.assertNotIn("我运营", html)
        self.assertIn("operator_id:$('#skuOperatorFilter').value", script)

    def test_dashboard_defaults_to_sunshunji_and_sales_only(self):
        root = Path(__file__).resolve().parents[1]
        html = (root / "static" / "index.html").read_text(encoding="utf-8")
        script = (root / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn('id="dashSalesOnly" checked', html)
        self.assertIn("item.label==='孙顺吉'", script)
        self.assertIn("$('#dashSalesOnly').checked=true", script)

    def test_reserved_unassigned_operator_is_merged_into_null(self):
        from erp.db import connect, init_db, transaction

        with transaction() as conn:
            operator_id = conn.execute(
                "INSERT INTO operators(name) VALUES('待分配')"
            ).lastrowid
            sku_id = conn.execute("SELECT id FROM skus ORDER BY id LIMIT 1").fetchone()[0]
            conn.execute(
                "UPDATE skus SET operator='待分配',operator_id=? WHERE id=?",
                (operator_id, sku_id),
            )

        init_db()

        with connect() as conn:
            self.assertIsNone(
                conn.execute(
                    "SELECT id FROM operators WHERE name='待分配'"
                ).fetchone()
            )
            sku = conn.execute(
                "SELECT operator,operator_id FROM skus WHERE id=?", (sku_id,)
            ).fetchone()
            self.assertIsNone(sku["operator"])
            self.assertIsNone(sku["operator_id"])

    def test_dashboard_totals_keep_rub_and_kzt_separate(self):
        from server import _dashboard
        result = _dashboard({"start": ["2026-10-13"], "end": ["2026-10-13"]})
        self.assertIn("RUB", result["totals_by_currency"])
        self.assertIn("KZT", result["totals_by_currency"])

    def test_dashboard_profit_is_also_available_in_cny(self):
        from erp.costs import exchange_rate, recalculate_range
        from erp.db import connect, transaction
        from server import _dashboard
        with transaction() as conn:
            recalculate_range(conn, "2026-10-13", "2026-10-13")
        result = _dashboard({"start": ["2026-10-13"], "end": ["2026-10-13"]})
        row = next(item for item in result["rows"] if item["profit"] is not None and item["sales_currency"] == "RUB")
        with connect() as conn:
            rate = exchange_rate(conn, "RUB", "CNY", row["date"])
        self.assertAlmostEqual(row["profit_cny"], round(row["profit"] * rate, 2))
        self.assertIsNotNone(result["totals_by_currency"]["RUB"]["profit_cny"])

    def test_dashboard_does_not_treat_missing_cost_as_complete_profit(self):
        from erp.db import transaction
        from server import _dashboard

        with transaction() as conn:
            sku_id = conn.execute(
                "SELECT id FROM skus WHERE account_id=3 ORDER BY id LIMIT 1"
            ).fetchone()[0]
            conn.execute(
                """INSERT INTO daily_metrics
                   (date,sku_id,units,orders,sales,sales_currency,unit_cost,total_cost,
                    profit,profit_currency,cost_status,source_status)
                   VALUES('2026-10-15',?,1,1,25000,'KZT',0,0,25000,'KZT','missing','success')""",
                (sku_id,),
            )

        result = _dashboard(
            {"start": ["2026-10-15"], "end": ["2026-10-15"], "platforms": ["kaspi"]}
        )
        self.assertEqual(result["rows"][0]["cost_status"], "incomplete")
        self.assertIsNone(result["rows"][0]["profit_cny"])
        self.assertIsNone(result["rows"][0]["profit_rate"])
        self.assertIsNone(result["totals_by_currency"]["KZT"]["profit_cny"])

    def test_zero_sales_missing_cost_day_does_not_hide_valid_sku_cost(self):
        from erp.db import transaction
        from server import _dashboard

        with transaction() as conn:
            sku_id = conn.execute(
                "SELECT id FROM skus WHERE account_id=2 ORDER BY id LIMIT 1"
            ).fetchone()[0]
            conn.execute(
                """INSERT INTO daily_metrics
                   (date,sku_id,units,orders,sales,sales_currency,ad_spend,ad_currency,
                    unit_cost,total_cost,profit,profit_currency,cost_status,source_status)
                   VALUES('2026-10-01',?,0,0,0,'RUB',0,'RUB',0,0,0,'RUB','missing','success')""",
                (sku_id,),
            )
            conn.execute(
                """INSERT INTO daily_metrics
                   (date,sku_id,units,orders,sales,sales_currency,ad_spend,ad_currency,
                    unit_cost,total_cost,profit,profit_currency,cost_status,source_status)
                   VALUES('2026-10-02',?,2,2,1000,'RUB',0,'RUB',300,600,400,'RUB','complete','success')""",
                (sku_id,),
            )

        result = _dashboard(
            {
                "start": ["2026-10-01"],
                "end": ["2026-10-02"],
                "account_ids": ["2"],
                "sales_only": ["1"],
            }
        )
        row = next(item for item in result["rows"] if item["sku_id"] == sku_id)
        self.assertEqual(row["cost_status"], "complete")
        self.assertEqual(row["unit_cost"], 300.0)
        self.assertEqual(row["profit_rate"], 40.0)
        self.assertIsNotNone(row["profit_cny"])

    def test_dashboard_sku_rows_aggregate_selected_date_range(self):
        from erp.db import connect, transaction
        from server import _dashboard
        with transaction() as conn:
            source = conn.execute(
                """SELECT d.* FROM daily_metrics d JOIN skus s ON s.id=d.sku_id
                   JOIN accounts a ON a.id=s.account_id
                   WHERE d.date='2026-10-13' AND a.platform='wb' AND d.units>0 LIMIT 1"""
            ).fetchone()
            conn.execute(
                """INSERT INTO daily_metrics
                   (date,sku_id,units,orders,sales,sales_currency,ad_spend,ad_currency,
                    unit_cost,total_cost,profit,profit_currency,cost_status,source_status)
                   VALUES('2026-10-12',?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    source["sku_id"], source["units"], source["orders"], source["sales"],
                    source["sales_currency"], source["ad_spend"], source["ad_currency"],
                    source["unit_cost"], source["total_cost"], source["profit"],
                    source["profit_currency"], source["cost_status"], source["source_status"],
                ),
            )
        result = _dashboard({"start": ["2026-10-12"], "end": ["2026-10-13"]})
        target = [row for row in result["rows"] if row["sku_id"] == source["sku_id"]]
        self.assertEqual(len(target), 1)
        self.assertEqual(target[0]["units"], source["units"] * 2)
        self.assertTrue(target[0]["chinese_name"])
        self.assertEqual(target[0]["date"], "2026-10-12 → 2026-10-13")


if __name__ == "__main__":
    unittest.main()
