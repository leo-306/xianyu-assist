"""配置化上架前处理流水线（PIPE-2 / PIPE-3 编排）。

所有环节都可按字段独立开关；默认全部 raw/provided，不调用任何 AI。
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, Awaitable, Callable, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

from app.services import cover_generator
from app.services.compliance_checker import ComplianceChecker, ComplianceReport

TITLE_MAX_LEN = 30
CardThemeLiteral = Literal["warm_paper", "clean_white", "dark_tech", "sage_note"]
DEFAULT_FOOTER = "电子学习参考资料，拍下后自动发送网盘链接，发出后不支持无理由退换，有疑问欢迎留言咨询。"
DEFAULT_TITLE_PROMPT = (
    "把下面的原始商品名改写为合规的闲鱼商品标题，不超过30个汉字，突出学习/参考属性，"
    "去掉任何夸大、赚钱、引流、破解类字样，只输出标题本身。\n原始名称：{raw_title}"
)
DEFAULT_DESC_PROMPT = (
    "为标题为《{title}》的电子学习参考资料写一段自然口吻的闲鱼商品详情（120字内），"
    "不要夸大、不要承诺收益、不要出现联系方式，结尾加一句：拍下自动发送网盘链接，"
    "电子资料发出后不支持无理由退换。补充信息：{extra}\n只输出正文。"
)
DEFAULT_CARD_PROMPT = (
    "为电子学习资料《{title}》提炼一个不超过16字的副标题和3条核心亮点（每条不超过14字）。"
    "严格按格式输出，每行一项：\n副标题：xxx\n亮点：xxx\n亮点：xxx\n亮点：xxx"
)


class AIProviderOverride(BaseModel):
    model_name: Optional[str] = None
    base_url: Optional[str] = None
    api_key: Optional[str] = None


class PrePublishPipelineConfig(BaseModel):
    compliance_mode: Literal["strict", "warn", "off"] = "strict"
    title_mode: Literal["raw", "template", "ai"] = "raw"
    description_mode: Literal["raw", "template", "ai"] = "raw"
    cover_mode: Literal["provided", "template_card", "ai_card"] = "provided"
    ai_provider_override: Optional[AIProviderOverride] = Field(
        default=None, description="可选：覆盖 AI 配置，支持 model_name / base_url / api_key"
    )
    title_prompt_template: Optional[str] = None
    description_prompt_template: Optional[str] = None
    title_template: str = Field(default="{clean_name} 学习参考资料", description="template 标题模板")
    append_footer_template: Optional[str] = None
    card_theme: CardThemeLiteral = "warm_paper"


class ComplianceRejectedError(Exception):
    def __init__(self, words: List[str], report: ComplianceReport):
        self.words = words
        self.report = report
        super().__init__(f"命中红线违禁词: {', '.join(words)}")


class PipelineResult(BaseModel):
    final_title: str
    final_description: str
    cover_image_bytes: Optional[bytes] = None
    compliance: Dict[str, Any]
    warnings: List[str] = []

    model_config = {"arbitrary_types_allowed": True}


AiFn = Callable[[str, int], str]


def default_ai_fn(cookie_id: str, override: Optional[Any] = None) -> AiFn:
    """基于 AIReplyEngine 的同步调用封装（账号/全局 AI 配置）。"""
    from app.ai_reply_engine import ai_reply_engine
    from app.db_manager import db_manager

    def _call(prompt: str, max_tokens: int = 800) -> str:
        settings = dict(db_manager.get_ai_reply_settings(cookie_id))
        if override:
            ov_dict = override.model_dump(exclude_none=True) if hasattr(override, "model_dump") else dict(override)
            settings.update({k: v for k, v in ov_dict.items() if v})
        if not settings.get("api_key"):
            raise RuntimeError("未配置 AI 模型密钥，无法使用 ai 模式")
        settings["ai_enabled"] = True
        settings["max_tokens"] = max(800, max_tokens)
        reply = ai_reply_engine._generate_with_retry(
            settings, [{"role": "user", "content": prompt}], cookie_id
        )
        return (reply or "").strip()

    return _call


def _strip_quotes(text: str) -> str:
    return text.strip().strip("《》\"'“”「」").strip()


class TitleProcessor:
    """可配置标题处理器：支持 raw / template / ai 三种模式。"""

    def __init__(self, checker: ComplianceChecker):
        self.checker = checker

    async def process(
        self,
        raw_title: str,
        config: PrePublishPipelineConfig,
        ai_async: Callable[[str], Awaitable[str]],
    ) -> str:
        final_title = (raw_title or "").strip()
        if config.title_mode == "template":
            clean = self.checker.sanitize(final_title)
            final_title = config.title_template.replace("{clean_name}", clean).replace("{raw_title}", final_title).strip()
        elif config.title_mode == "ai":
            prompt = (config.title_prompt_template or DEFAULT_TITLE_PROMPT).replace("{raw_title}", final_title)
            ai_out = (await ai_async(prompt)).strip().splitlines()
            final_title = _strip_quotes(ai_out[0]) if ai_out else ""
            if not final_title:
                raise RuntimeError("AI 未返回标题")
        if len(final_title) > TITLE_MAX_LEN and config.title_mode != "raw":
            final_title = final_title[:TITLE_MAX_LEN]
        if not final_title:
            raise ValueError("标题不能为空")
        return final_title


class DescriptionProcessor:
    """可配置正文处理器：支持 raw / template / ai 三种模式。"""

    def __init__(self, checker: ComplianceChecker):
        self.checker = checker

    async def process(
        self,
        raw_desc: str,
        final_title: str,
        config: PrePublishPipelineConfig,
        ai_async: Callable[[str], Awaitable[str]],
    ) -> str:
        base_desc = (raw_desc or "").strip() or final_title
        if config.description_mode == "raw":
            return base_desc
        if config.description_mode == "template":
            footer = config.append_footer_template or DEFAULT_FOOTER
            return (self.checker.sanitize(base_desc) + "\n" + footer).strip()
        prompt = (config.description_prompt_template or DEFAULT_DESC_PROMPT)
        prompt = prompt.replace("{title}", final_title).replace("{extra}", (raw_desc or "").strip() or "无")
        final_desc = (await ai_async(prompt)).strip()
        if not final_desc:
            raise RuntimeError("AI 未返回正文")
        return final_desc


async def run_pipeline(
    config: PrePublishPipelineConfig,
    title: str,
    description: str = "",
    has_images: bool = False,
    cookie_id: str = "",
    checker: Optional[ComplianceChecker] = None,
    ai_fn: Optional[AiFn] = None,
) -> PipelineResult:
    checker = checker or ComplianceChecker()
    warnings: List[str] = []
    raw_title = (title or "").strip()
    raw_desc = (description or "").strip()

    def _ai(prompt: str) -> str:
        fn = ai_fn or default_ai_fn(cookie_id, config.ai_provider_override)
        return fn(prompt, 800)

    async def ai_async(prompt: str) -> str:
        return await asyncio.to_thread(_ai, prompt)

    # 1. 合规初检（原始文本）
    report = checker.check(raw_title, raw_desc, mode=config.compliance_mode)
    if report.blocked:
        raise ComplianceRejectedError(report.red_hits, report)
    if report.hits and config.compliance_mode == "warn":
        warnings.append("命中敏感词: " + ", ".join(h["word"] for h in report.hits))

    # 2. 标题与正文处理
    title_proc = TitleProcessor(checker)
    desc_proc = DescriptionProcessor(checker)
    final_title = await title_proc.process(raw_title, config, ai_async)
    final_desc = await desc_proc.process(raw_desc, final_title, config, ai_async)

    # 3. 改写后二次复检
    if config.title_mode != "raw" or config.description_mode != "raw":
        report2 = checker.check(final_title, final_desc, mode=config.compliance_mode)
        if report2.blocked:
            raise ComplianceRejectedError(report2.red_hits, report2)
        if report2.risk_level == "YELLOW" and config.compliance_mode != "off":
            final_title = checker.sanitize(final_title) or final_title
            final_desc = checker.sanitize(final_desc) or final_desc
            report2 = checker.check(final_title, final_desc, mode=config.compliance_mode)
        report = report2
    elif report.risk_level == "YELLOW" and config.compliance_mode == "strict":
        warnings.append("包含黄线敏感词（建议开启 template 或 ai 模式自动脱敏）: " + ", ".join(report.yellow_hits))

    # 4. 封面图处理
    cover_bytes: Optional[bytes] = None
    if config.cover_mode == "template_card":
        cover_bytes = await asyncio.to_thread(
            cover_generator.render_card, final_title, None, None, config.card_theme
        )
    elif config.cover_mode == "ai_card":
        sub, bullets = None, []
        try:
            out = await ai_async(DEFAULT_CARD_PROMPT.replace("{title}", final_title))
            for line in out.splitlines():
                m = re.match(r"\s*(副标题|亮点)\s*[:：]\s*(.+)", line)
                if m:
                    if m.group(1) == "亮点":
                        bullets.append(m.group(2).strip())
                    if m.group(1) == "副标题":
                        sub = m.group(2).strip()
        except Exception as exc:  # AI 失败降级为纯标题卡片
            warnings.append(f"AI 提炼卖点失败，已降级为模板卡片: {exc}")
        cover_bytes = await asyncio.to_thread(
            cover_generator.render_card, final_title, sub, bullets, config.card_theme
        )

    return PipelineResult(
        final_title=final_title,
        final_description=final_desc,
        cover_image_bytes=cover_bytes,
        compliance=report.to_dict(),
        warnings=warnings,
    )
