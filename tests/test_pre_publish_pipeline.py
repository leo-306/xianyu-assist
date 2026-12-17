import unittest

from app.services.compliance_checker import ComplianceChecker
from app.services.pre_publish_pipeline import (
    ComplianceRejectedError,
    DescriptionProcessor,
    PrePublishPipelineConfig,
    TitleProcessor,
    run_pipeline,
)


def fake_ai(prompt, max_tokens):
    if "副标题" in prompt:
        return "副标题：前端入门\n亮点：结构清晰\n亮点：附打印样式\n亮点：即学即用"
    if "标题" in prompt and "改写" in prompt:
        return "《前端字帖排版练习工程》"
    return "这是一份前端学习参考资料。拍下自动发送网盘链接。"


class PipelineTests(unittest.IsolatedAsyncioTestCase):
    async def test_defaults_are_raw_and_never_call_ai(self):
        def boom(*_):
            raise AssertionError("AI must not be called")

        cfg = PrePublishPipelineConfig()
        res = await run_pipeline(cfg, "字帖工具", "原始描述", ai_fn=boom)
        self.assertEqual((res.final_title, res.final_description), ("字帖工具", "原始描述"))
        self.assertIsNone(res.cover_image_bytes)

    async def test_raw_description_falls_back_to_title(self):
        res = await run_pipeline(PrePublishPipelineConfig(), "字帖工具", "")
        self.assertEqual(res.final_description, "字帖工具")

    async def test_template_mode_no_ai_and_all_card_themes(self):
        for theme in ("warm_paper", "clean_white", "dark_tech", "sage_note"):
            cfg = PrePublishPipelineConfig(
                title_mode="template",
                description_mode="template",
                cover_mode="template_card",
                card_theme=theme,
            )
            res = await run_pipeline(cfg, "字帖排版工具", "纯前端", ai_fn=None)
            self.assertTrue(res.final_title.endswith("学习参考资料"))
            self.assertIn("不支持无理由退换", res.final_description)
            self.assertTrue(res.cover_image_bytes.startswith(b"\xff\xd8"))

    async def test_ai_mode(self):
        cfg = PrePublishPipelineConfig(title_mode="ai", description_mode="ai", cover_mode="ai_card")
        res = await run_pipeline(cfg, "字帖89款合集", "", ai_fn=fake_ai)
        self.assertEqual(res.final_title, "前端字帖排版练习工程")
        self.assertIn("网盘", res.final_description)
        self.assertTrue(res.cover_image_bytes)

    async def test_strict_rejects_red_and_warn_passes(self):
        with self.assertRaises(ComplianceRejectedError):
            await run_pipeline(PrePublishPipelineConfig(), "比特币矿机教程")
        res = await run_pipeline(PrePublishPipelineConfig(compliance_mode="warn"), "比特币矿机教程")
        self.assertTrue(res.warnings)

    async def test_yellow_sanitized_after_template(self):
        cfg = PrePublishPipelineConfig(title_mode="template")
        res = await run_pipeline(cfg, "网赚揭秘 前端教程")
        self.assertNotIn("网赚", res.final_title)
        self.assertEqual(res.compliance["risk_level"], "GREEN")

    async def test_ai_rewrite_reintroducing_red_is_blocked(self):
        cfg = PrePublishPipelineConfig(title_mode="ai")
        with self.assertRaises(ComplianceRejectedError):
            await run_pipeline(cfg, "前端教程", ai_fn=lambda p, m: "外挂辅助工具")

    async def test_processors_standalone(self):
        checker = ComplianceChecker()
        cfg = PrePublishPipelineConfig(title_mode="template", description_mode="template")

        async def no_ai(_p: str) -> str:
            raise AssertionError("should not call AI")

        t = await TitleProcessor(checker).process("全网最低 前端练习", cfg, no_ai)
        d = await DescriptionProcessor(checker).process("简介", t, cfg, no_ai)
        self.assertNotIn("全网最低", t)
        self.assertIn("拍下后自动发送网盘链接", d)

    async def test_optional_append_delivery_card(self):
        r_off = await run_pipeline(PrePublishPipelineConfig(cover_mode="template_card"), "练字字帖生成工具")
        self.assertIsNone(r_off.secondary_image_bytes)
        r_on = await run_pipeline(
            PrePublishPipelineConfig(cover_mode="template_card", append_delivery_card=True), "练字字帖生成工具"
        )
        self.assertIsNotNone(r_on.secondary_image_bytes)
        self.assertTrue(r_on.secondary_image_bytes.startswith(b"\xff\xd8"))

    async def test_cover_prompt_sanitizes_yellow_brand_words_even_in_raw_mode(self):
        captured_prompts = []

        async def fake_gemini(prompt: str) -> bytes:
            captured_prompts.append(prompt)
            return b"\xff\xd8fake-jpeg"

        cfg = PrePublishPipelineConfig(
            compliance_mode="strict",
            title_mode="raw",
            description_mode="raw",
            cover_mode="gemini_raw",
        )
        res = await run_pipeline(
            cfg,
            "OpenAI人工智能问答记录系统学习参考",
            "本地前端学习参考",
            ai_fn=lambda p, m: "副标题：ChatGPT问答整理\n亮点：含OpenAI模板\n亮点：结构清晰",
            gemini_fn=fake_gemini,
        )
        self.assertEqual(res.cover_source, "gemini_ready")
        self.assertEqual(len(captured_prompts), 1)
        # 封面生图提示词中主标题/副标题/亮点部分的 OpenAI 与 ChatGPT 必须已被脱敏
        prompt_head = captured_prompts[0].split("注意：")[0]
        self.assertNotIn("OpenAI", prompt_head)
        self.assertNotIn("ChatGPT", prompt_head)
        self.assertIn("AI大模型", prompt_head)

    async def test_cover_copy_red_word_is_blocked(self):
        cfg = PrePublishPipelineConfig(
            compliance_mode="strict",
            title_mode="raw",
            description_mode="raw",
            cover_mode="ai_card",
        )
        with self.assertRaises(ComplianceRejectedError):
            await run_pipeline(
                cfg,
                "前端效率小工具",
                "学习工程",
                ai_fn=lambda p, m: "副标题：自动签到助手\n亮点：每日刷积分\n亮点：省时省力",
            )
