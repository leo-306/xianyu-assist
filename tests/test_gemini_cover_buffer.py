import io
import os
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from PIL import Image

from app.services import item_publisher
from app.services.gemini_cover_client import (
    GeminiBridgeUnavailableError,
    _should_reload_only,
    build_gemini_cover_prompt,
)
from app.services.open_api_store import OpenApiStore
from app.services.pre_publish_pipeline import PrePublishPipelineConfig, run_pipeline
from app.services.shelf_scheduler import ShelfScheduler


def _fake_png_bytes() -> bytes:
    img = Image.new("RGBA", (64, 64), (245, 238, 228, 255))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def _fake_ai(prompt: str, max_tokens: int = 800) -> str:
    if "副标题" in prompt:
        return "副标题：Web全栈参考\n亮点：结构清晰\n亮点：附说明文档\n亮点：即学即用"
    if "标题" in prompt and "改写" in prompt:
        return "表白墙前端学习参考工程"
    return "这是一份表白墙前端学习参考资料，拍下自动发送网盘链接，电子资料发出后不支持无理由退换。"


class _MiniDB:
    def __init__(self):
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.lock = threading.RLock()
        self._settings = {}

    def get_system_setting(self, key: str):
        return self._settings.get(key)

    def set_system_setting(self, key: str, val: str, desc: str = ""):
        self._settings[key] = val


class _FakeLifecycle:
    async def upload_item_image(self, cookie_id, src):
        return {"url": "https://img.alicdn.com/test.jpg", "widthSize": 1024, "heightSize": 1024}

    async def publish_item(self, cookie_id, payload):
        return {"item_id": "9900112233", "listing_status": "on_sale"}


class GeminiCoverAndBufferTests(unittest.IsolatedAsyncioTestCase):
    def test_prompt_has_title_and_safety_constraints(self):
        p_auto = build_gemini_cover_prompt(
            "LoveCards表白墙源码学习参考资料",
            "完整源码 · 附说明",
            ["前后端完整文件", "附部署说明"],
            theme="auto",
        )
        self.assertIn("LoveCards表白墙", p_auto)
        self.assertIn("不要出现闲鱼Logo", p_auto)
        self.assertIn("终身更新", p_auto)

        p_memo = build_gemini_cover_prompt(
            "【抖音赚钱】短视频运营实战训练营",
            None,
            ["26节实操视频", "起号全流程"],
            theme="memo_note",
        )
        self.assertIn("便签风", p_memo)
        self.assertIn("✓ 26节实操视频", p_memo)
        self.assertNotIn("【抖音赚钱】", p_memo)

        p_custom = build_gemini_cover_prompt(
            "小学生字帖生成器",
            "A4打印",
            ["田字格", "米字格"],
            custom_template="自定义海报：{title} | {subtitle} | {bullets}",
        )
        self.assertEqual(p_custom, "自定义海报：小学生字帖生成器 | A4打印 | 田字格 / 米字格")

    def test_reload_only_detection_saves_quota(self):
        self.assertTrue(
            _should_reload_only({
                "conversationUrl": "https://gemini.google.com/app/fdd1c99ae24b4ea6",
                "errorMessage": "Error: Timed out waiting for the download to start.",
            })
        )
        self.assertFalse(
            _should_reload_only({
                "conversationUrl": "https://gemini.google.com/app",
                "errorMessage": "Error: Timed out waiting for the download to start.",
            })
        )
        self.assertFalse(
            _should_reload_only({
                "conversationUrl": "https://gemini.google.com/app/fdd1c99ae24b4ea6",
                "errorMessage": "Gemini returned an error.",
            })
        )

    async def test_pipeline_gemini_raw_ready_deferred_and_offline_fallback(self):
        calls = []

        async def ok_gemini(prompt: str) -> bytes:
            calls.append(prompt)
            return _fake_png_bytes()

        cfg = PrePublishPipelineConfig(title_mode="ai", description_mode="ai", cover_mode="gemini_raw")
        r1 = await run_pipeline(cfg, "表白墙练习工程", "", ai_fn=_fake_ai, gemini_fn=ok_gemini)
        self.assertEqual(r1.cover_source, "gemini_ready")
        self.assertEqual(len(calls), 1)
        self.assertTrue(r1.cover_image_bytes.startswith(b"\x89PNG"))

        # 水位线已满时延后调用 Gemini，先用本地卡片兜底
        r2 = await run_pipeline(
            cfg, "表白墙练习工程2", "", ai_fn=_fake_ai, gemini_fn=ok_gemini, defer_gemini_cover=True
        )
        self.assertEqual(r2.cover_source, "gemini_pending")
        self.assertEqual(len(calls), 1)
        self.assertTrue(r2.cover_image_bytes.startswith(b"\xff\xd8"))

        # auto-chat 未启动时自动降级本地卡片并保持 gemini_pending 待后续自动升级
        async def offline_gemini(_prompt: str) -> bytes:
            raise GeminiBridgeUnavailableError("auto-chat offline")

        r3 = await run_pipeline(cfg, "表白墙练习工程3", "", ai_fn=_fake_ai, gemini_fn=offline_gemini)
        self.assertEqual(r3.cover_source, "gemini_pending")
        self.assertTrue(r3.cover_image_bytes.startswith(b"\xff\xd8"))
        self.assertTrue(any("暂未就绪" in w for w in r3.warnings))

    async def test_sliding_waterline_buffer_limits_upfront_gemini_and_replenishes(self):
        db = _MiniDB()
        store = OpenApiStore(db)
        store.ensure_tables()
        gemini_Prof = store.get_profile_by_name("预设D-Gemini海报全自动")
        self.assertIsNotNone(gemini_Prof)

        gemini_calls = []

        async def fake_gemini(prompt: str) -> bytes:
            gemini_calls.append(prompt)
            return _fake_png_bytes()

        async def _mock_upgrade(s, d, eid):
            return await item_publisher.upgrade_catalog_gemini_cover(s, d, eid, gemini_fn=fake_gemini)

        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.object(item_publisher, "PREPARED_COVER_DIR", tmpdir), \
             patch("app.services.pre_publish_pipeline.default_ai_fn", return_value=_fake_ai), \
             patch("app.services.item_publisher.default_ai_fn", return_value=_fake_ai), \
             patch("app.services.shelf_scheduler.upgrade_catalog_gemini_cover", side_effect=_mock_upgrade):

            ids = []
            for i in range(4):
                eid = store.add_catalog_entry(
                    "acc1", f"纯前端练习项目{i+1}", 9.9, "", "", "", gemini_Prof["id"], "GREEN", "preparing"
                )
                ids.append(eid)
                await item_publisher.pregenerate_catalog_entry(
                    store, db, eid, defer_gemini_if_buffer_full=True, buffer_limit=2, gemini_fn=fake_gemini
                )

            # 4 个条目全部 ready，但只消耗了 2 次 Gemini 生图额度！
            self.assertEqual(len(gemini_calls), 2)
            self.assertEqual(store.count_gemini_ready("acc1"), 2)
            e1 = store.get_catalog_entry(ids[0])
            e3 = store.get_catalog_entry(ids[2])
            self.assertEqual(e1["cover_source"], "gemini_ready")
            self.assertEqual(e3["cover_source"], "gemini_pending")
            self.assertTrue(os.path.isfile(e1["prepared_cover_path"]))
            self.assertTrue(os.path.isfile(e3["prepared_cover_path"]))

            # 模拟第 1 件商品已定时发布上架 -> gemini_ready 降为 1 (< buffer_limit=2)
            store.update_catalog_status(ids[0], "published", "1100001")
            self.assertEqual(store.count_gemini_ready("acc1"), 1)

            sched = ShelfScheduler(db, store, _FakeLifecycle())
            # 默认未开启 gemini_auto_replenish 时，后台绝不静默调用 Gemini
            self.assertIsNone(await sched.replenish_gemini_buffer("acc1", {"enabled": True, "gemini_cover_buffer": 2}))
            self.assertEqual(len(gemini_calls), 2)

            # 显式开启 gemini_auto_replenish 后，补充 1 张，且冷却期内不会连续调用第 2 次
            rep = await sched.replenish_gemini_buffer(
                "acc1",
                {"enabled": True, "gemini_auto_replenish": True, "gemini_cover_buffer": 3, "gemini_min_interval_minutes": 15},
            )
            self.assertEqual(rep["upgraded_catalog_id"], ids[2])
            self.assertEqual(store.count_gemini_ready("acc1"), 2)
            self.assertEqual(len(gemini_calls), 3)
            self.assertEqual(store.get_catalog_entry(ids[2])["cover_source"], "gemini_ready")
            # 紧接着再次 tick，因未满 15 分钟冷却间隔，不会连续触发第 4 次生图
            rep2 = await sched.replenish_gemini_buffer(
                "acc1",
                {"enabled": True, "gemini_auto_replenish": True, "gemini_cover_buffer": 3, "gemini_min_interval_minutes": 15},
            )
            self.assertIsNone(rep2)
            self.assertEqual(len(gemini_calls), 3)

    async def test_consecutive_gemini_failures_exponential_backoff_and_ops_alert(self):
        from app.services.gemini_cover_client import GeminiCoverError

        db = _MiniDB()
        store = OpenApiStore(db)
        store.ensure_tables()
        store.add_catalog_entry("acc1", "练字字帖前端工程", 0.99, "网盘", "", "", None, "GREEN", "ready")
        with db.lock:
            db.conn.execute("UPDATE product_catalog SET cover_source='gemini_pending'")
            db.conn.commit()

        sched = ShelfScheduler(db, store, _FakeLifecycle())
        alerts = []

        async def _capture_alert(cookie_id, event_type, title, detail):
            alerts.append((cookie_id, event_type, title, detail))

        sched._notify_ops = _capture_alert
        cfg = {"enabled": True, "gemini_auto_replenish": True, "gemini_cover_buffer": 3, "gemini_min_interval_minutes": 5}

        async def _fail_upgrade(*_a, **_kw):
            raise GeminiCoverError("Error: Timed out waiting for the download to start.")

        with patch("app.services.shelf_scheduler.upgrade_catalog_gemini_cover", side_effect=_fail_upgrade):
            # 第 1 次失败：冷却 15 分钟，不告警
            r1 = await sched.replenish_gemini_buffer("acc1", cfg)
            self.assertEqual(r1["cooldown_minutes"], 15)
            self.assertEqual(len(alerts), 0)

            # 模拟冷却到期后第 2 次失败：冷却 60 分钟，不告警
            sched._gemini_backoff_until = 0.0
            sched._last_gemini_call_at = 0.0
            r2 = await sched.replenish_gemini_buffer("acc1", cfg)
            self.assertEqual(r2["cooldown_minutes"], 60)
            self.assertEqual(len(alerts), 0)

            # 模拟冷却到期后第 3 次连续失败：冷却 360 分钟（6 小时）并触发飞书/运维告警
            sched._gemini_backoff_until = 0.0
            sched._last_gemini_call_at = 0.0
            r3 = await sched.replenish_gemini_buffer("acc1", cfg)
            self.assertEqual(r3["cooldown_minutes"], 360)
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0][1], "gemini_cover_failed")
