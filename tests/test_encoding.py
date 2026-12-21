import unittest


class EncodingTests(unittest.TestCase):
    def test_utf8_marketplace_names(self):
        from erp.collectors import _decode_output
        value = "Прекрасная Ванна · Росточек · Качеля до 15 кг"
        self.assertEqual(_decode_output(value.encode("utf-8")), value)

    def test_gb18030_fallback(self):
        from erp.collectors import _decode_output
        value = "历史错误信息"
        self.assertEqual(_decode_output(value.encode("gb18030")), value)

    def test_ozon_rate_limit_variants_are_retryable(self):
        from erp.collectors import _is_rate_limited

        self.assertTrue(_is_rate_limited("429 Too Many Requests"))
        self.assertTrue(_is_rate_limited("rate limit exceeded"))
        self.assertFalse(_is_rate_limited("403 Forbidden"))


if __name__ == "__main__":
    unittest.main()
