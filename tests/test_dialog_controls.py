import re
import unittest
from pathlib import Path


class DialogControlTests(unittest.TestCase):
    def test_cancel_and_close_buttons_never_submit_forms(self):
        root = Path(__file__).resolve().parents[1]
        html = (root / "static" / "index.html").read_text(encoding="utf-8")
        buttons = re.findall(r"<button\b[^>]*data-close-dialog[^>]*>", html)

        self.assertGreater(len(buttons), 0)
        for button in buttons:
            self.assertRegex(button, r'type="button"')

        script = (root / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn("button.closest('dialog')?.close('cancel')", script)


if __name__ == "__main__":
    unittest.main()
