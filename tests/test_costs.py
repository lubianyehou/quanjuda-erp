import os
import tempfile
import unittest
from pathlib import Path


class CostTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["ERP_DB_PATH"] = str(Path(self.tmp.name) / "test.db")
        from erp.db import init_db
        init_db()

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("ERP_DB_PATH", None)

    def test_independent_currency_and_rate(self):
        from erp.costs import calculate_unit_cost
        from erp.db import transaction
        with transaction() as conn:
            sku = conn.execute(
                """SELECT s.id FROM skus s JOIN accounts a ON a.id=s.account_id
                   WHERE a.platform='wb' AND s.platform_sku='ru-sun-phoneholder02'"""
            ).fetchone()
            conn.execute("UPDATE cost_items SET enabled=0 WHERE sku_id=?", (sku["id"],))
            conn.execute(
                """INSERT INTO exchange_rates
                   (base_currency,quote_currency,rate,effective_from,source)
                   VALUES('CNY','RUB',12.5,'2026-10-01','test')"""
            )
            conn.execute(
                """INSERT INTO cost_items
                   (sku_id,category,label,amount,currency,allocation_method,effective_from)
                   VALUES(?, 'purchase','进货价',50,'CNY','per_unit','2026-10-01')""",
                (sku["id"],),
            )
            conn.execute(
                """INSERT INTO cost_items
                   (sku_id,category,label,amount,currency,allocation_method,effective_from)
                   VALUES(?, 'inbound_fee','入仓费',70,'RUB','per_unit','2026-10-01')""",
                (sku["id"],),
            )
            result = calculate_unit_cost(conn, sku["id"], "2026-10-13")
        self.assertEqual(result["status"], "complete")
        self.assertAlmostEqual(result["unit_cost"], 695.0)

    def test_legacy_cost_seeded(self):
        from erp.costs import calculate_unit_cost
        from erp.db import connect
        with connect() as conn:
            sku = conn.execute(
                """SELECT s.id FROM skus s JOIN accounts a ON a.id=s.account_id
                   WHERE a.platform='ozon' AND s.platform_sku='ru-sun-phoneholder02'"""
            ).fetchone()
            result = calculate_unit_cost(conn, sku["id"], "2026-10-13")
        self.assertEqual(result["status"], "complete")
        self.assertAlmostEqual(result["unit_cost"], 140.767458)

    def test_standard_costs_fixed_and_percentage_fields(self):
        from erp.costs import calculate_unit_cost, save_standard_costs
        from erp.db import transaction
        with transaction() as conn:
            sku = conn.execute(
                """SELECT s.id FROM skus s JOIN accounts a ON a.id=s.account_id
                   WHERE a.platform='wb' AND s.platform_sku='ru-sun-phoneholder02'"""
            ).fetchone()
            conn.execute("UPDATE cost_items SET enabled=0 WHERE sku_id=?", (sku["id"],))
            conn.execute(
                """INSERT INTO exchange_rates
                   (base_currency,quote_currency,rate,effective_from,source)
                   VALUES('CNY','RUB',12,'2030-01-01','test')"""
            )
            saved = save_standard_costs(
                conn,
                sku["id"],
                {
                    "purchase": {"amount": 10, "currency": "CNY"},
                    "freight": {"amount": 2, "currency": "CNY"},
                    "last_mile": {"amount": 30, "currency": "RUB"},
                    "order_fee": 3,
                    "pickup_return_service": 1,
                    "returns": 2,
                    "tariff": 5,
                    "commission": 10,
                    "storage": 1,
                    "acceptance": 1,
                    "penalty": 1,
                },
                "2030-01-01",
            )
            low = calculate_unit_cost(conn, sku["id"], "2030-01-15", 1000)
            high = calculate_unit_cost(conn, sku["id"], "2030-01-15", 2000)
        self.assertEqual(saved["saved"], 11)
        self.assertAlmostEqual(low["unit_cost"], 414.0)
        self.assertAlmostEqual(high["unit_cost"], 654.0)
        self.assertAlmostEqual(high["unit_cost"] - low["unit_cost"], 240.0)

    def test_standard_costs_overwrite_previous_value_and_recalculate_metrics(self):
        from erp.costs import calculate_unit_cost, save_standard_costs
        from erp.db import transaction
        with transaction() as conn:
            sku = conn.execute(
                """SELECT s.id FROM skus s JOIN accounts a ON a.id=s.account_id
                   WHERE a.platform='wb' AND s.platform_sku='ru-sun-phoneholder02'"""
            ).fetchone()
            conn.execute("UPDATE cost_items SET enabled=0 WHERE sku_id=?", (sku["id"],))
            save_standard_costs(conn, sku["id"], {"commission": 10}, "2030-01-01")
            conn.execute(
                """INSERT INTO daily_metrics
                   (date,sku_id,units,orders,sales,sales_currency,source_status)
                   VALUES('2030-02-10',?,2,2,2000,'RUB','success')""",
                (sku["id"],),
            )
            result = save_standard_costs(
                conn, sku["id"], {"commission": 20}, "2030-02-01"
            )
            january = calculate_unit_cost(conn, sku["id"], "2030-01-15", 1000)
            february = calculate_unit_cost(conn, sku["id"], "2030-02-15", 1000)
            metric = conn.execute(
                "SELECT unit_cost,total_cost,profit FROM daily_metrics WHERE sku_id=? AND date='2030-02-10'",
                (sku["id"],),
            ).fetchone()
            saved_rows = conn.execute(
                """SELECT amount,effective_from,effective_to,enabled FROM cost_items
                   WHERE sku_id=? AND category='commission'""",
                (sku["id"],),
            ).fetchall()
        self.assertEqual(result["processed"], 1)
        self.assertEqual(len(saved_rows), 1)
        self.assertEqual(dict(saved_rows[0]), {
            "amount": 20.0,
            "effective_from": "2030-01-01",
            "effective_to": None,
            "enabled": 1,
        })
        self.assertAlmostEqual(january["unit_cost"], 200.0)
        self.assertAlmostEqual(february["unit_cost"], 200.0)
        self.assertAlmostEqual(metric["unit_cost"], 200.0)
        self.assertAlmostEqual(metric["total_cost"], 400.0)
        self.assertAlmostEqual(metric["profit"], 1600.0)

    def test_standard_costs_reject_invalid_values(self):
        from erp.costs import save_standard_costs
        from erp.db import transaction
        with transaction() as conn:
            sku_id = conn.execute("SELECT id FROM skus ORDER BY id LIMIT 1").fetchone()["id"]
            with self.assertRaisesRegex(ValueError, "不能小于0"):
                save_standard_costs(conn, sku_id, {"purchase": {"amount": -1, "currency": "CNY"}}, "2030-01-01")
            with self.assertRaisesRegex(ValueError, "不能超过100%"):
                save_standard_costs(conn, sku_id, {"commission": 101}, "2030-01-01")

    def test_store_defaults_apply_to_all_skus_and_sku_category_overrides(self):
        from erp.costs import (
            calculate_unit_cost,
            save_account_standard_costs,
            save_standard_costs,
        )
        from erp.db import transaction

        with transaction() as conn:
            account = conn.execute(
                "SELECT id FROM accounts WHERE platform='wb' ORDER BY id LIMIT 1"
            ).fetchone()
            skus = conn.execute(
                "SELECT id FROM skus WHERE account_id=? ORDER BY id LIMIT 2",
                (account["id"],),
            ).fetchall()
            self.assertEqual(len(skus), 2)
            for sku in skus:
                conn.execute("UPDATE cost_items SET enabled=0 WHERE sku_id=?", (sku["id"],))
            conn.execute(
                """INSERT INTO exchange_rates
                   (base_currency,quote_currency,rate,effective_from,source)
                   VALUES('CNY','RUB',10,'2031-01-01','test')"""
            )
            save_account_standard_costs(
                conn,
                account["id"],
                {"purchase": {"amount": 10, "currency": "CNY"}, "commission": 10},
                "2031-01-01",
            )
            save_standard_costs(
                conn,
                skus[0]["id"],
                {"purchase": {"amount": 20, "currency": "CNY"}},
                "2031-01-01",
            )
            overridden = calculate_unit_cost(conn, skus[0]["id"], "2031-01-15", 1000)
            inherited = calculate_unit_cost(conn, skus[1]["id"], "2031-01-15", 1000)

        self.assertAlmostEqual(overridden["unit_cost"], 300.0)
        self.assertAlmostEqual(inherited["unit_cost"], 200.0)
        overridden_sources = {line["category"]: line["source_scope"] for line in overridden["lines"]}
        inherited_sources = {line["category"]: line["source_scope"] for line in inherited["lines"]}
        self.assertEqual(overridden_sources["purchase"], "sku")
        self.assertEqual(overridden_sources["commission"], "store")
        self.assertEqual(inherited_sources, {"purchase": "store", "commission": "store"})

    def test_store_standard_cost_overwrite_recalculates_store_metrics(self):
        from erp.costs import calculate_unit_cost, save_account_standard_costs
        from erp.db import transaction

        with transaction() as conn:
            account = conn.execute(
                "SELECT id FROM accounts WHERE platform='wb' ORDER BY id LIMIT 1"
            ).fetchone()
            skus = conn.execute(
                "SELECT id FROM skus WHERE account_id=? ORDER BY id LIMIT 2",
                (account["id"],),
            ).fetchall()
            for sku in skus:
                conn.execute("UPDATE cost_items SET enabled=0 WHERE sku_id=?", (sku["id"],))
            save_account_standard_costs(conn, account["id"], {"commission": 10}, "2031-01-01")
            for sku in skus:
                conn.execute(
                    """INSERT INTO daily_metrics
                       (date,sku_id,units,orders,sales,sales_currency,source_status)
                       VALUES('2031-02-10',?,1,1,1000,'RUB','success')""",
                    (sku["id"],),
                )
            result = save_account_standard_costs(
                conn, account["id"], {"commission": 20}, "2031-02-01"
            )
            metrics = conn.execute(
                """SELECT unit_cost,total_cost,profit FROM daily_metrics
                   WHERE date='2031-02-10' ORDER BY sku_id"""
            ).fetchall()
            january = calculate_unit_cost(conn, skus[0]["id"], "2031-01-15", 1000)
            saved_rows = conn.execute(
                """SELECT amount,effective_from,effective_to,enabled FROM account_cost_items
                   WHERE account_id=? AND category='commission'""",
                (account["id"],),
            ).fetchall()

        self.assertEqual(result["processed"], 2)
        self.assertEqual(len(saved_rows), 1)
        self.assertEqual(dict(saved_rows[0]), {
            "amount": 20.0,
            "effective_from": "2031-01-01",
            "effective_to": None,
            "enabled": 1,
        })
        self.assertAlmostEqual(january["unit_cost"], 200.0)
        for metric in metrics:
            self.assertAlmostEqual(metric["unit_cost"], 200.0)
            self.assertAlmostEqual(metric["total_cost"], 200.0)
            self.assertAlmostEqual(metric["profit"], 800.0)


if __name__ == "__main__":
    unittest.main()
