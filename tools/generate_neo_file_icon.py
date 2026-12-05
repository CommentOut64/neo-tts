"""生成 NeoTTS `.neo` 工程文件专属多分辨率 Windows `.ico` 图标（分尺寸层级与整数像素对齐）。"""

from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFont


ICON_SIZES = [(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (24, 24), (16, 16)]
DEFAULT_OUTPUT = Path(__file__).resolve().parents[1] / "frontend" / "public" / "neo-file.ico"

# 与应用主图标 512.ico（IBM Carbon text-to-speech）保持完全一致的扁平天蓝主色
PRIMARY = (88, 166, 255, 255)  # #58A6FF
LARGE_PAPER_BG = (88, 166, 255, 16)
LARGE_FOLD_BG = (88, 166, 255, 52)
MED_PAPER_BG = (88, 166, 255, 22)
MED_FOLD_BG = (88, 166, 255, 68)
SMALL_PAPER_BG = (88, 166, 255, 24)
SMALL_FOLD_BG = (88, 166, 255, 76)
WHITE = (255, 255, 255, 255)


def _load_bold_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        Path(r"C:\Windows\Fonts\segoeuib.ttf"),
        Path(r"C:\Windows\Fonts\arialbd.ttf"),
        Path(r"C:\Windows\Fonts\calibrib.ttf"),
        Path(r"C:\Windows\Fonts\tahomabd.ttf"),
    ]
    for font_path in candidates:
        if font_path.is_file():
            try:
                return ImageFont.truetype(str(font_path), size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _fill_px_rect(
    img: Image.Image,
    x0: int,
    y0: int,
    x1_incl: int,
    y1_incl: int,
    color: tuple[int, int, int, int],
) -> None:
    """按闭区间 [x0..x1_incl, y0..y1_incl] 精准填充整像素块，避免任何亚像素模糊。"""
    if x1_incl < x0 or y1_incl < y0:
        return
    patch = Image.new("RGBA", (x1_incl - x0 + 1, y1_incl - y0 + 1), color)
    img.paste(patch, (x0, y0))


def _clear_px(img: Image.Image, *coords: tuple[int, int]) -> None:
    for x, y in coords:
        img.putpixel((x, y), (0, 0, 0, 0))


def _render_pixel_doc_shell(
    size: int,
    *,
    left: int,
    top: int,
    right: int,
    bottom: int,
    border: int,
    fold: int,
    paper_bg: tuple[int, int, int, int],
    fold_bg: tuple[int, int, int, int],
) -> Image.Image:
    """直接在整数像素网格绘制无模糊的折角文档外框与底色。"""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    fold_x0 = right - fold
    fold_y1 = top + fold

    for y in range(top, bottom + 1):
        for x in range(left, right + 1):
            # 切除左上/左下/右下外角 1px，形成微圆角
            if (x == left and y in (top, bottom)) or (x == right and y == bottom):
                continue
            # 右上角斜切线：从 (fold_x0, top) 到 (right, fold_y1)
            rel = (x - fold_x0) - (y - top)
            if rel > 0:
                continue

            on_outer_border = (
                x < left + border
                or x > right - border
                or y < top + border
                or y > bottom - border
            )
            # 2px 边框下的内角柔顺处理（仅 1px 最内折角补边）
            if border >= 2 and (
                (x == left + border and y in (top + border, bottom - border))
                or (x == right - border and y == bottom - border)
            ):
                on_outer_border = True

            # 右上 45° 斜边宽度与边框一致
            on_diag_border = -border < rel <= 0 and x >= fold_x0 and y <= fold_y1
            in_fold_box = x >= fold_x0 and y <= fold_y1
            on_fold_inner_edge = in_fold_box and (
                x < fold_x0 + max(1, border - (1 if border >= 2 else 0))
                or y > fold_y1 - max(1, border - (1 if border >= 2 else 0))
            )

            if on_outer_border or on_diag_border or on_fold_inner_edge:
                img.putpixel((x, y), PRIMARY)
            elif in_fold_box:
                img.putpixel((x, y), fold_bg)
            else:
                img.putpixel((x, y), paper_bg)

    return img


def _render_16px() -> Image.Image:
    """16×16 整数网格极简图标：折角文档 + 2 条文本条 + 实心极简气泡（无小字）。"""
    img = _render_pixel_doc_shell(
        16,
        left=2,
        top=1,
        right=13,
        bottom=14,
        border=1,
        fold=4,
        paper_bg=SMALL_PAPER_BG,
        fold_bg=SMALL_FOLD_BG,
    )
    # 左上 2 条 1px 锐利横条，中间空 1px（y=4, y=6）
    _fill_px_rect(img, 4, 4, 7, 4, PRIMARY)
    _fill_px_rect(img, 4, 6, 6, 6, PRIMARY)

    # 右下高对比实心圆角小气泡 + 1px 斜尾（x=7..11, y=8..11，圆角切角）
    _fill_px_rect(img, 7, 8, 11, 11, PRIMARY)
    _clear_px(img, (7, 8), (11, 8), (7, 11), (11, 11))
    # 用纸面底色复原切角位置像素，避免在半透明底上抠出黑洞
    for px, py in ((7, 8), (11, 8), (7, 11), (11, 11)):
        img.putpixel((px, py), SMALL_PAPER_BG)
    img.putpixel((8, 12), PRIMARY)
    return img


def _render_24px() -> Image.Image:
    """24×24 整数网格精简图标：2px 边框 + 2 条文本条 + 清晰实心气泡（无小字）。"""
    img = _render_pixel_doc_shell(
        24,
        left=3,
        top=1,
        right=20,
        bottom=22,
        border=2,
        fold=5,
        paper_bg=SMALL_PAPER_BG,
        fold_bg=SMALL_FOLD_BG,
    )
    # 左上 2 条 2px 锐利横条（中间空 2px）
    _fill_px_rect(img, 6, 6, 12, 7, PRIMARY)
    _fill_px_rect(img, 6, 10, 10, 11, PRIMARY)

    # 右下 8×6 实心圆角对话气泡（x=10..17, y=13..18）
    _fill_px_rect(img, 10, 13, 17, 18, PRIMARY)
    for px, py in ((10, 13), (17, 13), (10, 18), (17, 18)):
        img.putpixel((px, py), SMALL_PAPER_BG)
    # 清晰 2px 斜尾向下延伸至 y=20
    _fill_px_rect(img, 12, 19, 13, 19, PRIMARY)
    _fill_px_rect(img, 11, 20, 12, 20, PRIMARY)
    return img


def _render_32px() -> Image.Image:
    """32×32 整数网格图标：2px 边框 + 3 条文本条 + 左下转换折弧 + 醒目对话气泡（不塞小字）。"""
    img = _render_pixel_doc_shell(
        32,
        left=4,
        top=2,
        right=27,
        bottom=29,
        border=2,
        fold=6,
        paper_bg=MED_PAPER_BG,
        fold_bg=MED_FOLD_BG,
    )
    # 左上 3 条 2px 横条（1:1:0.5，每条之间空 2px）
    _fill_px_rect(img, 8, 7, 16, 8, PRIMARY)
    _fill_px_rect(img, 8, 11, 16, 12, PRIMARY)
    _fill_px_rect(img, 8, 15, 12, 16, PRIMARY)

    # 左下 2px 转换弧（x=8..13, y=19..24，直角外切圆角）
    _fill_px_rect(img, 8, 19, 9, 22, PRIMARY)
    _fill_px_rect(img, 9, 21, 10, 23, PRIMARY)
    _fill_px_rect(img, 10, 23, 13, 24, PRIMARY)

    # 右下 10×7 醒目实心气泡（x=15..24, y=17..23）+ 3 行顺滑斜阶梯尾巴
    _fill_px_rect(img, 15, 17, 24, 23, PRIMARY)
    for px, py in ((15, 17), (24, 17), (15, 23), (24, 23)):
        img.putpixel((px, py), MED_PAPER_BG)
    _fill_px_rect(img, 18, 24, 19, 24, PRIMARY)
    _fill_px_rect(img, 17, 25, 18, 25, PRIMARY)
    _fill_px_rect(img, 16, 26, 17, 26, PRIMARY)
    return img


def _build_cut_doc_mask(
    width: int,
    height: int,
    left: float,
    top: float,
    right: float,
    bottom: float,
    radius: float,
    cut_c: float,
) -> Image.Image:
    """生成带圆角且沿 x - y > cut_c 精准斜切右上折角的文档掩码。"""
    mask = Image.new("L", (width, height), 0)
    draw = ImageDraw.Draw(mask)
    draw.rounded_rectangle([left, top, right, bottom], radius=radius, fill=255)
    pad = max(width, height)
    x_at_top = cut_c + top
    y_at_right = right - cut_c
    dx = right - x_at_top
    dy = y_at_right - top
    draw.polygon(
        [
            (x_at_top - dx * 2, top - dy * 2),
            (right + pad, top - dy * 2 - pad),
            (right + dx * 2, y_at_right + dy * 2),
        ],
        fill=0,
    )
    return mask


def _render_document_shell(
    size_px: int,
    *,
    left: float,
    top: float,
    right: float,
    bottom: float,
    radius: float,
    fold: float,
    stroke_w: float,
    flap_sw: float,
    paper_bg: tuple[int, int, int, int],
    fold_bg: tuple[int, int, int, int],
) -> Image.Image:
    """绘制统一的扁平折角文档底板、等宽外框与右上角折页。"""
    fold_x0 = right - fold
    fold_y1 = top + fold
    outer_cut_c = fold_x0 - top
    inner_cut_c = outer_cut_c - stroke_w * math.sqrt(2.0)

    doc_mask = _build_cut_doc_mask(size_px, size_px, left, top, right, bottom, radius, outer_cut_c)
    inner_mask = _build_cut_doc_mask(
        size_px,
        size_px,
        left + stroke_w,
        top + stroke_w,
        right - stroke_w,
        bottom - stroke_w,
        max(1.0, radius - stroke_w),
        inner_cut_c,
    )
    outline_mask = ImageChops.subtract(doc_mask, inner_mask)

    canvas = Image.new("RGBA", (size_px, size_px), (0, 0, 0, 0))
    canvas.paste(Image.new("RGBA", (size_px, size_px), paper_bg), (0, 0), doc_mask)

    solid_primary = Image.new("RGBA", (size_px, size_px), PRIMARY)
    outline_layer = Image.new("RGBA", (size_px, size_px), (0, 0, 0, 0))
    outline_layer.paste(solid_primary, (0, 0), outline_mask)
    canvas = Image.alpha_composite(canvas, outline_layer)

    fold_mask = Image.new("L", (size_px, size_px), 0)
    ImageDraw.Draw(fold_mask).polygon([(fold_x0, top), (fold_x0, fold_y1), (right, fold_y1)], fill=255)
    fold_layer = Image.new("RGBA", (size_px, size_px), (0, 0, 0, 0))
    fold_layer.paste(Image.new("RGBA", (size_px, size_px), fold_bg), (0, 0), fold_mask)
    canvas = Image.alpha_composite(canvas, fold_layer)

    flap_stroke = Image.new("L", (size_px, size_px), 0)
    fs_draw = ImageDraw.Draw(flap_stroke)
    fs_draw.rectangle([fold_x0, top, fold_x0 + flap_sw, fold_y1], fill=255)
    fs_draw.rectangle([fold_x0, fold_y1 - flap_sw, right, fold_y1], fill=255)
    flap_stroke = ImageChops.multiply(flap_stroke, doc_mask)
    flap_layer = Image.new("RGBA", (size_px, size_px), (0, 0, 0, 0))
    flap_layer.paste(solid_primary, (0, 0), flap_stroke)
    return Image.alpha_composite(canvas, flap_layer)


def _draw_quarter_arc_mask(
    width: int,
    height: int,
    *,
    cx: float,
    cy: float,
    r_outer: float,
    stroke_w: float,
    ext_up: float,
    ext_right: float,
) -> Image.Image:
    """绘制 Carbon 风格左下四分之一转换圆弧，保持平头端点。"""
    r_inner = max(1.0, r_outer - stroke_w)
    ring = Image.new("L", (width, height), 0)
    ring_draw = ImageDraw.Draw(ring)
    ring_draw.ellipse([cx - r_outer, cy - r_outer, cx + r_outer, cy + r_outer], fill=255)
    ring_draw.ellipse([cx - r_inner, cy - r_inner, cx + r_inner, cy + r_inner], fill=0)

    clip = Image.new("L", (width, height), 0)
    ImageDraw.Draw(clip).rectangle([0, cy, cx, height], fill=255)
    arc = ImageChops.multiply(ring, clip)

    arc_draw = ImageDraw.Draw(arc)
    if ext_up > 0:
        arc_draw.rectangle([cx - r_outer, cy - ext_up, cx - r_inner, cy], fill=255)
    if ext_right > 0:
        arc_draw.rectangle([cx, cy + r_inner, cx + ext_right, cy + r_outer], fill=255)
    return arc


def _draw_bubble_mask(
    width: int,
    height: int,
    *,
    bx0: float,
    by0: float,
    bx1: float,
    by1: float,
    radius: float,
    stroke_w: float,
    u: float,
) -> Image.Image:
    """绘制 Carbon 风格镂空几何对话气泡（含底部缺口与 60° 斜向尾巴）。"""
    mask = Image.new("L", (width, height), 0)
    draw = ImageDraw.Draw(mask)
    draw.rounded_rectangle([bx0, by0, bx1, by1], radius=radius, fill=255)
    inner_r = max(1.0, radius - stroke_w * 0.65)
    draw.rounded_rectangle(
        [bx0 + stroke_w, by0 + stroke_w, bx1 - stroke_w, by1 - stroke_w],
        radius=inner_r,
        fill=0,
    )

    gap_left = bx0 + 3.0 * u
    gap_right = bx0 + 5.1 * u
    draw.rectangle([gap_left, by1 - stroke_w - 2, gap_right, by1 + 4], fill=0)

    p_base_x = gap_right + stroke_w * 0.48
    p_base_y = by1 - stroke_w * 0.5
    tail_len = 2.65 * u
    angle = math.radians(120.0)
    dir_x = math.cos(angle)
    dir_y = math.sin(angle)
    perp_x = -dir_y
    perp_y = dir_x
    half_w = stroke_w * 0.5
    tip_x = p_base_x + dir_x * tail_len
    tip_y = p_base_y + dir_y * tail_len
    draw.polygon(
        [
            (p_base_x - perp_x * half_w - dir_x * stroke_w * 0.6, p_base_y - perp_y * half_w - dir_y * stroke_w * 0.6),
            (p_base_x + perp_x * half_w - dir_x * stroke_w * 0.6, p_base_y + perp_y * half_w - dir_y * stroke_w * 0.6),
            (tip_x + perp_x * half_w, tip_y + perp_y * half_w),
            (tip_x - perp_x * half_w, tip_y - perp_y * half_w),
        ],
        fill=255,
    )
    draw.rounded_rectangle(
        [bx0 + stroke_w, by0 + stroke_w, bx1 - stroke_w, by1 - stroke_w],
        radius=inner_r,
        fill=0,
    )
    return mask


def _render_48px() -> Image.Image:
    """48×48 纯图形中图（整数网格 4× 超采样 + BOX 下采样，无振铃虚边、无拥挤小字）。"""
    scale = 4
    w = 48 * scale
    px = float(scale)

    canvas = _render_document_shell(
        w,
        left=6 * px,
        top=3 * px,
        right=42 * px - 1,
        bottom=45 * px - 1,
        radius=3 * px,
        fold=10 * px,
        stroke_w=3 * px,
        flap_sw=2 * px,
        paper_bg=MED_PAPER_BG,
        fold_bg=MED_FOLD_BG,
    )
    solid_primary = Image.new("RGBA", (w, w), PRIMARY)

    sym = Image.new("L", (w, w), 0)
    sd = ImageDraw.Draw(sym)
    # 3 条整像素对齐加粗横条（各高 3px、间隔 3px）
    sd.rectangle([11 * px, 10 * px, 24 * px - 1, 13 * px - 1], fill=255)
    sd.rectangle([11 * px, 16 * px, 24 * px - 1, 19 * px - 1], fill=255)
    sd.rectangle([11 * px, 22 * px, 18 * px - 1, 25 * px - 1], fill=255)

    # 左下 3px 宽转换圆弧
    arc = _draw_quarter_arc_mask(
        w,
        w,
        cx=20 * px,
        cy=28 * px,
        r_outer=8 * px,
        stroke_w=3 * px,
        ext_up=1 * px,
        ext_right=1 * px,
    )
    sym = ImageChops.lighter(sym, arc)

    # 右下 3px 宽镂空对话气泡（内腔充足，不糊不粘连）
    bubble = _draw_bubble_mask(
        w,
        w,
        bx0=23 * px,
        by0=21 * px,
        bx1=38 * px - 1,
        by1=33 * px - 1,
        radius=2.5 * px,
        stroke_w=3 * px,
        u=1.6 * px,
    )
    sym = ImageChops.lighter(sym, bubble)

    sym_layer = Image.new("RGBA", (w, w), (0, 0, 0, 0))
    sym_layer.paste(solid_primary, (0, 0), sym)
    canvas = Image.alpha_composite(canvas, sym_layer)
    return canvas.resize((48, 48), Image.Resampling.BOX)


def _render_large_icon(canvas_size: int = 1024) -> Image.Image:
    """64 / 128 / 256px 主图：加大留白间距，保证 64px 同样锐利清晰。"""
    w = h = canvas_size
    u = canvas_size / 32.0

    canvas = _render_document_shell(
        w,
        left=4.0 * u,
        top=2.0 * u,
        right=28.0 * u,
        bottom=30.0 * u,
        radius=2.2 * u,
        fold=7.4 * u,
        stroke_w=1.6 * u,
        flap_sw=1.25 * u,
        paper_bg=LARGE_PAPER_BG,
        fold_bg=LARGE_FOLD_BG,
    )
    solid_primary = Image.new("RGBA", (w, h), PRIMARY)

    symbol_mask = Image.new("L", (w, h), 0)
    sym_draw = ImageDraw.Draw(symbol_mask)
    bar_h = 1.42 * u
    sym_draw.rectangle([7.1 * u, 6.0 * u, 15.1 * u, 6.0 * u + bar_h], fill=255)
    sym_draw.rectangle([7.1 * u, 8.8 * u, 15.1 * u, 8.8 * u + bar_h], fill=255)
    sym_draw.rectangle([7.1 * u, 11.6 * u, 11.2 * u, 11.6 * u + bar_h], fill=255)

    tts_sw = 1.42 * u
    arc_mask = _draw_quarter_arc_mask(
        w,
        h,
        cx=12.6 * u,
        cy=15.0 * u,
        r_outer=4.7 * u,
        stroke_w=tts_sw,
        ext_up=0.6 * u,
        ext_right=0.9 * u,
    )
    symbol_mask = ImageChops.lighter(symbol_mask, arc_mask)

    bubble_mask = _draw_bubble_mask(
        w,
        h,
        bx0=15.5 * u,
        by0=11.4 * u,
        bx1=24.9 * u,
        by1=18.0 * u,
        radius=1.35 * u,
        stroke_w=tts_sw,
        u=u,
    )
    symbol_mask = ImageChops.lighter(symbol_mask, bubble_mask)

    symbol_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    symbol_layer.paste(solid_primary, (0, 0), symbol_mask)
    canvas = Image.alpha_composite(canvas, symbol_layer)

    # 底部 "NEO" 扁平铭牌（适当加高字号增强 64px 锐度）
    badge_mask = Image.new("L", (w, h), 0)
    bx_l, by_t, bx_r, by_b = 7.1 * u, 21.8 * u, 24.9 * u, 27.5 * u
    ImageDraw.Draw(badge_mask).rounded_rectangle([bx_l, by_t, bx_r, by_b], radius=1.45 * u, fill=255)
    badge_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    badge_layer.paste(solid_primary, (0, 0), badge_mask)
    canvas = Image.alpha_composite(canvas, badge_layer)

    text_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    text_draw = ImageDraw.Draw(text_layer)
    font = _load_bold_font(int(round(4.3 * u)))
    text = "NEO"
    bbox = text_draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    tx = (bx_l + bx_r) / 2.0 - tw / 2.0 - bbox[0]
    ty = (by_t + by_b) / 2.0 - th / 2.0 - bbox[1]
    text_draw.text((tx, ty), text, font=font, fill=WHITE)
    return Image.alpha_composite(canvas, text_layer)


def generate_neo_ico(output_path: Path = DEFAULT_OUTPUT) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    master = _render_large_icon(1024)
    small_renderers = {
        16: _render_16px,
        24: _render_24px,
        32: _render_32px,
        48: _render_48px,
    }
    frames: list[Image.Image] = []
    for size, _ in ICON_SIZES:
        renderer = small_renderers.get(size)
        if renderer is not None:
            frames.append(renderer())
        else:
            frames.append(master.resize((size, size), Image.Resampling.LANCZOS))

    frames[0].save(
        output_path,
        format="ICO",
        sizes=ICON_SIZES,
        append_images=frames[1:],
    )
    return output_path


if __name__ == "__main__":
    generated = generate_neo_ico()
    print(f"Generated .neo icon: {generated}")
