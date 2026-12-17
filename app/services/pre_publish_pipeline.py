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
from app.services.gemini_cover_client import (
    GeminiBridgeUnavailableError,
    build_gemini_cover_prompt,
    generate_gemini_cover,
)

TITLE_MAX_LEN = 30
CardThemeLiteral = Literal[
    "auto",
    "memo_note",
    "editorial_card",
    "desk_shot",
    "minimal_zine",
    "folder_pack",
    "warm_paper",
    "clean_white",
    "dark_tech",
    "sage_note",
]
CoverModeLiteral = Literal["provided", "template_card", "ai_card", "gemini_raw"]
DEFAULT_FOOTER = "电子学习参考资料，拍下后自动发送网盘链接，发出后不支持无理由退换，有疑问欢迎留言咨询。"
DEFAULT_TITLE_PROMPT = (
    "你是闲鱼搜索SEO与合规专家。请参考闲鱼上已有且长期正常在售的同品类合规个人卖家标题风格，把下面的原始商品名改写为高搜索匹配、合规自然的闲鱼商品标题（22~28个汉字）：\n"
    "1. 前15个字必须放真实买家在闲鱼搜索框常搜的高频词（如：校园表白墙、跑腿小程序、字帖生成器、网页源码、微信小程序源码、PHP网站源码等）；\n"
    "2. 坚决删掉无意义的生僻自造品牌代号（如彩纸屋、V2等），也不要在末尾生硬堆砌“学习参考资料”六个字；\n"
    "3. 末尾自然带上买家关心的交付或场景热词（如：完整前后端 / 附部署说明 / 计算机毕设练手 / 实操教程）；\n"
    "4. 严格遵守《闲鱼社区信息发布规范》：严禁出现赚钱、暴利、破解、外挂、自动签到、刷积分、打卡助手、爬虫、VPN、引流/联系方式、考研考公教培机构名（如王道、肖秀荣、粉笔等）及盗版网课/电子书合集词；严禁出现 OpenAI、ChatGPT、GPT、Claude、Midjourney、Sora、Gemini、TikTok 等海外敏感品牌词（统一改写为 AI大模型、智能对话、AI绘图、海外短视频等中文中性词）。只输出一行标题本身，不要引号。\n"
    "原始名称：{raw_title}"
)
DEFAULT_DESC_PROMPT = (
    "为《{title}》写一段像真人个人卖家随手写的闲鱼商品说明（90字内，参考闲鱼在售合规商品的朴实口吻，不堆砌生硬科技黑话或商家宣传语），"
    "不要夸大、不要承诺收益、不要出现任何联系方式/网址/二维码/站外引流，严禁出现 OpenAI、ChatGPT、GPT、Claude、Midjourney、Sora、Gemini、TikTok 等海外敏感品牌词，"
    "严禁出现自动签到、刷积分、挂机脚本、破解版、盗版网课或教培机构名，结尾加一句：拍下自动发送网盘链接，"
    "电子资料发出后不支持无理由退换。补充信息：{extra}\n只输出正文。"
)
DEFAULT_CARD_PROMPT = (
    "为资料《{title}》提炼1句不超过9字的极简短标签和2条实在内容清单（每条不超过9字，大白话、去科技感、不喊口号）。"
    "注意闲鱼会对封面图做OCR审核：严禁出现 OpenAI、ChatGPT、GPT、Claude、Midjourney、Sora、Gemini、破解、外挂、自动签到、刷积分、网课机构名或联系方式。"
    "严格按格式输出，每行一项：\n副标题：xxx\n亮点：xxx\n亮点：xxx"
)


class AIProviderOverride(BaseModel):
    model_name: Optional[str] = None
    base_url: Optional[str] = None
    api_key: Optional[str] = None


class PrePublishPipelineConfig(BaseModel):
    compliance_mode: Literal["strict", "warn", "off"] = "strict"
    title_mode: Literal["raw", "template", "ai"] = "raw"
    description_mode: Literal["raw", "template", "ai"] = "raw"
    cover_mode: CoverModeLiteral = "provided"
    ai_provider_override: Optional[AIProviderOverride] = Field(
        default=None, description="可选：覆盖 AI 配置，支持 model_name / base_url / api_key"
    )
    title_prompt_template: Optional[str] = None
    description_prompt_template: Optional[str] = None
    cover_prompt_template: Optional[str] = Field(
        default=None, description="可选：自定义 Gemini 生图提示词模板，支持 {title} / {subtitle} / {bullets} 占位符"
    )
    title_template: str = Field(default="{clean_name} 学习参考资料", description="template 标题模板")
    append_footer_template: Optional[str] = None
    card_theme: CardThemeLiteral = "warm_paper"
    append_delivery_card: bool = Field(
        default=False, description="可选开关：是否在首图后自动附带第 2 张『包含内容与24h自动发货说明』副图"
    )


class ComplianceRejectedError(Exception):
    def __init__(self, words: List[str], report: ComplianceReport):
        self.words = words
        self.report = report
        super().__init__(f"命中红线违禁词: {', '.join(words)}")


class PipelineResult(BaseModel):
    final_title: str
    final_description: str
    cover_image_bytes: Optional[bytes] = None
    secondary_image_bytes: Optional[bytes] = None
    cover_source: str = ""
    compliance: Dict[str, Any]
    warnings: List[str] = []

    model_config = {"arbitrary_types_allowed": True}


AiFn = Callable[[str, int], str]
GeminiCoverFn = Callable[[str], Awaitable[bytes]]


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


async def _extract_card_copy(
    ai_async: Callable[[str], Awaitable[str]], final_title: str, warnings: List[str]
) -> tuple[Optional[str], List[str]]:
    sub: Optional[str] = None
    bullets: List[str] = []
    try:
        out = await ai_async(DEFAULT_CARD_PROMPT.replace("{title}", final_title))
        for line in out.splitlines():
            m = re.match(r"\s*(副标题|亮点)\s*[:：]\s*(.+)", line)
            if m:
                if m.group(1) == "亮点":
                    bullets.append(m.group(2).strip())
                elif m.group(1) == "副标题":
                    sub = m.group(2).strip()
    except Exception as exc:
        warnings.append(f"AI 提炼卖点失败，使用默认标签: {exc}")
    return sub, bullets


async def run_pipeline(
    config: PrePublishPipelineConfig,
    title: str,
    description: str = "",
    has_images: bool = False,
    cookie_id: str = "",
    checker: Optional[ComplianceChecker] = None,
    ai_fn: Optional[AiFn] = None,
    defer_gemini_cover: bool = False,
    gemini_fn: Optional[GeminiCoverFn] = None,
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

    # 4. 封面图与可选副图处理（闲鱼会对图片做全量 OCR 审核，所有上屏文案强制脱敏复检）
    def _sanitize_cover_texts(
        c_title: str, c_sub: Optional[str], c_bullets: List[str]
    ) -> tuple[str, Optional[str], List[str]]:
        if config.compliance_mode == "off":
            return c_title, c_sub, c_bullets
        c_report = checker.check(c_title, c_sub or "", *c_bullets, mode=config.compliance_mode)
        if c_report.blocked:
            raise ComplianceRejectedError(c_report.red_hits, c_report)
        safe_title = checker.sanitize(c_title) or c_title
        safe_sub = (checker.sanitize(c_sub) or c_sub) if c_sub else None
        safe_bullets = [checker.sanitize(b) or b for b in c_bullets if b and b.strip()]
        return safe_title, safe_sub, safe_bullets

    cover_bytes: Optional[bytes] = None
    secondary_bytes: Optional[bytes] = None
    bullets_for_sec: List[str] = []
    cover_title = final_title
    cover_source = "provided" if has_images else ""
    if config.cover_mode == "template_card":
        cover_title, _, _ = _sanitize_cover_texts(final_title, None, [])
        cover_bytes = await asyncio.to_thread(
            cover_generator.render_card, cover_title, None, None, config.card_theme
        )
        cover_source = "template_card"
    elif config.cover_mode == "ai_card":
        sub, bullets = await _extract_card_copy(ai_async, final_title, warnings)
        cover_title, sub, bullets = _sanitize_cover_texts(final_title, sub, bullets)
        bullets_for_sec = bullets
        cover_bytes = await asyncio.to_thread(
            cover_generator.render_card, cover_title, sub, bullets, config.card_theme
        )
        cover_source = "ai_card"
    elif config.cover_mode == "gemini_raw":
        sub, bullets = await _extract_card_copy(ai_async, final_title, warnings)
        cover_title, sub, bullets = _sanitize_cover_texts(final_title, sub, bullets)
        bullets_for_sec = bullets
        if defer_gemini_cover:
            # 省额度水位线缓冲：先渲染本地兜底卡片标记为 gemini_pending，排到水位线窗口时再按需调 Gemini
            cover_bytes = await asyncio.to_thread(
                cover_generator.render_card, cover_title, sub, bullets, config.card_theme
            )
            cover_source = "gemini_pending"
            warnings.append("已达 Gemini 封面缓冲水位线，当前先保存本地卡片兜底，排期临近时自动补生成 Gemini 海报")
        else:
            poster_prompt = build_gemini_cover_prompt(
                cover_title, sub, bullets, config.card_theme, custom_template=config.cover_prompt_template
            )
            gen_fn = gemini_fn or generate_gemini_cover
            try:
                cover_bytes = await gen_fn(poster_prompt)
                cover_source = "gemini_ready"
            except GeminiBridgeUnavailableError as exc:
                warnings.append(f"本机 Gemini 生图桥接暂未就绪，已先保存本地卡片并在桥接恢复后自动升级: {exc}")
                cover_bytes = await asyncio.to_thread(
                    cover_generator.render_card, cover_title, sub, bullets, config.card_theme
                )
                cover_source = "gemini_pending"
            except Exception as exc:
                warnings.append(f"Gemini 海报生图异常，已自动降级为本地知识卡片封面: {exc}")
                cover_bytes = await asyncio.to_thread(
                    cover_generator.render_card, cover_title, sub, bullets, config.card_theme
                )
                cover_source = "ai_card"

    if config.append_delivery_card:
        safe_sec_title, _, safe_sec_bullets = _sanitize_cover_texts(cover_title, None, bullets_for_sec)
        secondary_bytes = await asyncio.to_thread(
            cover_generator.render_delivery_card, safe_sec_title, safe_sec_bullets or None, config.card_theme
        )

    return PipelineResult(
        final_title=final_title,
        final_description=final_desc,
        cover_image_bytes=cover_bytes,
        secondary_image_bytes=secondary_bytes,
        cover_source=cover_source,
        compliance=report.to_dict(),
        warnings=warnings,
    )
