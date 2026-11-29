"""Gemini Plus 网页端封面生图桥接客户端（基于本机 auto-chat 服务）。

设计要点：
1. 默认连接 ``AUTO_CHAT_URL``（容器内默认 ``http://host.docker.internal:17321``，宿主机回退 ``http://127.0.0.1:17321``）。
2. 自动附带闲鱼合规负面约束（禁平台 Logo、禁“终身更新/包搭建/包教会”等易发纠纷字样，避免样机内微小乱码）。
3. 省额度恢复机制：当 Gemini 已生成图片但浏览器下载偶发超时（``Timed out waiting for the download``）且已有
   ``conversationUrl`` 时，优先调用 ``POST /jobs/{id}/reload`` 原会话重抓成图，不额外消耗一次生图额度。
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

THEME_STYLES: Dict[str, str] = {
    "warm_paper": "温暖米白细微纸纹背景，搭配柔和珊瑚橙与暖棕点缀，现代杂志编辑感",
    "clean_white": "极简纯净浅云灰渐变背景，搭配科技皇家蓝点缀，清爽现代数码风",
    "dark_tech": "深邃暗夜极客蓝黑背景，搭配柔和青翠霓虹微光玻璃拟态卡片，高级开发者质感",
    "sage_note": "清透鼠尾草豆绿淡雅背景，搭配森林深绿与奶油白卡片，温和治愈知识笔记风",
}

DEFAULT_BADGES = ["结构清晰", "附说明文档", "拍下自动秒发"]


class GeminiCoverError(RuntimeError):
    """Gemini 生图任务失败。"""


class GeminiBridgeUnavailableError(GeminiCoverError):
    """本机 auto-chat 服务未启动或不可达。"""


def _clean_poster_title(title: str, max_len: int = 20) -> str:
    clean = re.sub(r"\s+", " ", (title or "").strip())
    if len(clean) <= max_len:
        return clean
    # 去掉常见冗余尾缀以让海报主标题更凝练醒目
    for suffix in ("学习参考资料", "学习参考工程", "学习参考", "参考资料", "整理合集"):
        if clean.endswith(suffix) and len(clean) - len(suffix) >= 6:
            clean = clean[: -len(suffix)].strip()
            break
    return clean[:max_len]


def build_gemini_cover_prompt(
    title: str,
    subtitle: Optional[str] = None,
    bullets: Optional[List[str]] = None,
    theme: str = "warm_paper",
) -> str:
    """构造闲鱼 1:1 正方形虚拟资料海报生图提示词。"""
    headline = _clean_poster_title(title)
    sub = (subtitle or "全栈开发 · 学习参考资料").strip()[:22]
    raw_badges = [b.strip()[:10] for b in (bullets or []) if b and b.strip()]
    badges = (raw_badges + DEFAULT_BADGES)[:3]
    style_desc = THEME_STYLES.get(theme, THEME_STYLES["warm_paper"])
    badges_str = "」「".join(badges)

    return (
        f"请直接生成一张 1:1 正方形电商虚拟资料主图海报（高审美现代极简设计感，{style_desc}）：\n"
        f"1. 画面顶部居中用端正醒目的现代粗黑体中文大字写主标题：「{headline}」\n"
        f"2. 主标题正下方一行精致副标题：「{sub}」\n"
        "3. 画面中部展示与该主题高度契合的精致立体现代应用窗口样机或模块化工程示意图"
        "（样机内部使用清爽的极简色块、图标与几何骨架线条示意，不要在样机小卡片内部写微小文字，避免微字变形或乱码）\n"
        f"4. 画面底部横向整齐排列三个圆角胶囊标签：「{badges_str}」\n"
        "5. 严格约束：绝对不要出现闲鱼 Logo 或任何平台水印图标，绝对不要出现“终身更新/包搭建/包教会/包售后”"
        "等承诺字样，留白舒展，所有大字标题与胶囊标签中文笔画必须 100% 准确清晰。"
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
    retried = False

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

                if status == "failed_retryable" and not retried:
                    retried = True
                    if _should_reload_only(job):
                        logger.info(f"Gemini 任务 {job_id} 已出图但下载超时，执行免额度 reload 重抓...")
                        await session.post(f"{resolved_base}/jobs/{job_id}/reload", json={})
                    else:
                        logger.info(f"Gemini 任务 {job_id} 可重试异常 ({job.get('errorMessage')})，自动重试 1 次...")
                        await session.post(f"{resolved_base}/jobs/{job_id}/retry", json={})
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
