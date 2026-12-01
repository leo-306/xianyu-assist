"""运维告警发送与按账号/事件冷却。"""

import asyncio
import json
import time
from weakref import WeakKeyDictionary

from loguru import logger

from app.services.notification_sender import send_channel_notification


class OpsNotifier:
    def __init__(self, db, cooldown_seconds=4 * 60 * 60):
        self.db = db
        self.cooldown_seconds = cooldown_seconds
        self._recent = {}
        self._locks_by_loop = WeakKeyDictionary()

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        lock = self._locks_by_loop.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            self._locks_by_loop[loop] = lock
        return lock

    async def notify(self, cookie_id, event_type, title, detail):
        key = (str(cookie_id), str(event_type))
        async with self._get_lock():
            now = time.monotonic()
            if now - self._recent.get(key, 0) < self.cooldown_seconds:
                return 0
            wall_now = time.time()
            with self.db.lock:
                self.db.conn.execute("""CREATE TABLE IF NOT EXISTS ops_alert_cooldowns (
                    cookie_id TEXT NOT NULL, event_type TEXT NOT NULL, last_sent_at REAL NOT NULL,
                    PRIMARY KEY(cookie_id, event_type))""")
                row = self.db.conn.execute(
                    "SELECT last_sent_at FROM ops_alert_cooldowns WHERE cookie_id=? AND event_type=?", key
                ).fetchone()
                if row and wall_now - row[0] < self.cooldown_seconds:
                    return 0
        delivered = 0
        for channel in self.db.get_notification_channels():
            if not channel.get("enabled"):
                continue
            try:
                config = channel.get("config") or {}
                if isinstance(config, str):
                    config = json.loads(config)
                await send_channel_notification(
                    channel["type"], config,
                    f"{title}\n账号：{cookie_id}\n{detail}",
                    request_id=f"ops-{event_type}",
                )
                delivered += 1
            except Exception as exc:
                logger.warning(f"运维告警发送失败（渠道 {channel.get('id')}）: {exc}")
        if delivered:
            self._recent[key] = time.monotonic()
            with self.db.lock, self.db.conn:
                self.db.conn.execute(
                    "INSERT INTO ops_alert_cooldowns(cookie_id,event_type,last_sent_at) VALUES(?,?,?) "
                    "ON CONFLICT(cookie_id,event_type) DO UPDATE SET last_sent_at=excluded.last_sent_at",
                    (key[0], key[1], time.time()),
                )
        return delivered


async def notify_ops_event(db, event_type, cookie_id, title, detail):
    notifier = OpsNotifier(db)
    return await notifier.notify(cookie_id, event_type, title, detail)
