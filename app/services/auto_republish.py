"""商品售出后自动补发同款并续绑自动发货服务。

设计要点：
1. 幂等防重：落表 ``auto_republish_logs``，以 ``UNIQUE(cookie_id, source_order_id)`` 保证同一笔订单绝不重复补发；
2. 延迟保护：成交满 ``auto_republish_delay_minutes``（默认 5 分钟）且未退款/取消才补发，避开秒拍秒退与瞬时风控；
3. 多库存保护：补发前先通过 ``editDetail`` 检查原商品远端状态，若仍为在售且剩余库存 > 0，则跳过不重复上架；
4. 双数据源：优先复用 ``product_catalog`` 预制货盘（标题/正文/高清封面/发货内容），否则回退到 ``editDetail`` + 本地 ``item_info`` 克隆发布；
5. 自动续绑发货：新商品拿到 ``new_item_id`` 后，自动复制原商品的 ``item_delivery_configs`` 与 ``delivery_rules``，确保下一单无缝自动发货；
6. 风控合规：串行执行、单次间隔随机 8~20 秒、受每日上限保护，命中 ``RiskBlockedError`` 立即停止并上抛。
"""

from __future__ import annotations

import asyncio
import random
import re
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from loguru import logger

from app.services import item_publisher
from app.services.item_lifecycle import (
    AccountOfflineError,
    DEFAULT_CAT,
    LifecycleError,
    RiskBlockedError,
    XianyuItemLifecycleService,
)
from app.services.open_api_store import OpenApiStore

SOLD_ORDER_STATUSES = ("pending_ship", "shipped", "completed")
CANCELLED_ORDER_STATUSES = ("cancelled", "refunded", "closed")
MAX_ORDER_LOOKBACK_HOURS = 72

NotifyFn = Callable[[str, str, str, str], Awaitable[int]]


def _parse_db_ts(raw: Any) -> Optional[float]:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _parse_price(raw: Any) -> float:
    if raw is None:
        return 0.0
    m = re.search(r"\d+(?:\.\d{1,2})?", str(raw))
    if not m:
        return 0.0
    try:
        return float(m.group())
    except ValueError:
        return 0.0


def _extract_detail_fields(detail: Dict[str, Any]) -> Dict[str, Any]:
    """从 mtop.idle.pc.idleitem.editDetail 响应里提取可供新发同款的字段。"""
    if not isinstance(detail, dict):
        return {}
    text_dto = detail.get("itemTextDTO") if isinstance(detail.get("itemTextDTO"), dict) else {}
    price_dto = detail.get("itemPriceDTO") if isinstance(detail.get("itemPriceDTO"), dict) else {}
    cat_dto = detail.get("itemCatDTO") if isinstance(detail.get("itemCatDTO"), dict) else {}
    addr_dto = detail.get("itemAddrDTO") if isinstance(detail.get("itemAddrDTO"), dict) else {}
    postage_dto = detail.get("itemPostageDTO") if isinstance(detail.get("itemPostageDTO"), dict) else {}

    raw_title = str(text_dto.get("title") or "").strip()
    raw_desc = str(text_dto.get("desc") or "").strip()
    if raw_title and raw_desc and raw_desc == raw_title and "\n" in raw_title:
        first_line, rest = raw_title.split("\n", 1)
        title = first_line.strip()
        description = rest.strip()
    else:
        title = raw_title.splitlines()[0].strip() if raw_title else ""
        description = raw_desc

    images: List[Dict[str, Any]] = []
    for img in detail.get("imageInfoDOList") or []:
        if not isinstance(img, dict):
            continue
        url = str(img.get("url") or "").strip()
        if not url:
            continue
        images.append({
            "url": url,
            "widthSize": int(img.get("widthSize") or 800),
            "heightSize": int(img.get("heightSize") or 800),
        })

    category: Optional[Dict[str, Any]] = None
    if cat_dto.get("catId") or cat_dto.get("channelCatId"):
        category = {
            "cat_id": str(cat_dto.get("catId") or DEFAULT_CAT["cat_id"]),
            "channel_cat_id": str(cat_dto.get("channelCatId") or DEFAULT_CAT["channel_cat_id"]),
            "cat_name": str(cat_dto.get("catName") or DEFAULT_CAT["cat_name"]),
            "leaf_id": str(cat_dto.get("leafId") or cat_dto.get("catId") or DEFAULT_CAT["leaf_id"]),
            "sp_biz_type": str(cat_dto.get("spBizType") or DEFAULT_CAT["sp_biz_type"]),
        }

    location: Optional[Dict[str, Any]] = None
    if addr_dto.get("city") or addr_dto.get("prov"):
        location = {
            "area": addr_dto.get("area"),
            "city": addr_dto.get("city"),
            "division_id": addr_dto.get("divisionId"),
            "gps": addr_dto.get("gps"),
            "poi_id": addr_dto.get("poiId"),
            "poi_name": addr_dto.get("poiName"),
            "prov": addr_dto.get("prov"),
        }

    item_status = detail.get("itemStatus")
    try:
        quantity = int(detail.get("quantity") or 0)
    except (TypeError, ValueError):
        quantity = 0

    return {
        "item_status": str(item_status) if item_status is not None else "",
        "quantity": quantity,
        "title": title,
        "description": description,
        "price": _parse_price(price_dto.get("soldPrice")),
        "orig_price": _parse_price(price_dto.get("origPrice")),
        "images": images,
        "category": category,
        "location": location,
        "free_shipping": bool(postage_dto.get("canFreeShipping", True)),
    }


class AutoRepublishService:
    """监听已售出订单，按账号策略自动补发同款商品并继承自动发货规则。"""

    def __init__(
        self,
        db,
        store: OpenApiStore,
        lifecycle: XianyuItemLifecycleService,
        notify: Optional[NotifyFn] = None,
    ):
        self.db = db
        self.store = store
        self.lifecycle = lifecycle
        self.notify = notify

    def ensure_table(self) -> None:
        with self.db.lock:
            self.db.conn.execute(
                """CREATE TABLE IF NOT EXISTS auto_republish_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cookie_id TEXT NOT NULL,
                    source_order_id TEXT NOT NULL,
                    source_item_id TEXT NOT NULL,
                    new_item_id TEXT DEFAULT '',
                    title TEXT DEFAULT '',
                    price REAL DEFAULT 0,
                    source_type TEXT DEFAULT '',
                    delivery_bound INTEGER DEFAULT 0,
                    status TEXT DEFAULT 'success',
                    error TEXT DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(cookie_id, source_order_id)
                )"""
            )
            self.db.conn.commit()

    def count_today(self, cookie_id: str) -> int:
        self.ensure_table()
        with self.db.lock:
            row = self.db.conn.execute(
                "SELECT COUNT(*) FROM auto_republish_logs "
                "WHERE cookie_id=? AND status='success' "
                "AND date(created_at, 'localtime') = date('now', 'localtime')",
                (str(cookie_id),),
            ).fetchone()
        return int(row[0] or 0) if row else 0

    def _record_log(
        self,
        cookie_id: str,
        source_order_id: str,
        source_item_id: str,
        *,
        new_item_id: str = "",
        title: str = "",
        price: float = 0.0,
        source_type: str = "",
        delivery_bound: bool = False,
        status: str = "success",
        error: str = "",
    ) -> None:
        self.ensure_table()
        with self.db.lock:
            self.db.conn.execute(
                """INSERT OR REPLACE INTO auto_republish_logs
                   (cookie_id, source_order_id, source_item_id, new_item_id, title, price,
                    source_type, delivery_bound, status, error, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)""",
                (
                    str(cookie_id),
                    str(source_order_id),
                    str(source_item_id),
                    str(new_item_id or ""),
                    str(title or "")[:120],
                    float(price or 0.0),
                    str(source_type or ""),
                    1 if delivery_bound else 0,
                    str(status),
                    str(error or "")[:400],
                ),
            )
            self.db.conn.commit()

    def find_candidates(
        self,
        cookie_id: str,
        cfg: Dict[str, Any],
        *,
        now_ts: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """查找满足补发条件的已售出订单。"""
        self.ensure_table()
        wall_now = now_ts if now_ts is not None else time.time()
        delay_sec = max(0, int(cfg.get("auto_republish_delay_minutes", 5))) * 60
        max_age_sec = MAX_ORDER_LOOKBACK_HOURS * 3600

        with self.db.lock:
            rows = self.db.conn.execute(
                """SELECT o.order_id, o.item_id, o.order_status, o.system_shipped, o.amount,
                          COALESCE(NULLIF(TRIM(o.created_at), ''), o.updated_at) AS effective_ts
                   FROM orders o
                   WHERE o.cookie_id = ?
                     AND o.item_id IS NOT NULL AND o.item_id != ''
                     AND (o.order_status IN ('pending_ship', 'shipped', 'completed') OR o.system_shipped = 1)
                     AND COALESCE(o.order_status, '') NOT IN ('cancelled', 'refunded', 'closed')
                     AND NOT EXISTS (
                         SELECT 1 FROM auto_republish_logs l
                         WHERE l.cookie_id = o.cookie_id AND l.source_order_id = o.order_id
                     )
                   ORDER BY effective_ts ASC""",
                (str(cookie_id),),
            ).fetchall()

        candidates: List[Dict[str, Any]] = []
        seen_items: set[str] = set()
        for r in rows:
            order_id, item_id, status, system_shipped, amount, created_at = r
            ts = _parse_db_ts(created_at)
            if ts is None:
                continue
            age = wall_now - ts
            if age < delay_sec or age > max_age_sec:
                continue
            item_id_str = str(item_id).strip()
            if not item_id_str or item_id_str in seen_items:
                continue
            seen_items.add(item_id_str)
            candidates.append({
                "order_id": str(order_id),
                "item_id": item_id_str,
                "order_status": str(status or ""),
                "system_shipped": bool(system_shipped),
                "amount": str(amount or ""),
                "created_at": str(created_at or ""),
            })
        return candidates

    def clone_delivery_bindings(
        self,
        cookie_id: str,
        source_item_id: str,
        new_item_id: str,
        title: str,
    ) -> bool:
        """将原商品的自动发货配置（新版 item_delivery_configs 与旧版 delivery_rules）复制到新商品。"""
        bound = False
        owner = self.db.get_cookie_owner_user(cookie_id)

        # 1. 复制新版商品级发货配置（支持单规格与多规格）
        if owner is not None and hasattr(self.db, "get_item_delivery_config"):
            try:
                src_cfg = self.db.get_item_delivery_config(owner, cookie_id, str(source_item_id))
                if src_cfg and src_cfg.get("variants"):
                    variants = []
                    for v in src_cfg["variants"]:
                        if not v.get("card_id"):
                            continue
                        variants.append({
                            "display_name": v.get("display_name") or "默认规格",
                            "spec_name": v.get("spec_name") or "",
                            "spec_value": v.get("spec_value") or "",
                            "card_id": v["card_id"],
                            "delivery_count": int(v.get("delivery_count") or 1),
                            "enabled": bool(v.get("enabled", True)),
                            "binding_enabled": bool(v.get("binding_enabled", True)),
                        })
                    if variants:
                        self.db.save_item_delivery_config(
                            user_id=owner,
                            cookie_id=cookie_id,
                            item_id=str(new_item_id),
                            enabled=bool(src_cfg.get("enabled", True)),
                            is_multi_spec=bool(src_cfg.get("is_multi_spec", False)),
                            variants=variants,
                        )
                        bound = True
            except Exception as exc:
                logger.warning(f"【{cookie_id}】复制 item_delivery_configs ({source_item_id}->{new_item_id}) 失败: {exc}")

        # 2. 复制旧版 delivery_rules（按 item_id 精准绑定）
        try:
            with self.db.lock:
                src_rules = self.db.conn.execute(
                    """SELECT keyword, card_id, delivery_count, enabled, description, user_id
                       FROM delivery_rules
                       WHERE cookie_id = ? AND item_id = ? AND enabled = 1""",
                    (str(cookie_id), str(source_item_id)),
                ).fetchall()
                existing_cards = {
                    int(r[0])
                    for r in self.db.conn.execute(
                        "SELECT card_id FROM delivery_rules WHERE cookie_id = ? AND item_id = ?",
                        (str(cookie_id), str(new_item_id)),
                    ).fetchall()
                }
            for kw, card_id, delivery_count, enabled, desc, rule_uid in src_rules:
                if int(card_id) in existing_cards:
                    bound = True
                    continue
                self.db.create_delivery_rule(
                    keyword=kw or title,
                    card_id=int(card_id),
                    delivery_count=int(delivery_count or 1),
                    enabled=bool(enabled),
                    description=f"售出补发继承自 {source_item_id}" if not desc else f"{desc} (继承自 {source_item_id})",
                    user_id=rule_uid or owner or 1,
                    cookie_id=str(cookie_id),
                    item_id=str(new_item_id),
                )
                bound = True
        except Exception as exc:
            logger.warning(f"【{cookie_id}】复制 delivery_rules ({source_item_id}->{new_item_id}) 失败: {exc}")

        return bound

    async def _fetch_remote_detail(self, cookie_id: str, item_id: str) -> Optional[Dict[str, Any]]:
        try:
            data = await self.lifecycle.mtop(
                cookie_id, "mtop.idle.pc.idleitem.editDetail", "1.0", {"itemId": str(item_id)}
            )
            return _extract_detail_fields(data)
        except (RiskBlockedError, AccountOfflineError):
            raise
        except Exception as exc:
            logger.debug(f"【{cookie_id}】查询原商品 editDetail({item_id}) 跳过: {exc}")
            return None

    async def _republish_one(self, cookie_id: str, cand: Dict[str, Any]) -> Dict[str, Any]:
        order_id = cand["order_id"]
        source_item_id = cand["item_id"]

        # 1. 先检查远端是否仍在售（例如多库存商品尚未卖空，避免重复上架）
        remote = await self._fetch_remote_detail(cookie_id, source_item_id)
        if remote and remote.get("item_status") == "0" and int(remote.get("quantity") or 0) > 0:
            self._record_log(
                cookie_id, order_id, source_item_id,
                title=remote.get("title", ""),
                price=remote.get("price", 0.0),
                source_type="remote_check",
                status="skipped",
                error="原商品仍有剩余库存且在售，无需补发",
            )
            return {
                "order_id": order_id,
                "source_item_id": source_item_id,
                "status": "skipped",
                "reason": "still_on_sale",
            }

        # 2. 路径 A：优先复用货盘预制条目（含完整标题、正文、预制封面与发货内容）
        catalog_entry = self.store.find_catalog_by_item_id(cookie_id, source_item_id)
        if catalog_entry:
            out = await item_publisher.publish_prepared_catalog_entry(
                self.lifecycle, self.store, self.db, catalog_entry
            )
            new_item_id = str(out["item_id"])
            title = out.get("final_title") or catalog_entry.get("prepared_title") or catalog_entry.get("raw_title") or ""
            price = float(catalog_entry.get("price") or 0.0)
            # 更新货盘关联到最新在售商品，支持后续连续售出继续自动补发
            self.store.update_catalog_status(catalog_entry["id"], "published", new_item_id)
            bound_extra = self.clone_delivery_bindings(cookie_id, source_item_id, new_item_id, title)
            bound = bool(out.get("delivery_bound")) or bound_extra
            self._record_log(
                cookie_id, order_id, source_item_id,
                new_item_id=new_item_id,
                title=title,
                price=price,
                source_type="catalog",
                delivery_bound=bound,
                status="success",
            )
            return {
                "order_id": order_id,
                "source_item_id": source_item_id,
                "new_item_id": new_item_id,
                "title": title,
                "price": price,
                "source_type": "catalog",
                "delivery_bound": bound,
                "status": "success",
            }

        # 3. 路径 B：非货盘商品，使用 editDetail + 本地 item_info 克隆发布
        local_item = self.db.get_item_info(cookie_id, source_item_id) or {}
        title = (remote or {}).get("title") or local_item.get("item_title") or ""
        description = (remote or {}).get("description") or local_item.get("item_detail") or local_item.get("item_description") or title
        price = (remote or {}).get("price") or _parse_price(local_item.get("item_price")) or _parse_price(cand.get("amount"))
        images = list((remote or {}).get("images") or [])
        if not images and local_item.get("item_image"):
            raw_img = str(local_item["item_image"]).strip()
            if raw_img:
                images = [await self.lifecycle.upload_item_image(cookie_id, raw_img)]

        if not title or price <= 0 or not images:
            reason = "原商品缺少完整标题/价格/图片信息，无法自动克隆补发"
            self._record_log(
                cookie_id, order_id, source_item_id,
                title=title,
                price=price,
                source_type="clone",
                status="failed",
                error=reason,
            )
            return {
                "order_id": order_id,
                "source_item_id": source_item_id,
                "status": "failed",
                "error": reason,
            }

        location = (remote or {}).get("location") or item_publisher.default_location(self.db)
        spec = {
            "title": title,
            "description": description,
            "price": price,
            "orig_price": (remote or {}).get("orig_price") or 0,
            "quantity": 1,
            "free_shipping": (remote or {}).get("free_shipping", True),
            "category": (remote or {}).get("category") or DEFAULT_CAT,
            "location": location,
            "images": images,
        }
        pub = await self.lifecycle.publish_item(cookie_id, spec)
        new_item_id = str(pub["item_id"])
        bound = self.clone_delivery_bindings(cookie_id, source_item_id, new_item_id, title)
        self._record_log(
            cookie_id, order_id, source_item_id,
            new_item_id=new_item_id,
            title=title,
            price=price,
            source_type="clone",
            delivery_bound=bound,
            status="success",
        )
        return {
            "order_id": order_id,
            "source_item_id": source_item_id,
            "new_item_id": new_item_id,
            "title": title,
            "price": price,
            "source_type": "clone",
            "delivery_bound": bound,
            "status": "success",
        }

    async def process_account(
        self,
        cookie_id: str,
        cfg: Dict[str, Any],
        *,
        dry_run: bool = False,
        now_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        """巡检单个账号的已售出订单并串行补发同款。"""
        if not cfg.get("auto_republish_enabled") and not dry_run:
            return {"enabled": False, "candidates": 0, "republished": 0, "details": []}

        daily_limit = max(1, int(cfg.get("auto_republish_daily_limit", 10)))
        done_today = self.count_today(cookie_id)
        remaining = max(0, daily_limit - done_today)
        candidates = self.find_candidates(cookie_id, cfg, now_ts=now_ts)

        if dry_run or not candidates or remaining <= 0:
            return {
                "enabled": bool(cfg.get("auto_republish_enabled")),
                "dry_run": dry_run,
                "done_today": done_today,
                "daily_limit": daily_limit,
                "candidates": len(candidates),
                "republished": 0,
                "details": candidates[:remaining] if remaining > 0 else [],
            }

        batch = candidates[:remaining]
        republished = 0
        details: List[Dict[str, Any]] = []
        for idx, cand in enumerate(batch):
            try:
                res = await self._republish_one(cookie_id, cand)
                details.append(res)
                if res.get("status") == "success":
                    republished += 1
                    logger.info(
                        f"【{cookie_id}】售出自动补发成功: 订单={cand['order_id']} "
                        f"原商品={cand['item_id']} -> 新商品={res['new_item_id']} "
                        f"(续绑发货={res.get('delivery_bound')})"
                    )
                    if self.notify:
                        await self.notify(
                            cookie_id,
                            "auto_republish",
                            "商品售出已自动补发同款",
                            f"原商品 {cand['item_id']}（订单 {cand['order_id']}）售出后，"
                            f"已自动补发新商品 {res['new_item_id']}（《{res.get('title', '')[:30]}》），"
                            f"自动发货规则{'已续绑' if res.get('delivery_bound') else '未检测到原规则'}。",
                        )
            except (RiskBlockedError, AccountOfflineError):
                raise
            except LifecycleError as exc:
                logger.warning(f"【{cookie_id}】售出补发失败（订单 {cand['order_id']}）: {exc}")
                self._record_log(
                    cookie_id, cand["order_id"], cand["item_id"],
                    status="failed", error=str(exc),
                )
                details.append({
                    "order_id": cand["order_id"],
                    "source_item_id": cand["item_id"],
                    "status": "failed",
                    "error": str(exc),
                })
            except Exception as exc:
                logger.error(f"【{cookie_id}】售出补发异常（订单 {cand['order_id']}）: {exc}")
                self._record_log(
                    cookie_id, cand["order_id"], cand["item_id"],
                    status="failed", error=str(exc),
                )
                details.append({
                    "order_id": cand["order_id"],
                    "source_item_id": cand["item_id"],
                    "status": "failed",
                    "error": str(exc),
                })
            if idx < len(batch) - 1:
                await asyncio.sleep(random.uniform(8, 20))

        return {
            "enabled": True,
            "dry_run": False,
            "done_today": done_today + republished,
            "daily_limit": daily_limit,
            "candidates": len(candidates),
            "republished": republished,
            "details": details,
        }

    def list_logs(self, cookie_id: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        self.ensure_table()
        with self.db.lock:
            if cookie_id:
                rows = self.db.conn.execute(
                    """SELECT id, cookie_id, source_order_id, source_item_id, new_item_id,
                              title, price, source_type, delivery_bound, status, error, created_at
                       FROM auto_republish_logs
                       WHERE cookie_id = ? ORDER BY id DESC LIMIT ?""",
                    (str(cookie_id), limit),
                ).fetchall()
            else:
                rows = self.db.conn.execute(
                    """SELECT id, cookie_id, source_order_id, source_item_id, new_item_id,
                              title, price, source_type, delivery_bound, status, error, created_at
                       FROM auto_republish_logs
                       ORDER BY id DESC LIMIT ?""",
                    (limit,),
                ).fetchall()
        return [
            {
                "id": r[0],
                "cookie_id": r[1],
                "source_order_id": r[2],
                "source_item_id": r[3],
                "new_item_id": r[4],
                "title": r[5],
                "price": r[6],
                "source_type": r[7],
                "delivery_bound": bool(r[8]),
                "status": r[9],
                "error": r[10],
                "created_at": str(r[11] or ""),
            }
            for r in rows
        ]
