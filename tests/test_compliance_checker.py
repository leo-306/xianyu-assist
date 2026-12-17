import tempfile
import unittest
from pathlib import Path

from app.services.compliance_checker import ComplianceChecker


class ComplianceCheckerTests(unittest.TestCase):
    def setUp(self):
        self.c = ComplianceChecker()

    def test_green_passes(self):
        r = self.c.check("小学生练字字帖排版工具", "纯HTML5前端学习工程", mode="strict")
        self.assertEqual(r.risk_level, "GREEN")
        self.assertFalse(r.blocked)

    def test_red_blocks_in_strict_only(self):
        r = self.c.check("比特币挖矿教程 矿机配置", mode="strict")
        self.assertEqual(r.risk_level, "RED")
        self.assertTrue(r.blocked)
        self.assertFalse(self.c.check("比特币挖矿教程", mode="warn").blocked)
        self.assertEqual(self.c.check("比特币挖矿教程", mode="off").hits, [])

    def test_yellow_detected_and_sanitized(self):
        r = self.c.check("网赚暴利项目揭秘", mode="strict")
        self.assertEqual(r.risk_level, "YELLOW")
        clean = self.c.sanitize("网赚暴利项目揭秘")
        self.assertEqual(self.c.check(clean, mode="strict").risk_level, "GREEN")

    def test_whitespace_evasion_and_wechat(self):
        self.assertEqual(self.c.check("外 挂 工具").risk_level, "RED")
        self.assertEqual(self.c.check("拍下加微信领取").risk_level, "RED")

    def test_ascii_word_boundary_avoids_false_positive_and_catches_cjk_mixed(self):
        # AIContentSummary 包含子串 ico，但不应误判为 ICO 涉币词
        self.assertEqual(self.c.check("Typecho文章AI自动生成摘要插件-AIContentSummary").risk_level, "GREEN")
        # 中英混排的真实涉币与私服服务端词应被精准拦截
        self.assertEqual(self.c.check("虚拟币ico众筹系统").risk_level, "RED")
        self.assertEqual(self.c.check("小游戏撸USDT教程").risk_level, "RED")
        self.assertEqual(self.c.check("三国演义单机版一键端服务端").risk_level, "RED")
        self.assertEqual(self.c.check("最新彩虹易支付系统源码").risk_level, "RED")
        # 海外大模型敏感品牌词触发黄线脱敏，防止闲鱼 itemStatus=-9 静默限流
        self.assertEqual(self.c.check("OpenAI人工智能问答记录系统").risk_level, "YELLOW")
        sanitized = self.c.sanitize("OpenAI人工智能问答记录系统与ChatGPT对话模板")
        self.assertIn("AI大模型", sanitized)
        self.assertIn("智能对话", sanitized)
        self.assertEqual(self.c.check(sanitized).risk_level, "GREEN")

    def test_custom_wordlist_roundtrip(self):
        class StubDB:
            def __init__(self):
                self.data = {}

            def get_system_setting(self, k):
                return self.data.get(k)

            def set_system_setting(self, k, v, desc=""):
                self.data[k] = v

        db = StubDB()
        ComplianceChecker.save_custom_wordlist(db, ["自定义红词"], ["自定义黄词"], {"自定义黄词": "合规词"})
        loaded = ComplianceChecker.from_settings(db)
        self.assertEqual(loaded.check("测试自定义红词").risk_level, "RED")
        self.assertEqual(loaded.check("测试自定义黄词").risk_level, "YELLOW")
        self.assertIn("合规词", loaded.sanitize("测试自定义黄词"))

    def test_real_xianyu_ban_cases_blocked(self):
        # 案例：WorkBuddy 自动签到 / 每日积分助手（曾触发单次 -20 分致 7 天封号）
        r1 = self.c.check("【秒发】WorkBuddy自动签到助手", "WorkBuddy每日积分自动签到助手", mode="strict")
        self.assertEqual(r1.risk_level, "RED")
        self.assertTrue(r1.blocked)
        # 案例：盗版考研网课/教培机构品牌词（曾触发涉嫌假冒/盗版删品）
        r2 = self.c.check("【秒发】27考研计算机408全套 王道", mode="strict")
        self.assertEqual(r2.risk_level, "RED")
        self.assertTrue(r2.blocked)
        # 规范新增高危词：第三方AI账号/代充、翻墙VPN、站外链接/二维码
        for bad in (
            "ChatGPT账号代充共享",
            "高速翻墙VPN工具",
            "扫码加微信群二维码",
            "详情见 https://example.com",
            "接码平台短信验证源码",
        ):
            r = self.c.check(bad, mode="strict")
            self.assertEqual(r.risk_level, "RED", f"Expected RED for: {bad}")
            self.assertTrue(r.blocked)
