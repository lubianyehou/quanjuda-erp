import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class AccountTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["ERP_DB_PATH"] = str(Path(self.tmp.name) / "test.db")
        from erp.db import init_db
        init_db()

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("ERP_DB_PATH", None)

    def test_ozon_account_keeps_two_api_statuses_without_exposing_secret_reference(self):
        from server import _accounts, _create_account
        with patch(
            "server.provision_credentials",
            return_value={
                "credential_ref": "data/credentials/test.dpapi.json",
                "identity": "测试Ozon店",
                "ads_supported": True,
            },
        ):
            created = _create_account(
                {
                    "platform": "ozon",
                    "name": "测试Ozon店",
                    "settlement_currency": "RUB",
                    "seller_client_id": "1",
                    "seller_api_key": "secret",
                    "performance_client_id": "2",
                    "performance_client_secret": "secret2",
                }
            )
        self.assertTrue(created["ads_supported"])
        account = next(item for item in _accounts() if item["id"] == created["id"])
        self.assertEqual(account["identity_expected"], "测试Ozon店")
        self.assertEqual(account["api_configured"], 1)
        self.assertNotIn("credential_ref", account)

    def test_existing_ozon_account_can_add_performance_credentials(self):
        from server import _accounts, _update_ozon_performance
        from erp.db import transaction

        with transaction() as conn:
            account_id = int(
                conn.execute(
                    """INSERT INTO accounts
                       (platform,name,settlement_currency,identity_expected,credential_ref,ads_supported)
                       VALUES('ozon','新Ozon店','RUB','新Ozon店','data/credentials/test.json',0)"""
                ).lastrowid
            )
        with patch("server.provision_ozon_performance_credentials") as provision:
            updated = _update_ozon_performance(
                account_id,
                {
                    "performance_client_id": "performance-id",
                    "performance_client_secret": "performance-secret",
                },
            )
        self.assertTrue(updated["ads_supported"])
        provision.assert_called_once()
        account = next(item for item in _accounts() if item["id"] == account_id)
        self.assertEqual(account["ads_supported"], 1)


if __name__ == "__main__":
    unittest.main()
