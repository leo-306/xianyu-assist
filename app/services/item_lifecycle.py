"""闲鱼商品生命周期服务（API-2）：上传图片 / 发布 / 下架 / 重新上架 / 编辑 / 擦亮。

协议铁律（见 AGENTS.md §4）：
- 下架 ``mtop.taobao.idle.item.downshelf`` 版本必须是 2.0；
- 重新上架 = ``editDetail`` 读详情 → 强制 ``itemStatus="0"`` → ``edit`` 提交；
- 每次请求合并响应 Set-Cookie 的新 ``_m_h5_tk`` 并回写数据库；
- 所有请求经 ``utils.risk_control.guarded_call`` 限流/熔断。
"""

from __future__ import annotations

import asyncio
import base64
import copy
import io
import json
import os
import tempfile
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

import aiohttp
from loguru import logger
from PIL import Image

from utils.risk_control import RiskControlBlocked, guarded_call, is_risk_control_error
from utils.user_agents import CHROME_UA
from utils.xianyu_utils import generate_sign, trans_cookies

APP_KEY = "34839810"
MTOP_HOST = "https://h5api.m.goofish.com/h5"
DEFAULT_CAT = {"cat_id": "50023914", "cat_name": "电子资料", "channel_cat_id": "202036301"}
TOKEN_EXPIRED_MARKERS = ("TOKEN_EXOIRED", "TOKEN_EXPIRED", "FAIL_SYS_TOKEN_EMPTY", "FAIL_SYS_ILLEGAL_ACCESS")
# 本地路径上传仅允许这些根目录，避免 API 被用于读取任意文件
ALLOWED_LOCAL_ROOTS = [os.path.abspath("data"), os.path.abspath("static"), tempfile.gettempdir()]

EDIT_ALLOWED_KEYS = {
    "itemId", "itemStatus", "freebies", "itemTypeStr", "quantity", "simpleItem", "imageInfoDOList",
    "itemTextDTO", "itemLabelExtList", "itemPriceDTO", "userRightsProtocols", "itemPostFeeDTO",
    "itemAddrDTO", "defaultPrice", "itemCatDTO", "uniqueCode", "sourceId", "bizcode", "publishScene",
    "itemSkuList", "propertyImageList",
}


class LifecycleError(Exception):
    code = "MTOP_UPSTREAM_ERROR"
    http_status = 502

    def __init__(self, message: str, ret: Optional[List[str]] = None, extra: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.ret = ret or []
        self.extra = extra or {}


class AccountOfflineError(LifecycleError):
    code, http_status = "ACCOUNT_OFFLINE", 401


class SellerVerifyRequiredError(LifecycleError):
    code, http_status = "SELLER_VERIFY_REQUIRED", 403


class RiskBlockedError(LifecycleError):
    code, http_status = "RISK_CONTROL_BLOCKED", 409


class UpstreamError(LifecycleError):
    code, http_status = "MTOP_UPSTREAM_ERROR", 502


class ValidationFailure(LifecycleError):
    code, http_status = "VALIDATION_ERROR", 422


def _merge_token_cookies(cookies_str: str, set_cookie_headers: List[str]) -> str:
    updates = {}
    for raw in set_cookie_headers:
        pair = raw.split(";", 1)[0].strip()
        if "=" in pair:
            k, v = pair.split("=", 1)
            if k in ("_m_h5_tk", "_m_h5_tk_enc"):
                updates[k] = v
    if not updates:
        return cookies_str
    try:
        cur = trans_cookies(cookies_str) if cookies_str else {}
    except ValueError:
        cur = {}
    cur.update(updates)
    return "; ".join(f"{k}={v}" for k, v in cur.items())


def _build_sku_fields(skus: Optional[List[Dict[str, Any]]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Optional[float], Optional[int]]:
    """按闲鱼 PC 端 p_publish-index.js 真值结构构造 itemSkuList 与 propertyImageList。"""
    if not skus:
        return [], [], None, None
    sku_list: List[Dict[str, Any]] = []
    prop_images: List[Dict[str, Any]] = []
    seen_prop_img: set = set()
    min_price: Optional[float] = None
    total_qty = 0
    for s in skus:
        spec_name = str(s.get("spec_name") or s.get("propertyKey") or "版本").strip() or "版本"
        spec_val = str(s.get("spec_value") or s.get("propertyValue") or "").strip()
        if not spec_val:
            raise ValidationFailure("多规格 SKU 缺少 spec_value")
        price_f = float(s["price"])
        if price_f <= 0:
            raise ValidationFailure(f"规格 {spec_val} 价格必须大于 0")
        qty = max(1, min(9999, int(s.get("quantity") or 99)))
        prop_list = [{"propertyText": spec_name, "valueText": spec_val}]
        sec_name = str(s.get("second_spec_name") or s.get("secondPropertyKey") or "").strip()
        sec_val = str(s.get("second_spec_value") or s.get("secondPropertyValue") or "").strip()
        if sec_name and sec_val:
            prop_list.append({"propertyText": sec_name, "valueText": sec_val})
        sku_list.append({
            "priceInCent": str(int(round(price_f * 100))),
            "quantity": qty,
            "propertyList": prop_list,
        })
        img_url = str(s.get("image_url") or "").strip()
        if img_url and (spec_name, spec_val) not in seen_prop_img:
            seen_prop_img.add((spec_name, spec_val))
            prop_images.append({
                "property": {"propertyText": spec_name, "valueText": spec_val},
                "url": img_url,
            })
        min_price = price_f if min_price is None else min(min_price, price_f)
        total_qty += qty
    return sku_list, prop_images, min_price, total_qty


def build_publish_payload(
    title: str,
    description: str,
    price: float,
    images: List[Dict[str, Any]],
    category: Optional[Dict[str, str]] = None,
    location: Optional[Dict[str, Any]] = None,
    quantity: int = 1,
    free_shipping: bool = True,
    orig_price: float = 0,
    skus: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """按 ``data/captured_publish_payload.json`` 与 PC 端多规格真值结构构造发布载荷。"""
    cat = {**DEFAULT_CAT, **(category or {})}
    text = f"{title}\n{description}" if description and description != title else title
    sku_list, prop_images, min_sku_price, total_sku_qty = _build_sku_fields(skus)
    effective_price = min_sku_price if min_sku_price is not None else float(price)
    effective_qty = total_sku_qty if total_sku_qty is not None else max(1, int(quantity))
    payload: Dict[str, Any] = {
        "freebies": False,
        "itemTypeStr": "b",
        "quantity": str(effective_qty),
        "simpleItem": "false" if sku_list else "true",
        "imageInfoDOList": [
            {
                "extraInfo": {"isH": "false", "isT": "false", "raw": "false"},
                "isQrCode": False,
                "url": img["url"],
                "heightSize": img["heightSize"],
                "widthSize": img["widthSize"],
                "major": idx == 0,
                "type": 0,
                "status": "done",
            }
            for idx, img in enumerate(images)
        ],
        "itemTextDTO": {"desc": text, "title": text, "titleDescSeparate": False},
        "itemLabelExtList": [
            {
                "channelCateName": cat["cat_name"], "valueId": None, "channelCateId": cat["channel_cat_id"],
                "valueName": None, "tbCatId": None, "subPropertyId": None, "labelType": "common",
                "subValueId": None, "labelId": None, "propertyName": "分类", "isUserClick": "0",
                "isUserCancel": None, "from": "newPublishChoice", "propertyId": "-10000",
                "labelFrom": "newPublish", "text": cat["cat_name"],
                "properties": f"-10000##分类:{cat['channel_cat_id']}##{cat['cat_name']}",
            }
        ],
        "itemPriceDTO": {"priceInCent": str(int(round(effective_price * 100)))},
        "userRightsProtocols": [],
        "itemPostFeeDTO": {"canFreeShipping": bool(free_shipping), "supportFreight": bool(free_shipping),
                           "onlyTakeSelf": False},
        "itemAddrDTO": _camel_location(location or {}),
        "defaultPrice": False,
        "itemCatDTO": {"catId": cat["cat_id"], "catName": cat["cat_name"], "channelCatId": cat["channel_cat_id"]},
        "uniqueCode": uuid.uuid4().hex,
        "sourceId": "pcMainPublish",
        "bizcode": "pcMainPublish",
        "publishScene": "pcMainPublish",
    }
    if sku_list:
        payload["itemSkuList"] = sku_list
        if prop_images:
            payload["propertyImageList"] = prop_images
    if orig_price and float(orig_price) > 0:
        payload["itemPriceDTO"]["origPriceInCent"] = str(int(round(float(orig_price) * 100)))
    return payload


def _camel_location(loc: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "area": loc.get("area"), "city": loc.get("city"), "divisionId": loc.get("division_id"),
        "gps": loc.get("gps"), "poiId": loc.get("poi_id"), "poiName": loc.get("poi_name"),
        "prov": loc.get("prov"),
    }


def _to_bool(v: Any) -> bool:
    if isinstance(v, str):
        return v.strip().lower() == "true"
    return bool(v)


def _detail_int(value):
    try:
        return int(str(value).strip())
    except ValueError:
        return None


def build_edit_payload(
    detail: Dict[str, Any],
    item_id: str,
    item_status: Optional[str],
    overrides: Optional[Dict[str, Any]] = None,
    images: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """由 editDetail 返回构造 edit 载荷。

    ``item_status`` 不为 None 时强制覆盖（重上架必须传 "0"，下架态读出的 -2 会让接口
    返回 SUCCESS 但商品仍是下架态）；为 None 则保持原状态。
    """
    payload = {k: copy.deepcopy(v) for k, v in detail.items() if k in EDIT_ALLOWED_KEYS and v is not None}
    payload["itemId"] = str(item_id)
    if item_status is not None:
        payload["itemStatus"] = str(item_status)
    payload["uniqueCode"] = uuid.uuid4().hex
    payload["bizcode"] = "pcMainPublish"
    payload["publishScene"] = "pcMainPublish"
    fee = payload.get("itemPostFeeDTO")
    if isinstance(fee, dict):
        for k in ("canFreeShipping", "supportFreight", "onlyTakeSelf"):
            if k in fee:
                fee[k] = _to_bool(fee[k])
    ov = overrides or {}
    title, desc = ov.get("title"), ov.get("description")
    if title is not None or desc is not None:
        text_dto = payload.setdefault("itemTextDTO", {})
        old = str(text_dto.get("title") or "")
        old_title, _, old_desc = old.partition("\n")
        new_title = title if title is not None else old_title
        new_desc = desc if desc is not None else old_desc
        text = f"{new_title}\n{new_desc}" if new_desc and new_desc != new_title else new_title
        text_dto.update({"title": text, "desc": text, "titleDescSeparate": False})
    if ov.get("price") is not None:
        payload.setdefault("itemPriceDTO", {})["priceInCent"] = str(int(round(float(ov["price"]) * 100)))
    if ov.get("skus"):
        sku_list, prop_images, min_sku_price, total_sku_qty = _build_sku_fields(ov["skus"])
        if sku_list:
            payload["itemSkuList"] = sku_list
            payload["simpleItem"] = "false"
            if min_sku_price is not None:
                payload.setdefault("itemPriceDTO", {})["priceInCent"] = str(int(round(min_sku_price * 100)))
            if total_sku_qty is not None:
                payload["quantity"] = str(total_sku_qty)
            if prop_images:
                payload["propertyImageList"] = prop_images
    if images:
        payload["imageInfoDOList"] = [
            {"extraInfo": {"isH": "false", "isT": "false", "raw": "false"}, "isQrCode": False,
             "url": i["url"], "heightSize": i["heightSize"], "widthSize": i["widthSize"],
             "major": idx == 0, "type": 0, "status": "done"}
            for idx, i in enumerate(images)
        ]
    return payload


class XianyuItemLifecycleService:
    def __init__(self, db=None):
        if db is None:
            from app.db_manager import db_manager as db
        self.db = db

    # ------------------------------------------------------------------ transport
    async def _post(self, url: str, params: Dict[str, str], data_val: str, cookies_str: str
                    ) -> Tuple[Dict[str, Any], List[str]]:
        headers = {
            "accept": "application/json",
            "content-type": "application/x-www-form-urlencoded",
            "origin": "https://www.goofish.com",
            "referer": "https://www.goofish.com/",
            "user-agent": CHROME_UA,
            "cookie": cookies_str.replace("\n", "").replace("\r", ""),
        }
        async with aiohttp.ClientSession() as session:
            async with session.post(url, params=params, data={"data": data_val}, headers=headers,
                                    timeout=aiohttp.ClientTimeout(total=25)) as resp:
                result = await resp.json(content_type=None)
                return result, resp.headers.getall("set-cookie", [])

    def _load_cookies(self, cookie_id: str) -> str:
        cookies = self.db.get_cookie(cookie_id)
        if not cookies:
            raise AccountOfflineError(f"账号 {cookie_id} 不存在或 Cookie 为空")
        return cookies

    def _persist_cookies(self, cookie_id: str, cookies_str: str) -> None:
        # 只 UPDATE value：save_cookie 是 INSERT OR REPLACE，会重置账号其它设置并级联删除关键词
        try:
            with self.db.lock:
                c = self.db.conn.cursor()
                c.execute("UPDATE cookies SET value = ? WHERE id = ?", (cookies_str, cookie_id))
                self.db.conn.commit()
        except Exception as exc:  # 回写失败不应使本次业务失败
            logger.warning(f"回写 Cookie 失败 {cookie_id}: {exc}")

    async def mtop(self, cookie_id: str, api: str, version: str, data: Dict[str, Any]) -> Dict[str, Any]:
        """带限流/熔断/令牌合并与过期重试的 Mtop 调用，返回响应 ``data``。"""
        data_val = json.dumps(data, separators=(",", ":"), ensure_ascii=False)

        async def _do() -> Dict[str, Any]:
            cookies_str = self._load_cookies(cookie_id)
            last: Dict[str, Any] = {}
            for attempt in range(2):
                ts = str(int(time.time() * 1000))
                try:
                    token_val = trans_cookies(cookies_str).get("_m_h5_tk", "")
                except ValueError:
                    token_val = ""
                token = token_val.split("_")[0] if token_val else ""
                params = {
                    "jsv": "2.7.2", "appKey": APP_KEY, "t": ts,
                    "sign": generate_sign(ts, token, data_val), "v": version, "type": "originaljson",
                    "accountSite": "xianyu", "dataType": "json", "timeout": "20000", "api": api,
                    "sessionOption": "AutoLoginOnly", "spm_cnt": "a21ybx.personal.0.0",
                }
                url = f"{MTOP_HOST}/{api}/{version}/"
                try:
                    last, set_cookies = await self._post(url, params, data_val, cookies_str)
                except Exception as exc:
                    raise UpstreamError(f"请求异常: {exc}")
                new_cookies = _merge_token_cookies(cookies_str, set_cookies)
                if new_cookies != cookies_str:
                    cookies_str = new_cookies
                    self._persist_cookies(cookie_id, cookies_str)
                ret = [str(r) for r in (last.get("ret") or [])]
                joined = "; ".join(ret)
                if any(m in joined for m in TOKEN_EXPIRED_MARKERS) and attempt == 0:
                    continue
                if any("SUCCESS" in r for r in ret):
                    return last.get("data") or {}
                if "FAIL_BIZ_STRONG_VALID_VERIFY_INFO" in joined:
                    raise SellerVerifyRequiredError("卖家未完成首次实名准入认证，请人工扫码签署协议", ret)
                if "MULTI_INVENTORY_ITEM_CAN_NOT_PUBLISH" in joined:
                    raise SellerVerifyRequiredError(
                        "当前账号未开通鱼小铺/多库存权限，请先在闲鱼 App 免费开通「鱼小铺」后再发布多规格商品", ret
                    )
                if "SESSION_EXPIRED" in joined or "LOGIN" in joined.upper() and "FAIL_SYS" in joined:
                    raise AccountOfflineError("账号 Cookie 已失效，请重新扫码登录", ret)
                # 风控特征串经异常文本触发 guarded_call 熔断
                raise UpstreamError(joined or "未知响应", ret)
            raise UpstreamError("令牌刷新后仍失败", [str(r) for r in (last.get("ret") or [])])

        try:
            return await guarded_call(cookie_id, _do)
        except RiskControlBlocked as exc:
            raise RiskBlockedError(str(exc), extra={"remaining_seconds": exc.remaining})
        except UpstreamError as exc:
            if is_risk_control_error(str(exc)):
                raise RiskBlockedError(f"命中平台风控: {exc}", exc.ret)
            raise

    # ------------------------------------------------------------------ images
    @staticmethod
    def _normalize_image(raw: bytes) -> Tuple[bytes, int, int]:
        with Image.open(io.BytesIO(raw)) as img:
            if img.mode in ("RGBA", "LA", "P"):
                img = img.convert("RGBA")
                bg = Image.new("RGB", img.size, (255, 255, 255))
                bg.paste(img, mask=img.split()[-1])
                img = bg
            elif img.mode != "RGB":
                img = img.convert("RGB")
            w, h = img.size
            m = 1920  # 与 ImageUploader 的缩放上限一致，保证上传前后尺寸不变
            if max(w, h) > m:
                ratio = m / max(w, h)
                w, h = int(w * ratio), int(h * ratio)
                img = img.resize((w, h), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=88, optimize=True)
            return buf.getvalue(), w, h

    @staticmethod
    async def _read_source(source: Any) -> bytes:
        if isinstance(source, (bytes, bytearray)):
            return bytes(source)
        if not isinstance(source, str) or not source.strip():
            raise ValidationFailure("图片来源为空")
        s = source.strip()
        if s.startswith(("http://", "https://")):
            async with aiohttp.ClientSession() as session:
                async with session.get(s, timeout=aiohttp.ClientTimeout(total=30)) as r:
                    if r.status != 200:
                        raise ValidationFailure(f"下载图片失败 HTTP {r.status}")
                    return await r.read()
        if s.startswith("data:") or (len(s) > 256 and "/" not in s[:64]):
            b64 = s.split(",", 1)[1] if s.startswith("data:") else s
            try:
                return base64.b64decode(b64)
            except Exception:
                raise ValidationFailure("Base64 图片解码失败")
        path = os.path.abspath(s)
        if not any(path == r or path.startswith(r + os.sep) for r in ALLOWED_LOCAL_ROOTS):
            raise ValidationFailure("本地图片路径不在允许目录内（data/、static/、系统临时目录）")
        if not os.path.isfile(path):
            raise ValidationFailure(f"本地图片不存在: {s}")
        with open(path, "rb") as f:
            return f.read()

    async def upload_item_image(self, cookie_id: str, source: Any) -> Dict[str, Any]:
        """上传到闲鱼 CDN，返回 ``{"url", "widthSize", "heightSize"}``。"""
        from utils.image_uploader import ImageUploader

        raw = await self._read_source(source)
        try:
            jpeg, w, h = self._normalize_image(raw)
        except Exception as exc:
            raise ValidationFailure(f"图片格式无法识别: {exc}")
        cookies_str = self._load_cookies(cookie_id)
        fd, tmp = tempfile.mkstemp(suffix=".jpg")
        os.close(fd)
        try:
            with open(tmp, "wb") as f:
                f.write(jpeg)

            async def _up():
                async with ImageUploader(cookies_str) as up:
                    url = await up.upload_image(tmp)
                if not url:
                    raise AccountOfflineError("图片上传失败：闲鱼账号 Cookie 已失效，请在账号管理重新扫码登录")
                return url

            try:
                url = await guarded_call(cookie_id, _up)
            except RiskControlBlocked as exc:
                raise RiskBlockedError(str(exc), extra={"remaining_seconds": exc.remaining})
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
        return {"url": url, "widthSize": w, "heightSize": h}

    # ------------------------------------------------------------------ local sync
    def _set_local_status(self, cookie_id: str, item_id: str, status: str, *, newly_published=False) -> None:
        try:
            with self.db.lock:
                c = self.db.conn.cursor()
                c.execute(
                    "UPDATE item_info SET listing_status=?, updated_at=CURRENT_TIMESTAMP, "
                    "published_at=CASE WHEN ? THEN CURRENT_TIMESTAMP ELSE published_at END "
                    "WHERE cookie_id=? AND item_id=?", (status, newly_published, cookie_id, item_id))
                self.db.conn.commit()
        except Exception as exc:
            logger.warning(f"更新本地 listing_status 失败: {exc}")

    # ------------------------------------------------------------------ actions
    async def publish_item(self, cookie_id: str, spec: Dict[str, Any]) -> Dict[str, Any]:
        """spec: title, description, price, images(已上传的 dict 列表), category, location, quantity, free_shipping, skus."""
        if not spec.get("images"):
            raise ValidationFailure("至少需要一张商品图片")
        skus = spec.get("skus") or None
        payload = build_publish_payload(
            spec["title"], spec.get("description", ""), spec["price"], spec["images"],
            spec.get("category"), spec.get("location"), spec.get("quantity", 1),
            spec.get("free_shipping", True), spec.get("orig_price", 0), skus=skus)
        data = await self.mtop(cookie_id, "mtop.idle.pc.idleitem.publish", "1.0", payload)
        item_id = str(data.get("itemId") or data.get("item_id") or "")
        if not item_id:
            raise UpstreamError("发布成功但未返回 itemId", [json.dumps(data, ensure_ascii=False)[:300]])
        try:
            disp_price = float(payload["itemPriceDTO"]["priceInCent"]) / 100.0
            self.db.save_item_info(cookie_id, item_id, {
                "title": spec["title"], "description": spec.get("description", ""),
                "category": (spec.get("category") or DEFAULT_CAT).get("cat_name", "电子资料"),
                "price": f"{disp_price:.2f}", "item_image": spec["images"][0]["url"],
                "is_multi_spec": 1 if skus else 0,
            })
            if skus:
                with self.db.lock:
                    self.db.conn.execute(
                        "UPDATE item_info SET is_multi_spec = 1 WHERE cookie_id = ? AND item_id = ?",
                        (cookie_id, item_id),
                    )
                    self.db.conn.commit()
        except Exception as exc:
            logger.warning(f"写入本地 item_info 失败: {exc}")
        self._set_local_status(cookie_id, item_id, "on_sale", newly_published=True)
        return {"item_id": item_id, "item_url": f"https://www.goofish.com/item?id={item_id}",
                "listing_status": "on_sale"}

    async def downshelf_item(self, cookie_id: str, item_id: str) -> Dict[str, Any]:
        await self.mtop(cookie_id, "mtop.taobao.idle.item.downshelf", "2.0", {"itemId": str(item_id)})
        self._set_local_status(cookie_id, str(item_id), "off_shelf")
        return {"item_id": str(item_id), "listing_status": "off_shelf"}

    async def _edit_flow(self, cookie_id: str, item_id: str, item_status: Optional[str],
                         overrides: Optional[Dict[str, Any]], images: Optional[List[Dict[str, Any]]]
                         ) -> Dict[str, Any]:
        detail = await self.mtop(cookie_id, "mtop.idle.pc.idleitem.editDetail", "1.0", {"itemId": str(item_id)})
        payload = build_edit_payload(detail, item_id, item_status, overrides, images)
        await self.mtop(cookie_id, "mtop.idle.pc.idleitem.edit", "1.0", payload)
        return payload

    async def reshelf_item(self, cookie_id: str, item_id: str,
                           overrides: Optional[Dict[str, Any]] = None,
                           images: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        await self._edit_flow(cookie_id, str(item_id), "0", overrides, images)  # 强制 "0"
        self._set_local_status(cookie_id, str(item_id), "on_sale")
        return {"item_id": str(item_id), "listing_status": "on_sale"}

    async def edit_item(self, cookie_id: str, item_id: str, updates: Dict[str, Any],
                        images: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        payload = await self._edit_flow(cookie_id, str(item_id), None, updates, images)
        try:
            with self.db.lock:
                c = self.db.conn.cursor()
                sets, params = ["updated_at=CURRENT_TIMESTAMP"], []
                if updates.get("title") is not None:
                    sets.append("item_title=?")
                    params.append(updates["title"])
                if updates.get("description") is not None:
                    sets.append("item_description=?")
                    params.append(updates["description"])
                if updates.get("price") is not None:
                    sets.append("item_price=?")
                    params.append(f"{float(updates['price']):.2f}")
                if images:
                    sets.append("item_image=?")
                    params.append(images[0]["url"])
                if updates.get("skus"):
                    sets.append("is_multi_spec=1")
                    if payload.get("itemPriceDTO", {}).get("priceInCent"):
                        sets.append("item_price=?")
                        params.append(f"{float(payload['itemPriceDTO']['priceInCent']) / 100.0:.2f}")
                if len(sets) > 1:
                    params.extend([cookie_id, str(item_id)])
                    c.execute(f"UPDATE item_info SET {', '.join(sets)} WHERE cookie_id=? AND item_id=?", tuple(params))
                    self.db.conn.commit()
        except Exception as exc:
            logger.warning(f"同步本地编辑字段失败: {exc}")
        return {"item_id": str(item_id), "item_status": str(payload.get("itemStatus") or "")}

    async def get_remote_item_detail(self, cookie_id: str, item_id: str, *, sync_local=True) -> Dict[str, Any]:
        """调用 Mtop ``mtop.taobao.idle.pc.detail`` (v1.0) 查询线上商品详情并同步本地。"""
        data = await self.mtop(cookie_id, "mtop.taobao.idle.pc.detail", "1.0", {"itemId": str(item_id)})
        item_do = data.get("itemDO")
        if not isinstance(item_do, dict) or not item_do:
            raise UpstreamError("闲鱼详情响应缺少商品数据")
        desc = str(item_do.get("desc") or "")
        title = str(item_do.get("title") or (desc.splitlines()[0] if desc else ""))
        sold_price = str(item_do.get("soldPrice") or item_do.get("price") or "")
        image_infos = item_do.get("imageInfos") or []
        first_img = str(image_infos[0].get("url") or "") if image_infos and isinstance(image_infos[0], dict) else ""
        browse_cnt = _detail_int(item_do.get("browseCnt"))
        want_cnt = _detail_int(item_do.get("wantCnt"))
        item_status = item_do.get("itemStatus")
        status_str = str(item_status) if item_status is not None else "0"
        if status_str == "-9":
            listing_status = "audit_blocked"
        elif status_str in ("-2", "1", "-1") or (status_str.lstrip("-").isdigit() and int(status_str) < 0):
            listing_status = "off_shelf"
        else:
            listing_status = "on_sale"
        if sync_local and (title or desc):
            try:
                self.db.save_item_info(cookie_id, str(item_id), {
                    "title": title,
                    "description": desc,
                    "price": sold_price,
                    "item_image": first_img,
                })
                if _detail_int(item_status) is not None:
                    self._set_local_status(cookie_id, str(item_id), listing_status)
            except Exception as exc:
                logger.warning(f"回写远程详情至本地失败: {exc}")
        return {
            "item_id": str(item_id),
            "title": title,
            "description": desc,
            "price": sold_price,
            "image": first_img,
            "item_status": item_status,
            "listing_status": listing_status,
            "browse_count": browse_cnt,
            "want_count": want_cnt,
        }

    async def polish_item(self, cookie_id: str, item_id: str) -> Dict[str, Any]:
        from utils.item_polish import is_new_item_skip, polish_item as _polish

        async def _do():
            cookies_str = self._load_cookies(cookie_id)
            async with aiohttp.ClientSession() as session:
                res = await _polish(session, cookies_str, str(item_id))
            if res.get("cookies_str") and res["cookies_str"] != cookies_str:
                self._persist_cookies(cookie_id, res["cookies_str"])
            msg = res.get("message", "")
            if res.get("success"):
                return {"already_polished": bool(res.get("already_polished")), "skipped_new": False, "message": msg}
            if "IDLEITEM_POLISH_AGAIN" in msg or "POLISH_DUPLICATE" in msg or "一天只能擦亮一次" in msg:
                return {"already_polished": True, "skipped_new": False, "message": msg}
            if "SESSION_EXPIRED" in msg or ("LOGIN" in msg.upper() and "FAIL_SYS" in msg):
                raise AccountOfflineError("账号 Cookie 已失效，请重新扫码登录", [msg])
            item = self.db.get_item_info(cookie_id, str(item_id)) if "暂时无法擦亮" in msg else None
            if res.get("skipped_new") or is_new_item_skip(
                msg, (item or {}).get("published_at") or (item or {}).get("created_at")
            ):
                logger.info(f"【{cookie_id}】商品 {item_id} 新发免擦亮: {msg}")
                return {"already_polished": False, "skipped_new": True, "message": msg}
            raise UpstreamError(msg, [msg])

        try:
            return await guarded_call(cookie_id, _do)
        except RiskControlBlocked as exc:
            raise RiskBlockedError(str(exc), extra={"remaining_seconds": exc.remaining})
        except UpstreamError as exc:
            if is_risk_control_error(str(exc)):
                raise RiskBlockedError(f"命中平台风控: {exc}", exc.ret)
            raise
