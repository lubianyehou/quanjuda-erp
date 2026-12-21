import unittest


class CredentialErrorTests(unittest.TestCase):
    def test_wb_gateway_json_becomes_readable_message(self):
        from erp.credentials import _friendly_provision_error

        raw = (
            '{"header":"","requestId":"139ccaddd54af7616a66561c2a840ec1",'
            '"origin":"ag-common","timestamp":"2026-12-03T01:58:08Z"}'
        )
        message = _friendly_provision_error("wb", "", raw)

        self.assertIn("WB API 拒绝了店铺验证请求", message)
        self.assertIn("139ccaddd54af7616a66561c2a840ec1", message)
        self.assertNotIn('{"header"', message)

    def test_wb_unauthorized_explains_token_problem(self):
        from erp.credentials import _friendly_provision_error

        raw = (
            '{"status":401,"statusText":"Unauthorized",'
            '"requestId":"request-401","origin":"ag-common"}'
        )
        message = _friendly_provision_error("wb", "", raw)

        self.assertIn("Token 无效或格式不完整", message)
        self.assertIn("HTTP 401", message)
        self.assertIn("request-401", message)

    def test_wb_forbidden_explains_permission_problem(self):
        from erp.credentials import _friendly_provision_error

        raw = 'WB HTTP 403: {"requestId":"request-403","origin":"ag-common"}'
        message = _friendly_provision_error("wb", "", raw)

        self.assertIn("没有访问店铺信息的权限", message)
        self.assertIn("request-403", message)

    def test_wb_friendly_powershell_error_keeps_request_id(self):
        from erp.credentials import _friendly_provision_error

        raw = (
            "WB Token 无效或格式不完整（HTTP 401）。请重新复制完整 Token；"
            "requestId：request-from-powershell"
        )
        message = _friendly_provision_error("wb", "", raw)

        self.assertIn("HTTP 401", message)
        self.assertIn("request-from-powershell", message)


if __name__ == "__main__":
    unittest.main()
