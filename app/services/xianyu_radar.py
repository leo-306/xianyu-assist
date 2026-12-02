"""闲鱼爆款雷达服务：按分类与关键词实时扫描高「想要数」爆款商品，支持一键合规做同款入池。

基于已真机验证的轻量 Mtop 接口 ``mtop.taobao.idlemtopsearch.pc.search`` (v1.0)，
走 ``XianyuItemLifecycleService.mtop`` 统一签名与风控限流守卫，无需启动重量级无头浏览器。
"""

from __future__ import annotations

import asyncio
import io
import random
import re
import time
from typing import Any, Dict, List, Optional

from app.services.compliance_checker import ComplianceChecker
from app.services.item_lifecycle import XianyuItemLifecycleService

RADAR_CATEGORIES: List[Dict[str, str]] = [
    {"id": "all", "name": "全部类目（自由搜任意词）", "default_keyword": "", "keyword_suffix": ""},
    {"id": "digital_docs", "name": "电子资料 / 学习笔记", "default_keyword": "电子资料 学习笔记", "keyword_suffix": "电子资料"},
    {"id": "k12_study", "name": "中小学 / 练字字帖 / 幼小衔接", "default_keyword": "小学 练字字帖 电子版", "keyword_suffix": "电子版"},
    {"id": "exam_kaogong", "name": "考公 / 事业编 / 教资资料", "default_keyword": "考公 资料 电子版", "keyword_suffix": "电子版"},
    {"id": "exam_kaoyan", "name": "考研 / 专升本 / 专业课笔记", "default_keyword": "考研 笔记 电子版", "keyword_suffix": "电子版"},
    {"id": "english_ielts", "name": "英语 / 四六级 / 雅思托福", "default_keyword": "英语 雅思 资料 电子版", "keyword_suffix": "电子版"},
    {"id": "cert_finance", "name": "财会 / CPA / 法考 / 建工考证", "default_keyword": "考证 笔记 题库 电子版", "keyword_suffix": "电子版"},
    {"id": "source_code", "name": "源码 / 小程序 / 计算机毕设", "default_keyword": "微信小程序源码", "keyword_suffix": "源码"},
    {"id": "ai_prompts", "name": "AI 提示词 / 智能体 / 效率工具", "default_keyword": "AI 提示词 教程 资料", "keyword_suffix": "资料"},
    {"id": "ppt_office", "name": "PPT / Excel / Word 办公模板", "default_keyword": "PPT模板 表格模板", "keyword_suffix": "模板"},
    {"id": "resume_job", "name": "简历模板 / 求职面试 / 笔试题库", "default_keyword": "简历模板 面试资料", "keyword_suffix": "模板"},
    {"id": "doc_contract", "name": "合同范本 / 公文写作 / 制度手册", "default_keyword": "合同模板 公文写作 资料", "keyword_suffix": "模板"},
    {"id": "notion_notes", "name": "Notion / Obsidian / 电子手账模板", "default_keyword": "Notion 模板 手账 电子版", "keyword_suffix": "模板"},
    {"id": "video_edit", "name": "剪辑 / 达芬奇 / PR / AE 教程素材", "default_keyword": "剪辑教程 达芬奇 素材", "keyword_suffix": "教程"},
    {"id": "design_ps", "name": "平面设计 / PS / 海报 / 字体素材", "default_keyword": "PS素材 海报模板 字体", "keyword_suffix": "素材"},
    {"id": "cad_3d", "name": "CAD / 室内建筑 / 3D 模型图纸", "default_keyword": "CAD图纸 3D模型 素材", "keyword_suffix": "图纸"},
    {"id": "audio_bgm", "name": "音效 / BGM / 播客 / 有声素材", "default_keyword": "剪辑 音效 BGM 素材包", "keyword_suffix": "素材"},
    {"id": "ecom_ops", "name": "电商 / 自媒体 / 短视频运营教程", "default_keyword": "电商 运营 实操 教程", "keyword_suffix": "教程"},
    {"id": "ebook_pack", "name": "电子书 / 书单合集 / Kindle 资料", "default_keyword": "电子书 合集 pdf epub", "keyword_suffix": "电子版"},
    {"id": "life_guides", "name": "食谱 / 健身 / 育儿 / 旅游攻略", "default_keyword": "电子食谱 健身计划 电子版", "keyword_suffix": "电子版"},
]

_CATEGORY_MAP = {c["id"]: c for c in RADAR_CATEGORIES}
_WANT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(万)?\s*人?想要")


def _parse_want_text(text: str) -> int:
    m = _WANT_RE.search(str(text or ""))
    if not m:
        return 0
    val = float(m.group(1))
    if m.group(2) == "万":
        val *= 10000
    return int(round(val))


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        s = re.sub(r"[^\d.]", "", str(val or ""))
        return float(s) if s else default
    except (TypeError, ValueError):
        return default


def parse_radar_item(raw: Dict[str, Any], checker: Optional[ComplianceChecker] = None) -> Optional[Dict[str, Any]]:
    """从 ``mtop.taobao.idlemtopsearch.pc.search`` 单条 resultList 解析结构化爆款商品。"""
    main = ((raw.get("data") or {}).get("item") or {}).get("main") or {}
    ex = main.get("exContent") or {}
    detail = ex.get("detailParams") or {}
    args = (main.get("clickParam") or {}).get("args") or {}

    item_id = str(detail.get("itemId") or args.get("item_id") or args.get("id") or "").strip()
    title = str(detail.get("title") or ex.get("title") or "").strip()
    if not item_id or not title:
        return None

    price = _safe_float(detail.get("soldPrice") or args.get("displayPrice") or args.get("price"))
    want_count = int(_safe_float(args.get("wantNum"), 0))
    tags: List[str] = []

    fish_tags = ex.get("fishTags") or {}
    for row_key in ("r1", "r2", "r3", "r4"):
        tag_list = (fish_tags.get(row_key) or {}).get("tagList") or []
        for t in tag_list:
            content = str(((t.get("data") or {}).get("content")) or "").strip()
            if not content:
                continue
            parsed_want = _parse_want_text(content)
            if parsed_want > want_count:
                want_count = parsed_want
            elif len(content) <= 12 and not content.startswith("¥"):
                tags.append(content)

    tagname = str(args.get("tagname") or "").strip()
    if tagname and tagname not in tags:
        tags.append(tagname)

    pub_ms = int(_safe_float(args.get("publishTime"), 0))
    now_ms = int(time.time() * 1000)
    age_days = max(0.5, (now_ms - pub_ms) / 86400000.0) if pub_ms > 0 and now_ms > pub_ms else 30.0
    # 爆款综合热度：结合总想要数与近期增速，便于发现“刚起量”和“大爆款”
    hot_score = round(want_count * 1.0 + (want_count / age_days) * 5.0, 1)

    pic_url = str(ex.get("picUrl") or detail.get("picUrl") or "").strip()
    if pic_url.startswith("//"):
        pic_url = "https:" + pic_url

    compliance = checker.check(title, mode="strict").to_dict() if checker else {"risk_level": "GREEN", "hits": []}
    return {
        "item_id": item_id,
        "title": title,
        "price": round(price, 2),
        "want_count": want_count,
        "hot_score": hot_score,
        "pic_url": pic_url,
        "seller_nick": str(detail.get("userNick") or ex.get("userNickName") or "").strip(),
        "area": str(ex.get("area") or "").strip(),
        "cat_id": str(args.get("catId") or "").strip(),
        "publish_time_ms": pub_ms,
        "tags": tags[:4],
        "item_url": f"https://www.goofish.com/item?id={item_id}",
        "compliance": compliance,
    }


class XianyuRadarService:
    def __init__(self, db, lifecycle: XianyuItemLifecycleService):
        self.db = db
        self.lifecycle = lifecycle

    @staticmethod
    def categories() -> List[Dict[str, str]]:
        return list(RADAR_CATEGORIES)

    @staticmethod
    def build_query_keyword(keyword: str, category: str = "all") -> str:
        kw = str(keyword or "").strip()
        cat = _CATEGORY_MAP.get(category or "all") or _CATEGORY_MAP["all"]
        if not kw:
            return cat["default_keyword"] or "电子资料"
        suffix = cat["keyword_suffix"]
        if suffix and suffix not in kw and category != "all":
            return f"{kw} {suffix}"
        return kw

    async def search_hot_items(
        self,
        cookie_id: str,
        keyword: str = "",
        category: str = "all",
        pages: int = 2,
        rows_per_page: int = 20,
        min_want: int = 0,
        min_price: Optional[float] = None,
        max_price: Optional[float] = None,
        sort_by: str = "want_desc",
    ) -> Dict[str, Any]:
        """按分类与关键词实时扫描闲鱼爆款商品，过滤并排序返回。"""
        query_kw = self.build_query_keyword(keyword, category)
        pages = max(1, min(3, int(pages or 1)))
        rows_per_page = max(5, min(30, int(rows_per_page or 20)))
        checker = ComplianceChecker.from_settings(self.db)

        seen: Dict[str, Dict[str, Any]] = {}
        for page in range(1, pages + 1):
            payload: Dict[str, Any] = {
                "pageNumber": page,
                "keyword": query_kw,
                "fromFilter": False,
                "rowsPerPage": rows_per_page,
                "sortValue": "",
                "sortField": "",
                "customDistance": "",
                "gps": "",
                "propValueStr": {},
                "customGps": "",
                "searchReqFromPage": "pcSearch",
                "extraFilterValue": "{}",
                "userPositionJson": "{}",
            }
            if sort_by == "newest":
                payload["sortField"] = "create"
                payload["sortValue"] = "desc"
            elif sort_by == "price_asc":
                payload["sortField"] = "price"
                payload["sortValue"] = "asc"

            data = await self.lifecycle.mtop(cookie_id, "mtop.taobao.idlemtopsearch.pc.search", "1.0", payload)
            for raw in (data.get("resultList") or []):
                parsed = parse_radar_item(raw, checker=checker)
                if not parsed:
                    continue
                if parsed["want_count"] < int(min_want or 0):
                    continue
                if min_price is not None and parsed["price"] < float(min_price):
                    continue
                if max_price is not None and parsed["price"] > float(max_price):
                    continue
                prev = seen.get(parsed["item_id"])
                if not prev or parsed["want_count"] > prev["want_count"]:
                    seen[parsed["item_id"]] = parsed

            if page < pages:
                await asyncio.sleep(random.uniform(1.2, 2.2))

        items = list(seen.values())
        if sort_by == "hot_score":
            items.sort(key=lambda x: (x["hot_score"], x["want_count"]), reverse=True)
        elif sort_by == "price_asc":
            items.sort(key=lambda x: (x["price"], -x["want_count"]))
        elif sort_by == "newest":
            items.sort(key=lambda x: (x["publish_time_ms"], x["want_count"]), reverse=True)
        else:
            items.sort(key=lambda x: (x["want_count"], x["hot_score"]), reverse=True)

        return {
            "query_keyword": query_kw,
            "category": category,
            "total": len(items),
            "items": items,
        }


def export_radar_items_xlsx(items: List[Dict[str, Any]], query_keyword: str = "") -> bytes:
    """将爆款雷达扫描结果导出为标准 Excel（.xlsx），预留『在线资源地址』『提取码』列方便 Agent 回填。"""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    wb = Workbook()
    ws = wb.active
    ws.title = "闲鱼爆款雷达"

    headers = [
        ("商品ID", 18),
        ("标题", 48),
        ("售价(元)", 11),
        ("想要数", 10),
        ("综合热度", 11),
        ("合规等级", 11),
        ("闲鱼链接", 42),
        ("封面图链接", 40),
        ("卖家昵称", 18),
        ("地区", 12),
        ("标签", 20),
        ("在线资源地址", 36),
        ("提取码", 12),
        ("备注", 24),
    ]
    header_fill = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")
    header_font = Font(bold=True, color="1F2937")

    for col_idx, (label, width) in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col_idx, value=label)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(vertical="center")
        ws.column_dimensions[cell.column_letter].width = width

    link_font = Font(color="2563EB", underline="single")
    for row_idx, it in enumerate(items, start=2):
        comp = it.get("compliance") if isinstance(it.get("compliance"), dict) else {}
        risk = str(comp.get("risk_level") or it.get("compliance_level") or "GREEN")
        tags = it.get("tags") or []
        tags_str = ", ".join(str(t) for t in tags) if isinstance(tags, list) else str(tags)
        item_url = str(it.get("item_url") or "")
        if not item_url and it.get("item_id"):
            item_url = f"https://www.goofish.com/item?id={it['item_id']}"

        row_vals = [
            str(it.get("item_id") or ""),
            str(it.get("title") or ""),
            float(it.get("price") or 0),
            int(it.get("want_count") or 0),
            float(it.get("hot_score") or 0),
            risk,
            item_url,
            str(it.get("pic_url") or ""),
            str(it.get("seller_nick") or ""),
            str(it.get("area") or ""),
            tags_str,
            "",
            "",
            f"扫描词:{query_keyword}" if query_keyword else "",
        ]
        for col_idx, val in enumerate(row_vals, start=1):
            c = ws.cell(row=row_idx, column=col_idx, value=val)
            if col_idx == 7 and item_url.startswith("http"):
                c.hyperlink = item_url
                c.font = link_font

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:N{max(1, len(items) + 1)}"

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
