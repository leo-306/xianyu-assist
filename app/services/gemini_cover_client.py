"""Gemini Plus 网页端封面生图桥接客户端（基于本机 auto-chat 服务）。

核心设计原则：
1. 可插拔与可配置：仅当流水线显式设置 ``cover_mode == "gemini_raw"`` 时才会调用本模块；支持外部通过
   ``cover_prompt_template`` 完全自定义提示词模板（占位符 ``{title}`` / ``{subtitle}`` / ``{bullets}``）。
2. 严禁连环重试与残留标签页：
   - 单次生图严格 **只发 1 次请求、只开 1 个标签页**（默认禁用会自动另开新标签页的 ``/reload`` 与 ``/retry``，
     因为 ``auto-chat`` 插件在 ``failed_retryable`` 状态下不会关闭旧标签页，连环重试会导致连续调用并堆积未关闭标签页）。
   - 当检测到 ``status == "done"`` 并取回图片后，延迟 ``1.5s`` 再清理任务记录，确保 Chrome 插件 ``background.ts``
     中的 ``chrome.tabs.remove(tabId)`` 先执行完毕，正常出图后标签页 100% 自动关闭。
3. 风格松弛不死板：默认提示词给予模型适度审美自由度（兼容极简荧光笔便签卡、柔和现代界面插画卡、自然桌面风等），不强行锁死死板道具。
"""

from __future__ import annotations

import asyncio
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


class GeminiCoverError(RuntimeError):
    """Gemini 生图任务失败。"""


class GeminiBridgeUnavailableError(GeminiCoverError):
    """本机 auto-chat 服务未启动或不可达。"""


def _clean_poster_title(title: str, max_len: int = 16) -> str:
    """清理冗余前缀，保留自然可读的核心标题。"""
    clean = (title or "").strip()
    clean = re.sub(r"^[\[【（(][^\]】）)]{1,10}[\]】）)]\s*", "", clean)
    clean = re.sub(r"^(全网最新|202\d最新|独立版)\s*", "", clean)
    for suffix in ("源码学习参考资料", "学习参考资料", "学习参考工程", "学习参考"):
        if clean.endswith(suffix) and len(clean) - len(suffix) >= 5:
            clean = clean[: -len(suffix)].strip()
            break
    clean = re.sub(r"\s+", " ", clean).strip(" -_·|/")
    return clean[:max_len].rstrip()


def build_gemini_cover_prompt(
    title: str,
    subtitle: Optional[str] = None,
    bullets: Optional[List[str]] = None,
    theme: str = "auto",
    custom_template: Optional[str] = None,
) -> str:
    """构造 1:1 封面生图提示词；若提供了 custom_template 则优先按用户自定义模板渲染。"""
    headline = _clean_poster_title(title)
    clean_bullets = [b.strip()[:12] for b in (bullets or []) if b and b.strip()]
    sub = (subtitle or "完整整理 · 拍下自动发").strip()[:18]
    b1 = clean_bullets[0] if len(clean_bullets) >= 1 else "前后端完整文件"
    b2 = clean_bullets[1] if len(clean_bullets) >= 2 else "附清晰配置说明"
    bullets_text = " / ".join(clean_bullets[:3]) if clean_bullets else f"{b1} / {b2}"

    if custom_template and custom_template.strip():
        return (
            custom_template.strip()
            .replace("{title}", headline)
            .replace("{raw_title}", (title or "").strip())
            .replace("{subtitle}", sub)
            .replace("{bullets}", bullets_text)
        )

    safety_note = (
        "注意：闲鱼会对图片进行OCR风控审核！不要出现闲鱼Logo或任何平台水印，严禁出现微信号/QQ号/手机号/二维码/网址链接，"
        "严禁出现 OpenAI、ChatGPT、GPT、Claude、Midjourney、Sora、Gemini 等海外AI品牌词，"
        "严禁出现考研/考公机构名或“自动签到/刷积分/破解/终身更新/包搭建/包教会”等字样，"
        "画面内的中文字体笔画清晰端正，不要出现杂乱英文乱码。"
    )

    style = (theme or "auto").strip()
    if style in ("memo_note", "sage_note"):
        return (
            f"请直接生成一张 1:1 正方形极简手账便签风封面图：温暖柔和的米白细微纸纹底色，留白充足清爽。"
            f"画面中上方用醒目端正的粗黑体中文写标题：「{headline}」（标题可带柔和鹅黄色荧光笔涂抹高亮底色），"
            f"下方简洁列出两行重点：「✓ {b1}」、「✓ {b2}」，角落可自由点缀小巧可爱的微物手绘贴纸（如小花、爱心或书签）。"
            + safety_note
        )

    if style in ("editorial_card", "clean_white", "warm_paper"):
        return (
            f"请直接生成一张 1:1 正方形清新现代高审美商品主图：温暖柔和的浅米白渐变背景，配色舒服耐看。"
            f"上方居中用醒目现代粗黑体写主标题：「{headline}」，下方一行轻巧副标题：「{sub}」；"
            f"画面中部展示与《{headline}》主题契合的清爽界面样机或柔和扁平微立体插画（内部用简洁色块示意，不写密集微小文字），"
            f"底部可搭配简洁圆角小标签（如「{b1}」「{b2}」）。"
            + safety_note
        )

    if style == "desk_shot":
        return (
            f"请直接生成一张 1:1 正方形自然光桌面生活感实拍风封面图：温暖书桌自然窗光色调，"
            f"画面主体的平板或笔记本电脑清爽页面上清晰展示中文标题：「{headline}」与重点短注：「{sub}」，"
            "桌面自然干净、留白舒适，像个人创作者日常实拍分享。"
            + safety_note
        )

    if style in ("minimal_zine", "folder_pack", "dark_tech"):
        return (
            f"请直接生成一张 1:1 正方形极简留白卡片封面图：干净柔和浅色背景，留白舒展，"
            f"上方清晰排印中文大字标题：「{headline}」，搭配与主题相符的清爽图标或文件夹收纳视觉元素，"
            f"并简洁呈现「{b1} · {b2}」。"
            + safety_note
        )

    # auto：不限制死板套路，允许在「极简荧光笔便签风」与「温暖现代清爽插画/界面卡」之间自由发挥最佳视觉效果
    return (
        f"请直接生成一张适合小红书与闲鱼展示的 1:1 正方形高颜值封面图，主题为「{headline}」。"
        "风格要求：温暖柔和的浅米白/奶白底色，清爽耐看、留白充足，避免冰冷暗黑赛博科技感。"
        "你可以根据主题自由选择最合适的一种表现形式（例如：带鹅黄荧光笔划重点与 ✓ 清单的极简纸感便签风；"
        "或者上方醒目主标题搭配中部清爽主题小样机/轻插画的柔和卡片风）。"
        f"画面核心文字请清晰包含主标题「{headline}」，以及最多 1~2 个简短卖点（如「{b1}」「{b2}」），整体简洁有呼吸感。"
        + safety_note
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
    timeout_sec: float = 180.0,
    poll_interval_sec: float = 2.5,
    cleanup_job: bool = True,
    allow_retry: bool = False,
) -> bytes:
    """通过本机 auto-chat 调用单次 Gemini 生图并返回图片字节。

    ``allow_retry`` 默认严格为 ``False``：因为 ``auto-chat`` 插件在失败态不会自动关闭旧标签页，
    每次 retry 都会新开标签页并重复发送提示词。单次失败时直接抛出异常交由上层平滑降级本地卡片，
    绝不连续刷屏打开多个浏览器标签页。
    """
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
    retried = False
    completed_cleanly = False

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
                    completed_cleanly = True
                    # 给 Chrome 插件预留 1.5s 完成 job_completed 日志上报与 chrome.tabs.remove(tabId)
                    await asyncio.sleep(1.5)
                    return data

                if status == "failed_retryable" and allow_retry and not retried:
                    retried = True
                    await asyncio.sleep(3.5)
                    r_ret = await session.post(f"{resolved_base}/jobs/{job_id}/retry", json={})
                    if r_ret.status < 400:
                        await session.post(
                            f"{resolved_base}/dispatch", json={"platform": "gemini", "jobId": job_id}
                        )
                        continue

                if status in ("failed_retryable", "failed_terminal", "needs_manual", "blocked_manual", "cancelled"):
                    raise GeminiCoverError(
                        f"Gemini 生图单次未完成 ({status}): {job.get('errorMessage') or '未知原因'}"
                    )

            raise GeminiCoverError(f"等待 Gemini 生图超时 ({int(timeout_sec)}s)")
        finally:
            if completed_cleanly and cleanup_job and os.getenv("KEEP_AUTO_CHAT_JOBS") != "1":
                try:
                    await session.delete(f"{resolved_base}/jobs/{job_id}")
                except Exception:
                    pass
