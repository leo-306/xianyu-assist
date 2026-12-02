"""Unit tests for app.services.feishu_qr_alert."""

import base64
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from PIL import Image

from app.services import feishu_qr_alert


def _sample_qr_data_url() -> str:
    img = Image.new("RGB", (60, 60), (255, 255, 255))
    for x in range(10, 50):
        for y in range(10, 50):
            if (x + y) % 2 == 0:
                img.putpixel((x, y), (0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


class TestFeishuQrAlert(unittest.IsolatedAsyncioTestCase):
    def test_render_qr_login_card_png(self):
        png = feishu_qr_alert.render_qr_login_card_png(
            _sample_qr_data_url(),
            cookie_id="2221732934637",
            reason="Token刷新失败: FAIL_SYS_SESSION_EXPIRED",
            generated_at="2026-12-02 20:30:00",
        )
        self.assertTrue(png.startswith(b"\x89PNG"))
        im = Image.open(io.BytesIO(png))
        self.assertEqual(im.size, (760, 960))

    def test_save_and_get_qr_alert_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(feishu_qr_alert, "QR_ALERT_DIR", Path(tmp)):
                png = b"\x89PNG\r\n\x1a\nfake"
                p = feishu_qr_alert.save_qr_alert_image("abcd1234efgh5678", png)
                self.assertTrue(p.exists())
                self.assertEqual(feishu_qr_alert.get_qr_alert_image_path("abcd1234efgh5678"), p)
                self.assertIsNone(feishu_qr_alert.get_qr_alert_image_path("../evil"))

    async def test_send_feishu_qr_card_with_image_key(self):
        captured = {}

        class _FakeResp:
            status = 200

            async def json(self, content_type=None):
                return {"code": 0, "msg": "success"}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        class _FakeSession:
            def post(self, url, json=None, timeout=None):
                captured["url"] = url
                captured["payload"] = json
                return _FakeResp()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        with (
            patch.object(feishu_qr_alert, "upload_feishu_image", AsyncMock(return_value="img_v3_testkey")),
            patch.object(feishu_qr_alert.aiohttp, "ClientSession", return_value=_FakeSession()),
        ):
            res = await feishu_qr_alert.send_feishu_qr_card(
                {
                    "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/test",
                    "app_id": "cli_test",
                    "app_secret": "sec_test",
                },
                cookie_id="2221732934637",
                reason="Cookie 已过期",
                image_bytes=b"\x89PNGfake",
                fallback_image_url="http://localhost:8080/qr-login-alerts/sess123456.png",
            )
        self.assertTrue(res["sent"])
        self.assertEqual(res["mode"], "card_with_image")
        self.assertEqual(res["image_key"], "img_v3_testkey")
        elements = captured["payload"]["card"]["elements"]
        self.assertTrue(any(e.get("tag") == "img" and e.get("img_key") == "img_v3_testkey" for e in elements))

    async def test_send_feishu_qr_card_fallback_without_app_creds(self):
        captured = {}

        class _FakeResp:
            status = 200

            async def json(self, content_type=None):
                return {"code": 0, "msg": "success"}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        class _FakeSession:
            def post(self, url, json=None, timeout=None):
                captured["payload"] = json
                return _FakeResp()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        with (
            patch.dict("os.environ", {"FEISHU_APP_ID": "", "FEISHU_APP_SECRET": ""}, clear=False),
            patch.object(feishu_qr_alert.aiohttp, "ClientSession", return_value=_FakeSession()),
        ):
            res = await feishu_qr_alert.send_feishu_qr_card(
                {"webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/test"},
                cookie_id="2221732934637",
                reason="Cookie 已过期",
                image_bytes=b"\x89PNGfake",
                fallback_image_url="http://localhost:8080/qr-login-alerts/sess123456.png",
            )
        self.assertTrue(res["sent"])
        self.assertEqual(res["mode"], "card_with_link")
        self.assertIn("sess123456.png", str(captured["payload"]))


if __name__ == "__main__":
    unittest.main()
