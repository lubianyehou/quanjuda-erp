import unittest
from pathlib import Path


class SyncRunsUiTests(unittest.TestCase):
    def test_store_api_error_is_prioritized_over_unmatched_sku(self):
        source = (
            Path(__file__).resolve().parents[1] / "static" / "app.js"
        ).read_text(encoding="utf-8")

        self.assertIn("function syncRunNote(r)", source)
        self.assertIn("errors.find(item=>!item.platform_sku&&item.error)", source)
        self.assertIn("const note=syncRunNote(r)", source)


if __name__ == "__main__":
    unittest.main()
