"""养号级定时定量铺货与滞销品保鲜调度器（SCHED-1 / SCHED-2）。

配置存于 ``system_settings.shelf_scheduler_config``::

  {"accounts": {"<cookie_id>": {"enabled": true, "daily_quota": 3,
      "window_start": "10:00", "window_end": "22:00", "min_gap_minutes": 30,
      "profile_id": 1, "stale_days": 14, "stale_enabled": false,
      "stale_action": "downshelf", "stale_dry_run": true}}}
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from loguru import logger

from app.services.compliance_checker import ComplianceChecker
from app.services.item_lifecycle import (
    AccountOfflineError,
    LifecycleError,
    RiskBlockedError,
    XianyuItemLifecycleService,
)
from app.services.item_publisher import pregenerate_catalog_entry, publish_prepared_catalog_entry, resolve_pipeline_config
from app.services.open_api_store import OpenApiStore

SETTING_KEY = "shelf_scheduler_config"
DEFAULT_ACCOUNT_CFG = {
    "enabled": False,
    "daily_quota": 3,
    "window_start": "10:00",
    "window_end": "22:00",
    "min_gap_minutes": 30,
    "profile_id": None,
    "stale_enabled": False,
    "stale_days": 14,
    "stale_action": "downshelf",
    "stale_dry_run": True,
}


def _minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


class ShelfScheduler:
    def __init__(self, db, store: OpenApiStore, lifecycle: XianyuItemLifecycleService):
        self.db, self.store, self.lifecycle = db, store, lifecycle
        self.last_run: Dict[str, Any] = {}
        self._stale_checked_day: Dict[str, str] = {}
        self._next_jitter_sec: Dict[str, float] = {}
        self._task: Optional[asyncio.Task] = None

    # ---- config ----
    def get_config(self) -> Dict[str, Any]:
        raw = self.db.get_system_setting(SETTING_KEY)
        try:
            cfg = json.loads(raw) if raw else {}
        except Exception:
            cfg = {}
        cfg.setdefault("accounts", {})
        return cfg

    def save_config(self, cfg: Dict[str, Any]) -> None:
        self.db.set_system_setting(SETTING_KEY, json.dumps(cfg, ensure_ascii=False), "铺货调度配置")

    def account_cfg(self, cookie_id: str) -> Dict[str, Any]:
        return {**DEFAULT_ACCOUNT_CFG, **self.get_config()["accounts"].get(cookie_id, {})}

    # ---- decisions ----
    def in_window(self, cfg: Dict[str, Any], now: Optional[datetime] = None) -> bool:
        now = now or datetime.now()
        cur = now.hour * 60 + now.minute
        return _minutes(cfg["window_start"]) <= cur < _minutes(cfg["window_end"])

    def due_for_publish(self, cookie_id: str, cfg: Dict[str, Any], now: Optional[datetime] = None) -> bool:
        if not cfg["enabled"] or not self.in_window(cfg, now):
            return False
        if self.store.count_published_today(cookie_id) >= int(cfg["daily_quota"]):
            return False
        last = self.store.last_published_epoch(cookie_id)
        if last is not None:
            jitter = self._next_jitter_sec.get(cookie_id, 0.0)
            gap = int(cfg["min_gap_minutes"]) * 60 + jitter
            if time.time() - last < gap:
                return False
        return True

    def _pick_ready_candidate(self, cookie_id: str, cfg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """优先从绿线货盘池选取；若配置了自动脱敏预设（template/ai），也可处理黄线条目。"""
        candidates = self.store.list_catalog(cookie_id, "ready", limit=50)
        if not candidates:
            return None
        for entry in candidates:
            if entry.get("compliance_level") == "GREEN":
                return entry
        for entry in candidates:
            if entry.get("compliance_level") == "YELLOW":
                prof_id = entry.get("profile_id") or cfg.get("profile_id")
                try:
                    pipe_cfg = resolve_pipeline_config(self.store, prof_id, None)
                    if pipe_cfg.title_mode != "raw":
                        return entry
                except Exception:
                    continue
        return None

    async def publish_next(self, cookie_id: str, cfg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        e = self._pick_ready_candidate(cookie_id, cfg)
        if not e:
            return None
        try:
            out = await publish_prepared_catalog_entry(
                self.lifecycle, self.store, self.db, e, fallback_profile_id=cfg.get("profile_id")
            )
            self.store.update_catalog_status(e["id"], "published", out["item_id"])
            # 下次发布附加 0~600 秒随机抖动，避免固定间隔机械感
            self._next_jitter_sec[cookie_id] = random.uniform(0, 600)
            return {"catalog_id": e["id"], "item_id": out["item_id"]}
        except (RiskBlockedError, AccountOfflineError):
            # 风控冷却或账号 Cookie 离线时，保留条目为 ready，绝不批量污染池中待发商品
            raise
        except Exception as exc:
            # 合规拦截/参数错误不再重试，避免死循环；标记 failed 等待人工处理
            self.store.update_catalog_status(e["id"], "failed", error=str(exc))
            logger.warning(f"货盘 {e['id']} 发布失败: {exc}")
            return {"catalog_id": e["id"], "error": str(exc)}

    def find_stale_items(self, cookie_id: str, days: int) -> List[Dict[str, Any]]:
        """检测上架满 N 天、无订单记录且近期 N 天内无咨询消息活动的在售商品。"""
        with self.db.lock:
            c = self.db.conn.cursor()
            c.execute(
                """SELECT i.item_id, i.item_title FROM item_info i
                   WHERE i.cookie_id=? AND COALESCE(i.listing_status,'on_sale')='on_sale'
                   AND julianday('now') - julianday(i.created_at) >= ?
                   AND NOT EXISTS (
                       SELECT 1 FROM orders o
                       WHERE o.item_id=i.item_id AND o.cookie_id=i.cookie_id
                   )
                   AND NOT EXISTS (
                       SELECT 1 FROM auto_reply_message_logs m
                       WHERE m.item_id=i.item_id AND m.cookie_id=i.cookie_id
                       AND julianday('now') - julianday(m.created_at) < ?
                   )""",
                (cookie_id, days, days),
            )
            return [{"item_id": str(r[0]), "title": r[1] or ""} for r in c.fetchall()]

    @staticmethod
    def _retitled(old_title: str, checker: ComplianceChecker) -> str:
        clean = checker.sanitize(old_title).strip() or old_title.strip()
        suffixes = ("精选整理版", "学习参考合集", "实用参考笔记")
        for s in suffixes:
            if not clean.endswith(s):
                candidate = f"{clean} {s}".strip()
                return candidate[:30]
        return clean[:30]

    async def sweep_stale(self, cookie_id: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
        stale = self.find_stale_items(cookie_id, int(cfg["stale_days"]))
        result: Dict[str, Any] = {
            "candidates": stale,
            "dry_run": bool(cfg["stale_dry_run"]),
            "action": cfg["stale_action"],
            "processed": [],
        }
        if cfg["stale_dry_run"] or not stale:
            return result
        checker = ComplianceChecker.from_settings(self.db)
        for idx, it in enumerate(stale):
            try:
                await self.lifecycle.downshelf_item(cookie_id, it["item_id"])
                if cfg["stale_action"] in ("downshelf_reshelf", "reshelf_retitled"):
                    await asyncio.sleep(random.uniform(8, 20))
                    overrides = None
                    if cfg["stale_action"] == "reshelf_retitled" and it.get("title"):
                        overrides = {"title": self._retitled(it["title"], checker)}
                    await self.lifecycle.reshelf_item(cookie_id, it["item_id"], overrides=overrides)
                result["processed"].append(it["item_id"])
            except RiskBlockedError:
                result["aborted_by_risk"] = True
                break
            except LifecycleError as exc:
                logger.warning(f"滞销品处理失败 {it['item_id']}: {exc}")
            if idx < len(stale) - 1:
                await asyncio.sleep(random.uniform(8, 20))
        return result

    async def tick(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        report: Dict[str, Any] = {}
        for cookie_id in list(self.get_config()["accounts"].keys()):
            cfg = self.account_cfg(cookie_id)
            try:
                if self.due_for_publish(cookie_id, cfg, now):
                    report[cookie_id] = await self.publish_next(cookie_id, cfg)
                today = (now or datetime.now()).strftime("%Y-%m-%d")
                if cfg["stale_enabled"] and self._stale_checked_day.get(cookie_id) != today:
                    self._stale_checked_day[cookie_id] = today
                    report[f"{cookie_id}:stale"] = await self.sweep_stale(cookie_id, cfg)
            except RiskBlockedError as exc:
                report[cookie_id] = {"paused_by_risk": str(exc)}
            except AccountOfflineError as exc:
                logger.warning(f"调度器暂停发布（账号 {cookie_id} Cookie 需重新登录，待发池保持 ready）: {exc}")
                report[cookie_id] = {"paused_by_offline": str(exc)}
            except Exception as exc:
                logger.error(f"调度器处理账号 {cookie_id} 异常: {exc}")
        self.last_run = {"at": datetime.now().isoformat(timespec="seconds"), "report": report}
        return report

    async def resume_unfinished_preparations(self) -> None:
        """容器启动或重启后，自动续跑上次未完成的 preparing 条目。"""
        pending = self.store.list_catalog(status="preparing", limit=500)
        if not pending:
            return
        logger.info(f"检测到 {len(pending)} 条未完成预生成的入池商品，后台自动续跑生成...")
        for idx, item in enumerate(pending):
            try:
                await pregenerate_catalog_entry(self.store, self.db, item["id"])
            except Exception as exc:
                logger.warning(f"续跑预生成 #{item['id']} 失败: {exc}")
            if idx < len(pending) - 1:
                await asyncio.sleep(0.8)

    async def run_forever(self, interval: int = 120) -> None:
        logger.info("铺货调度器已启动")
        asyncio.get_running_loop().create_task(self.resume_unfinished_preparations())
        while True:
            try:
                await self.tick()
            except Exception as exc:
                logger.error(f"调度器 tick 异常: {exc}")
            await asyncio.sleep(interval)

    def start(self) -> None:
        if not self._task or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self.run_forever())
