"""Logs hide tokens and long numeric IDs."""
from pathlib import Path
import asyncio
import io
import logging
import os
import sys

os.environ.setdefault("BOT_TOKEN", "1:test")
ROOT = Path(__file__).resolve().parents[1]
for _p in (str(ROOT), str(Path(__file__).resolve().parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


import watchdog  # noqa: E402
from support import BotCase  # noqa: E402
from wbsbot.logs import MaskingFormatter, mask_sensitive, setup_logging  # noqa: E402
from wbsbot.telegram import send_status  # noqa: E402


class LoggingPrivacyTests(BotCase):
    def test_setup_logging_silences_httpx_urls(self):
        import logging
        setup_logging()
        self.assertGreaterEqual(logging.getLogger("httpx").level, logging.WARNING)
        self.assertGreaterEqual(logging.getLogger("httpcore").level, logging.WARNING)

    def test_send_failure_log_has_no_chat_id(self):
        class Resp:
            status_code = 400
            text = '{"ok": false}'

            def json(self):
                return {"ok": False,
                        "description": "Bad Request: chat not found"}

        class Http:
            async def post(self, *args, **kwargs):
                return Resp()

        with self.assertLogs("flatbot", level="WARNING") as cm:
            res = asyncio.run(send_status(
                Http(), self.cfg, 987654321, "hi"))
        self.assertEqual(res, "drop")
        self.assertNotIn("987654321", "\n".join(cm.output))

    def test_mask_sensitive_hides_token_and_long_ids(self):
        token = "123456789:AAH" + "x" * 30
        text = ("POST https://api.telegram.org/bot" + token +
                "/sendMessage chat_id=987654321 subs=12345678 price=650")
        for fn in (mask_sensitive, watchdog.mask_sensitive):
            masked = fn(text)
            self.assertNotIn(token, masked)
            self.assertNotIn("987654321", masked)
            self.assertNotIn("12345678", masked)
            self.assertIn("<token>/sendMessage", masked)
            self.assertIn("chat_id=<id>", masked)
            self.assertIn("price=650", masked)

    def test_log_formatter_masks_message_and_traceback(self):
        import io
        import logging
        token = "123456:AA" + "z" * 30
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(MaskingFormatter("%(message)s"))
        logger = logging.getLogger("mask-test")
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
        try:
            logger.warning("chat_id=%s url=https://api.telegram.org/bot%s/getUpdates",
                           987654321, token)
            try:
                raise RuntimeError("send to 987654321 failed: bot" + token)
            except RuntimeError:
                logger.exception("failed")
        finally:
            logger.removeHandler(handler)
        out = stream.getvalue()
        self.assertNotIn("987654321", out)
        self.assertNotIn(token, out)
        self.assertIn("<token>/getUpdates", out)
        self.assertIn("chat_id=<id>", out)
        self.assertIn("send to <id> failed", out)


if __name__ == "__main__":
    unittest.main()
