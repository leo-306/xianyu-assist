import asyncio
import tempfile
import unittest
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.db_manager import DBManager
from app.routers.open_api import create_open_api_admin_router
from app.services.item_lifecycle import XianyuItemLifecycleService
from app.services.open_api_store import OpenApiStore
from app.services.shelf_scheduler import ShelfScheduler
from app.services.xianyu_radar import XianyuRadarService, parse_radar_item


def _make_raw_search_item(item_id, title, price, want_text, want_num="0", area="广东"):
    return {
        "data": {
            "item": {
                "main": {
                    "clickParam": {
                        "args": {
                            "item_id": item_id,
                            "wantNum": want_num,
                            "displayPrice": str(price),
                            "catId": "50023914",
                            "tagname": "包邮",
                            "publishTime": "1796000000000",
                        }
                    },
                    "exContent": {
                        "area": area,
                        "picUrl": f"//img.alicdn.com/{item_id}.jpg",
                        "detailParams": {
                            "itemId": item_id,
                            "title": title,
                            "soldPrice": str(price),
                            "userNick": "卖家测试",
                        },
                        "fishTags": {
                            "r3": {
                                "tagList": [
                                    {"data": {"content": want_text}},
                                ]
                            }
                        },
                    },
                }
            }
        }
    }


class StubRadarLifecycle(XianyuItemLifecycleService):
    async def mtop(self, cookie_id, api, version, data):
        return {
            "resultList": [
                _make_raw_search_item("1001", "小学生练字字帖电子版可打印", "1.99", "914人想要"),
                _make_raw_search_item("1002", "比特币矿机私服教程", "9.90", "1.2万人想要"),
                _make_raw_search_item("1003", "微信小程序商城源码完整版", "0.99", "320人想要"),
            ]
        }


class XianyuRadarTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DBManager(str(Path(self.tmp.name) / "t.db"))
        self.db.save_cookie("acc1", "unb=1; _m_h5_tk=a_1")
        self.store = OpenApiStore(self.db)
        self.store.ensure_tables()
        self.svc = StubRadarLifecycle(self.db)
        self.sched = ShelfScheduler(self.db, self.store, self.svc)
        app = FastAPI()
        app.include_router(
            create_open_api_admin_router(
                self.db, self.store, self.svc, self.sched,
                get_current_user=lambda: {"username": "admin", "user_id": 1},
            )
        )
        self.client = TestClient(app)

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def test_parse_radar_item_handles_wan_and_protocol_relative_url(self):
        raw = _make_raw_search_item("2001", "英语学习笔记电子版", "1.50", "1.5万人想要")
        parsed = parse_radar_item(raw)
        self.assertEqual(parsed["want_count"], 15000)
        self.assertEqual(parsed["price"], 1.5)
        self.assertTrue(parsed["pic_url"].startswith("https://"))

    def test_radar_search_sorts_by_want_and_tags_compliance(self):
        radar = XianyuRadarService(self.db, self.svc)
        res = asyncio.run(radar.search_hot_items("acc1", keyword="字帖", category="digital_docs", pages=1, min_want=100))
        self.assertEqual(res["total"], 3)
        self.assertEqual([x["item_id"] for x in res["items"]], ["1002", "1001", "1003"])
        self.assertEqual(res["items"][0]["compliance"]["risk_level"], "RED")
        self.assertEqual(res["items"][1]["compliance"]["risk_level"], "GREEN")

    def test_radar_clone_enqueues_catalog_entry(self):
        r = self.client.post("/api/open-api/radar/clone", json={
            "cookie_id": "acc1",
            "source_item_id": "1001",
            "source_title": "小学生练字字帖电子版可打印",
            "price": 0.99,
            "delivery_content": "百度网盘 https://pan.baidu.com/s/demo",
            "auto_prepare": False,
        })
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["success"])
        self.assertEqual(r.json()["entry"]["status"], "ready")
        rows = self.store.list_catalog("acc1", "ready")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["price"], 0.99)

    def test_quick_clone_holds_in_draft_until_user_completes_and_promotes(self):
        r = self.client.post("/api/open-api/radar/clone", json={
            "cookie_id": "acc1",
            "source_item_id": "1001",
            "source_title": "小学生练字字帖电子版可打印",
            "price": 1.99,
            "delivery_content": "",
            "pipeline": {"title_mode": "template", "description_mode": "template", "cover_mode": "template_card"},
            "auto_prepare": True,
            "quick_clone": True,
        })
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["needs_completion"])
        eid = r.json()["entry"]["id"]
        # 后台预生成完成后停留在 draft（待补全），绝不会被调度器误上架
        entry = self.store.get_catalog_entry(eid)
        self.assertEqual(entry["status"], "draft")
        self.assertTrue(entry["prepared_title"].endswith("学习参考资料"))
        self.assertEqual(self.store.list_catalog("acc1", "ready"), [])

        # 用户补齐网盘链接并确认转入待发池
        upd = self.client.put(f"/api/open-api/catalog/{eid}", json={
            "prepared_title": "小学生田字格练字字帖电子版可打印",
            "prepared_description": "已补齐完整说明",
            "price": 0.99,
            "delivery_content": "百度网盘 https://pan.baidu.com/s/new 提取码 9999",
            "status": "ready",
        })
        self.assertEqual(upd.status_code, 200, upd.text)
        promoted = self.store.get_catalog_entry(eid)
        self.assertEqual(promoted["status"], "ready")
        self.assertEqual(promoted["price"], 0.99)
        self.assertIn("提取码 9999", promoted["delivery_content"])

    def test_radar_export_excel_contains_headers_and_rows(self):
        import io
        from openpyxl import load_workbook

        r = self.client.post("/api/open-api/radar/export", json={
            "query_keyword": "电子资料 学习笔记",
            "items": [
                {
                    "item_id": "1001",
                    "title": "全新现货电路 第6版资料套装",
                    "price": 14.9,
                    "want_count": 459,
                    "hot_score": 520.5,
                    "item_url": "https://www.goofish.com/item?id=1001",
                    "pic_url": "https://img.alicdn.com/1001.jpg",
                    "seller_nick": "上岸资料",
                    "area": "湖南",
                    "tags": ["包邮"],
                    "compliance": {"risk_level": "GREEN"},
                }
            ],
        })
        self.assertEqual(r.status_code, 200)
        self.assertIn("spreadsheetml.sheet", r.headers["content-type"])
        wb = load_workbook(io.BytesIO(r.content))
        ws = wb.active
        headers = [ws.cell(row=1, column=i).value for i in range(1, 15)]
        self.assertIn("标题", headers)
        self.assertIn("闲鱼链接", headers)
        self.assertIn("售价(元)", headers)
        self.assertIn("在线资源地址", headers)
        self.assertIn("提取码", headers)
        self.assertEqual(ws.cell(row=2, column=2).value, "全新现货电路 第6版资料套装")
        self.assertEqual(ws.cell(row=2, column=7).value, "https://www.goofish.com/item?id=1001")
