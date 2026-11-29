"""Gemini Plus 网页端封面生图桥接客户端（基于本机 auto-chat 服务）。

设计哲学（针对闲鱼 & 小红书真实用户审美，彻底去科技风、去电商牛皮癣冗余）：
1. 做减法：砍掉“主标题+副标题+复杂UI样机+3个底部胶囊”的四层堆砌商业套版结构，单图最多保留「1句短标题 + 1~2个极简重点」，留白 ≥ 55%。
2. 去广告感/真人感：提供 4 种小红书与闲鱼高信任度原生视觉流派（自然光书桌实拍 `desk_shot`、备忘录荧光笔手账 `memo_note`、
   大留白纸感杂志 `minimal_zine`、清爽文件收纳卡 `folder_pack`），并支持 `auto` 按商品特征自然混排，避免店铺主页像脚本号。
3. 省额度恢复机制：当 Gemini 已出图但浏览器下载偶发超时且已有 ``conversationUrl`` 时，优先调用 ``POST /jobs/{id}/reload``
   原会话免额度重抓成图。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import posixpath
import re
import time
import uuid
from typing import Any, Dict, List, Optional

import aiohttp
from loguru import logger

DEFAULT_AUTO_CHAT_URLS = (
    "http://host.docker.internal:17321",
    "http://127.0.0.1:17321",
)

AUTO_ROTATION_STYLES = ("desk_shot", "memo_note", "minimal_zine", "folder_pack")

# 兼容旧版 card_theme 枚举值，将其映射到去科技感的新生图流派
LEGACY_STYLE_MAP: Dict[str, str] = {
    "warm_paper": "desk_shot",
    "sage_note": "memo_note",
    "clean_white": "minimal_zine",
    "dark_tech": "folder_pack",
}


class GeminiCoverError(RuntimeError):
    """Gemini 生图任务失败。"""


class GeminiBridgeUnavailableError(GeminiCoverError):
    """本机 auto-chat 服务未启动或不可达。"""


def _clean_poster_title(title: str, max_len: int = 13) -> str:
    """将冗长生硬的商品名提炼成 6~13 字清爽短标题，去掉理工味与营销前缀。"""
    clean = (title or "").strip()
    clean = re.sub(r"^[\[【（(][^\]】）)]{1,10}[\]】）)]\s*", "", clean)
    clean = re.sub(r"^(全网最新|202\d最新|独立版|开源版|全新UI|最新)\s*", "", clean)
    for suffix in (
        "源码学习参考资料",
        "源码学习参考工程",
        "源码学习参考",
        "学习参考资料",
        "学习参考工程",
        "学习参考",
        "参考资料",
        "整理合集",
    ):
        if clean.endswith(suffix) and len(clean) - len(suffix) >= 4:
            clean = clean[: -len(suffix)].strip()
            break
    clean = re.sub(r"\s+", " ", clean).strip(" -_·|/")
    if len(clean) <= max_len:
        return clean
    return clean[:max_len].rstrip()


def _highlight_keyword(headline: str) -> str:
    """挑选标题前部核心词用于荧光笔涂抹提示。"""
    m = re.match(r"^([A-Za-z0-9]{3,12}|[\u4e00-\u9fa5]{2,5})", headline)
    return m.group(1) if m else headline[:4]


def resolve_poster_style(theme: str, title: str) -> str:
    style = (theme or "auto").strip()
    if style == "auto":
        # 课程/运营/训练营优先备忘录或留白杂志；源码/工具优先书桌实拍或收纳卡，并结合哈希自然混排
        digest = int(hashlib.md5(title.encode("utf-8")).hexdigest()[:8], 16)
        if any(k in title for k in ("课", "运营", "训练营", "实战", "攻略", "剪辑", "写作")):
            return ("memo_note", "minimal_zine", "desk_shot")[digest % 3]
        return AUTO_ROTATION_STYLES[digest % len(AUTO_ROTATION_STYLES)]
    return LEGACY_STYLE_MAP.get(style, style if style in AUTO_ROTATION_STYLES else "desk_shot")


def build_gemini_cover_prompt(
    title: str,
    subtitle: Optional[str] = None,
    bullets: Optional[List[str]] = None,
    theme: str = "auto",
) -> str:
    """构造去科技感、克制不冗余的小红书/闲鱼高转化 1:1 封面生图提示词。"""
    headline = _clean_poster_title(title)
    kw = _highlight_keyword(headline)
    clean_bullets = [re.sub(r"\s+", "", b)[:10] for b in (bullets or []) if b and b.strip()]
    short_tag = (subtitle or (clean_bullets[0] if clean_bullets else "完整资料 · 附说明")).strip()[:11]
    item_a = clean_bullets[0] if len(clean_bullets) >= 1 else "完整工程文件整理"
    item_b = clean_bullets[1] if len(clean_bullets) >= 2 else "附清晰配置说明笔记"

    style = resolve_poster_style(theme, title)
    safety_tail = (
        "严格减法约束：禁止出现任何科技发光线条、3D悬浮几何球或赛博背景；禁止在底部堆砌胶囊按钮；"
        "禁止出现闲鱼Logo或任何平台水印；禁止出现“终身更新/包搭建/包教会”字样；"
        "除上述指定中文外不要出现任何多余英文或微小乱码，所有中文笔画100%端正清晰。"
    )

    if style == "memo_note":
        return (
            "请直接生成一张 1:1 正方形小红书原生态备忘录手账风图片（桌面平铺一张温暖细腻的米白活页备忘便签纸，四周微露浅原木桌面边缘，纸面60%以上大面积干净留白，"
            "松弛自然，完全去科技感、去商业海报广告感）："
            f"纸面左上方至中部采用清爽左对齐排版，第一行用大号粗黑体中文清晰写主标题：「{headline}」"
            f"（其中「{kw}」带有柔和鹅黄色或蜜桃粉荧光笔手涂高亮底色）；"
            f"标题下方留出舒适空白后，仅用端正中号黑体列两行极简清单：「✓ {item_a}」、「✓ {item_b}」；"
            "右下角留白处仅点缀一枚小巧克制的扁平手绘小贴纸图标。"
            + safety_tail
        )

    if style == "minimal_zine":
        return (
            "请直接生成一张 1:1 正方形日系极简纸感杂志封面图片（温润柔和的燕麦奶白艺术棉纸肌理，全图70%以上纯净呼吸感留白，"
            "极度克制高级，完全去科技感与电商感）："
            f"画面偏上方用干净端正的现代粗黑体中文排印一行短标题：「{headline}」，"
            f"标题下方仅配一枚极小巧的浅豆绿圆角细线短注：「{short_tag}」；"
            "画面正中央仅放置一个与主题呼应的小巧温暖扁平微物插画焦点（周围大面积空白，不画复杂界面框，不写任何小字）。"
            + safety_tail
        )

    if style == "folder_pack":
        return (
            "请直接生成一张 1:1 正方形极简桌面文件收纳卡片图片（柔和浅暖灰桌面背景，清透自然光，不搞任何科技风特效）："
            "画面中央是一张干净圆角纯白卡片，留白充足，"
            f"卡片顶部左对齐用醒目粗黑体中文写标题：「{headline}」；"
            "卡片中部横向整齐排列两个温暖琥珀黄极简文件夹图标（图标内不写字），"
            f"两个文件夹正下方分别配简短端正中文：「{item_a[:6]}」、「{item_b[:6]}」。"
            + safety_tail
        )

    # 默认 desk_shot：自然窗光书桌 iPad 实拍风（闲鱼/小红书真人信任感最高）
    return (
        "请直接生成一张真实生活感桌面随手拍摄影图片，1:1正方形构图，柔和午后自然窗光洒在浅原木书桌上，"
        "清透低饱和胶片日常色调，浅景深真实相机质感（像学长或独立创作者在自己书桌实拍，绝不像商业海报或AI科技图）："
        "画面中央摆放一台干净的无边框iPad平板电脑，旁边自然放一支白色触控笔，桌角仅露出一小角冰美式玻璃杯，其余桌面干净留白。"
        f"iPad屏幕上是极简温暖的奶白色页面，屏幕正中用醒目端正的粗黑体中文大字清晰写着：「{headline}」，"
        f"标题正下方仅配一行带柔和鹅黄色荧光笔底色高亮的短注：「{short_tag}」，屏幕其余区域大面积留白不放杂乱小字。"
        + safety_tail
    )


async def resolve_auto_chat_url(explicit_url: Optional[str] = None, timeout_sec: float = 2.5) -> str:
    """探测并返回可用的本机 auto-chat 服务地址。"""
    env_url = (explicit_url or os.getenv("AUTO_CHAT_URL") or "").strip().rstrip("/")
    candidates = [env_url] if env_url else []
    for u in DEFAULT_AUTO_CHAT_URLS:
        if u not in candidates:
            candidates.append(u)

    last_err: Optional[Exception] = None
    timeout = aiohttp.ClientTimeout(total=timeout_sec)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for base in candidates:
            try:
                async with session.get(f"{base}/health") as resp:
                    if resp.status == 200:
                        data = await resp.json(content_type=None)
                        if isinstance(data, dict) and data.get("ok"):
                            return base
            except Exception as exc:
                last_err = exc
                continue
    raise GeminiBridgeUnavailableError(f"本机 auto-chat 生图桥接服务不可达 ({last_err})")


def _should_reload_only(job: Dict[str, Any]) -> bool:
    err = str(job.get("errorMessage") or "")
    conv = str(job.get("conversationUrl") or "")
    if not conv or "gemini.google.com/app/" not in conv:
        return False
    return (
        "Timed out waiting for the download" in err
        or "could not be collected" in err
        or "悬停后没有量到下载按钮" in err
    )


async def generate_gemini_cover(
    prompt: str,
    *,
    base_url: Optional[str] = None,
    timeout_sec: float = 210.0,
    poll_interval_sec: float = 2.5,
    cleanup_job: bool = True,
) -> bytes:
    """通过本机 auto-chat 在真实 Chrome Gemini Plus 会话中生成 1:1 封面海报并返回图片字节。"""
    resolved_base = await resolve_auto_chat_url(base_url)
    job_id = f"xy_cover_{uuid.uuid4().hex[:10]}"
    payload = {
        "id": job_id,
        "platform": "gemini",
        "mode": "image",
        "prompt": prompt,
        "expectedImageCount": 1,
        "sourceImages": [],
        "persistTab": False,
        "metadata": {"closeTab": True, "source": "xianyu-super-butler"},
    }

    req_timeout = aiohttp.ClientTimeout(total=30)
    deadline = time.monotonic() + timeout_sec
    reload_attempted = False
    retry_attempted = False

    async with aiohttp.ClientSession(timeout=req_timeout) as session:
        try:
            async with session.post(f"{resolved_base}/jobs?replace=1", json=payload) as resp:
                if resp.status >= 400:
                    text = await resp.text()
                    raise GeminiCoverError(f"创建 auto-chat 任务失败 ({resp.status}): {text[:200]}")

            async with session.post(
                f"{resolved_base}/dispatch", json={"platform": "gemini", "jobId": job_id}
            ) as resp:
                if resp.status >= 400:
                    text = await resp.text()
                    raise GeminiCoverError(f"唤醒 auto-chat 调度失败 ({resp.status}): {text[:200]}")

            while time.monotonic() < deadline:
                await asyncio.sleep(poll_interval_sec)
                async with session.get(f"{resolved_base}/jobs/{job_id}") as resp:
                    if resp.status != 200:
                        continue
                    job = await resp.json(content_type=None)

                status = str(job.get("status") or "")
                if status == "done":
                    outputs = job.get("outputFiles") or []
                    if not outputs:
                        raise GeminiCoverError(f"Gemini 任务 {job_id} 完成但未返回 outputFiles")
                    filename = posixpath.basename(str(outputs[0]).replace("\\", "/"))
                    asset_url = f"{resolved_base}/job-assets/{job_id}/outputs/{filename}"
                    async with session.get(asset_url) as asset_resp:
                        if asset_resp.status != 200:
                            raise GeminiCoverError(f"读取 Gemini 成图失败 ({asset_resp.status})")
                        data = await asset_resp.read()
                    if not data:
                        raise GeminiCoverError("读取到的 Gemini 成图字节为空")
                    return data

                if status == "failed_retryable":
                    if _should_reload_only(job) and not reload_attempted:
                        reload_attempted = True
                        logger.info(f"Gemini 任务 {job_id} 已出图但下载超时，等待标签页收尾后免额度 reload 重抓...")
                        await asyncio.sleep(3.5)
                        r_rel = await session.post(f"{resolved_base}/jobs/{job_id}/reload", json={})
                        if r_rel.status < 400:
                            await session.post(
                                f"{resolved_base}/dispatch", json={"platform": "gemini", "jobId": job_id}
                            )
                            continue
                    if not retry_attempted:
                        retry_attempted = True
                        logger.info(f"Gemini 任务 {job_id} 可重试异常 ({job.get('errorMessage')})，等待收尾后自动重试 1 次...")
                        await asyncio.sleep(3.5)
                        r_ret = await session.post(f"{resolved_base}/jobs/{job_id}/retry", json={})
                        if r_ret.status < 400:
                            await session.post(
                                f"{resolved_base}/dispatch", json={"platform": "gemini", "jobId": job_id}
                            )
                            continue

                if status in ("failed_retryable", "failed_terminal", "blocked_manual", "cancelled"):
                    raise GeminiCoverError(
                        f"Gemini 生图未成功 ({status}): {job.get('errorMessage') or '未知原因'}"
                    )

            raise GeminiCoverError(f"等待 Gemini 生图超时 ({int(timeout_sec)}s)")
        finally:
            if cleanup_job and os.getenv("KEEP_AUTO_CHAT_JOBS") != "1":
                try:
                    await session.delete(f"{resolved_base}/jobs/{job_id}")
                except Exception:
                    pass
