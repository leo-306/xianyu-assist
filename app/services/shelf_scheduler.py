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
from weakref import WeakKeyDictionary

from loguru import logger

from app.services.compliance_checker import ComplianceChecker
from app.services.gemini_cover_client import GeminiBridgeUnavailableError, GeminiCoverError
from app.services.item_lifecycle import (
    AccountOfflineError,
    LifecycleError,
    RiskBlockedError,
    XianyuItemLifecycleService,
)
from app.services.item_publisher import (
    pregenerate_catalog_entry,
    publish_prepared_catalog_entry,
    resolve_pipeline_config,
    upgrade_catalog_gemini_cover,
)
from app.services.buyer_followup import BuyerFollowupService
from app.services.auto_republish import AutoRepublishService
from app.services.open_api_store import OpenApiStore
from app.services.item_metrics_monitor import ItemMetricsMonitor, metrics_overview
from app.services.delivery_link_checker import refresh_delivery_rules
from app.services.ops_notifier import OpsNotifier

SETTING_KEY = "shelf_scheduler_config"
POLISH_STATE_KEY = "shelf_scheduler_polish_state"
DEFAULT_ACCOUNT_CFG = {
    "enabled": False,
    "daily_quota": 3,
    "window_start": "08:30",
    "window_end": "22:00",
    "min_gap_minutes": 30,
    "prioritize_low_price": False,
    "profile_id": None,
    "polish_enabled": False,
    "polish_times": "09:15,12:30,19:30",
    "gemini_auto_replenish": False,
    "gemini_cover_buffer": 8,
    "gemini_min_interval_minutes": 15,
    "stale_enabled": False,
    "stale_days": 14,
    "stale_action": "downshelf",
    "stale_dry_run": True,
    "metrics_enabled": False,
    "metrics_refresh_times": "13:00,21:30",
    "audit_check_minutes": 90,
    "auto_downshelf_audit_blocked": False,
    "delivery_link_check_enabled": False,
    "delivery_link_check_interval_hours": 24,
    "auto_downshelf_dead_link": False,
    "ops_alerts_enabled": False,
    "followup_enabled": False,
    "followup_delay_minutes": 20,
    "followup_max_age_minutes": 90,
    "followup_window_start": "09:00",
    "followup_window_end": "22:30",
    "followup_cooldown_days": 7,
    "followup_template": "",
    "auto_republish_enabled": False,
    "auto_republish_delay_minutes": 5,
    "auto_republish_daily_limit": 10,
}


def _minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def _parse_polish_slots(raw_times: str) -> List[str]:
    slots = []
    for part in str(raw_times or "").replace("，", ",").split(","):
        s = part.strip()
        if len(s) == 5 and s[2] == ":" and s[:2].isdigit() and s[3:].isdigit():
            hh, mm = int(s[:2]), int(s[3:])
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                slots.append(f"{hh:02d}:{mm:02d}")
    return sorted(set(slots), key=_minutes)


class ShelfScheduler:
    def __init__(self, db, store: OpenApiStore, lifecycle: XianyuItemLifecycleService):
        self.db, self.store, self.lifecycle = db, store, lifecycle
        self.ops_notifier = OpsNotifier(db)
        self.metrics_monitor = ItemMetricsMonitor(db, store, lifecycle, self._notify_ops)
        self.followup_service = BuyerFollowupService(db)
        self.republish_service = AutoRepublishService(db, store, lifecycle, notify=self._notify_ops)
        self._metrics_checked = {}
        self._delivery_checked = {}
        self.last_run: Dict[str, Any] = {}
        self.last_polish: Dict[str, Any] = self._load_polish_state()
        self._stale_checked_day: Dict[str, str] = {}
        self._next_jitter_sec: Dict[str, float] = {}
        self._gemini_locks_by_loop: "WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = WeakKeyDictionary()
        self._gemini_backoff_until: float = 0.0
        self._gemini_consecutive_failures: int = 0
        self._last_gemini_call_at: float = 0.0
        self._offline_backoff_until: Dict[str, float] = {}
        self._offline_cookie_snapshot: Dict[str, str] = {}
        self._task: Optional[asyncio.Task] = None

    def _is_account_offline_cooled(self, cookie_id: str) -> bool:
        """账号掉线后在冷却期内暂停调度；若 Cookie 已更新则立即解除冷却。"""
        until = self._offline_backoff_until.get(cookie_id, 0.0)
        if time.time() >= until:
            return False
        current_cookie = str(self.db.get_cookie(cookie_id) or "")
        if current_cookie and current_cookie != self._offline_cookie_snapshot.get(cookie_id, ""):
            self._offline_backoff_until.pop(cookie_id, None)
            self._offline_cookie_snapshot.pop(cookie_id, None)
            logger.info(f"检测到账号 {cookie_id} Cookie 已更新，解除离线冷却")
            return False
        return True

    def _mark_account_offline(self, cookie_id: str, cooldown_sec: int = 1800) -> None:
        self._offline_backoff_until[cookie_id] = time.time() + cooldown_sec
        self._offline_cookie_snapshot[cookie_id] = str(self.db.get_cookie(cookie_id) or "")

    async def _record_gemini_failure(self, cookie_id: str, entry_id: Any, exc: Exception) -> Dict[str, Any]:
        if isinstance(exc, GeminiBridgeUnavailableError):
            self._gemini_backoff_until = time.time() + 900
            logger.warning(f"本机 auto-chat 未在线，Gemini 生图暂停 15 分钟 (#{entry_id}): {exc}")
            return {"deferred": str(exc), "cooldown_minutes": 15}
        self._gemini_consecutive_failures += 1
        backoff_steps = (900, 3600, 21600)  # 15m -> 60m -> 6h 熔断防堆积未关闭标签页
        cooldown_sec = backoff_steps[min(self._gemini_consecutive_failures - 1, len(backoff_steps) - 1)]
        self._gemini_backoff_until = time.time() + cooldown_sec
        logger.warning(
            f"Gemini 封面生成 #{entry_id} 连续第 {self._gemini_consecutive_failures} 次未完成"
            f"（冷却 {cooldown_sec // 60} 分钟）: {exc}"
        )
        if self._gemini_consecutive_failures >= 3:
            await self._notify_ops(
                cookie_id,
                "gemini_cover_failed",
                "Gemini 自动生图连续失败，已熔断暂停 6 小时",
                f"连续失败 {self._gemini_consecutive_failures} 次，最近错误：{exc}\n"
                "请检查 Chrome「自动下载」权限、Gemini 额度或 auto-chat 插件状态。",
            )
        return {
            "retry_later": str(exc),
            "consecutive_failures": self._gemini_consecutive_failures,
            "cooldown_minutes": cooldown_sec // 60,
        }

    def _get_gemini_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        lock = self._gemini_locks_by_loop.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            self._gemini_locks_by_loop[loop] = lock
        return lock

    def _load_polish_state(self) -> Dict[str, Any]:
        try:
            raw = self.db.get_system_setting(POLISH_STATE_KEY)
            return json.loads(raw) if raw else {}
        except Exception:
            return {}

    def _save_polish_state(self) -> None:
        try:
            self.db.set_system_setting(
                POLISH_STATE_KEY,
                json.dumps(self.last_polish, ensure_ascii=False),
                "黄金时段自动擦亮状态记录",
            )
        except Exception as exc:
            logger.warning(f"保存擦亮状态失败: {exc}")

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

    async def _notify_ops(self, cookie_id, event_type, title, detail):
        if not self.account_cfg(cookie_id).get("ops_alerts_enabled"):
            return 0
        return await self.ops_notifier.notify(cookie_id, event_type, title, detail)

    async def refresh_metrics(self, cookie_id, *, full=True, now=None):
        report = await self.metrics_monitor.refresh(cookie_id, self.account_cfg(cookie_id), full=full, now=now)
        return {"report": report, "overview": metrics_overview(self.db, cookie_id)}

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
        """优先选取封面已彻底就绪（含 gemini_ready）的绿线条目；开启低价优先时优先破零引流款。"""
        candidates = self.store.list_catalog(cookie_id, "ready", limit=100)
        if not candidates:
            return None
        greens = [e for e in candidates if e.get("compliance_level") == "GREEN"]
        if greens:
            if cfg.get("prioritize_low_price"):
                greens.sort(key=lambda e: (
                    float(e.get("price") or 999),
                    1 if e.get("cover_source") == "gemini_pending" else 0,
                    int(e.get("id") or 0),
                ))
                return greens[0]
            for entry in greens:
                if entry.get("cover_source") != "gemini_pending":
                    return entry
            return greens[0]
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
        gemini_failed_or_cooled = time.time() < self._gemini_backoff_until
        if (
            cfg.get("gemini_auto_replenish")
            and e.get("cover_source") == "gemini_pending"
            and not gemini_failed_or_cooled
        ):
            try:
                async with self._get_gemini_lock():
                    self._last_gemini_call_at = time.time()
                    await upgrade_catalog_gemini_cover(self.store, self.db, e["id"])
                self._gemini_consecutive_failures = 0
                e = self.store.get_catalog_entry(e["id"]) or e
            except Exception as exc:
                gemini_failed_or_cooled = True
                await self._record_gemini_failure(cookie_id, e["id"], exc)
                logger.warning(f"货盘 #{e['id']} 发布前即时生成 Gemini 海报未就绪，自动使用本地兜底卡片上架: {exc}")

        override_pipeline: Optional[Dict[str, Any]] = None
        if gemini_failed_or_cooled and not e.get("prepared_title"):
            # 避免未预制条目在 publish_prepared_catalog_entry -> run_pipeline 中二次调用 Gemini 生图
            try:
                base_cfg = resolve_pipeline_config(
                    self.store, e.get("profile_id") or cfg.get("profile_id"), e.get("pipeline")
                )
                if base_cfg.cover_mode == "gemini_raw":
                    override_pipeline = {**(e.get("pipeline") or {}), "cover_mode": "template_card"}
            except Exception:
                pass

        try:
            out = await publish_prepared_catalog_entry(
                self.lifecycle,
                self.store,
                self.db,
                e,
                fallback_profile_id=cfg.get("profile_id"),
                override_pipeline=override_pipeline,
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

    async def replenish_gemini_buffer(
        self, cookie_id: str, cfg: Dict[str, Any], now: Optional[datetime] = None
    ) -> Optional[Dict[str, Any]]:
        """省额度滑动水位线：仅当显式开启 ``gemini_auto_replenish``、处于工作时间窗内且满足最小冷却间隔时，慢速补 1 张图。"""
        if not cfg.get("gemini_auto_replenish", False):
            return None
        if now is not None and not self.in_window(cfg, now):
            return None
        buffer_limit = int(cfg.get("gemini_cover_buffer", 8))
        min_gap_sec = max(60, int(cfg.get("gemini_min_interval_minutes", 15)) * 60)
        now_ts = time.time()
        if buffer_limit <= 0 or now_ts < self._gemini_backoff_until:
            return None
        if self._last_gemini_call_at and (now_ts - self._last_gemini_call_at) < min_gap_sec:
            return None
        ready_cnt = self.store.count_gemini_ready(cookie_id)
        if ready_cnt >= buffer_limit:
            return None
        nxt = self.store.next_gemini_pending_entry(
            cookie_id, prioritize_low_price=bool(cfg.get("prioritize_low_price"))
        )
        gemini_lock = self._get_gemini_lock()
        if not nxt or gemini_lock.locked():
            return None
        async with gemini_lock:
            self._last_gemini_call_at = time.time()
            try:
                await upgrade_catalog_gemini_cover(self.store, self.db, nxt["id"])
                self._gemini_consecutive_failures = 0
                new_cnt = self.store.count_gemini_ready(cookie_id)
                logger.info(
                    f"Gemini 封面缓冲池已补充 #{nxt['id']}（当前水位 {new_cnt}/{buffer_limit}）"
                )
                return {"upgraded_catalog_id": nxt["id"], "gemini_ready_count": new_cnt, "buffer_limit": buffer_limit}
            except (GeminiBridgeUnavailableError, GeminiCoverError) as exc:
                return await self._record_gemini_failure(cookie_id, nxt["id"], exc)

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

    def due_polish_slot(self, cookie_id: str, cfg: Dict[str, Any], now: Optional[datetime] = None) -> Optional[str]:
        """判断当前是否到达今日尚未执行的黄金擦亮时段（如 09:15 / 12:30 / 19:30）。"""
        if not cfg.get("polish_enabled"):
            return None
        now = now or datetime.now()
        cur_min = now.hour * 60 + now.minute
        slots = _parse_polish_slots(str(cfg.get("polish_times") or "09:15,12:30,19:30"))
        passed = [s for s in slots if _minutes(s) <= cur_min]
        if cur_min < 9 * 60 + 5 or not passed:
            return None
        latest_slot = passed[-1]
        today = now.strftime("%Y-%m-%d")
        done_slots = (self.last_polish.get(cookie_id) or {}).get("done_slots_by_day", {}).get(today, [])
        if latest_slot in done_slots:
            return None
        return latest_slot

    async def run_polish(
        self, cookie_id: str, trigger: str = "manual", slot: Optional[str] = None, now: Optional[datetime] = None
    ) -> Dict[str, Any]:
        """执行账号在售商品擦亮（v1.0 真机校验版）并持久化最近擦亮结果。"""
        from utils.item_polish import polish_account_items

        cookies_str = self.db.get_cookie(cookie_id)
        if not cookies_str:
            raise AccountOfflineError(f"账号 {cookie_id} 不存在或 Cookie 为空")
        now_dt = now or datetime.now()
        today = now_dt.strftime("%Y-%m-%d")
        res = await polish_account_items(cookie_id, cookies_str, db=self.db)
        prev = self.last_polish.get(cookie_id) or {}
        done_by_day = {today: list((prev.get("done_slots_by_day") or {}).get(today, []))}
        if slot and slot not in done_by_day[today] and not res.get("aborted_by_risk"):
            done_by_day[today].append(slot)
        record = {
            "at": now_dt.isoformat(timespec="seconds"),
            "trigger": trigger,
            "slot": slot,
            "total": res.get("total", 0),
            "newly_polished": res.get("newly_polished", 0),
            "already_polished": res.get("already_polished", 0),
            "skipped_new": res.get("skipped_new", 0),
            "failed": res.get("failed", 0),
            "done_slots_by_day": done_by_day,
        }
        self.last_polish[cookie_id] = record
        self._save_polish_state()
        return record

    async def tick(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        report: Dict[str, Any] = {}
        for cookie_id in list(self.get_config()["accounts"].keys()):
            cfg = self.account_cfg(cookie_id)
            if self._is_account_offline_cooled(cookie_id):
                report[cookie_id] = {"paused_by_offline_cooldown": True}
                continue
            try:
                if self.due_for_publish(cookie_id, cfg, now):
                    report[cookie_id] = await self.publish_next(cookie_id, cfg)
                current = now or datetime.now()
                stamp = current.strftime("%Y-%m-%d %H:%M")
                slots = _parse_polish_slots(cfg["metrics_refresh_times"])
                if cfg["metrics_enabled"] and current.minute == 0 and current.strftime("%H:%M") in slots:
                    if self._metrics_checked.get(cookie_id) != stamp:
                        self._metrics_checked[cookie_id] = stamp
                        report[f"{cookie_id}:metrics"] = await self.refresh_metrics(cookie_id)
                if cfg["delivery_link_check_enabled"]:
                    last = self._delivery_checked.get(cookie_id, 0)
                    if time.time() - last >= int(cfg["delivery_link_check_interval_hours"]) * 3600:
                        self._delivery_checked[cookie_id] = time.time()
                        report[f"{cookie_id}:delivery_links"] = await refresh_delivery_rules(
                            self.db, self.lifecycle, cookie_id,
                            auto_downshelf=cfg["auto_downshelf_dead_link"], notify=self._notify_ops,
                            interval_hours=cfg["delivery_link_check_interval_hours"],
                        )
                slot = self.due_polish_slot(cookie_id, cfg, now)
                if slot:
                    report[f"{cookie_id}:polish"] = await self.run_polish(
                        cookie_id, trigger="scheduled", slot=slot, now=now
                    )
                if cfg["enabled"] and self.in_window(cfg, now):
                    buf_rep = await self.replenish_gemini_buffer(cookie_id, cfg, now=now)
                    if buf_rep:
                        report[f"{cookie_id}:gemini_buffer"] = buf_rep
                if cfg.get("followup_enabled"):
                    fu_rep = await self.followup_service.process_account(cookie_id, cfg, now=now)
                    if fu_rep.get("sent"):
                        report[f"{cookie_id}:followup"] = fu_rep
                if cfg.get("auto_republish_enabled"):
                    rp_rep = await self.republish_service.process_account(cookie_id, cfg)
                    if rp_rep.get("republished") or rp_rep.get("details"):
                        report[f"{cookie_id}:republish"] = rp_rep
                today = (now or datetime.now()).strftime("%Y-%m-%d")
                if cfg["stale_enabled"] and self._stale_checked_day.get(cookie_id) != today:
                    self._stale_checked_day[cookie_id] = today
                    report[f"{cookie_id}:stale"] = await self.sweep_stale(cookie_id, cfg)
            except RiskBlockedError as exc:
                report[cookie_id] = {"paused_by_risk": str(exc)}
                await self._notify_ops(cookie_id, "risk_blocked", "闲鱼账号触发风控熔断", str(exc))
            except AccountOfflineError as exc:
                self._mark_account_offline(cookie_id, cooldown_sec=1800)
                logger.warning(
                    f"调度器暂停发布（账号 {cookie_id} Cookie 需重新登录，冷却 30 分钟，待发池保持 ready）: {exc}"
                )
                report[cookie_id] = {"paused_by_offline": str(exc), "cooldown_minutes": 30}
                await self._notify_ops(cookie_id, "cookie_offline", "闲鱼 Cookie 已掉线", str(exc))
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
                await pregenerate_catalog_entry(
                    self.store, self.db, item["id"],
                    defer_gemini_if_buffer_full=True, buffer_limit=0,
                )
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
