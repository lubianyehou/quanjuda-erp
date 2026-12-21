import os
import tempfile
import unittest
from pathlib import Path


class WbCommissionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["ERP_DB_PATH"] = str(Path(self.tmp.name) / "test.db")
        from erp.db import init_db

        init_db()

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("ERP_DB_PATH", None)

    def test_fbs_and_fbw_use_different_subject_rates(self):
        from erp.db import transaction
        from erp.wb_commission import apply_sku_commission

        with transaction() as conn:
            sku = conn.execute(
                """SELECT s.id FROM skus s JOIN accounts a ON a.id=s.account_id
                   WHERE a.platform='wb' ORDER BY s.id LIMIT 1"""
            ).fetchone()
            sku_id = int(sku["id"])
            conn.execute(
                """INSERT INTO wb_commission_tariffs
                   (subject_id,subject_name,fbs_percent,fbw_percent,source_date)
                   VALUES(336,'Подушки',36,31.5,'2026-11-17')"""
            )
            conn.execute(
                "UPDATE skus SET wb_subject_id=336,wb_subject_name='Подушки',fulfillment_model='FBS' WHERE id=?",
                (sku_id,),
            )
            fbs = apply_sku_commission(
                conn, sku_id, effective_from="2026-11-17", recalculate=False
            )
            conn.execute("UPDATE skus SET fulfillment_model='FBW' WHERE id=?", (sku_id,))
            fbw = apply_sku_commission(
                conn, sku_id, effective_from="2026-11-17", recalculate=False
            )
            rows = conn.execute(
                "SELECT amount,note FROM cost_items WHERE sku_id=? AND category='commission'",
                (sku_id,),
            ).fetchall()
        self.assertEqual(fbs["rate"], 36)
        self.assertEqual(fbw["rate"], 31.5)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["amount"], 31.5)
        self.assertIn("FBW", rows[0]["note"])

    def test_missing_fulfillment_does_not_overwrite_commission(self):
        from erp.db import transaction
        from erp.wb_commission import apply_sku_commission

        with transaction() as conn:
            sku = conn.execute(
                """SELECT s.id FROM skus s JOIN accounts a ON a.id=s.account_id
                   WHERE a.platform='wb' ORDER BY s.id LIMIT 1"""
            ).fetchone()
            sku_id = int(sku["id"])
            before = conn.execute(
                "SELECT amount FROM cost_items WHERE sku_id=? AND category='commission'",
                (sku_id,),
            ).fetchone()
            result = apply_sku_commission(conn, sku_id, recalculate=False)
            after = conn.execute(
                "SELECT amount FROM cost_items WHERE sku_id=? AND category='commission'",
                (sku_id,),
            ).fetchone()
        self.assertEqual(result["status"], "missing_fulfillment")
        self.assertEqual(before["amount"] if before else None, after["amount"] if after else None)

    def test_new_sku_uses_conservative_fbs_default(self):
        from erp.db import transaction
        from erp.wb_commission import apply_default_sku_commission

        with transaction() as conn:
            conn.execute(
                """INSERT INTO wb_commission_tariffs
                   (subject_id,subject_name,fbs_percent,fbw_percent,source_date)
                   VALUES(336,'Подушки',36,31.5,'2026-11-17')"""
            )
            sku_id = int(
                conn.execute(
                    """INSERT INTO skus
                       (account_id,internal_sku,platform_sku,name,wb_subject_id,wb_subject_name,managed)
                       VALUES(2,'NEW-WB','NEW-WB','新商品',336,'Подушки',0)"""
                ).lastrowid
            )
            result = apply_default_sku_commission(
                conn, sku_id, effective_from="2026-11-17", recalculate=False
            )
            sku = conn.execute(
                "SELECT fulfillment_model FROM skus WHERE id=?", (sku_id,)
            ).fetchone()
            cost = conn.execute(
                "SELECT amount,note FROM cost_items WHERE sku_id=? AND category='commission'",
                (sku_id,),
            ).fetchone()

        self.assertEqual(result["status"], "applied")
        self.assertTrue(result["default_fulfillment_assigned"])
        self.assertEqual(sku["fulfillment_model"], "FBS")
        self.assertEqual(cost["amount"], 36)
        self.assertIn("WB官方类目佣金", cost["note"])

    def test_catalog_default_does_not_replace_finance_actual_commission(self):
        from erp.costs import overwrite_cost_item
        from erp.db import transaction
        from erp.wb_commission import apply_default_sku_commission

        with transaction() as conn:
            conn.execute(
                """INSERT INTO wb_commission_tariffs
                   (subject_id,subject_name,fbs_percent,fbw_percent,source_date)
                   VALUES(336,'Подушки',36,31.5,'2026-11-17')"""
            )
            sku_id = int(
                conn.execute(
                    """INSERT INTO skus
                       (account_id,internal_sku,platform_sku,name,wb_subject_id,wb_subject_name,
                        fulfillment_model,managed)
                       VALUES(2,'FINANCE-WB','FINANCE-WB','有实际佣金商品',336,'Подушки','FBS',1)"""
                ).lastrowid
            )
            overwrite_cost_item(
                conn,
                table="cost_items",
                owner_column="sku_id",
                owner_id=sku_id,
                item={
                    "category": "commission",
                    "label": "平台佣金",
                    "amount": 30.5,
                    "currency": "RUB",
                    "allocation_method": "percentage_of_sale",
                    "basis_quantity": None,
                    "exchange_rate_override": None,
                    "enabled": 1,
                    "effective_from": "2026-11-01",
                    "effective_to": None,
                    "note": "来源：WB Finance API 2026-11-01~2026-11-15；自动财务校准",
                },
            )
            result = apply_default_sku_commission(
                conn, sku_id, effective_from="2026-11-17", recalculate=False
            )
            cost = conn.execute(
                "SELECT amount,note FROM cost_items WHERE sku_id=? AND category='commission'",
                (sku_id,),
            ).fetchone()

        self.assertEqual(result["status"], "actual_preserved")
        self.assertEqual(cost["amount"], 30.5)
        self.assertIn("WB Finance API", cost["note"])


if __name__ == "__main__":
    unittest.main()
