"""闲鱼商品擦亮。

擦亮会把商品重新推到搜索和推荐列表前面，是平台提供的免费曝光手段。
卖家手动擦亮几十个商品很费时，这里做成定时任务批量执行。

真机协议实测结论（重要）：
- ``mtop.taobao.idle.item.polish`` 的 ``v=2.0`` 会无脑返回 ``SUCCESS``（``{"exposure": true}``），
  不校验当日真实擦亮额度，容易造成“假成功”；
- 必须调用 ``v=1.0``（``/h5/mtop.taobao.idle.item.polish/1.0/``），首次真实擦亮返回 ``SUCCESS``，
  当日已擦亮过的商品会明确返回 ``FAIL_BIZ_IDLEITEM_POLISH_AGAIN::宝贝已经擦亮过了，请刷新一下~``，
  从而可精确区分「本次新擦亮」与「今日已擦亮（幂等成功）」。
"""

import asyncio
import json
import random
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import aiohttp
from loguru import logger

from utils.risk_control import RiskControlBlocked, guarded_call, is_risk_control_error
from utils.user_agents import CHROME_UA
from utils.xianyu_utils import generate_sign, trans_cookies


POLISH_API = "mtop.taobao.idle.item.polish"
POLISH_VERSION = "1.0"
POLISH_URL = f"https://h5api.m.goofish.com/h5/{POLISH_API}/{POLISH_VERSION}/"
APP_KEY = "34839810"
TOKEN_EXPIRED_MARKERS = ("TOKEN_EXOIRED", "TOKEN_EXPIRED", "FAIL_SYS_TOKEN_EMPTY", "FAIL_SYS_ILLEGAL_ACCESS")

USER_AGENT = CHROME_UA


def is_new_item_skip(message: str, created_at: Optional[str] = None) -> bool:
    if "FAIL_BIZ_IDLEITEM_POLISH" not in message or is_risk_control_error(message):
        return False
    if "IDLEITEM_POLISH_AGAIN" in message:
        return False
    if any(mark in message for mark in ("新发布", "24小时", "24 小时", "无需擦亮")):
        return True
    if "暂时无法擦亮" not in message or not created_at:
        return False
    try:
        published = datetime.fromisoformat(str(created_at))
        published = published if published.tzinfo else published.replace(tzinfo=timezone.utc)
        return 0 <= (datetime.now(timezone.utc) - published).total_seconds() < 86400
    except ValueError:
        return False


async def polish_item(
    session: aiohttp.ClientSession,
    cookies_str: str,
    item_id: str,
    timeout: int = 20,
) -> Dict[str, Any]:
    """擦亮单个商品（v1.0 真机校验版，内置令牌刷新重试）。

    Returns:
        ``{"success": bool, "already_polished": bool, "message": str, "cookies_str": str}``。
        当接口返回 ``FAIL_BIZ_IDLEITEM_POLISH_AGAIN`` 时，代表该商品今日已在闲鱼完成擦亮，
        视为幂等成功（``success=True, already_polished=True``）。
    """
    if not item_id or not cookies_str:
        return {
            "success": False,
            "already_polished": False,
            "skipped_new": False,
            "message": "缺少商品ID或Cookie",
            "cookies_str": cookies_str,
        }

    data_val = json.dumps({"itemId": str(item_id)}, separators=(",", ":"))
    message = "未知响应"

    for attempt in range(2):
        timestamp = str(int(time.time() * 1000))
        try:
            token_value = trans_cookies(cookies_str).get("_m_h5_tk", "")
        except ValueError:
            token_value = ""
        token = token_value.split("_")[0] if token_value else ""

        params = {
            "jsv": "2.7.2",
            "appKey": APP_KEY,
            "t": timestamp,
            "sign": generate_sign(timestamp, token, data_val),
            "v": POLISH_VERSION,
            "type": "originaljson",
            "accountSite": "xianyu",
            "dataType": "json",
            "timeout": "20000",
            "api": POLISH_API,
            "sessionOption": "AutoLoginOnly",
            "spm_cnt": "a21ybx.item.0.0",
        }
        headers = {
            "accept": "application/json",
            "content-type": "application/x-www-form-urlencoded",
            "origin": "https://www.goofish.com",
            "referer": "https://www.goofish.com/",
            "user-agent": USER_AGENT,
            "cookie": cookies_str.replace("\n", "").replace("\r", ""),
        }

        try:
            async with session.post(
                POLISH_URL,
                params=params,
                data={"data": data_val},
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as response:
                cookies_str = _merge_cookies(response, cookies_str)
                result = await response.json(content_type=None)
        except Exception as e:
            return {
                "success": False,
                "already_polished": False,
                "skipped_new": False,
                "message": f"请求异常: {e}",
                "cookies_str": cookies_str,
            }

        ret_list = result.get("ret", []) if isinstance(result, dict) else []
        message = "; ".join(str(v) for v in ret_list) or "未知响应"
        if any(m in message for m in TOKEN_EXPIRED_MARKERS) and attempt == 0:
            continue

        newly_polished = any("SUCCESS" in str(v) for v in ret_list)
        already_polished = (
            "IDLEITEM_POLISH_AGAIN" in message
            or "POLISH_DUPLICATE" in message
            or "一天只能擦亮一次" in message
        )
        return {
            "success": newly_polished or already_polished,
            "already_polished": already_polished,
            "skipped_new": not (newly_polished or already_polished) and is_new_item_skip(message),
            "message": message,
            "cookies_str": cookies_str,
        }

    return {
        "success": False,
        "already_polished": False,
        "skipped_new": False,
        "message": message,
        "cookies_str": cookies_str,
    }


def _merge_cookies(response, cookies_str: str) -> str:
    """合并响应下发的新令牌，保持后续请求签名有效。"""
    if "set-cookie" not in response.headers:
        return cookies_str

    updates = {}
    for raw in response.headers.getall("set-cookie", []):
        pair = raw.split(";", 1)[0].strip()
        if "=" not in pair:
            continue
        key, value = pair.split("=", 1)
        if key in ("_m_h5_tk", "_m_h5_tk_enc"):
            updates[key] = value

    if not updates:
        return cookies_str
    try:
        current = trans_cookies(cookies_str) if cookies_str else {}
    except ValueError:
        current = {}
    current.update(updates)
    return "; ".join(f"{k}={v}" for k, v in current.items())


def _persist_cookie_if_changed(db, cookie_id: str, initial: str, latest: str) -> None:
    if not latest or latest == initial:
        return
    try:
        with db.lock:
            c = db.conn.cursor()
            c.execute("UPDATE cookies SET value = ? WHERE id = ?", (latest, cookie_id))
            db.conn.commit()
    except Exception as exc:
        logger.warning(f"【{cookie_id}】擦亮后回写 Cookie 失败: {exc}")


async def polish_account_items(
    cookie_id: str,
    cookies_str: str,
    item_ids: Optional[List[str]] = None,
    interval: float = 10,
    db=None,
) -> Dict[str, Any]:
    """批量擦亮账号下的在售商品（仅擦亮 listing_status='on_sale' 的商品，接入风控熔断守卫）。

    Args:
        item_ids: 指定商品；为空时自动筛选该账号本地商品库中状态为 ``on_sale`` 的全部在售商品。
        interval: 每次擦亮之间的基准间隔（自动附加随机抖动），避免触发频控。

    Returns:
        ``{"total", "success", "newly_polished", "already_polished", "failed", "details", "cookies_str"}``
    """
    if db is None:
        from app.db_manager import db_manager as db

    empty = {
        "total": 0,
        "success": 0,
        "newly_polished": 0,
        "already_polished": 0,
        "skipped_new": 0,
        "failed": 0,
        "details": [],
        "cookies_str": cookies_str,
    }
    if not cookies_str:
        return empty

    items = db.get_items_by_cookie(cookie_id) or []
    created_at = {str(i["item_id"]): i.get("published_at") or i.get("created_at") for i in items}
    if item_ids is None:
        item_ids = [
            str(i.get("item_id"))
            for i in items
            if i.get("item_id") and str(i.get("listing_status") or "on_sale") == "on_sale"
        ]

    if not item_ids:
        logger.info(f"【{cookie_id}】没有处于在售状态的可擦亮商品")
        return empty

    newly_polished = 0
    already_polished = 0
    skipped_new = 0
    failed = 0
    details: List[Dict[str, Any]] = []
    aborted_by_risk = False
    aborted_by_offline = False

    async with aiohttp.ClientSession() as session:
        for index, item_id in enumerate(item_ids):
            async def call_polish():
                nonlocal cookies_str
                latest = db.get_cookie(cookie_id) or cookies_str
                result = await polish_item(session, latest, item_id)
                cookies_str = result["cookies_str"]
                _persist_cookie_if_changed(db, cookie_id, latest, cookies_str)
                message = result["message"]
                if is_risk_control_error(message):
                    raise RuntimeError(message)
                return result

            try:
                result = await guarded_call(cookie_id, call_polish)
            except RiskControlBlocked:
                aborted_by_risk = True
                break
            except RuntimeError as exc:
                if not is_risk_control_error(exc):
                    raise
                failed += 1
                aborted_by_risk = True
                details.append({
                    "item_id": item_id,
                    "success": False,
                    "already_polished": False,
                    "skipped_new": False,
                    "message": str(exc),
                })
                break

            msg = result["message"]
            skip = not result["success"] and (result.get("skipped_new") or is_new_item_skip(msg, created_at.get(item_id)))
            if result["success"]:
                if result.get("already_polished"):
                    already_polished += 1
                else:
                    newly_polished += 1
            elif skip:
                skipped_new += 1
                logger.info(f"【{cookie_id}】商品 {item_id} 新发免擦亮: {msg}")
            else:
                failed += 1
                logger.warning(f"【{cookie_id}】商品 {item_id} 擦亮失败: {msg}")
            details.append({
                "item_id": item_id,
                "success": result["success"],
                "already_polished": bool(result.get("already_polished")),
                "skipped_new": bool(skip),
                "message": msg,
            })
            if "SESSION_EXPIRED" in msg or ("LOGIN" in msg.upper() and "FAIL_SYS" in msg):
                aborted_by_offline = True
                break

            # 平台对擦亮有频控，逐个之间留随机抖动间隔
            if interval and index < len(item_ids) - 1:
                sleep_sec = random.uniform(max(0.5, interval * 0.8), interval * 1.35) if interval >= 1.0 else interval
                await asyncio.sleep(sleep_sec)

    success = newly_polished + already_polished
    logger.info(
        f"【{cookie_id}】商品擦亮完成: 共 {len(item_ids)} 个在售商品，"
        f"新擦亮 {newly_polished}，今日已擦亮 {already_polished}，新发免擦 {skipped_new}，失败 {failed}"
    )
    out = {
        "total": len(item_ids),
        "success": success,
        "newly_polished": newly_polished,
        "already_polished": already_polished,
        "skipped_new": skipped_new,
        "failed": failed,
        "details": details,
        "cookies_str": cookies_str,
    }
    if aborted_by_risk:
        out["aborted_by_risk"] = True
    if aborted_by_offline:
        out["aborted_by_offline"] = True
    return out
