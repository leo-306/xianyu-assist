"""商品封面卡片渲染器（PIPE-3）：Pillow + 中文字体本地渲染。"""

from __future__ import annotations

import io
import os
import re
from typing import List, Optional

from PIL import Image, ImageDraw, ImageFont

CARD_THEMES = {
    "warm_paper": {"bg": (250, 244, 230), "fg": (60, 48, 36), "accent": (176, 112, 60), "sub": (120, 104, 88)},
    "clean_white": {"bg": (246, 247, 249), "fg": (34, 38, 46), "accent": (70, 110, 200), "sub": (110, 116, 128)},
    "dark_tech": {"bg": (18, 22, 30), "fg": (232, 238, 248), "accent": (64, 200, 160), "sub": (140, 150, 168)},
    "sage_note": {"bg": (238, 245, 239), "fg": (36, 54, 44), "accent": (72, 142, 102), "sub": (102, 122, 110)},
    "auto": {"bg": (251, 247, 238), "fg": (48, 42, 36), "accent": (230, 178, 76), "sub": (124, 114, 102)},
    "editorial_card": {"bg": (251, 245, 238), "fg": (50, 44, 40), "accent": (232, 118, 92), "sub": (120, 110, 102)},
    "desk_shot": {"bg": (248, 242, 232), "fg": (52, 43, 35), "accent": (214, 156, 72), "sub": (126, 112, 98)},
    "memo_note": {"bg": (252, 249, 240), "fg": (42, 40, 38), "accent": (240, 188, 78), "sub": (128, 122, 112)},
    "minimal_zine": {"bg": (247, 246, 242), "fg": (38, 40, 42), "accent": (92, 138, 108), "sub": (122, 126, 124)},
    "folder_pack": {"bg": (245, 244, 240), "fg": (44, 44, 46), "accent": (222, 162, 62), "sub": (120, 120, 124)},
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


def render_card(
    title: str,
    subtitle: Optional[str] = None,
    bullets: Optional[List[str]] = None,
    theme: str = "warm_paper",
) -> bytes:
    """渲染 1200x1200 JPEG 知识卡片，返回字节。"""
    colors = CARD_THEMES.get(theme, CARD_THEMES["warm_paper"])
    img = Image.new("RGB", (SIZE, SIZE), colors["bg"])
    draw = ImageDraw.Draw(img)
    margin = 100
    max_w = SIZE - margin * 2

    draw.rectangle([margin, margin, margin + 120, margin + 14], fill=colors["accent"])
    y = margin + 70

    title_font = _load_font(84)
    title_lines = _wrap(draw, title, title_font, max_w)[:4]
    for line in title_lines:
        draw.text((margin, y), line, font=title_font, fill=colors["fg"])
        y += 112

    if subtitle:
        y += 20
        sub_font = _load_font(44)
        for line in _wrap(draw, subtitle, sub_font, max_w)[:2]:
            draw.text((margin, y), line, font=sub_font, fill=colors["sub"])
            y += 64

    bullets = [b for b in (bullets or []) if b][:4]
    if bullets:
        y = max(y + 50, 640)
        b_font = _load_font(48)
        for b in bullets:
            draw.ellipse([margin, y + 16, margin + 20, y + 36], fill=colors["accent"])
            for i, line in enumerate(_wrap(draw, b, b_font, max_w - 60)[:2]):
                draw.text((margin + 50, y), line, font=b_font, fill=colors["fg"])
                y += 66
            y += 24

    foot_font = _load_font(34)
    draw.text((margin, SIZE - margin - 20), "电子学习参考资料 · 拍下自动发货", font=foot_font, fill=colors["sub"])

    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=90)
    return buf.getvalue()
