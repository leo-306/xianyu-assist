import asyncio
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

from app.db_manager import DBManager
from app.services.buyer_followup import BuyerFollowupService
from app.services.ops_notifier import OpsNotifier
from utils import risk_control


class BuyerFollowupAndLoopLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DBManager(str(Path(self.tmp.name) / "t.db"))
        self.db.save_cookie("acc1", "unb=1; _m_h5_tk=a_1")
        self.db.save_item_info("acc1", "item1", {"title": "微信小程序源码垃圾分类识别", "price": "0.99"})
        self.sent_msgs = []

        async def _fake_sender(cookie_id, chat_id, buyer_id, item_id, text):
            self.sent_msgs.append((cookie_id, chat_id, buyer_id, item_id, text))
            return True

        self.svc = BuyerFollowupService(self.db, sender=_fake_sender)
        self.cfg = {
            "followup_enabled": True,
            "followup_delay_minutes": 20,
            "followup_max_age_minutes": 90,
            "followup_window_start": "09:00",
            "followup_window_end": "22:30",
            "followup_cooldown_days": 7,
            "followup_template": "",
        }

    def tearDown(self):
        self.db.conn.close()
        self.tmp.cleanup()

    def _insert_msg(self, chat_id, buyer_id, text, minutes_ago):
        ts = datetime.fromtimestamp(time.time() - minutes_ago * 60, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with self.db.lock:
            self.db.conn.execute(
                """INSERT INTO auto_reply_message_logs
                   (cookie_id, chat_id, item_id, sender_user_id, sender_user_name, source_message, created_at)
                   VALUES ('acc1', ?, 'item1', ?, '买家', ?, ?)""",
                (chat_id, buyer_id, text, ts),
            )
            self.db.conn.commit()

    def test_followup_respects_window_delay_rejection_order_and_7day_dedup(self):
        # 1) 合法候选：30 分钟前咨询，未下单，无拒绝词
        self._insert_msg("chat_ok", "buyer_ok", "请问含完整部署说明吗", 30)
        # 2) 太新（5 分钟前）：不应触发
        self._insert_msg("chat_fresh", "buyer_fresh", "在吗", 5)
        # 3) 太旧（120 分钟前）：不应触发
        self._insert_msg("chat_old", "buyer_old", "怎么发", 120)
        # 4) 命中拒绝词：不应触发
        self._insert_msg("chat_rej", "buyer_rej", "太贵了算了不要了", 35)
        # 5) 已下单买家：不应触发
        self._insert_msg("chat_ordered", "buyer_ord", "已拍下", 35)
        with self.db.lock:
            self.db.conn.execute(
                "INSERT INTO orders(order_id, item_id, buyer_id, cookie_id, chat_id) VALUES('o1', 'item1', 'buyer_ord', 'acc1', 'chat_ordered')"
            )
            self.db.conn.commit()

        # 夜间免打扰窗口（23:10）绝不发送
        night = asyncio.run(self.svc.process_account("acc1", self.cfg, now=datetime(2026, 12, 1, 23, 10)))
        self.assertEqual(night["sent"], 0)
        self.assertEqual(self.sent_msgs, [])

        # 白天窗口（14:00）精准仅向 chat_ok 发送 1 次
        day = asyncio.run(self.svc.process_account("acc1", self.cfg, now=datetime(2026, 12, 1, 14, 0)))
        self.assertEqual(day["sent"], 1)
        self.assertEqual(len(self.sent_msgs), 1)
        self.assertEqual(self.sent_msgs[0][1], "chat_ok")
        self.assertIn("微信小程序源码垃圾分类识别", self.sent_msgs[0][4])

        # 7 天内再次执行绝不重复发送给同一 chat_id
        again = asyncio.run(self.svc.process_account("acc1", self.cfg, now=datetime(2026, 12, 1, 14, 15)))
        self.assertEqual(again["sent"], 0)
        self.assertEqual(len(self.svc.list_logs("acc1")), 1)

    def test_cross_event_loop_locks_do_not_raise(self):
        # 在多个独立 asyncio.run 事件循环中复用同一个 AccountGuard / OpsNotifier 不得抛 bound to a different event loop
        guard = risk_control.registry.get("loop_test_acc")
        notifier = OpsNotifier(self.db)

        async def _use_both():
            await guard.acquire()
            await notifier.notify("loop_test_acc", "test_evt", "title", "detail")

        asyncio.run(_use_both())
        asyncio.run(_use_both())
