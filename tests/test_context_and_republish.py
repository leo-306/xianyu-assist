"""AI 上下文增强 & 商品售出后自动补发同款单元测试。"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from app.ai_reply_engine import AIReplyEngine
from app.services.auto_republish import AutoRepublishService, _extract_detail_fields
from app.services.open_api_store import OpenApiStore


class _FakeDB:
    """轻量内存 SQLite，用于隔离测试 AI 上下文与售出自动补发逻辑。"""

    def __init__(self):
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.lock = threading.RLock()
        self._init_schema()

    def _init_schema(self):
        with self.lock:
            self.conn.executescript(
                """
                CREATE TABLE ai_conversations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cookie_id TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    intent TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE orders (
                    order_id TEXT PRIMARY KEY,
                    item_id TEXT,
                    buyer_id TEXT,
                    amount TEXT DEFAULT '',
                    order_status TEXT DEFAULT 'unknown',
                    cookie_id TEXT,
                    system_shipped INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE item_info (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cookie_id TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    item_title TEXT,
                    item_description TEXT,
                    item_category TEXT,
                    item_price TEXT,
                    item_image TEXT,
                    item_detail TEXT,
                    listing_status TEXT DEFAULT 'on_sale',
                    published_at TIMESTAMP,
                    UNIQUE(cookie_id, item_id)
                );
                CREATE TABLE cards (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT UNIQUE,
                    type TEXT DEFAULT 'text',
                    text_content TEXT DEFAULT '',
                    description TEXT DEFAULT '',
                    user_id INTEGER DEFAULT 1,
                    enabled INTEGER DEFAULT 1
                );
                CREATE TABLE delivery_rules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    keyword TEXT NOT NULL,
                    card_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL DEFAULT 1,
                    cookie_id TEXT,
                    item_id TEXT,
                    delivery_count INTEGER DEFAULT 1,
                    enabled BOOLEAN DEFAULT TRUE,
                    description TEXT
                );
                CREATE TABLE system_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    description TEXT
                );
                """
            )
            self.conn.commit()
        self._item_delivery_configs = {}

    def get_cookie_owner_user(self, cookie_id: str) -> int:
        return 1

    def get_system_setting(self, key: str):
        with self.lock:
            row = self.conn.execute("SELECT value FROM system_settings WHERE key=?", (key,)).fetchone()
            return row[0] if row else None

    def get_item_info(self, cookie_id: str, item_id: str):
        with self.lock:
            row = self.conn.execute(
                "SELECT item_title, item_description, item_price, item_image, item_detail "
                "FROM item_info WHERE cookie_id=? AND item_id=?",
                (cookie_id, item_id),
            ).fetchone()
        if not row:
            return None
        return {
            "item_title": row[0],
            "item_description": row[1],
            "item_price": row[2],
            "item_image": row[3],
            "item_detail": row[4],
        }

    def create_card(self, name, card_type="text", text_content="", description="", user_id=1):
        with self.lock:
            cur = self.conn.cursor()
            cur.execute(
                "INSERT INTO cards (name, type, text_content, description, user_id) VALUES (?, ?, ?, ?, ?)",
                (name, card_type, text_content, description, user_id),
            )
            self.conn.commit()
            return cur.lastrowid

    def get_all_cards(self, user_id=1):
        with self.lock:
            rows = self.conn.execute("SELECT id, name, text_content FROM cards WHERE user_id=?", (user_id,)).fetchall()
        return [{"id": r[0], "name": r[1], "text_content": r[2]} for r in rows]

    def create_delivery_rule(
        self, keyword, card_id, delivery_count=1, enabled=True, description="", user_id=1, cookie_id=None, item_id=None
    ):
        with self.lock:
            cur = self.conn.cursor()
            cur.execute(
                """INSERT INTO delivery_rules
                   (keyword, card_id, user_id, cookie_id, item_id, delivery_count, enabled, description)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (keyword, card_id, user_id, cookie_id, item_id, delivery_count, 1 if enabled else 0, description),
            )
            self.conn.commit()
            return cur.lastrowid

    def get_item_delivery_config(self, user_id, cookie_id, item_id):
        return self._item_delivery_configs.get((user_id, str(cookie_id), str(item_id)))

    def save_item_delivery_config(self, user_id, cookie_id, item_id, enabled=True, is_multi_spec=False, variants=None):
        self._item_delivery_configs[(user_id, str(cookie_id), str(item_id))] = {
            "enabled": enabled,
            "is_multi_spec": is_multi_spec,
            "variants": list(variants or []),
        }


class TestAIContextEnhancements(unittest.TestCase):
    def setUp(self):
        self.db = _FakeDB()
        self.engine = AIReplyEngine()

    def test_record_external_message_dedup_and_null_item_context(self):
        with patch("app.ai_reply_engine.db_manager", self.db):
            # 买家提问（带 item_id）
            self.engine.record_external_message("c1", "acc1", "u1", "item_100", "user", "电脑上能跑吗", "keyword")
            # 卖家手动回复（无 item_id）
            self.engine.record_external_message("c1", "acc1", "seller", "", "assistant", "可以的，带部署教程", "manual")
            # 15 秒内 WebSocket 回显重复写入应被去重
            self.engine.record_external_message("c1", "acc1", "seller", "", "assistant", "可以的，带部署教程", "manual")
            # 自动发货摘要（item_id='unknown'）
            self.engine.record_external_message("c1", "acc1", "u1", "unknown", "assistant", "已为您自动发货，网盘链接/资料已发送，请查收。", "auto_delivery")
            # 系统事件应被过滤
            self.engine.record_external_message("c1", "acc1", "u1", "item_100", "user", "[买家确认收货，交易成功]", "sys")

            ctx = self.engine.get_conversation_context("c1", "acc1", item_id="item_100", limit=12, max_age_minutes=1440)
            self.assertEqual(len(ctx), 3)
            self.assertEqual(ctx[0], {"role": "user", "content": "电脑上能跑吗"})
            self.assertEqual(ctx[1], {"role": "assistant", "content": "可以的，带部署教程"})
            self.assertEqual(ctx[2]["role"], "assistant")
            self.assertIn("自动发货", ctx[2]["content"])

    def test_prompts_contain_anti_repetition_rules(self):
        for key in ("price", "tech", "default"):
            self.assertIn("不要", self.engine.default_prompts[key])
            self.assertIn("历史对话", self.engine.default_prompts[key])


class TestAutoRepublishService(unittest.TestCase):
    def setUp(self):
        self.db = _FakeDB()
        self.store = OpenApiStore(self.db)
        self.store.ensure_tables()
        self.lifecycle = MagicMock()
        self.lifecycle.mtop = AsyncMock()
        self.lifecycle.publish_item = AsyncMock()
        self.lifecycle.upload_image = AsyncMock(return_value={"url": "https://img.example/1.jpg", "widthSize": 800, "heightSize": 800})
        self.svc = AutoRepublishService(self.db, self.store, self.lifecycle)

    def _insert_order(self, order_id: str, item_id: str, status: str, minutes_ago: int, system_shipped: int = 1):
        ts = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S")
        with self.db.lock:
            self.db.conn.execute(
                "INSERT INTO orders (order_id, item_id, buyer_id, amount, order_status, cookie_id, system_shipped, created_at) "
                "VALUES (?, ?, 'b1', '9.90', ?, 'acc1', ?, ?)",
                (order_id, item_id, status, system_shipped, ts),
            )
            self.db.conn.commit()

    def test_extract_detail_fields(self):
        parsed = _extract_detail_fields({
            "itemStatus": "-2",
            "quantity": "0",
            "itemTextDTO": {"title": "练字字帖排版工具\n含完整源码与文档", "desc": "练字字帖排版工具\n含完整源码与文档"},
            "itemPriceDTO": {"soldPrice": "9.90", "origPrice": "19.90"},
            "imageInfoDOList": [{"url": "https://cdn.test/a.png", "widthSize": 900, "heightSize": 900}],
            "itemAddrDTO": {"city": "杭州市", "prov": "浙江省"},
        })
        self.assertEqual(parsed["title"], "练字字帖排版工具")
        self.assertEqual(parsed["description"], "含完整源码与文档")
        self.assertAlmostEqual(parsed["price"], 9.9)
        self.assertEqual(len(parsed["images"]), 1)

    def test_republish_from_catalog_and_clone_delivery_and_idempotency(self):
        entry_id = self.store.add_catalog_entry("acc1", "练字字帖前端排版学习工程", 9.9, "网盘链接：https://pan.test/abc", "https://cdn.test/cover.jpg", "完整文档")
        self.store.update_catalog_status(entry_id, "published", "item_old_1")
        card_id = self.db.create_card("OldCard", text_content="https://pan.test/abc")
        self.db.create_delivery_rule("练字字帖", card_id, cookie_id="acc1", item_id="item_old_1")
        self.db.save_item_delivery_config(1, "acc1", "item_old_1", enabled=True, variants=[{"display_name": "默认", "card_id": card_id, "delivery_count": 1}])

        self._insert_order("ord_1", "item_old_1", "shipped", minutes_ago=10)
        # 远端已售罄
        self.lifecycle.mtop.return_value = {"itemStatus": "-2", "quantity": "0"}

        with patch("app.services.item_publisher.publish_prepared_catalog_entry", new=AsyncMock(return_value={
            "item_id": "item_new_2", "final_title": "练字字帖前端排版学习工程", "delivery_bound": True
        })):
            cfg = {"auto_republish_enabled": True, "auto_republish_delay_minutes": 5, "auto_republish_daily_limit": 10}
            rep = asyncio.run(self.svc.process_account("acc1", cfg))

        self.assertEqual(rep["republished"], 1)
        self.assertEqual(rep["details"][0]["new_item_id"], "item_new_2")
        # 货盘已更新指向新 item_id，方便下次连续售出再续杯
        self.assertEqual(self.store.get_catalog_entry(entry_id)["item_id"], "item_new_2")
        # 发货规则已继承到新商品
        new_cfg = self.db.get_item_delivery_config(1, "acc1", "item_new_2")
        self.assertIsNotNone(new_cfg)
        self.assertEqual(new_cfg["variants"][0]["card_id"], card_id)
        with self.db.lock:
            cnt = self.db.conn.execute(
                "SELECT COUNT(*) FROM delivery_rules WHERE cookie_id='acc1' AND item_id='item_new_2' AND card_id=?",
                (card_id,),
            ).fetchone()[0]
        self.assertEqual(cnt, 1)

        # 再次运行应幂等跳过，不会重复补发
        rep2 = asyncio.run(self.svc.process_account("acc1", cfg))
        self.assertEqual(rep2["candidates"], 0)
        self.assertEqual(rep2["republished"], 0)

    def test_skip_if_still_on_sale_with_stock_or_too_fresh_or_cancelled(self):
        # 1) 刚拍 1 分钟（未满 5 分钟延迟）
        self._insert_order("ord_fresh", "item_fresh", "shipped", minutes_ago=1)
        # 2) 已退款取消
        self._insert_order("ord_cancel", "item_cancel", "refunded", minutes_ago=30)
        # 3) 多库存仍在售
        self._insert_order("ord_multi", "item_multi", "shipped", minutes_ago=20)
        self.lifecycle.mtop.return_value = {"itemStatus": "0", "quantity": "5", "itemTextDTO": {"title": "多件资料"}}

        cfg = {"auto_republish_enabled": True, "auto_republish_delay_minutes": 5, "auto_republish_daily_limit": 10}
        rep = asyncio.run(self.svc.process_account("acc1", cfg))
        self.assertEqual(rep["candidates"], 1)
        self.assertEqual(rep["republished"], 0)
        self.assertEqual(rep["details"][0]["reason"], "still_on_sale")


if __name__ == "__main__":
    unittest.main()
