"""创建商品的编排：流水线 → 图片上传 → 发布 → 自动发货绑定。供 OpenAPI 与调度器共用。"""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
from typing import Any, Dict, List, Optional

from loguru import logger
from PIL import Image

from app.services.compliance_checker import ComplianceChecker
from app.services.gemini_cover_client import build_gemini_cover_prompt, generate_gemini_cover
from app.services.item_lifecycle import ValidationFailure, XianyuItemLifecycleService
from app.services.open_api_store import OpenApiStore
from app.services.pre_publish_pipeline import (
    DEFAULT_CARD_PROMPT,
    GeminiCoverFn,
    PipelineResult,
    PrePublishPipelineConfig,
    default_ai_fn,
    run_pipeline,
)

CAPTURED_PAYLOAD = os.path.join("data", "captured_publish_payload.json")
PREPARED_COVER_DIR = os.path.join("data", "prepared_covers")
DEFAULT_GEMINI_COVER_BUFFER = int(os.getenv("GEMINI_COVER_BUFFER", "8"))


def resolve_pipeline_config(
    store: OpenApiStore, profile_id: Optional[int], inline: Optional[Any]
) -> PrePublishPipelineConfig:
    """profile 作为底，内联 pipeline 字段覆盖；都缺省则全部 raw/provided。"""
    merged: Dict[str, Any] = {}
    if profile_id is not None:
        prof = store.get_profile(profile_id)
        if not prof:
            raise ValidationFailure(f"流水线预设 {profile_id} 不存在")
        merged.update(prof["config"])
    if inline:
        raw_inline = inline.model_dump(exclude_unset=True) if hasattr(inline, "model_dump") else dict(inline)
        merged.update({k: v for k, v in raw_inline.items() if v is not None})
    return PrePublishPipelineConfig(**merged)


def default_location(db) -> Dict[str, Any]:
    raw = db.get_system_setting("open_api_default_location")
    if raw:
        try:
            return json.loads(raw)
        except Exception:
            pass
    try:
        with open(CAPTURED_PAYLOAD, encoding="utf-8") as f:
            a = json.load(f).get("itemAddrDTO") or {}
        return {"area": a.get("area"), "city": a.get("city"), "division_id": a.get("divisionId"),
                "gps": a.get("gps"), "poi_id": a.get("poiId"), "poi_name": a.get("poiName"),
                "prov": a.get("prov")}
    except Exception:
        raise ValidationFailure("未提供 location，且无默认发货地（可在 system_settings.open_api_default_location 配置）")


async def prepare_item(
    svc_store: OpenApiStore,
    db,
    req: Dict[str, Any],
    *,
    defer_gemini_cover: bool = False,
    gemini_fn: Optional[GeminiCoverFn] = None,
) -> PipelineResult:
    cfg = resolve_pipeline_config(svc_store, req.get("profile_id"), req.get("pipeline"))
    return await run_pipeline(
        cfg,
        req.get("title") or "",
        req.get("description") or "",
        has_images=bool(req.get("images")),
        cookie_id=req.get("cookie_id", ""),
        checker=ComplianceChecker.from_settings(db),
        defer_gemini_cover=defer_gemini_cover,
        gemini_fn=gemini_fn,
    )


def bind_delivery(db, cookie_id: str, item_id: str, title: str, content: str,
                  card_type: str = "text") -> Dict[str, Any]:
    owner = db.get_cookie_owner_user(cookie_id)
    base_name = f"OpenAPI-{item_id}"
    card_id = None
    try:
        card_id = db.create_card(
            name=base_name, card_type=card_type, text_content=content,
            description=f"OpenAPI 自动创建 ({title[:30]})", user_id=owner)
    except ValueError:
        # 同名卡券已存在时直接复用并更新内容，避免重复发品或重绑报错
        existing_cards = db.get_all_cards(owner) or []
        matched = next((c for c in existing_cards if c.get("name") == base_name), None)
        if matched:
            card_id = matched["id"]
            with db.lock:
                cur = db.conn.cursor()
                cur.execute("UPDATE cards SET text_content=?, enabled=1 WHERE id=?", (content, card_id))
                db.conn.commit()
        else:
            import uuid
            card_id = db.create_card(
                name=f"{base_name}-{uuid.uuid4().hex[:6]}", card_type=card_type, text_content=content,
                description=f"OpenAPI 自动创建 ({title[:30]})", user_id=owner)
    if not card_id:
        raise RuntimeError("创建发货卡券失败")
    rule_id = db.create_delivery_rule(
        keyword=title, card_id=card_id, delivery_count=1, enabled=True,
        description=f"OpenAPI 绑定商品 {item_id}", user_id=owner, cookie_id=cookie_id, item_id=item_id)
    if owner is not None:
        try:
            db.save_item_delivery_config(
                user_id=owner,
                cookie_id=cookie_id,
                item_id=str(item_id),
                enabled=True,
                is_multi_spec=False,
                variants=[{
                    "display_name": "默认规格",
                    "card_id": card_id,
                    "delivery_count": 1,
                    "enabled": True,
                    "binding_enabled": True,
                }],
            )
        except Exception as exc:
            logger.debug(f"同步新版 item_delivery_configs 跳过（保留 delivery_rules 生效）: {exc}")
    return {"card_id": card_id, "delivery_rule_id": rule_id}


def bind_multi_spec_delivery(
    db,
    cookie_id: str,
    item_id: str,
    title: str,
    skus: List[Dict[str, Any]],
    fallback_content: str = "",
) -> Dict[str, Any]:
    """为多规格商品按 SKU 分别创建/绑定自动发货卡券。"""
    user_id = db.get_cookie_owner_user(cookie_id)
    if user_id is None:
        raise ValidationFailure(f"无法解析账号 {cookie_id} 归属用户")
    variants: List[Dict[str, Any]] = []
    first_card_id: Optional[int] = None
    for s in skus:
        spec_name = str(s.get("spec_name") or "版本").strip() or "版本"
        spec_value = str(s.get("spec_value") or "").strip()
        if not spec_value:
            continue
        content = str(s.get("delivery_content") or fallback_content or "").strip()
        if not content:
            continue
        sec_name = str(s.get("second_spec_name") or "").strip()
        sec_val = str(s.get("second_spec_value") or "").strip()
        disp = f"{spec_name}:{spec_value}" + (f" / {sec_name}:{sec_val}" if sec_name and sec_val else "")
        card_id = db.create_card(
            name=f"OpenAPI-{item_id}-{spec_value[:18]}",
            card_type="text",
            text_content=content,
            description=f"OpenAPI 多规格自动创建 ({title[:30]} | {disp})",
            enabled=True,
            is_multi_spec=True,
            spec_name=spec_name,
            spec_value=spec_value,
            user_id=user_id,
        )
        if first_card_id is None:
            first_card_id = card_id
        variants.append({
            "display_name": disp,
            "spec_name": spec_name,
            "spec_value": spec_value,
            "card_id": card_id,
            "delivery_count": 1,
            "enabled": True,
            "binding_enabled": True,
        })
    if not variants:
        return {"card_id": None, "delivery_rule_id": None}
    if hasattr(db, "save_item_delivery_config"):
        db.save_item_delivery_config(
            user_id=user_id,
            cookie_id=cookie_id,
            item_id=str(item_id),
            enabled=True,
            is_multi_spec=True,
            variants=variants,
        )
    return {"card_id": first_card_id, "delivery_rule_id": None}


async def create_item(
    lifecycle: XianyuItemLifecycleService, store: OpenApiStore, db, req: Dict[str, Any]
) -> Dict[str, Any]:
    cookie_id = req["cookie_id"]
    res = await prepare_item(store, db, req)

    if not req.get("publish_immediately", True):
        entry_id = store.add_catalog_entry(
            cookie_id, req.get("title") or res.final_title, float(req.get("price") or 0),
            (req.get("delivery_bind") or {}).get("content", "") if req.get("delivery_bind") else "",
            (req.get("images") or [""])[0], req.get("description") or "", req.get("profile_id"),
            res.compliance["risk_level"], "ready", pipeline=req.get("pipeline"))
        cover_path = save_prepared_cover(entry_id, res.cover_image_bytes) if res.cover_image_bytes else ""
        store.save_catalog_prepared(
            entry_id, res.final_title, res.final_description, cover_path,
            res.compliance["risk_level"], "ready", cover_source=res.cover_source,
        )
        return {"item_id": None, "listing_status": "draft", "catalog_id": entry_id,
                "final_title": res.final_title, "final_description": res.final_description,
                "uploaded_images": [], "compliance": res.compliance, "warnings": res.warnings}

    images_src: List[Any] = list(req.get("images") or [])
    uploaded: List[Dict[str, Any]] = []
    if res.cover_image_bytes:
        uploaded.append(await lifecycle.upload_item_image(cookie_id, res.cover_image_bytes))
    for src in images_src:
        uploaded.append(await lifecycle.upload_item_image(cookie_id, src))
    if res.secondary_image_bytes:
        uploaded.append(await lifecycle.upload_item_image(cookie_id, res.secondary_image_bytes))
    if not uploaded:
        raise ValidationFailure("未提供图片：请传 images，或将 cover_mode 设为 template_card/ai_card/gemini_raw")

    loc = req.get("location") or default_location(db)
    raw_skus = req.get("skus") or None
    if raw_skus:
        for s in raw_skus:
            if s.get("image_url") and not str(s["image_url"]).startswith("http"):
                up_sku = await lifecycle.upload_item_image(cookie_id, s["image_url"])
                s["image_url"] = up_sku["url"]
    published = await lifecycle.publish_item(cookie_id, {
        "title": res.final_title, "description": res.final_description, "price": req["price"],
        "orig_price": req.get("orig_price") or 0, "quantity": req.get("quantity", 1),
        "free_shipping": req.get("free_shipping", True), "category": req.get("category"),
        "location": loc, "images": uploaded, "skus": raw_skus})

    out: Dict[str, Any] = {
        **published, "final_title": res.final_title, "final_description": res.final_description,
        "uploaded_images": [u["url"] for u in uploaded], "compliance": res.compliance,
        "warnings": list(res.warnings), "delivery_rule_id": None, "card_id": None}
    bind = req.get("delivery_bind")
    fallback_content = (bind or {}).get("content", "") if (bind and bind.get("enabled")) else ""
    if raw_skus and (any(s.get("delivery_content") for s in raw_skus) or fallback_content):
        try:
            out.update(bind_multi_spec_delivery(
                db, cookie_id, published["item_id"], res.final_title, raw_skus, fallback_content=fallback_content
            ))
        except Exception as exc:
            logger.error(f"商品 {published['item_id']} 多规格绑定发货失败: {exc}")
            out["warnings"].append(f"商品已发布，但多规格绑定自动发货失败: {exc}")
    elif bind and bind.get("enabled") and bind.get("content"):
        try:
            out.update(bind_delivery(db, cookie_id, published["item_id"], res.final_title,
                                     bind["content"], bind.get("card_type", "text")))
        except Exception as exc:  # 商品已发布，绑定失败仅告警，避免调用方重复发品
            logger.error(f"商品 {published['item_id']} 已发布但绑定发货失败: {exc}")
            out["warnings"].append(f"商品已发布，但绑定自动发货失败: {exc}")
    return out


def save_prepared_cover(entry_id: int, cover_bytes: bytes) -> str:
    os.makedirs(PREPARED_COVER_DIR, exist_ok=True)
    path = os.path.join(PREPARED_COVER_DIR, f"cat_{entry_id}.jpg")
    out_bytes = cover_bytes
    if cover_bytes.startswith(b"\x89PNG"):
        try:
            with Image.open(io.BytesIO(cover_bytes)) as img:
                rgb = img.convert("RGB")
                buf = io.BytesIO()
                rgb.save(buf, "JPEG", quality=92)
                out_bytes = buf.getvalue()
        except Exception:
            out_bytes = cover_bytes
    with open(path, "wb") as f:
        f.write(out_bytes)
    return path


async def pregenerate_catalog_entry(
    store: OpenApiStore,
    db,
    entry_id: int,
    override_profile_id: Optional[int] = None,
    override_pipeline: Optional[Dict[str, Any]] = None,
    *,
    defer_gemini_if_buffer_full: bool = False,
    buffer_limit: Optional[int] = None,
    gemini_fn: Optional[GeminiCoverFn] = None,
) -> Dict[str, Any]:
    """对单条货盘执行上架前流水线（生成标题、描述、封面图）并固化存入待发池。"""
    from app.services.pre_publish_pipeline import ComplianceRejectedError

    e = store.get_catalog_entry(entry_id)
    if not e:
        raise ValidationFailure(f"货盘条目 {entry_id} 不存在")
    prof_id = override_profile_id if override_profile_id is not None else e.get("profile_id")
    pipe = override_pipeline if override_pipeline is not None else e.get("pipeline")
    cfg = resolve_pipeline_config(store, prof_id, pipe)
    defer_gemini = False
    if defer_gemini_if_buffer_full and cfg.cover_mode == "gemini_raw":
        limit = DEFAULT_GEMINI_COVER_BUFFER if buffer_limit is None else int(buffer_limit)
        defer_gemini = store.count_gemini_ready(e["cookie_id"]) >= max(0, limit)

    try:
        res = await prepare_item(
            store,
            db,
            {
                "cookie_id": e["cookie_id"],
                "title": e["raw_title"],
                "description": e.get("description") or "",
                "images": [e["image_url"]] if e.get("image_url") else [],
                "profile_id": prof_id,
                "pipeline": pipe,
            },
            defer_gemini_cover=defer_gemini,
            gemini_fn=gemini_fn,
        )
    except ComplianceRejectedError as exc:
        store.update_catalog_status(entry_id, "blocked", error=str(exc))
        raise
    except Exception as exc:
        store.update_catalog_status(entry_id, "failed", error=f"预生成失败: {exc}")
        raise

    cover_path = e.get("prepared_cover_path") or ""
    if res.cover_image_bytes:
        cover_path = save_prepared_cover(entry_id, res.cover_image_bytes)
    final_status = "draft" if e.get("status") in ("preparing_draft", "draft") else "ready"
    store.save_catalog_prepared(
        entry_id,
        res.final_title,
        res.final_description,
        cover_path,
        res.compliance["risk_level"],
        final_status,
        cover_source=res.cover_source,
    )
    return {
        "entry_id": entry_id,
        "status": final_status,
        "prepared_title": res.final_title,
        "prepared_description": res.final_description,
        "prepared_cover_path": cover_path,
        "cover_source": res.cover_source,
        "compliance": res.compliance,
        "warnings": res.warnings,
    }


async def upgrade_catalog_gemini_cover(
    store: OpenApiStore,
    db,
    entry_id: int,
    *,
    gemini_fn: Optional[GeminiCoverFn] = None,
) -> Dict[str, Any]:
    """将单条 gemini_pending 货盘的封面升级为真实 Gemini 海报（不改动已生成的标题与正文）。"""
    e = store.get_catalog_entry(entry_id)
    if not e:
        raise ValidationFailure(f"货盘条目 {entry_id} 不存在")
    cfg = resolve_pipeline_config(store, e.get("profile_id"), e.get("pipeline"))
    title = (e.get("prepared_title") or e["raw_title"]).strip()
    sub: Optional[str] = None
    bullets: List[str] = []
    try:
        ai_fn = default_ai_fn(e["cookie_id"], cfg.ai_provider_override)
        out = await asyncio.to_thread(ai_fn, DEFAULT_CARD_PROMPT.replace("{title}", title), 800)
        for line in out.splitlines():
            m = re.match(r"\s*(副标题|亮点)\s*[:：]\s*(.+)", line)
            if m:
                if m.group(1) == "亮点":
                    bullets.append(m.group(2).strip())
                elif m.group(1) == "副标题":
                    sub = m.group(2).strip()
    except Exception:
        pass

    prompt = build_gemini_cover_prompt(
        title, sub, bullets, cfg.card_theme, custom_template=cfg.cover_prompt_template
    )
    gen_fn = gemini_fn or generate_gemini_cover
    img_bytes = await gen_fn(prompt)
    cover_path = save_prepared_cover(entry_id, img_bytes)
    store.update_catalog_cover(entry_id, cover_path, "gemini_ready")
    return {"entry_id": entry_id, "prepared_cover_path": cover_path, "cover_source": "gemini_ready"}


async def publish_prepared_catalog_entry(
    lifecycle: XianyuItemLifecycleService,
    store: OpenApiStore,
    db,
    entry: Dict[str, Any],
    fallback_profile_id: Optional[int] = None,
    override_pipeline: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """发布池中单条货盘：若已提前预制好标题/正文/封面图且未显式覆盖流水线，则直接零延迟采用预制成果上架。"""
    has_prepared = bool(entry.get("prepared_title")) and override_pipeline is None
    if has_prepared:
        images: List[str] = []
        cover_path = entry.get("prepared_cover_path") or ""
        if cover_path and os.path.isfile(cover_path):
            images.append(cover_path)
        if entry.get("image_url"):
            images.append(entry["image_url"])
        append_sec = False
        theme = "warm_paper"
        try:
            orig_cfg = resolve_pipeline_config(
                store, entry.get("profile_id") or fallback_profile_id, entry.get("pipeline")
            )
            append_sec = bool(orig_cfg.append_delivery_card)
            theme = orig_cfg.card_theme
        except Exception:
            pass
        # 若既无本地预制封面也无外部原图，则自动补渲染一张模板卡片兜底
        inline_pipe: Dict[str, Any] = {
            "compliance_mode": "strict",
            "title_mode": "raw",
            "description_mode": "raw",
            "cover_mode": "provided" if images else "template_card",
            "card_theme": theme,
            "append_delivery_card": append_sec,
        }
        req = {
            "cookie_id": entry["cookie_id"],
            "publish_immediately": True,
            "title": entry["prepared_title"],
            "description": entry.get("prepared_description") or entry["prepared_title"],
            "price": entry["price"],
            "images": images,
            "profile_id": None,
            "pipeline": inline_pipe,
            "delivery_bind": {
                "enabled": bool(entry.get("delivery_content")),
                "content": entry.get("delivery_content") or "",
            },
        }
        return await create_item(lifecycle, store, db, req)

    images: List[str] = []
    cover_path = entry.get("prepared_cover_path") or ""
    if cover_path and os.path.isfile(cover_path):
        images.append(cover_path)
    if entry.get("image_url"):
        images.append(entry["image_url"])

    effective_pipeline = dict(override_pipeline or entry.get("pipeline") or {})
    if cover_path and os.path.isfile(cover_path) and "cover_mode" not in (override_pipeline or {}):
        # 已有预制封面图（如 gemini_ready 落盘文件）时直接复用，严禁在 run_pipeline 中重复调用 Gemini 生图
        effective_pipeline["cover_mode"] = "provided"

    req = {
        "cookie_id": entry["cookie_id"],
        "publish_immediately": True,
        "title": entry["raw_title"],
        "description": entry.get("description") or "",
        "price": entry["price"],
        "images": images,
        "profile_id": entry.get("profile_id") or fallback_profile_id,
        "pipeline": effective_pipeline or None,
        "delivery_bind": {
            "enabled": bool(entry.get("delivery_content")),
            "content": entry.get("delivery_content") or "",
        },
    }
    return await create_item(lifecycle, store, db, req)
