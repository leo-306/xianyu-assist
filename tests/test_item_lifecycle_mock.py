import json
import tempfile
import unittest
from pathlib import Path

from app.db_manager import DBManager
from app.services import item_lifecycle as lc
from utils import risk_control
from utils.xianyu_utils import generate_sign

COOKIE = "unb=1; _m_h5_tk=tok123_9999999999999; _m_h5_tk_enc=enc1"


class FakeService(lc.XianyuItemLifecycleService):
    def __init__(self, db, responses):
        super().__init__(db)
        self.responses = list(responses)
        self.calls = []

    async def _post(self, url, params, data_val, cookies_str):
        self.calls.append({"url": url, "params": params, "data": json.loads(data_val), "cookies": cookies_str})
        return self.responses.pop(0)


def ok(data=None, set_cookie=None):
    return ({"ret": ["SUCCESS::调用成功"], "data": data or {}}, set_cookie or [])


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DBManager(str(Path(self.tmp.name) / "t.db"))
        self.db.save_cookie("acc1", COOKIE)
        risk_control.registry._guards.clear()

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    async def test_signature_and_token_merge_persisted(self):
        svc = FakeService(self.db, [ok({}, ["_m_h5_tk=newtok_1; Path=/", "_m_h5_tk_enc=newenc; Path=/"])])
        await svc.mtop("acc1", "mtop.taobao.idle.item.downshelf", "2.0", {"itemId": "1"})
        call = svc.calls[0]
        expect = generate_sign(call["params"]["t"], "tok123", '{"itemId":"1"}')
        self.assertEqual(call["params"]["sign"], expect)
        self.assertEqual(call["params"]["appKey"], "34839810")
        self.assertIn("_m_h5_tk=newtok_1", self.db.get_cookie("acc1"))
        self.assertIn("unb=1", self.db.get_cookie("acc1"))

    async def test_token_expired_retries_once_with_new_token(self):
        svc = FakeService(self.db, [
            ({"ret": ["FAIL_SYS_TOKEN_EXOIRED::令牌过期"]}, ["_m_h5_tk=fresh_1"]),
            ok({"x": 1}),
        ])
        data = await svc.mtop("acc1", "a.b", "1.0", {"k": 1})
        self.assertEqual(data, {"x": 1})
        self.assertEqual(len(svc.calls), 2)
        self.assertNotEqual(svc.calls[0]["params"]["sign"], svc.calls[1]["params"]["sign"])

    async def test_downshelf_uses_v2(self):
        svc = FakeService(self.db, [ok()])
        r = await svc.downshelf_item("acc1", "111")
        self.assertIn("/mtop.taobao.idle.item.downshelf/2.0/", svc.calls[0]["url"])
        self.assertEqual(svc.calls[0]["data"], {"itemId": "111"})
        self.assertEqual(r["listing_status"], "off_shelf")

    async def test_reshelf_forces_item_status_zero(self):
        detail = {
            "itemId": "111",
            "itemStatus": "-2",
            "itemTextDTO": {"title": "T\nD", "desc": "T\nD"},
            "itemPriceDTO": {"priceInCent": "990"},
            "itemPostFeeDTO": {"canFreeShipping": "true", "supportFreight": "false", "onlyTakeSelf": "false"},
            "responseOnlyJunk": {"a": 1},
        }
        svc = FakeService(self.db, [ok(detail), ok()])
        await svc.reshelf_item("acc1", "111")
        self.assertIn("editDetail/1.0", svc.calls[0]["url"])
        self.assertIn("idleitem.edit/1.0", svc.calls[1]["url"])
        sent = svc.calls[1]["data"]
        self.assertEqual(sent["itemStatus"], "0")
        self.assertEqual(sent["itemId"], "111")
        self.assertEqual(sent["bizcode"], "pcMainPublish")
        self.assertIs(sent["itemPostFeeDTO"]["canFreeShipping"], True)
        self.assertIs(sent["itemPostFeeDTO"]["supportFreight"], False)
        self.assertNotIn("responseOnlyJunk", sent)

    async def test_edit_keeps_status_and_applies_overrides(self):
        self.db.save_item_info("acc1", "111", {"title": "旧标题", "price": "9.90"})
        detail = {
            "itemId": "111",
            "itemStatus": "0",
            "itemTextDTO": {"title": "旧标题\n旧正文", "desc": "x"},
            "itemPriceDTO": {"priceInCent": "990"},
        }
        svc = FakeService(self.db, [ok(detail), ok()])
        await svc.edit_item("acc1", "111", {"title": "新标题", "price": 12.9})
        sent = svc.calls[1]["data"]
        self.assertEqual(sent["itemStatus"], "0")
        self.assertEqual(sent["itemTextDTO"]["title"], "新标题\n旧正文")
        self.assertEqual(sent["itemPriceDTO"]["priceInCent"], "1290")
        saved = self.db.get_item_info("acc1", "111")
        self.assertEqual(saved["item_title"], "新标题")
        self.assertEqual(saved["item_price"], "12.90")

    async def test_remote_item_detail_syncs_local(self):
        svc = FakeService(self.db, [ok({
            "itemDO": {
                "title": "练字字帖排版练习工程",
                "desc": "练字字帖排版练习工程\n支持田字格排版",
                "soldPrice": "9.90",
                "itemStatus": 0,
                "browseCnt": 42,
                "wantCnt": 3,
                "imageInfos": [{"url": "https://img.alicdn.com/test.jpg"}],
            }
        })])
        out = await svc.get_remote_item_detail("acc1", "888")
        self.assertIn("/mtop.taobao.idle.pc.detail/1.0/", svc.calls[0]["url"])
        self.assertEqual(out["browse_count"], 42)
        self.assertEqual(out["listing_status"], "on_sale")
        self.assertIsNotNone(self.db.get_item_info("acc1", "888"))

    async def test_remote_item_detail_marks_minus_9_as_audit_blocked(self):
        svc = FakeService(self.db, [ok({
            "itemDO": {
                "title": "敏感品牌词商品",
                "desc": "敏感品牌词商品",
                "soldPrice": "1.99",
                "itemStatus": -9,
                "browseCnt": 1,
                "wantCnt": 0,
            }
        })])
        out = await svc.get_remote_item_detail("acc1", "999")
        self.assertEqual(out["listing_status"], "audit_blocked")
        saved = self.db.get_item_info("acc1", "999")
        self.assertEqual(saved["listing_status"], "audit_blocked")

    async def test_polish_v1_treats_polish_again_as_idempotent_and_skips_non_on_sale(self):
        from unittest.mock import patch
        from utils import item_polish

        self.assertTrue(item_polish.POLISH_URL.endswith("/1.0/"))
        self.db.save_item_info("acc1", "101", {"title": "在售A", "price": "0.99"})
        self.db.save_item_info("acc1", "102", {"title": "在售B", "price": "1.99"})
        self.db.save_item_info("acc1", "103", {"title": "被屏蔽C", "price": "1.99"})
        with self.db.lock:
            self.db.conn.execute("UPDATE item_info SET listing_status='audit_blocked' WHERE item_id='103'")
            self.db.conn.commit()

        fake_results = [
            {"success": True, "already_polished": False, "message": "SUCCESS::调用成功", "cookies_str": COOKIE},
            {
                "success": True,
                "already_polished": True,
                "message": "FAIL_BIZ_IDLEITEM_POLISH_AGAIN::宝贝已经擦亮过了，请刷新一下~",
                "cookies_str": COOKIE,
            },
        ]

        async def _fake_polish(session, cookies_str, item_id, timeout=20):
            return fake_results.pop(0)

        with patch("utils.item_polish.polish_item", side_effect=_fake_polish):
            res = await item_polish.polish_account_items("acc1", COOKIE, interval=0, db=self.db)
        self.assertEqual(res["total"], 2)  # 自动跳过 audit_blocked 的 103
        self.assertEqual(res["newly_polished"], 1)
        self.assertEqual(res["already_polished"], 1)
        self.assertEqual(res["failed"], 0)

    def test_new_publish_polish_business_response_is_a_normal_skip(self):
        from utils.item_polish import is_new_item_skip

        self.assertTrue(is_new_item_skip("FAIL_BIZ_IDLEITEM_POLISH::新发布商品24小时内暂时无法擦亮"))
        self.assertFalse(is_new_item_skip("FAIL_BIZ_IDLEITEM_POLISH_AGAIN::已擦亮"))
        self.assertFalse(is_new_item_skip("FAIL_SYS_USER_VALIDATE::RGV587_ERROR 新发布"))

    async def test_seller_verify_error_mapped(self):
        svc = FakeService(self.db, [({"ret": ["FAIL_BIZ_STRONG_VALID_VERIFY_INFO::未签署相关认证协议"]}, [])])
        with self.assertRaises(lc.SellerVerifyRequiredError):
            await svc.mtop("acc1", "a.b", "1.0", {})

    async def test_risk_marker_trips_breaker_and_blocks_next_call(self):
        svc = FakeService(self.db, [({"ret": ["FAIL_SYS_USER_VALIDATE::RGV587_ERROR::哎哟喂,被挤爆啦"]}, [])])
        with self.assertRaises(lc.RiskBlockedError):
            await svc.mtop("acc1", "a.b", "1.0", {})
        with self.assertRaises(lc.RiskBlockedError) as cm:
            await svc.mtop("acc1", "a.b", "1.0", {})
        self.assertGreater(cm.exception.extra["remaining_seconds"], 0)
        self.assertEqual(len(svc.calls), 1)  # 熔断期间不再发请求

    def test_publish_payload_matches_captured_template(self):
        captured = json.load(open("data/captured_publish_payload.json", encoding="utf-8")) \
            if Path("data/captured_publish_payload.json").exists() else None
        img = {"url": "https://img.alicdn.com/x.jpg", "widthSize": 1800, "heightSize": 1800}
        loc = {
            "prov": "浙江",
            "city": "杭州",
            "area": "余杭区",
            "division_id": 330110,
            "gps": "30.379809,119.764982",
            "poi_id": "B023B07SGS",
            "poi_name": "径山寺",
        }
        p = lc.build_publish_payload("标题", "正文", 9.9, [img], location=loc)
        self.assertEqual(p["itemPriceDTO"]["priceInCent"], "990")
        self.assertEqual(p["itemTextDTO"]["title"], "标题\n正文")
        self.assertEqual(p["itemCatDTO"]["catId"], "50023914")
        self.assertTrue(p["imageInfoDOList"][0]["major"])
        if captured:
            self.assertEqual(set(p.keys()), set(captured.keys()))
            self.assertEqual(p["itemAddrDTO"], captured["itemAddrDTO"])
            self.assertEqual(p["itemLabelExtList"], captured["itemLabelExtList"])
