"""商品指标采样与新品审核止损。"""

import asyncio
import random
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from loguru import logger

from app.services.item_lifecycle import AccountOfflineError, LifecycleError, RiskBlockedError

SHOP_TIMEZONE = ZoneInfo("Asia/Shanghai")
ACTIVE_STATUSES = ("on_sale", "audit_blocked")


def shop_now() -> datetime:
    return datetime.now(SHOP_TIMEZONE)


def record_metrics(db, cookie_id, item, detail, today, audit_due):
    status = detail.get("item_status")
    try:
        status = int(str(status))
    except ValueError:
        status = None
    if status is None and all(detail.get(key) is None for key in ("browse_count", "want_count")):
        return False
    with db.lock, db.conn:
        cursor = db.conn.execute(
            """UPDATE item_info
               SET browse_count=COALESCE(?, browse_count), want_count=COALESCE(?, want_count),
                   remote_item_status=COALESCE(?, remote_item_status), metrics_updated_at=CURRENT_TIMESTAMP,
                   listing_status=COALESCE(?, listing_status),
                   audit_checked_at=CASE WHEN ? THEN CURRENT_TIMESTAMP ELSE audit_checked_at END
               WHERE cookie_id=? AND item_id=? AND listing_status=?""",
            (detail.get("browse_count"), detail.get("want_count"), status,
             detail["listing_status"] if status is not None else None,
             audit_due and status is not None and status != -9,
             cookie_id, item["item_id"], item["listing_status"]),
        )
        if not cursor.rowcount:
            return False
        db.conn.execute(
            """INSERT INTO item_metrics_snapshots
                 (cookie_id, item_id, browse_count, want_count, item_status, recorded_date)
               SELECT cookie_id, item_id, browse_count, want_count, ?, ? FROM item_info
               WHERE cookie_id=? AND item_id=?
               ON CONFLICT(cookie_id, item_id, recorded_date) DO UPDATE SET
                 browse_count=excluded.browse_count, want_count=excluded.want_count,
                 item_status=COALESCE(excluded.item_status, item_metrics_snapshots.item_status),
                 created_at=CURRENT_TIMESTAMP""",
            (status, today, cookie_id, item["item_id"]),
        )
        return True


def metrics_overview(db, cookie_id, today=None):
    date = (today or shop_now().date()).isoformat()
    with db.lock:
        cursor = db.conn.execute(
            """SELECT i.item_id, i.item_title AS title, i.listing_status,
                      i.browse_count, i.want_count, i.remote_item_status, i.metrics_updated_at,
                      CASE WHEN t.id IS NOT NULL AND p.id IS NOT NULL
                           THEN MAX(t.browse_count-p.browse_count, 0) END AS browse_today,
                      CASE WHEN t.id IS NOT NULL AND p.id IS NOT NULL
                           THEN MAX(t.want_count-p.want_count, 0) END AS want_today
               FROM item_info i
               LEFT JOIN item_metrics_snapshots t
                 ON t.cookie_id=i.cookie_id AND t.item_id=i.item_id AND t.recorded_date=?
               LEFT JOIN item_metrics_snapshots p ON p.id=(
                   SELECT id FROM item_metrics_snapshots
                   WHERE cookie_id=i.cookie_id AND item_id=i.item_id AND recorded_date<?
                   ORDER BY recorded_date DESC LIMIT 1)
               WHERE i.cookie_id=?
               ORDER BY i.browse_count DESC, i.want_count DESC, i.item_id""",
            (date, date, cookie_id),
        )
        columns = [column[0] for column in cursor.description]
        items = [dict(zip(columns, row)) for row in cursor.fetchall()]
    active = [item for item in items if item["listing_status"] in ACTIVE_STATUSES]
    return {
        "items": items,
        "on_sale": sum(item["listing_status"] == "on_sale" for item in active),
        "audit_blocked": sum(item["listing_status"] == "audit_blocked" for item in active),
        "total_browse": sum(item["browse_count"] or 0 for item in active),
        "total_want": sum(item["want_count"] or 0 for item in active),
        "browse_today": sum(item["browse_today"] or 0 for item in active),
        "want_today": sum(item["want_today"] or 0 for item in active),
    }


class ItemMetricsMonitor:
    def __init__(self, db, store, lifecycle, notify):
        self.db, self.store, self.lifecycle, self.notify = db, store, lifecycle, notify

    async def refresh(self, cookie_id, cfg, *, full=True, now=None):
        now = now or shop_now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=SHOP_TIMEZONE)
        delay = cfg["audit_check_minutes"]
        cutoff = (now - timedelta(minutes=delay)).timestamp()
        with self.db.lock:
            cursor = self.db.conn.execute(
                    """SELECT item_id, listing_status,
                              (audit_checked_at IS NULL
                               AND strftime('%s', published_at) <= ?) AS audit_due
                       FROM item_info WHERE cookie_id=? AND listing_status IN ('on_sale', 'audit_blocked')
                       ORDER BY audit_due DESC, item_id""",
                (str(int(cutoff)), cookie_id),
            )
            items = [dict(zip(("item_id", "listing_status", "audit_due"), row)) for row in cursor]
        if not full:
            items = [item for item in items if item["audit_due"]]
        report = {"checked": 0, "audit_blocked": 0, "downshelved": 0, "failed": 0}
        for index, item in enumerate(items):
            if index:
                await asyncio.sleep(random.uniform(4, 9))
            item_id = item["item_id"]
            try:
                detail = await self.lifecycle.get_remote_item_detail(cookie_id, item_id, sync_local=False)
                day = (now if now is not None else shop_now()).date().isoformat()
                if not record_metrics(self.db, cookie_id, item, detail, day, item["audit_due"]):
                    report["failed"] += 1
                    continue
                report["checked"] += 1
                if detail["listing_status"] != "audit_blocked":
                    continue
                report["audit_blocked"] += 1
                downshelved = False
                try:
                    if item["audit_due"] and cfg["auto_downshelf_audit_blocked"]:
                        await asyncio.sleep(random.uniform(8, 15))
                        current = self.db.get_item_info(cookie_id, item_id)
                        if current and current["listing_status"] == "audit_blocked":
                            await self.lifecycle.downshelf_item(cookie_id, item_id)
                            downshelved = True
                            report["downshelved"] += 1
                finally:
                    if item["audit_due"] and (downshelved or not cfg["auto_downshelf_audit_blocked"]):
                        self.finish_audit(cookie_id, item_id, downshelved)
                    label = "已自动下架" if downshelved else "请检查商品详情"
                    await self.notify(cookie_id, "audit_blocked", "商品被闲鱼限制曝光", f"商品 {item_id}，{label}")
            except (AccountOfflineError, RiskBlockedError):
                raise
            except LifecycleError:
                report["failed"] += 1
                logger.warning(f"【{cookie_id}】商品 {item_id} 指标巡检失败")
        return report

    def finish_audit(self, cookie_id, item_id, downshelved):
        with self.db.lock, self.db.conn:
            self.db.conn.execute(
                "UPDATE item_info SET audit_checked_at=CURRENT_TIMESTAMP WHERE cookie_id=? AND item_id=?",
                (cookie_id, item_id),
            )
            if downshelved:
                self.db.conn.execute(
                    "UPDATE product_catalog SET error=? WHERE cookie_id=? AND item_id=?",
                    ("闲鱼限制曝光（itemStatus=-9），已自动下架", cookie_id, item_id),
                )
