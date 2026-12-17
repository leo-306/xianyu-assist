"""询单未拍买家单次温和自动跟进服务（CONV-1）。

防骚扰硬约束（见 docs/PHASE2_ROADMAP_SPEC.md）：
1. 默认关闭（``followup_enabled=False``），由卖家按账号显式开启；
2. 仅在白天免打扰窗口（默认 ``09:00 ~ 22:30``）触发；
3. 仅针对最新一条咨询距今 ``delay_minutes ~ max_age_minutes``（默认 ``20~90 分钟``）的会话；
4. 买家在 ``orders`` 表中存在任何对应订单时绝不触发；
5. 买家最后一句命中拒绝词（如“不要了/算了/太贵/已买/骗子”）时绝不触发；
6. 同一 ``(cookie_id, chat_id)`` 在 ``cooldown_days``（默认 7 天）内严格最多发送 1 次，落表持久化防重。
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

from loguru import logger

DEFAULT_FOLLOWUP_TEMPLATE = (
    "亲，您刚咨询的《{item_title}》整理得很完整且附带说明文档，"
    "拍下后系统24小时自动秒发网盘链接哦，有疑问随时喊我~"
)
DEFAULT_FOLLOWUP_FALLBACK = (
    "亲，您刚看中的资料整理得很完整且附带说明文档，"
    "拍下后系统24小时自动秒发网盘链接哦，有疑问随时喊我~"
)
DEFAULT_REJECT_KEYWORDS = (
    "不要了", "算了", "太贵", "已买", "不需要", "骗子", "举报", "投诉", "不买了", "不用了", "不用",
)

SenderCallable = Callable[[str, str, str, str, str], Awaitable[bool]]


def _hhmm_to_minutes(hhmm: str) -> int:
    h, m = str(hhmm or "09:00").split(":")
    return int(h) * 60 + int(m)


def _parse_db_ts(raw: Any) -> Optional[float]:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            # SQLite CURRENT_TIMESTAMP 为 UTC 时间
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


async def default_ws_sender(cookie_id: str, chat_id: str, buyer_id: str, item_id: str, text: str) -> bool:
    """复用在线 XianyuAutoAsync 实例的 WebSocket 通道发送温和跟进消息。"""
    from app.cookie_manager import manager as cookie_manager

    if not cookie_manager:
        return False
    inst = getattr(cookie_manager, "instances", {}).get(cookie_id)
    if inst is None and hasattr(cookie_manager, "get_instance"):
        inst = cookie_manager.get_instance(cookie_id)
    ws = getattr(inst, "ws", None) if inst else None
    if inst is None or ws is None:
        logger.debug(f"【{cookie_id}】WebSocket 未在线，跳过向 {chat_id} 发送跟进消息")
        return False
    await inst.send_msg(ws, chat_id, buyer_id, text)
    return True


class BuyerFollowupService:
    def __init__(self, db, sender: Optional[SenderCallable] = None):
        self.db = db
        self.sender = sender or default_ws_sender

    def ensure_table(self) -> None:
        with self.db.lock:
            self.db.conn.execute(
                """CREATE TABLE IF NOT EXISTS followup_send_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cookie_id TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    buyer_id TEXT DEFAULT '',
                    item_id TEXT DEFAULT '',
                    message_text TEXT DEFAULT '',
                    sent_at REAL NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(cookie_id, chat_id)
                )"""
            )
            self.db.conn.commit()

    @staticmethod
    def in_window(cfg: Dict[str, Any], now: Optional[datetime] = None) -> bool:
        now = now or datetime.now()
        cur = now.hour * 60 + now.minute
        start = _hhmm_to_minutes(str(cfg.get("followup_window_start") or "09:00"))
        end = _hhmm_to_minutes(str(cfg.get("followup_window_end") or "22:30"))
        return start <= cur < end

    @staticmethod
    def has_rejection(message: str, extra_keywords: Optional[List[str]] = None) -> bool:
        text = str(message or "").strip().lower()
        if not text:
            return False
        kws = list(DEFAULT_REJECT_KEYWORDS) + [str(k).strip().lower() for k in (extra_keywords or []) if str(k).strip()]
        return any(k in text for k in kws)

    def _has_order(self, cookie_id: str, chat_id: str, buyer_id: str) -> bool:
        with self.db.lock:
            c = self.db.conn.cursor()
            c.execute(
                """SELECT 1 FROM orders
                   WHERE cookie_id = ?
                     AND ((chat_id IS NOT NULL AND chat_id != '' AND chat_id = ?)
                       OR (buyer_id IS NOT NULL AND buyer_id != '' AND buyer_id = ?))
                   LIMIT 1""",
                (cookie_id, chat_id, buyer_id),
            )
            return c.fetchone() is not None

    def _in_cooldown(self, cookie_id: str, chat_id: str, cooldown_days: int, now_ts: float) -> bool:
        with self.db.lock:
            row = self.db.conn.execute(
                "SELECT sent_at FROM followup_send_logs WHERE cookie_id=? AND chat_id=?",
                (cookie_id, chat_id),
            ).fetchone()
            if not row:
                return False
            return (now_ts - float(row[0] or 0)) < max(1, int(cooldown_days)) * 86400

    def _record_sent(self, cookie_id: str, chat_id: str, buyer_id: str, item_id: str, text: str, now_ts: float) -> None:
        with self.db.lock:
            self.db.conn.execute(
                """INSERT INTO followup_send_logs(cookie_id, chat_id, buyer_id, item_id, message_text, sent_at)
                   VALUES(?, ?, ?, ?, ?, ?)
                   ON CONFLICT(cookie_id, chat_id) DO UPDATE SET
                       buyer_id=excluded.buyer_id,
                       item_id=excluded.item_id,
                       message_text=excluded.message_text,
                       sent_at=excluded.sent_at,
                       created_at=CURRENT_TIMESTAMP""",
                (cookie_id, chat_id, buyer_id, item_id, text, now_ts),
            )
            self.db.conn.commit()

    def _lookup_item_title(self, cookie_id: str, item_id: str) -> str:
        if not item_id:
            return ""
        with self.db.lock:
            row = self.db.conn.execute(
                "SELECT item_title FROM item_info WHERE cookie_id=? AND item_id=?",
                (cookie_id, item_id),
            ).fetchone()
            return str(row[0] or "").strip() if row else ""

    def render_message(self, cookie_id: str, item_id: str, template: str = "") -> str:
        title = self._lookup_item_title(cookie_id, item_id)
        tpl = (template or "").strip()
        if tpl:
            return tpl.replace("{item_title}", title or "该资料")
        if title:
            short_title = title[:24] + ("…" if len(title) > 24 else "")
            return DEFAULT_FOLLOWUP_TEMPLATE.format(item_title=short_title)
        return DEFAULT_FOLLOWUP_FALLBACK

    def find_candidates(
        self,
        cookie_id: str,
        cfg: Dict[str, Any],
        now: Optional[datetime] = None,
        now_ts: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """筛选满足全部防骚扰硬约束的未拍咨询会话候选列表。"""
        self.ensure_table()
        if not self.in_window(cfg, now):
            return []

        delay_sec = max(1, int(cfg.get("followup_delay_minutes", 20))) * 60
        max_age_sec = max(delay_sec + 60, int(cfg.get("followup_max_age_minutes", 90)) * 60)
        cooldown_days = max(1, int(cfg.get("followup_cooldown_days", 7)))
        extra_reject = [
            x.strip()
            for x in str(cfg.get("followup_reject_keywords") or "").replace("，", ",").split(",")
            if x.strip()
        ]
        wall_now = now_ts if now_ts is not None else time.time()

        with self.db.lock:
            rows = self.db.conn.execute(
                """SELECT l.chat_id, l.sender_user_id, l.sender_user_name, l.item_id, l.source_message, l.created_at
                   FROM auto_reply_message_logs l
                   INNER JOIN (
                       SELECT chat_id, MAX(id) AS max_id
                       FROM auto_reply_message_logs
                       WHERE cookie_id = ? AND chat_id IS NOT NULL AND chat_id != ''
                       GROUP BY chat_id
                   ) latest ON l.id = latest.max_id
                   WHERE l.cookie_id = ?
                   ORDER BY l.id DESC
                   LIMIT 50""",
                (cookie_id, cookie_id),
            ).fetchall()

        candidates: List[Dict[str, Any]] = []
        for chat_id, buyer_id, buyer_name, item_id, source_msg, created_at in rows:
            cid = str(chat_id or "").strip()
            bid = str(buyer_id or "").strip()
            iid = str(item_id or "").strip()
            if not cid or not bid or bid == str(cookie_id):
                continue
            msg_ts = _parse_db_ts(created_at)
            if msg_ts is None:
                continue
            elapsed = wall_now - msg_ts
            if elapsed < delay_sec or elapsed > max_age_sec:
                continue
            if self.has_rejection(str(source_msg or ""), extra_reject):
                continue
            if self._has_order(cookie_id, cid, bid):
                continue
            if self._in_cooldown(cookie_id, cid, cooldown_days, wall_now):
                continue
            candidates.append({
                "chat_id": cid,
                "buyer_id": bid,
                "buyer_name": str(buyer_name or ""),
                "item_id": iid,
                "last_message": str(source_msg or ""),
                "elapsed_minutes": round(elapsed / 60.0, 1),
                "message_text": self.render_message(cookie_id, iid, str(cfg.get("followup_template") or "")),
            })
        return candidates

    async def process_account(
        self,
        cookie_id: str,
        cfg: Dict[str, Any],
        now: Optional[datetime] = None,
        now_ts: Optional[float] = None,
        dry_run: bool = False,
        max_per_tick: int = 5,
    ) -> Dict[str, Any]:
        """执行单账号一次未拍询单跟进巡检。"""
        if not dry_run and not cfg.get("followup_enabled"):
            return {"enabled": False, "candidates": 0, "sent": 0, "skipped": 0, "details": []}

        candidates = self.find_candidates(cookie_id, cfg, now=now, now_ts=now_ts)[:max_per_tick]
        if dry_run or not candidates:
            return {
                "enabled": bool(cfg.get("followup_enabled")),
                "dry_run": dry_run,
                "candidates": len(candidates),
                "sent": 0,
                "details": candidates,
            }

        wall_now = now_ts if now_ts is not None else time.time()
        sent = 0
        details: List[Dict[str, Any]] = []
        for idx, cand in enumerate(candidates):
            try:
                ok = await self.sender(
                    cookie_id, cand["chat_id"], cand["buyer_id"], cand["item_id"], cand["message_text"]
                )
                if ok:
                    self._record_sent(
                        cookie_id, cand["chat_id"], cand["buyer_id"], cand["item_id"], cand["message_text"], wall_now
                    )
                    try:
                        from app.ai_reply_engine import ai_reply_engine
                        ai_reply_engine.record_external_message(
                            cand["chat_id"], cookie_id, cand["buyer_id"], cand["item_id"],
                            "assistant", cand["message_text"], intent="followup",
                        )
                    except Exception:
                        pass
                    sent += 1
                    details.append({**cand, "sent": True})
                    logger.info(f"【{cookie_id}】已向未拍买家 {cand['buyer_id']}（会话 {cand['chat_id']}）发送温和跟进")
                else:
                    details.append({**cand, "sent": False, "reason": "ws_offline"})
            except Exception as exc:
                logger.warning(f"【{cookie_id}】跟进会话 {cand['chat_id']} 失败: {exc}")
                details.append({**cand, "sent": False, "reason": str(exc)})
            if idx < len(candidates) - 1:
                await asyncio.sleep(2.0)

        return {"enabled": True, "dry_run": False, "candidates": len(candidates), "sent": sent, "details": details}

    def list_logs(self, cookie_id: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        self.ensure_table()
        with self.db.lock:
            if cookie_id:
                rows = self.db.conn.execute(
                    "SELECT id, cookie_id, chat_id, buyer_id, item_id, message_text, created_at "
                    "FROM followup_send_logs WHERE cookie_id=? ORDER BY id DESC LIMIT ?",
                    (cookie_id, limit),
                ).fetchall()
            else:
                rows = self.db.conn.execute(
                    "SELECT id, cookie_id, chat_id, buyer_id, item_id, message_text, created_at "
                    "FROM followup_send_logs ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [
            {
                "id": r[0],
                "cookie_id": r[1],
                "chat_id": r[2],
                "buyer_id": r[3],
                "item_id": r[4],
                "message_text": r[5],
                "created_at": str(r[6] or ""),
            }
            for r in rows
        ]
