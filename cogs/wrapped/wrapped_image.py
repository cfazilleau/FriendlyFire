"""Pillow renderer for Wrapped cards. Pure and blocking: call through asyncio.to_thread.

All strings arrive pre-formatted and localised; this module only lays them out.
"""
import io
import math
from dataclasses import dataclass, field

from PIL import Image, ImageDraw, ImageFilter, ImageFont
from pilmoji import Pilmoji

import emoji

from cogs.quotes.quote_image import DISCORD_EMOJI_REGEX, get_text_length

W, H = 1080, 1350
MARGIN = 80
WHITE = (255, 255, 255, 255)
MUTED = (255, 255, 255, 165)
DARK = (18, 18, 18)


@dataclass
class Fonts:
    regular: str
    bold: str
    black: str

    def get(self, weight: str, size: int) -> ImageFont.FreeTypeFont:
        return ImageFont.truetype(getattr(self, weight), size)


@dataclass
class Tile:
    label: str
    value: str


@dataclass
class CardData:
    header: str                       # small accent line at the top, e.g. "MY SERVER · WRAPPED 2026"
    title: str                        # user display name / guild name
    subtitle: str                     # rank line / "Server Wrapped"
    avatar: bytes | None              # avatar or guild icon (any Pillow-readable format)
    hero_value: str                   # big number
    hero_label: str
    list_title: str
    list_items: list[tuple[str, str]]  # (name, value) rows next to the hero number
    tiles: list[Tile]                 # 3-column grid
    extras: str                       # one centred line under the grid ('' to hide)
    banner_title: str
    banner_text: str
    footer: str
    accent: tuple[int, int, int] = (29, 185, 84)
    fonts: Fonts = field(default=None)


def hex_to_rgb(value: str, default=(29, 185, 84)) -> tuple[int, int, int]:
    try:
        value = value.lstrip('#')
        return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))
    except (ValueError, AttributeError, IndexError):
        return default


def _scale(color, factor: float) -> tuple[int, int, int]:
    return tuple(max(0, min(255, int(c * factor))) for c in color)


def _is_emoji_only(text: str) -> bool:
    stripped = ''.join(c for c in DISCORD_EMOJI_REGEX.sub('', text) if not emoji.is_emoji(c) and c not in '‍️')
    return bool(text.strip()) and not stripped.strip()


def _ptext(pm: Pilmoji, xy, text: str, font, fill):
    # pilmoji places emoji relative to the glyph box of the surrounding text; on an emoji-only
    # line that box is empty and the emoji land ~0.7em too low, so pull them back up.
    dy = -round(font.size * 0.7) if _is_emoji_only(text) else -round(font.size * 0.1)
    pm.text(xy, text, font=font, fill=fill, emoji_position_offset=(0, dy))


def _ellipsize(draw: ImageDraw.ImageDraw, text: str, font, max_width: int) -> str:
    if get_text_length(draw, text, font) <= max_width:
        return text
    while text and get_text_length(draw, text + '…', font) > max_width:
        text = text[:-1]
    return text.rstrip() + '…'


def _fit_font(draw: ImageDraw.ImageDraw, text: str, fonts: Fonts, weight: str, size: int, max_width: int, min_size: int = 20):
    while size > min_size:
        font = fonts.get(weight, size)
        if get_text_length(draw, text, font) <= max_width:
            return font
        size -= 4
    return fonts.get(weight, min_size)


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, max_width: int, max_lines: int) -> list[str]:
    lines, current = [], ''
    for word in text.split():
        candidate = f'{current} {word}'.strip()
        if get_text_length(draw, candidate, font) <= max_width or not current:
            current = candidate
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = _ellipsize(draw, lines[-1] + ' …', font, max_width)
    return lines


def _background(accent) -> Image.Image:
    top = Image.new('RGB', (W, H), _scale(accent, 0.45))
    bottom = Image.new('RGB', (W, H), DARK)
    mask = Image.linear_gradient('L').resize((W, H))
    bg = Image.composite(bottom, top, mask).convert('RGBA')

    # Soft accent glows, blurred at quarter resolution to keep rendering fast.
    small = Image.new('RGBA', (W // 4, H // 4), (0, 0, 0, 0))
    glow = ImageDraw.Draw(small)
    glow.ellipse((W // 4 - 120, -60, W // 4 + 80, 140), fill=(*accent, 150))
    glow.ellipse((-90, H // 4 - 170, 110, H // 4 + 10), fill=(*_scale(accent, 0.8), 90))
    small = small.filter(ImageFilter.GaussianBlur(40)).resize((W, H), Image.Resampling.BICUBIC)
    return Image.alpha_composite(bg, small)


def _circle_image(data: bytes | None, size: int, accent, initial: str, fonts: Fonts) -> Image.Image:
    mask = Image.new('L', (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
    try:
        img = Image.open(io.BytesIO(data)).convert('RGBA').resize((size, size), Image.Resampling.LANCZOS)
    except Exception:
        img = Image.new('RGBA', (size, size), (*accent, 255))
        d = ImageDraw.Draw(img)
        d.text((size // 2, size // 2), (initial or '?')[0].upper(), font=fonts.get('black', size // 2),
               fill=DARK, anchor='mm')
    out = Image.new('RGBA', (size, size), (0, 0, 0, 0))
    out.paste(img, (0, 0), mask)
    return out


def render_card(data: CardData) -> bytes:
    fonts, accent = data.fonts, data.accent
    img = _background(accent)
    content_w = W - 2 * MARGIN

    # Translucent panels go on their own layer: ImageDraw would overwrite alpha instead of blending.
    panels = Image.new('RGBA', (W, H), (0, 0, 0, 0))
    pd = ImageDraw.Draw(panels)

    cols = 3
    gap = 18
    tile_w = (content_w - gap * (cols - 1)) // cols
    tile_h = 112
    rows = math.ceil(len(data.tiles) / cols)
    grid_top = 620
    tile_boxes = []
    for i in range(len(data.tiles)):
        r, c = divmod(i, cols)
        x = MARGIN + c * (tile_w + gap)
        y = grid_top + r * (tile_h + gap)
        tile_boxes.append((x, y))
        pd.rounded_rectangle((x, y, x + tile_w, y + tile_h), radius=22, fill=(255, 255, 255, 22))
    grid_bottom = grid_top + rows * (tile_h + gap) - gap

    banner_top, banner_h = 1070, 180
    pd.rounded_rectangle((MARGIN, banner_top, W - MARGIN, banner_top + banner_h), radius=30, fill=(*accent, 255))
    img = Image.alpha_composite(img, panels)

    draw = ImageDraw.Draw(img)
    f_header = fonts.get('bold', 30)
    f_title_max = 64
    f_sub = fonts.get('regular', 32)
    f_list_title = fonts.get('bold', 30)
    f_list = fonts.get('regular', 30)
    f_list_val = fonts.get('bold', 30)
    f_label = fonts.get('regular', 24)
    f_extras = fonts.get('regular', 28)
    f_banner_text = fonts.get('regular', 28)
    f_footer = fonts.get('regular', 22)

    with Pilmoji(img, draw=draw) as pm:
        # Header
        _ptext(pm, (MARGIN, 60), _ellipsize(draw, data.header.upper(), f_header, content_w), font=f_header, fill=(*accent, 255))

        # Avatar + title block
        avatar_size = 180
        ring = Image.new('RGBA', (avatar_size + 16, avatar_size + 16), (0, 0, 0, 0))
        ImageDraw.Draw(ring).ellipse((0, 0, avatar_size + 15, avatar_size + 15), fill=(*accent, 255))
        img.alpha_composite(ring, (MARGIN - 8, 122))
        img.alpha_composite(_circle_image(data.avatar, avatar_size, accent, data.title, fonts), (MARGIN, 130))

        text_x = MARGIN + avatar_size + 40
        text_w = W - MARGIN - text_x
        f_title = _fit_font(draw, data.title, fonts, 'black', f_title_max, text_w, 40)
        _ptext(pm, (text_x, 160), _ellipsize(draw, data.title, f_title, text_w), font=f_title, fill=WHITE)
        for i, line in enumerate(_wrap(draw, data.subtitle, f_sub, text_w, 2)):
            _ptext(pm, (text_x, 245 + i * 42), line, font=f_sub, fill=MUTED)

        # Hero number (left) + ranked list (right)
        hero_w = 430
        f_hero = _fit_font(draw, data.hero_value, fonts, 'black', 150, hero_w, 60)
        draw.text((MARGIN, 470), data.hero_value, font=f_hero, fill=WHITE, anchor='ls')
        for i, line in enumerate(_wrap(draw, data.hero_label, fonts.get('bold', 36), hero_w, 2)):
            draw.text((MARGIN, 520 + i * 44), line, font=fonts.get('bold', 36), fill=(*accent, 255), anchor='ls')

        list_x = MARGIN + hero_w + 50
        list_w = W - MARGIN - list_x
        _ptext(pm, (list_x, 360), data.list_title.upper(), font=f_list_title, fill=(*accent, 255))
        row_h = 44 if len(data.list_items) <= 3 else 40
        for i, (name, value) in enumerate(data.list_items[:5]):
            y = 410 + i * row_h
            value_w = int(get_text_length(draw, value, f_list_val))
            rank = f'{i + 1}  '
            rank_w = int(get_text_length(draw, rank, f_list_val))
            draw.text((list_x, y), rank, font=f_list_val, fill=MUTED)
            name = _ellipsize(draw, name, f_list, list_w - rank_w - value_w - 20)
            _ptext(pm, (list_x + rank_w, y), name, font=f_list, fill=WHITE)
            draw.text((W - MARGIN - value_w, y), value, font=f_list_val, fill=WHITE)

        # Tiles
        for (x, y), tile in zip(tile_boxes, data.tiles):
            inner = tile_w - 44
            _ptext(pm, (x + 22, y + 18), _ellipsize(draw, tile.label.upper(), f_label, inner), font=f_label, fill=MUTED)
            f_value = _fit_font(draw, tile.value, fonts, 'bold', 40, inner, 26)
            _ptext(pm, (x + 22, y + 54), _ellipsize(draw, tile.value, f_value, inner), font=f_value, fill=WHITE)

        # Extras line
        if data.extras:
            line = _ellipsize(draw, data.extras, f_extras, content_w)
            lw = get_text_length(draw, line, f_extras)
            _ptext(pm, (int((W - lw) // 2), grid_bottom + 28), line, font=f_extras, fill=MUTED)

        # Banner (badge / highlight)
        inner = content_w - 80
        f_banner = _fit_font(draw, data.banner_title, fonts, 'black', 52, inner, 30)
        _ptext(pm, (MARGIN + 40, banner_top + 22), _ellipsize(draw, data.banner_title, f_banner, inner), font=f_banner, fill=DARK)
        for i, line in enumerate(_wrap(draw, data.banner_text, f_banner_text, inner, 2)):
            _ptext(pm, (MARGIN + 40, banner_top + 88 + i * 36), line, font=f_banner_text, fill=(*DARK, 220))

        # Footer
        fw = get_text_length(draw, data.footer, f_footer)
        _ptext(pm, (int((W - fw) // 2), H - 70), data.footer, font=f_footer, fill=(255, 255, 255, 120))

    out = io.BytesIO()
    img.convert('RGB').save(out, format='PNG', optimize=True)
    return out.getvalue()
