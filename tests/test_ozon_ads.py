import unittest
from pathlib import Path
from unittest.mock import patch


class OzonAdsTests(unittest.TestCase):
    def test_multi_sku_campaign_is_allocated_by_external_id(self):
        from erp.collectors import collect_ozon_ads

        payload = {
            "state": "OK",
            "reportUuid": "test-report",
            "summary": [
                {"campaignId": "multi", "spend": 30},
                {"campaignId": "single", "spend": 7},
            ],
            "rows": [
                {"campaignId": "multi", "sku": "A", "spend": 10},
                {"campaignId": "multi", "sku": "B", "spend": 20},
            ],
        }
        bindings = [
            {
                "campaign_id": "multi",
                "platform_sku": "sku-a",
                "external_id": "A",
            },
            {
                "campaign_id": "multi",
                "platform_sku": "sku-b",
                "external_id": "B",
            },
            {
                "campaign_id": "single",
                "platform_sku": "sku-c",
                "external_id": None,
            },
        ]

        with patch(
            "erp.collectors.resolve_credential_path", return_value=Path(__file__)
        ), patch("erp.collectors._run", return_value=payload):
            result = collect_ozon_ads(
                "2026-10-20", "2026-10-20", bindings, {"credential_ref": "test"}
            )

        self.assertEqual(
            result["items"], {"sku-a": 10.0, "sku-b": 20.0, "sku-c": 7.0}
        )


if __name__ == "__main__":
    unittest.main()
