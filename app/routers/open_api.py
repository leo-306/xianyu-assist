"""对外标准 OpenAPI 路由组 ``/api/v1/open/*`` 与后台管理路由 ``/api/open-api/*``（API-3）。"""

from __future__ import annotations

import asyncio
import base64
import functools
import json
import random
import uuid
from typing import Any, Callable, Dict, Generic, List, Literal, Optional, TypeVar

from fastapi import APIRouter, BackgroundTasks, Body, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.services import item_publisher
from app.services.compliance_checker import ComplianceChecker
from app.services.gemini_cover_client import GeminiBridgeUnavailableError, resolve_auto_chat_url
from app.services.item_lifecycle import LifecycleError, RiskBlockedError, XianyuItemLifecycleService
from app.services.open_api_auth import create_open_api_auth
from app.services.open_api_store import OpenApiStore
from app.services.pre_publish_pipeline import (
    AIProviderOverride,
    CardThemeLiteral,
    ComplianceRejectedError,
    CoverModeLiteral,
    PrePublishPipelineConfig,
)
from app.services.shelf_scheduler import ShelfScheduler
from app.services.item_metrics_monitor import metrics_overview
from app.services.delivery_link_checker import check_open_delivery_content, list_delivery_link_statuses
from utils.risk_control import registry as risk_registry

T = TypeVar("T")
TAG_ITEMS = "OpenAPI - Items & Shelf"
TAG_ACCOUNTS = "OpenAPI - Accounts & Tasks"


# ----------------------------------------------------------------- models
class Envelope(BaseModel, Generic[T]):
    success: bool = True
    code: str = "OK"
    message: str = "操作成功"
    data: Optional[T] = None


class PipelineInlineIn(BaseModel):
    """内联流水线覆盖参数（未传字段继承预设 profile_id 或默认值 raw/provided）。"""

    compliance_mode: Optional[Literal["strict", "warn", "off"]] = None
    title_mode: Optional[Literal["raw", "template", "ai"]] = None
    description_mode: Optional[Literal["raw", "template", "ai"]] = None
    cover_mode: Optional[CoverModeLiteral] = None
    ai_provider_override: Optional[AIProviderOverride] = None
    title_prompt_template: Optional[str] = None
    description_prompt_template: Optional[str] = None
    cover_prompt_template: Optional[str] = None
    title_template: Optional[str] = None
    append_footer_template: Optional[str] = None
    card_theme: Optional[CardThemeLiteral] = None
    append_delivery_card: Optional[bool] = None


class CategoryIn(BaseModel):
    cat_id: str = "50023914"
    cat_name: str = "电子资料"
    channel_cat_id: str = "202036301"


class LocationIn(BaseModel):
    prov: str
    city: str
    area: str
    division_id: int
    gps: str
    poi_id: str
    poi_name: str


class DeliveryBindIn(BaseModel):
    enabled: bool = True
    card_type: Literal["text"] = "text"
    content: str = Field(default="", description="发货内容，如网盘链接+提取码")


class PrepareItemRequest(BaseModel):
    cookie_id: str = ""
    title: str
    description: str = ""
    images: List[str] = Field(default_factory=list)
    profile_id: Optional[int] = None
    pipeline: Optional[PipelineInlineIn] = None


class SkuItemIn(BaseModel):
    spec_name: str = Field(default="版本", description="第一维规格名称，如 版本/套餐")
    spec_value: str = Field(min_length=1, description="第一维规格值，如 源码自改版 / 代改名字祝福语版")
    second_spec_name: Optional[str] = Field(default=None, description="可选第二维规格名称")
    second_spec_value: Optional[str] = Field(default=None, description="可选第二维规格值")
    price: float = Field(gt=0, description="该规格售价（元）")
    quantity: int = Field(default=99, ge=1, le=9999, description="该规格库存")
    delivery_content: Optional[str] = Field(default=None, description="该规格专属自动发货文案")
    image_url: Optional[str] = Field(default=None, description="可选规格缩略图（URL或允许目录内本地路径）")


class CreateItemOpenRequest(BaseModel):
    cookie_id: str
    publish_immediately: bool = True
    title: str
    description: str = ""
    price: float = Field(gt=0)
    orig_price: float = 0
    quantity: int = Field(default=1, ge=1)
    free_shipping: bool = True
    category: Optional[CategoryIn] = None
    location: Optional[LocationIn] = None
    images: List[str] = Field(default_factory=list, description="URL / Base64 / 允许目录内本地路径")
    skus: Optional[List[SkuItemIn]] = Field(default=None, description="多规格 SKU 列表（可选）")
    delivery_bind: Optional[DeliveryBindIn] = None
    profile_id: Optional[int] = None
    pipeline: Optional[PipelineInlineIn] = Field(
        default=None, description="内联流水线配置（可独立控制合规、标题、正文、封面图开关）"
    )


class ComplianceHit(BaseModel):
    word: str
    level: Literal["RED", "YELLOW"]


class ComplianceInfo(BaseModel):
    risk_level: Literal["GREEN", "YELLOW", "RED"]
    hits: List[ComplianceHit] = Field(default_factory=list)


class PrepareItemData(BaseModel):
    final_title: str
    final_description: str
    cover_preview_base64: Optional[str] = None
    compliance: ComplianceInfo
    warnings: List[str] = Field(default_factory=list)


class CreateItemData(BaseModel):
    item_id: Optional[str] = None
    item_url: Optional[str] = None
    listing_status: str
    final_title: str
    final_description: str
    uploaded_images: List[str] = Field(default_factory=list)
    compliance: ComplianceInfo
    delivery_rule_id: Optional[int] = None
    card_id: Optional[int] = None
    catalog_id: Optional[int] = None
    warnings: List[str] = Field(default_factory=list)


class CookieOnly(BaseModel):
    cookie_id: str


class ReshelfRequest(BaseModel):
    cookie_id: str
    title: Optional[str] = None
    description: Optional[str] = None
    price: Optional[float] = Field(default=None, gt=0)
    images: List[str] = Field(default_factory=list)
    profile_id: Optional[int] = None
    pipeline: Optional[PipelineInlineIn] = None


class EditItemRequest(BaseModel):
    cookie_id: str
    title: Optional[str] = None
    description: Optional[str] = None
    price: Optional[float] = Field(default=None, gt=0)
    images: List[str] = Field(default_factory=list)
    skus: Optional[List[SkuItemIn]] = Field(default=None, description="多规格 SKU 列表（可选）")


class ShelfResult(BaseModel):
    item_id: str
    listing_status: Optional[str] = None
    item_status: Optional[str] = None
    already_polished: Optional[bool] = None
    skipped_new: Optional[bool] = None
    message: Optional[str] = None


class RenderCardSpec(BaseModel):
    title: str
    subtitle: Optional[str] = None
    bullets: List[str] = Field(default_factory=list)
    theme: CardThemeLiteral = "warm_paper"


class UploadMediaRequest(BaseModel):
    cookie_id: str
    source: Optional[str] = Field(default=None, description="URL / Base64 / 本地路径；与 render_card 二选一")
    render_card: Optional[RenderCardSpec] = Field(default=None, description="渲染本地知识卡片并上传闲鱼 CDN")


class UploadMediaData(BaseModel):
    url: str
    widthSize: int
    heightSize: int


class AccountInfo(BaseModel):
    cookie_id: str
    nickname: str = ""
    remark: str = ""
    enabled: bool = True
    online: bool = False
    risk_blocked: bool = False
    risk_remaining_seconds: int = 0


class ItemInfo(BaseModel):
    item_id: str
    cookie_id: str
    title: str = ""
    description: str = ""
    price: str = ""
    image: str = ""
    category: str = ""
    listing_status: str = "on_sale"
    browse_count: Optional[int] = None
    want_count: Optional[int] = None
    updated_at: str = ""


class ItemListData(BaseModel):
    total: int
    page: int
    page_size: int
    items: List[ItemInfo]


class BatchShelfRequest(BaseModel):
    cookie_id: str
    action: Literal["downshelf", "reshelf", "polish"]
    item_ids: List[str] = Field(min_length=1, max_length=200)
    min_delay_sec: float = Field(default=8, ge=8)
    max_delay_sec: float = Field(default=20, ge=8)


class TaskItemDetail(BaseModel):
    item_id: str
    success: bool
    listing_status: Optional[str] = None
    item_status: Optional[str] = None
    already_polished: Optional[bool] = None
    message: Optional[str] = None
    error: Optional[str] = None
    ret: List[str] = Field(default_factory=list)


class TaskData(BaseModel):
    task_id: str
    status: Literal["queued", "running", "completed", "aborted_by_risk"]
    action: str
    total: int
    done: int
    details: List[TaskItemDetail] = Field(default_factory=list)


class ProfileIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    description: str = ""
    config: PrePublishPipelineConfig = PrePublishPipelineConfig()


class ProfileOut(BaseModel):
    id: int
    name: str
    description: str = ""
    config: PrePublishPipelineConfig


# ----------------------------------------------------------------- helpers
def ok(data: Any = None, message: str = "操作成功") -> Dict[str, Any]:
    return {"success": True, "code": "OK", "message": message, "data": data}


def err(code: str, message: str, status: int, data: Any = None) -> JSONResponse:
    return JSONResponse(status_code=status, content={"success": False, "code": code, "message": message, "data": data})


def _error_response(exc: Exception) -> JSONResponse:
    if isinstance(exc, ComplianceRejectedError):
        return err("COMPLIANCE_REJECTED", str(exc), 422, {"hits": exc.report.hits})
    if isinstance(exc, LifecycleError):
        data: Dict[str, Any] = {"ret": exc.ret}
        data.update(exc.extra)
        return err(exc.code, str(exc), exc.http_status, data)
    if isinstance(exc, ValueError):
        return err("VALIDATION_ERROR", str(exc), 422)
    raise exc


def safe(fn: Callable) -> Callable:
    @functools.wraps(fn)
    async def wrapper(*a, **kw):
        try:
            return await fn(*a, **kw)
        except (LifecycleError, ComplianceRejectedError, ValueError) as exc:
            return _error_response(exc)
    return wrapper


class BatchTaskManager:
    def __init__(self):
        self.tasks: Dict[str, Dict[str, Any]] = {}

    def create(self, svc: XianyuItemLifecycleService, req: BatchShelfRequest) -> Dict[str, Any]:
        tid = uuid.uuid4().hex[:12]
        t = {
            "task_id": tid,
            "status": "queued",
            "action": req.action,
            "total": len(req.item_ids),
            "done": 0,
            "details": [],
        }
        self.tasks[tid] = t
        asyncio.get_running_loop().create_task(self._run(svc, req, t))
        return t

    async def _run(self, svc: XianyuItemLifecycleService, req: BatchShelfRequest, t: Dict[str, Any]):
        t["status"] = "running"
        lo, hi = sorted((req.min_delay_sec, req.max_delay_sec))
        for idx, item_id in enumerate(req.item_ids):
            try:
                if req.action == "downshelf":
                    r = await svc.downshelf_item(req.cookie_id, item_id)
                elif req.action == "reshelf":
                    r = await svc.reshelf_item(req.cookie_id, item_id)
                else:
                    r = await svc.polish_item(req.cookie_id, item_id)
                t["details"].append({"item_id": item_id, "success": True, **r})
            except RiskBlockedError as exc:
                t["details"].append({"item_id": item_id, "success": False, "error": str(exc)})
                for rest in req.item_ids[idx + 1:]:
                    t["details"].append({"item_id": rest, "success": False, "error": "风控熔断，已跳过"})
                t["status"] = "aborted_by_risk"
                return
            except LifecycleError as exc:
                t["details"].append({"item_id": item_id, "success": False, "error": str(exc), "ret": exc.ret})
            except Exception as exc:
                t["details"].append({"item_id": item_id, "success": False, "error": str(exc)})
            t["done"] = idx + 1
            if idx < len(req.item_ids) - 1:
                await asyncio.sleep(random.uniform(lo, hi))
        t["status"] = "completed"


# ----------------------------------------------------------------- open router
def create_open_api_router(
    db, store: OpenApiStore, lifecycle: XianyuItemLifecycleService, verify_token: Callable
) -> APIRouter:
    auth = create_open_api_auth(store, verify_token)
    router = APIRouter(prefix="/api/v1/open", dependencies=[Depends(auth)])
    batches = BatchTaskManager()

    def _need_account(cookie_id: str) -> None:
        if not db.get_cookie(cookie_id):
            raise ValueError(f"账号 {cookie_id} 不存在")

    @router.get(
        "/accounts",
        tags=[TAG_ACCOUNTS],
        response_model=Envelope[List[AccountInfo]],
        summary="列出闲鱼账号、在线与风控状态",
    )
    async def list_accounts():
        from XianyuAutoAsync import XianyuLive

        out = []
        for cid in db.get_all_cookies().keys():
            d = db.get_cookie_details(cid) or {}
            g = risk_registry.get(cid)
            out.append(
                AccountInfo(
                    cookie_id=cid,
                    nickname=d.get("nickname", ""),
                    remark=d.get("remark", ""),
                    enabled=db.get_cookie_status(cid),
                    online=XianyuLive.get_instance(cid) is not None,
                    risk_blocked=g.is_blocked,
                    risk_remaining_seconds=g.remaining_seconds,
                )
            )
        return ok(out)

    @router.get(
        "/profiles",
        tags=[TAG_ACCOUNTS],
        response_model=Envelope[List[ProfileOut]],
        summary="列出流水线预设",
    )
    async def list_profiles():
        return ok(
            [
                ProfileOut(
                    id=p["id"],
                    name=p["name"],
                    description=p.get("description", ""),
                    config=PrePublishPipelineConfig(**(p.get("config") or {})),
                )
                for p in store.list_profiles()
            ]
        )

    @router.get("/items", tags=[TAG_ITEMS], response_model=Envelope[ItemListData], summary="查询商品列表")
    @safe
    async def list_items(
        cookie_id: str = Query(...),
        status: Literal["on_sale", "off_shelf", "all"] = "all",
        sync_remote: bool = False,
        page: int = Query(1, ge=1),
        page_size: int = Query(20, ge=1, le=100),
    ):
        _need_account(cookie_id)
        if sync_remote:
            from XianyuAutoAsync import XianyuLive

            inst = XianyuLive.get_instance(cookie_id)
            if not inst:
                raise ValueError("账号未在线，无法同步线上商品")
            await inst.get_all_items(page_size=20, max_pages=3)
        rows = db.get_items_by_cookie(cookie_id)
        if status != "all":
            rows = [r for r in rows if (r.get("listing_status") or "on_sale") == status]
        total = len(rows)
        rows = rows[(page - 1) * page_size: page * page_size]
        items = [
            ItemInfo(
                item_id=str(r["item_id"]),
                cookie_id=cookie_id,
                title=r.get("item_title") or "",
                description=r.get("item_description") or "",
                price=str(r.get("item_price") or ""),
                image=r.get("item_image") or "",
                category=r.get("item_category") or "",
                listing_status=r.get("listing_status") or "on_sale",
                updated_at=str(r.get("updated_at") or ""),
            )
            for r in rows
        ]
        return ok(ItemListData(total=total, page=page, page_size=page_size, items=items))

    @router.get("/items/{item_id}", tags=[TAG_ITEMS], response_model=Envelope[ItemInfo], summary="查询本地或线上商品详情")
    @safe
    async def get_item(
        item_id: str,
        cookie_id: str = Query(...),
        fetch_remote: bool = Query(False, description="为 true 时通过 Mtop 直连拉取线上最新详情"),
    ):
        _need_account(cookie_id)
        remote: Optional[Dict[str, Any]] = None
        if fetch_remote:
            remote = await lifecycle.get_remote_item_detail(cookie_id, item_id)
        r = db.get_item_info(cookie_id, item_id)
        if not r and not remote:
            return err("ITEM_NOT_FOUND", "本地未找到该商品（可传 fetch_remote=true 拉取线上详情）", 404)
        base = r or {}
        return ok(
            ItemInfo(
                item_id=item_id,
                cookie_id=cookie_id,
                title=(remote or {}).get("title") or base.get("item_title") or "",
                description=(remote or {}).get("description") or base.get("item_description") or "",
                price=str((remote or {}).get("price") or base.get("item_price") or ""),
                image=(remote or {}).get("image") or base.get("item_image") or "",
                category=base.get("item_category") or "",
                listing_status=(remote or {}).get("listing_status") or base.get("listing_status") or "on_sale",
                browse_count=(remote or {}).get("browse_count"),
                want_count=(remote or {}).get("want_count"),
                updated_at=str(base.get("updated_at") or ""),
            )
        )

    @router.post(
        "/media/upload",
        tags=[TAG_ITEMS],
        response_model=Envelope[UploadMediaData],
        summary="上传商品图片或渲染封面卡片",
    )
    @safe
    async def upload_media(req: UploadMediaRequest):
        _need_account(req.cookie_id)
        if req.render_card:
            from app.services.cover_generator import render_card

            rc = req.render_card
            source = await asyncio.to_thread(render_card, rc.title, rc.subtitle, rc.bullets, rc.theme)
        elif req.source:
            source = req.source
        else:
            raise ValueError("source 与 render_card 至少提供一个")
        return ok(UploadMediaData(**await lifecycle.upload_item_image(req.cookie_id, source)))

    @router.post(
        "/items/prepare",
        tags=[TAG_ITEMS],
        response_model=Envelope[PrepareItemData],
        summary="上架前流水线预览（Dry-Run，不发往闲鱼）",
    )
    @safe
    async def prepare(req: PrepareItemRequest):
        res = await item_publisher.prepare_item(
            store,
            db,
            {
                "cookie_id": req.cookie_id,
                "title": req.title,
                "description": req.description,
                "images": req.images,
                "profile_id": req.profile_id,
                "pipeline": req.pipeline.model_dump(exclude_unset=True) if req.pipeline else None,
            },
        )
        b64 = base64.b64encode(res.cover_image_bytes).decode() if res.cover_image_bytes else None
        return ok(
            PrepareItemData(
                final_title=res.final_title,
                final_description=res.final_description,
                cover_preview_base64=b64,
                compliance=ComplianceInfo(**res.compliance),
                warnings=res.warnings,
            )
        )

    @router.post(
        "/items",
        tags=[TAG_ITEMS],
        response_model=Envelope[CreateItemData],
        summary="创建商品（直通 / 流水线包装；可一站式绑定自动发货）",
    )
    @safe
    async def create_item(req: CreateItemOpenRequest):
        _need_account(req.cookie_id)
        body = req.model_dump()
        body["pipeline"] = req.pipeline.model_dump(exclude_unset=True) if req.pipeline else None
        out = await item_publisher.create_item(lifecycle, store, db, body)
        msg = "商品发布成功" + ("并已绑定自动发货规则" if out.get("delivery_rule_id") else "")
        if out.get("listing_status") == "draft":
            msg = "已存为本地待发草稿"
        return ok(CreateItemData(**{k: v for k, v in out.items() if k in CreateItemData.model_fields}), msg)

    @router.put("/items/{item_id}", tags=[TAG_ITEMS], response_model=Envelope[ShelfResult], summary="编辑商品（支持多规格SKU）")
    @safe
    async def edit_item(item_id: str, req: EditItemRequest):
        _need_account(req.cookie_id)
        imgs = [await lifecycle.upload_item_image(req.cookie_id, s) for s in req.images] or None
        skus_dump = [s.model_dump() for s in req.skus] if req.skus else None
        if skus_dump:
            for s in skus_dump:
                if s.get("image_url") and not str(s["image_url"]).startswith("http"):
                    up_sku = await lifecycle.upload_item_image(req.cookie_id, s["image_url"])
                    s["image_url"] = up_sku["url"]
        r = await lifecycle.edit_item(
            req.cookie_id,
            item_id,
            {"title": req.title, "description": req.description, "price": req.price, "skus": skus_dump},
            imgs,
        )
        if skus_dump and any(s.get("delivery_content") for s in skus_dump):
            item_row = db.get_item_info(req.cookie_id, item_id) or {}
            item_publisher.bind_multi_spec_delivery(
                db, req.cookie_id, item_id, req.title or item_row.get("item_title") or item_id, skus_dump
            )
        return ok(ShelfResult(**r))

    @router.post(
        "/items/{item_id}/downshelf",
        tags=[TAG_ITEMS],
        response_model=Envelope[ShelfResult],
        summary="商品下架（mtop.taobao.idle.item.downshelf v2.0）",
    )
    @safe
    async def downshelf(item_id: str, req: CookieOnly):
        _need_account(req.cookie_id)
        return ok(ShelfResult(**await lifecycle.downshelf_item(req.cookie_id, item_id)), "商品已下架")

    @router.post(
        "/items/{item_id}/reshelf",
        tags=[TAG_ITEMS],
        response_model=Envelope[ShelfResult],
        summary="商品重新上架（editDetail + edit，强制 itemStatus=0）",
    )
    @safe
    async def reshelf(item_id: str, req: ReshelfRequest):
        _need_account(req.cookie_id)
        overrides: Dict[str, Any] = {"title": req.title, "description": req.description, "price": req.price}
        inline_pipe = req.pipeline.model_dump(exclude_unset=True) if req.pipeline else None
        if req.profile_id is not None or inline_pipe:
            cfg = item_publisher.resolve_pipeline_config(store, req.profile_id, inline_pipe)
            if (req.title or req.description) and (cfg.title_mode != "raw" or cfg.description_mode != "raw"):
                from app.services.pre_publish_pipeline import run_pipeline

                res = await run_pipeline(
                    cfg,
                    req.title or "",
                    req.description or "",
                    cookie_id=req.cookie_id,
                    checker=ComplianceChecker.from_settings(db),
                )
                overrides["title"] = res.final_title if req.title else None
                overrides["description"] = res.final_description if req.description else None
        imgs = [await lifecycle.upload_item_image(req.cookie_id, s) for s in req.images] or None
        return ok(ShelfResult(**await lifecycle.reshelf_item(req.cookie_id, item_id, overrides, imgs)), "商品已重新上架")

    @router.post(
        "/items/{item_id}/polish",
        tags=[TAG_ITEMS],
        response_model=Envelope[ShelfResult],
        summary="商品擦亮（重复擦亮视为幂等成功）",
    )
    @safe
    async def polish(item_id: str, req: CookieOnly):
        _need_account(req.cookie_id)
        r = await lifecycle.polish_item(req.cookie_id, item_id)
        return ok(ShelfResult(item_id=item_id, **r))

    @router.post(
        "/items/batch-shelf",
        tags=[TAG_ACCOUNTS],
        response_model=Envelope[TaskData],
        summary="批量上下架/擦亮（异步串行，8~20s 随机间隔）",
    )
    @safe
    async def batch_shelf(req: BatchShelfRequest):
        _need_account(req.cookie_id)
        return ok(TaskData(**batches.create(lifecycle, req)), "任务已创建")

    @router.get(
        "/tasks/{task_id}",
        tags=[TAG_ACCOUNTS],
        response_model=Envelope[TaskData],
        summary="查询批量任务进度",
    )
    async def get_task(task_id: str):
        t = batches.tasks.get(task_id)
        if not t:
            return err("TASK_NOT_FOUND", "任务不存在", 404)
        return ok(TaskData(**t))

    @router.get(
        "/catalog",
        tags=[TAG_ITEMS],
        response_model=Envelope[List[CatalogOut]],
        summary="查询待发预设货盘池列表（含已自动预生成的标题/正文/封面状态）",
    )
    @safe
    async def open_list_catalog(
        cookie_id: Optional[str] = Query(default=None),
        status: Optional[str] = Query(default=None),
    ):
        rows = store.list_catalog(cookie_id, status)
        return ok([CatalogOut(**{k: r.get(k) for k in CatalogOut.model_fields}) for r in rows])

    @router.post(
        "/catalog/import",
        tags=[TAG_ITEMS],
        response_model=Envelope[List[CatalogImportResultItem]],
        summary="批量上传商品入池并自动后台生成标题、正文与封面图（等待每日定时限额上架）",
    )
    @safe
    async def open_import_catalog(body: CatalogImportIn, background_tasks: BackgroundTasks):
        _need_account(body.cookie_id)
        results = _enqueue_catalog_import(store, db, body, background_tasks)
        precheck = []
        if body.check_delivery_links:
            if len(body.items) > 100:
                raise ValueError("单次网盘预检最多支持 100 条商品")
            for entry in body.items:
                precheck.append({"raw_title": entry.raw_title, **await check_open_delivery_content(entry.delivery_content)})
            for result, checked in zip(results, precheck):
                result["delivery_check"] = {key: value for key, value in checked.items() if key != "raw_title"}
        return ok(
            [CatalogImportResultItem(**r) for r in results],
            "已入池并启动后台自动预生成任务" if body.auto_prepare else "已原样入池待发",
        )

    return router


# ----------------------------------------------------------------- admin router (UI)
class KeyCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)


class CatalogImportItem(BaseModel):
    raw_title: str
    price: float = Field(ge=0)
    delivery_content: str = ""
    image_url: str = ""
    description: str = ""


class CatalogImportIn(BaseModel):
    cookie_id: str
    profile_id: Optional[int] = None
    pipeline: Optional[PipelineInlineIn] = None
    auto_prepare: bool = Field(
        default=True, description="导入后是否自动运行流水线预生成标题、描述与封面图并固化到待发池"
    )
    check_delivery_links: bool = False
    items: List[CatalogImportItem] = Field(min_length=1, max_length=500)


class CatalogImportResultItem(BaseModel):
    id: int
    raw_title: str
    status: str
    compliance: ComplianceInfo
    delivery_check: Optional[Dict[str, Any]] = None


class CatalogOut(BaseModel):
    id: int
    cookie_id: str
    raw_title: str
    description: str = ""
    price: float
    delivery_content: str = ""
    image_url: str = ""
    profile_id: Optional[int] = None
    prepared_title: str = ""
    prepared_description: str = ""
    has_prepared_cover: bool = False
    prepared_at: Optional[str] = None
    compliance_level: str = "GREEN"
    status: str = "ready"
    item_id: Optional[str] = None
    error: str = ""
    created_at: str = ""
    published_at: Optional[str] = None


class CatalogActionIn(BaseModel):
    profile_id: Optional[int] = None
    pipeline: Optional[PipelineInlineIn] = None


class CatalogUpdateIn(BaseModel):
    prepared_title: str = Field(min_length=1, max_length=60)
    prepared_description: str = ""
    price: Optional[float] = Field(default=None, gt=0)
    delivery_content: Optional[str] = None
    status: Optional[Literal["draft", "ready"]] = None


async def _bg_prepare_catalog_batch(
    store: OpenApiStore,
    db,
    cookie_id: str,
    entry_ids: List[int],
    profile_id: Optional[int],
    inline_pipe: Optional[Dict[str, Any]],
) -> None:
    # 批量入池阶段统一先快速生成标题/描述与本地卡片兜底（buffer_limit=0），绝不在导入瞬间连环弹出多个浏览器标签页；
    # 若开启了后台自动补图开关，由调度器按最小冷却间隔（默认15分钟/张）平滑补齐水位线。
    for idx, eid in enumerate(entry_ids):
        try:
            await item_publisher.pregenerate_catalog_entry(
                store,
                db,
                eid,
                profile_id,
                inline_pipe,
                defer_gemini_if_buffer_full=True,
                buffer_limit=0,
            )
        except Exception:
            # pregenerate_catalog_entry 已将条目更新为 blocked 或 failed
            pass
        if idx < len(entry_ids) - 1:
            await asyncio.sleep(0.8)


def _enqueue_catalog_import(
    store: OpenApiStore, db, body: CatalogImportIn, background_tasks: BackgroundTasks
) -> List[Dict[str, Any]]:
    checker = ComplianceChecker.from_settings(db)
    inline_pipe = body.pipeline.model_dump(exclude_unset=True) if body.pipeline else None
    results: List[Dict[str, Any]] = []
    to_prepare: List[int] = []
    for it in body.items:
        rep = checker.check(it.raw_title, it.description, mode="strict")
        if rep.risk_level == "RED":
            status = "blocked"
        elif body.auto_prepare:
            status = "preparing"
        else:
            status = "ready"
        eid = store.add_catalog_entry(
            body.cookie_id,
            it.raw_title,
            it.price,
            it.delivery_content,
            it.image_url,
            it.description,
            body.profile_id,
            rep.risk_level,
            status,
            pipeline=inline_pipe,
        )
        if status == "preparing":
            to_prepare.append(eid)
        results.append({"id": eid, "raw_title": it.raw_title, "status": status, "compliance": rep.to_dict()})
    if to_prepare:
        background_tasks.add_task(
            _bg_prepare_catalog_batch, store, db, body.cookie_id, to_prepare, body.profile_id, inline_pipe
        )
    return results


class ComplianceWordlistIn(BaseModel):
    red: List[str] = Field(default_factory=list)
    yellow: List[str] = Field(default_factory=list)
    replacements: Dict[str, str] = Field(default_factory=dict)


class SchedulerAccountCfg(BaseModel):
    enabled: bool = False
    daily_quota: int = Field(default=3, ge=1, le=20)
    window_start: str = Field(default="08:30", pattern=r"^\d{2}:\d{2}$")
    window_end: str = Field(default="22:00", pattern=r"^\d{2}:\d{2}$")
    min_gap_minutes: int = Field(default=30, ge=1, le=600)
    prioritize_low_price: bool = False
    profile_id: Optional[int] = None
    polish_enabled: bool = False
    polish_times: str = Field(default="09:15,12:30,19:30", max_length=80)
    gemini_auto_replenish: bool = False
    gemini_cover_buffer: int = Field(default=8, ge=0, le=50)
    gemini_min_interval_minutes: int = Field(default=15, ge=5, le=240)
    stale_enabled: bool = False
    stale_days: int = Field(default=14, ge=1, le=365)
    stale_action: Literal["downshelf", "downshelf_reshelf", "reshelf_retitled"] = "downshelf"
    stale_dry_run: bool = True
    metrics_enabled: bool = False
    metrics_refresh_times: str = Field(default="13:00,21:30", max_length=80)
    audit_check_minutes: int = Field(default=90, ge=90, le=10080)
    auto_downshelf_audit_blocked: bool = False
    delivery_link_check_enabled: bool = False
    delivery_link_check_interval_hours: int = Field(default=24, ge=12, le=720)
    auto_downshelf_dead_link: bool = False
    ops_alerts_enabled: bool = False
    followup_enabled: bool = False
    followup_delay_minutes: int = Field(default=20, ge=5, le=180)
    followup_max_age_minutes: int = Field(default=90, ge=15, le=720)
    followup_window_start: str = Field(default="09:00", pattern=r"^\d{2}:\d{2}$")
    followup_window_end: str = Field(default="22:30", pattern=r"^\d{2}:\d{2}$")
    followup_cooldown_days: int = Field(default=7, ge=1, le=90)
    followup_template: str = Field(default="", max_length=200)
    auto_republish_enabled: bool = False
    auto_republish_delay_minutes: int = Field(default=5, ge=0, le=1440)
    auto_republish_daily_limit: int = Field(default=10, ge=1, le=50)


class DeliveryLinkCheckIn(BaseModel):
    contents: List[str] = Field(min_length=1, max_length=100)


class RadarSearchIn(BaseModel):
    cookie_id: str
    keyword: str = ""
    category: str = "all"
    pages: int = Field(default=2, ge=1, le=3)
    rows_per_page: int = Field(default=20, ge=5, le=30)
    min_want: int = Field(default=0, ge=0)
    min_price: Optional[float] = Field(default=None, ge=0)
    max_price: Optional[float] = Field(default=None, ge=0)
    sort_by: Literal["want_desc", "hot_score", "price_asc", "newest"] = "want_desc"


class RadarCloneIn(BaseModel):
    cookie_id: str
    source_item_id: str = ""
    source_title: str = Field(min_length=1, max_length=120)
    price: float = Field(gt=0)
    delivery_content: str = ""
    profile_id: Optional[int] = None
    pipeline: Optional[PipelineInlineIn] = None
    auto_prepare: bool = True
    quick_clone: bool = False


class RadarExportIn(BaseModel):
    query_keyword: str = ""
    items: List[Dict[str, Any]] = Field(min_length=1, max_length=500)


def create_open_api_admin_router(
    db,
    store: OpenApiStore,
    lifecycle: XianyuItemLifecycleService,
    scheduler: ShelfScheduler,
    get_current_user: Callable,
) -> APIRouter:
    """给 Web 管理后台用（管理员 JWT）。"""
    router = APIRouter(prefix="/api/open-api", tags=["OpenAPI 管理(后台)"])

    def admin(user: Dict[str, Any] = Depends(get_current_user)):
        if user.get("username") != "admin":
            raise HTTPException(status_code=403, detail="需要管理员权限")
        return user

    @router.get("/keys")
    def keys(_: Dict = Depends(admin)):
        return {"success": True, "keys": store.list_keys()}

    @router.post("/keys")
    def create_key(body: KeyCreateIn, _: Dict = Depends(admin)):
        return {"success": True, **store.create_key(body.name)}

    @router.delete("/keys/{key_id}")
    def revoke_key(key_id: int, _: Dict = Depends(admin)):
        if not store.revoke_key(key_id):
            raise HTTPException(404, "Key 不存在")
        return {"success": True}

    @router.get("/compliance-wordlist")
    def get_wordlist(_: Dict = Depends(admin)):
        return {"success": True, **ComplianceChecker.get_custom_wordlist(db)}

    @router.put("/compliance-wordlist")
    def save_wordlist(body: ComplianceWordlistIn, _: Dict = Depends(admin)):
        saved = ComplianceChecker.save_custom_wordlist(db, body.red, body.yellow, body.replacements)
        return {"success": True, "custom": saved}

    @router.get("/profiles")
    def profiles(_: Dict = Depends(admin)):
        return {"success": True, "profiles": store.list_profiles()}

    @router.post("/profiles")
    def create_profile(body: ProfileIn, _: Dict = Depends(admin)):
        try:
            pid = store.create_profile(body.name, body.description, body.config.model_dump())
        except Exception as exc:
            raise HTTPException(400, f"创建失败（名称可能重复）: {exc}")
        return {"success": True, "id": pid}

    @router.put("/profiles/{profile_id}")
    def update_profile(profile_id: int, body: ProfileIn, _: Dict = Depends(admin)):
        if not store.update_profile(profile_id, body.name, body.description, body.config.model_dump()):
            raise HTTPException(404, "预设不存在")
        return {"success": True}

    @router.delete("/profiles/{profile_id}")
    def delete_profile(profile_id: int, _: Dict = Depends(admin)):
        if not store.delete_profile(profile_id):
            raise HTTPException(404, "预设不存在")
        return {"success": True}

    @router.get("/catalog")
    def catalog(cookie_id: Optional[str] = None, status: Optional[str] = None, _: Dict = Depends(admin)):
        return {"success": True, "items": store.list_catalog(cookie_id, status)}

    @router.post("/catalog/import")
    async def catalog_import(
        body: CatalogImportIn, background_tasks: BackgroundTasks, _: Dict = Depends(admin)
    ):
        if not db.get_cookie(body.cookie_id):
            raise HTTPException(404, "账号不存在")
        results = _enqueue_catalog_import(store, db, body, background_tasks)
        return {"success": True, "results": results}

    @router.put("/catalog/{entry_id}")
    def catalog_update(entry_id: int, body: CatalogUpdateIn, _: Dict = Depends(admin)):
        if not store.update_catalog_prepared_text(
            entry_id,
            body.prepared_title,
            body.prepared_description,
            body.price,
            body.delivery_content,
            body.status,
        ):
            raise HTTPException(404, "条目不存在")
        return {"success": True}

    @router.get("/catalog/{entry_id}/cover")
    def catalog_cover(entry_id: int, _: Dict = Depends(admin)):
        import os

        e = store.get_catalog_entry(entry_id)
        if not e:
            raise HTTPException(404, "条目不存在")
        cover_path = e.get("prepared_cover_path") or ""
        if not cover_path or not os.path.isfile(cover_path):
            return {"success": False, "cover_base64": None}
        with open(cover_path, "rb") as f:
            return {"success": True, "cover_base64": base64.b64encode(f.read()).decode()}

    @router.delete("/catalog/{entry_id}")
    def catalog_delete(entry_id: int, _: Dict = Depends(admin)):
        if not store.delete_catalog_entry(entry_id):
            raise HTTPException(404, "条目不存在")
        return {"success": True}

    @router.post("/catalog/{entry_id}/preview")
    async def catalog_preview(
        entry_id: int,
        body: Optional[CatalogActionIn] = Body(default=None),
        _: Dict = Depends(admin),
    ):
        import os

        e = store.get_catalog_entry(entry_id)
        if not e:
            raise HTTPException(404, "条目不存在")
        prof_id = body.profile_id if (body and body.profile_id is not None) else e["profile_id"]
        inline_pipe = body.pipeline.model_dump(exclude_unset=True) if (body and body.pipeline) else None
        try:
            gen = await item_publisher.pregenerate_catalog_entry(store, db, entry_id, prof_id, inline_pipe)
        except ComplianceRejectedError as exc:
            return {"success": False, "code": "COMPLIANCE_REJECTED", "message": str(exc), "hits": exc.report.hits}
        except Exception as exc:
            return {"success": False, "code": "PIPELINE_ERROR", "message": str(exc)}
        cover_b64 = None
        cpath = gen.get("prepared_cover_path") or ""
        if cpath and os.path.isfile(cpath):
            with open(cpath, "rb") as f:
                cover_b64 = base64.b64encode(f.read()).decode()
        return {
            "success": True,
            "final_title": gen["prepared_title"],
            "final_description": gen["prepared_description"],
            "cover_preview_base64": cover_b64,
            "compliance": gen["compliance"],
            "warnings": gen["warnings"],
        }

    @router.post("/catalog/{entry_id}/publish")
    async def catalog_publish(
        entry_id: int,
        body: Optional[CatalogActionIn] = Body(default=None),
        _: Dict = Depends(admin),
    ):
        e = store.get_catalog_entry(entry_id)
        if not e:
            raise HTTPException(404, "条目不存在")
        if e["status"] not in ("ready", "draft", "failed"):
            raise HTTPException(409, f"当前状态 {e['status']} 不可发布")
        prof_id = body.profile_id if (body and body.profile_id is not None) else e["profile_id"]
        inline_pipe = body.pipeline.model_dump(exclude_unset=True) if (body and body.pipeline) else None
        try:
            out = await item_publisher.publish_prepared_catalog_entry(
                lifecycle, store, db, e, fallback_profile_id=prof_id, override_pipeline=inline_pipe
            )
        except (LifecycleError, ComplianceRejectedError, ValueError) as exc:
            store.update_catalog_status(entry_id, "failed", error=str(exc))
            r = _error_response(exc)
            return JSONResponse(status_code=r.status_code, content=json.loads(r.body))
        store.update_catalog_status(entry_id, "published", out["item_id"])
        return {
            "success": True,
            "item_id": out["item_id"],
            "delivery_rule_id": out.get("delivery_rule_id"),
            "warnings": out.get("warnings", []),
        }

    @router.get("/scheduler")
    def scheduler_get(_: Dict = Depends(admin)):
        cfg = scheduler.get_config()
        return {
            "success": True,
            "accounts": {cid: scheduler.account_cfg(cid) for cid in db.get_all_cookies()},
            "configured": list(cfg["accounts"].keys()),
            "last_run": scheduler.last_run,
            "last_polish": scheduler.last_polish,
        }

    @router.put("/scheduler/{cookie_id}")
    def scheduler_put(cookie_id: str, body: SchedulerAccountCfg, _: Dict = Depends(admin)):
        if not db.get_cookie(cookie_id):
            raise HTTPException(404, "账号不存在")
        cfg = scheduler.get_config()
        cfg["accounts"][cookie_id] = body.model_dump()
        scheduler.save_config(cfg)
        return {"success": True}

    @router.post("/scheduler/{cookie_id}/polish")
    async def scheduler_polish_now(cookie_id: str, _: Dict = Depends(admin)):
        if not db.get_cookie(cookie_id):
            raise HTTPException(404, "账号不存在")
        rec = await scheduler.run_polish(cookie_id, trigger="manual")
        return {"success": True, "polish": rec}

    @router.post("/scheduler/tick")
    async def scheduler_tick(_: Dict = Depends(admin)):
        return {"success": True, "report": await scheduler.tick()}

    @router.get("/metrics/overview/{cookie_id}")
    def metrics_get(cookie_id: str, _: Dict = Depends(admin)):
        if not db.get_cookie(cookie_id):
            raise HTTPException(404, "账号不存在")
        return {"success": True, **metrics_overview(db, cookie_id)}

    @router.post("/metrics/refresh/{cookie_id}")
    async def metrics_refresh(cookie_id: str, _: Dict = Depends(admin)):
        if not db.get_cookie(cookie_id):
            raise HTTPException(404, "账号不存在")
        return {"success": True, **await scheduler.refresh_metrics(cookie_id)}

    @router.post("/delivery-links/check")
    async def delivery_link_check(body: DeliveryLinkCheckIn, _: Dict = Depends(admin)):
        results = []
        for index, value in enumerate(body.contents):
            if index:
                await asyncio.sleep(random.uniform(2, 4))
            results.append(await check_open_delivery_content(value))
        return {"success": True, "results": results}

    @router.get("/delivery-links/status/{cookie_id}")
    def delivery_link_status(cookie_id: str, _: Dict = Depends(admin)):
        if not db.get_cookie(cookie_id):
            raise HTTPException(404, "账号不存在")
        return {"success": True, "items": list_delivery_link_statuses(db, cookie_id)}

    @router.get("/followup/logs")
    def followup_logs(cookie_id: Optional[str] = None, limit: int = 50, _: Dict = Depends(admin)):
        return {"success": True, "logs": scheduler.followup_service.list_logs(cookie_id, limit=min(200, max(1, limit)))}

    @router.post("/followup/run/{cookie_id}")
    async def followup_run(cookie_id: str, dry_run: bool = False, _: Dict = Depends(admin)):
        if not db.get_cookie(cookie_id):
            raise HTTPException(404, "账号不存在")
        cfg = scheduler.account_cfg(cookie_id)
        rep = await scheduler.followup_service.process_account(cookie_id, cfg, dry_run=dry_run)
        return {"success": True, **rep}

    @router.get("/republish/logs")
    def republish_logs(cookie_id: Optional[str] = None, limit: int = 50, _: Dict = Depends(admin)):
        return {
            "success": True,
            "logs": scheduler.republish_service.list_logs(cookie_id, limit=min(200, max(1, limit))),
        }

    @router.post("/republish/run/{cookie_id}")
    async def republish_run(cookie_id: str, dry_run: bool = False, _: Dict = Depends(admin)):
        if not db.get_cookie(cookie_id):
            raise HTTPException(404, "账号不存在")
        cfg = scheduler.account_cfg(cookie_id)
        rep = await scheduler.republish_service.process_account(cookie_id, cfg, dry_run=dry_run)
        return {"success": True, **rep}

    @router.get("/radar/categories")
    def radar_categories(_: Dict = Depends(admin)):
        from app.services.xianyu_radar import XianyuRadarService
        return {"success": True, "categories": XianyuRadarService.categories()}

    @router.post("/radar/search")
    async def radar_search(body: RadarSearchIn, _: Dict = Depends(admin)):
        from app.services.xianyu_radar import XianyuRadarService
        if not db.get_cookie(body.cookie_id):
            raise HTTPException(404, "账号不存在")
        radar = XianyuRadarService(db, lifecycle)
        try:
            res = await radar.search_hot_items(
                body.cookie_id,
                keyword=body.keyword,
                category=body.category,
                pages=body.pages,
                rows_per_page=body.rows_per_page,
                min_want=body.min_want,
                min_price=body.min_price,
                max_price=body.max_price,
                sort_by=body.sort_by,
            )
            return {"success": True, **res}
        except LifecycleError as exc:
            r = _error_response(exc)
            return JSONResponse(status_code=r.status_code, content=json.loads(r.body))

    @router.post("/radar/clone")
    async def radar_clone(body: RadarCloneIn, background_tasks: BackgroundTasks, _: Dict = Depends(admin)):
        if not db.get_cookie(body.cookie_id):
            raise HTTPException(404, "账号不存在")
        clean_title = body.source_title.strip()[:80]
        source_desc = ""
        if body.source_item_id:
            try:
                raw_detail = await lifecycle.mtop(
                    body.cookie_id, "mtop.taobao.idle.pc.detail", "1.0", {"itemId": str(body.source_item_id)}
                )
                item_do = raw_detail.get("itemDO") if isinstance(raw_detail.get("itemDO"), dict) else {}
                source_desc = str(item_do.get("desc") or "").strip()[:300]
            except Exception:
                source_desc = ""

        ref_note = (
            f"参考爆款卖点方向：{source_desc or clean_title}（请用全新原创自然口吻改写标题、详情与封面，勿照搬原文）"
        )
        checker = ComplianceChecker.from_settings(db)
        rep = checker.check(clean_title, ref_note, mode="strict")
        inline_pipe = body.pipeline.model_dump(exclude_unset=True) if body.pipeline else None
        needs_completion = bool(body.quick_clone and not body.delivery_content.strip())
        if rep.risk_level == "RED":
            status = "blocked"
        elif body.auto_prepare:
            status = "preparing_draft" if needs_completion else "preparing"
        else:
            status = "draft" if needs_completion else "ready"

        eid = store.add_catalog_entry(
            body.cookie_id,
            clean_title,
            body.price,
            body.delivery_content.strip(),
            "",
            ref_note,
            body.profile_id,
            rep.risk_level,
            status,
            pipeline=inline_pipe,
        )
        if status in ("preparing", "preparing_draft"):
            background_tasks.add_task(
                _bg_prepare_catalog_batch, store, db, body.cookie_id, [eid], body.profile_id, inline_pipe
            )
        return {
            "success": True,
            "needs_completion": needs_completion,
            "entry": {"id": eid, "raw_title": clean_title, "status": status, "compliance": rep.to_dict()},
        }

    @router.post("/radar/export")
    def radar_export(body: RadarExportIn, _: Dict = Depends(admin)):
        from datetime import datetime
        from fastapi.responses import Response
        from app.services.xianyu_radar import export_radar_items_xlsx

        xlsx_bytes = export_radar_items_xlsx(body.items, query_keyword=body.query_keyword)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"xianyu_radar_{ts}.xlsx"
        return Response(
            content=xlsx_bytes,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @router.post("/accounts/{cookie_id}/send-login-qr")
    async def send_account_login_qr(cookie_id: str, reason: str = "手动触发重新扫码登录", _: Dict = Depends(admin)):
        import json as _json
        from app.services.feishu_qr_alert import trigger_token_expired_qr_login

        feishu_configs: List[Dict[str, Any]] = []
        for ch in db.get_notification_channels():
            if not ch.get("enabled"):
                continue
            if str(ch.get("type") or "").lower() not in ("feishu", "lark"):
                continue
            cfg = ch.get("config") or {}
            if isinstance(cfg, str):
                try:
                    cfg = _json.loads(cfg)
                except Exception:
                    cfg = {}
            if isinstance(cfg, dict) and cfg.get("webhook_url"):
                feishu_configs.append(cfg)
        if not feishu_configs:
            raise HTTPException(status_code=400, detail="未找到已启用的飞书通知渠道")
        return await trigger_token_expired_qr_login(cookie_id, reason, feishu_configs)

    @router.get("/gemini-bridge/status")
    async def gemini_bridge_status(_: Dict = Depends(admin)):
        try:
            url = await resolve_auto_chat_url(timeout_sec=2.0)
            return {"success": True, "online": True, "url": url}
        except GeminiBridgeUnavailableError as exc:
            return {"success": True, "online": False, "message": str(exc)}

    return router
