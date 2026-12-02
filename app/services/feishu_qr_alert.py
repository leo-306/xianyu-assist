"""Token 失效后自动生成闲鱼登录二维码截图并推送到飞书，扫码后自动回写 Cookie 并恢复账号运行。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import io
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiohttp
from loguru import logger
from PIL import Image, ImageDraw, ImageFont

QR_ALERT_DIR = Path(os.getenv("DATA_DIR", "data")) / "qr_login_alerts"
QR_ALERT_TTL_SECONDS = 30 * 60
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")

_FONT_CANDIDATES = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
]

# 简单内存缓存 tenant_access_token，避免短时间重复请求
_TENANT_TOKEN_CACHE: Dict[str, tuple[str, float]] = {}
# 防止同一账号并发触发多个二维码推送任务
_ACTIVE_WATCHERS: Dict[str, asyncio.Task] = {}


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in _FONT_CANDIDATES:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _wrap_text(text: str, max_chars: int = 28, max_lines: int = 2) -> List[str]:
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    if not clean:
        return []
    lines: List[str] = []
    buf = ""
    for ch in clean:
        buf += ch
        if len(buf) >= max_chars:
            lines.append(buf)
            buf = ""
            if len(lines) >= max_lines:
                break
    if buf and len(lines) < max_lines:
        lines.append(buf)
    if len(clean) > sum(len(x) for x in lines) and lines:
        lines[-1] = lines[-1][:-1] + "…"
    return lines


def render_qr_login_card_png(
    qr_data_url: str,
    cookie_id: str,
    reason: str = "",
    generated_at: Optional[str] = None,
) -> bytes:
    """将闲鱼登录二维码合成高对比度、飞书内清晰可扫的登录卡片 PNG。"""
    raw_b64 = qr_data_url.split(",", 1)[1] if "," in qr_data_url else qr_data_url
    qr_bytes = base64.b64decode(raw_b64)
    qr_img = Image.open(io.BytesIO(qr_bytes)).convert("RGB")

    width, height = 760, 960
    card = Image.new("RGB", (width, height), (255, 255, 255))
    draw = ImageDraw.Draw(card)

    # 顶部闲鱼黄横幅
    draw.rectangle([0, 0, width, 128], fill=(255, 218, 0))
    title_font = _load_font(38)
    sub_font = _load_font(22)
    body_font = _load_font(24)
    hint_font = _load_font(22)

    draw.text((40, 28), "闲鱼 Token 失效 · 扫码恢复", fill=(28, 28, 28), font=title_font)
    ts_text = generated_at or time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    draw.text((40, 82), f"账号 ID：{cookie_id}    生成时间：{ts_text}", fill=(60, 50, 10), font=sub_font)

    # 异常原因摘要
    y = 152
    reason_lines = _wrap_text(reason or "登录态已过期，请使用闲鱼 App 重新扫码确认", max_chars=28, max_lines=2)
    for line in reason_lines:
        draw.text((40, y), line, fill=(75, 85, 99), font=body_font)
        y += 34

    # 二维码白色留白边框 + 高清最近邻放大
    qr_box_size = 500
    qr_resized = qr_img.resize((qr_box_size, qr_box_size), Image.Resampling.NEAREST)
    qr_x = (width - qr_box_size) // 2
    qr_y = 248
    draw.rounded_rectangle(
        [qr_x - 20, qr_y - 20, qr_x + qr_box_size + 20, qr_y + qr_box_size + 20],
        radius=20,
        fill=(255, 255, 255),
        outline=(229, 231, 235),
        width=3,
    )
    card.paste(qr_resized, (qr_x, qr_y))

    # 底部操作说明
    draw.rounded_rectangle([40, 804, width - 40, 922], radius=16, fill=(249, 250, 251))
    draw.text((64, 822), "1. 打开手机「闲鱼 App」扫一扫上方二维码并点击确认", fill=(31, 41, 55), font=hint_font)
    draw.text((64, 862), "2. 二维码约 3 分钟内有效，确认后系统将自动回写 Cookie", fill=(107, 114, 128), font=hint_font)

    out = io.BytesIO()
    card.save(out, format="PNG", optimize=True)
    return out.getvalue()


def save_qr_alert_image(session_id: str, png_bytes: bytes) -> Path:
    """持久化临时二维码截图，同时清理超过 TTL 的旧文件。"""
    if not _SESSION_ID_RE.match(str(session_id or "")):
        raise ValueError("非法的 session_id")
    QR_ALERT_DIR.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for old_file in QR_ALERT_DIR.glob("*.png"):
        try:
            if now - old_file.stat().st_mtime > QR_ALERT_TTL_SECONDS:
                old_file.unlink(missing_ok=True)
        except Exception:
            continue
    target = QR_ALERT_DIR / f"{session_id}.png"
    target.write_bytes(png_bytes)
    return target


def get_qr_alert_image_path(session_id: str) -> Optional[Path]:
    if not _SESSION_ID_RE.match(str(session_id or "")):
        return None
    target = QR_ALERT_DIR / f"{session_id}.png"
    if not target.exists():
        return None
    if time.time() - target.stat().st_mtime > QR_ALERT_TTL_SECONDS:
        try:
            target.unlink(missing_ok=True)
        except Exception:
            pass
        return None
    return target


def _feishu_sign_fields(secret: str) -> Dict[str, str]:
    timestamp = str(int(time.time()))
    fields: Dict[str, str] = {"timestamp": timestamp}
    if secret:
        sign_text = f"{timestamp}\n{secret}".encode("utf-8")
        fields["sign"] = base64.b64encode(hmac.new(sign_text, b"", hashlib.sha256).digest()).decode("utf-8")
    return fields


async def _get_feishu_tenant_token(app_id: str, app_secret: str) -> str:
    now = time.time()
    cached = _TENANT_TOKEN_CACHE.get(app_id)
    if cached and cached[1] > now + 60:
        return cached[0]
    url = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
    async with aiohttp.ClientSession() as session:
        async with session.post(
            url,
            json={"app_id": app_id, "app_secret": app_secret},
            timeout=aiohttp.ClientTimeout(total=12),
        ) as resp:
            body = await resp.json(content_type=None)
    if body.get("code") != 0 or not body.get("tenant_access_token"):
        raise RuntimeError(f"获取飞书 tenant_access_token 失败: code={body.get('code')} msg={body.get('msg')}")
    token = str(body["tenant_access_token"])
    expire = int(body.get("expire") or 3600)
    _TENANT_TOKEN_CACHE[app_id] = (token, now + expire)
    return token


async def upload_feishu_image(image_bytes: bytes, app_id: str, app_secret: str) -> str:
    """上传 PNG 到飞书 im/v1/images，返回可直接嵌入飞书消息/卡片的 image_key。"""
    token = await _get_feishu_tenant_token(app_id, app_secret)
    url = "https://open.feishu.cn/open-apis/im/v1/images"
    form = aiohttp.FormData()
    form.add_field("image_type", "message")
    form.add_field("image", image_bytes, filename="xianyu_login_qr.png", content_type="image/png")
    async with aiohttp.ClientSession() as session:
        async with session.post(
            url,
            data=form,
            headers={"Authorization": f"Bearer {token}"},
            timeout=aiohttp.ClientTimeout(total=20),
        ) as resp:
            body = await resp.json(content_type=None)
    image_key = (body.get("data") or {}).get("image_key")
    if body.get("code") != 0 or not image_key:
        raise RuntimeError(f"上传飞书图片失败: code={body.get('code')} msg={body.get('msg')}")
    return str(image_key)


async def send_feishu_text(config_data: Dict[str, Any], message: str) -> bool:
    webhook_url = str(config_data.get("webhook_url") or "").strip()
    if not webhook_url:
        return False
    payload: Dict[str, Any] = {
        "msg_type": "text",
        "content": {"text": message},
        **_feishu_sign_fields(str(config_data.get("secret") or "")),
    }
    async with aiohttp.ClientSession() as session:
        async with session.post(webhook_url, json=payload, timeout=aiohttp.ClientTimeout(total=12)) as resp:
            body = await resp.json(content_type=None)
    return resp.status == 200 and body.get("code", body.get("StatusCode", 0)) in (0, "0", None)


async def send_feishu_qr_card(
    config_data: Dict[str, Any],
    *,
    cookie_id: str,
    reason: str,
    image_bytes: bytes,
    fallback_image_url: str = "",
) -> Dict[str, Any]:
    """向飞书发送带登录二维码截图的交互卡片；未配置 app_id/app_secret 时降级发送文本卡片与本机预览链接。"""
    webhook_url = str(config_data.get("webhook_url") or "").strip()
    if not webhook_url:
        return {"sent": False, "mode": "none", "error": "webhook_url 为空"}

    app_id = str(config_data.get("app_id") or os.getenv("FEISHU_APP_ID") or "").strip()
    app_secret = str(config_data.get("app_secret") or os.getenv("FEISHU_APP_SECRET") or "").strip()
    secret = str(config_data.get("secret") or "").strip()
    now_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())

    image_key = ""
    upload_error = ""
    if app_id and app_secret:
        try:
            image_key = await upload_feishu_image(image_bytes, app_id, app_secret)
        except Exception as exc:
            upload_error = str(exc)
            logger.warning(f"飞书二维码图片上传失败，将降级发送链接卡片: {exc}")

    elements: List[Dict[str, Any]] = [
        {
            "tag": "markdown",
            "content": (
                f"**账号 ID**：`{cookie_id}`\n"
                f"**触发时间**：{now_str}\n"
                f"**异常信息**：{reason or 'Token/Cookie 已失效'}\n"
                f"**说明**：请使用闲鱼 App 扫码确认（约 3 分钟有效），扫码后系统将自动回写新 Cookie 并恢复运行。"
            ),
        }
    ]

    if image_key:
        elements.append(
            {
                "tag": "img",
                "img_key": image_key,
                "alt": {"tag": "plain_text", "content": "闲鱼扫码登录二维码"},
                "mode": "fit_horizontal",
                "preview": True,
            }
        )
        mode = "card_with_image"
    else:
        tip = (
            f"⚠️ 当前未配置飞书应用 `app_id / app_secret`（飞书群机器人 Webhook 上传图片需应用凭据），"
            f"请打开本机链接查看二维码截图：\n{fallback_image_url}\n"
            f"（在「消息通知 → 飞书渠道」或 `.env` 填入 `FEISHU_APP_ID` / `FEISHU_APP_SECRET` 后即可直接内嵌二维码图）"
        )
        if upload_error:
            tip = f"⚠️ 飞书图片上传失败（{upload_error}），请先用本机链接扫码：\n{fallback_image_url}"
        elements.append({"tag": "markdown", "content": tip})
        mode = "card_with_link"

    payload: Dict[str, Any] = {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": f"🔐 闲鱼 Token 失效 · 请扫码登录 ({cookie_id})"},
                "template": "orange",
            },
            "elements": elements,
        },
        **_feishu_sign_fields(secret),
    }

    async with aiohttp.ClientSession() as session:
        async with session.post(webhook_url, json=payload, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            body = await resp.json(content_type=None)

    code = body.get("code", body.get("StatusCode", 0))
    ok = resp.status == 200 and code in (0, "0", None)
    if not ok:
        logger.warning(f"飞书登录二维码卡片发送失败: status={resp.status}, body={body}")
    return {
        "sent": ok,
        "mode": mode,
        "image_key": image_key,
        "upload_error": upload_error,
        "response": body,
    }


async def _watch_qr_login_and_apply(
    session_id: str,
    cookie_id: str,
    feishu_configs: List[Dict[str, Any]],
    max_wait_seconds: int = 190,
) -> None:
    """后台监听扫码结果，用户手机确认后自动写入数据库、热更新账号并回发飞书成功通知。"""
    from utils.qr_login import qr_login_manager
    from app.db_manager import db_manager

    deadline = time.monotonic() + max_wait_seconds
    try:
        while time.monotonic() < deadline:
            await asyncio.sleep(2.0)
            status_info = qr_login_manager.get_session_status(session_id)
            if not status_info:
                return
            status = status_info.get("status")
            if status in ("expired", "cancelled", "verification_required"):
                logger.info(f"【{cookie_id}】飞书扫码登录会话结束: session={session_id}, status={status}")
                return
            if status != "success":
                continue

            cookies_info = qr_login_manager.get_session_cookies(session_id)
            if not cookies_info or not cookies_info.get("cookies"):
                logger.warning(f"【{cookie_id}】扫码成功但未取到 Cookie: session={session_id}")
                return

            new_cookies = str(cookies_info["cookies"])
            cookie_details = db_manager.get_cookie_details(cookie_id) or {}
            user_id = cookie_details.get("user_id")
            if user_id is not None:
                saved = db_manager.update_cookie_account_info(
                    cookie_id,
                    cookie_value=new_cookies,
                    user_id=user_id,
                )
            else:
                saved = db_manager.save_cookie(cookie_id, new_cookies)

            if saved:
                try:
                    import cookie_manager

                    if cookie_manager.manager:
                        op = cookie_manager.manager.update_cookie(cookie_id, new_cookies, save_to_db=False)
                        if asyncio.isfuture(op) or asyncio.iscoroutine(op):
                            await op
                except Exception as reload_exc:
                    logger.warning(f"【{cookie_id}】扫码更新 Cookie 后热重载实例异常: {reload_exc}")

                logger.info(f"【{cookie_id}】飞书扫码登录成功，已自动回写 Cookie 并触发重载")
                ok_msg = (
                    f"✅ 闲鱼扫码登录成功\n"
                    f"账号 ID：{cookie_id}\n"
                    f"时间：{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime())}\n"
                    f"新 Cookie 已自动保存并恢复运行。"
                )
                for cfg in feishu_configs:
                    try:
                        await send_feishu_text(cfg, ok_msg)
                    except Exception:
                        pass
            else:
                logger.error(f"【{cookie_id}】飞书扫码登录成功，但写入数据库失败")
            return
    except asyncio.CancelledError:
        return
    except Exception as exc:
        logger.error(f"【{cookie_id}】监听飞书扫码登录会话异常: {exc}")
    finally:
        if _ACTIVE_WATCHERS.get(cookie_id) is asyncio.current_task():
            _ACTIVE_WATCHERS.pop(cookie_id, None)


async def trigger_token_expired_qr_login(
    cookie_id: str,
    error_message: str,
    feishu_configs: List[Dict[str, Any]],
    *,
    base_url: str = "",
) -> Dict[str, Any]:
    """生成闲鱼登录二维码截图 -> 保存临时文件 -> 推送到飞书 -> 启动后台扫码回写监听。"""
    from utils.qr_login import qr_login_manager

    qr_result = await qr_login_manager.generate_qr_code()
    if not qr_result or not qr_result.get("success"):
        return {
            "success": False,
            "error": (qr_result or {}).get("message") or "生成闲鱼登录二维码失败",
        }

    session_id = str(qr_result["session_id"])
    qr_data_url = str(qr_result["qr_code_url"])
    png_bytes = render_qr_login_card_png(qr_data_url, cookie_id=cookie_id, reason=error_message)
    saved_path = save_qr_alert_image(session_id, png_bytes)

    resolved_base = (base_url or os.getenv("PUBLIC_BASE_URL") or f"http://localhost:{os.getenv('WEB_PORT', '8080')}").rstrip("/")
    fallback_url = f"{resolved_base}/qr-login-alerts/{session_id}.png"

    deliveries: List[Dict[str, Any]] = []
    any_sent = False
    for cfg in feishu_configs:
        try:
            res = await send_feishu_qr_card(
                cfg,
                cookie_id=cookie_id,
                reason=error_message,
                image_bytes=png_bytes,
                fallback_image_url=fallback_url,
            )
            deliveries.append(res)
            if res.get("sent"):
                any_sent = True
        except Exception as exc:
            logger.error(f"【{cookie_id}】飞书二维码卡片发送异常: {exc}")
            deliveries.append({"sent": False, "error": str(exc)})

    # 取消同账号旧监听，启动新会话监听
    old_task = _ACTIVE_WATCHERS.get(cookie_id)
    if old_task and not old_task.done():
        old_task.cancel()
    _ACTIVE_WATCHERS[cookie_id] = asyncio.create_task(
        _watch_qr_login_and_apply(session_id, cookie_id, feishu_configs)
    )

    return {
        "success": any_sent,
        "session_id": session_id,
        "image_path": str(saved_path),
        "fallback_url": fallback_url,
        "deliveries": deliveries,
    }
