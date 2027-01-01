import unittest
from unittest.mock import Mock, patch

import telegram_control


class TelegramApiErrorTests(unittest.TestCase):
    @patch.object(telegram_control.requests, "post")
    def test_call_reports_http_status_and_telegram_description_without_token(self, post):
        response = Mock()
        response.status_code = 409
        response.ok = False
        response.json.return_value = {
            "ok": False,
            "description": "Conflict: another getUpdates request is active",
        }
        post.return_value = response

        with self.assertRaisesRegex(
            RuntimeError, "Telegram getUpdates failed: HTTP 409: Conflict"
        ) as raised:
            telegram_control._call("secret-token", "getUpdates", {"timeout": 1})

        # The token must not appear in the surfaced exception. It is necessarily
        # present in the mocked request URL, so inspecting call_args is incorrect.
        self.assertNotIn("secret-token", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
