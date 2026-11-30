"""网盘发货链接保守预检与巡检。"""

import asyncio
import random
import re
from datetime import datetime, timedelta
from urllib.parse import urlparse

import aiohttp

URL_PATTERN = re.compile(r"https?://[^\s<>\]\[）)】]+", re.IGNORECASE)
DEAD_MARKERS = (
    "啊哦，你来晚了", "分享的文件已经被取消", "该分享文件已过期",
    "分享已取消", "文件不存在", "已过期",
)
CAPTCHA_MARKERS = ("验证码", "安全验证", "访问验证", "captcha", "人机验证")


def extract_links(text):
    links = []
    for match in URL_PATTERN.findall(text or ""):
        url = match.rstrip(".,，。；;")
        host = (urlparse(url).hostname or "").lower()
        if host == "pan.baidu.com" or host.endswith(".pan.baidu.com"):
            links.append((url, "baidu"))
        elif host in {"pan.quark.cn", "pan.quark.com"}:
            links.append((url, "quark"))
        elif host == "alipan.com" or host.endswith(".alipan.com") or host == "aliyundrive.com" or host.endswith(".aliyundrive.com"):
            links.append((url, "aliyun"))
    return links


async def check_share(session, url, provider, timeout=10):
    try:
        async with session.get(url, allow_redirects=True, timeout=aiohttp.ClientTimeout(total=timeout)) as response:
            text = (await response.text(errors="replace"))[:500_000]
            folded = text.lower()
            if any(marker.lower() in folded for marker in CAPTCHA_MARKERS) or response.status in (403, 429, 503):
                return "unknown"
            if response.url.path.rstrip("/").endswith("/error") or any(marker in text for marker in DEAD_MARKERS):
                return "dead"
            if response.status == 200 and (
                provider == "baidu" and any(marker in text for marker in ("请输入提取码", "init", "百度网盘"))
                or provider == "quark" and any(marker in text for marker in ("夸克网盘", "分享文件", "提取码"))
                or provider == "aliyun" and any(marker in text for marker in ("阿里云盘", "分享文件", "提取码"))
            ):
                return "alive"
    except (aiohttp.ClientError, asyncio.TimeoutError):
        pass
    return "unknown"


async def check_delivery_content(text, *, session=None):
    links = extract_links(text)
    if not links:
        return {"status": "not_applicable", "links": []}
    own_session = session is None
    if own_session:
        session = aiohttp.ClientSession(headers={"User-Agent": "Mozilla/5.0"})
    try:
        results = []
        for index, (url, provider) in enumerate(links):
            if index:
                await asyncio.sleep(random.uniform(2, 4))
            results.append({"url": url, "provider": provider, "status": await check_share(session, url, provider)})
        statuses = [item["status"] for item in results]
        status = "dead" if "dead" in statuses else "unknown" if "unknown" in statuses else "alive"
        return {"status": status, "links": results}
    finally:
        if own_session:
            await session.close()


async def check_open_delivery_content(text, *, session=None):
    result = await check_delivery_content(text, session=session)
    return {**result, "links": [{k: value for k, value in link.items() if k != "url"} for link in result["links"]]}


async def refresh_delivery_rules(db, lifecycle, cookie_id, *, auto_downshelf=False, notify=None, now=None, interval_hours=24):
    rules = db.get_all_delivery_rules()
    rules = [rule for rule in rules if rule.get("enabled") and rule.get("cookie_id") == cookie_id and rule.get("item_id")]
    report = {"checked": 0, "dead": 0, "unknown": 0, "downshelved": 0}
    with db.lock, db.conn:
        db.conn.execute("""CREATE TABLE IF NOT EXISTS delivery_link_checks (
            rule_id INTEGER PRIMARY KEY, cookie_id TEXT NOT NULL, item_id TEXT,
            status TEXT NOT NULL, result_json TEXT NOT NULL, checked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
    for index, rule in enumerate(rules):
        with db.lock:
            cursor = db.conn.execute("SELECT checked_at FROM delivery_link_checks WHERE rule_id=?", (rule["id"],))
            checked_at = cursor.fetchone()[0]
        if checked_at:
            try:
                checked = datetime.fromisoformat(str(checked_at))
                if checked.tzinfo is None:
                    checked = checked.replace(tzinfo=now.tzinfo if now and now.tzinfo else None)
                current = now or datetime.now(checked.tzinfo)
                if current - checked < timedelta(hours=interval_hours):
                    continue
            except (ValueError, TypeError):
                pass
        if index:
            await asyncio.sleep(random.uniform(2, 4))
        card = db.get_card_by_id(rule["card_id"])
        content = " ".join(str((card or {}).get(key) or "") for key in ("text_content", "data_content"))
        result = await check_delivery_content(content)
        import json
        with db.lock, db.conn:
            db.conn.execute(
                """INSERT INTO delivery_link_checks(rule_id,cookie_id,item_id,status,result_json)
                   VALUES(?,?,?,?,?) ON CONFLICT(rule_id) DO UPDATE SET status=excluded.status,
                   result_json=excluded.result_json, checked_at=CURRENT_TIMESTAMP""",
                (rule["id"], cookie_id, rule["item_id"], result["status"], json.dumps(result, ensure_ascii=False)),
            )
        report["checked"] += 1
        report[result["status"]] = report.get(result["status"], 0) + (1 if result["status"] in ("dead", "unknown") else 0)
        if result["status"] != "dead":
            continue
        if auto_downshelf:
            try:
                await lifecycle.downshelf_item(cookie_id, rule["item_id"])
                report["downshelved"] += 1
            except Exception:
                logger.exception("网盘死链后自动下架失败")
        if notify:
            await notify(cookie_id, "dead_link", "检测到自动发货网盘死链", f"商品 {rule['item_id']} 的发货链接可能已失效")
    return report


def list_delivery_link_statuses(db, cookie_id):
    with db.lock, db.conn:
        db.conn.execute("""CREATE TABLE IF NOT EXISTS delivery_link_checks (
            rule_id INTEGER PRIMARY KEY, cookie_id TEXT NOT NULL, item_id TEXT,
            status TEXT NOT NULL, result_json TEXT NOT NULL, checked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
        rows = db.conn.execute(
            """SELECT c.item_id, i.item_title, c.status, c.checked_at
               FROM delivery_link_checks c LEFT JOIN item_info i
                 ON i.cookie_id=c.cookie_id AND i.item_id=c.item_id
               WHERE c.cookie_id=? ORDER BY c.checked_at DESC""",
            (cookie_id,),
        ).fetchall()
    result = {}
    for item_id, title, status, checked_at in rows:
        result.setdefault(str(item_id), {"item_id": str(item_id), "title": title or "", "status": status, "checked_at": checked_at})
    return list(result.values())


async def run_delivery_check(texts):
    results = []
    for text in texts:
        results.append(await check_open_delivery_content(text))
    return results
