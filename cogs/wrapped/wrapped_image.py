"""Pillow renderer for the Wrapped card ("Rising flame", landscape). Pure and blocking: call it
through asyncio.to_thread.

The same layout serves the personal card and the server card; every string arrives
pre-formatted and localised, this module only lays it out.
"""
import io
import unicodedata
from dataclasses import dataclass, field

import emoji
from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageStat
from pilmoji import Pilmoji

from cogs.quotes.quote_image import DISCORD_EMOJI_REGEX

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
EMBER = (255, 122, 26)
NAVY = (11, 15, 31)
DEEP_BLUE = (27, 47, 128)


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
    face: bool = False             # draw a small round picture before the value (the best friend)
    avatar: bytes | None = None    # that picture; None draws the value's initial instead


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
class PodiumEntry:
    name: str
    count: str                         # "21 480"
    unit: str                          # "messages"
    fraction: float                    # count / first place's count, for the bar
    avatar: bytes | None
    initial: str
    color: Color                       # the member's name colour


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
    name_color: Color = YELLOW


@dataclass
class ServerCardData:
    """The server card ("D3"): a podium, a full-width year chart and a three-column bottom row."""
    fonts: Fonts
    icon: bytes | None
    initial: str
    name: str                          # "Phoenix Legacy" (wrapped on two lines if needed)
    mini: list[Stat]                   # stacked next to the name: creation year, member count
    subtitle: str                      # "together, you sent"
    hero: str                          # "184 230"
    hero_after: str                    # "messages this year."
    podium_label: str
    podium_note: str
    podium: list[PodiumEntry]          # up to 3
    stats: list[Stat]                  # 3x3 grid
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
    watermark: tuple[str, str]         # same outlined two lines as the personal card
    day_ticks: list[str] = field(default_factory=lambda: ['00', '06', '12', '18', '23'])
    grain: float = 0.5
    watermark_alpha: float = 0.14


@dataclass(frozen=True)
class YearStyle:
    """Colours of the year chart: fire on the personal card, ice and blue on the server card."""
    line: Color = LINE
    fill: tuple = ((0.0, YELLOW, 0.6), (0.6, EMBER, 0.25), (1.0, RED, 0.0))
    dot: Color = PALE
    label: Color = PALE
    label_glow: Color = (255, 190, 40)
    peak_month: Color = YELLOW


SERVER_YEAR = YearStyle(line=ICE, fill=((0.0, SKY, 0.55), (0.6, BLUE, 0.18), (1.0, DEEP_BLUE, 0.0)),
                        dot=(255, 255, 255), label=ICE, label_glow=BLUE, peak_month=SKY)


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


_NOTDEF: dict[tuple, tuple] = {}
_HAS_GLYPH: dict[tuple, bool] = {}


def _font_key(font) -> tuple:
    return getattr(font, 'path', None), font.size


def _has_glyph(font, ch: str) -> bool:
    key = (*_font_key(font), ch)
    if key not in _HAS_GLYPH:
        fk = _font_key(font)
        if fk not in _NOTDEF:
            mask = font.getmask('\U0010FFFD')  # a private-use code point: never in these fonts
            _NOTDEF[fk] = (mask.size, bytes(mask))
        mask = font.getmask(ch)
        _HAS_GLYPH[key] = (mask.size, bytes(mask)) != _NOTDEF[fk]
    return _HAS_GLYPH[key]


def _keep_for_pilmoji(ch: str) -> bool:
    o = ord(ch)
    return o >= 0x1F000 or 0xE0020 <= o <= 0xE007F or ch in '\u200d\ufe0f\ufe0e\u20e3' or emoji.is_emoji(ch)


def _fix(text: str, font) -> str:
    """Drop the characters this font can't draw, which would otherwise show as empty boxes (fancy
    Discord names, other scripts). A missing character is first tried in its compatibility form
    (𝓐 -> A, ＡＢ -> AB). Emoji are kept: pilmoji draws them."""
    if text.isascii():
        return text
    out = []
    for ch in text:
        if ch.isspace() or _keep_for_pilmoji(ch) or _has_glyph(font, ch):
            out.append(ch)
            continue
        alt = unicodedata.normalize('NFKC', ch)
        if alt != ch and all(c.isspace() or _has_glyph(font, c) for c in alt):
            out.append(alt)
    return ''.join(out)


def _initial(text: str, font) -> str:
    """First letter or digit of a name that the font can draw, for avatar placeholders."""
    return next((c for c in _fix(text or '', font) if c.isalnum()), '?').upper()


def _translucent(fill) -> bool:
    return isinstance(fill, tuple) and len(fill) == 4 and fill[3] < 255


def _is_emoji_only(text: str) -> bool:
    # Whole emoji sequences (keycaps like 6️⃣, flags, skin tones, families), not single characters:
    # the digit of a keycap is not an emoji on its own.
    rest = emoji.replace_emoji(DISCORD_EMOJI_REGEX.sub('', text), replace='')
    return bool(text.strip()) and not rest.replace('\u200d', '').replace('\ufe0f', '').strip()


def _measure(draw: ImageDraw.ImageDraw, text: str, font) -> float:
    """Width of the text as pilmoji draws it: each emoji (a whole sequence: keycap, flag, skin tone,
    family) and each Discord custom emoji is exactly one font size wide; the rest is measured with the
    font. Multiline text: the widest line."""
    widest = 0.0
    for line in text.split('\n'):
        count = len(DISCORD_EMOJI_REGEX.findall(line))
        rest = DISCORD_EMOJI_REGEX.sub('', line)
        count += emoji.emoji_count(rest)
        rest = emoji.replace_emoji(rest, replace='')
        widest = max(widest, draw.textlength(rest, font=font) + count * round(font.size))
    return widest


def _ptext(pm: Pilmoji, xy, text: str, font, fill):
    text = _fix(text, font)
    # pilmoji places emoji relative to the surrounding glyph box; on an emoji-only line that box is
    # empty and the emoji land too low. Measured: 0.86 em up centres them on the capitals of text drawn
    # at the same y, so an emoji stat lines up with the text stats next to it.
    dy = -round(font.size * 0.86) if _is_emoji_only(text) else -round(font.size * 0.1)
    if _translucent(fill):
        # ImageDraw writes RGBA pixels as they are instead of blending them: draw opaque on a layer,
        # then fade the layer in.
        layer = Image.new('RGBA', pm.image.size, (0, 0, 0, 0))
        with Pilmoji(layer) as lpm:
            lpm.text((int(xy[0]), int(xy[1])), text, font=font, fill=(*fill[:3], 255), emoji_position_offset=(0, dy))
        layer.putalpha(layer.getchannel('A').point(lambda v: v * fill[3] // 255))
        pm.image.alpha_composite(layer)
        return
    pm.text((int(xy[0]), int(xy[1])), text, font=font, fill=fill, emoji_position_offset=(0, dy))


def _width(draw: ImageDraw.ImageDraw, text: str, font, tracking: float = 0) -> float:
    text = _fix(text, font)
    if not tracking:
        return _measure(draw, text, font)
    return sum(font.getlength(c) + tracking for c in text) - tracking


def _tracked(draw: ImageDraw.ImageDraw, xy, text: str, font, fill, tracking: float = 0, **kwargs):
    text = _fix(text, font)
    target = getattr(draw, '_image', None)
    if _translucent(fill) and 'stroke_width' not in kwargs and target is not None and target.mode == 'RGBA':
        layer = Image.new('RGBA', target.size, (0, 0, 0, 0))
        _tracked(ImageDraw.Draw(layer), xy, text, font, (*fill[:3], 255), tracking, **kwargs)
        layer.putalpha(layer.getchannel('A').point(lambda v: v * fill[3] // 255))
        target.alpha_composite(layer)
        return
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
    # Split on plain spaces only, so a no-break space ("22 h", "40 %") keeps its words together.
    for word in text.replace('\n', ' ').split(' '):
        if not word:
            continue
        candidate = f'{current} {word}'.strip()
        if _width(draw, candidate, font) <= max_width or not current:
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


def _watermark(img: Image.Image, data):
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


def _avatar(img: Image.Image, data: CardData, x: int, y: int, size: int = 146):
    """The round avatar, no frame: just a warm glow behind it."""
    glow = Image.new('RGBA', (size + 160, size + 160), (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse((80, 80, 80 + size, 80 + size), fill=_rgba((255, 150, 30), 0.75))
    img.alpha_composite(glow.filter(ImageFilter.GaussianBlur(28)), (x - 80, y - 80))

    inner = size
    inner_mask = Image.new('L', (inner, inner), 0)
    ImageDraw.Draw(inner_mask).ellipse((0, 0, inner - 1, inner - 1), fill=255)
    try:
        face = _open_picture(data.avatar).resize((inner, inner), Image.Resampling.LANCZOS)
    except Exception:
        face = Image.new('RGBA', (inner, inner), _rgba((27, 47, 128)))
        _radial_blob(ImageDraw.Draw(face), inner * 0.35, inner * 0.3, inner * 1.1, inner * 1.1,
                     [(0.0, ICE), (0.55, BLUE), (1.0, (27, 47, 128))])
        face = face.filter(ImageFilter.GaussianBlur(4))
        font = data.fonts.get('display', inner // 2, 900)
        ImageDraw.Draw(face).text((inner / 2, inner / 2), _initial(data.initial, font), font=font, fill=_rgba(CREAM),
                                  anchor='mm')
    _round_off(face, inner_mask)
    img.alpha_composite(face, (x, y))


def _open_picture(data: bytes) -> Image.Image:
    """Avatar or icon bytes as RGBA. For an animated GIF/WebP, the most detailed frame: the first
    frame of an animated avatar is often blank or still fading in."""
    im = Image.open(io.BytesIO(data))
    if not getattr(im, 'is_animated', False):
        return im.convert('RGBA')
    best, best_score = None, -1.0
    for i in range(0, im.n_frames, max(1, im.n_frames // 24)):  # sample up to ~24 frames
        im.seek(i)
        frame = im.convert('RGBA')
        flat = Image.new('RGBA', frame.size, _rgba(INK))
        flat.alpha_composite(frame)
        detail = ImageStat.Stat(flat.convert('L')).stddev[0]
        coverage = ImageStat.Stat(frame.getchannel('A')).mean[0] / 255
        score = detail * (0.5 + coverage)
        if score > best_score:
            best, best_score = frame, score
    return best


def _round_off(face: Image.Image, mask: Image.Image) -> Image.Image:
    """Cut the picture to the mask, keeping its own transparency (a transparent avatar stays
    see-through instead of turning black)."""
    face.putalpha(ImageChops.multiply(face.getchannel('A'), mask))
    return face


def _pill(img: Image.Image, box):
    layer = Image.new('RGBA', img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    radius = (box[3] - box[1]) // 2
    d.rounded_rectangle(box, radius=radius, fill=(255, 255, 255, 31), outline=(255, 255, 255, 115), width=2)
    img.alpha_composite(layer)


def _frosted(img: Image.Image, box, radius: int = 28, outline: Color = (*RULE, 89)):
    x0, y0, x1, y1 = box
    region = img.crop(box).filter(ImageFilter.GaussianBlur(14))
    region = ImageEnhance.Color(region).enhance(1.5)
    region.alpha_composite(_vertical_gradient(x1 - x0, y1 - y0, [(0.0, (255, 255, 255, 31)), (1.0, (255, 255, 255, 8))]))
    mask = Image.new('L', region.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, region.width - 1, region.height - 1), radius=radius, fill=255)
    img.paste(region, (x0, y0), mask)
    layer = Image.new('RGBA', img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    d.rounded_rectangle(box, radius=radius, outline=_rgba(outline), width=2)
    img.alpha_composite(layer)


def _segments(pm: Pilmoji, draw, right_x: float, y: int, segments: Segments, font):
    """Right-aligned run of differently coloured text."""
    x = right_x - sum(_width(draw, text, font) for text, _ in segments)
    for text, color in segments:
        _ptext(pm, (x, y), text, font, _rgba(color))
        x += _width(draw, text, font)


# ------------------------------------------------------------------ charts

def _smooth(points: list[tuple[float, float]], steps: int = 16) -> list[tuple[float, float]]:
    """Monotone cubic curve through the points (Fritsch-Butland), sampled into a polyline.

    Unlike a Catmull-Rom spline it never overshoots: between two months the curve stays between
    their two values, so it can't dip below zero, and every local peak sits exactly on its point."""
    n = len(points)
    if n < 2:
        return list(points)
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    h = [xs[i + 1] - xs[i] for i in range(n - 1)]
    d = [(ys[i + 1] - ys[i]) / h[i] if h[i] else 0.0 for i in range(n - 1)]
    m = [0.0] * n
    m[0], m[-1] = d[0], d[-1]
    for i in range(1, n - 1):
        a, b = d[i - 1], d[i]
        if a * b <= 0:
            m[i] = 0.0  # a turning point (or a flat stretch): horizontal tangent, no overshoot
        else:
            m[i] = 3 * (h[i - 1] + h[i]) / ((2 * h[i] + h[i - 1]) / a + (h[i] + 2 * h[i - 1]) / b)
    # Keep the end tangents from pushing past the neighbouring point.
    for i, j in ((0, 0), (n - 1, n - 2)):
        if d[j] == 0 or m[i] * d[j] < 0:
            m[i] = 0.0
        elif abs(m[i]) > 3 * abs(d[j]):
            m[i] = 3 * d[j]

    out = [points[0]]
    for i in range(n - 1):
        for k in range(1, steps + 1):
            t = k / steps
            t2, t3 = t * t, t * t * t
            out.append((
                xs[i] + h[i] * t,
                (2 * t3 - 3 * t2 + 1) * ys[i] + (t3 - 2 * t2 + t) * h[i] * m[i]
                + (-2 * t3 + 3 * t2) * ys[i + 1] + (t3 - t2) * h[i] * m[i + 1],
            ))
    return out


def _year_chart(img: Image.Image, data, x: int, y: int, w: int, h: int, style: YearStyle = YearStyle()):
    draw = ImageDraw.Draw(img)
    values = list(data.monthly) if any(data.monthly) else [0] * 12
    top = max(values) or 1
    col = w / 12
    # Each month's point sits right above its label, in the middle of its twelfth of the width; the
    # curve then runs flat out to both edges.
    points = [(x + (i + 0.5) * col, y + h - 10 - v / top * (h - 30)) for i, v in enumerate(values)]
    curve = [(x, points[0][1]), *_smooth(points), (x + w, points[-1][1])]

    area_mask = Image.new('L', img.size, 0)
    ImageDraw.Draw(area_mask).polygon(curve + [(x + w, y + h), (x, y + h)], fill=255)
    fill = Image.new('RGBA', img.size, (0, 0, 0, 0))
    fill.paste(_vertical_gradient(w + 1, h, [(pos, _rgba(c, a)) for pos, c, a in style.fill]), (x, y))
    area = Image.new('RGBA', img.size, (0, 0, 0, 0))
    area.paste(fill, (0, 0), area_mask)
    img.alpha_composite(area)

    line = Image.new('RGBA', img.size, (0, 0, 0, 0))
    ImageDraw.Draw(line).line(curve, fill=_rgba(style.line), width=4, joint='curve')
    glow = Image.new('RGBA', img.size, (0, 0, 0, 0))
    ImageDraw.Draw(glow).line(curve, fill=_rgba(style.label_glow), width=6, joint='curve')
    _glow_layer(img, glow, 8, 0.9)
    img.alpha_composite(line)

    peak = values.index(top)
    px, py = points[peak]
    dot = Image.new('RGBA', img.size, (0, 0, 0, 0))
    ImageDraw.Draw(dot).ellipse((px - 9, py - 9, px + 9, py + 9), fill=_rgba(style.dot))
    dot_glow = Image.new('RGBA', img.size, (0, 0, 0, 0))
    ImageDraw.Draw(dot_glow).ellipse((px - 10, py - 10, px + 10, py + 10), fill=_rgba(style.peak_month))
    _glow_layer(img, dot_glow, 10, 1.0)
    img.alpha_composite(dot)

    value_font = data.fonts.get('display', 24, 700)
    unit_font = data.fonts.get('body', 16, 700)
    unit = data.peak_unit.upper()
    value_w = _width(draw, data.peak_value, value_font)
    label_w = value_w + 10 + _width(draw, unit, unit_font, 2)
    lx = px + 20 if px + 20 + label_w <= x + w else px - 20 - label_w
    ly = max(y - 4, py - 16)
    _glow_text(img, (lx, ly), data.peak_value, value_font, style.label, [(16, style.label_glow, 0.9)])
    _tracked(ImageDraw.Draw(img), (lx + value_w + 10, ly + 8), unit, unit_font, _rgba(CREAM), 2)

    label_font = data.fonts.get('body', 16, 700)
    for i, label in enumerate(data.month_labels):
        lw = _width(draw, label, label_font)
        _tracked(draw, (x + i * col + (col - lw) / 2, y + h + 8), label, label_font,
                 _rgba(style.peak_month) if i == peak else MUTED)


def _day_chart(img: Image.Image, data, x: int, y: int, w: int, h: int, gap: int = 5, radius: int = 6,
               tick_size: int = 15):
    draw = ImageDraw.Draw(img)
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
            ImageDraw.Draw(peak_layer).rounded_rectangle(box, radius=radius, fill=_rgba(PALE),
                                                         corners=(True, True, False, False))
            continue
        grad = _vertical_gradient(x1 - x0, bh, [(0.0, YELLOW), (0.5, ORANGE), (1.0, RED)])
        mask = Image.new('L', grad.size, 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, grad.width - 1, grad.height - 1),
                                               radius=min(radius, (bh - 1) // 2), fill=255,
                                               corners=(True, True, False, False))
        bars.paste(grad, (x0, y + h - bh), mask)
    img.alpha_composite(bars)
    _glow_layer(img, peak_layer, 22, 0.9)
    img.alpha_composite(peak_layer)
    base = Image.new('RGBA', img.size, (0, 0, 0, 0))
    ImageDraw.Draw(base).line((x, y + h, x + w, y + h), fill=_rgba(RULE, 0.6), width=2)
    img.alpha_composite(base)

    slot = bar_w + gap
    # Bar h covers h:00 to h:59, its centre is h:30: a time t sits at x + t * slot - gap / 2.
    if data.avg_hour is not None:
        ax = round(min(x + w, max(x, x + data.avg_hour * slot - gap / 2)))
        for sy in range(y - 8, y + h, 14):
            draw.line((ax, sy, ax, min(sy + 8, y + h)), fill=_rgba(SKY), width=3)

    tick_font = data.fonts.get('body', tick_size, 700)
    for tick in data.day_ticks:
        tw = _width(draw, tick, tick_font)
        centre = x + int(tick) * slot + bar_w / 2  # under the middle of that hour's bar
        _tracked(draw, (min(x + w - tw, max(x, centre - tw / 2)), y + h + 8), tick, tick_font, MUTED)


@dataclass(frozen=True)
class MessageCardStyle:
    pad: int = 26
    side_w: int = 170
    head: int = 16
    quote: int = 23
    meta: int = 17
    count: int = 72
    count_label: int = 15
    emoji: int = 26
    radius: int = 28
    outline: Color = (*RULE, 89)
    min_h: int = 176          # the panel never gets shorter than this (room for the count column)


SERVER_MESSAGE = MessageCardStyle(pad=24, side_w=150, head=14, quote=20, meta=16, count=60, count_label=14, emoji=22,
                                  outline=(*RULE, 97), min_h=166)


def _count_column(draw, msg: TopMessage, fonts: Fonts, st: MessageCardStyle):
    """The reaction count column: only as wide as its content (up to side_w), leaving the rest to the quote."""
    label_font = fonts.get('body', st.count_label, 700)
    count_label = msg.count_label.upper()
    count_font = _fit(draw, msg.count, fonts, 'display', 900, st.count, st.side_w, 36)
    side_w = min(st.side_w, max(_width(draw, msg.count, count_font), _width(draw, count_label, label_font, 3),
                                _measure(draw, msg.emoji, fonts.get('body', st.emoji, 500)) if msg.emoji else 0))
    return side_w, count_font, label_font, count_label


def _message_layout(draw, msg: TopMessage, fonts: Fonts, width: float, st: MessageCardStyle,
                    max_h: float) -> tuple[list[str], int]:
    """The quote's lines and the panel's height: the panel grows with the message, up to max_h (the room
    the card has left), past which the quote is cut with an ellipsis."""
    side_w = _count_column(draw, msg, fonts, st)[0]
    text_w = width - 2 * st.pad - 26 - side_w
    quote_font = fonts.get('body', st.quote, 500)
    line_h = round(st.quote * 1.3)
    fixed = 30 + st.head + 6 + 8 + round(st.meta * 1.3) + 20  # label above, meta line and padding below
    max_lines = max(1, int((max_h - fixed) // line_h))
    lines = _wrap(draw, msg.text, quote_font, text_w, max_lines)
    return lines, max(st.min_h, fixed + len(lines) * line_h)


def _top_message_card(img: Image.Image, msg: TopMessage, fonts: Fonts, box, lines: list[str],
                      st: MessageCardStyle = MessageCardStyle()):
    """The frosted "most impactful message" panel; `lines` and the box height come from _message_layout."""
    x0, y0, x1, y1 = box
    _frosted(img, box, st.radius, st.outline)
    draw = ImageDraw.Draw(img)

    side_w, count_font, label_font, count_label = _count_column(draw, msg, fonts, st)
    cx = x1 - st.pad - side_w / 2
    cw = _width(draw, msg.count, count_font)
    # The count, its label and the emoji, centred vertically in the panel (which grows with the quote).
    block_h = round(count_font.size * 1.22) + st.count_label + (11 + st.emoji if msg.emoji else 0)
    count_y = y0 + max(18, (y1 - y0 - block_h) / 2 - 4)
    _glow_text(img, (cx - cw / 2, count_y), msg.count, count_font, PALE, [(24, (255, 190, 40), 0.85)])
    label_y = count_y + round(count_font.size * 1.22)
    _tracked(draw, (cx - _width(draw, count_label, label_font, 3) / 2, label_y), count_label,
             label_font, _rgba(CREAM), 3)

    text_w = x1 - x0 - 2 * st.pad - 26 - side_w
    tx = x0 + st.pad
    head = msg.label.upper()
    head_size = st.head
    while head_size > 11 and _width(draw, head, fonts.get('body', head_size, 700), 3) > text_w:
        head_size -= 1
    head_font = fonts.get('body', head_size, 700)
    _tracked(draw, (tx, y0 + 22), _ellipsize(draw, head, head_font, text_w, 3), head_font,
             _rgba(YELLOW), 3)
    with Pilmoji(img, draw=draw) as pm:
        if msg.emoji:
            emoji_font = fonts.get('body', st.emoji, 500)
            ew = _measure(draw, msg.emoji, emoji_font)
            _ptext(pm, (cx - ew / 2, label_y + st.count_label + 11), msg.emoji, emoji_font, _rgba(CREAM))
        quote_font = fonts.get('body', st.quote, 500)
        line_h = round(st.quote * 1.3)
        qy = y0 + 30 + st.head + 6
        for i, line in enumerate(lines):
            text = ('“' if i == 0 else '') + line + ('”' if i == len(lines) - 1 else '')
            _ptext(pm, (tx, qy + i * line_h), text, quote_font, _rgba(CREAM))
        meta_font = fonts.get('body', st.meta, 500)
        _ptext(pm, (tx, qy + len(lines) * line_h + 8), _ellipsize(draw, msg.meta, meta_font, text_w), meta_font, MUTED)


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
    name_lines, name_font = _name_lines(draw, data.name, fonts, name_w, 146, 88, 40, 2)
    name_y = main_top + (146 - len(name_lines) * name_font.size) / 2 - name_font.size * 0.12
    sub_font = _fit(draw, data.subtitle, fonts, 'display', 700, 32, LEFT_W, 20)
    sub_y = main_top + 146 + 18
    hero_y = sub_y + round(sub_font.size * 1.25) + 6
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
    card_h, card_lines = 0, []
    if data.top_message:
        card_lines, card_h = _message_layout(draw, data.top_message, fonts, rw, MessageCardStyle(),
                                             main_bottom - main_top - year_h - day_h - 2 * 24)
    spare = (main_bottom - main_top - year_h - day_h - card_h) / (2 if data.top_message else 1)
    year_y = main_top
    day_y = round(year_y + year_h + max(24, spare))
    _year_chart(img, data, rx0, year_y + 31, rw, 230)
    _day_chart(img, data, rx0, day_y + 31, rw, 150)
    if data.top_message:
        _top_message_card(img, data.top_message, fonts, (rx0, main_bottom - card_h, rx0 + rw, main_bottom), card_lines)

    # Text last, so the glows and glass above never cover it.
    draw = ImageDraw.Draw(img)
    with Pilmoji(img, draw=draw) as pm:
        for i, line in enumerate(name_lines):
            _ptext(pm, (name_x, name_y + i * name_font.size), line, name_font, _rgba(data.name_color))
        _ptext(pm, (x, sub_y), data.subtitle, sub_font, _rgba(CREAM))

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
            text_x, text_w = sx, col_w
            if stat.face:
                # A small round picture (the best friend's avatar) with a warm glow, before the value. It
                # follows the name's size: a long name shrinks, and the picture with it.
                size = 38
                value_font = _fit(draw, stat.value, fonts, 'display', 700, 32, col_w - size - 12, 20)
                size = min(38, round(value_font.size * 1.15))
                text_x, text_w = sx + size + 10, col_w - size - 10
            value_font = _fit(draw, stat.value, fonts, 'display', 700, 32, text_w, 20)
            if stat.face:
                # Centred on the capitals, which sit 0.625 em below where the line is drawn.
                fy = round(sy + 24 + value_font.size * 0.625 - size / 2)
                glow = Image.new('RGBA', img.size, (0, 0, 0, 0))
                ImageDraw.Draw(glow).ellipse((sx, fy, sx + size, fy + size), fill=_rgba((255, 150, 30), 0.65))
                img.alpha_composite(glow.filter(ImageFilter.GaussianBlur(9)))
                _round_avatar(img, stat.avatar, stat.value, fonts, round(sx), fy, size)
            _ptext(pm, (text_x, sy + 24), _ellipsize(draw, stat.value, value_font, text_w), value_font, _rgba(CREAM))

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


# ------------------------------------------------------------------ the server card ("D3")

def _server_background() -> Image.Image:
    """Navy night: the cloud fills the top left, the fire rises from the bottom right."""
    img = Image.new('RGBA', (W, H), _rgba(NAVY))
    s = 4
    small = Image.new('RGBA', (W // s, H // s), (0, 0, 0, 0))

    cloud = Image.new('RGBA', small.size, (0, 0, 0, 0))
    _radial_blob(ImageDraw.Draw(cloud), 309 / s, 148 / s, 708 / s, 468 / s, [
        (0.0, _rgba(ICE, 0.85)), (0.18, _rgba(SKY, 0.85)), (0.42, _rgba(BLUE, 0.85)), (0.72, (30, 50, 140, 0)),
        (1.0, (30, 50, 140, 0))])
    small.alpha_composite(cloud.filter(ImageFilter.GaussianBlur(80 / s)))

    mist = Image.new('RGBA', small.size, (0, 0, 0, 0))
    ImageDraw.Draw(mist).ellipse((520 / s, -200 / s, 1080 / s, 140 / s), fill=_rgba(SKY, 0.22))
    small.alpha_composite(mist.filter(ImageFilter.GaussianBlur(90 / s)))

    fire = Image.new('RGBA', small.size, (0, 0, 0, 0))
    _radial_blob(ImageDraw.Draw(fire), 1446 / s, 1092 / s, 672 / s, 504 / s, [
        (0.0, PALE), (0.16, YELLOW), (0.38, ORANGE), (0.6, RED), (0.8, (120, 10, 30, 0)), (1.0, (120, 10, 30, 0))])
    small.alpha_composite(fire.filter(ImageFilter.GaussianBlur(64 / s)))

    tongue = Image.new('RGBA', (220 // s, 520 // s), (0, 0, 0, 0))
    grad = _vertical_gradient(tongue.width, tongue.height, [
        (0.0, (216, 38, 28, 0)), (0.45, (216, 38, 28, 140)), (1.0, ORANGE)])
    mask = Image.new('L', tongue.size, 0)
    ImageDraw.Draw(mask).ellipse((0, 0, tongue.width - 1, tongue.height - 1), fill=255)
    tongue.paste(grad, (0, 0), mask)
    tongue = tongue.rotate(14, expand=True, resample=Image.Resampling.BICUBIC)
    tongue_layer = Image.new('RGBA', small.size, (0, 0, 0, 0))
    tongue_layer.alpha_composite(tongue, (int(990 / s), int(495 / s)))
    small.alpha_composite(tongue_layer.filter(ImageFilter.GaussianBlur(46 / s)))

    horizon = Image.new('RGBA', small.size, (0, 0, 0, 0))
    ImageDraw.Draw(horizon).ellipse((-100 / s, 930 / s, 1750 / s, 1250 / s), fill=_rgba(EMBER, 0.3))
    small.alpha_composite(horizon.filter(ImageFilter.GaussianBlur(100 / s)))

    img.alpha_composite(small.resize((W, H), Image.Resampling.BICUBIC))
    return img


def _rounded_icon(img: Image.Image, data: ServerCardData, x: int, y: int, size: int = 120):
    """The rounded-square server icon, no frame: just a blue glow behind it."""
    glow = Image.new('RGBA', (size + 160, size + 160), (0, 0, 0, 0))
    ImageDraw.Draw(glow).rounded_rectangle((80, 80, 80 + size, 80 + size), radius=34, fill=_rgba(BLUE, 0.75))
    img.alpha_composite(glow.filter(ImageFilter.GaussianBlur(28)), (x - 80, y - 80))

    inner = size
    inner_mask = Image.new('L', (inner, inner), 0)
    ImageDraw.Draw(inner_mask).rounded_rectangle((0, 0, inner - 1, inner - 1), radius=34, fill=255)
    try:
        face = _open_picture(data.icon).resize((inner, inner), Image.Resampling.LANCZOS)
    except Exception:
        face = Image.new('RGBA', (inner, inner), _rgba((138, 26, 20)))
        _radial_blob(ImageDraw.Draw(face), inner * 0.35, inner * 0.3, inner * 1.1, inner * 1.1,
                     [(0.0, PALE), (0.55, ORANGE), (1.0, (138, 26, 20))])
        face = face.filter(ImageFilter.GaussianBlur(4))
        font = data.fonts.get('display', inner * 9 // 20, 900)
        ImageDraw.Draw(face).text((inner / 2, inner / 2), _initial(data.initial, font), font=font, fill=_rgba(CREAM),
                                  anchor='mm')
    _round_off(face, inner_mask)
    img.alpha_composite(face, (x, y))


def _round_avatar(img: Image.Image, avatar: bytes | None, initial: str, fonts: Fonts, x: int, y: int, size: int):
    mask = Image.new('L', (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
    try:
        face = _open_picture(avatar).resize((size, size), Image.Resampling.LANCZOS)
    except Exception:
        face = Image.new('RGBA', (size, size), _rgba(DEEP_BLUE))
        _radial_blob(ImageDraw.Draw(face), size * 0.35, size * 0.3, size * 1.1, size * 1.1,
                     [(0.0, ICE), (0.55, BLUE), (1.0, DEEP_BLUE)])
        face = face.filter(ImageFilter.GaussianBlur(2))
        font = fonts.get('display', size * 5 // 12, 900)
        ImageDraw.Draw(face).text((size / 2, size / 2), _initial(initial, font), font=font, fill=_rgba(CREAM),
                                  anchor='mm')
    _round_off(face, mask)
    img.alpha_composite(face, (x, y))


def _balanced(draw, words: list[str], font, lines: int) -> tuple[float, list[str]]:
    """Split words into `lines` lines so the widest line is as narrow as possible."""
    if lines == 1 or len(words) <= 1:
        text = ' '.join(words)
        return _width(draw, text, font), [text]
    best = (float('inf'), [])
    for i in range(1, len(words) - lines + 2):
        head = ' '.join(words[:i])
        rest_w, rest = _balanced(draw, words[i:], font, lines - 1)
        w = max(_width(draw, head, font), rest_w)
        if w < best[0]:
            best = (w, [head, *rest])
    return best


def _name_lines(draw, name: str, fonts: Fonts, max_w: float, max_h: float, start: int, stop: int,
                max_lines: int) -> tuple[list[str], ImageFont.FreeTypeFont]:
    """A name in the 'name' font, as large as possible: one line, else up to max_lines balanced lines
    (each line takes 1em), shrinking down to `stop`. An unbreakable name too long even then is cut."""
    words = [w for w in name.split(' ') if w]
    for size in range(start, stop - 1, -2):
        font = fonts.get('name', size, 900, 125)
        for n in range(1, min(max_lines, len(words)) + 1):
            if n * size > max_h:
                break
            width, lines = _balanced(draw, words, font, n)
            if width <= max_w:
                return lines, font
    font = fonts.get('name', stop, 900, 125)
    return [_ellipsize(draw, name, font, max_w)], font


def render_server_card(data: ServerCardData) -> bytes:
    fonts = data.fonts
    img = _server_background()
    _watermark(img, data)
    img = _grain(img, data.grain)
    draw = ImageDraw.Draw(img)

    # Footer.
    footer_font = fonts.get('body', 22, 700)
    footer_y = H - PAD_BOTTOM - 26
    rule_y = footer_y - 15
    draw.rectangle((PAD_X, rule_y, W - PAD_X, rule_y + 2), fill=_rgba(ICE))
    left, right = (t.upper() for t in data.footer)
    _tracked(draw, (PAD_X, footer_y), _ellipsize(draw, left, footer_font, W / 2, 3), footer_font, _rgba(CREAM), 3)
    _tracked(draw, (W - PAD_X - _width(draw, right, footer_font, 3), footer_y), right, footer_font, _rgba(CREAM), 3)
    main_top, main_bottom = PAD_TOP, rule_y - 26
    x = PAD_X

    # ---- top left: icon, name and mini stats, then the total
    icon = 120
    _rounded_icon(img, data, x, main_top, icon)
    mini_label = fonts.get('body', 12, 700)
    mini_value = fonts.get('display', 22, 700)
    mini_w = max([_width(draw, m.label.upper(), mini_label, 2.5) for m in data.mini]
                 + [_width(draw, m.value, mini_value) for m in data.mini] + [0])
    mini_block = (18 + 2 + mini_w) if data.mini else 0
    name_x = x + icon + 26
    name_w = x + LEFT_W - name_x - (22 + mini_block if data.mini else 0)
    name_lines, name_font = _name_lines(draw, data.name, fonts, name_w, icon, 58, 28, 3)
    name_block_w = max(_width(draw, line, name_font) for line in name_lines)
    name_h = len(name_lines) * round(name_font.size * 1.04)
    name_y = main_top + (icon - name_h) / 2 - name_font.size * 0.12

    sub_font = _fit(draw, data.subtitle, fonts, 'display', 700, 28, LEFT_W, 18)
    sub_y = main_top + icon + 18
    hero_y = sub_y + round(sub_font.size * 1.25) + 4
    hero_font = _fit(draw, data.hero, fonts, 'display', 900, 150, LEFT_W, 72, tracking_em=-8 / 150)
    _glow_text(img, (x - 4, hero_y), data.hero, hero_font, PALE,
               [(76, (255, 110, 20), 0.6), (26, (255, 190, 40), 0.85)], tracking=-8 * hero_font.size / 150)
    after_font = _fit(draw, data.hero_after, fonts, 'display', 700, 26, LEFT_W, 16)
    after_y = hero_y + round(hero_font.size * 1.12)
    left_bottom = after_y + after_font.size + 8

    # ---- top right: the podium
    rx0, rw = RIGHT_X, RIGHT_W
    row_h, row_gap = 86, 12
    rows_y = main_top + 23 + 12
    for i in range(len(data.podium[:3])):
        ry = rows_y + i * (row_h + row_gap)
        _frosted(img, (rx0, ry, rx0 + rw, ry + row_h), 24, (*ICE, 82))
    right_bottom = rows_y + len(data.podium[:3]) * (row_h + row_gap) - row_gap
    top_h = max(left_bottom, right_bottom) - main_top

    # ---- vertical rhythm: top row, the year across the card, the bottom row
    year_h = 31 + 170 + 32
    gap = 48
    total_w = W - 2 * PAD_X - 2 * gap
    c1 = total_w * 1 / 3
    c2 = total_w * 0.86 / 3
    c3 = total_w - c1 - c2
    card_h, card_lines = 0, []
    if data.top_message:
        card_lines, card_h = _message_layout(draw, data.top_message, fonts, round(c3), SERVER_MESSAGE,
                                             main_bottom - main_top - top_h - year_h - 2 * 16)
    bottom_h = max(3 * 49 + 2 * 14, card_h, 31 + 118 + 26)
    spare = max(16, (main_bottom - main_top - top_h - year_h - bottom_h) / 2)
    year_y = round(main_top + top_h + spare)
    bottom_y = main_bottom - bottom_h
    _year_chart(img, data, PAD_X, year_y + 31, W - 2 * PAD_X, 170, SERVER_YEAR)

    # ---- bottom row: stats | the day | the top message
    day_x = round(PAD_X + c1 + gap)
    msg_x = round(day_x + c2 + gap)
    day_top = main_bottom - (31 + 118 + 26)
    _day_chart(img, data, day_x, day_top + 31, round(c2), 118, gap=4, radius=5, tick_size=14)
    if data.top_message:
        _top_message_card(img, data.top_message, fonts, (msg_x, main_bottom - card_h, msg_x + round(c3), main_bottom),
                          card_lines, SERVER_MESSAGE)

    # Podium details that glow, before the text pass.
    rank_styles = [(YELLOW, (255, 190, 40)), (ICE, BLUE), (ORANGE, (255, 110, 20))]
    rank_font = fonts.get('display', 46, 900)
    for i, entry in enumerate(data.podium[:3]):
        ry = rows_y + i * (row_h + row_gap)
        color, glow = rank_styles[i]
        rank = str(i + 1)
        _glow_text(img, (rx0 + 20 + (44 - _width(draw, rank, rank_font)) / 2, ry + (row_h - 46) / 2 - 6), rank,
                   rank_font, color, [(20, glow, 0.9)])
        _round_avatar(img, entry.avatar, entry.initial, fonts, rx0 + 20 + 44 + 20, ry + (row_h - 58) // 2, 58)

    # ---- text
    draw = ImageDraw.Draw(img)
    with Pilmoji(img, draw=draw) as pm:
        for i, line in enumerate(name_lines):
            _ptext(pm, (name_x, name_y + i * round(name_font.size * 1.04)), line, name_font, _rgba(YELLOW))
        if data.mini:
            # Never closer than in the design, so a short name doesn't pull them over the cloud's bright core.
            mx = name_x + max(name_block_w + 22, 300)
            block_h = len(data.mini) * 40 + (len(data.mini) - 1) * 10
            my = main_top + (icon - block_h) / 2
            sep = Image.new('RGBA', img.size, (0, 0, 0, 0))
            ImageDraw.Draw(sep).rectangle((mx, my, mx + 1, my + block_h), fill=_rgba(ICE, 0.4))
            img.alpha_composite(sep)
            for i, m in enumerate(data.mini):
                yy = my + i * 50
                _glow_text(img, (mx + 20, yy), m.label.upper(), mini_label, SKY, [(14, NAVY, 0.7), (4, NAVY, 1.0)],
                           tracking=2.5)
                _glow_text(img, (mx + 20, yy + 13), m.value, mini_value, CREAM, [(10, NAVY, 0.7)])

        _ptext(pm, (x, sub_y), data.subtitle, sub_font, _rgba(CREAM))
        # Right-aligned under the end of the number (so a short total keeps it close), never left of the column.
        hero_end = x - 4 + _width(draw, data.hero, hero_font, -8 * hero_font.size / 150)
        after_x = max(x, min(x + LEFT_W, hero_end) - _width(draw, data.hero_after, after_font))
        _ptext(pm, (after_x, after_y), data.hero_after, after_font, _rgba(CREAM))

        head_font = fonts.get('body', 18, 700)
        _tracked(draw, (rx0, main_top), data.podium_label.upper(), head_font, _rgba(SKY), 3)
        _ptext(pm, (rx0 + rw - _width(draw, data.podium_note, head_font), main_top), data.podium_note, head_font,
               _rgba(CREAM))
        pname_font = fonts.get('name', 30, 900, 125)
        count_font = fonts.get('display', 30, 700)
        unit_font = fonts.get('body', 13, 700)
        # One count column for every row, so the bars all start and end at the same x.
        cw = max([_width(draw, e.count, count_font) for e in data.podium[:3]]
                 + [_width(draw, e.unit.upper(), unit_font, 2.5) for e in data.podium[:3]] + [0])
        for i, entry in enumerate(data.podium[:3]):
            ry = rows_y + i * (row_h + row_gap)
            right_x = rx0 + rw - 24
            _ptext(pm, (right_x - _width(draw, entry.count, count_font), ry + 18), entry.count, count_font, _rgba(CREAM))
            unit = entry.unit.upper()
            _tracked(draw, (right_x - _width(draw, unit, unit_font, 2.5), ry + 52), unit, unit_font, MUTED, 2.5)
            nx = rx0 + 20 + 44 + 20 + 58 + 20
            nw = right_x - cw - 20 - nx
            _ptext(pm, (nx, ry + 20), _ellipsize(draw, entry.name, pname_font, nw), pname_font, _rgba(entry.color))
            by = ry + 58
            track = Image.new('RGBA', img.size, (0, 0, 0, 0))
            ImageDraw.Draw(track).rounded_rectangle((nx, by, nx + nw, by + 6), radius=3, fill=_rgba(RULE, 0.14))
            img.alpha_composite(track)
            bw = max(6, round(nw * max(0.0, min(1.0, entry.fraction))))
            strip = Image.new('RGBA', (256, 1))
            strip.putdata(_strip([(0.0, RED), (0.5, ORANGE), (1.0, YELLOW)]))
            bar = strip.resize((bw, 6), Image.Resampling.BILINEAR)
            bar_mask = Image.new('L', (bw, 6), 0)
            ImageDraw.Draw(bar_mask).rounded_rectangle((0, 0, bw - 1, 5), radius=3, fill=255)
            img.paste(bar, (int(nx), int(by)), bar_mask)

        # stats grid
        col_w = (c1 - 2 * 20) / 3
        label_font = fonts.get('body', 13, 700)
        for i, stat in enumerate(data.stats[:9]):
            r, c = divmod(i, 3)
            sx = x + c * (col_w + 20)
            sy = bottom_y + (bottom_h - (3 * 49 + 2 * 14)) + r * 63
            _tracked(draw, (sx, sy), _ellipsize(draw, stat.label.upper(), label_font, col_w, 2.5), label_font,
                     _rgba(SKY), 2.5)
            value_font = _fit(draw, stat.value, fonts, 'display', 700, 24, col_w, 14)
            _ptext(pm, (sx, sy + 20), _ellipsize(draw, stat.value, value_font, col_w), value_font, _rgba(CREAM))

        _tracked(draw, (PAD_X, year_y), data.year_label.upper(), head_font, _rgba(SKY), 3)
        _segments(pm, draw, W - PAD_X, year_y, data.year_note, head_font)
        day_head = fonts.get('body', 16, 700)
        _tracked(draw, (day_x, day_top + 2), data.day_label.upper(), day_head, _rgba(SKY), 3)
        _segments(pm, draw, day_x + c2, day_top + 3, data.day_note, fonts.get('body', 15, 700))

    out = io.BytesIO()
    img.convert('RGB').save(out, format='PNG', optimize=True)
    return out.getvalue()
