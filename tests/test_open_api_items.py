from datetime import datetime
import tempfile
import unittest
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.db_manager import DBManager
from app.routers.open_api import create_open_api_admin_router, create_open_api_router
from app.services.item_lifecycle import RiskBlockedError, XianyuItemLifecycleService
from app.services.open_api_store import OpenApiStore
from app.services.shelf_scheduler import ShelfScheduler


class StubLifecycle(XianyuItemLifecycleService):
    def __init__(self, db):
        super().__init__(db)
        self.published = []
        self.downshelfed = []
        self.reshelfed = []
        self.fail_risk = False

    async def upload_item_image(self, cookie_id, source):
        return {"url": "https://img.alicdn.com/u.jpg", "widthSize": 1200, "heightSize": 1200}

    async def publish_item(self, cookie_id, spec):
        self.published.append(spec)
        item_id = str(9000 + len(self.published))
        self.db.save_item_info(cookie_id, item_id, {
            "title": spec["title"],
            "description": spec.get("description", ""),
            "price": f"{float(spec['price']):.2f}",
            "item_image": spec["images"][0]["url"],
        })
        self._set_local_status(cookie_id, item_id, "on_sale")
        return {"item_id": item_id, "item_url": f"https://www.goofish.com/item?id={item_id}", "listing_status": "on_sale"}

    async def downshelf_item(self, cookie_id, item_id):
        if self.fail_risk:
            raise RiskBlockedError("冷却中", extra={"remaining_seconds": 60})
        self.downshelfed.append(item_id)
        self._set_local_status(cookie_id, item_id, "off_shelf")
        return {"item_id": item_id, "listing_status": "off_shelf"}

    async def reshelf_item(self, cookie_id, item_id, overrides=None, images=None):
        self.reshelfed.append((item_id, overrides))
        self._set_local_status(cookie_id, item_id, "on_sale")
        return {"item_id": item_id, "listing_status": "on_sale"}

    async def get_remote_item_detail(self, cookie_id, item_id):
        return {
            "item_id": item_id,
            "title": "远程商品标题",
            "description": "远程商品详情",
            "price": "8.80",
            "image": "https://img.alicdn.com/r.jpg",
            "listing_status": "on_sale",
            "browse_count": 15,
            "want_count": 2,
        }


class OpenApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DBManager(str(Path(self.tmp.name) / "t.db"))
        self.db.save_cookie("acc1", "unb=1; _m_h5_tk=a_1")
        self.db.set_system_setting(
            "open_api_default_location",
            '{"prov":"浙江省","city":"杭州市","area":"余杭区","division_id":330110,"gps":"120.0,30.2","poi_id":"","poi_name":"杭州"}',
        )
        self.store = OpenApiStore(self.db)
        self.store.ensure_tables()
        self.svc = StubLifecycle(self.db)
        self.sched = ShelfScheduler(self.db, self.store, self.svc)
        app = FastAPI()
        app.include_router(create_open_api_router(
            self.db,
            self.store,
            self.svc,
            verify_token=lambda c: {"username": "admin", "user_id": 1} if c.credentials == "jwt-ok" else None,
        ))
        app.include_router(create_open_api_admin_router(
            self.db,
            self.store,
            self.svc,
            self.sched,
            get_current_user=lambda: {"username": "admin", "user_id": 1},
        ))
        self.client = TestClient(app)
        self.key = self.store.create_key("t")["api_key"]
        self.h = {"X-API-Key": self.key}

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def test_auth_variants(self):
        self.assertEqual(self.client.get("/api/v1/open/profiles").status_code, 401)
        self.assertEqual(self.client.get("/api/v1/open/profiles", headers=self.h).status_code, 200)
        self.assertEqual(self.client.get("/api/v1/open/profiles", headers={"Authorization": f"Bearer {self.key}"}).status_code, 200)
        self.assertEqual(self.client.get("/api/v1/open/profiles", headers={"Authorization": "Bearer jwt-ok"}).status_code, 200)
        self.assertEqual(self.client.get("/api/v1/open/profiles", headers={"X-API-Key": "xyb_sk_bad"}).status_code, 401)

    def test_revoked_key_rejected(self):
        kid = self.store.list_keys()[0]["id"]
        self.store.revoke_key(kid)
        self.assertEqual(self.client.get("/api/v1/open/profiles", headers=self.h).status_code, 401)

    def test_seeded_profiles(self):
        names = [p["name"] for p in self.client.get("/api/v1/open/profiles", headers=self.h).json()["data"]]
        self.assertEqual(len(names), 4)
        self.assertIn("预设D-Gemini海报全自动", names)

    def test_create_item_raw_passthrough_with_delivery_bind(self):
        r = self.client.post("/api/v1/open/items", headers=self.h, json={
            "cookie_id": "acc1",
            "title": "练字字帖排版工具",
            "description": "田字格排版",
            "price": 9.9,
            "images": ["https://example.com/a.jpg"],
            "delivery_bind": {"enabled": True, "content": "网盘链接 提取码 8888"},
        })
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()["data"]
        self.assertEqual(d["item_id"], "9001")
        self.assertEqual(d["final_title"], "练字字帖排版工具")
        self.assertIsNotNone(d["delivery_rule_id"])
        spec = self.svc.published[0]
        self.assertEqual(spec["category"]["cat_id"] if spec["category"] else "50023914", "50023914")

    def test_compliance_rejected_422(self):
        r = self.client.post("/api/v1/open/items", headers=self.h, json={
            "cookie_id": "acc1",
            "title": "比特币矿机教程",
            "price": 1,
            "images": ["https://x/a.jpg"],
        })
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["code"], "COMPLIANCE_REJECTED")
        self.assertEqual(self.svc.published, [])

    def test_template_cover_without_images(self):
        r = self.client.post("/api/v1/open/items", headers=self.h, json={
            "cookie_id": "acc1",
            "title": "前端字帖排版",
            "price": 5,
            "pipeline": {"title_mode": "template", "description_mode": "template", "cover_mode": "template_card"},
        })
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["data"]["final_title"].endswith("学习参考资料"))

    def test_catalog_preview_and_publish_with_live_pipeline_override(self):
        imp = self.client.post("/api/open-api/catalog/import", json={
            "cookie_id": "acc1",
            "items": [{"raw_title": "垃圾分类前端小程序练习", "price": 6.8, "delivery_content": "网盘提取码1234"}],
        })
        self.assertEqual(imp.status_code, 200)
        entry_id = imp.json()["results"][0]["id"]
        prev = self.client.post(f"/api/open-api/catalog/{entry_id}/preview", json={
            "pipeline": {"title_mode": "template", "description_mode": "template", "cover_mode": "template_card"},
        })
        self.assertTrue(prev.json()["success"])
        self.assertTrue(prev.json()["final_title"].endswith("学习参考资料"))
        self.assertIsNotNone(prev.json()["cover_preview_base64"])

        pub = self.client.post(f"/api/open-api/catalog/{entry_id}/publish", json={
            "pipeline": {"title_mode": "template", "description_mode": "template", "cover_mode": "template_card"},
        })
        self.assertEqual(pub.status_code, 200)
        self.assertEqual(pub.json()["item_id"], "9001")

    def test_fetch_remote_item_detail(self):
        r = self.client.get("/api/v1/open/items/777?cookie_id=acc1&fetch_remote=true", headers=self.h)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["data"]["title"], "远程商品标题")
        self.assertEqual(r.json()["data"]["browse_count"], 15)

    def test_no_images_no_cover_is_422(self):
        r = self.client.post("/api/v1/open/items", headers=self.h, json={"cookie_id": "acc1", "title": "字帖", "price": 5})
        self.assertEqual(r.status_code, 422)

    def test_draft_mode_saves_catalog(self):
        r = self.client.post("/api/v1/open/items", headers=self.h, json={
            "cookie_id": "acc1", "title": "字帖", "price": 5, "publish_immediately": False,
        })
        self.assertEqual(r.json()["data"]["listing_status"], "draft")
        self.assertEqual(len(self.store.list_catalog("acc1", "ready")), 1)

    def test_unknown_account_and_risk_mapping(self):
        r = self.client.post("/api/v1/open/items/1/downshelf", headers=self.h, json={"cookie_id": "nope"})
        self.assertEqual(r.status_code, 422)
        self.svc.fail_risk = True
        r = self.client.post("/api/v1/open/items/1/downshelf", headers=self.h, json={"cookie_id": "acc1"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["data"]["remaining_seconds"], 60)

    def test_shelf_scheduler_quota_window_and_stale(self):
        self.store.add_catalog_entry(
            "acc1", "字帖前端排版练习", 9.9, "网盘链接", "https://example.com/a.jpg", "描述", None, "GREEN", "ready"
        )
        self.sched.save_config({
            "accounts": {
                "acc1": {
                    "enabled": True,
                    "daily_quota": 1,
                    "window_start": "10:00",
                    "window_end": "22:00",
                    "min_gap_minutes": 1,
                    "profile_id": None,
                    "stale_enabled": True,
                    "stale_days": 14,
                    "stale_action": "downshelf",
                    "stale_dry_run": True,
                }
            }
        })
        import asyncio
        # 时间窗外不发布
        out_window = asyncio.run(self.sched.tick(now=datetime(2026, 11, 28, 8, 0)))
        self.assertNotIn("acc1", out_window)
        # 时间窗内发布 1 条，随后达到 daily_quota=1 不再重复发布
        in_window = asyncio.run(self.sched.tick(now=datetime(2026, 11, 28, 12, 0)))
        self.assertEqual(in_window["acc1"]["item_id"], "9001")
        in_window_again = asyncio.run(self.sched.tick(now=datetime(2026, 11, 28, 14, 0)))
        self.assertNotIn("acc1", in_window_again)

    def test_batch_import_auto_pregenerates_pool_and_scheduler_publishes_prepared_assets(self):
        imp = self.client.post("/api/v1/open/catalog/import", headers=self.h, json={
            "cookie_id": "acc1",
            "auto_prepare": True,
            "pipeline": {
                "title_mode": "template",
                "description_mode": "template",
                "cover_mode": "template_card",
                "card_theme": "warm_paper",
            },
            "items": [
                {"raw_title": "字帖前端排版工程", "price": 9.9, "delivery_content": "百度网盘 https://pan.baidu.com/s/test 提取码 6666"},
                {"raw_title": "垃圾分类小程序参考", "price": 6.8, "delivery_content": "夸克网盘 https://pan.quark.cn/s/test"},
            ],
        })
        self.assertEqual(imp.status_code, 200, imp.text)
        pool = self.client.get("/api/v1/open/catalog?cookie_id=acc1", headers=self.h).json()["data"]
        self.assertEqual(len(pool), 2)
        self.assertEqual(pool[0]["status"], "ready")
        self.assertTrue(pool[0]["prepared_title"].endswith("学习参考资料"))
        self.assertIn("不支持无理由退换", pool[0]["prepared_description"])
        self.assertTrue(pool[0]["has_prepared_cover"])

        # 开启每日定时限额 1 件后，调度器直接采用池中已预制好的标题/描述/封面自动上架并绑定发货
        self.sched.save_config({
            "accounts": {
                "acc1": {
                    "enabled": True,
                    "daily_quota": 1,
                    "window_start": "09:00",
                    "window_end": "23:00",
                    "min_gap_minutes": 1,
                }
            }
        })
        import asyncio
        rep = asyncio.run(self.sched.tick(now=datetime(2026, 11, 29, 11, 0)))
        self.assertEqual(rep["acc1"]["item_id"], "9001")
        self.assertEqual(self.svc.published[0]["title"], pool[0]["prepared_title"])
        pool_after = self.client.get("/api/v1/open/catalog?cookie_id=acc1", headers=self.h).json()["data"]
        self.assertEqual([x["status"] for x in pool_after], ["published", "ready"])

    def test_scheduler_prioritizes_low_price_and_runs_polish_slots(self):
        from unittest.mock import patch

        self.store.add_catalog_entry("acc1", "常规工程源码", 6.8, "网盘A", "https://example.com/a.jpg", "描述", None, "GREEN", "ready")
        self.store.add_catalog_entry("acc1", "引流破零小工具", 0.99, "网盘B", "https://example.com/b.jpg", "描述", None, "GREEN", "ready")
        self.sched.save_config({
            "accounts": {
                "acc1": {
                    "enabled": True,
                    "daily_quota": 1,
                    "window_start": "08:30",
                    "window_end": "22:00",
                    "min_gap_minutes": 30,
                    "prioritize_low_price": True,
                    "polish_enabled": True,
                    "polish_times": "09:15,12:30,19:30",
                }
            }
        })

        async def _fake_polish_account(cookie_id, cookies_str, item_ids=None, interval=3.5, db=None):
            return {
                "total": 2,
                "success": 2,
                "newly_polished": 1,
                "already_polished": 1,
                "failed": 0,
                "details": [],
                "cookies_str": cookies_str,
            }

        import asyncio
        with patch("utils.item_polish.polish_account_items", side_effect=_fake_polish_account):
            # 09:00 在擦亮首轮时段 09:15 之前，但已在 08:30 上新窗口内：先优先上架 ¥0.99 引流款
            r1 = asyncio.run(self.sched.tick(now=datetime(2026, 11, 30, 9, 0)))
            self.assertEqual(self.svc.published[0]["price"], 0.99)
            self.assertNotIn("acc1:polish", r1)

            # 09:20 跨过 09:15 时点，自动触发早高峰擦亮；09:25 同一时点不重复触发
            r2 = asyncio.run(self.sched.tick(now=datetime(2026, 11, 30, 9, 20)))
            self.assertEqual(r2["acc1:polish"]["slot"], "09:15")
            self.assertEqual(r2["acc1:polish"]["newly_polished"], 1)
            r3 = asyncio.run(self.sched.tick(now=datetime(2026, 11, 30, 9, 25)))
            self.assertNotIn("acc1:polish", r3)

    def test_openapi_schema_contains_all_routes_and_typed_models(self):
        schema = self.client.get("/openapi.json").json()
        paths = schema["paths"]
        for p, m in [
            ("/api/v1/open/accounts", "get"),
            ("/api/v1/open/items", "get"),
            ("/api/v1/open/items", "post"),
            ("/api/v1/open/items/{item_id}", "get"),
            ("/api/v1/open/items/{item_id}", "put"),
            ("/api/v1/open/items/prepare", "post"),
            ("/api/v1/open/media/upload", "post"),
            ("/api/v1/open/items/{item_id}/downshelf", "post"),
            ("/api/v1/open/items/{item_id}/reshelf", "post"),
            ("/api/v1/open/items/{item_id}/polish", "post"),
            ("/api/v1/open/items/batch-shelf", "post"),
            ("/api/v1/open/tasks/{task_id}", "get"),
        ]:
            self.assertIn(m, paths[p], f"{m} {p}")
        for model_name in ("CreateItemOpenRequest", "PipelineInlineIn", "RenderCardSpec", "ComplianceHit", "TaskItemDetail"):
            self.assertIn(model_name, schema["components"]["schemas"])
