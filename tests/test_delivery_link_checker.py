import asyncio
import unittest
from app.services.delivery_link_checker import check_delivery_content, check_open_delivery_content, extract_links


class DeliveryLinkCheckerTests(unittest.IsolatedAsyncioTestCase):
    def test_extracts_supported_hosts(self):
        links = extract_links("https://pan.baidu.com/s/abc 提取码: 1234 https://pan.quark.cn/s/def https://example.com/x")
        self.assertEqual([provider for _, provider in links], ["baidu", "quark"])

    async def test_no_link_is_not_applicable_and_redacts_urls(self):
        self.assertEqual(await check_delivery_content("卡密 ABC"), {"status": "not_applicable", "links": []})
        class Response:
            status = 403
            url = type("URL", (), {"path": "/s/example"})()
            async def text(self, errors="replace"):
                return "验证码"
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return None

        class Session:
            def get(self, *args, **kwargs):
                return Response()

        session = Session()
        result = await check_open_delivery_content("https://pan.baidu.com/s/example", session=session)
        self.assertNotIn("url", result["links"][0])
        self.assertEqual(result["status"], "unknown")


if __name__ == "__main__":
    unittest.main()
