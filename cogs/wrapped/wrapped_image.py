"""Pillow renderer for the Wrapped card ("Rising flame", landscape). Pure and blocking: call it
through asyncio.to_thread.

The same layout serves the personal card and the server card; every string arrives
pre-formatted and localised, this module only lays it out.
"""
import io
from dataclasses import dataclass, field

import emoji
from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter, ImageFont
from pilmoji import Pilmoji

from cogs.quotes.quote_image import DISCORD_EMOJI_REGEX, get_text_length

# Sized for Discord's desktop image preview (about 550×350) at 3x for high-DPI screens.
W, H = 1650, 1050
PAD_X, PAD_TOP, PAD_BOTTOM = 72, 56, 48
COL_GAP = 56
LEFT_W = round((W - 2 * PAD_X - COL_GAP) * 1.08 / 2.08)
RIGHT_X = PAD_X + LEFT_W + COL_GAP
RIGHT_W = W - PAD_X - RIGHT_X

INK = (18, 11, 9)
CREAM = (255, 244, 214)
MUTED = (255, 244, 214, 178)
RULE = (255, 242, 194)
YELLOW = (255, 210, 63)
PALE = (255, 243, 176)
LINE = (255, 227, 107)
ORANGE = (255, 138, 26)
RED = (216, 38, 28)
BLUE = (61, 139, 255)
SKY = (142, 197, 255)
ICE = (217, 236, 255)


# ------------------------------------------------------------------ data

class Fonts:
    """Variable fonts: Unbounded (display), Space Grotesk (body), Archivo (name, expanded)."""

    def __init__(self, display: str, body: str, name: str):
        self.paths = {'display': display, 'body': body, 'name': name}
        self._cache: dict[tuple, ImageFont.FreeTypeFont] = {}

    def get(self, role: str, size: int, weight: int = 700, width: int | None = None) -> ImageFont.FreeTypeFont:
        key = (role, size, weight, width)
        if key not in self._cache:
            font = ImageFont.truetype(self.paths[role], size)
            try:
                values = []
                for axis in font.get_variation_axes():
                    name = axis['name'].decode() if isinstance(axis['name'], bytes) else axis['name']
                    wanted = {'Weight': weight, 'Width': width}.get(name)
                    if wanted is None:
                        wanted = axis['default']
                    values.append(max(axis['minimum'], min(axis['maximum'], wanted)))
                font.set_variation_by_axes(values)
            except OSError:
                pass  # a static font: use it as is
            self._cache[key] = font
        return self._cache[key]


@dataclass
class Stat:
    label: str
    value: str


@dataclass
class TopMessage:
    label: str
    text: str
    meta: str
    count: str
    count_label: str
    emoji: str


Color = tuple[int, ...]
Segments = list[tuple[str, Color]]


@dataclass
class CardData:
    fonts: Fonts
    avatar: bytes | None
    initial: str
    name: str                          # "Coda,"
    subtitle: str                      # "you burned through"
    hero: str                          # "12,345"
    rank: list[tuple[str, bool]]       # sentence parts; True = drawn as a glass pill
    stats: list[Stat]                  # 3-column grid, up to 9
    badge_title: str
    badge_text: str
    year_label: str
    year_note: Segments
    month_labels: list[str]
    monthly: list[int]
    peak_value: str
    peak_unit: str
    day_label: str
    day_note: Segments
    hours: list[int]
    avg_hour: float | None
    top_message: TopMessage | None
    footer: tuple[str, str]
    watermark: tuple[str, str]
    day_ticks: list[str] = field(default_factory=lambda: ['00', '06', '12', '18', '23'])
    grain: float = 0.5
    watermark_alpha: float = 0.14


# ------------------------------------------------------------------ small helpers

def _rgba(color: Color, alpha: float | None = None) -> tuple[int, int, int, int]:
    if alpha is None:
        return color if len(color) == 4 else (*color, 255)
    return (*color[:3], round(255 * alpha))


def _strip(stops: list[tuple[float, Color]], length: int = 256) -> list[tuple[int, int, int, int]]:
    """Colours of a multi-stop gradient sampled at `length` points."""
    stops = [(p, _rgba(c)) for p, c in stops]
    out = []
    for i in range(length):
        t = i / (length - 1)
        for (p0, c0), (p1, c1) in zip(stops, stops[1:]):
            if t <= p1:
                k = 0 if p1 == p0 else (t - p0) / (p1 - p0)
                out.append(tuple(round(a + (b - a) * k) for a, b in zip(c0, c1)))
                break
        else:
            out.append(stops[-1][1])
    return out


def _vertical_gradient(w: int, h: int, stops) -> Image.Image:
    """Top-to-bottom gradient (stop 0 at the top)."""
    strip = Image.new('RGBA', (1, 256))
    strip.putdata(_strip(stops))
    return strip.resize((max(1, w), max(1, h)), Image.Resampling.BILINEAR)


def _diagonal_gradient(size: int, stops, angle: float) -> Image.Image:
    diag = int(size * 1.5)
    strip = Image.new('RGBA', (256, 1))
    strip.putdata(_strip(stops))
    grad = strip.resize((diag, diag), Image.Resampling.BILINEAR).rotate(angle, resample=Image.Resampling.BICUBIC)
    off = (diag - size) // 2
    return grad.crop((off, off, off + size, off + size))


def _radial_blob(draw: ImageDraw.ImageDraw, cx: float, cy: float, rx: float, ry: float, stops, steps: int = 28):
    """Concentric ellipses from the edge inwards; blurred afterwards they read as a radial gradient."""
    colors = _strip(stops, steps + 1)
    for i in range(steps, 0, -1):
        f = i / steps
        draw.ellipse((cx - rx * f, cy - ry * f, cx + rx * f, cy + ry * f), fill=colors[i])


def _is_emoji_only(text: str) -> bool:
    rest = ''.join(c for c in DISCORD_EMOJI_REGEX.sub('', text) if not emoji.is_emoji(c) and c not in '‍️')
    return bool(text.strip()) and not rest.strip()


def _ptext(pm: Pilmoji, xy, text: str, font, fill):
    # pilmoji places emoji relative to the surrounding glyph box; on an emoji-only line that box
    # is empty and the emoji land ~0.7em too low, so pull them back up.
    dy = -round(font.size * 0.7) if _is_emoji_only(text) else -round(font.size * 0.1)
    pm.text((int(xy[0]), int(xy[1])), text, font=font, fill=fill, emoji_position_offset=(0, dy))


def _width(draw: ImageDraw.ImageDraw, text: str, font, tracking: float = 0) -> float:
    if not tracking:
        return get_text_length(draw, text, font)
    return sum(font.getlength(c) + tracking for c in text) - tracking


def _tracked(draw: ImageDraw.ImageDraw, xy, text: str, font, fill, tracking: float = 0, **kwargs):
    x, y = xy
    if not tracking:
        draw.text((x, y), text, font=font, fill=fill, **kwargs)
        return
    for c in text:
        draw.text((x, y), c, font=font, fill=fill, **kwargs)
        x += font.getlength(c) + tracking


def _ellipsize(draw, text: str, font, max_width: float, tracking: float = 0) -> str:
    if _width(draw, text, font, tracking) <= max_width:
        return text
    while text and _width(draw, text + '…', font, tracking) > max_width:
        text = text[:-1]
    return text.rstrip() + '…'


def _wrap(draw, text: str, font, max_width: float, max_lines: int) -> list[str]:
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
    return [_ellipsize(draw, line, font, max_width) for line in lines]


def _fit(draw, text: str, fonts: Fonts, role: str, weight: int, size: int, max_width: float,
         min_size: int, tracking_em: float = 0, width: int | None = None):
    while size > min_size:
        font = fonts.get(role, size, weight, width)
        if _width(draw, text, font, tracking_em * size) <= max_width:
            return font
        size -= 2
    return fonts.get(role, min_size, weight, width)


def _glow_text(img: Image.Image, xy, text: str, font, fill: Color, glows: list[tuple[int, Color, float]],
               tracking: float = 0):
    """Text with soft glows behind it. glows: (blur radius, colour, opacity)."""
    draw = ImageDraw.Draw(img)
    tw = int(_width(draw, text, font, tracking)) + 8
    ascent, descent = font.getmetrics()
    pad = max((g[0] for g in glows), default=0) * 3
    box_w, box_h = tw + 2 * pad, ascent + descent + 2 * pad
    mask = Image.new('L', (box_w, box_h), 0)
    _tracked(ImageDraw.Draw(mask), (pad, pad), text, font, 255, tracking)
    origin = (int(xy[0]) - pad, int(xy[1]) - pad)
    for radius, color, opacity in glows:
        layer = Image.new('RGBA', (box_w, box_h), _rgba(color, 0))
        blurred = mask.filter(ImageFilter.GaussianBlur(radius))
        layer.putalpha(blurred.point(lambda v: min(255, int(v * opacity * 1.6))))
        img.alpha_composite(layer, origin)
    solid = Image.new('RGBA', (box_w, box_h), _rgba(fill))
    solid.putalpha(mask)
    img.alpha_composite(solid, origin)


def _glow_layer(img: Image.Image, layer: Image.Image, radius: int, opacity: float):
    """Composite a blurred copy of `layer` (its alpha boosted) under where `layer` will go."""
    glow = layer.filter(ImageFilter.GaussianBlur(radius))
    glow.putalpha(glow.getchannel('A').point(lambda v: min(255, int(v * opacity * 2))))
    img.alpha_composite(glow)


# ------------------------------------------------------------------ layers

def _background() -> Image.Image:
    img = Image.new('RGBA', (W, H), _rgba(INK))
    s = 4  # blobs are drawn and blurred at quarter resolution, then scaled up
    small = Image.new('RGBA', (W // s, H // s), (0, 0, 0, 0))

    fire = Image.new('RGBA', small.size, (0, 0, 0, 0))
    _radial_blob(ImageDraw.Draw(fire), 240 / s, 1043 / s, 720 / s, 520 / s, [
        (0.0, PALE), (0.16, YELLOW), (0.38, ORANGE), (0.6, RED), (0.8, (120, 10, 30, 0)), (1.0, (120, 10, 30, 0))])
    small.alpha_composite(fire.filter(ImageFilter.GaussianBlur(64 / s)))

    tongue = Image.new('RGBA', (240 // s, 560 // s), (0, 0, 0, 0))
    grad = _vertical_gradient(tongue.width, tongue.height, [
        (0.0, (216, 38, 28, 0)), (0.45, (216, 38, 28, 140)), (1.0, ORANGE)])
    mask = Image.new('L', tongue.size, 0)
    ImageDraw.Draw(mask).ellipse((0, 0, tongue.width - 1, tongue.height - 1), fill=255)
    tongue.paste(grad, (0, 0), mask)
    tongue = tongue.rotate(-16, expand=True, resample=Image.Resampling.BICUBIC)
    tongue_layer = Image.new('RGBA', small.size, (0, 0, 0, 0))
    tongue_layer.alpha_composite(tongue, (int(380 / s), int(450 / s)))
    small.alpha_composite(tongue_layer.filter(ImageFilter.GaussianBlur(46 / s)))

    cloud = Image.new('RGBA', small.size, (0, 0, 0, 0))
    _radial_blob(ImageDraw.Draw(cloud), 1322 / s, 104 / s, 588 / s, 384 / s, [
        (0.0, _rgba(ICE, 0.8)), (0.2, _rgba(SKY, 0.8)), (0.44, _rgba(BLUE, 0.8)), (0.72, (30, 50, 140, 0)),
        (1.0, (30, 50, 140, 0))])
    small.alpha_composite(cloud.filter(ImageFilter.GaussianBlur(74 / s)))

    ember = Image.new('RGBA', small.size, (0, 0, 0, 0))
    ImageDraw.Draw(ember).ellipse((870 / s, 870 / s, 1390 / s, 1170 / s), fill=_rgba((255, 122, 26), 0.45))
    small.alpha_composite(ember.filter(ImageFilter.GaussianBlur(80 / s)))

    img.alpha_composite(small.resize((W, H), Image.Resampling.BICUBIC))
    return img


def _watermark(img: Image.Image, data: CardData):
    """Two lines of huge outlined text, right-aligned, bleeding off the bottom-right corner."""
    layer = Image.new('RGBA', (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    color = _rgba(RULE, data.watermark_alpha)
    bottom = H + 40
    for text, size in reversed(list(zip(data.watermark, (96, 160)))):
        font = _fit(draw, text, data.fonts, 'display', 900, size, W - 60, 40, tracking_em=-6 / 160)
        tracking = -6 * font.size / 160
        width = _width(draw, text, font, tracking)
        top = bottom - font.size * 0.88
        _tracked(draw, (W + 24 - width, top - font.size * 0.12), text, font, (0, 0, 0, 0), tracking,
                 stroke_width=2, stroke_fill=color)
        bottom = top
    img.alpha_composite(layer)


def _grain(img: Image.Image, amount: float) -> Image.Image:
    if amount <= 0:
        return img
    noise = Image.effect_noise((W, H), 48).convert('RGB')
    base = img.convert('RGB')
    grained = Image.blend(base, ImageChops.overlay(base, noise), min(1.0, amount))
    return grained.convert('RGBA')


def _avatar(img: Image.Image, data: CardData, x: int, y: int, size: int = 146, ring: int = 6):
    glow = Image.new('RGBA', (size + 160, size + 160), (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse((80, 80, 80 + size, 80 + size), fill=_rgba((255, 150, 30), 0.6))
    img.alpha_composite(glow.filter(ImageFilter.GaussianBlur(26)), (x - 80, y - 80))

    circle = Image.new('L', (size, size), 0)
    ImageDraw.Draw(circle).ellipse((0, 0, size - 1, size - 1), fill=255)
    ring_img = _diagonal_gradient(size, [(0.0, PALE), (0.3, YELLOW), (0.65, ORANGE), (1.0, RED)], -50)
    ring_img.putalpha(circle)
    img.alpha_composite(ring_img, (x, y))

    inner = size - 2 * ring
    inner_mask = Image.new('L', (inner, inner), 0)
    ImageDraw.Draw(inner_mask).ellipse((0, 0, inner - 1, inner - 1), fill=255)
    try:
        face = Image.open(io.BytesIO(data.avatar)).convert('RGBA').resize((inner, inner), Image.Resampling.LANCZOS)
    except Exception:
        face = Image.new('RGBA', (inner, inner), _rgba((27, 47, 128)))
        _radial_blob(ImageDraw.Draw(face), inner * 0.35, inner * 0.3, inner * 1.1, inner * 1.1,
                     [(0.0, ICE), (0.55, BLUE), (1.0, (27, 47, 128))])
        face = face.filter(ImageFilter.GaussianBlur(4))
        ImageDraw.Draw(face).text((inner / 2, inner / 2), (data.initial or '?')[:1].upper(),
                                  font=data.fonts.get('display', inner // 2, 900), fill=_rgba(CREAM), anchor='mm')
    face.putalpha(inner_mask)
    img.alpha_composite(face, (x + ring, y + ring))


def _pill(img: Image.Image, box):
    layer = Image.new('RGBA', img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    radius = (box[3] - box[1]) // 2
    d.rounded_rectangle(box, radius=radius, fill=(255, 255, 255, 31), outline=(255, 255, 255, 115), width=2)
    d.line((box[0] + radius, box[1] + 3, box[2] - radius, box[1] + 3), fill=(255, 255, 255, 150), width=1)
    img.alpha_composite(layer)


def _frosted(img: Image.Image, box, radius: int = 28):
    x0, y0, x1, y1 = box
    region = img.crop(box).filter(ImageFilter.GaussianBlur(14))
    region = ImageEnhance.Color(region).enhance(1.5)
    region.alpha_composite(_vertical_gradient(x1 - x0, y1 - y0, [(0.0, (255, 255, 255, 31)), (1.0, (255, 255, 255, 8))]))
    mask = Image.new('L', region.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, region.width - 1, region.height - 1), radius=radius, fill=255)
    img.paste(region, (x0, y0), mask)
    layer = Image.new('RGBA', img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    d.rounded_rectangle(box, radius=radius, outline=_rgba(RULE, 0.35), width=2)
    d.line((x0 + radius, y0 + 2, x1 - radius, y0 + 2), fill=(255, 255, 255, 100), width=1)
    img.alpha_composite(layer)


def _segments(pm: Pilmoji, draw, right_x: float, y: int, segments: Segments, font):
    """Right-aligned run of differently coloured text."""
    x = right_x - sum(_width(draw, text, font) for text, _ in segments)
    for text, color in segments:
        _ptext(pm, (x, y), text, font, _rgba(color))
        x += _width(draw, text, font)


# ------------------------------------------------------------------ charts

def _smooth(points: list[tuple[float, float]], steps: int = 16) -> list[tuple[float, float]]:
    """Catmull-Rom spline through the points, sampled into a polyline."""
    out = [points[0]]
    for i in range(len(points) - 1):
        p0 = points[i - 1] if i > 0 else points[i]
        p1, p2 = points[i], points[i + 1]
        p3 = points[i + 2] if i + 2 < len(points) else p2
        c1 = (p1[0] + (p2[0] - p0[0]) / 6, p1[1] + (p2[1] - p0[1]) / 6)
        c2 = (p2[0] - (p3[0] - p1[0]) / 6, p2[1] - (p3[1] - p1[1]) / 6)
        for k in range(1, steps + 1):
            t = k / steps
            mt = 1 - t
            out.append((
                mt ** 3 * p1[0] + 3 * mt * mt * t * c1[0] + 3 * mt * t * t * c2[0] + t ** 3 * p2[0],
                mt ** 3 * p1[1] + 3 * mt * mt * t * c1[1] + 3 * mt * t * t * c2[1] + t ** 3 * p2[1],
            ))
    return out


def _year_chart(img: Image.Image, data: CardData, x: int, y: int, w: int, h: int):
    draw = ImageDraw.Draw(img)
    values = list(data.monthly) if any(data.monthly) else [0] * 12
    top = max(values) or 1
    points = [(x + i * w / 11, y + h - 10 - v / top * (h - 30)) for i, v in enumerate(values)]
    curve = _smooth(points)

    area_mask = Image.new('L', img.size, 0)
    ImageDraw.Draw(area_mask).polygon(curve + [(x + w, y + h), (x, y + h)], fill=255)
    fill = Image.new('RGBA', img.size, (0, 0, 0, 0))
    fill.paste(_vertical_gradient(w + 1, h, [(0.0, _rgba(YELLOW, 0.6)), (0.6, _rgba((255, 122, 26), 0.25)),
                                             (1.0, _rgba(RED, 0))]), (x, y))
    area = Image.new('RGBA', img.size, (0, 0, 0, 0))
    area.paste(fill, (0, 0), area_mask)
    img.alpha_composite(area)

    line = Image.new('RGBA', img.size, (0, 0, 0, 0))
    ImageDraw.Draw(line).line(curve, fill=_rgba(LINE), width=4, joint='curve')
    _glow_layer(img, line, 8, 0.9)
    img.alpha_composite(line)

    peak = values.index(top)
    px, py = points[peak]
    dot = Image.new('RGBA', img.size, (0, 0, 0, 0))
    ImageDraw.Draw(dot).ellipse((px - 9, py - 9, px + 9, py + 9), fill=_rgba(PALE))
    _glow_layer(img, dot, 10, 1.0)
    img.alpha_composite(dot)

    value_font = data.fonts.get('display', 24, 700)
    unit_font = data.fonts.get('body', 16, 700)
    unit = data.peak_unit.upper()
    value_w = _width(draw, data.peak_value, value_font)
    label_w = value_w + 10 + _width(draw, unit, unit_font, 2)
    lx = px + 20 if px + 20 + label_w <= x + w else px - 20 - label_w
    ly = max(y - 4, py - 16)
    _glow_text(img, (lx, ly), data.peak_value, value_font, PALE, [(16, (255, 190, 40), 0.85)])
    _tracked(ImageDraw.Draw(img), (lx + value_w + 10, ly + 8), unit, unit_font, _rgba(CREAM), 2)

    label_font = data.fonts.get('body', 16, 700)
    col = w / 12
    for i, label in enumerate(data.month_labels):
        lw = _width(draw, label, label_font)
        draw.text((x + i * col + (col - lw) / 2, y + h + 8), label, font=label_font,
                  fill=_rgba(YELLOW) if i == peak else MUTED)


def _day_chart(img: Image.Image, data: CardData, x: int, y: int, w: int, h: int):
    draw = ImageDraw.Draw(img)
    gap = 5
    bar_w = (w - gap * 23) / 24
    top = max(data.hours) or 1
    peak = data.hours.index(top)
    bars = Image.new('RGBA', img.size, (0, 0, 0, 0))
    peak_layer = Image.new('RGBA', img.size, (0, 0, 0, 0))
    for i, v in enumerate(data.hours):
        bh = round(v / top * h)
        if bh < 4:
            continue
        x0 = round(x + i * (bar_w + gap))
        x1 = round(x0 + bar_w)
        box = (x0, y + h - bh, x1, y + h)
        if i == peak:
            ImageDraw.Draw(peak_layer).rounded_rectangle(box, radius=6, fill=_rgba(PALE),
                                                         corners=(True, True, False, False))
            continue
        grad = _vertical_gradient(x1 - x0, bh, [(0.0, YELLOW), (0.5, ORANGE), (1.0, RED)])
        mask = Image.new('L', grad.size, 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, grad.width - 1, grad.height - 1),
                                               radius=min(6, (bh - 1) // 2), fill=255,
                                               corners=(True, True, False, False))
        bars.paste(grad, (x0, y + h - bh), mask)
    img.alpha_composite(bars)
    _glow_layer(img, peak_layer, 22, 0.9)
    img.alpha_composite(peak_layer)
    draw.line((x, y + h, x + w, y + h), fill=_rgba(RULE, 0.6), width=2)

    if data.avg_hour is not None:
        ax = round(x + data.avg_hour / 24 * w)
        for sy in range(y - 8, y + h, 14):
            draw.line((ax, sy, ax, min(sy + 8, y + h)), fill=_rgba(SKY), width=3)

    tick_font = data.fonts.get('body', 15, 700)
    for i, tick in enumerate(data.day_ticks):
        tw = _width(draw, tick, tick_font)
        draw.text((x + (w - tw) * i / (len(data.day_ticks) - 1), y + h + 8), tick, font=tick_font, fill=MUTED)


def _top_message_card(img: Image.Image, data: CardData, box):
    msg = data.top_message
    x0, y0, x1, y1 = box
    _frosted(img, box)
    draw = ImageDraw.Draw(img)
    fonts = data.fonts

    side_w = 170
    cx = x1 - 26 - side_w / 2
    count_font = _fit(draw, msg.count, fonts, 'display', 900, 72, side_w, 40)
    cw = _width(draw, msg.count, count_font)
    _glow_text(img, (cx - cw / 2, y0 + 18), msg.count, count_font, PALE, [(24, (255, 190, 40), 0.85)])
    label_font = fonts.get('body', 15, 700)
    count_label = msg.count_label.upper()
    _tracked(draw, (cx - _width(draw, count_label, label_font, 3) / 2, y0 + 106), count_label, label_font,
             _rgba(CREAM), 3)

    text_w = x1 - x0 - 52 - 26 - side_w
    tx = x0 + 26
    head_font = fonts.get('body', 16, 700)
    _tracked(draw, (tx, y0 + 22), _ellipsize(draw, msg.label.upper(), head_font, text_w, 3), head_font,
             _rgba(YELLOW), 3)
    with Pilmoji(img, draw=draw) as pm:
        if msg.emoji:
            emoji_font = fonts.get('body', 26, 500)
            ew = get_text_length(draw, msg.emoji, emoji_font)
            _ptext(pm, (cx - ew / 2, y0 + 132), msg.emoji, emoji_font, _rgba(CREAM))
        quote_font = fonts.get('body', 27, 500)
        lines = _wrap(draw, msg.text, quote_font, text_w, 2)
        qy = y0 + 52
        for i, line in enumerate(lines):
            text = ('“' if i == 0 else '') + line + ('”' if i == len(lines) - 1 else '')
            _ptext(pm, (tx, qy + i * 35), text, quote_font, _rgba(CREAM))
        meta_font = fonts.get('body', 17, 500)
        _ptext(pm, (tx, qy + len(lines) * 35 + 8), _ellipsize(draw, msg.meta, meta_font, text_w), meta_font, MUTED)


# ------------------------------------------------------------------ the card

def render_card(data: CardData) -> bytes:
    fonts = data.fonts
    img = _background()
    _watermark(img, data)
    img = _grain(img, data.grain)
    draw = ImageDraw.Draw(img)

    # Footer: the server and the edition, on a rule.
    footer_font = fonts.get('body', 22, 700)
    footer_y = H - PAD_BOTTOM - 26
    rule_y = footer_y - 15
    draw.rectangle((PAD_X, rule_y, W - PAD_X, rule_y + 2), fill=_rgba(RULE))
    left, right = (t.upper() for t in data.footer)
    _tracked(draw, (PAD_X, footer_y), _ellipsize(draw, left, footer_font, W / 2, 3), footer_font, _rgba(CREAM), 3)
    _tracked(draw, (W - PAD_X - _width(draw, right, footer_font, 3), footer_y), right, footer_font, _rgba(CREAM), 3)
    main_top, main_bottom = PAD_TOP, rule_y - 26

    # ---- left column
    x = PAD_X
    _avatar(img, data, x, main_top)
    name_x = x + 146 + 30
    name_w = x + LEFT_W - name_x
    name_font = _fit(draw, data.name, fonts, 'name', 900, 88, name_w, 44, width=125)
    sub_font = _fit(draw, data.subtitle, fonts, 'display', 700, 32, name_w, 20)
    hero_y = main_top + 146 + 14
    hero_font = _fit(draw, data.hero, fonts, 'display', 900, 164, LEFT_W, 80, tracking_em=-9 / 164)
    _glow_text(img, (x - 4, hero_y), data.hero, hero_font, PALE,
               [(76, (255, 110, 20), 0.6), (26, (255, 190, 40), 0.85)], tracking=-9 * hero_font.size / 164)
    ry = hero_y + round(hero_font.size * 1.12)

    desc_font = fonts.get('body', 22, 500)
    desc = _wrap(draw, data.badge_text, desc_font, min(LEFT_W, 680), 2)
    desc_y = main_bottom - len(desc) * 29
    badge_font = _fit(draw, data.badge_title, fonts, 'display', 900, 60, LEFT_W, 32, tracking_em=-3 / 60)
    _glow_text(img, (x, desc_y - 14 - badge_font.size), data.badge_title, badge_font, ICE,
               [(30, BLUE, 0.9)], tracking=-3 * badge_font.size / 60)

    rank_size = 28
    while True:
        rank_font = fonts.get('display', rank_size, 700)
        rank_w = sum(_width(draw, text, rank_font) + (28 if is_pill else 0) for text, is_pill in data.rank)
        if rank_w <= LEFT_W or rank_size <= 18:
            break
        rank_size -= 1
    rx = x
    for text, is_pill in data.rank:
        if is_pill:
            _pill(img, (rx, ry - 6, rx + _width(draw, text, rank_font) + 28, ry + 38))
            rx += _width(draw, text, rank_font) + 28
        else:
            rx += _width(draw, text, rank_font)

    # ---- right column: year chart, day chart and the top message, evenly spaced
    rx0, rw = RIGHT_X, RIGHT_W
    year_h, day_h = 31 + 230 + 32, 31 + 150 + 30
    card_h = 176 if data.top_message else 0
    spare = (main_bottom - main_top - year_h - day_h - card_h) / (2 if data.top_message else 1)
    year_y = main_top
    day_y = round(year_y + year_h + max(24, spare))
    _year_chart(img, data, rx0, year_y + 31, rw, 230)
    _day_chart(img, data, rx0, day_y + 31, rw, 150)
    if data.top_message:
        _top_message_card(img, data, (rx0, main_bottom - card_h, rx0 + rw, main_bottom))

    # Text last, so the glows and glass above never cover it.
    draw = ImageDraw.Draw(img)
    with Pilmoji(img, draw=draw) as pm:
        _ptext(pm, (name_x, main_top + 14), _ellipsize(draw, data.name, name_font, name_w), name_font, _rgba(YELLOW))
        _ptext(pm, (name_x, main_top + 14 + name_font.size + 12), data.subtitle, sub_font, _rgba(CREAM))

        rx = x
        for text, is_pill in data.rank:
            if is_pill:
                _ptext(pm, (rx + 14, ry), text, rank_font, _rgba(SKY))
                rx += _width(draw, text, rank_font) + 28
            else:
                _ptext(pm, (rx, ry), text, rank_font, _rgba(CREAM))
                rx += _width(draw, text, rank_font)

        grid_y = ry + 70
        col_w = (LEFT_W - 2 * 28) / 3
        label_font = fonts.get('body', 16, 700)
        for i, stat in enumerate(data.stats[:9]):
            r, c = divmod(i, 3)
            sx = x + c * (col_w + 28)
            sy = grid_y + r * 77
            _tracked(draw, (sx, sy), _ellipsize(draw, stat.label.upper(), label_font, col_w, 3), label_font,
                     _rgba(YELLOW), 3)
            value_font = _fit(draw, stat.value, fonts, 'display', 700, 32, col_w, 20)
            _ptext(pm, (sx, sy + 24), _ellipsize(draw, stat.value, value_font, col_w), value_font, _rgba(CREAM))

        for i, line in enumerate(desc):
            # A soft dark halo keeps the text readable over the brightest part of the fire.
            _glow_text(img, (x, desc_y + i * 29), line, desc_font, CREAM, [(10, INK, 0.7)])

        head_font = fonts.get('body', 18, 700)
        for label, note, top in ((data.year_label, data.year_note, year_y), (data.day_label, data.day_note, day_y)):
            _tracked(draw, (rx0, top), label.upper(), head_font, _rgba(YELLOW), 3)
            _segments(pm, draw, rx0 + rw, top, note, head_font)

    out = io.BytesIO()
    img.convert('RGB').save(out, format='PNG', optimize=True)
    return out.getvalue()
