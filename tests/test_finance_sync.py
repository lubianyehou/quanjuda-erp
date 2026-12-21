import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch


class FinanceSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["ERP_DB_PATH"] = str(Path(self.tmp.name) / "test.db")
        from erp.db import init_db

        init_db()

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("ERP_DB_PATH", None)

    def _wb_context(self):
        from erp.db import transaction

        with transaction() as conn:
            account = conn.execute(
                "SELECT * FROM accounts WHERE platform='wb' ORDER BY id LIMIT 1"
            ).fetchone()
            sku = conn.execute(
                "SELECT * FROM skus WHERE account_id=? ORDER BY id LIMIT 1",
                (account["id"],),
            ).fetchone()
            run = conn.execute(
                """INSERT INTO sync_runs(started_at,start_date,end_date,platform,status)
                   VALUES('2026-11-09','2026-10-10','2026-11-08','finance','running')"""
            ).lastrowid
        return dict(account), dict(sku), int(run)

    def test_wb_calibration_updates_only_platform_deductions(self):
        from erp.db import connect
        from erp.finance_sync import calibrate_wb_costs

        account, sku, run_id = self._wb_context()
        with connect() as conn:
            purchase_before = conn.execute(
                "SELECT amount FROM cost_items WHERE sku_id=? AND category='purchase'",
                (sku["id"],),
            ).fetchone()
        rows = [
            {
                "vendorCode": sku["platform_sku"],
                "sellerOperName": "Продажа",
                "docTypeName": "Продажа",
                "quantity": 10,
                "retailPriceWithDisc": 100,
                "retailAmount": 1000,
                "forPay": 700,
                "acquiringFee": 50,
                "commissionPercent": 25,
            },
            {
                "vendorCode": sku["platform_sku"],
                "sellerOperName": "Возврат",
                "docTypeName": "Возврат",
                "quantity": 1,
                "retailPriceWithDisc": 100,
            },
            {
                "vendorCode": sku["platform_sku"],
                "sellerOperName": "Доставка",
                "deliveryAmount": 2,
                "deliveryService": 60,
                "bonusTypeName": "К клиенту при продаже",
            },
        ]
        result = calibrate_wb_costs(
            account, rows, "2026-10-10", "2026-11-08", run_id
        )

        with connect() as conn:
            values = {
                row["category"]: float(row["amount"])
                for row in conn.execute(
                    """SELECT category,amount FROM cost_items
                       WHERE sku_id=? AND category IN ('commission','order_fee','returns','last_mile')""",
                    (sku["id"],),
                )
            }
            purchase_after = conn.execute(
                "SELECT amount FROM cost_items WHERE sku_id=? AND category='purchase'",
                (sku["id"],),
            ).fetchone()
            logs = conn.execute(
                "SELECT COUNT(*) AS count FROM cost_calibration_log WHERE run_id=?",
                (run_id,),
            ).fetchone()["count"]
            store_values = {
                row["category"]: float(row["amount"])
                for row in conn.execute(
                    """SELECT category,amount FROM account_cost_items
                       WHERE account_id=? AND category IN ('commission','order_fee')""",
                    (account["id"],),
                )
            }
        self.assertGreaterEqual(result["written"], 4)
        self.assertAlmostEqual(values["commission"], 25.0)
        self.assertAlmostEqual(values["order_fee"], 5.0)
        self.assertAlmostEqual(values["returns"], 10.0)
        self.assertAlmostEqual(values["last_mile"], 30.0)
        self.assertAlmostEqual(store_values["commission"], 25.0)
        self.assertAlmostEqual(store_values["order_fee"], 5.0)
        self.assertAlmostEqual(result["store_defaults"]["commission"], 25.0)
        self.assertAlmostEqual(result["store_defaults"]["order_fee"], 5.0)
        self.assertEqual(
            None if not purchase_before else purchase_before["amount"],
            None if not purchase_after else purchase_after["amount"],
        )
        self.assertEqual(logs, result["written"])

    def test_wb_commission_uses_commission_percent_not_net_payout_fields(self):
        from erp.db import connect
        from erp.finance_sync import calibrate_wb_costs

        account, sku, run_id = self._wb_context()
        rows = [
            {
                "vendorCode": sku["platform_sku"],
                "sellerOperName": "Продажа",
                "docTypeName": "Продажа",
                "quantity": 1,
                "retailPriceWithDisc": 11000,
                "retailAmount": 7645,
                "forPay": 7271.93,
                "acquiringFee": 373.07,
                "commissionPercent": 30.5,
            }
        ]
        result = calibrate_wb_costs(
            account, rows, "2026-10-10", "2026-11-08", run_id
        )

        with connect() as conn:
            values = {
                row["category"]: float(row["amount"])
                for row in conn.execute(
                    """SELECT category,amount FROM cost_items
                       WHERE sku_id=? AND category IN ('commission','order_fee')""",
                    (sku["id"],),
                )
            }
        self.assertAlmostEqual(values["commission"], 30.5)
        self.assertAlmostEqual(values["order_fee"], 373.07 / 11000 * 100, places=6)
        self.assertAlmostEqual(result["store_defaults"]["commission"], 30.5)
        self.assertAlmostEqual(
            result["store_defaults"]["order_fee"], 373.07 / 11000 * 100, places=6
        )

    def test_no_sales_sample_keeps_existing_cost(self):
        from erp.db import connect
        from erp.finance_sync import calibrate_wb_costs

        account, sku, run_id = self._wb_context()
        with connect() as conn:
            before = conn.execute(
                "SELECT amount FROM cost_items WHERE sku_id=? AND category='commission'",
                (sku["id"],),
            ).fetchone()
        result = calibrate_wb_costs(
            account,
            [
                {
                    "vendorCode": sku["platform_sku"],
                    "sellerOperName": "Доставка",
                    "deliveryAmount": 1,
                    "deliveryService": 50,
                    "bonusTypeName": "К клиенту при продаже",
                }
            ],
            "2026-10-10",
            "2026-11-08",
            run_id,
        )
        with connect() as conn:
            after = conn.execute(
                "SELECT amount FROM cost_items WHERE sku_id=? AND category='commission'",
                (sku["id"],),
            ).fetchone()
        self.assertEqual(result["written"], 0)
        self.assertEqual(
            None if not before else before["amount"],
            None if not after else after["amount"],
        )

    def test_wb_calibration_writes_chinese_cancel_delivery_fee(self):
        from erp.db import connect
        from erp.finance_sync import calibrate_wb_costs

        account, sku, run_id = self._wb_context()
        result = calibrate_wb_costs(
            account,
            [
                {
                    "vendorCode": sku["platform_sku"],
                    "sellerOperName": "销售",
                    "docTypeName": "销售",
                    "quantity": 1,
                    "retailPriceWithDisc": 500,
                    "commissionPercent": 22,
                    "acquiringFee": 0,
                },
                {
                    "vendorCode": sku["platform_sku"],
                    "sellerOperName": "配送",
                    "docTypeName": "",
                    "bonusTypeName": "销售时给客户",
                    "deliveryAmount": 1,
                    "deliveryService": 8,
                },
                {
                    "vendorCode": sku["platform_sku"],
                    "sellerOperName": "配送",
                    "docTypeName": "",
                    "bonusTypeName": "取消时给客户",
                    "deliveryAmount": 1,
                    "deliveryService": 8,
                },
            ],
            "2026-12-01",
            "2026-12-18",
            run_id,
        )
        with connect() as conn:
            sku_prs = conn.execute(
                "SELECT amount FROM cost_items WHERE sku_id=? AND category='pickup_return_service' AND enabled=1",
                (sku["id"],),
            ).fetchone()
            acct_prs = conn.execute(
                "SELECT amount FROM account_cost_items WHERE account_id=? AND category='pickup_return_service' AND enabled=1",
                (account["id"],),
            ).fetchone()
        self.assertIsNotNone(sku_prs)
        self.assertIsNotNone(acct_prs)
        self.assertAlmostEqual(float(sku_prs["amount"]), 8 / 500 * 100, places=6)
        self.assertAlmostEqual(float(acct_prs["amount"]), 8 / 500 * 100, places=6)
        self.assertAlmostEqual(result["store_defaults"]["pickup_return_service"], 1.6, places=6)

    def test_ozon_calibration_updates_only_managed_skus(self):
        from erp.db import connect, transaction
        from erp.finance_sync import calibrate_ozon_costs

        with transaction() as conn:
            account = dict(
                conn.execute(
                    "SELECT * FROM accounts WHERE platform='ozon' ORDER BY id LIMIT 1"
                ).fetchone()
            )
            managed = dict(
                conn.execute(
                    "SELECT * FROM skus WHERE account_id=? AND managed=1 ORDER BY id LIMIT 1",
                    (account["id"],),
                ).fetchone()
            )
            cursor = conn.execute(
                """INSERT INTO skus
                   (account_id,internal_sku,platform_sku,name,managed)
                   VALUES(?,?,?,?,0)""",
                (account["id"], "OUT-OF-SCOPE", "OUT-OF-SCOPE", "非运营商品"),
            )
            unmanaged_id = int(cursor.lastrowid)
            run_id = int(
                conn.execute(
                    """INSERT INTO sync_runs
                       (started_at,start_date,end_date,platform,status)
                       VALUES('2026-11-10','2026-10-01','2026-10-31','finance','running')"""
                ).lastrowid
            )

        def row(offer):
            return {
                "item": {"offer_id": offer},
                "seller_price_per_instance": 1000,
                "delivery_commission": {"quantity": 1, "standard_fee": 200},
                "return_commission": {"quantity": 0},
            }

        payload = {
            "realization": [
                {
                    "date": "2026-10-15",
                    "rows": [row(managed["platform_sku"]), row("OUT-OF-SCOPE")],
                }
            ],
            "cash_flows": [
                {
                    "period": {"begin": "2026-10-01", "end": "2026-10-31"},
                    "orders_amount": 2000,
                    "item_delivery_and_return_amount": -400,
                }
            ],
            "cash_flow_details": [],
        }
        with connect() as conn:
            last_mile_before = conn.execute(
                """SELECT amount FROM cost_items
                   WHERE sku_id=? AND category='last_mile' AND enabled=1
                   ORDER BY id DESC LIMIT 1""",
                (managed["id"],),
            ).fetchone()
        result = calibrate_ozon_costs(
            account, payload, "2026-10-01", "2026-10-31", run_id
        )

        with connect() as conn:
            managed_commission = conn.execute(
                """SELECT amount FROM cost_items
                   WHERE sku_id=? AND category='commission' AND enabled=1
                   ORDER BY id DESC LIMIT 1""",
                (managed["id"],),
            ).fetchone()
            unmanaged_commission = conn.execute(
                """SELECT amount FROM cost_items
                   WHERE sku_id=? AND category='commission' AND enabled=1""",
                (unmanaged_id,),
            ).fetchone()
            last_mile_after = conn.execute(
                """SELECT amount FROM cost_items
                   WHERE sku_id=? AND category='last_mile' AND enabled=1
                   ORDER BY id DESC LIMIT 1""",
                (managed["id"],),
            ).fetchone()
            last_mile_logs = conn.execute(
                """SELECT COUNT(*) FROM cost_calibration_log
                   WHERE run_id=? AND category='last_mile'""",
                (run_id,),
            ).fetchone()[0]

        self.assertAlmostEqual(float(managed_commission["amount"]), 20.0)
        self.assertIsNone(unmanaged_commission)
        self.assertEqual(result["skipped_out_of_scope"], 1)
        self.assertEqual(
            None if last_mile_before is None else last_mile_before["amount"],
            None if last_mile_after is None else last_mile_after["amount"],
        )
        self.assertEqual(last_mile_logs, 0)
        self.assertEqual(result["last_mile_update"], "skipped_incomplete_accrual_data")

    def test_ozon_calibration_uses_sku_accrual_logistics_and_deduplicates_units(self):
        from erp.db import connect, transaction
        from erp.finance_sync import calibrate_ozon_costs

        with transaction() as conn:
            account = dict(
                conn.execute(
                    "SELECT * FROM accounts WHERE platform='ozon' ORDER BY id LIMIT 1"
                ).fetchone()
            )
            managed = dict(
                conn.execute(
                    "SELECT * FROM skus WHERE account_id=? AND managed=1 ORDER BY id LIMIT 1",
                    (account["id"],),
                ).fetchone()
            )
            conn.execute(
                "UPDATE skus SET external_id='5785300967' WHERE id=?",
                (managed["id"],),
            )
            unmanaged_id = int(
                conn.execute(
                    """INSERT INTO skus
                       (account_id,internal_sku,platform_sku,external_id,name,managed)
                       VALUES(?,?,?,?,?,0)""",
                    (account["id"], "UNMANAGED", "UNMANAGED", "999", "非运营商品"),
                ).lastrowid
            )
            run_id = int(
                conn.execute(
                    """INSERT INTO sync_runs
                       (started_at,start_date,end_date,platform,status)
                       VALUES('2026-11-11','2026-10-27','2026-11-10','finance','running')"""
                ).lastrowid
            )

        def product(external_id, quantity, services):
            return {
                "sku": external_id,
                "quantity": quantity,
                "delivery": {
                    "services": [
                        {"type_id": type_id, "accrued": {"amount": str(amount)}}
                        for type_id, amount in services
                    ]
                },
            }

        payload = {
            "realization": [],
            "cash_flows": [],
            "cash_flow_details": [],
            "accrual_complete": True,
            "accrual_errors": [],
            "accrual_types": [
                {"id": 17, "name": "Drop-Off Agent"},
                {"id": 29, "name": "LastMileCourier"},
                {"id": 32, "name": "Logistic"},
                {"id": 59, "name": "ReturnFlowLogistic"},
                {"id": 45, "name": "PickUpPointReturnAcceptance"},
            ],
            "accruals_by_day": [
                {
                    "date": "2026-11-01",
                    "accruals": [
                        {
                            "unit_number": "POSTING-1",
                            "posting": {
                                "products": [
                                    product("5785300967", 2, [(32, -200), (59, -900)]),
                                    product("999", 1, [(32, -500)]),
                                ]
                            },
                        },
                        {
                            "unit_number": "POSTING-1",
                            "posting": {
                                "products": [
                                    product("5785300967", 2, [(29, -20), (45, -700)])
                                ]
                            },
                        },
                        {
                            "unit_number": "POSTING-2",
                            "posting": {
                                "products": [product("5785300967", 1, [(17, -30)])]
                            },
                        },
                    ],
                }
            ],
        }
        result = calibrate_ozon_costs(
            account, payload, "2026-10-27", "2026-11-10", run_id
        )

        with connect() as conn:
            last_mile = conn.execute(
                """SELECT amount,note FROM cost_items
                   WHERE sku_id=? AND category='last_mile' AND enabled=1
                   ORDER BY id DESC LIMIT 1""",
                (managed["id"],),
            ).fetchone()
            unmanaged_last_mile = conn.execute(
                """SELECT amount FROM cost_items
                   WHERE sku_id=? AND category='last_mile' AND enabled=1""",
                (unmanaged_id,),
            ).fetchone()

        self.assertAlmostEqual(float(last_mile["amount"]), 250 / 3, places=6)
        self.assertIn("SKU正向物流及Drop-Off费用", last_mile["note"])
        self.assertIsNone(unmanaged_last_mile)
        self.assertEqual(result["last_mile_update"], "sku_accrual_average")
        self.assertEqual(result["last_mile_written"], 1)
        self.assertEqual(result["last_mile_sample_skus"][0]["units"], 3)
        self.assertEqual(result["last_mile_sample_skus"][0]["cost"], 250)

    def test_ozon_incomplete_accrual_keeps_existing_last_mile(self):
        from erp.db import connect, transaction
        from erp.finance_sync import calibrate_ozon_costs

        with transaction() as conn:
            account = dict(
                conn.execute(
                    "SELECT * FROM accounts WHERE platform='ozon' ORDER BY id LIMIT 1"
                ).fetchone()
            )
            managed = dict(
                conn.execute(
                    "SELECT * FROM skus WHERE account_id=? AND managed=1 ORDER BY id LIMIT 1",
                    (account["id"],),
                ).fetchone()
            )
            run_id = int(
                conn.execute(
                    """INSERT INTO sync_runs
                       (started_at,start_date,end_date,platform,status)
                       VALUES('2026-11-11','2026-10-27','2026-11-10','finance','running')"""
                ).lastrowid
            )
        with connect() as conn:
            before = conn.execute(
                """SELECT amount FROM cost_items
                   WHERE sku_id=? AND category='last_mile' AND enabled=1
                   ORDER BY id DESC LIMIT 1""",
                (managed["id"],),
            ).fetchone()
        payload = {
            "realization": [],
            "cash_flows": [],
            "cash_flow_details": [],
            "accrual_complete": False,
            "accrual_errors": [{"scope": "2026-11-10", "error": "timeout"}],
            "accrual_types": [{"id": 32, "name": "Logistic"}],
            "accruals_by_day": [],
        }
        result = calibrate_ozon_costs(
            account, payload, "2026-10-27", "2026-11-10", run_id
        )
        with connect() as conn:
            after = conn.execute(
                """SELECT amount FROM cost_items
                   WHERE sku_id=? AND category='last_mile' AND enabled=1
                   ORDER BY id DESC LIMIT 1""",
                (managed["id"],),
            ).fetchone()
        self.assertEqual(
            None if before is None else before["amount"],
            None if after is None else after["amount"],
        )
        self.assertEqual(result["last_mile_written"], 0)
        self.assertEqual(result["last_mile_update"], "skipped_incomplete_accrual_data")

    def test_wb_financial_cache_fetches_only_missing_days(self):
        from erp.db import connect
        from erp.financial import fetch_wb_financial_cached

        account, _, _ = self._wb_context()
        calls = []

        def fake_network(_account, start, end):
            calls.append((start, end))
            first = date.fromisoformat(start)
            last = date.fromisoformat(end)
            return [
                {
                    "rrdId": int(day.strftime("%Y%m%d")),
                    "rrDate": day.isoformat(),
                    "vendorCode": "cache-test",
                    "commissionPercent": 31.5,
                }
                for day in (
                    first + timedelta(days=offset)
                    for offset in range((last - first).days + 1)
                )
            ]

        with patch("erp.financial._fetch_wb_financial_network", side_effect=fake_network):
            rows, first = fetch_wb_financial_cached(
                account, "2026-11-01", "2026-11-03"
            )
            self.assertEqual(calls, [("2026-11-01", "2026-11-03")])
            self.assertEqual(first["cache_hit_days"], 0)
            self.assertEqual(first["fetched_days"], 3)
            self.assertEqual(len(rows), 3)
            self.assertTrue(all(row["commissionPercent"] == 31.5 for row in rows))

            rows, second = fetch_wb_financial_cached(
                account, "2026-11-01", "2026-11-03"
            )
            self.assertEqual(calls, [("2026-11-01", "2026-11-03")])
            self.assertEqual(second["cache_hit_days"], 3)
            self.assertEqual(second["fetched_days"], 0)
            self.assertEqual(len(rows), 3)

            rows, shifted = fetch_wb_financial_cached(
                account, "2026-11-02", "2026-11-04"
            )
            self.assertEqual(calls[-1], ("2026-11-04", "2026-11-04"))
            self.assertEqual(shifted["cache_hit_days"], 2)
            self.assertEqual(shifted["fetched_days"], 1)
            self.assertEqual(len(rows), 3)

            _, forced = fetch_wb_financial_cached(
                account, "2026-11-02", "2026-11-03", force_refresh=True
            )
            self.assertEqual(calls[-1], ("2026-11-02", "2026-11-03"))
            self.assertEqual(forced["cache_hit_days"], 0)
            self.assertEqual(forced["fetched_days"], 2)

        with connect() as conn:
            cached = conn.execute(
                """SELECT COUNT(*) AS count FROM api_fetch_cache_days
                   WHERE account_id=? AND dataset='wb_financial'""",
                (account["id"],),
            ).fetchone()["count"]
        self.assertEqual(cached, 4)

    def test_ozon_financial_cache_reuses_realization_and_same_cashflow_range(self):
        from erp.db import connect
        from erp.finance_sync import fetch_ozon_financial

        with connect() as conn:
            account = dict(
                conn.execute(
                    "SELECT * FROM accounts WHERE platform='ozon' ORDER BY id LIMIT 1"
                ).fetchone()
            )
        calls = []

        def fake_request(endpoint, body, _account):
            calls.append((endpoint, dict(body)))
            if endpoint == "/v1/finance/realization/by-day":
                return {"rows": [{"offer_id": "CACHE-TEST"}]}
            if endpoint == "/v1/finance/accrual/types":
                return {"accrual_types": [{"id": 32, "name": "Logistic"}]}
            if endpoint == "/v1/finance/accrual/by-day":
                return {"accruals": [], "last_id": ""}
            return {
                "result": {"cash_flows": [], "details": [], "page_count": 1}
            }

        with patch("erp.finance_sync._ozon_validate", return_value=account["identity_expected"]), patch(
            "erp.finance_sync._ozon_seller_request", side_effect=fake_request
        ):
            first = fetch_ozon_financial(account, "2026-10-01", "2026-10-02")
            self.assertEqual(len(calls), 6)
            self.assertEqual(first["cache"]["fetched_days"], 2)
            self.assertEqual(first["cache"]["accrual_fetched_days"], 2)
            self.assertTrue(first["accrual_complete"])

            second = fetch_ozon_financial(account, "2026-10-01", "2026-10-02")
            self.assertEqual(len(calls), 7)
            self.assertEqual(second["cache"]["cache_hit_days"], 2)
            self.assertEqual(second["cache"]["accrual_cache_hit_days"], 2)
            self.assertTrue(second["cache"]["cashflow_cache_hit"])

            fetch_ozon_financial(
                account, "2026-10-01", "2026-10-02", force_refresh=True
            )
            self.assertEqual(len(calls), 13)

        with connect() as conn:
            versions = conn.execute(
                """SELECT COUNT(*) AS count FROM api_fetch_snapshots
                   WHERE account_id=? AND dataset LIKE 'ozon_financial%'""",
                (account["id"],),
            ).fetchone()["count"]
        self.assertEqual(versions, 10)

    def test_ozon_realization_generic_404_is_a_missing_report_day(self):
        from erp.db import connect
        from erp.finance_sync import fetch_ozon_financial

        with connect() as conn:
            account = dict(
                conn.execute(
                    "SELECT * FROM accounts WHERE platform='ozon' ORDER BY id LIMIT 1"
                ).fetchone()
            )

        def fake_request(endpoint, body, _account):
            if endpoint == "/v1/finance/realization/by-day":
                raise RuntimeError("Response status code does not indicate success: 404 (Not Found).")
            if endpoint == "/v1/finance/accrual/types":
                return {"accrual_types": [{"id": 32, "name": "Logistic"}]}
            if endpoint == "/v1/finance/accrual/by-day":
                return {"accruals": [], "last_id": ""}
            return {"result": {"cash_flows": [], "details": [], "page_count": 1}}

        with patch(
            "erp.finance_sync._ozon_validate", return_value=account["identity_expected"]
        ), patch("erp.finance_sync._ozon_seller_request", side_effect=fake_request):
            result = fetch_ozon_financial(account, "2026-11-11", "2026-11-11")

        self.assertEqual(result["no_report_days"], ["2026-11-11"])
        self.assertEqual(result["realization"], [])
        self.assertTrue(result["accrual_complete"])

    def test_ozon_dec2026_coinvest_commission_uses_seller_price_minus_total(self):
        from erp.db import connect, transaction
        from erp.finance_sync import calibrate_ozon_costs

        with transaction() as conn:
            account = dict(
                conn.execute(
                    "SELECT * FROM accounts WHERE platform='ozon' ORDER BY id LIMIT 1"
                ).fetchone()
            )
            managed = dict(
                conn.execute(
                    "SELECT * FROM skus WHERE account_id=? AND managed=1 ORDER BY id LIMIT 1",
                    (account["id"],),
                ).fetchone()
            )
            sku2_id = int(
                conn.execute(
                    """INSERT INTO skus
                       (account_id,internal_sku,platform_sku,name,managed)
                       VALUES(?,?,?,?,1)""",
                    (account["id"], "NOISE-01", "NOISE-01", "白噪音器"),
                ).lastrowid
            )
            run_id = int(
                conn.execute(
                    """INSERT INTO sync_runs
                       (started_at,start_date,end_date,platform,status)
                       VALUES('2026-12-08','2026-12-01','2026-12-06','finance','running')"""
                ).lastrowid
            )

        payload = {
            "realization": [
                {
                    "date": "2026-12-04",
                    "rows": [
                        {
                            "item": {"offer_id": managed["platform_sku"]},
                            "seller_price_per_instance": 14425,
                            "commission_ratio": 0.51,
                            "delivery_commission": {
                                "price_per_instance": 7489.5,
                                "quantity": 1,
                                "amount": 7489.5,
                                "bonus": 0,
                                "standard_fee": 496.15,
                                "total": 7068.25,
                                "bank_coinvestment": 74.9,
                            },
                            "return_commission": None,
                        },
                        {
                            "item": {"offer_id": "NOISE-01"},
                            "seller_price_per_instance": 2158,
                            "commission_ratio": 0.52,
                            "delivery_commission": {
                                "price_per_instance": 911.43,
                                "quantity": 1,
                                "amount": 911.43,
                                "bonus": 126.52,
                                "standard_fee": 11.22,
                                "total": 1035.84,
                                "bank_coinvestment": 9.11,
                            },
                            "return_commission": None,
                        },
                    ],
                }
            ],
            "cash_flows": [
                {
                    "period": {"begin": "2026-12-01", "end": "2026-12-06"},
                    "orders_amount": 16583,
                    "item_delivery_and_return_amount": -1200,
                }
            ],
            "cash_flow_details": [
                {
                    "period": {"begin": "2026-12-01", "end": "2026-12-06"},
                    "delivery": {
                        "delivery_services": {
                            "items": [
                                {
                                    "name": "MarketplaceServiceItemDirectFlowLogisticSum",
                                    "price": -900.0,
                                },
                                {
                                    "name": "MarketplaceServiceItemRedistributionLastMileCourier",
                                    "price": -100.0,
                                },
                            ]
                        }
                    },
                    "services": {
                        "items": [
                            {
                                "name": "MarketplaceServiceItemDeliveryToHandoverPlaceOzon",
                                "price": -50.0,
                            },
                            {
                                "name": "MarketplacePenaltyFeeShipmentTimeExceeded",
                                "price": -82.915,
                            },
                            {
                                "name": "MarketplaceServiceItemDiscountForServices",
                                "price": 27622.72,
                            },
                            {
                                "name": "MarketplaceServiceItemSubscriptionPremiumPlus",
                                "price": -165.83,
                            },
                        ]
                    },
                    "others": {
                        "items": [
                            {
                                "name": "OperationMarketplaceAccrualDiscountForServicesDirect",
                                "price": 74379.25,
                            },
                            {
                                "name": "OperationMarketplaceAccrualDiscountForServicesRefund",
                                "price": -46756.53,
                            },
                        ]
                    },
                }
            ],
        }
        calibrate_ozon_costs(account, payload, "2026-12-01", "2026-12-06", run_id)

        with connect() as conn:
            comm1 = float(
                conn.execute(
                    """SELECT amount FROM cost_items
                       WHERE sku_id=? AND category='commission' AND enabled=1
                       ORDER BY id DESC LIMIT 1""",
                    (managed["id"],),
                ).fetchone()["amount"]
            )
            comm2 = float(
                conn.execute(
                    """SELECT amount FROM cost_items
                       WHERE sku_id=? AND category='commission' AND enabled=1
                       ORDER BY id DESC LIMIT 1""",
                    (sku2_id,),
                ).fetchone()["amount"]
            )
            other1 = float(
                conn.execute(
                    """SELECT amount FROM cost_items
                       WHERE sku_id=? AND category='other_platform_service' AND enabled=1
                       ORDER BY id DESC LIMIT 1""",
                    (managed["id"],),
                ).fetchone()["amount"]
            )
            penalty1 = float(
                conn.execute(
                    """SELECT amount FROM cost_items
                       WHERE sku_id=? AND category='penalty' AND enabled=1
                       ORDER BY id DESC LIMIT 1""",
                    (managed["id"],),
                ).fetchone()["amount"]
            )
        self.assertAlmostEqual(comm1, 51.0, places=4)
        self.assertAlmostEqual(comm2, 52.0, places=4)
        # Forward logistics and DiscountForServicesRefund must be excluded, leaving only PremiumPlus (1%)
        self.assertAlmostEqual(other1, 1.0, places=4)
        self.assertAlmostEqual(penalty1, 0.5, places=4)


if __name__ == "__main__":
    unittest.main()
