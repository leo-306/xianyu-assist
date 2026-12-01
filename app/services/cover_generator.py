"""商品封面卡片渲染器（PIPE-3）：Pillow + 中文字体本地渲染。

内置 20 套差异化小红书/闲鱼高点击兜底视觉样式（5 大版式 × 4 套配色）：
- ``highlighter``：荧光笔手账便签风（点阵底纹 + 荧光笔高亮标题 + 勾选卖点）
- ``floating_card``：清透双层浮卡风（柔和外框 + 纯白圆角浮卡 + 顶部标签）
- ``header_banner``：顶部撞色色带风（顶部主题色横幅 + 干净正文 + 底部发货胶囊）
- ``editorial``：杂志编辑留白风（双细线分割 + 左侧竖条强调 + 舒展排版）
- ``terminal_dark``：极客窗口暗夜风（macOS 三色圆点顶栏 + 高对比科技字体）

当 ``theme`` 为 ``auto``、``random`` 或 Gemini 风格别名降级时，自动从 20 套样式中随机抽取，
避免店铺商品列表视觉单一。
"""

from __future__ import annotations

import io
import os
import random
import re
from typing import Any, Dict, List, Optional

from PIL import Image, ImageDraw, ImageFont

# 20 套独立兜底样式库（5 大版式 × 4 套精选配色）
STYLE_POOL: Dict[str, Dict[str, Any]] = {
    # 1~4: 荧光笔手账便签风 (highlighter)
    "memo_yellow": {
        "layout": "highlighter", "bg": (253, 250, 242), "fg": (36, 34, 32),
        "accent": (252, 232, 128), "accent_fg": (146, 98, 18), "sub": (118, 112, 102),
        "dot": (232, 224, 208), "badge": "精选整理 · 拍下秒发",
    },
    "memo_mint": {
        "layout": "highlighter", "bg": (244, 251, 247), "fg": (30, 44, 38),
        "accent": (176, 234, 202), "accent_fg": (34, 114, 74), "sub": (98, 118, 108),
        "dot": (212, 232, 220), "badge": "清晰完整 · 24h发货",
    },
    "memo_peach": {
        "layout": "highlighter", "bg": (254, 247, 243), "fg": (48, 34, 30),
        "accent": (254, 204, 182), "accent_fg": (176, 72, 46), "sub": (132, 108, 100),
        "dot": (238, 218, 210), "badge": "自用整理 · 附说明",
    },
    "memo_sky": {
        "layout": "highlighter", "bg": (244, 249, 254), "fg": (28, 38, 52),
        "accent": (182, 218, 252), "accent_fg": (36, 98, 172), "sub": (98, 114, 134),
        "dot": (214, 228, 242), "badge": "学习参考 · 自动发网盘",
    },
    # 5~8: 清透双层浮卡风 (floating_card)
    "float_sage": {
        "layout": "floating_card", "bg": (228, 239, 230), "card": (255, 255, 255),
        "border": (198, 218, 202), "fg": (32, 48, 38), "accent": (64, 138, 96),
        "sub": (104, 120, 110), "badge": "学习参考资料",
    },
    "float_lavender": {
        "layout": "floating_card", "bg": (236, 233, 247), "card": (255, 255, 255),
        "border": (210, 204, 232), "fg": (42, 36, 62), "accent": (112, 92, 184),
        "sub": (114, 108, 136), "badge": "完整合集 · 拍下秒发",
    },
    "float_blush": {
        "layout": "floating_card", "bg": (249, 234, 235), "card": (255, 255, 255),
        "border": (234, 204, 208), "fg": (56, 34, 38), "accent": (204, 88, 104),
        "sub": (132, 104, 110), "badge": "整理笔记 · 自动发货",
    },
    "float_oat": {
        "layout": "floating_card", "bg": (239, 233, 222), "card": (255, 253, 249),
        "border": (218, 208, 192), "fg": (48, 40, 32), "accent": (176, 118, 56),
        "sub": (122, 110, 96), "badge": "电子资料 · 随时可拍",
    },
    # 9~12: 顶部撞色色带风 (header_banner)
    "banner_terracotta": {
        "layout": "header_banner", "bg": (252, 249, 245), "banner": (196, 94, 62),
        "fg": (42, 34, 30), "accent": (196, 94, 62), "sub": (124, 110, 102),
        "badge": "电子学习资料 · 24h自动发",
    },
    "banner_forest": {
        "layout": "header_banner", "bg": (247, 250, 248), "banner": (44, 108, 76),
        "fg": (28, 42, 34), "accent": (44, 108, 76), "sub": (102, 118, 108),
        "badge": "完整整理版 · 拍下秒发",
    },
    "banner_cobalt": {
        "layout": "header_banner", "bg": (247, 249, 253), "banner": (46, 94, 182),
        "fg": (26, 36, 52), "accent": (46, 94, 182), "sub": (102, 114, 132),
        "badge": "实用技术资料 · 附说明",
    },
    "banner_plum": {
        "layout": "header_banner", "bg": (251, 248, 252), "banner": (118, 66, 138),
        "fg": (44, 30, 50), "accent": (118, 66, 138), "sub": (120, 106, 128),
        "badge": "精选干货 · 自动发网盘",
    },
    # 13~16: 杂志编辑留白风 (editorial)
    "edit_warm": {
        "layout": "editorial", "bg": (250, 244, 232), "fg": (52, 42, 32),
        "accent": (176, 112, 60), "sub": (124, 108, 92), "line": (222, 210, 192),
        "badge": "PERSONAL ARCHIVE",
    },
    "edit_cream": {
        "layout": "editorial", "bg": (253, 251, 246), "fg": (38, 38, 40),
        "accent": (214, 146, 52), "sub": (118, 118, 122), "line": (228, 224, 214),
        "badge": "STUDY NOTES",
    },
    "edit_stone": {
        "layout": "editorial", "bg": (243, 244, 246), "fg": (30, 34, 42),
        "accent": (68, 106, 192), "sub": (108, 114, 126), "line": (214, 218, 224),
        "badge": "DIGITAL PACK",
    },
    "edit_matcha": {
        "layout": "editorial", "bg": (241, 246, 239), "fg": (34, 48, 38),
        "accent": (88, 146, 98), "sub": (106, 122, 108), "line": (210, 222, 206),
        "badge": "CURATED GUIDE",
    },
    # 17~20: 极客窗口暗夜风 (terminal_dark)
    "dark_emerald": {
        "layout": "terminal_dark", "bg": (18, 23, 30), "panel": (26, 33, 44),
        "fg": (236, 242, 248), "accent": (52, 211, 153), "sub": (146, 160, 178),
        "badge": "24h 自动发网盘",
    },
    "dark_amber": {
        "layout": "terminal_dark", "bg": (24, 22, 20), "panel": (36, 32, 28),
        "fg": (248, 242, 232), "accent": (245, 180, 65), "sub": (172, 160, 144),
        "badge": "完整源码 · 附部署说明",
    },
    "dark_indigo": {
        "layout": "terminal_dark", "bg": (20, 22, 36), "panel": (30, 34, 54),
        "fg": (238, 240, 252), "accent": (129, 140, 248), "sub": (152, 160, 192),
        "badge": "开发学习参考包",
    },
    "dark_rose": {
        "layout": "terminal_dark", "bg": (28, 20, 26), "panel": (42, 30, 38),
        "fg": (250, 238, 244), "accent": (244, 114, 152), "sub": (180, 152, 166),
        "badge": "拍下自动秒发",
    },
}

# 兼容既有预设名：指定固定主题仍可精确命中；auto / random / Gemini 风格别名降级时从 20 套中随机挑选
LEGACY_THEME_MAP = {
    "warm_paper": "edit_warm",
    "clean_white": "edit_stone",
    "dark_tech": "dark_emerald",
    "sage_note": "float_sage",
}
RANDOMIZE_THEMES = {"", "auto", "random", "editorial_card", "desk_shot", "memo_note", "minimal_zine", "folder_pack"}

# 向后兼容外部对 CARD_THEMES 的引用
CARD_THEMES: Dict[str, Dict[str, Any]] = {
    **STYLE_POOL,
    **{k: STYLE_POOL[v] for k, v in LEGACY_THEME_MAP.items()},
    "auto": STYLE_POOL["memo_yellow"],
}

FONT_CANDIDATES = [
    os.getenv("COVER_FONT_PATH", ""),
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/Library/Fonts/Arial Unicode.ttf",
]

SIZE = 1200


def pick_style(theme: str = "auto") -> Dict[str, Any]:
    """根据主题名解析样式；``auto`` / ``random`` 或 Gemini 降级时从 20 套样式池中随机抽取。"""
    key = (theme or "auto").strip()
    if key in STYLE_POOL:
        return STYLE_POOL[key]
    if key in LEGACY_THEME_MAP:
        return STYLE_POOL[LEGACY_THEME_MAP[key]]
    if key in RANDOMIZE_THEMES:
        return STYLE_POOL[random.choice(list(STYLE_POOL.keys()))]
    return STYLE_POOL[random.choice(list(STYLE_POOL.keys()))]


def _load_font(size: int) -> ImageFont.ImageFont:
    for path in FONT_CANDIDATES:
        if path and os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    return ImageFont.load_default()


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, max_width: int) -> List[str]:
    lines: List[str] = []
    for para in re.split(r"\n+", text.strip()):
        cur = ""
        for ch in para:
            if draw.textlength(cur + ch, font=font) <= max_width:
                cur += ch
            else:
                lines.append(cur)
                cur = ch
        if cur:
            lines.append(cur)
    return lines


def _draw_bullets(
    draw: ImageDraw.ImageDraw,
    bullets: List[str],
    x: int,
    y: int,
    max_w: int,
    fg,
    accent,
    marker: str = "dot",
) -> int:
    b_font = _load_font(46)
    for b in bullets[:4]:
        if marker == "check":
            draw.text((x, y), "✓", font=b_font, fill=accent)
            text_x = x + 52
        else:
            draw.ellipse([x, y + 16, x + 20, y + 36], fill=accent)
            text_x = x + 46
        for line in _wrap(draw, b, b_font, max_w - (text_x - x))[:2]:
            draw.text((text_x, y), line, font=b_font, fill=fg)
            y += 64
        y += 22
    return y


def _render_highlighter(draw: ImageDraw.ImageDraw, style: Dict[str, Any], title: str, subtitle: Optional[str], bullets: List[str]) -> None:
    # 点阵手账底纹
    dot = style["dot"]
    for gx in range(70, SIZE - 50, 56):
        for gy in range(70, SIZE - 50, 56):
            draw.ellipse([gx, gy, gx + 4, gy + 4], fill=dot)

    margin = 100
    max_w = SIZE - margin * 2
    tag_font = _load_font(34)
    draw.rounded_rectangle([margin, margin, margin + 390, margin + 62], radius=31, fill=style["accent"])
    draw.text((margin + 28, margin + 10), style["badge"], font=tag_font, fill=style["accent_fg"])

    y = margin + 120
    title_font = _load_font(86)
    title_lines = _wrap(draw, title, title_font, max_w)[:3]
    for idx, line in enumerate(title_lines):
        if idx == 0:
            tw = min(max_w, int(draw.textlength(line, font=title_font)) + 20)
            draw.rounded_rectangle([margin - 8, y + 48, margin + tw, y + 96], radius=12, fill=style["accent"])
        draw.text((margin, y), line, font=title_font, fill=style["fg"])
        y += 116

    if subtitle:
        y += 14
        sub_font = _load_font(42)
        for line in _wrap(draw, subtitle, sub_font, max_w)[:2]:
            draw.text((margin, y), line, font=sub_font, fill=style["sub"])
            y += 60

    if bullets:
        _draw_bullets(draw, bullets, margin, max(y + 46, 650), max_w, style["fg"], style["accent_fg"], marker="check")

    foot_font = _load_font(32)
    draw.text((margin, SIZE - margin - 18), "电子学习参考资料 · 拍下自动秒发网盘", font=foot_font, fill=style["sub"])


def _render_floating_card(draw: ImageDraw.ImageDraw, style: Dict[str, Any], title: str, subtitle: Optional[str], bullets: List[str]) -> None:
    pad = 72
    draw.rounded_rectangle(
        [pad, pad, SIZE - pad, SIZE - pad],
        radius=44,
        fill=style["card"],
        outline=style["border"],
        width=4,
    )
    margin = pad + 72
    max_w = SIZE - margin * 2

    tag_font = _load_font(34)
    draw.rounded_rectangle([margin, margin, margin + 320, margin + 60], radius=16, fill=style["accent"])
    draw.text((margin + 26, margin + 10), style["badge"], font=tag_font, fill=(255, 255, 255))

    y = margin + 108
    title_font = _load_font(78)
    for line in _wrap(draw, title, title_font, max_w)[:4]:
        draw.text((margin, y), line, font=title_font, fill=style["fg"])
        y += 104

    if subtitle:
        y += 14
        sub_font = _load_font(40)
        for line in _wrap(draw, subtitle, sub_font, max_w)[:2]:
            draw.text((margin, y), line, font=sub_font, fill=style["sub"])
            y += 58

    if bullets:
        y = max(y + 36, 650)
        draw.line([(margin, y - 24), (SIZE - margin, y - 24)], fill=style["border"], width=2)
        _draw_bullets(draw, bullets, margin, y + 6, max_w, style["fg"], style["accent"], marker="check")

    foot_font = _load_font(32)
    draw.text((margin, SIZE - pad - 68), "24 小时自动发货 · 完整结构清晰", font=foot_font, fill=style["sub"])


def _render_header_banner(draw: ImageDraw.ImageDraw, style: Dict[str, Any], title: str, subtitle: Optional[str], bullets: List[str]) -> None:
    banner_h = 200
    draw.rectangle([0, 0, SIZE, banner_h], fill=style["banner"])
    margin = 96
    max_w = SIZE - margin * 2

    tag_font = _load_font(44)
    draw.text((margin, 74), style["badge"], font=tag_font, fill=(255, 255, 255))

    y = banner_h + 76
    title_font = _load_font(82)
    for line in _wrap(draw, title, title_font, max_w)[:3]:
        draw.text((margin, y), line, font=title_font, fill=style["fg"])
        y += 110

    if subtitle:
        y += 16
        sub_font = _load_font(42)
        for line in _wrap(draw, subtitle, sub_font, max_w)[:2]:
            draw.text((margin, y), line, font=sub_font, fill=style["sub"])
            y += 60

    if bullets:
        _draw_bullets(draw, bullets, margin, max(y + 44, 670), max_w, style["fg"], style["accent"], marker="dot")

    pill_y = SIZE - 128
    draw.rounded_rectangle([margin, pill_y, margin + 450, pill_y + 62], radius=31, outline=style["accent"], width=3)
    foot_font = _load_font(32)
    draw.text((margin + 28, pill_y + 11), "拍下秒发网盘 · 附使用说明", font=foot_font, fill=style["accent"])


def _render_editorial(draw: ImageDraw.ImageDraw, style: Dict[str, Any], title: str, subtitle: Optional[str], bullets: List[str]) -> None:
    margin = 104
    max_w = SIZE - margin * 2

    kicker_font = _load_font(28)
    draw.text((margin, margin - 10), style["badge"], font=kicker_font, fill=style["accent"])
    draw.line([(margin, margin + 40), (SIZE - margin, margin + 40)], fill=style["line"], width=3)
    draw.rectangle([margin, margin + 88, margin + 12, margin + 350], fill=style["accent"])

    tx = margin + 44
    y = margin + 82
    title_font = _load_font(82)
    for line in _wrap(draw, title, title_font, max_w - 44)[:4]:
        draw.text((tx, y), line, font=title_font, fill=style["fg"])
        y += 108

    if subtitle:
        y += 18
        sub_font = _load_font(42)
        for line in _wrap(draw, subtitle, sub_font, max_w - 44)[:2]:
            draw.text((tx, y), line, font=sub_font, fill=style["sub"])
            y += 60

    if bullets:
        _draw_bullets(draw, bullets, margin, max(y + 48, 660), max_w, style["fg"], style["accent"], marker="dot")

    draw.line([(margin, SIZE - margin - 52), (SIZE - margin, SIZE - margin - 52)], fill=style["line"], width=2)
    foot_font = _load_font(32)
    draw.text((margin, SIZE - margin - 26), "电子学习参考资料 · 拍下自动发货", font=foot_font, fill=style["sub"])


def _render_terminal_dark(draw: ImageDraw.ImageDraw, style: Dict[str, Any], title: str, subtitle: Optional[str], bullets: List[str]) -> None:
    pad = 72
    draw.rounded_rectangle([pad, pad, SIZE - pad, SIZE - pad], radius=32, fill=style["panel"])
    # macOS 窗口圆点
    dots = [(255, 95, 86), (255, 189, 46), (39, 201, 63)]
    for i, c in enumerate(dots):
        cx = pad + 44 + i * 38
        cy = pad + 42
        draw.ellipse([cx, cy, cx + 22, cy + 22], fill=c)

    margin = pad + 64
    max_w = SIZE - margin * 2
    draw.rectangle([margin, pad + 98, margin + 130, pad + 110], fill=style["accent"])

    y = pad + 150
    title_font = _load_font(80)
    for line in _wrap(draw, title, title_font, max_w)[:4]:
        draw.text((margin, y), line, font=title_font, fill=style["fg"])
        y += 106

    if subtitle:
        y += 14
        sub_font = _load_font(40)
        for line in _wrap(draw, subtitle, sub_font, max_w)[:2]:
            draw.text((margin, y), line, font=sub_font, fill=style["sub"])
            y += 58

    if bullets:
        _draw_bullets(draw, bullets, margin, max(y + 44, 650), max_w, style["fg"], style["accent"], marker="check")

    foot_font = _load_font(32)
    draw.text((margin, SIZE - pad - 68), style["badge"], font=foot_font, fill=style["accent"])


_RENDERERS = {
    "highlighter": _render_highlighter,
    "floating_card": _render_floating_card,
    "header_banner": _render_header_banner,
    "editorial": _render_editorial,
    "terminal_dark": _render_terminal_dark,
}


def render_card(
    title: str,
    subtitle: Optional[str] = None,
    bullets: Optional[List[str]] = None,
    theme: str = "auto",
) -> bytes:
    """渲染 1200x1200 JPEG 知识卡片，返回字节。"""
    style = pick_style(theme)
    img = Image.new("RGB", (SIZE, SIZE), style["bg"])
    draw = ImageDraw.Draw(img)
    clean_bullets = [b for b in (bullets or []) if b][:4]
    renderer = _RENDERERS.get(style["layout"], _render_editorial)
    renderer(draw, style, title, subtitle, clean_bullets)

    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=90)
    return buf.getvalue()


def render_delivery_card(
    title: str,
    bullets: Optional[List[str]] = None,
    theme: str = "warm_paper",
) -> bytes:
    """渲染第 2 张『包含内容与 24h 自动发货流程说明』副图（1200x1200 JPEG），提升详情页停留与想要率。"""
    colors = pick_style(theme)
    bg = colors["bg"]
    fg = colors["fg"]
    accent = colors["accent"]
    sub = colors["sub"]
    # 暗色背景时自动切换为柔和浅色说明卡，保证长文字易读
    if sum(bg) < 300:
        bg, fg, sub = (250, 248, 244), (42, 40, 38), (118, 114, 108)

    img = Image.new("RGB", (SIZE, SIZE), bg)
    draw = ImageDraw.Draw(img)
    margin = 100
    max_w = SIZE - margin * 2

    tag_font = _load_font(40)
    tag_fg = colors.get("accent_fg", (255, 255, 255)) if sum(accent) > 540 else (255, 255, 255)
    draw.rounded_rectangle([margin, margin, margin + 360, margin + 72], radius=16, fill=accent)
    draw.text((margin + 28, margin + 12), "资料内容与发货说明", font=tag_font, fill=tag_fg)

    y = margin + 120
    title_font = _load_font(56)
    for line in _wrap(draw, title, title_font, max_w)[:2]:
        draw.text((margin, y), line, font=title_font, fill=fg)
        y += 78

    y += 32
    draw.line([(margin, y), (SIZE - margin, y)], fill=sub, width=2)
    y += 44

    sec_font = _load_font(44)
    body_font = _load_font(40)
    items = [b for b in (bullets or []) if b][:3] or ["完整整理包（结构清晰可直接参考）", "附基础配置 / 使用说明笔记"]
    draw.text((margin, y), "一、包含内容", font=sec_font, fill=fg)
    y += 68
    for it in items:
        draw.text((margin + 16, y), f"✓  {it}", font=body_font, fill=fg)
        y += 60

    y += 36
    draw.text((margin, y), "二、24 小时自动发货流程", font=sec_font, fill=fg)
    y += 68
    steps = [
        "1. 直接拍下付款（无需等客服在线）",
        "2. 系统数秒内于闲鱼聊天窗自动发送网盘链接与提取码",
        "3. 电子数字资料发出后不支持无理由退换，有问题随时留言",
    ]
    for st in steps:
        for line in _wrap(draw, st, body_font, max_w - 20)[:2]:
            draw.text((margin + 16, y), line, font=body_font, fill=sub)
            y += 56
        y += 8

    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=90)
    return buf.getvalue()
